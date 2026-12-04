#!/usr/bin/env python3
"""
Кошелёк — маленький сервер для домашнего сервера.

Раздаёт приложение из папки public/ и хранит все данные в одном JSON-файле
(/data/koshelek.json). Раз в день делает копию в /data/backups (хранит 30 штук).
Только стандартная библиотека Python, ничего ставить не нужно.

Переменные окружения:
  PORT               порт внутри контейнера (по умолчанию 8000)
  DATA_DIR           где лежат данные (по умолчанию /data)
  KOSHELEK_PASSWORD  если задан — браузер спросит логин/пароль (логин любой)
"""
import base64
import hmac
import json
import mimetypes
import os
import shutil
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", "8000"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
PUBLIC = (Path(__file__).parent / "public").resolve()
PASSWORD = os.environ.get("KOSHELEK_PASSWORD", "")
STATE_FILE = DATA_DIR / "koshelek.json"
BACKUP_DIR = DATA_DIR / "backups"
KEEP_BACKUPS = 30
MAX_BODY = 10 * 1024 * 1024

LOCK = threading.Lock()
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("image/svg+xml", ".svg")


def load():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": None, "updated": 0}


def backup_once_a_day():
    if not STATE_FILE.exists():
        return
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"koshelek-{date.today().isoformat()}.json"
    if not target.exists():
        shutil.copy2(STATE_FILE, target)
        old = sorted(BACKUP_DIR.glob("koshelek-*.json"))[:-KEEP_BACKUPS]
        for f in old:
            f.unlink(missing_ok=True)


def store(state, updated):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    backup_once_a_day()
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"state": state, "updated": updated}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def summary(cur):
    """Короткая сводка текущего месяца для плитки на TOFA Home."""
    try:
        S = json.loads(cur.get("state") or "{}")
    except Exception:
        S = {}
    month = date.today().isoformat()[:7]
    inc = out = 0.0
    n_month = 0
    for op in S.get("ops") or []:
        d = str(op.get("date") or "")
        if op.get("skip") or not d:
            continue
        if d[:7] == month or (op.get("rep") and d[:7] <= month):
            try:
                a = float(op.get("amount") or 0)
            except (TypeError, ValueError):
                a = 0
            if op.get("type") == "in":
                inc += a
            else:
                out += a
            n_month += 1
    return {"month": month, "income": round(inc), "expenses": round(out), "left": round(inc - out),
            "ops": n_month, "currency": S.get("currency") or "HUF"}


class Handler(BaseHTTPRequestHandler):
    server_version = "Koshelek/1.0"

    def log_message(self, fmt, *args):  # короче логи
        if not self.path.startswith("/api/"):
            return
        super().log_message(fmt, *args)

    # ---------- helpers ----------
    def authorized(self):
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                _, pw = base64.b64decode(h[6:]).decode("utf-8").split(":", 1)
                if hmac.compare_digest(pw, PASSWORD):
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Koshelek", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------- routes ----------
    def do_GET(self):
        if not self.authorized():
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/state":
            with LOCK:
                return self.send_json(200, load())
        if path == "/api/health":
            return self.send_json(200, {"ok": True})
        if path == "/api/summary":
            with LOCK:
                return self.send_json(200, summary(load()))
        if path == "/":
            path = "/index.html"
        f = (PUBLIC / path.lstrip("/")).resolve()
        if PUBLIC not in f.parents or not f.is_file():
            self.send_error(404)
            return
        data = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                         + ("; charset=utf-8" if f.suffix in (".html", ".webmanifest", ".js", ".css") else ""))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_PUT(self):
        if not self.authorized():
            return
        if self.path.split("?", 1)[0] != "/api/state":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY:
            return self.send_json(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(length))
            state = body["state"]
            json.loads(state)  # должен быть корректный JSON
            base = int(body.get("base", 0))
            force = bool(body.get("force", False))
        except Exception:
            return self.send_json(400, {"error": "bad request"})
        with LOCK:
            cur = load()
            # кто-то другой сохранил раньше — не затираем чужие изменения
            if not force and cur.get("updated") and base != cur["updated"]:
                return self.send_json(409, cur)
            updated = max(int(time.time() * 1000), int(cur.get("updated") or 0) + 1)
            store(state, updated)
        self.send_json(200, {"updated": updated})


if __name__ == "__main__":
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Кошелёк слушает порт {PORT}, данные в {STATE_FILE}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
