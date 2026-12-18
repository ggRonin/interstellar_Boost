#!/usr/bin/env python3
"""
Interstellar SIWE Login
Authorizes a wallet from Boost.txt on interstellar.dachain.io using
Sign-In With Ethereum (nonce -> personal_sign -> verify), exactly mirroring
the flow captured from the live site's network tab.
"""

import re
import sys
from datetime import datetime, timedelta, timezone

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from curl_cffi import CurlOpt, requests
from eth_account import Account
from eth_account.messages import encode_defunct

import cap
import config
import fingerprint

Account.enable_unaudited_hdwallet_features()


def proxy_url(proxy: str) -> str:
    """Proxy from the files -> URL for requests. Accepted:
        user:pass@host:port              -> http://user:pass@host:port
        host:port:user:pass              -> http://user:pass@host:port
        user:pass:host:port              -> http://user:pass@host:port
        host:port                        -> http://host:port
        http:// / https:// / socks5:// / socks5h:// + any of the above (socks is built into curl)"""
    p = proxy.strip()
    scheme, sep, rest = p.partition("://")
    if not sep:
        scheme, rest = "http", p
    if "@" not in rest:
        parts = rest.split(":")
        if len(parts) == 4:
            if parts[1].isdigit():                    # host:port:user:pass
                rest = f"{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
            elif parts[3].isdigit():                  # user:pass:host:port
                rest = f"{parts[0]}:{parts[1]}@{parts[2]}:{parts[3]}"
    return f"{scheme.lower()}://{rest}"


GREASE_CHARS = " (:-./);=?_"
GREASE_VERSIONS = ["8", "99", "24"]
GREASE_ORDERS = [(0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0)]


def chrome_now() -> int:
    """Today's stable Chrome major: from the official release list (cached a day), else counted from a date."""
    return fingerprint.chrome_now()


def sec_ch_ua(brand: str, v: int) -> str:
    """Sec-CH-UA exactly as Chrome builds it: the GREASE brand and the order depend on the major version."""
    grease = f"Not{GREASE_CHARS[v % 11]}A{GREASE_CHARS[(v + 1) % 11]}Brand"
    slots = [None] * 3
    for pos, item in zip(GREASE_ORDERS[v % 6], [(grease, GREASE_VERSIONS[v % 3]), ("Chromium", v), (brand, v)]):
        slots[pos] = item
    return ", ".join(f'"{b}";v="{ver}"' for b, ver in slots)


def browser(address: str, country: str = None) -> dict:
    """The wallet's own browser (Chrome or Edge on Windows), the same on every run: drawn from the address.
    Most are on the latest version, some a version or two behind; it updates with time like a real one.
    The language follows the proxy's country when it is known (fingerprint.language)."""
    edge = fingerprint.is_edge(address)
    v = fingerprint.browser_major(address)
    ua = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{v}.0.0.0 Safari/537.36"
    if edge:
        ua += f" Edg/{v}.0.0.0"
    return {"User-Agent": ua, "Sec-CH-UA": sec_ch_ua("Microsoft Edge" if edge else "Google Chrome", v),
            "Accept-Language": fingerprint.language(address, country)}


def page_profile(address: str, tz: str = None) -> dict:
    """What the captcha's instrumentation script sees besides the headers: the device + full versions + tz."""
    edge = fingerprint.is_edge(address)
    v = fingerprint.browser_major(address)
    chromium = fingerprint.full_version("chrome", v, address)
    return {**fingerprint.device(address), "timeZone": tz,
            "fullVersion": fingerprint.full_version("edge", v, address) if edge else chromium,
            "chromiumFullVersion": chromium}


SESSION_OVER = ("NOT_AUTHENTICATED", "SESSION_EXPIRED")   # the site's own words: sign in again


def check_message(message: str, domain: str, address: str):
    """Sign only a login to this very site with this very wallet: the text (or parts of it) comes from the server."""
    lines = message.split("\n")
    if lines[0] != f"{domain} wants you to sign in with your Ethereum account:":
        raise RuntimeError(f"not signed: the message is not for {domain}: {lines[0][:100]!r}")
    if len(lines) < 2 or lines[1].lower() != address.lower():
        raise RuntimeError("not signed: the message is for another wallet")


