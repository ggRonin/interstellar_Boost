#!/usr/bin/env python3
"""
DAC Discover (https://discover.dachain.io): play every live game on every account, then collect the Badges.

Like login_wallets.py: accounts from config.SOURCE (1 Accounts.txt, 2 Boost.txt), each through its own proxy and
its own browser fingerprint (siwe_login / fingerprint.py), DISCOVER_THREADS accounts at once, a dead proxy is
replaced by the next one from Proxy.txt and written into the account's line.

Discover has its own login (its own SIWE message + Cap.js captcha) and its own session cookies. They are kept in
DISCOVER_SESSIONS_FILE (address -> cookies), not in Accounts.txt: that token is the Interstellar session.
QE and E are the Interstellar balance (shared by both sites).

One Game, as the site does it:
  1. opening question (belief check, any answer) — once per Game;
  2. QE for the Entries is loaded into the Game (escrow, captcha) — only what the planned Rounds cost;
  3. Round: POST rounds/ -> "sealing" (~1 min: the server waits for an entropy block of DAC) -> "started" ->
     moves (steps/) and the answer (submissions/), solved by the Game's solver (SOLVERS) -> the server replays
     the Round -> "validated";
  4. after a validated Round: the closing question. The right answer = the Game is completed -> Myth Badge.
     A learnt right answer is kept in DISCOVER_ANSWERS_FILE for every other account.
Achievements of a Round (verdict.achievement_ids) give Achievement Badges.
Badges: "ready" ones are collected (POST /me/badges/collect/) — a soulbound token on DAC mainnet, needs X
linked on Interstellar; Interstellar adds XP for each one.

DISCOVER_PLAY: 3 — every run spends all the daily Rounds of every Game (achievements + Season points);
               1 — play a Game until it is completed (cheapest: usually one Round);
               2 — also spend the daily Rounds while some achievement of the Game is not earned yet.
Games without a solver here are skipped (listed in the log): a new Game needs its solver first.
"""

if __name__ == "__main__":   # before the other imports: a new version may need new packages
    import update
    update.start()

import itertools
import json
import os
import random
import secrets
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from curl_cffi.requests.exceptions import HTTPError
from eth_account import Account
from eth_account.messages import encode_defunct

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import cap
import config
from login_wallets import PROXY_FAIL_EXCEPTIONS, ProxyPool, internet_up, open_store, trim_results
from siwe_login import SiweSession, check_message

Account.enable_unaudited_hdwallet_features()

SITE = "https://discover.dachain.io"
API = f"{SITE}/api/v1"
RESULTS_FILE = getattr(config, "DISCOVER_RESULTS_FILE", "discover_results.jsonl")   # one file, every run
SESSIONS_FILE = getattr(config, "DISCOVER_SESSIONS_FILE", "discover_sessions.json")
ANSWERS_FILE = getattr(config, "DISCOVER_ANSWERS_FILE", "discover_answers.json")

THREADS = getattr(config, "DISCOVER_THREADS", 10)
GAMES = getattr(config, "DISCOVER_GAMES", [])          # [] — every live Game that has a solver
PLAY = getattr(config, "DISCOVER_PLAY", 1)
BADGES = getattr(config, "DISCOVER_BADGES", 1)
NOISE = getattr(config, "DISCOVER_NOISE", "standard")  # Games with a noise setting: standard counts for achievements
ACCOUNTS = getattr(config, "DISCOVER_ACCOUNTS", [])     # [] — every account; else positions in the file (from 1)

CAPTCHA_RETRIES = 2            # CAPTCHA_FAILED -> N more tries with a new captcha
ACTION_GAP = (0.8, 2.2)        # s before every POST, like a person clicking
THINK_GAP = (1.5, 4.0)         # s before an answer / pick
START_SPREAD = 20.0            # s: the first wave of accounts starts spread over this window
RATE_LIMIT_WAIT = (60, 150)    # s after RATE_LIMITED, then one more try
SITE_TIMEOUT = 20              # s per request: normally ~1 s, but about 1 in 60 through these proxies hangs forever
NET_TRIES = 4                  # a hung / dropped request is simply sent again: this many tries in all
SLOW_SITE_RETRIES = 3          # all of them failed, yet the proxy opens another site: wait and start over
ROUND_PAUSE_MAX = 15 * 60      # s: the site keeps pausing a running Round -> keep resuming it this long
NET_DOWN_MAX = 30 * 60         # s: this machine has no internet -> wait for it this long
SLOW_SITE_WAIT = (20, 45)      # s between those tries (also after 5xx / INTERSTELLAR_UNAVAILABLE)
ROUND_LIMIT_WAIT = (240, 360)  # s between tries when the site limits how many Rounds an account may start (seen after
ROUND_LIMIT_MAX = 75 * 60      # 25-29 Rounds in 40 min); s: give up on the Game after this long
BUSY_RETRIES = 3               # RATE_LIMITED / INTERSTELLAR_UNAVAILABLE / 5xx: this many more tries
ENTROPY_WAIT = 600             # s: the site's entropy source is paused -> wait up to this long, then skip
SEAL_TIMEOUT = 240             # s: a Round stays "sealing" at most this long (the server waits ~12 blocks)
VALIDATE_TIMEOUT = 12          # s: a look at whether the server has replayed the Round already. Its queue can be days
                               # long, so it is not waited for: the closing question is picked up by a later run
MAX_VOIDED = 6                 # Rounds of one Game called off by the site in one run before the Game is left for later
MAX_ROUNDS_FOR_WIN = 3         # PLAY 1: Rounds tried in one run to get a win (and the closing question)
GAMES_TTL = 600                # s: the Game list is the same for everyone — fetched once per 10 min

FINAL = {"validated", "rejected", "voided", "abandoned", "replay_failed"}


NET_ERRORS = PROXY_FAIL_EXCEPTIONS + (HTTPError,)      # HTTPError: an HTTP/2 stream cut off by the site


class DiscoverError(RuntimeError):
    def __init__(self, code, message="", status=0, details=None):
        super().__init__(f"{code}: {message}" if message else str(code))
        self.code, self.status, self.details = code, status, details


class SessionLost(RuntimeError):
    """The Discover session ended mid-run: process() signs in again (same proxy)."""


def pause(gap):
    time.sleep(random.uniform(*gap))


def utc_day():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- small json stores (shared across threads)

