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
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(APP_DIR, "static")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DISK_PATH = os.environ.get("DISK_PATH", "/host-data")  # том /DATA хоста — для места на диске
PORT = int(os.environ.get("PORT", "8080"))
CFG = os.path.join(DATA_DIR, "config.json")
HOST = os.environ.get("SERVER_IP", "192.168.1.101")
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
        "showClock": True, "showStats": True, "showSearch": True, "showDesc": True, "showStatus": True,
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


def fetch(url, timeout=5, limit=500_000):
    req = urllib.request.Request(url, headers={"User-Agent": "TOFA-Home/1.0", "Accept": "application/json,*/*"})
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


def widgets():
    tiles = [t for t in all_tiles(load_cfg()) if (t.get("widget") or {}).get("url")]
    futs = {t["id"]: POOL.submit(cached, "w:" + t["widget"]["url"], 20, lambda u=t["widget"]["url"]: get_json(u)) for t in tiles}
    return {k: f.result() for k, f in futs.items()}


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
                    return self.send(200, load_cfg())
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
            if p == "/api/health":
                return self.send(200, {"ok": True})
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
                save_cfg(c)
            _cache.clear()
            return self.send(200, c)
        except Exception as e:
            return self.send(400, {"error": str(e)})


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    print(f"TOFA Home: http://0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
