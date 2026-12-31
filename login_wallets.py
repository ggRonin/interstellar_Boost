#!/usr/bin/env python3
"""
Mass SIWE login + daily check-in + daily crates for every wallet.

Source of wallets — config.SOURCE:
    1 -> Accounts.txt, format below (Wallet.txt is not read here: it is Boost.py's file);
    2 -> Boost.txt, one JSON per line {"address", "proxy", "seed_phrase", ...};
         the session token and a swapped proxy are written back into the same line.

- Login only (accounts already exist -> `created` is False). No registration step.
- Reuses SiweSession from siwe_login.py: browser headers + proxy are enforced
  there (it refuses to run without a proxy and verifies the exit IP first).
- No proxy in the line, or a dead one (ProxyError/timeout/SSL EOF) -> the next spare from
  Proxy.txt, up to MAX_PROXY_ATTEMPTS. A taken proxy is deleted from Proxy.txt for good and
  written into the account's line right away.
- Every launch processes ALL wallets again (login + open daily crates);
  results go to one file, wallet_login_results.jsonl (RESULTS_KEEP_DAYS days kept); an account done
  today is skipped when the run is started again the same day.
- Sessions are kept in Accounts.txt, one account per line:
      seed word seed word ...,user:pass@host:port,name=value; name=value
  (seed, proxy, session-cookie token). If the token is still valid the account
  works through it (no SIWE login, no captcha); otherwise a fresh login is done
  and the new token (and a swapped proxy, if any) is written back. A line may hold
  only the seed: the proxy is then taken from Proxy.txt and saved with the session.
"""

if __name__ == "__main__":   # before the other imports: a new version may need new packages
    import update
    update.start()

import json
import os
import random
import sys
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed

from curl_cffi import requests
from eth_account import Account

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import cap
import config
from siwe_login import SiweSession

Account.enable_unaudited_hdwallet_features()

WALLET_FILE = "Wallet.txt"
ACCOUNTS_FILE = "Accounts.txt"
# Fresh results file per launch -> every run processes all wallets again.
RESULTS_FILE = "wallet_login_results.jsonl"

CRATES_ENDPOINT = f"{config.API_BASE}/crates/"
DAILY_OPEN_ENDPOINT = f"{config.API_BASE}/crates/daily/open/"
CHECKIN_ENDPOINT = f"{config.API_BASE}/checkin/"
ACTIVITIES_ENDPOINT = f"{config.API_BASE}/activities/"
ENTRIES_ENDPOINT = f"{config.API_BASE}/activities/entries/"
FIRST_CRATE_SLUG = "open-first-crate"
PARTNERS_ENDPOINT = f"{config.API_BASE}/partners/campaigns/"
PARTNER_LIST_TTL = 600     # s: the campaign list is the same for everyone — fetched once per 10 min, not per wallet
PARTNER_GAP = (1.0, 2.5)   # s between partner POSTs (task claims, open), like a person clicking
STEP_GAP = (1.5, 6.0)      # s between the steps of one account (check-in -> quests -> badges -> partners), like a person
START_SPREAD = 20.0        # s: the first wave of accounts starts spread over this window, not all in the same second
TASK_BACKOFF_DAYS = 3      # a task the site refused (VERIFICATION_NOT_MET) is not claimed again for N days
TASK_BACKOFF_FILE = "task_backoff.json"

PROXY_FAIL_EXCEPTIONS = (
    requests.exceptions.ProxyError,
    requests.exceptions.ConnectTimeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.SSLError,
)


def internet_up():
    """Direct (no-proxy) connectivity check from this machine: True if any GAME_NET_CHECK_HOST answers.
    Used to tell a dead proxy (swap it) from a dead internet connection (all proxies fail — just wait)."""
    if not getattr(config, "GAME_NET_CHECK", 0):
        return True
    for url in config.GAME_NET_CHECK_HOSTS:
        try:
            if requests.get(url, impersonate=config.IMPERSONATE, timeout=config.GAME_NET_TIMEOUT,
                            allow_redirects=False).status_code < 500:
                return True
        except Exception:
            continue
    return False


REPLACE_RETRIES = 50       # Windows: file briefly locked (antivirus, OneDrive, open in an editor)
REPLACE_DELAY = 0.2        # s between tries -> up to ~10 s