class JsonStore:
    """A dict kept in a json file, rewritten atomically on every change."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def set(self, key, value):
        with self.lock:
            if self.data.get(key) == value:
                return
            self.data[key] = value
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1, ensure_ascii=False)
            for i in range(50):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    time.sleep(0.2)


sessions = JsonStore(SESSIONS_FILE)     # address -> "name=value; ..." (Discover cookies)
answers = JsonStore(ANSWERS_FILE)       # game slug -> option_id of the right closing answer
seeds = JsonStore(getattr(config, "DISCOVER_SEEDS_FILE", "discover_seeds.json"))   # sim Round -> segment seeds


class Results:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        trim_results(path)

    def write(self, rec):
        rec = {"at": int(time.time()), **rec}
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- session

class DiscoverSession(SiweSession):
    """The account's browser (proxy, TLS, User-Agent, language, time zone) on discover.dachain.io."""

    def _setup_session(self):
        super()._setup_session()
        self.session.headers["Referer"] = f"{SITE}/"
        self.session.site = SITE          # cap.py: the captcha widget sits on this site
        self.session.csrf_url = f"{API}/me/"   # Discover has no /auth/csrf/: its page load sets the cookie here

    def proxy_alive(self):
        """Is the proxy itself fine? (then a timeout was the site being slow, not a dead proxy)"""
        for _ in range(2):
            try:
                return self.session.get("https://api.ipify.org?format=json", timeout=15,
                                        headers={"Accept": "*/*"}).ok
            except Exception:
                pass
        return False

    def steady(self, fn):
        """fn() with network failures retried; raises only when the proxy itself looks dead. No internet on this
        machine: waits for it (NET_DOWN_MAX) and goes on where it was."""
        waits, down = -1, time.monotonic() + NET_DOWN_MAX
        while True:
            waits += 1
            for _ in range(NET_TRIES):
                try:
                    return fn()
                except NET_ERRORS as e:
                    last = e
                    time.sleep(random.uniform(1, 3))
            if not internet_up():
                say(self, "no internet on this machine — waiting for it")
                while not internet_up():
                    if time.monotonic() > down:
                        raise last
                    time.sleep(random.uniform(15, 30))
                waits = -1
                continue
            if waits >= SLOW_SITE_RETRIES or not self.proxy_alive():
                raise last
            time.sleep(random.uniform(*SLOW_SITE_WAIT))

    def _verify_proxy(self):
        self.steady(super()._verify_proxy)

    def captcha(self):
        return self.steady(lambda: cap.solve(self.session))

    def api(self, method, path, body=None, page="/", headers=None, captcha=False, wait_limit=True):
        """One call like the site's fetch(): JSON envelope -> data, or DiscoverError.
        A slow site (timeout while the proxy itself answers), RATE_LIMITED, INTERSTELLAR_UNAVAILABLE and 5xx are
        waited out and tried again (the same submission_id, so the server counts a repeat once); a dead proxy
        is raised to process() which swaps it; an expired session raises SessionLost (sign in again)."""
        h = {"Referer": f"{SITE}{page}"}
        if method != "GET":
            h["Origin"] = SITE            # X-CSRFToken is added by BrowserSession
            pause(ACTION_GAP)
        h.update(headers or {})
        busy = 0
        while True:
            if captcha:
                h["X-Captcha-Token"] = self.captcha()
            kw = {"json": body} if body is not None else {}
            r = self.steady(lambda: self.session.request(method, API + path, headers=h, timeout=SITE_TIMEOUT, **kw))
            if r.status_code == 204:
                return None
            try:
                b = r.json()
            except ValueError:
                b = {"error": {"code": "BAD_RESPONSE", "message": f"HTTP {r.status_code}"}}
            if r.ok and b.get("success") and not b.get("error"):
                d = b.get("data")
                if isinstance(d, dict) and isinstance(b.get("meta"), dict):
                    d.setdefault("_meta", b["meta"])
                return d
            e = b.get("error") or {}
            err = DiscoverError(e.get("code") or "BAD_RESPONSE", e.get("message") or "", r.status_code,
                                e.get("details"))
            if err.code in ("SESSION_EXPIRED", "NOT_AUTHENTICATED") or r.status_code == 401:
                raise SessionLost(err.code)
            if err.code == "RATE_LIMITED" and not wait_limit:
                raise err
            transient = err.code in ("RATE_LIMITED", "INTERSTELLAR_UNAVAILABLE") or r.status_code >= 500
            if transient and busy < BUSY_RETRIES:
                busy += 1
                pause(RATE_LIMIT_WAIT if err.code == "RATE_LIMITED" else SLOW_SITE_WAIT)
                continue
            if err.code == "CAPTCHA_FAILED" and captcha and busy < 1:
                busy += 1
                continue
            raise err

    def get(self, path, page="/"):
        return self.api("GET", path, page=page)

    def post(self, path, body=None, page="/", **kw):
        return self.api("POST", path, body if body is not None else {}, page=page, **kw)

    # -- login / resume
    def login(self):
        self._derive_account()
        self._setup_session()
        self._verify_proxy()
        self.get("/me/")      # discover_device + csrftoken, as the page load does
        for i in range(CAPTCHA_RETRIES + 1):
            msg = self.post("/auth/siwe/message/", {"address": self.address})["message"]
            check_message(msg, SITE.partition("://")[2], self.address)
            sig = "0x" + Account.sign_message(encode_defunct(text=msg), private_key=self.account.key) \
                .signature.hex().removeprefix("0x")
            try:
                v = self.post("/auth/siwe/verify/", {"message": msg, "signature": sig},
                              headers={"X-Captcha-Token": self.captcha()})
                return v.get("player") or {}
            except DiscoverError as e:
                if e.code != "CAPTCHA_FAILED" or i == CAPTCHA_RETRIES:
                    raise

    def resume(self, token):
        """Saved Discover cookies -> the player, or None when the session is gone."""
        self._derive_account()
        self._setup_session()
        self._verify_proxy()
        for part in token.split(";"):
            name, _, value = part.strip().partition("=")
            if name:
                self.session.cookies.set(name, value, domain="discover.dachain.io")
        try:
            me = self.get("/me/")
        except SessionLost:
            return None
        if not me.get("has_live_session") or (me.get("wallet") or "").lower() != self.address.lower():
            return None
        return me

    def cookie_string(self):
        return "; ".join(f"{c.name}={c.value}" for c in self.session.cookies.jar
                         if "discover.dachain.io" in (c.domain or ""))


# ---------------------------------------------------------------- a Round

def merged_public(rd):
    """The Round's state as the site shows it: `public` is the starting state, every step and Round action
    adds its public_delta (in order; an action lands after the step `after_step`)."""
    pub = dict(rd.get("public") or {})
    steps = sorted(rd.get("steps") or [], key=lambda s: s.get("n", 0))
    acts = list(rd.get("round_actions") or [])
    for i, s in enumerate(steps):
        for a in [a for a in acts if a.get("after_step") == i]:
            pub.update(a.get("public_delta") or {})
        acts = [a for a in acts if a.get("after_step") != i]
        pub.update(s.get("public_delta") or {})
    for a in acts:
        pub.update(a.get("public_delta") or {})
    return pub


class Round:
    """A started Round: the solver reads .public and plays with step() / submit() / action()."""

    def __init__(self, ds, slug, data, detail):
        self.ds, self.slug, self.data, self.detail = ds, slug, data, detail
        self.page = f"/play/{slug}"
        self.answers = []          # answers of the steps, in order

    @property
    def id(self):
        return self.data["round_id"]

    @property
    def public(self):
        return self.data.get("public") or {}

    def _path(self, tail=""):
        return f"/games/{self.slug}/rounds/{self.id}/{tail}"

    def _post(self, tail, body):
        """POST into the Round. ROUND_NOT_ACTIVE / ENTROPY_PAUSED: the server paused the Round (idle tick, or the
        entropy source) -> unpause it as the player's page does and send the same move again (same submission_id)."""
        end = time.monotonic() + ROUND_PAUSE_MAX
        while True:
            try:
                return self.ds.post(self._path(tail), body, page=self.page)
            except DiscoverError as e:
                if e.code not in ("ROUND_NOT_ACTIVE", "ENTROPY_PAUSED"):
                    raise
                if not self.back_to_play(e, end) and tail == "submissions/" \
                        and self.data.get("status") in FINAL | {"submitted"}:
                    return self.data        # it did arrive, only its answer was lost
                if self.data.get("status") not in ("started", "sealing"):
                    raise

    def back_to_play(self, e, end):
        """The site answered "not active" to a move: wait a little, see what the Round is now, unpause it.
        True = it can go on; False = it is over or submitted; raises e when it stays paused past `end`."""
        if time.monotonic() > end:
            raise e
        time.sleep(random.uniform(8, 20))
        self.refresh()
        before = self.data.get("status")
        self.unpause()
        now = self.data.get("status")
        if "paused" in before and not getattr(self, "pause_told", False):
            self.pause_told = True
            say(self.ds, f"{self.slug}: the site paused the round ({before}), going on")
        if now in ("started", "sealing"):
            return True
        if now in FINAL | {"submitted"}:
            return False
        raise e

    def step(self, move):
        d = self._post("steps/", {"submission_id": str(uuid.uuid4()), "move": move})
        pub = dict(self.public)
        pub.update(d.get("public_delta") or {})
        self.data["public"] = pub
        self.answers.append(d.get("answer"))
        return d.get("answer") or {}

    def submit(self, submission):
        pause(THINK_GAP)
        d = self._post("submissions/", {"submission_id": str(uuid.uuid4()), "submission": submission})
        self.data = d
        d["public"] = merged_public(d)
        return d

    def action(self, action_id, tick=None):
        body = {"submission_id": str(uuid.uuid4()), "action_id": action_id}
        if tick is not None:
            body["tick"] = tick
        return self._post("actions/", body)

    def buy(self, action_id, tick=None):
        """An Extra / another Entry for QE during the Round; loads more QE when too little is aboard."""
        try:
            d = self.action(action_id, tick)
        except DiscoverError as e:
            if e.code not in ("ESCROW_INSUFFICIENT", "INSUFFICIENT_QE"):
                raise
            ensure_qe(self.ds, self.slug, self.ds.get(f"/games/{self.slug}/", page=self.page), 1)
            d = self.action(action_id, tick)
        if isinstance((d or {}).get("public_delta"), dict):
            self.data["public"] = {**self.public, **d["public_delta"]}
        elif tick is None:
            self.refresh()
        return d

    def refresh(self):
        self.data = self.ds.get(self._path(), page=self.page)
        self.data["public"] = merged_public(self.data)
        return self.data

    def resume_if_paused(self):
        """The site's games tick pauses an idle Round ("player_paused"); the player's page resumes it."""
        if self.data.get("status") == "player_paused":
            try:
                d = self.ds.post(self._path("resume/"), page=self.page)
                self.data = (d or {}).get("round") or d or self.data
            except DiscoverError as e:
                if e.code not in ("ENTROPY_PAUSED", "ROUND_NOT_ACTIVE"):
                    raise
            self.refresh()

    def unpause(self):
        """Paused by the platform (entropy source down) -> wait for it (ENTROPY_WAIT); paused for being idle
        -> resume. Returns when the Round can go on, or raises ENTROPY_PAUSED."""
        end = time.monotonic() + ENTROPY_WAIT
        while self.data.get("status") in ("platform_paused", "player_paused"):
            if self.data.get("status") == "player_paused":
                self.resume_if_paused()
                if self.data.get("status") != "player_paused":
                    continue
            if time.monotonic() > end:
                raise DiscoverError("ENTROPY_PAUSED", "the site's entropy source stayed paused")
            time.sleep(random.uniform(25, 40))
            self.refresh()

    def wait_final(self):
        """The server's replay of a submitted Round. Returns the Round; still "submitted" after
        VALIDATE_TIMEOUT -> returned as it is (the queue is slow, the next run looks again)."""
        try:
            return self.wait(lambda s: s in FINAL, VALIDATE_TIMEOUT)
        except DiscoverError as e:
            if e.code != "TIMEOUT" or self.data.get("status") != "submitted":
                raise
            return self.data

    def wait(self, until, timeout):
        """Poll (as the site does, poll_after_ms) until until(status) or timeout."""
        end = time.monotonic() + timeout
        while not until(self.data.get("status")):
            if time.monotonic() > end:
                raise DiscoverError("TIMEOUT", f"round {self.id} still {self.data.get('status')}")
            ms = ((self.data.get("_meta") or {}).get("poll_after_ms")) or 3000
            time.sleep(max(1.0, ms / 1000) + random.uniform(0, 1.0))
            self.refresh()
        return self.data


