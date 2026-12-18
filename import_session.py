#!/usr/bin/env python3
"""
Puts a session opened in the browser into the bot: no SIWE login, no captcha.

    python import_session.py accounts 0xADDRESS     Accounts.txt (login_wallets.py, game.py, Quest.py)
    python import_session.py boost    0xADDRESS     Boost.txt    (SOURCE = 2)
    python import_session.py wallet   0xADDRESS     Wallet.txt   (Boost.py)
    python import_session.py discover 0xADDRESS     discover_sessions.json (discover.py)

It asks for the cookies (DevTools -> Network -> a request to /api/v1/ -> Request Headers -> cookie), opens the
session through the account's own proxy, and saves it only if it is alive and belongs to this wallet.
"""
import json
import re
import sys

import config


def clean_cookies(text):
    """"cookie: a=1; b=2" -> "a=1; b=2". Cookies with a comma (analytics) would break the line of the wallet file."""
    text = re.sub(r"^\s*cookie:\s*", "", text.strip(), flags=re.I)
    pairs = [p.strip() for p in text.split(";")]
    good = [p for p in pairs if re.fullmatch(r"[^\s=,;]+=[^\s,;]+", p)]
    if not any("session" in p.partition("=")[0].lower() for p in good):
        raise SystemExit("[!] нет куки сессии (sessionid): скопируйте заголовок cookie целиком из DevTools -> Network")
    return "; ".join(good)


def same_wallet(me, address):
    """False when the site's answer names wallets and this one is not among them."""
    found = {a.lower() for a in re.findall(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])", json.dumps(me or {}))}
    return not found or address.lower() in found


def find(where, address):
    """(login session of this account, function that saves its cookies)."""
    from login_wallets import ACCOUNTS_FILE, WALLET_FILE, AccountStore, BoostStore, open_store
    if where == "wallet":
        from Boost import KeySession, WalletFile
        wf = WalletFile(WALLET_FILE)
        for w in wf.wallets.values():
            if w["address"].lower() == address.lower():
                return (KeySession(w["key"], w["address"], w["proxy"]),
                        lambda token: wf.set_field(w["address"], "token", token))
        raise SystemExit(f"[!] {address} не найден в {WALLET_FILE}")

    store = {"accounts": lambda: AccountStore(ACCOUNTS_FILE), "boost": lambda: BoostStore(config.BOOST_FILE),
             "discover": lambda: open_store()[0]}[where]()
    for _, proxy, seed, addr, _ in store.wallets():
        if addr.lower() != address.lower():
            continue
        if where == "discover":
            import discover
            return (discover.DiscoverSession(seed, addr, proxy, verbose=False),
                    lambda token: discover.sessions.set(addr.lower(), token))
        from siwe_login import SiweSession

        def save(token):
            store.update(addr, proxy, token)
            store.close()
        return SiweSession(seed, addr, proxy, verbose=False), save
    raise SystemExit(f"[!] {address} не найден среди аккаунтов")


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("accounts", "boost", "wallet", "discover"):
        raise SystemExit(__doc__)
    where, address = sys.argv[1:]
    siwe, save = find(where, address)
    cookies = clean_cookies(input("Вставьте cookie и нажмите Enter: "))
    me = siwe.resume(cookies)
    if me is None:
        raise SystemExit("[!] сайт не принял эту сессию, ничего не сохранено. Войдите в браузере и скопируйте снова")
    if not same_wallet(siwe.me or me, address):
        raise SystemExit("[!] это сессия другого кошелька, ничего не сохранено")
    save(siwe.cookie_string())
    print(f"[*] Сессия жива и сохранена для {address}")


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except (RuntimeError, OSError) as e:
        raise SystemExit(f"[!] {e}. Ничего не сохранено")