@contextmanager
def file_lock(path, timeout=60):
    """Exclusive lock between processes (path + ".lock") for read-change-write of a file shared by the bots.
    The system releases it when the process ends, so a crash leaves nothing locked."""
    with open(path + ".lock", "a+b") as f:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{path}: locked by another bot for more than {timeout}s")
                time.sleep(0.05)
        try:
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def write_lines(path, lines):
    """Rewrites `path` atomically (temp file + os.replace). On Windows os.replace fails with
    PermissionError while another program holds the file open -> retry for a while."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"   # own name: bots may write at the same time
    with open(tmp, "w", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")
    for i in range(REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == REPLACE_RETRIES - 1:
                raise PermissionError(f"{path} is locked by another program (close it in the editor, "
                                      f"exclude the folder from antivirus / OneDrive)")
            time.sleep(REPLACE_DELAY)


def _parse_line(line):
    """Accounts.txt: seed[,proxy[,token]] (a line with only the seed is fine: the proxy is taken
    from Proxy.txt and saved with the session). Returns (seed, proxy, token) or None."""
    parts = [p.strip() for p in line.split(",")]
    if " " not in parts[0]:
        return None
    return parts[0], parts[1] if len(parts) > 1 else "", ",".join(parts[2:]).strip()


class AccountStore:
    """address -> [seed, proxy, token]; every update rewrites Accounts.txt atomically.
    An update reads the file again and changes only its own account, so the sessions and proxies saved
    meanwhile by another running bot are kept.
    Only Accounts.txt is read: Wallet.txt belongs to Boost.py (other format, other derivation path)."""

    def __init__(self, accounts_path):
        self.path = accounts_path
        self.lock = threading.Lock()
        self.rows = {}
        if not os.path.exists(accounts_path):
            raise SystemExit(f"[!] {accounts_path} not found (format: seed[,proxy[,session]])")
        with file_lock(self.path):
            for seed, proxy, token in self._read():
                addr = Account.from_mnemonic(seed, account_path=config.DERIVATION_PATH).address
                self.rows.setdefault(addr, [seed, proxy, token])
            self._flush()

    def _read(self):
        with open(self.path, "r", encoding="utf-8") as f:
            return [p for p in (_parse_line(l.strip()) for l in f if l.strip()) if p]

    def wallets(self):
        """[(index, proxy, seed, address, token)]"""
        return [(i, p, s, a, t) for i, (a, (s, p, t)) in enumerate(self.rows.items())]

    def update(self, addr, proxy, token):
        with self.lock, file_lock(self.path):
            by_seed = {row[0]: row for row in self.rows.values()}
            for seed, p, t in self._read():
                if seed in by_seed:
                    by_seed[seed][1:] = [p, t]
                else:   # an account added to the file while the bot runs: keep its line
                    new = Account.from_mnemonic(seed, account_path=config.DERIVATION_PATH).address
                    self.rows.setdefault(new, [seed, p, t])
            self.rows[addr][1:] = [proxy, token]
            self._flush()

    def _flush(self):
        write_lines(self.path, [f"{seed},{proxy},{token}" for seed, proxy, token in self.rows.values()])

    def close(self):
        pass


class BoostStore:
    """Boost.txt: one JSON object per line ({"address", "proxy", "seed_phrase", ...}).

    Same role as AccountStore: the session token and a swapped proxy are written back into the
    wallet's own line ("token" / "proxy"), other fields are kept as they are. The file is big
    (thousands of wallets), so it is rewritten at most every BOOST_FLUSH_SECONDS and on close().
    A rewrite reads the file again and changes only the wallets updated here since the last one, so what
    another running bot saved meanwhile is kept.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.entries = []          # every line, in file order (unparsable lines kept as raw text)
        self.by_addr = {}          # address -> [entry indices] (duplicates updated together)
        self.order = []            # unique addresses, first occurrence order
        self._seed_addr = {}       # seed -> address, for lines without "address"
        self._pending = {}         # address -> (proxy, token) not written to the file yet
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                e, addr = self._parse(line)
                if e is None:
                    self.entries.append(line)
                    continue
                if addr not in self.by_addr:
                    self.by_addr[addr] = []
                    self.order.append(addr)
                self.by_addr[addr].append(len(self.entries))
                self.entries.append(e)
        self._last_flush = time.monotonic()

    def _parse(self, line):
        """(entry, address), or (None, None) for a line that is not a wallet."""
        try:
            e = json.loads(line)
        except ValueError:
            return None, None
        if not isinstance(e, dict) or not e.get("seed_phrase"):
            return None, None
        addr, seed = e.get("address"), e["seed_phrase"]
        if not addr:
            if seed not in self._seed_addr:
                self._seed_addr[seed] = Account.from_mnemonic(seed, account_path=config.DERIVATION_PATH).address
            addr = self._seed_addr[seed]
        return e, addr

    def wallets(self):
        """[(index, proxy, seed, address, token)]"""
        out = []
        for i, addr in enumerate(self.order):
            e = self.entries[self.by_addr[addr][0]]
            out.append((i, e.get("proxy") or "", e["seed_phrase"], addr, e.get("token") or ""))
        return out

    def update(self, addr, proxy, token):
        with self.lock:
            for i in self.by_addr[addr]:
                self.entries[i]["proxy"] = proxy
                self.entries[i]["token"] = token
            self._pending[addr] = (proxy, token)
            if time.monotonic() - self._last_flush >= config.BOOST_FLUSH_SECONDS:
                self._flush()

    def _flush(self):
        with file_lock(self.path):
            with open(self.path, "r", encoding="utf-8-sig") as f:
                lines = [l.strip() for l in f if l.strip()]
            for i, line in enumerate(lines):
                e, addr = self._parse(line)
                if e is not None and addr in self._pending:
                    e["proxy"], e["token"] = self._pending[addr]
                    lines[i] = json.dumps(e)
            write_lines(self.path, lines)
        self._pending = {}
        self._last_flush = time.monotonic()

    def close(self):
        with self.lock:
            if self._pending:
                self._flush()