# ---------------------------------------------------------------- solvers

def spot_the_fake(r):
    """Two bit streams, one real (entropy) and one fake: human (flips too often), biased (too many ones) or
    pattern (repeats with period 4 + noise). Both streams are public: the stream that strays most from what
    random bits do is the fake. One lens is used (it is free) — the "One lens" achievement."""
    a, b = r.public["a"], r.public["b"]

    def oddness(s):
        n = len(s)
        zs = []
        ones = s.count("1")
        zs.append(abs(ones - n / 2) / (n / 4) ** 0.5)
        for lag in (1, 2, 3, 4):
            m = n - lag
            same = sum(s[i] == s[i + lag] for i in range(m))
            zs.append(abs(same - m / 2) / (m / 4) ** 0.5)
        return max(zs)

    real = "A" if oddness(a) < oddness(b) else "B"
    if not r.public.get("picked"):     # a Round taken up again may have its lens or its pick already
        if not r.public.get("lenses_used"):
            pause(THINK_GAP)
            r.step({"kind": "lens", "lens": random.choice(["ones", "flips", "pairs", "lags", "longest-run"])})
        pause(THINK_GAP)
        r.step({"kind": "pick", "side": real})
    r.submit({"pick": r.public.get("picked") or real})


def hashfall(r):
    """A disk of 2^k sectors with a published Merkle tree; one sector was changed by one character. Probe the
    left half of the window: it matches -> the change is on the right. One probe per halving = exactly the
    free probes ("Binary mind"); the avalanche warm-up first ("Avalanche")."""
    if not r.public.get("avalanches"):
        word = secrets.token_hex(3)
        r.step({"kind": "avalanche", "before": word, "after": word[:-1] + ("0" if word[-1] != "0" else "1")})
    last = len(r.public["tree"]) - 1
    while True:
        w = r.public["window"]
        if w["depth"] >= last:
            break
        pause(THINK_GAP)
        a = r.step({"kind": "probe", "depth": w["depth"] + 1, "index": 2 * w["index"]})
        if r.public.get("window") == w:   # older engine: move the window ourselves
            r.data["public"]["window"] = {"depth": w["depth"] + 1,
                                          "index": 2 * w["index"] + (1 if a.get("matches") else 0)}
    r.submit({"sector": r.public["window"]["index"]})


FROST_MAX_BATCHES = 8   # Frostline: batches tried for one letter (each abort pays one more Entry)


def frostline(r):
    """BB84 key for a letter. Send a batch of photons -> the matched bits; compare k of them (as many as the
    16 key bits leave); any error there means a sniffer (it garbles ~1/4 of the bits it measured) -> abort and
    pay a fresh batch ("entry" action); no error -> seal and send the letter with the key."""
    key = next((x["answer"]["key"] for x in r.data.get("steps") or []
                if (x.get("answer") or {}).get("kind") == "seal" and x["answer"].get("key")), None)
    if key:                              # taken up again: sealed already, only the answer is missing
        r.submit({"key": key})
        return
    for k_try in range(1, 2 * FROST_MAX_BATCHES + 1):
        batch = r.public.get("batch")
        if not batch or batch.get("checked") is not None:    # else: taken up again with a batch already sent
            if r.public.get("batches_paid", 0) <= r.public.get("batches_sent", 0):
                r.buy("entry")
            pause(THINK_GAP)
            r.step({"kind": "send-batch"})
        pub = r.public
        cb, matched = pub["check_bits"], len(pub["batch"]["matched"])
        k = max(cb["min"], min(cb["max"], matched - pub["key_bits"]))
        pause(THINK_GAP)
        a = r.step({"kind": "check", "k": k})
        # on the last levels half of the batches look bad: after FROST_MAX_BATCHES the letter goes out anyway
        if not a.get("key_short") and (a.get("errors", 0) == 0 or k_try >= FROST_MAX_BATCHES):
            pause(THINK_GAP)
            s = r.step({"kind": "seal"})
            r.submit({"key": s.get("key")})
            return
        pause(THINK_GAP)
        r.step({"kind": "abort"})
    raise DiscoverError("NO_CLEAN_BATCH", "every batch was too short for the key")


def two_time_pad(r):
    """Two 12-letter phrases under one pad: c1 XOR c2 = m1 XOR m2, and the phrases are the list in the balance,
    so exactly one pair fits. Which of them is message 1 cannot be told: a wrong answer may be corrected.
    The shared pad (c1 XOR m1) is sent too: "The pad itself"."""
    c1, c2 = (bytes.fromhex(c) for c in r.public["ciphertexts"])
    phrases = [p.encode() for p in json.loads(r.detail["balance"]["raw"])["phrases"]]

    def xor(a, b):
        return bytes(x ^ y for x, y in zip(a, b))

    fits = [m1 for m1 in phrases if xor(xor(c1, c2), m1) in phrases]
    if not fits:
        raise DiscoverError("NO_PHRASES", "no pair of listed phrases fits")
    random.shuffle(fits)
    for m1 in fits:
        time.sleep(random.uniform(8, 20))        # reading and sliding the words
        pad = xor(c1, m1).hex()
        d = r.submit({"pad": pad, "shared_pad": pad})
        v = d.get("verdict") or {}
        if d.get("status") != "started" or v.get("is_final") or v.get("is_win"):
            return
    raise DiscoverError("NOT_SOLVED", "both orders of the phrases were refused")