class BrowserSession(requests.Session):
    """curl_cffi session that sends requests like the site's fetch() in Chrome: TLS/HTTP2 of
    config.IMPERSONATE, Chrome's header order, Content-Type and Origin only on requests with a body.
    Non-GET requests to the account's own site carry the current CSRF cookie in X-CSRFToken (no cookie yet ->
    it is fetched first); other hosts (the captcha server) never get it."""

    site = config.BASE_URL                          # discover.py: its own site
    csrf_url = f"{config.API_BASE}/auth/csrf/"      # a GET that sets the csrftoken cookie

    def __init__(self):
        super().__init__(impersonate=config.IMPERSONATE, default_headers=False,
                         curl_options={CurlOpt.HTTPHEADER_ORDER: ",".join(config.HEADER_ORDER)})

    def request(self, method, url, headers=None, **kw):
        if method.upper() not in ("GET", "HEAD"):
            headers = {**config.BODY_HEADERS, **(headers or {})}
            if url.startswith(self.site + "/"):
                if not self.cookies.get("csrftoken"):
                    super().request("GET", self.csrf_url, timeout=config.API_TIMEOUT)
                headers = {k: v for k, v in headers.items() if k.lower() != "x-csrftoken"}
                if self.cookies.get("csrftoken"):
                    headers["X-CSRFToken"] = self.cookies.get("csrftoken")
        kw.setdefault("accept_encoding", "gzip, deflate, br, zstd")
        return super().request(method, url, headers=headers, **kw)