class ProxyPool:
    """Spare proxies from Proxy.txt. A taken proxy is deleted from the file for good, so the same one
    is never handed out twice. The file is read again at every take: other bots may run at the same time."""

    def __init__(self, proxy_file):
        self.path = proxy_file
        self.lock = threading.Lock()

    def _read(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return [l.strip() for l in f if l.strip()]
        except FileNotFoundError:
            return []

    def take(self):
        with self.lock, file_lock(self.path):
            pool = self._read()
            if not pool:
                return None
            write_lines(self.path, pool[1:])
            return pool[0]

    def remaining(self):
        with self.lock:
            return len(self._read())


RESULTS_KEEP_DAYS = 30       # the results file keeps this many days of records (older ones are dropped at start)


def trim_results(path, days=RESULTS_KEEP_DAYS):
    """One results file for every run: drop the records older than `days` (and ones without a time)."""
    if not os.path.exists(path):
        return
    cutoff = time.time() - days * 86400
    keep = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                if json.loads(line).get("at", 0) >= cutoff:
                    keep.append(line.rstrip("\n"))
            except ValueError:
                pass
    write_lines(path, keep)

class Results:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.done = set()                  # accounts done today (local date): a re-run the same day skips them
        trim_results(path)
        today = time.strftime("%Y-%m-%d")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        if rec.get("ok") and rec.get("address") and \
                                time.strftime("%Y-%m-%d", time.localtime(rec.get("at", 0))) == today:
                            self.done.add(rec["address"].lower())
                    except Exception:
                        pass

    def is_done(self, addr):
        # SKIP_DONE_TODAY=0 -> never skip: every run re-checks each account against the server
        if not getattr(config, "SKIP_DONE_TODAY", 1):
            return False
        return bool(addr) and addr.lower() in self.done

    def write(self, rec):
        rec = {"at": int(time.time()), **rec}
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            if rec.get("ok") and rec.get("address"):
                self.done.add(rec["address"].lower())


def _to_int(v, default=0):
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return default


def open_chests(session, limit):
    """Open up to `limit` daily crates while there are opens left today and enough QE. Returns summary."""
    csrf = session.cookies.get("csrftoken")
    headers = {"X-CSRFToken": csrf, "Referer": f"{config.BASE_URL}/crate"}

    me = session.get(config.ME_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    qe = _to_int(me.get("qe_balance"))
    crates = session.get(CRATES_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    daily = crates.get("daily") or {}
    remaining = min(_to_int(daily.get("remaining")), limit)
    cost = _to_int(daily.get("cost"), default=999999)

    opened, rewards = 0, []
    while remaining > 0 and qe >= cost:
        r = session.post(DAILY_OPEN_ENDPOINT, headers=headers, timeout=config.API_TIMEOUT)
        try:
            body = r.json()
        except ValueError:
            break
        if r.status_code != 200 or not body.get("success"):
            rewards.append({"error": (body.get("error") or {}).get("code", r.status_code)})
            break
        d = body.get("data") or {}
        rewards.append({"id": d.get("id"), "reward_qe": d.get("reward_qe"),
                        "tier": d.get("tier"), "award": d.get("award")})
        opened += 1
        remaining -= 1
        # refresh balance (reward may top it up)
        me = session.get(config.ME_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
        qe = _to_int(me.get("qe_balance"))

    return {"opened": opened, "rewards": rewards, "qe_final": qe, "cost": cost}


def _post(session, url, body=None):
    """POST с CSRF как у фронтенда. Returns (ok, data | error code)."""
    headers = {"X-CSRFToken": session.cookies.get("csrftoken"), "Referer": f"{config.BASE_URL}/"}
    r = session.post(url, json=body if body is not None else {}, headers=headers, timeout=config.API_TIMEOUT)
    try:
        b = r.json()
    except ValueError:
        return False, r.status_code
    if r.status_code not in (200, 201) or not b.get("success"):
        return False, (b.get("error") or {}).get("code", r.status_code)
    return True, b.get("data") or {}


def _entries(session):
    """(entries, crates_opened) из /activities/entries/."""
    d = session.get(ENTRIES_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    return d.get("entries") or [], _to_int((d.get("chain_stats") or {}).get("crates_opened"))


def _entry_state(slug, period, entries):
    """Как G6 во фронтенде: ('done'|'pending'|'available', entry_id)."""
    mine = [e for e in entries if e.get("activity") == slug
            and (not period or not e.get("period") or e.get("period") == period)]
    for e in mine:
        if e.get("status") in ("completed", "settled"):
            return "done", e.get("id")
    for e in mine:
        if e.get("status") == "entered":
            return "pending", e.get("id")
    return "available", None


def _claim(session, act, state, entry_id):
    """Засчитать задание: pending -> complete; available -> enter (+ complete для zero-entry)."""
    if state == "pending":
        return _post(session, f"{ENTRIES_ENDPOINT}{entry_id}/complete/")
    ok, d = _post(session, f"{ACTIVITIES_ENDPOINT}{act['slug']}/enter/", {"attempt_key": "once"})
    if ok and act.get("is_zero_entry") and d.get("status") == "entered":
        return _post(session, f"{ENTRIES_ENDPOINT}{d.get('id')}/complete/")
    return ok, d


class TaskBackoff:
    """TASK_BACKOFF_FILE: {address: {task: retry-after unix time}} — tasks the site refused for this account
    (not a member / not following). Not claimed again until then: no daily repeat of a request that fails."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def blocked(self, addr, task):
        return self.data.get(addr.lower(), {}).get(task, 0) > time.time()

    def hold(self, addr, task):
        with self.lock:
            self.data.setdefault(addr.lower(), {})[task] = time.time() + TASK_BACKOFF_DAYS * 86400
            now = time.time()
            self.data = {a: {t: u for t, u in d.items() if u > now} for a, d in self.data.items()}
            self.data = {a: d for a, d in self.data.items() if d}
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)


backoff = TaskBackoff(TASK_BACKOFF_FILE)
REFUSED = ("VERIFICATION_NOT_MET",)


def linked_socials(session):
    """Providers linked to the account (telegram / x / discord), from /auth/me/."""
    d = session.get(config.ME_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    return {(x.get("provider") or "").lower() for x in d.get("social_links") or []}


def needs_social(disp, linked):
    """The linked account a task checks (member_check / requires), if it is not linked — else None."""
    for need in (disp.get("member_check"), disp.get("requires")):
        if need and str(need).lower() not in linked:
            return str(need)
    return None


def step_pause():
    time.sleep(random.uniform(*STEP_GAP))


def do_quests(session):
    """Разовые задания-ссылки (follow-x, join-discord, ...) + «открыть первый сундук».

    Задания с verify=link засчитываются просто по переходу, как кнопка на сайте. Если сундуков
    ещё не открывали — пробуем открыть один (даже если QE меньше цены: возможно, первый бесплатный;
    сервер сам откажет, ответ пишется в лог). Задания с постом/привязкой соцсети пропускаются.
    """
    acts = session.get(ACTIVITIES_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    acts = acts.get("activities") or []
    entries, crates_opened = _entries(session)
    linked = None

    done, failed, first_crate = [], [], None
    for act in acts:
        slug = act.get("slug")
        disp = act.get("display") or {}
        state, entry_id = _entry_state(slug, act.get("period"), entries)
        if state == "done":
            continue
        if disp.get("verify") == "link" or state == "pending":
            if disp.get("member_check") or disp.get("requires"):
                linked = linked_socials(session) if linked is None else linked
                if needs_social(disp, linked):
                    continue   # the site checks a linked social account that this wallet does not have
        elif slug == FIRST_CRATE_SLUG:
            if crates_opened < max(_to_int(disp.get("threshold"), 1), 1):
                ok, d = _post(session, DAILY_OPEN_ENDPOINT)
                first_crate = ({"reward_qe": d.get("reward_qe"), "award": d.get("award")}
                               if ok else {"error": d})
                if not ok:
                    continue
        else:
            continue  # post_url / social:* / email / progress — не автоматизируем
        ok, d = _claim(session, act, state, entry_id)
        if ok:
            done.append(f"{slug}+{(act.get('reward') or {}).get('base', '?')}")
        else:
            failed.append(f"{slug}:{d}")
    return {"done": done, "failed": failed, "first_crate": first_crate}


_partner_cache = {"at": 0.0, "live": None}
_partner_lock = threading.Lock()


def _live_partner_campaigns(session):
    """Live partner campaigns (status "live"), cached for PARTNER_LIST_TTL across all wallets of the run."""
    with _partner_lock:
        if _partner_cache["live"] is None or time.monotonic() - _partner_cache["at"] > PARTNER_LIST_TTL:
            d = session.get(PARTNERS_ENDPOINT, headers={"Referer": f"{config.BASE_URL}/crate"},
                            timeout=config.API_TIMEOUT).json().get("data") or {}
            _partner_cache["live"] = [c for c in (d.get("campaigns") or []) if c.get("status") == "live"]
            _partner_cache["at"] = time.monotonic()
        return _partner_cache["live"]


def _partner_post(session, url, body=None):
    time.sleep(random.uniform(*PARTNER_GAP))
    headers = {"X-CSRFToken": session.cookies.get("csrftoken"), "Referer": f"{config.BASE_URL}/crate"}
    r = session.post(url, json=body, headers=headers, timeout=config.API_TIMEOUT)
    try:
        b = r.json()
    except ValueError:
        return False, r.status_code
    if r.status_code not in (200, 201) or not b.get("success"):
        return False, (b.get("error") or {}).get("code", r.status_code)
    return True, b.get("data") or {}


def partner_crates(session):
    """Partner crates (e.g. Surgence): finish the link tasks, then open the crate — one open per day.

    Only "live" campaigns are touched; no live campaign -> None and nothing else is requested. A crate
    already opened today, or one that stays locked (a task that is not a plain link, e.g. no X linked),
    is skipped without trying to open it. Tasks are claimed like the site's button: link tasks count by
    the visit itself. Returns [{"name", "state", ...}] for the log."""
    live = _live_partner_campaigns(session)
    if not live:
        return None
    mine = session.get(f"{PARTNERS_ENDPOINT}me/", headers={"Referer": f"{config.BASE_URL}/crate"},
                       timeout=config.API_TIMEOUT).json().get("data") or {}
    mine = {m.get("slug"): m for m in (mine.get("campaigns") or [])}
    out = []
    linked = None
    addr = getattr(session, "address", "") or ""
    for c in live:
        slug, name = c.get("slug"), (c.get("partner") or {}).get("name") or c.get("title") or c.get("slug")
        m = mine.get(slug) or {}
        if m.get("opened_today"):
            out.append({"name": name, "state": "opened_today"})
            continue
        failed = []
        if not m.get("unlocked"):
            entries = m.get("entries") or []
            for t in c.get("tasks") or []:
                a = t.get("activity") or {}
                disp = a.get("display") or {}
                state, _ = _entry_state(a.get("slug"), a.get("period"), entries)
                if state == "done":
                    continue
                if state != "pending" and disp.get("verify") != "link":
                    failed.append(f"{t.get('title')}: needs {disp.get('verify')}")   # post / social / email: not ours
                    continue
                if disp.get("member_check") or disp.get("requires"):
                    linked = linked_socials(session) if linked is None else linked
                    need = needs_social(disp, linked)
                    if need:   # the site checks membership through a linked account this wallet does not have
                        failed.append(f"{t.get('title')}: needs linked {need}")
                        continue
                task_key = f"{slug}/{t.get('id')}"
                if addr and backoff.blocked(addr, task_key):
                    failed.append(f"{t.get('title')}: refused earlier, retry after {TASK_BACKOFF_DAYS}d")
                    continue
                complete = True if state == "pending" else bool(a.get("is_zero_entry") and not disp.get("member_check"))
                ok, d = _partner_post(session, f"{PARTNERS_ENDPOINT}{slug}/tasks/{t.get('id')}/claim/",
                                      {"complete": complete})
                if not ok:
                    failed.append(f"{t.get('title')}: {d}")
                    if addr and d in REFUSED:
                        backoff.hold(addr, task_key)
            m = next((x for x in (session.get(f"{PARTNERS_ENDPOINT}me/", timeout=config.API_TIMEOUT)
                                  .json().get("data") or {}).get("campaigns") or [] if x.get("slug") == slug), {})
        if not m.get("unlocked"):
            out.append({"name": name, "state": "locked", "failed": failed})
            continue
        ok, d = _partner_post(session, f"{PARTNERS_ENDPOINT}{slug}/open/")
        if not ok:
            out.append({"name": name, "state": "open_failed", "error": d})
            continue
        out.append({"name": name, "state": d.get("state"), "amount": d.get("amount"), "symbol": d.get("symbol"),
                    "consolation_qe": d.get("consolation_qe"), "email_given": d.get("email_given"),
                    "email_deadline": d.get("email_deadline"), "day": d.get("day")})
    return out


def describe_partner(p):
    """One partner-crate result -> a log fragment."""
    n = p.get("name")
    st = p.get("state")
    if st == "consolation":
        return f"📦 {n} crate: +{p.get('consolation_qe')} QE (no token prize)"
    if st == "opened_today":
        return f"{n} crate: opened today"
    if st == "locked":
        return f"{n} crate locked: " + (", ".join(p.get("failed") or []) or "tasks not done")
    if st == "open_failed":
        return f"{n} crate open failed: {p.get('error')}"
    prize = f"{p.get('amount')} {p.get('symbol')}"
    if st == "owed" and not p.get("email_given"):
        return f"🎉🎉 {n} crate: WON {prize} — GIVE YOUR EMAIL ON THE SITE by {p.get('email_deadline')} (48 h)!"
    return f"🎉 {n} crate: WON {prize} ({st})"


def daily_checkin(session):
    """Ежедневный чек-ин: POST только если сегодня ещё можно (иначе капча тратится зря). Returns summary."""
    st = session.get(CHECKIN_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    if not st.get("can_check_in"):
        return {"done": False, "already": bool(st.get("checked_in_today")), "streak": st.get("streak")}

    headers = {"X-CSRFToken": session.cookies.get("csrftoken"), "Referer": f"{config.BASE_URL}/",
               "X-Captcha-Token": cap.solve(session)}
    r = session.post(CHECKIN_ENDPOINT, json={}, headers=headers, timeout=config.API_TIMEOUT)
    try:
        body = r.json()
    except ValueError:
        return {"done": False, "error": r.status_code}
    if r.status_code not in (200, 201) or not body.get("success"):
        return {"done": False, "error": (body.get("error") or {}).get("code", r.status_code)}
    d = body.get("data") or {}
    return {"done": True, "streak": d.get("streak"), "reward": st.get("daily_reward")}


def mint_badges(session):
    """Mint earned weekly check-in badges. Every 7 days of streak unlocks a badge worth badge_reward QE
    plus an on-chain NFT; minting is gasless (the operator submits the tx: state goes unlocked -> minting
    -> minted, and the QE is credited on completion). Only "unlocked" badges are minted; "minting"/"minted"/
    "locked" are skipped. Each mint needs its own captcha, so a captcha is solved only per unlocked badge,
    and not at all when there is nothing to mint. Returns a summary."""
    st = session.get(CHECKIN_ENDPOINT, timeout=config.API_TIMEOUT).json().get("data") or {}
    unlocked = [b for b in (st.get("badges") or []) if b.get("state") == "unlocked"]
    if not st.get("badge_mint_available") or not unlocked:
        return {"minted": [], "failed": []}
    minted, failed = [], []
    for b in unlocked:
        week = b.get("week")
        headers = {"X-CSRFToken": session.cookies.get("csrftoken"), "Referer": f"{config.BASE_URL}/",
                   "X-Captcha-Token": cap.solve(session)}
        r = session.post(f"{CHECKIN_ENDPOINT}badges/{week}/mint/", json={}, headers=headers,
                         timeout=config.API_TIMEOUT)
        try:
            body = r.json()
        except ValueError:
            failed.append(f"w{week}:{r.status_code}")
            continue
        if r.status_code in (200, 201) and body.get("success"):
            minted.append(f"w{week}+{b.get('reward')}QE")
        else:
            failed.append(f"w{week}:{(body.get('error') or {}).get('code', r.status_code)}")
    return {"minted": minted, "failed": failed}


CAPTCHA_RETRIES = 2   # сайт отклонил капчу (CAPTCHA_FAILED) -> ещё N попыток с новой капчей (всего 3)


def login_retry(siwe):
    """SIWE login; CAPTCHA_FAILED -> up to CAPTCHA_RETRIES more tries (as Boost.py / Quest.py do)."""
    for i in range(CAPTCHA_RETRIES + 1):
        try:
            return siwe.login()
        except RuntimeError as e:
            if "CAPTCHA_FAILED" not in str(e) or i == CAPTCHA_RETRIES:
                raise


def process(idx, proxy, seed, address, token, pool, results, store):
    if results.is_done(address):
        return {"address": address, "ok": True, "skipped": True}

    last_error = None
    time.sleep(random.uniform(0, START_SPREAD) if idx < config.NUM_THREADS else random.uniform(0.5, 3))
    for attempt in range(1, config.MAX_PROXY_ATTEMPTS + 1):
        if not proxy or proxy.strip().lower() == "noproxy":
            proxy = pool.take()
            if not proxy:
                last_error = (f"{last_error} — " if last_error else "") + "no spare proxies left"
                break
            store.update(address, proxy, token)   # saved right away: it is gone from Proxy.txt
        try:
            siwe = SiweSession(seed_phrase=seed, expected_address=address,
                               proxy=proxy, verbose=False)
            user = siwe.resume(token) if token else None
            via, created = "token", False
            if user is None:   # the old session stays in the file until the new one is there to replace it
                r = login_retry(siwe)
                user, via, created = r["user"], "login", r.get("created")
            token = siwe.cookie_string()
            store.update(address, proxy, token)
            siwe.session.address = siwe.address   # partner_crates: per-account task backoff
            step_pause()
            checkin = daily_checkin(siwe.session) if config.CHECKIN else None
            step_pause()
            quests = do_quests(siwe.session) if config.QUESTS else None
            badges = mint_badges(siwe.session) if config.BADGES else None
            if getattr(config, "PARTNER_CRATES", 1):
                step_pause()
            partners = partner_crates(siwe.session) if getattr(config, "PARTNER_CRATES", 1) else None
            chest = open_chests(siwe.session, config.OPEN_BOX) if config.OPEN_BOX > 0 else None
            rec = {
                "ok": True, "address": siwe.address, "via": via,
                "user_id": user.get("id"), "status": user.get("status"),
                "created": created, "proxy": proxy, "checkin": checkin, "quests": quests,
                "badges": badges, "partners": partners,
            }
            if chest:
                rec.update(opened=chest["opened"], rewards=chest["rewards"], qe_final=chest["qe_final"])
            results.write(rec)
            return rec
        except PROXY_FAIL_EXCEPTIONS as e:
            # no internet / DNS on this machine: not the proxy's fault, don't burn a spare
            if "resolve proxy" in str(e).lower() or not internet_up():
                last_error = f"net down, proxy kept: {e}"
                break
            last_error = f"proxy dead ({attempt}/{config.MAX_PROXY_ATTEMPTS}): {e}"
            proxy = None   # next one from Proxy.txt at the top of the loop
            continue
        except Exception as e:
            last_error = str(e)
            break

    rec = {"ok": False, "address": address, "error": last_error, "proxy": proxy}
    results.write(rec)
    return rec


def _print_result(res, addr, done, total):
    if res.get("skipped"):
        return
    if not res.get("ok"):
        print(f"  [{done}/{total}] FAIL {addr}: {res.get('error')}")
        return
    parts = [f"{res.get('via')}✓"]
    ci = res.get("checkin")
    if ci is not None:
        if ci.get("done"):
            parts.append(f"✅ check-in +{ci.get('reward')}QE (streak {ci.get('streak')})")
        elif ci.get("error") is not None:
            parts.append(f"check-in failed: {ci.get('error')}")
        else:
            parts.append(f"check-in already done (streak {ci.get('streak')})")
    q = res.get("quests")
    if q:
        fc = q.get("first_crate")
        if fc:
            parts.append(f"first crate failed: {fc['error']}" if "error" in fc
                         else f"🎁 first crate {fc.get('reward_qe')}QE"
                              + (f"/{fc['award']}" if fc.get("award") else ""))
        if q.get("done"):
            parts.append("📋 " + ", ".join(q["done"]))
        if q.get("failed"):
            parts.append("quests failed: " + ", ".join(q["failed"]))
    bd = res.get("badges")
    if bd:
        if bd.get("minted"):
            parts.append("🏅 minted " + ", ".join(bd["minted"]))
        if bd.get("failed"):
            parts.append("badges failed: " + ", ".join(bd["failed"]))
    for p in res.get("partners") or []:
        if p.get("state") != "opened_today":   # nothing new: keep the line short
            parts.append(describe_partner(p))
    if "opened" in res:
        opened = res.get("opened", 0)
        drops = " + ".join(f"{(x or {}).get('reward_qe', '?')}QE"
                           + (f"/{(x or {}).get('award')}" if (x or {}).get("award") else "")
                           for x in res.get("rewards", []) if "error" not in (x or {}))
        if opened:
            parts.append(f"🎁 opened {opened} chest(s): {drops} | qe_left={res.get('qe_final')}")
        else:
            parts.append(f"no chest opened (qe={res.get('qe_final')} < cost)")
    print(f"  [{done}/{total}] OK   {addr} | " + " | ".join(parts))


def open_store():
    """config.SOURCE: 1 — Accounts.txt, 2 — Boost.txt. Returns (store, file name)."""
    if config.SOURCE == 1:
        return AccountStore(ACCOUNTS_FILE), ACCOUNTS_FILE
    if config.SOURCE == 2:
        if not os.path.exists(config.BOOST_FILE):
            raise SystemExit(f"[!] SOURCE = 2, but {config.BOOST_FILE} not found")
        return BoostStore(config.BOOST_FILE), config.BOOST_FILE
    raise SystemExit(f"[!] config.SOURCE must be 1 (Accounts.txt) or 2 (Boost.txt), got {config.SOURCE!r}")


def main():
    store, source = open_store()
    try:
        run(store, source)
    finally:
        store.close()   # Boost.txt: write back what is still buffered (also on Ctrl+C)


def run(store, source):
    wallets = store.wallets()
    pool = ProxyPool(config.PROXY_FILE)
    results = Results(RESULTS_FILE)

    todo = [w for w in wallets if not results.is_done(w[3])]
    random.shuffle(todo)   # a different order every run, not the file order
    with_token = sum(1 for w in wallets if w[4])
    done_today = len(wallets) - len(todo)
    print(f"[*] {len(wallets)} accounts in {source} ({with_token} with saved session)")
    print(f"[*] {len(todo)} to process -> results in {RESULTS_FILE}"
          + (f" ({done_today} already done today)" if done_today else ""))
    print(f"[*] {pool.remaining()} spare proxies | {config.NUM_THREADS} workers\n")

    ok = fail = done = 0
    wins = []   # partner-crate token prizes of this run (they need an email on the site within 48 h)
    ex = ThreadPoolExecutor(max_workers=config.NUM_THREADS)
    try:
        futs = {ex.submit(process, n, p, s, a, t, pool, results, store): a
                for n, (i, p, s, a, t) in enumerate(todo)}
        for fut in as_completed(futs):
            addr = futs[fut]
            done += 1
            res = fut.result()
            if res.get("skipped") or res.get("ok"):
                ok += 1
            else:
                fail += 1
            _print_result(res, addr, done, len(todo))
            wins += [(addr, p) for p in res.get("partners") or []
                     if p.get("state") not in ("consolation", "opened_today", "locked", "open_failed")]
    except KeyboardInterrupt:
        # не ждать тысячи поставленных в очередь кошельков: только те, что уже в работе
        print("\n[*] Stopping: finishing accounts already in progress...")
        ex.shutdown(wait=True, cancel_futures=True)
        raise
    ex.shutdown(wait=True)

    print(f"\n[*] DONE — OK: {ok}  FAIL: {fail}  spare proxies left: {pool.remaining()}")
    if wins:
        print(f"\n[!] PARTNER CRATE PRIZES this run: {len(wins)} — log in with these wallets and give an email "
              f"on the site within 48 h, or the prize is lost:")
        for addr, p in wins:
            print(f"    {addr} | {describe_partner(p)}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n[*] Stopped (progress saved to {RESULTS_FILE})")
        sys.exit(0)
