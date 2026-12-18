#!/usr/bin/env python3
"""
TOFA Home — стартовая страница домашнего сервера с редактированием прямо на странице.
Python 3, только стандартная библиотека.

Настройки страницы (плитки, группы, стиль): /data/config.json (+ копия config.prev.json)
Порт внутри контейнера: 8080
"""

import copy
import json
import os
import re
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import html as htmlmod
from urllib.parse import parse_qs, urljoin, urlparse

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(APP_DIR, "static")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DISK_PATH = os.environ.get("DISK_PATH", "/host-data")  # том /DATA хоста — для места на диске
PORT = int(os.environ.get("PORT", "8080"))
CFG = os.path.join(DATA_DIR, "config.json")
HOST = os.environ.get("SERVER_IP", "192.168.1.101")
BG_DIR = os.path.join(DATA_DIR, "backgrounds")
ICON_DIR = os.path.join(DATA_DIR, "icons")
IMG_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
           ".svg": "image/svg+xml", ".ico": "image/x-icon", ".avif": "image/avif"}
LOCK = threading.Lock()
POOL = ThreadPoolExecutor(max_workers=8)
NOSSL = ssl.create_default_context()
NOSSL.check_hostname = False
NOSSL.verify_mode = ssl.CERT_NONE  # свои сервисы часто с самоподписанным сертификатом


def tile(name, url, icon, desc, widget=None, size=1):
    return {"id": re.sub(r"\W+", "-", name.lower()).strip("-") or str(time.time()), "name": name, "url": url,
            "icon": icon, "desc": desc, "size": size, "check": True, "widget": widget}


def w(path, *fields):
    return {"url": path, "fields": [{"field": f, "label": l, "suffix": s} for f, l, s in fields]}


DEFAULT = {
    "title": "TOFA Home",
    "name": "",
    "style": {
        "accent": "#3d9bff", "bg": "lifehub", "bgImage": "", "tiles": "glass", "cols": 0, "radius": 18,
        "bgDim": 60, "season": "auto", "snow": True, "snowAmount": 2, "snowCaps": True, "tree": True, "garland": True, "showClock": True, "showStats": True, "showSearch": True, "showDesc": True, "showStatus": True,
        "search": "google", "compact": False,
    },
    "groups": [
        {"id": "dom", "name": "Дом", "tiles": [
            tile("Кошелёк", f"http://{HOST}:8095", "💳", "Личный бюджет",
                 w(f"http://{HOST}:8095/api/summary", ("expenses", "Расходы", " Ft"), ("income", "Доходы", " Ft")), 2),
            tile("TOFA Кухня", f"http://{HOST}:7915", "🧊", "Холодильник, рецепты, покупки",
                 w(f"http://{HOST}:7915/api/summary", ("items", "Продуктов", ""), ("soon", "Истекает", ""), ("shop", "Купить", "")), 2),
        ]},
        {"id": "print", "name": "3D-печать", "tiles": [
            tile("TOFA3D Filament", f"http://{HOST}:7914", "🧵", "Склад, модели и P2S",
                 w(f"http://{HOST}:7914/api/summary", ("kg", "Филамент", " кг"), ("low", "Заканч.", ""), ("printer", "P2S", "")), 2),
        ]},
        {"id": "server", "name": "Сервер", "tiles": [
            tile("Immich", f"http://{HOST}:2283", "📷", "Семейные фото"),
            tile("AdGuard Home", f"http://{HOST}:3000", "🛡️", "Блокировка рекламы"),
            tile("Uptime Kuma", f"http://{HOST}:3001", "📈", "Мониторинг"),
            tile("CasaOS", f"http://{HOST}", "🏠", "Управление сервером"),
        ]},
    ],
}


def load_cfg():
    try:
        with open(CFG, encoding="utf-8") as f:
            c = json.load(f)
        s = dict(DEFAULT["style"])
        s.update(c.get("style") or {})
        c["style"] = s
        return c
    except FileNotFoundError:
        return copy.deepcopy(DEFAULT)


def save_cfg(c):
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(CFG):
        shutil.copy2(CFG, CFG.replace(".json", ".prev.json"))
    tmp = CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG)


def all_tiles(c):
    for g in c.get("groups") or []:
        for t in g.get("tiles") or []:
            yield t


# ---------- проверка доступности и виджеты (с кэшем, чтобы не грузить слабый сервер) ----------
_cache = {}


def cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val