def seal_desk(r):
    """Signed orders: an envelope key that is not the sender's registered one = an impostor (free to see). Among
    the others the shift holds a known number of orders changed after signing: each is checked by its signature
    until the rest follows from the count."""
    pub = r.public
    mix = json.loads(r.detail["balance"]["raw"])["shift_mix"]
    reg = {x["sender"]: x["fingerprint"] for x in pub["registry"]}
    own_key = [reg.get(o["sender"]) == o["fingerprint"] for o in pub["orders"]]
    exact = own_key.count(False) == mix["wrong-key"]      # the count is only relied on when the rest of it holds
    known = {}                                            # order -> genuine?
    for s in sorted(r.data.get("steps") or [], key=lambda s: s["n"]):
        a = s.get("answer") or {}
        if a.get("kind") == "verify":
            known[a["order"]] = a["valid"]
        elif a.get("kind") == "decide":
            known[a["order"]] = a["type"] == "genuine"
    for i in range(pub["decided"], len(own_key)):
        if not own_key[i]:
            known[i] = False
        elif i not in known:
            left = [j for j in range(len(own_key)) if own_key[j] and j not in known]
            bad = mix["tampered"] - sum(own_key[j] and known[j] is False for j in known)
            if exact and bad <= 0:
                known[i] = True
            elif exact and bad >= len(left):
                known[i] = False
            else:
                p = r.public
                if p["checks_used"] >= p["free_checks"] + p["extra_checks"]:
                    if p["extra_checks"] < p["max_extra_checks"]:
                        r.buy("extra-check")
                p = r.public
                if p["checks_used"] < p["free_checks"] + p["extra_checks"]:
                    pause(THINK_GAP)
                    known[i] = bool(r.step({"kind": "verify", "order": i}).get("valid"))
                else:
                    known[i] = False       # out of checks: a rejected genuine order costs least
        pause(THINK_GAP)
        r.step({"kind": "decide", "order": i, "choice": "accept" if known[i] else "reject"})
    r.refresh()
    moves = [s["move"] for s in sorted(r.data.get("steps") or [], key=lambda s: s["n"])]
    r.submit({"decisions": [m["choice"] for m in moves if m.get("kind") == "decide"]})


CAVE_CALLS = 7          # Proof Cave: passed calls before a prover is trusted (a bluffer gets there 1 time in 128)


def proof_cave(r):
    """A bluffer passes each call with chance 1/2: call until it is caught or has passed enough calls. The first
    prover to be trusted gets the calls of the "Ten rounds" achievement. An extra call costs 1 QE."""
    ten = json.loads(r.detail["balance"]["raw"])["ten_rounds_calls"]
    while r.public["current"] < r.public["provers_per_session"]:
        i = r.public["current"]
        trusted = any(not c and k >= ten for c, k in zip(r.public["caught"][:i], r.public["calls"][:i]))
        goal = min(CAVE_CALLS if trusted else ten, r.public["max_calls_per_prover"])
        while not r.public["caught"][i] and r.public["calls"][i] < goal:
            p = r.public
            if p["calls_used"] >= p["free_calls"] + p["extra_calls"]:
                if p["extra_calls"] >= p["max_extra_calls"]:
                    break
                r.buy("extra-call")
            r.step({"kind": "call", "prover": i, "side": random.choice("LR")})
        pause(THINK_GAP)
        r.step({"kind": "verdict", "prover": i, "choice": "accuse" if r.public["caught"][i] else "trust"})
    r.refresh()
    moves = [s["move"] for s in sorted(r.data.get("steps") or [], key=lambda s: s["n"])]
    r.submit({"verdicts": [m["choice"] for m in moves if m.get("kind") == "verdict"]})


ONCE_REPLY_WAIT = 120     # s: DAC's answer to the resent transaction


def once(r):
    """The signed transaction DAC already accepted is sent again: DAC refuses it, its nonce is used. The prediction
    is that refusal ("Called it"); the answer is the account nonce DAC holds now, the one it would accept next."""
    page, base = r.page, f"/games/once/rounds/{r.id}/replays/"
    r.ds.get("/games/once/transaction/", page=page)          # the page shows the transaction first
    try:
        rep = (r.ds.get(base, page=page) or {}).get("replay")  # sent before a break?
    except DiscoverError:
        rep = None
    if not rep or rep.get("status") in ("unreachable", "timed_out"):
        time.sleep(random.uniform(6, 15))
        rep = r.ds.post(base, {"prediction": "refused-nonce-used"}, page=page, captcha=True)
    end = time.monotonic() + ONCE_REPLY_WAIT
    while rep.get("status") == "pending" and time.monotonic() < end:
        time.sleep(random.uniform(1, 2))
        rep = r.ds.get(f"{base}{rep['replay_id']}/", page=page)
    if rep.get("status") != "replied" or rep.get("classification") != "rejected" or rep.get("account_nonce") is None:
        raise DiscoverError("ONCE_NO_REPLY", f"DAC did not refuse it ({rep.get('status')}, {rep.get('classification')})")
    pause(THINK_GAP)
    r.submit({"next_nonce": str(rep["account_nonce"])})


# ---------------------------------------------------------------- sim games (run the site's sim in Node)

HERE = os.path.dirname(os.path.abspath(__file__))
SIM_JS = os.path.join(HERE, "discover_sim.js")
SIM_DIR = os.path.join(HERE, "discover_sims")   # the site's sim modules (content-hashed names, kept between runs)
SIM_TIMEOUT = 60
SEGMENT_RELEASE_TIMEOUT = 300   # s: a segment's seed comes from a later DAC block


class SimAssets:
    """The site's sim modules: index.html -> index-*.js -> lazy-*.js -> sims-*.js lists, per "slug/version",
    the module file and the chunks it imports; they are downloaded once into SIM_DIR."""

    def __init__(self):
        self.lock, self.table = threading.Lock(), None

    def _fetch(self, session, name):
        p = os.path.join(SIM_DIR, name)
        if not os.path.exists(p):
            r = session.get(f"{SITE}/assets/{name}", timeout=config.API_TIMEOUT,
                            headers={"Accept": "*/*", "Sec-Fetch-Dest": "script", "Referer": f"{SITE}/"})
            r.raise_for_status()
            with open(p + ".tmp", "wb") as f:
                f.write(r.content)
            os.replace(p + ".tmp", p)
        with open(p, encoding="utf-8") as f:
            return f.read()

    def _load_table(self, session):
        import re
        os.makedirs(SIM_DIR, exist_ok=True)
        page = session.get(f"{SITE}/", timeout=config.API_TIMEOUT,
                           headers={"Accept": "text/html", "Sec-Fetch-Dest": "document"}).text
        index = re.search(r'/assets/(index-[\w-]+\.js)', page).group(1)
        r = session.get(f"{SITE}/assets/{index}", timeout=config.API_TIMEOUT, headers={"Accept": "*/*"})
        lazy = re.search(r'assets/(lazy-[\w-]+\.js)', r.text).group(1)
        sims = re.search(r'assets/(sims-[\w-]+\.js)', self._fetch(session, lazy)).group(1)
        text = self._fetch(session, sims)
        deps = re.findall(r'"assets/([\w.-]+\.js)"', text.split("])))", 1)[0])
        table = {}
        for slug, ver, mod, idx in re.findall(
                r'"\./([a-z0-9-]+)/sim/v(\d+)/index\.ts":\(\)=>\w+\(\(\)=>import\(`\./([\w.-]+\.js)`\),'
                r'__vite__mapDeps\(\[([\d,]+)\]\)', text):
            files = [deps[int(i)] for i in idx.split(",")]
            table[f"{slug}/{ver}"] = {"module": mod, "files": files,
                                      "rng": next((f for f in files if f.startswith("rng-")), None)}
        return table

    def get(self, session, slug, version):
        with self.lock:
            key = f"{slug}/{version}"
            if self.table is None or key not in self.table:
                self.table = self._load_table(session)
            entry = self.table.get(key)
            if entry is None:
                raise DiscoverError("SIM_VERSION_UNAVAILABLE", key)
            for f in [entry["module"], *entry["files"]]:
                self._fetch(session, f)
            return entry


