"""Отпечаток браузера аккаунта (всё, что видят сайт и скрипт капчи Cap.js).

Из адреса кошелька (стабильно между запусками): Chrome или Edge, отставание версии, экран и масштаб,
ядра, память, видеокарта, версия Windows, голоса синтеза речи, установлен ли Roboto.
Из IP прокси (меняется вместе с прокси): часовой пояс и язык браузера.
Версии Chrome/Edge — с официальных списков релизов (кэш на сутки в VERSIONS_FILE); нет сети — по формуле.
"""

import hashlib
import json
import os
import random
import threading
import time
from datetime import datetime, timezone

from curl_cffi import requests

import config

HERE = os.path.dirname(os.path.abspath(__file__))
VERSIONS_FILE = os.path.join(HERE, "browser_versions.json")
VERSIONS_TTL = 24 * 3600
CHROME_VERSIONS_URL = "https://versionhistory.googleapis.com/v1/chrome/platforms/win64/channels/stable/versions"
EDGE_VERSIONS_URL = "https://edgeupdates.microsoft.com/api/products"
GEO_URL = "https://get.geojs.io/v1/ip/geo.json"   # ip + country_code + timezone одним запросом

_lock = threading.Lock()
_versions = None


def rng(address, salt):
    """Случайность, привязанная к адресу: один и тот же аккаунт всегда получает одно и то же."""
    seed = hashlib.sha256(f"{salt}:{address.lower()}".encode()).digest()[:8]
    return random.Random(int.from_bytes(seed, "big"))


def _pick(r, items):
    """items: [(value, weight)]"""
    return r.choices([v for v, _ in items], weights=[w for _, w in items])[0]


# --- версии браузеров ----------------------------------------------------------------------

def _fetch_versions():
    out = {}
    try:
        r = requests.get(CHROME_VERSIONS_URL, impersonate=config.IMPERSONATE, timeout=15)
        out["chrome"] = [v["version"] for v in r.json().get("versions", []) if v.get("version")]
    except Exception:
        pass
    try:
        r = requests.get(EDGE_VERSIONS_URL, impersonate=config.IMPERSONATE, timeout=15)
        for p in r.json():
            if p.get("Product") == "Stable":
                out["edge"] = [x["ProductVersion"] for x in p.get("Releases", [])
                               if x.get("Platform") == "Windows" and x.get("Architecture") == "x64"]
    except Exception:
        pass
    return out


def versions():
    """{"chrome": [...], "edge": [...]} — полные версии stable, новые первыми (кэш на сутки)."""
    global _versions
    with _lock:
        if _versions is None and os.path.exists(VERSIONS_FILE):
            try:
                with open(VERSIONS_FILE, encoding="utf-8") as f:
                    _versions = json.load(f)
            except ValueError:
                _versions = None
        if not _versions or time.time() - _versions.get("at", 0) > VERSIONS_TTL:
            fresh = _fetch_versions()
            if fresh.get("chrome"):
                _versions = {**(_versions or {}), **fresh, "at": time.time()}
                tmp = VERSIONS_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(_versions, f)
                os.replace(tmp, VERSIONS_FILE)
            elif _versions:
                _versions["at"] = time.time() - VERSIONS_TTL + 3600   # сети нет: старый кэш, повтор через час
        return _versions or {}


def _major(v):
    return int(v.split(".")[0])


def chrome_now():
    """Текущий stable Chrome (major). Список релизов недоступен — счёт от известного релиза."""
    vs = versions().get("chrome") or []
    if vs:
        return max(_major(v) for v in vs)
    major, date = config.CHROME_RELEASE
    since = datetime.now(timezone.utc) - datetime.fromisoformat(date).replace(tzinfo=timezone.utc)
    return major + max(0, since.days) // 28


def browser_major(address):
    """Major версии браузера аккаунта: свежий stable минус постоянное отставание. Edge выходит на несколько
    дней позже Chrome — его версия не выше последней вышедшей stable Edge."""
    v = chrome_now() - version_lag(address)
    if is_edge(address):
        edge = versions().get("edge") or []
        if edge:
            v = min(v, max(_major(x) for x in edge))
    return v