def fetch(url, timeout=5, limit=500_000, auth=None):
    h = {"User-Agent": "TOFA-Home/1.0", "Accept": "application/json,*/*"}
    a = auth or {}
    if a.get("user") or a.get("pass"):  # логин/пароль (AdGuard) или пустой логин + API-ключ (Uptime Kuma)
        import base64
        h["Authorization"] = "Basic " + base64.b64encode(f"{a.get('user', '')}:{a.get('pass', '')}".encode()).decode()
    if a.get("key"):  # заголовок с API-ключом (Immich)
        h[a.get("header") or "x-api-key"] = a["key"]
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=NOSSL) as r:
        return r.status, r.read(limit)


def ping(url):
    t0 = time.time()
    try:
        code, _ = fetch(url, timeout=4, limit=2048)
        return {"up": True, "code": code, "ms": round((time.time() - t0) * 1000)}
    except urllib.error.HTTPError as e:  # сервис ответил (401/403 у страниц входа — это тоже «жив»)
        return {"up": e.code < 500, "code": e.code, "ms": round((time.time() - t0) * 1000)}
    except Exception as e:
        return {"up": False, "error": str(getattr(e, "reason", e))[:80]}


def get_json(url):
    try:
        _, body = fetch(url)
        return {"data": json.loads(body.decode("utf-8", "replace"))}
    except Exception as e:
        return {"error": str(getattr(e, "reason", e))[:120]}


def statuses():
    tiles = [t for t in all_tiles(load_cfg()) if t.get("check", True) and str(t.get("url", "")).startswith("http")]
    futs = {t["id"]: POOL.submit(cached, "p:" + t["url"], 30, lambda u=t["url"]: ping(u)) for t in tiles}
    return {k: f.result() for k, f in futs.items()}


# ---------- источники данных для виджетов ----------
def jget(url, auth=None):
    return json.loads(fetch(url, auth=auth)[1].decode("utf-8", "replace"))


def src_adguard(base, auth):
    st = jget(base + "/control/stats", auth)
    q, b = st.get("num_dns_queries") or 0, st.get("num_blocked_filtering") or 0
    out = {"queries": q, "blocked": b, "blocked_pct": round(100 * b / q, 1) if q else 0,
           "avg_ms": round((st.get("avg_processing_time") or 0) * 1000, 1)}
    try:
        out["protection"] = "вкл" if jget(base + "/control/status", auth).get("protection_enabled") else "выкл"
    except Exception:
        pass
    return out


def src_kuma(base, auth):
    text = fetch(base + "/metrics", auth=auth, limit=2_000_000)[1].decode("utf-8", "replace")
    st, rt = {}, []
    for line in text.splitlines():
        m = re.match(r'monitor_status\{.*?monitor_name="([^"]*)".*?\}\s+([\d.]+)', line)
        if m:
            st[m.group(1)] = float(m.group(2))
        m = re.match(r'monitor_response_time\{.*?\}\s+([\d.]+)', line)
        if m and float(m.group(1)) > 0:
            rt.append(float(m.group(1)))
    up = sum(1 for v in st.values() if v == 1)
    down = [k for k, v in st.items() if v == 0]
    return {"up": up, "down": len(down), "total": len(st), "down_names": ", ".join(down) or "—",
            "ms": round(sum(rt) / len(rt)) if rt else 0}


def src_immich(base, auth):
    st = jget(base + "/api/server/statistics", auth)
    return {"photos": st.get("photos") or 0, "videos": st.get("videos") or 0,
            "usage_gb": round((st.get("usage") or 0) / 1e9, 1), "users": len(st.get("usageByUser") or [])}


def src_wud(base, auth):
    """What's Up Docker: сколько контейнеров с доступным обновлением."""
    lst = jget(base + "/api/containers", auth)
    upd = [c for c in lst if c.get("updateAvailable")]
    def nm(c):
        r = c.get("result") or {}
        return f'{c.get("name")} → {r.get("tag") or "новая"}'
    return {"updates": len(upd), "total": len(lst), "names": ", ".join(nm(c) for c in upd) or "всё свежее"}


def dur(sec):
    """Секунды → «2 ч 15 мин» / «40 мин» / «<1 мин»."""
    sec = int(sec or 0)
    if sec <= 0:
        return "—"
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m} мин"
    return f"{m} мин" if m else "<1 мин"