sim_assets = SimAssets()
_sim_slots = threading.BoundedSemaphore(max(1, os.cpu_count() or 1))   # the planner loads the CPU


def run_sim(payload):
    import shutil
    import subprocess
    node = shutil.which(config.CAP_NODE) or config.CAP_NODE
    env = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" and os.environ.get("SYSTEMROOT") else {}
    with _sim_slots:
        p = _run_node(subprocess, node, env, payload)
    if p.returncode != 0:
        raise DiscoverError("SIM_FAILED", p.stderr.decode(errors="replace").strip()[-400:])
    return json.loads(p.stdout)


def _run_node(subprocess, node, env, payload):
    return subprocess.run([node, "--permission", f"--allow-fs-read={SIM_JS}", f"--allow-fs-read={SIM_DIR}",
                        SIM_JS], input=json.dumps({**payload, "dir": SIM_DIR}).encode(), capture_output=True,
                       env=env, timeout=SIM_TIMEOUT, cwd=HERE)


UNITS_PER_ROUND = {"byte-angler": 5, "nonce-dice": 10}   # daily units spent inside one Round


def sim_mode(r):
    """Nonce Dice: a pool wins far more blocks (any member's HIT) and wins the player's own HITs just as solo
    does; solo only for the "Solo hero" achievement once a block has been won.
    Teleport Relay: "daredevil" (fast sends only, ~1 mission in 5 stays perfect) for the first mission of the day
    while that achievement is missing; otherwise checked sends (2 QE each, ~9 missions in 10 won)."""
    earned = {a["id"] for a in r.detail.get("achievements") or [] if a.get("earned")}
    if r.slug == "teleport-relay":
        lim = (r.detail.get("limits_left") or [{}])[0]
        first_today = lim.get("left") is not None and lim.get("left") >= lim.get("limit", 0)
        return "daredevil" if "daredevil" not in earned and first_today else "checked"
    if r.slug != "nonce-dice":
        return None
    return "solo" if "first-block" in earned and "solo-hero" not in earned else "pool"    # Games whose daily limit counts units inside a Round (casts of a trip)


def units_left(r):
    return rounds_left(r.ds.get(f"/games/{r.slug}/", page=r.page))


def used_acts(closed):
    return {x["n"] for s in closed for x in s.get("input_slice") or [] if "action_id" in x}


def _released(seg):
    return seg.get("released_at") is not None if seg.get("salt_block") is None else seg.get("seed") is not None


def play_sim(r):
    """A sim Game: segment by segment, as the site's player does. The released segment (its seed comes from a
    DAC block) is entered in the site's own sim; the strategy (discover_sim.js) chooses the inputs; the
    segment is closed with its inputs after it has really lasted ticks * tick_ms; at the end the whole Round
    is replayed locally and submitted with its input log and the replay's verdict (the server replays it too)."""
    shape = r.detail["sim"]
    balance = r.detail["balance"]["raw"]
    entry = r.ds.steady(lambda: sim_assets.get(r.ds.session, r.slug, r.data["engine_version"]))
    loadout = r.data.get("sim_loadout") or {}
    view = None
    known = dict(seeds.get(r.id) or {})     # n -> seed: the server may hide a closed segment's seed later

    def remember():
        for s in r.data.get("segments") or []:
            if s.get("seed") and known.get(str(s["n"])) != s["seed"]:
                known[str(s["n"])] = s["seed"]
                seeds.set(r.id, dict(known))

    def seed_of(s):
        return s.get("seed") or known.get(str(s["n"]))

    paused_end = None
    while True:
        r.unpause()
        remember()
        segs = sorted(r.data.get("segments") or [], key=lambda s: s["n"])
        closed = [s for s in segs if s.get("closed")]
        if len(closed) >= shape["segments"]:
            break
        cur = segs[len(closed)]
        end = time.monotonic() + SEGMENT_RELEASE_TIMEOUT
        while not _released(cur):
            if time.monotonic() > end:
                raise DiscoverError("TIMEOUT", f"segment {cur['n']} not released")
            time.sleep(2 + random.random())
            r.refresh()
            r.unpause()
            remember()
            cur = sorted(r.data["segments"], key=lambda s: s["n"])[len(closed)]
        lost = [s["n"] for s in closed if s.get("salt_block") is not None and not seed_of(s)]
        if lost:
            raise DiscoverError("SEED_UNKNOWN", f"no seed for closed segment(s) {lost}")
        started = time.monotonic()
        plan = run_sim({"op": "plan", "module": entry["module"], "rng": entry["rng"], "slug": r.slug,
                        "balance": balance, "loadout": loadout, "max_ticks": shape["max_ticks_per_segment"],
                        "closed": [{"seed": seed_of(s), "ticks": s.get("ticks") or 0,
                                    "slice": s.get("input_slice") or []} for s in closed],
                        "cur": {"n": cur["n"], "seed": seed_of(cur)},
                        "units_left": units_left(r) if r.slug in UNITS_PER_ROUND else 0,
                        "mode": sim_mode(r),
                        "acts": [a for a in r.data.get("round_actions") or [] if a.get("n") not in used_acts(closed)]})
        view = plan.get("view")
        acts = plan.get("acts") or ([plan["act"]] if plan.get("act") else [])
        for act in sorted(acts, key=lambda a: a["tick"]):   # paid actions: each at its moment, then logged
            time.sleep(max(0.0, act["tick"] * shape["tick_ms"] / 1000 - (time.monotonic() - started)))
            d = r.buy(act["action_id"], act["tick"])
            plan["slice"].append({"tick": act["tick"], "action_id": act["action_id"], "n": d["n"]})
        plan["slice"].sort(key=lambda x: x["tick"])
        lasted = plan["ticks"] * shape["tick_ms"] / 1000
        time.sleep(max(0.0, lasted - (time.monotonic() - started)) + random.uniform(0.1, 0.6))
        body = {"submission_id": str(uuid.uuid4()), "segment": cur["n"], "input_slice": plan["slice"],
                "ticks": plan["ticks"]}
        d = None
        for _ in range(10):
            try:
                d = r.ds.post(r._path("segments/"), body, page=r.page)
                break
            except DiscoverError as e:
                if e.code == "SEGMENT_TOO_EARLY":
                    time.sleep(((e.details or {}).get("wait_ms") or 2000) / 1000 + 0.3)
                    continue
                if e.code not in ("ROUND_NOT_ACTIVE", "ENTROPY_PAUSED", "SEGMENT_OUT_OF_ORDER"):
                    raise
                # the site paused the Round (or this segment is closed already): look again, plan it anew
                paused_end = paused_end or time.monotonic() + ROUND_PAUSE_MAX
                if not r.back_to_play(e, paused_end):
                    raise
                break
        else:
            raise DiscoverError("SEGMENT_TOO_EARLY", f"segment {cur['n']}")
        if d is None:
            continue                    # unpaused at the top of the loop, the segment is planned anew
        paused_end = None
        r.data = (d or {}).get("round") or d
        r.data["public"] = merged_public(r.data)
    remember()
    segs = sorted(r.data["segments"], key=lambda s: s["n"])[:shape["segments"]]
    replay = {"format": "discover.sim-replay.v1", "slug": r.slug, "sim_version": r.data["engine_version"],
              "balance": balance, "loadout": loadout, "progress": {},
              "seeds": [seed_of(s) for s in segs],
              "input_log": [{"ticks": s.get("ticks") or 0, "input_slice": s.get("input_slice") or []} for s in segs],
              "round_actions": r.data.get("round_actions") or [],
              "max_ticks_per_segment": shape["max_ticks_per_segment"]}
    claim = run_sim({"op": "claim", "module": entry["module"], "replay": replay})["verdict"]
    log = [x for s in segs for x in s.get("input_slice") or []]
    r.submit({"log": log, "claim": {"is_win": claim["is_win"], "score": claim["score"],
                                    "achievements": [str(a) for a in claim["achievements"]]}})
    r.sim_view = view
    r.claim = claim     # a sim Round has no verdict until the server's replay: ours stands for it meanwhile