class SiweSession:
    """Handles wallet derivation, proxy setup and the SIWE auth handshake."""

    def __init__(self, seed_phrase: str, expected_address: str, proxy: str = None, verbose: bool = True):
        self.seed_phrase = seed_phrase
        self.expected_address = expected_address
        self.proxy = proxy
        self.verbose = verbose
        self.session = BrowserSession()
        self.account = None
        self.address = None
        self.geo = None
        self.me = None          # /auth/me/ of a resumed session

    def _log(self, msg: str):
        if self.verbose:
            print(msg)

    def _derive_account(self):
        self.account = Account.from_mnemonic(
            self.seed_phrase,
            account_path=config.DERIVATION_PATH,
        )
        self.address = self.account.address
        if self.expected_address and self.address.lower() != self.expected_address.lower():
            self._log(f"  ⚠ Derived address {self.address} does not match "
                       f"expected {self.expected_address} — check DERIVATION_PATH")

    def _setup_session(self):
        if not self.proxy or self.proxy.strip().lower() == "noproxy":
            raise RuntimeError(
                "No proxy set for this wallet — refusing to run without a proxy."
            )
        url = proxy_url(self.proxy)
        proxies = {
            "http": url,
            "https": url,
        }
        self.session.proxies.update(proxies)
        self.session.headers.update(config.BROWSER_HEADERS)
        self.session.headers.update(browser(self.address))
        self.session.fp = page_profile(self.address)   # cap.py reads it; tz/language set by _verify_proxy

    def _verify_proxy(self):
        """Confirm outbound traffic is actually routed through the proxy before touching the target.
        Deliberately lets the raw requests exception propagate (ProxyError/ConnectionError/Timeout)
        so callers like mass_login.py can detect a dead proxy and swap it — never falls back to a
        direct connection itself."""
        g = fingerprint.geo(self.session)   # exit IP + country + timezone in one request
        if g is None:   # geo service answered nonsense: plain IP check as before, no geo
            resp = self.session.get("https://api.ipify.org?format=json", timeout=config.API_TIMEOUT)
            resp.raise_for_status()
            g = {"ip": resp.json().get("ip"), "country": None, "tz": None}
        self.geo = g
        # the browser of someone sitting behind this IP: its language and time zone
        self.session.headers["Accept-Language"] = fingerprint.language(self.address, g["country"])
        self.session.fp["timeZone"] = g["tz"]
        self._log(f"  Proxy exit IP: {g['ip']} ({g['country'] or '?'}, {g['tz'] or '?'})")

    def _get_nonce(self) -> tuple[str, str]:
        """(nonce, адрес для сообщения). Сервер возвращает и адрес — фронтенд подписывает именно его."""
        resp = self.session.post(
            config.NONCE_ENDPOINT,
            json={"signer": self.address},
            timeout=config.API_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"Nonce request failed: {data}")
        nonce, address = str(data["data"]["nonce"]), data["data"].get("account") or self.address
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", nonce):   # a line break could add lines to the signed text
            raise RuntimeError(f"not signed: strange nonce {nonce[:60]!r}")
        return nonce, address

    def _build_message(self, nonce: str, address: str) -> str:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        issued_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        expiration = (now + timedelta(minutes=config.SIWE_EXPIRATION_MINUTES)).strftime("%Y-%m-%dT%H:%M:%SZ")

        message = (
            f"{config.SIWE_DOMAIN} wants you to sign in with your Ethereum account:\n"
            f"{address}\n"
            f"\n"
            f"{config.SIWE_STATEMENT}\n"
            f"\n"
            f"URI: {config.SIWE_URI}\n"
            f"Version: {config.SIWE_VERSION}\n"
            f"Chain ID: {config.SIWE_CHAIN_ID}\n"
            f"Nonce: {nonce}\n"
            f"Issued At: {issued_at}\n"
            f"Expiration Time: {expiration}"
        )
        return message

    def _sign_message(self, message: str) -> str:
        signable = encode_defunct(text=message)
        signed = Account.sign_message(signable, private_key=self.account.key)
        return "0x" + signed.signature.hex().removeprefix("0x")

    def _verify_siwe(self, message: str, signature: str, captcha_token: str) -> dict:
        headers = {"X-Captcha-Token": captcha_token}   # X-CSRFToken добавляет BrowserSession
        resp = self.session.post(
            config.SIWE_ENDPOINT,
            json={"message": message, "signature": signature},
            headers=headers,
            timeout=config.API_TIMEOUT,
        )
        try:
            data = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise
        if resp.status_code not in (200, 201) or not data.get("success"):
            raise RuntimeError(f"SIWE verify failed ({resp.status_code}): {data}")
        return data["data"]

    def login(self) -> dict:
        self._derive_account()
        self._setup_session()

        self._log(f"  Wallet:  {self.address}")
        self._log(f"  Proxy:   {self.proxy}")

        self._verify_proxy()

        nonce, address = self._get_nonce()
        self._log(f"  Nonce:   {nonce}")

        message = self._build_message(nonce, address)
        check_message(message, config.SIWE_DOMAIN, self.address)
        signature = self._sign_message(message)
        self._log(f"  Signature: {signature[:20]}...")

        captcha_token = cap.solve(self.session)
        self._log("  Captcha: ok")

        result = self._verify_siwe(message, signature, captcha_token)
        user = result.get("user", {})
        self._log(f"  ✓ Logged in — user_id={user.get('id')} status={user.get('status')} "
                   f"created={result.get('created')}")

        return {
            "address": self.address,
            "user": user,
            "created": result.get("created"),
            "cookies": self.session.cookies.get_dict(),
        }

    def cookie_string(self) -> str:
        """Куки сессии как 'name=value; name=value' (хранится в Accounts.txt как токен аккаунта)."""
        return "; ".join(f"{c.name}={c.value}" for c in self.session.cookies.jar
                         if config.SIWE_DOMAIN in (c.domain or config.SIWE_DOMAIN))

    def resume(self, token: str):
        """Продолжить сохранённую сессию вместо SIWE-входа (без капчи).
        Возвращает user из /auth/me/ или None, если сайт сам сказал, что сессия закончилась.
        Любой другой отказ (сбой, блокировка, лимит) — исключение: сессия может быть цела, а новый вход
        требует капчу."""
        self._derive_account()
        self._setup_session()
        self._verify_proxy()
        for part in token.split(";"):
            name, _, value = part.strip().partition("=")
            if name:
                self.session.cookies.set(name, value, domain=config.SIWE_DOMAIN)
        resp = self.session.get(config.ME_ENDPOINT, timeout=config.API_TIMEOUT)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        code = (data.get("error") or {}).get("code")
        if resp.status_code == 401 or code in SESSION_OVER:
            return None
        if resp.status_code != 200 or not data.get("success"):
            raise RuntimeError(f"session not checked, kept: HTTP {resp.status_code} {code or ''}".rstrip())
        if not data.get("data"):
            return None
        self.me = data["data"]
        user = self.me.get("user") or {}   # /auth/me/: {"user": {...}, "qe_balance": ..., ...}
        self._log(f"  ✓ Session reused — user_id={user.get('id')}")
        return user