def arr_key(auth):
    return {"key": (auth or {}).get("key", ""), "header": "X-Api-Key"}


def src_radarr(base, auth):
    """Radarr: фильмы в библиотеке, скачанные, ждут."""
    lst = jget(base + "/api/v3/movie", arr_key(auth))
    have = [m for m in lst if m.get("hasFile")]
    anime = [m for m in lst if any(str(g).lower() in ("anime", "animation") for g in (m.get("genres") or []))
             and str((m.get("originalLanguage") or {}).get("name", "")).lower() == "japanese"]
    size = sum((m.get("sizeOnDisk") or 0) for m in lst)
    return {"movies": len(lst), "downloaded": len(have),
            "missing": sum(1 for m in lst if m.get("monitored") and not m.get("hasFile")),
            "anime_movies": len(anime), "size_gb": round(size / 1e9, 1)}


def src_sonarr(base, auth):
    """Sonarr: сериалы и аниме (тип серии «anime»), эпизоды."""
    lst = jget(base + "/api/v3/series", arr_key(auth))
    anime = [x for x in lst if x.get("seriesType") == "anime"]
    st = [x.get("statistics") or {} for x in lst]
    have, total = sum(x.get("episodeFileCount") or 0 for x in st), sum(x.get("episodeCount") or 0 for x in st)
    return {"series": len(lst) - len(anime), "anime": len(anime), "all": len(lst),
            "episodes": have, "missing_eps": max(0, total - have),
            "size_gb": round(sum(x.get("sizeOnDisk") or 0 for x in st) / 1e9, 1)}


def src_jellyfin(base, auth):
    """Jellyfin: что реально лежит в медиатеке."""
    key = (auth or {}).get("key", "")
    # Jellyfin 10.11+ принимает ключ только в заголовке Authorization; старые — в X-Emby-Token
    req = urllib.request.Request(base + "/Items/Counts", headers={
        "User-Agent": "TOFA-Home/1.0", "Accept": "application/json",
        "Authorization": f'MediaBrowser Client="TOFA Home", Device="server", DeviceId="tofa-home", Version="1.0", Token="{key}"',
        "X-Emby-Token": key})
    with urllib.request.urlopen(req, timeout=5, context=NOSSL) as r:
        c = json.loads(r.read(100_000).decode("utf-8", "replace"))
    return {"movies": c.get("MovieCount") or 0, "series": c.get("SeriesCount") or 0,
            "episodes": c.get("EpisodeCount") or 0, "songs": c.get("SongCount") or 0}


_qb_sid = {}


def qb_get(base, path, auth):
    """qBittorrent Web API: вход по логину (cookie SID), повтор при протухшей сессии."""
    a = auth or {}

    def call(sid):
        h = {"User-Agent": "TOFA-Home/1.0", "Referer": base, "Origin": base}
        if sid:
            h["Cookie"] = sid if "=" in sid else "SID=" + sid
        req = urllib.request.Request(base + path, headers=h)
        with urllib.request.urlopen(req, timeout=5, context=NOSSL) as r:
            return json.loads(r.read(2_000_000).decode("utf-8", "replace"))

    def login():
        if not (a.get("user") or a.get("pass")):
            return ""
        data = urllib.parse.urlencode({"username": a.get("user", ""), "password": a.get("pass", "")}).encode()
        req = urllib.request.Request(base + "/api/v2/auth/login", data=data,
                                     headers={"Referer": base, "Origin": base, "User-Agent": "TOFA-Home/1.0"})
        with urllib.request.urlopen(req, timeout=5, context=NOSSL) as r:
            body = r.read(200).decode("utf-8", "replace")
            cookies = ";".join(r.headers.get_all("Set-Cookie") or [])
        # имя cookie бывает «SID», а в новых версиях — «QBT_SID_<порт>»
        m = re.search(r"((?:QBT_)?SID[\w]*)=([^;,\s]+)", cookies)
        if not m or "Fails" in body:
            raise urllib.error.HTTPError(base, 403, "login failed", None, None)
        return f"{m.group(1)}={m.group(2)}"

    ck = base + "|" + hashlib.sha1(f'{a.get("user")}:{a.get("pass")}'.encode()).hexdigest()
    sid = _qb_sid.get(ck, "")
    try:
        return call(sid)
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
    _qb_sid[ck] = sid = login()
    return call(sid)