def byzantine_bus(r):
    """7 nodes, exactly 2 liars, quorum 5. An honest node votes the truth (or gives no reply) to everyone, so with
    5+ YES votes at least 3 honest nodes said YES: the block is valid -> commit; fewer YES -> reject. Always right.
    Liars: every pair of nodes (and both truths) is tested against the votes and the echoes (what node j heard
    from node i: two honest nodes must agree); a node is flagged only when it is a liar in every pair that fits,
    so a flag is never wrong ("Clean record"); both found = "Sharp eye"."""
    p = r.public
    nodes, quorum, k = p["nodes"], p["quorum"], p["traitor_count"]
    votes = p["votes"]
    yes = sum(v == "yes" for v in votes)
    decision = "commit" if yes >= quorum else "reject"
    fits = []
    for liars in itertools.combinations(range(nodes), k):
        bad = set(liars)
        for truth in ("yes", "no"):
            if any(i not in bad and votes[i] not in (truth, "none") for i in range(nodes)):
                continue
            if any(i not in bad and e["from"] not in bad and e.get("said") not in (votes[i], "none", None)
                   and votes[i] != "none" for i in range(nodes) for e in p["echoes"][i]):
                continue
            seen = {x.get("node"): x.get("result") for x in p.get("inspections") or []}
            if any(seen.get(i) == ("liar" if i not in bad else "honest") for i in range(nodes)):
                continue
            fits.append(bad)
    flags = sorted(set.intersection(*fits))[:p.get("max_flags", k)] if fits else []
    if not p.get("done"):
        pause(THINK_GAP)
        r.step({"kind": "verdict", "flags": flags, "decision": decision})
    r.submit({"flags": flags, "decision": decision})


SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def bad_dice(r):
    """Two ECDSA (secp256k1) signatures share r = the same nonce k: k = (z1 - z2) / (s1 - s2) and the key
    d = (s1*k - z1) / r (mod n). The key is checked against the board's public key (a low-s normalised s is
    tried negated too). Typed by hand with the nonce: no guided steps, Hint, More or Tool -> "Pen and Paper",
    "Bad Dice", "Five Keys"."""
    from eth_keys import keys
    p, n = r.public, SECP256K1_N
    z1, z2 = (int(h, 16) for h in p["message_hashes"])
    rr, s1, s2 = int(p["r"], 16), int(p["s1"], 16), int(p["s2"], 16)
    for a, b in ((s1, s2), (s1, n - s2), (n - s1, s2), (n - s1, n - s2)):
        if (a - b) % n == 0:
            continue
        k = (z1 - z2) * pow(a - b, -1, n) % n
        d = (a * k - z1) * pow(rr, -1, n) % n
        if d and keys.PrivateKey(d.to_bytes(32, "big")).public_key.to_compressed_bytes().hex() == p["public_key"].lower():
            break
    else:
        raise DiscoverError("NO_KEY", "the signatures give no key matching the public key")
    pause((8, 20))     # typing two 64-digit numbers takes a while
    r.submit({"private_key": f"{d:064x}", "nonce": f"{k:064x}"})


SOLVERS = {
    "bad-dice-stolen-key": bad_dice,
    "byzantine-bus": byzantine_bus,
    "teleport-relay": play_sim,
    "spot-the-fake": spot_the_fake,
    "hashfall": hashfall,
    "frostline": frostline,
    "collapse-bricks": play_sim,
    "cryo-keeper": play_sim,
    "twin-pins": play_sim,
    "contract-vault": play_sim,
    "two-time-pad": two_time_pad,
    "seal-desk": seal_desk,
    "proof-cave": proof_cave,
    "byte-angler": play_sim,
    "mempool-rush": play_sim,
    "nonce-dice": play_sim,
    "once": once,
}
EXTRAS_QE = {"proof-cave": 25, "seal-desk": 5, "teleport-relay": 10}      # QE loaded per Round on top of the Entry (unused QE comes back)


# ---------------------------------------------------------------- one Game

_games_cache = {"at": 0.0, "games": None}
_games_lock = threading.Lock()


def live_games(ds):
    with _games_lock:
        if _games_cache["games"] is None or time.monotonic() - _games_cache["at"] > GAMES_TTL:
            _games_cache["games"] = ds.get("/games/").get("games") or []
            _games_cache["at"] = time.monotonic()
        return [g for g in _games_cache["games"] if g.get("playable") and not g.get("paused")
                and g.get("availability") not in ("coming_soon", "maintenance")]   # "live", "new"


def rounds_left(detail):
    lim = [x for x in detail.get("limits_left") or [] if "extra" not in f"{x.get('unit')}"]
    return min((x.get("left", 0) for x in lim), default=99)


def open_escrow(detail, currency="QE"):
    for e in detail.get("escrows") or []:
        if e.get("currency") == currency and e.get("utc_day") == utc_day() and e.get("status") == "open":
            return e
    return None


def ensure_qe(ds, slug, detail, rounds):
    """Load the Entries (and usual Extras) of `rounds` Rounds into the Game's escrow — only what is missing."""
    entry = int(detail.get("entry_qe") or 0)
    if entry <= 0 or detail.get("escrows") is None:
        return 0
    e = open_escrow(detail)
    have = int(e.get("left") or 0) if e else 0
    need = (entry + EXTRAS_QE.get(slug, 0)) * rounds - have
    if need <= 0:
        return 0
    d = ds.post(f"/games/{slug}/escrows/", {"submission_id": str(uuid.uuid4()), "currency": "QE", "amount": need},
                page=f"/play/{slug}", captcha=True)
    if (d.get("load") or {}).get("status") == "refused":
        raise DiscoverError("ESCROW_REFUSED", str(d.get("load")))
    return need


def answer_opening(ds, slug, intro):
    opts = [o["option_id"] for o in (intro or {}).get("opening_options") or []] or ["not-sure"]
    pause(THINK_GAP)
    ds.post(f"/games/{slug}/belief-answers/",
            {"submission_id": str(uuid.uuid4()), "phase": "opening", "answer": random.choice(opts)},
            page=f"/play/{slug}")


KNOWN_ANSWERS = {   # right closing answers seen on the site (DISCOVER_ANSWERS_FILE adds the ones learnt later)
    "byte-angler": "no",
    "collapse-bricks": "two-amplitudes",
    "contract-vault": "no",
    "cryo-keeper": "low-errors-and-correction",
    "frostline": "errors-on-checked-bits",
    "hashfall": "no-compare-or-guess",
    "mempool-rush": "fees-under-the-limit",
    "once": "no-nonce-used",
    "proof-cave": "no-convince-without-showing",
    "seal-desk": "no-proves-without-revealing",
    "spot-the-fake": "no-needs-a-physical-source",
    "twin-pins": "correlations-compared",
    "two-time-pad": "no-once",
}


def answer_closing(ds, slug, check):
    """Closing question: the known right answer first, else try the options one by one (a wrong one only
    shows a hint and lets you answer again). Returns (completed, option)."""
    opts = [o["option_id"] for o in (check or {}).get("options") or []]
    known = answers.get(slug) or KNOWN_ANSWERS.get(slug)
    order = ([known] if known in opts else []) + [o for o in opts if o != known]
    for opt in order:
        pause(THINK_GAP)
        d = ds.post(f"/games/{slug}/belief-answers/",
                    {"submission_id": str(uuid.uuid4()), "phase": "closing", "answer": opt}, page=f"/play/{slug}")
        if d.get("is_correct"):
            answers.set(slug, opt)
            return True, opt
    return False, None


def answer_pending(ds, slug, detail, out):
    """closing_pending: a won Round has been validated (maybe days later, with newer Rounds after it).
    GET reveal/ serves its closing question; the right answer completes the Game."""
    if out["completed"] or not detail.get("closing_pending"):
        return
    check = (ds.get(f"/games/{slug}/reveal/", page=f"/play/{slug}") or {}).get("closing_check")
    if check:
        out["completed"], _ = answer_closing(ds, slug, check)
        out["closed_now"] = out["completed"]
        say(ds, f"{slug}: closing question {'✔ game completed' if out['completed'] else '✘ no right answer'}")


_say_lock = threading.Lock()


def say(ds, msg):
    """Live progress line of one account (the summary line comes when the account is done)."""
    a = getattr(ds, "address", None) or ds.expected_address or "?"
    with _say_lock:
        print(f"    {time.strftime('%H:%M:%S')} {a[:6]}…{a[-4:]} | {msg}", flush=True)