def full_version(kind, major, address):
    """Полная версия (uaFullVersion) для major: последняя известная сборка; нет в списке — правдоподобная."""
    for v in versions().get(kind) or []:
        if _major(v) == major:
            return v
    r = rng(address, f"build:{kind}:{major}")
    build = (7559 if kind == "chrome" else 3719) + (major - 144) * 55
    return f"{major}.0.{build}.{r.randint(40, 190)}"


# --- «железо» ------------------------------------------------------------------------------

# (ширина, высота, devicePixelRatio, вес, ноутбук?) — CSS-пиксели, как отдаёт screen.width/height
SCREENS = [
    ((1920, 1080, 1), 38, False), ((2560, 1440, 1), 9, False), ((1600, 900, 1), 4, False),
    ((1366, 768, 1), 12, True), ((1536, 864, 1.25), 25, True), ((1920, 1080, 1), 12, True),
]
TASKBAR = 48          # панель задач Windows 11 (availHeight = height - 48)
BROWSER_UI = {False: 87, True: 87}   # вкладки + адресная строка Chrome/Edge, CSS px (outer - inner)

# видеокарты: (UNMASKED_VENDOR, UNMASKED_RENDERER, WebGPU vendor, WebGPU architecture), вес
GPUS_LAPTOP = [
    (("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 620 (0x00005917) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "intel", "gen-9"), 20),
    (("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics (0x00009A68) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "intel", "gen-12lp"), 25),
    (("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "intel", "gen-12lp"), 30),
    (("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon(TM) Graphics (0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "amd", "gcn-5"), 15),
    (("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 (0x00001F82) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "nvidia", "turing"), 10),
]
GPUS_DESKTOP = [
    (("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB (0x00001C03) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "nvidia", "pascal"), 12),
    (("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 (0x00001F82) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "nvidia", "turing"), 15),
    (("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "nvidia", "ampere"), 22),
    (("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 (0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "nvidia", "lovelace"), 14),
    (("Google Inc. (AMD)", "ANGLE (AMD, Radeon RX 580 Series (0x000067DF) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "amd", "gcn-4"), 10),
    (("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6600 (0x000073FF) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "amd", "rdna-2"), 8),
    (("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)",
      "intel", "gen-9"), 12),
]

# ширина строки-образца Cap.js при 72px (замер в Chromium на Windows), по devicePixelRatio
FONT_WIDTHS = {
    1: {"sans-serif": 1200.88, "serif": 1156.97, "monospace": 989.66, "Arial": 1200.88,
        "'Times New Roman'": 1156.97, "'Courier New'": 1080.19, "'Segoe UI'": 1213.5, "Tahoma": 1203.86,
        "Calibri": 1122.47, "_default": 1156.97, "'Roboto'": 1215.84},
    1.25: {"sans-serif": 1200.88, "serif": 1156.96, "monospace": 989.65, "Arial": 1200.88,
           "'Times New Roman'": 1156.96, "'Courier New'": 1080.19, "'Segoe UI'": 1213.5, "Tahoma": 1203.86,
           "Calibri": 1122.47, "_default": 1156.96, "'Roboto'": 1215.85},
}
EMOJI_BOX = {1: [175.75, 85], 1.25: [175.75, 84.8]}   # «😀👍🏽» при 64px, Segoe UI Emoji
IFRAME_VP = {1: [1, 1], 1.25: [2, 2]}                 # innerWidth/innerHeight iframe капчи 1x1 px

WIN_VERSIONS = [("19.0.0", 55), ("15.0.0", 15), ("10.0.0", 30)]   # platformVersion: Win11 24H2 / 23H2 / Win10

# голоса speechSynthesis: Chrome = голоса Windows + 19 сетевых Google; Edge = голоса Windows + ~318 онлайн
CHROME_GOOGLE_VOICES = 19
EDGE_ONLINE_VOICES = 318


def is_edge(address):
    return _browser_draw(address)[0]


def device(address):
    """«Железо» аккаунта для скрипта капчи (без часового пояса и языка — они по прокси)."""
    r = rng(address, "device")
    (w, h, dpr), laptop = _pick(r, [((s, lap), wt) for s, wt, lap in SCREENS])
    gpu = _pick(r, GPUS_LAPTOP if laptop else GPUS_DESKTOP)
    cores = _pick(r, [(4, 10), (6, 12), (8, 30), (12, 22), (16, 20), (20, 6)] if not laptop
                  else [(4, 15), (8, 40), (12, 30), (16, 15)])
    memory = _pick(r, [(8, 45), (16, 55)] if cores <= 8 else [(16, 60), (32, 40)])
    fonts = dict(FONT_WIDTHS[dpr])
    if r.random() > 0.3:   # Roboto стоит примерно у трети (ставится с Android Studio, Office-темами и т.п.)
        fonts.pop("'Roboto'")
    edge = is_edge(address)
    local_voices = _pick(r, [(2, 20), (3, 60), (4, 20)])
    outer = [w, h - TASKBAR]
    return {
        "screen": [w, h], "avail": [w, h - TASKBAR], "outer": outer, "inner": [w, outer[1] - BROWSER_UI[edge]],
        "dpr": dpr, "iframe": IFRAME_VP[dpr], "hardwareConcurrency": cores, "deviceMemory": memory,
        "webglVendor": gpu[0], "webglRenderer": gpu[1], "gpuVendor": gpu[2], "gpuArch": gpu[3],
        "fontWidths": fonts, "emoji": EMOJI_BOX[dpr],
        "platformVersion": _pick(r, WIN_VERSIONS),
        "voices": [local_voices + (EDGE_ONLINE_VOICES if edge else CHROME_GOOGLE_VOICES),
                   0 if edge else CHROME_GOOGLE_VOICES],
    }


# --- гео прокси -> часовой пояс и язык ------------------------------------------------------

LANG_BY_COUNTRY = {
    "US": "en-US,en;q=0.9", "CA": "en-US,en;q=0.9", "AU": "en-GB,en-US;q=0.9,en;q=0.8",
    "GB": "en-GB,en-US;q=0.9,en;q=0.8", "IE": "en-GB,en-US;q=0.9,en;q=0.8",
    "RU": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7", "BY": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "KZ": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7", "UA": "uk-UA,uk;q=0.9,ru;q=0.8,en-US;q=0.7,en;q=0.6",
    "DE": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7", "AT": "de-AT,de;q=0.9,en-US;q=0.8,en;q=0.7",
    "TR": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7", "VN": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
    "FR": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7", "ES": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
    "IT": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7", "PL": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
    "NL": "nl-NL,nl;q=0.9,en-US;q=0.8,en;q=0.7", "BR": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "PT": "pt-PT,pt;q=0.9,en-US;q=0.8,en;q=0.7", "ID": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
    "JP": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7", "KR": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "IN": "en-IN,en-GB;q=0.9,en-US;q=0.8,en;q=0.7", "SG": "en-GB,en-US;q=0.9,en;q=0.8",
}
LOCAL_LANG_SHARE = 0.75   # доля аккаунтов с языком страны прокси; остальные — английский браузер


def language(address, country=None):
    """Accept-Language аккаунта: по стране прокси (если известна), иначе как раньше — из адреса."""
    r = rng(address, "lang")
    if country:
        local = LANG_BY_COUNTRY.get(country.upper())
        if local and r.random() < LOCAL_LANG_SHARE:
            return local
        return "en-GB,en-US;q=0.9,en;q=0.8" if country.upper() in ("GB", "IE", "AU", "NZ") else "en-US,en;q=0.9"
    return _browser_draw(address)[2]


def _browser_draw(address):
    """(edge?, отставание версии, язык) — тот же розыгрыш, что был в siwe_login.browser(): у старых
    аккаунтов браузер и версия не меняются."""
    r = rng(address, "browser")
    return r.random() < config.EDGE_SHARE, r.choice(config.CHROME_LAG), r.choice(config.LANGS)


def version_lag(address):
    return _browser_draw(address)[1]


def geo(session):
    """{"ip", "country", "tz"} выхода прокси одним запросом через саму сессию. Ошибки сети/прокси
    пробрасываются (по ним бот меняет прокси); ответ не тот — None (тогда язык из адреса, пояс по умолчанию)."""
    r = session.get(GEO_URL, timeout=config.API_TIMEOUT, headers={"Accept": "*/*", "Sec-Fetch-Site": "cross-site"})
    try:
        d = r.json()
    except ValueError:
        return None
    if r.status_code != 200 or not d.get("ip"):
        return None
    return {"ip": d.get("ip"), "country": (d.get("country_code") or "").upper() or None,
            "tz": d.get("timezone") or None}