def src_qbit(base, auth):
    """qBittorrent: сколько качается, общая скорость, сколько до конца."""
    ts = qb_get(base, "/api/v2/torrents/info", auth)
    act = [t for t in ts if t.get("state") in ("downloading", "forcedDL", "metaDL", "stalledDL", "queuedDL", "checkingDL")]
    left = sum(t.get("amount_left") or 0 for t in act)
    speed = sum(t.get("dlspeed") or 0 for t in act)
    up = sum(t.get("upspeed") or 0 for t in ts)
    etas = [t.get("eta") or 0 for t in act if 0 < (t.get("eta") or 0) < 8640000]
    total_size = sum(t.get("size") or 0 for t in act)
    done = (1 - left / total_size) * 100 if total_size else 0
    names = sorted(act, key=lambda t: -(t.get("dlspeed") or 0))
    return {"downloading": len(act), "speed": round(speed / 1e6, 1), "up_speed": round(up / 1e6, 1),
            "eta": dur(left / speed) if speed else ("—" if not act else "стоит"),
            "eta_first": dur(min(etas)) if etas else "—", "left_gb": round(left / 1e9, 1),
            "progress": round(done), "total": len(ts),
            "seeding": sum(1 for t in ts if t.get("state") in ("uploading", "stalledUP", "forcedUP")),
            "names": ", ".join(f'{t.get("name", "")[:40]} {round((t.get("progress") or 0) * 100)}%' for t in names[:3]) or "—"}


SOURCES = {"adguard": src_adguard, "kuma": src_kuma, "immich": src_immich, "wud": src_wud,
           "radarr": src_radarr, "sonarr": src_sonarr, "jellyfin": src_jellyfin, "qbit": src_qbit}


# ---------- поиск установленных сервисов через Docker (сокет только на чтение списка) ----------
DOCKER_SOCK = "/var/run/docker.sock"
SKIP_PORTS = {53, 67, 68, 853, 443, 5353}
KNOWN = [  # (часть имени образа, название, тип виджета)
    ("adguard", "AdGuard Home", "adguard"), ("uptime-kuma", "Uptime Kuma", "kuma"), ("immich-server", "Immich", "immich"),
    ("immich-app/server", "Immich", "immich"), ("wud", "What's Up Docker", "wud"), ("whats-up-docker", "What's Up Docker", "wud"),
    ("duplicati", "Duplicati", ""), ("scrutiny", "Scrutiny", ""), ("beszel", "Beszel", ""), ("spoolman", "Spoolman", ""),
    ("jellyfin", "Jellyfin", "jellyfin"), ("qbittorrent", "qBittorrent", "qbit"), ("radarr", "Radarr", "radarr"),
    ("sonarr", "Sonarr", "sonarr"), ("prowlarr", "Prowlarr", ""), ("seerr", "Seerr", ""), ("audiobookshelf", "Audiobookshelf", ""),
    ("portainer", "Portainer", ""), ("ntfy", "ntfy", ""), ("mealie", "Mealie", "")]