def round_line(slug, rd):
    v = rd.get("verdict") or {}
    if rd.get("status") == "submitted":
        res = ("WIN" if v.get("is_win") else "lost") + " (server check pending)"
    elif rd.get("status") == "voided":
        res = "called off by the site, QE returned — playing on"
    elif rd.get("status") != "validated":
        res = f"⚠ {rd.get('status')} {rd.get('void_reason') or ''}".strip()
    else:
        res = "WIN" if v.get("is_win") else "lost"
    ach = [a.get("id") for a in rd.get("achievements") or []]
    return f"{slug}: {res}" + (f" +{','.join(ach)}" if ach else "")


def wait_entropy(ds):
    """The site's entropy source paused (no new Rounds anywhere): wait up to ENTROPY_WAIT, else ENTROPY_PAUSED."""
    end = time.monotonic() + ENTROPY_WAIT
    while True:
        st = ds.get("/entropy/status/")
        if st.get("state") == "available":
            return
        if time.monotonic() > end:
            raise DiscoverError("ENTROPY_PAUSED", f"the site's entropy source is paused ({st.get('reason')})")
        time.sleep(random.uniform(30, 50))


def start_round(ds, slug, body):
    """POST rounds/: tops up the QE aboard when it ran short (Frostline's aborts pay extra Entries) and waits
    out a paused entropy source and the site's limit on Rounds started in a row."""
    attempt, limited = 0, time.monotonic() + ROUND_LIMIT_MAX
    while True:
        try:
            return ds.post(f"/games/{slug}/rounds/", body, page=f"/play/{slug}", wait_limit=False)
        except DiscoverError as e:
            if e.code == "RATE_LIMITED" and time.monotonic() < limited:
                sec = random.uniform(*ROUND_LIMIT_WAIT)
                say(ds, f"{slug}: the site limits rounds in a row — next try in {sec / 60:.0f} min")
                time.sleep(sec)
                continue
            attempt += 1
            if attempt == 3:
                raise
            if e.code in ("ESCROW_INSUFFICIENT", "INSUFFICIENT_QE"):
                ensure_qe(ds, slug, ds.get(f"/games/{slug}/", page=f"/play/{slug}"), 1)
            elif e.code == "ENTROPY_PAUSED":
                wait_entropy(ds)
            else:
                raise


def play_round(ds, slug, detail):
    body = {"submission_id": str(uuid.uuid4()), "client_seed": secrets.token_hex(16)}
    noise = next((s for s in detail.get("settings") or [] if s.get("id") == "noise"), None)
    if noise:
        body["settings"] = {"noise": NOISE if NOISE in (noise.get("levels") or []) else noise.get("default")}
    ensure_qe(ds, slug, ds.get(f"/games/{slug}/", page=f"/play/{slug}"), 1)   # only loads when short
    r = Round(ds, slug, start_round(ds, slug, body), detail)
    r.wait(lambda s: s != "sealing", SEAL_TIMEOUT)
    r.unpause()
    if r.data.get("status") == "started":
        try:
            SOLVERS[slug](r)
        except DiscoverError:
            r.refresh()
            if r.data.get("status") != "voided":
                raise
            return r.data       # the site called the Round off (its entropy block was replaced) and gave the QE back
    elif r.data.get("status") not in FINAL | {"submitted"}:
        raise DiscoverError("ROUND_STUCK", f"round {r.id} is {r.data.get('status')}")
    return claimed(r, r.wait_final())


def claimed(r, rd):
    """A sim Round has no verdict until the server's replay: our own replay's result stands for it meanwhile."""
    claim = getattr(r, "claim", None)
    if rd.get("status") == "submitted" and not rd.get("verdict") and claim:
        rd["verdict"] = {"is_win": claim["is_win"], "is_final": True, "claimed": True}
        rd["achievements"] = rd.get("achievements") or [{"id": a} for a in claim["achievements"]]
    return rd