def docker_get(path):
    import http.client
    import socket

    class C(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(DOCKER_SOCK)
    c = C("docker")
    try:
        c.request("GET", path)
        r = c.getresponse()
        return json.loads(r.read())
    finally:
        c.close()


def discover():
    if not os.path.exists(DOCKER_SOCK):
        return {"error": "no_socket"}
    cfg = load_cfg()
    tiles = list(all_tiles(cfg))
    out = []
    for ct in docker_get("/containers/json"):
        name = (ct.get("Names") or ["/?"])[0].lstrip("/")
        image = ct.get("Image") or ""
        if name == "tofa-home":
            continue
        ports = sorted({p["PublicPort"] for p in ct.get("Ports") or []
                        if p.get("PublicPort") and p.get("Type") == "tcp" and p["PublicPort"] not in SKIP_PORTS})
        if not ports:
            continue  # база данных, redis и т.п. — у них нет страницы
        title, wtype = next(((t, w) for k, t, w in KNOWN if k in image.lower() or k in name.lower()), (None, ""))
        if not title:
            title = re.sub(r"[-_]+", " ", name).strip().title()
        on_page = any(re.search(rf":{p}(?:/|$)", str(t.get("url", ""))) for t in tiles for p in ports) or \
            any(str(t.get("name", "")).lower() in (name.lower(), title.lower()) for t in tiles)
        labels = ct.get("Labels") or {}
        out.append({"container": name, "image": image, "title": title, "widget": wtype, "ports": ports,
                    "url": f"http://{HOST}:{ports[0]}", "on_page": on_page, "icon": labels.get("icon", "")})
    out.sort(key=lambda x: (x["on_page"], x["title"].lower()))
    return {"items": out}


def widget_data(t, w=None):
    w = w or t.get("widget") or {}
    typ = w.get("type") or "json"
    try:
        if typ == "system":
            return {"data": system()}
        base = (w.get("url") or t.get("url") or "").rstrip("/")
        if not base.startswith("http"):
            return {"error": "нет адреса"}
        if typ in SOURCES:
            # адрес плитки часто ведёт на страницу интерфейса (…:8096/web/#/home) — API живёт в корне
            base = re.sub(r"/(web|index\.html)?/?(#.*)?$", "", base.split("#")[0]).rstrip("/")
            return {"data": SOURCES[typ](base, w.get("auth"))}
        return {"data": jget(base, w.get("auth"))}
    except urllib.error.HTTPError as e:
        return {"error": "нет доступа — проверь ключ или пароль" if e.code in (401, 403) else f"ошибка {e.code}"}
    except Exception as e:
        return {"error": str(getattr(e, "reason", e))[:120]}


def has_widget(t):
    w = t.get("widget") or {}
    return bool(w.get("fields")) and (w.get("type") in ("system", *SOURCES) or bool(w.get("url")))


def widgets():
    tiles = [t for t in all_tiles(load_cfg()) if has_widget(t)]
    futs = {t["id"]: POOL.submit(cached, "w:" + t["id"] + json.dumps(t["widget"], sort_keys=True), 20,
                                 lambda t=t: widget_data(t)) for t in tiles}
    return {k: f.result() for k, f in futs.items()}


# ---------- пароли и ключи виджетов не уходят в браузер ----------
SECRET = ("pass", "key")
KEEP = "__keep__"


def public_cfg(c):
    c = copy.deepcopy(c)
    for t in all_tiles(c):
        a = (t.get("widget") or {}).get("auth") or {}
        for k in SECRET:
            if a.get(k):
                a[k] = KEEP
    return c


def restore_secrets(new, old):
    olds = {t["id"]: (t.get("widget") or {}).get("auth") or {} for t in all_tiles(old)}
    for t in all_tiles(new):
        a = (t.get("widget") or {}).get("auth") or {}
        for k in SECRET:
            if a.get(k) == KEEP:
                a[k] = olds.get(t["id"], {}).get(k, "")
    return new


# ---------- иконки прямо с сайта сервиса ----------
def find_icons(page_url):
    """Ищет иконку сервиса: apple-touch-icon, <link rel=icon>, manifest, потом /favicon.ico. Самая крупная — первой."""
    cands = []
    try:
        req = urllib.request.Request(page_url, headers={"User-Agent": "Mozilla/5.0 TOFA-Home", "Accept": "text/html,*/*"})
        with urllib.request.urlopen(req, timeout=6, context=NOSSL) as r:
            final, html = r.geturl(), r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:  # страница входа и т.п. — всё равно читаем
        final, html = page_url, e.read(400_000).decode("utf-8", "replace")
    except Exception:
        final, html = page_url, ""
    for tag in re.findall(r"<link\b[^>]*>", html, re.I):
        rel = (re.search(r'rel=["\']([^"\']+)', tag, re.I) or [None, ""])[1].lower()
        href = (re.search(r'href=["\']([^"\']+)', tag, re.I) or [None, ""])[1]
        if not href:
            continue
        if "icon" in rel:
            sz = re.search(r'sizes=["\'](\d+)', tag, re.I)
            score = int(sz.group(1)) if sz else (180 if "apple" in rel else 64 if href.endswith(".svg") else 32)
            cands.append((score, urljoin(final, htmlmod.unescape(href))))
        elif "manifest" in rel:
            try:
                murl = urljoin(final, htmlmod.unescape(href))
                _, body = fetch(murl, timeout=5)
                for ic in json.loads(body).get("icons") or []:
                    sz = re.search(r"\d+", str(ic.get("sizes") or "")) 
                    cands.append((int(sz.group(0)) if sz else 96, urljoin(murl, ic.get("src") or "")))
            except Exception:
                pass
    cands.append((16, urljoin(final, "/favicon.ico")))
    # лучше 128–512 px; огромные (>512) чуть ниже, чтобы не тянуть мегабайты
    cands.sort(key=lambda c: -(c[0] if c[0] <= 512 else 512 - c[0] / 100))
    seen, out = set(), []
    for _, u in cands:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def grab_icon(page_url):
    os.makedirs(ICON_DIR, exist_ok=True)
    for u in find_icons(page_url):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 TOFA-Home"})
            with urllib.request.urlopen(req, timeout=6, context=NOSSL) as r:
                data, ctype = r.read(2_000_000), (r.headers.get_content_type() or "")
        except Exception:
            continue
        if len(data) < 60 or not (ctype.startswith("image/") or data[:4] in (b"\x89PNG", b"\x00\x00\x01\x00") or b"<svg" in data[:300]):
            continue
        ext = ".svg" if b"<svg" in data[:300] else ".png" if data[:4] == b"\x89PNG" else ".ico" if data[:4] == b"\x00\x00\x01\x00" else \
            {"image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(ctype, ".png")
        name = hashlib.sha1(page_url.encode()).hexdigest()[:12] + ext
        with open(os.path.join(ICON_DIR, name), "wb") as f:
            f.write(data)
        return {"icon": "icons/" + name, "from": u}
    return {"error": "иконку на сайте не нашёл"}


# ---------- фоны: загрузка с устройства и выбор из файлов сервера ----------
def safe_join(base, rel):
    full = os.path.realpath(os.path.join(base, rel.lstrip("/")))
    if full != os.path.realpath(base) and not full.startswith(os.path.realpath(base) + os.sep):
        raise ValueError("путь вне разрешённой папки")
    return full


def browse(rel):
    d, root = safe_join(DISK_PATH, rel or ""), os.path.realpath(DISK_PATH)
    dirs, imgs = [], []
    for e in sorted(os.scandir(d), key=lambda e: e.name.lower()):
        if e.name.startswith("."):
            continue
        r = os.path.relpath(e.path, root)
        if e.is_dir():
            dirs.append({"name": e.name, "path": r})
        elif os.path.splitext(e.name)[1].lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"):
            imgs.append({"name": e.name, "path": r, "size": e.stat().st_size})
    cur = os.path.relpath(d, root)
    return {"dir": "" if cur == "." else cur,
            "dirs": dirs[:300], "images": imgs[:300]}


def uploads():
    os.makedirs(BG_DIR, exist_ok=True)
    fs = sorted(os.scandir(BG_DIR), key=lambda e: -e.stat().st_mtime)
    return [{"name": e.name, "url": "bg/" + e.name} for e in fs if os.path.splitext(e.name)[1].lower() in IMG_EXT]


# ---------- состояние сервера ----------
_cpu_prev = None


def cpu_percent():
    global _cpu_prev
    try:
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:]]
        idle, total = v[3] + (v[4] if len(v) > 4 else 0), sum(v)
        prev, _cpu_prev = _cpu_prev, (idle, total)
        if not prev or total == prev[1]:
            time.sleep(0.3)
            return cpu_percent()
        return round(100 * (1 - (idle - prev[0]) / (total - prev[1])))
    except Exception:
        return None


def system():
    out = {"cpu": cpu_percent()}
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0])
        total, avail = mem["MemTotal"], mem.get("MemAvailable", mem.get("MemFree", 0))
        out.update(ram=round(100 * (total - avail) / total), ram_total_gb=round(total / 1048576, 1))
    except Exception:
        pass
    for p in (DISK_PATH, DATA_DIR):
        try:
            s = os.statvfs(p)
            tot, free = s.f_blocks * s.f_frsize, s.f_bavail * s.f_frsize
            out.update(disk=round(100 * (tot - free) / tot), disk_free_gb=round(free / 1e9))
            break
        except Exception:
            continue
    try:
        with open("/proc/uptime") as f:
            out["uptime_h"] = round(float(f.read().split()[0]) / 3600)
    except Exception:
        pass
    try:
        temps = []
        base = "/sys/class/thermal"
        for z in os.listdir(base):
            with open(f"{base}/{z}/temp") as f:
                temps.append(int(f.read()) / 1000)
        if temps:
            out["temp"] = round(max(temps))
    except Exception:
        pass
    return out


# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p == "/api/config":
                with LOCK:
                    return self.send(200, public_cfg(load_cfg()))
            if p == "/api/default":
                return self.send(200, DEFAULT)
            if p == "/api/status":
                return self.send(200, statuses())
            if p == "/api/widgets":
                return self.send(200, widgets())
            if p == "/api/system":
                return self.send(200, cached("sys", 5, system))
            if p == "/api/probe":  # для редактора виджета: показать, какие поля отдаёт адрес
                url = parse_qs(u.query).get("url", [""])[0]
                if not url.startswith("http"):
                    return self.send(400, {"error": "нужен адрес http(s)://…"})
                return self.send(200, get_json(url))
            if p == "/api/discover":
                return self.send(200, discover())
            if p == "/api/health":
                return self.send(200, {"ok": True})
            if p == "/api/backgrounds":
                return self.send(200, uploads())
            if p == "/api/browse":
                return self.send(200, browse(parse_qs(u.query).get("dir", [""])[0]))
            if p == "/api/icon":
                url = parse_qs(u.query).get("url", [""])[0]
                if not url.startswith("http"):
                    return self.send(400, {"error": "у плитки нет адреса http(s)://"})
                return self.send(200, grab_icon(url))
            m = re.fullmatch(r"/(bg|icons)/([\w.\-]+)", p)
            if m or p == "/hostfile":
                f = os.path.join(BG_DIR if m and m.group(1) == "bg" else ICON_DIR, m.group(2)) if m else \
                    safe_join(DISK_PATH, parse_qs(u.query).get("p", [""])[0])
                ext = os.path.splitext(f)[1].lower()
                if ext not in IMG_EXT or not os.path.isfile(f):
                    return self.send(404, {"error": "нет файла"})
                with open(f, "rb") as fh:
                    data = fh.read()
                self.send_response(200)
                self.send_header("Content-Type", IMG_EXT[ext])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                return self.wfile.write(data)
        except (ValueError, FileNotFoundError, NotADirectoryError, PermissionError) as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            return self.send(500, {"error": str(e)})
        # статика
        f = os.path.normpath(os.path.join(STATIC, (p.lstrip("/") or "index.html")))
        if not f.startswith(STATIC + os.sep) or not os.path.isfile(f):
            f = os.path.join(STATIC, "index.html")
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".png": "image/png",
                 ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json"}.get(os.path.splitext(f)[1], "application/octet-stream")
        with open(f, "rb") as fh:
            self.send(200, fh.read(), ctype)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/probe":  # проверка виджета из редактора, ещё до сохранения
            try:
                b = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                t, w = b.get("tile") or {}, b.get("widget") or {}
                with LOCK:
                    old = load_cfg()
                restore_secrets({"groups": [{"tiles": [{**t, "widget": w}]}]}, old)
                return self.send(200, widget_data(t, w))
            except Exception as e:
                return self.send(400, {"error": str(e)})
        if u.path != "/api/upload":
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 25_000_000:
                raise ValueError("файл больше 25 МБ")
            data = self.rfile.read(n)
            ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(
                (self.headers.get("Content-Type") or "").split(";")[0].strip())
            if not ext:
                raise ValueError("нужна картинка JPG, PNG, WEBP или GIF")
            base = re.sub(r"[^\w\-]+", "-", parse_qs(u.query).get("name", ["фон"])[0].rsplit(".", 1)[0])[:40].strip("-") or "bg"
            os.makedirs(BG_DIR, exist_ok=True)
            name = f"{base}-{int(time.time())}{ext}"
            with open(os.path.join(BG_DIR, name), "wb") as f:
                f.write(data)
            return self.send(200, {"name": name, "url": "bg/" + name})
        except Exception as e:
            return self.send(400, {"error": str(e)})

    def do_DELETE(self):
        m = re.fullmatch(r"/api/backgrounds/([\w.\-]+)", urlparse(self.path).path)
        if not m:
            return self.send(404, {"error": "not found"})
        try:
            os.remove(os.path.join(BG_DIR, m.group(1)))
        except FileNotFoundError:
            pass
        return self.send(200, {"deleted": m.group(1)})

    def do_PUT(self):
        if urlparse(self.path).path != "/api/config":
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 2_000_000:
                raise ValueError("слишком большой конфиг")
            c = json.loads(self.rfile.read(n))
            if not isinstance(c.get("groups"), list):
                raise ValueError("нет групп")
            with LOCK:
                c = restore_secrets(c, load_cfg())
                save_cfg(c)
            _cache.clear()
            return self.send(200, public_cfg(c))
        except Exception as e:
            return self.send(400, {"error": str(e)})


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    print(f"TOFA Home: http://0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