def play_game(ds, slug, intro, out):
    """Plays one Game for this account. Fills (and returns) the short summary dict `out`."""
    page = f"/play/{slug}"
    detail = ds.get(f"/games/{slug}/", page=page)
    answer_pending(ds, slug, detail, out)

    rid = detail.get("last_round_id")
    rd = ds.get(f"/games/{slug}/rounds/{rid}/", page=page) if rid else {}
    if rd.get("status") == "submitted":     # in the server's queue: nothing to do with it here
        if PLAY == 1 and not out["completed"] and (rd.get("verdict") or {}).get("is_win") is not False:
            say(ds, f"{slug}: the last round is still waiting for the server's check — next run")
            out["skip"] = "round awaiting validation"
            return out
    elif rd.get("status") in ("sealing", "started", "player_paused", "platform_paused"):
        # left unfinished (stopped or a proxy died mid-Round): finish it, the Entry is already paid
        r = Round(ds, slug, rd, detail)
        r.data["public"] = merged_public(rd)
        say(ds, f"{slug}: finishing an unfinished round ({rd.get('status')})")
        r.wait(lambda s: s != "sealing", SEAL_TIMEOUT)
        r.unpause()
        if r.data.get("status") == "started":
            try:
                SOLVERS[slug](r)
            except DiscoverError as e:
                out["resume_error"] = e.code
                say(ds, f"{slug}: could not finish it ({str(e)[:100]}) — leaving that round")
                try:   # as the site's "Leave": the Round ends as lost, new ones can start
                    ds.post(r._path("leave/"), page=page)
                except DiscoverError:
                    pass
                r.refresh()
        rd = claimed(r, r.data)
        if rd.get("status") != "voided":
            out["won" if (rd.get("verdict") or {}).get("is_win") else "lost"] += 1
        out["achievements"] += [a.get("id") for a in rd.get("achievements") or []]
        say(ds, round_line(slug, rd))
        detail = ds.get(f"/games/{slug}/", page=page)
        answer_pending(ds, slug, detail, out)
    completed = out["completed"]

    todo = [a["id"] for a in detail.get("achievements") or [] if not a.get("earned")]
    left = rounds_left(detail)
    if completed and (PLAY == 1 or (PLAY == 2 and not todo)):
        out["skip"] = "done"
        if PLAY == 2:
            say(ds, f"{slug}: ✔ fully closed (game + all achievements) — skipping")
        return out
    if PLAY == 2:
        out["todo"] = todo if completed else ["game"] + todo
        say(ds, f"{slug}: still to do — {', '.join(out['todo'])}")
    if left <= 0:
        out["skip"] = "no rounds left today"
        return out
    per = UNITS_PER_ROUND.get(slug, 1)
    plan = -(-left // per)
    if PLAY == 1:
        plan = min(plan, MAX_ROUNDS_FOR_WIN)

    if detail.get("opening_required"):
        answer_opening(ds, slug, intro)
    ensure_qe(ds, slug, detail, min(left, plan * per))

    k = voided = 0
    while k < plan:
        say(ds, f"{slug}: round {k + 1}/{plan}…")
        rd = play_round(ds, slug, detail)
        say(ds, round_line(slug, rd))
        if rd.get("status") == "voided":
            voided = out["voided"] = voided + 1
            detail = ds.get(f"/games/{slug}/", page=page)
            if rounds_left(detail) <= 0 or voided >= MAX_VOIDED:
                break
            continue
        k += 1
        won = rd.get("status") in ("validated", "submitted") and (rd.get("verdict") or {}).get("is_win") is True
        out["won" if won else "lost"] += 1
        if rd.get("status") == "submitted":
            out["unchecked"] = out.get("unchecked", 0) + 1
        elif rd.get("status") != "validated":
            out.setdefault("bad", []).append(f"{rd.get('status')}:{rd.get('void_reason')}")
        out["achievements"] += [a.get("id") for a in rd.get("achievements") or []]
        detail = ds.get(f"/games/{slug}/", page=page)
        answer_pending(ds, slug, detail, out)
        if rounds_left(detail) <= 0 or PLAY == 1 and (out["completed"] or won):
            break
        if PLAY == 2 and out["completed"] and all(a.get("earned") for a in detail.get("achievements") or []):
            break
    return out


def collect_badges(ds):
    """Collect every "ready" Badge. Needs X linked on Interstellar; the one-time permanence notice is
    acknowledged first, as the site's dialog does."""
    mine = ds.get("/me/badges/", page="/badges").get("badges") or []
    ready = [b["kind"] for b in mine if b.get("state") == "ready"]
    if not ready:
        return {"collected": [], "owned": sum(b.get("state") == "minted" for b in mine)}
    st = ds.get("/me/standing/", page="/badges")
    if st.get("x_linked") is False:
        return {"collected": [], "ready": len(ready), "error": "X_NOT_LINKED"}
    me = ds.get("/me/", page="/badges")
    if not me.get("permanence_acknowledged"):
        ds.post("/me/permanence-ack/", {"notice_version": 1}, page="/badges")
    def collect(kinds):
        try:
            ds.post("/me/badges/collect/", {"kinds": kinds}, page="/badges")
        except DiscoverError as e:
            if e.code != "BADGE_ALREADY_COLLECTED":
                raise
            if len(kinds) > 1:      # one of them went through earlier (a lost answer): the rest one by one
                for k in kinds:
                    collect([k])

    try:
        collect(ready)
    except DiscoverError as e:
        say(ds, f"badges: {e.code} ({len(ready)} ready)")
        return {"collected": [], "ready": len(ready), "error": e.code}
    say(ds, f"🏅 collected {len(ready)} badge(s)")
    return {"collected": ready}


def merge_game(old, new):
    """Results of one Game over several tries of the account (a proxy swap starts the account again)."""
    if not old:
        return new
    out = {**new, "won": old["won"] + new["won"], "lost": old["lost"] + new["lost"],
           "achievements": old["achievements"] + new["achievements"],
           "closed_now": bool(old.get("closed_now") or new.get("closed_now"))}
    if out["won"] or out["lost"] or out["closed_now"]:
        out.pop("skip", None)
    return out


def discover_job(ds, games=None):
    """Every live Game with a solver, then the Badges. `games` keeps the results of an earlier try."""
    arc = ds.get("/arc-map/", page="/path")
    info = {g["slug"]: g for act in arc.get("acts") or [] for g in act.get("games") or []}
    games, skipped = games if games is not None else {}, []
    for g in live_games(ds):
        slug = g["slug"]
        if GAMES and slug not in GAMES:
            continue
        if slug not in SOLVERS:
            skipped.append(slug)
            continue
        res = {"won": 0, "lost": 0, "achievements": [], "completed": bool((info.get(slug) or {}).get("completed"))}
        try:
            play_game(ds, slug, (info.get(slug) or {}).get("intro"), res)
        except DiscoverError as e:
            res.update(error=e.code, msg=str(e)[:200])
            say(ds, f"{slug}: ⚠ {str(e)[:150]}")
        games[slug] = merge_game(games.get(slug), res)
        if res.get("error") == "ENTROPY_PAUSED":   # no Game can start a Round now: the rest waits for next run
            say(ds, "the site's entropy source is paused — other games next run")
            break
    badges = collect_badges(ds) if BADGES else None
    bal = ds.get("/me/balances/")
    return {"games": games, "no_solver": skipped, "badges": badges, "qe": bal.get("qe"), "e": bal.get("e")}


# ---------------------------------------------------------------- accounts

def process(n, proxy, seed, address, token, pool, results, store):
    time.sleep(random.uniform(0, START_SPREAD) if n < THREADS else random.uniform(0.5, 3))
    last_error = None
    games = {}     # kept across tries: a proxy swap mid-run does not lose what was played before it
    relogins = 0
    attempt = 0
    while attempt < config.MAX_PROXY_ATTEMPTS:
        attempt += 1
        if not proxy or proxy.strip().lower() == "noproxy":
            proxy = pool.take()
            if not proxy:
                last_error = (f"{last_error} — " if last_error else "") + "no spare proxies left"
                break
            store.update(address, proxy, token)   # saved right away: it is gone from Proxy.txt
        try:
            ds = DiscoverSession(seed_phrase=seed, expected_address=address, proxy=proxy, verbose=False)
            saved = sessions.get(address.lower())
            via = "session"
            if not (saved and ds.resume(saved)):
                via = "login"
                ds.login()
            sessions.set(address.lower(), ds.cookie_string())
            say(ds, f"signed in ({via}), proxy {ds.geo.get('ip') if ds.geo else '?'}")
            rec = {"ok": True, "address": ds.address, "via": via, "proxy": proxy, "tries": attempt,
                   **discover_job(ds, games)}
            sessions.set(address.lower(), ds.cookie_string())
            results.write(rec)
            return rec
        except SessionLost as e:   # the site ended the session mid-run: sign in again, same proxy
            relogins += 1              # resume() checks the saved session again before a new login
            last_error = f"session lost: {e}"
            if relogins <= 2:
                attempt -= 1
            continue
        except PROXY_FAIL_EXCEPTIONS as e:
            if not internet_up():
                rec = {"ok": False, "address": address, "error": f"net down: {type(e).__name__}"}
                results.write(rec)
                return rec
            last_error = f"proxy dead ({attempt}/{config.MAX_PROXY_ATTEMPTS}): {e}"
            proxy = None
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            break
    rec = {"ok": False, "address": address, "error": last_error, "proxy": proxy, "games": games}
    results.write(rec)
    return rec


def _describe(res):
    if not res.get("ok"):
        return f"FAIL {res.get('error')}"
    parts = [f"{res.get('via')}✓"]
    gs = res.get("games") or {}
    if PLAY == 2 and gs:
        parts.append(f"closed {sum(g.get('skip') == 'done' for g in gs.values())}/{len(gs)}")
    for slug, g in gs.items():
        played = g["won"] + g["lost"]
        if not played and not g.get("error"):
            if g.get("closed_now"):
                parts.append(f"{slug}: ✔ completed")
            continue
        t = f"{slug}:" + (f" {g['won']}W/{g['lost']}L" if played else "") + (" ✔" if g.get("completed") else "")
        if g.get("achievements"):
            t += " +" + ",".join(sorted(set(g["achievements"])))
        if g.get("bad"):
            t += " (" + ",".join(g["bad"]) + ")"
        if g.get("error"):
            t += f" ⚠ {g['error']}"
        parts.append(t)
    b = res.get("badges") or {}
    if b.get("collected"):
        parts.append(f"🏅 {len(b['collected'])} badge(s)")
    elif b.get("error"):
        parts.append(f"badges: {b['error']} ({b.get('ready')} ready)")
    parts.append(f"QE {res.get('qe')}")
    return " | ".join(parts)


def main():
    store, source = open_store()
    try:
        wallets = store.wallets()
        pool = ProxyPool(config.PROXY_FILE)
        results = Results(RESULTS_FILE)
        todo = [w for n, w in enumerate(wallets, 1) if not ACCOUNTS or n in ACCOUNTS]
        random.shuffle(todo)
        print(f"[*] {len(wallets)} accounts in {source} | solvers: {', '.join(SOLVERS)}")
        print(f"[*] {pool.remaining()} spare proxies | {THREADS} workers | PLAY={PLAY} -> {RESULTS_FILE}\n")
        ok = fail = done = 0
        ex = ThreadPoolExecutor(max_workers=THREADS)
        try:
            futs = {ex.submit(process, n, p, s, a, t, pool, results, store): a
                    for n, (i, p, s, a, t) in enumerate(todo)}
            for fut in as_completed(futs):
                addr, done = futs[fut], done + 1
                res = fut.result()
                ok, fail = ok + bool(res.get("ok")), fail + (not res.get("ok"))
                print(f"  [{done}/{len(todo)}] {addr} | {_describe(res)}", flush=True)
        except KeyboardInterrupt:
            print("\n[*] Stopping: finishing accounts already in progress...")
            ex.shutdown(wait=True, cancel_futures=True)
            raise
        ex.shutdown(wait=True)
        print(f"\n[*] DONE — OK: {ok}  FAIL: {fail}  spare proxies left: {pool.remaining()}")
    finally:
        store.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n[*] Stopped (results in {RESULTS_FILE})")
        sys.exit(0)
