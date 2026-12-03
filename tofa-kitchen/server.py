#!/usr/bin/env python3
"""
TOFA Кухня — холодильник, рецепты и покупки на домашнем сервере.
Python 3 (только стандартная библиотека) + SQLite.

Данные:     /data/kitchen.db  (папка монтируется с хоста)
Интерфейс:  /app/static/index.html
Порт:       8080 внутри контейнера

Штрихкоды ищутся в Open Food Facts (бесплатная открытая база) и запоминаются у тебя.
Рецепты импортируются со сторонних сайтов по разметке schema.org/Recipe (её есть почти везде).
Напоминание о сроках годности приходит в Telegram — тот же бот, что у TOFA3D Filament
(/config/report.json или переменные TG_TOKEN / TG_CHAT_ID).
"""

import html as htmlmod
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urljoin, urlparse

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
STATIC_DIR = os.path.join(APP_DIR, "static")
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.path.join(DATA_DIR, "kitchen.db")
UA = "TOFA-Kitchen/1.0 (home server; https://github.com/Tofa227)"
BROWSER_UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"

_lock = threading.Lock()

DEFAULT_SETTINGS = {
    "tg_notify": True,      # напоминать в Telegram
    "notify_hour": 9,       # во сколько (по времени сервера)
    "notify_days": 2,       # за сколько дней до конца срока
    "default_days": 7,      # срок по умолчанию, если неизвестен
}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, qty REAL DEFAULT 1, unit TEXT DEFAULT 'шт', place TEXT DEFAULT 'fridge',
            expires TEXT DEFAULT '', opened INTEGER DEFAULT 0, barcode TEXT DEFAULT '',
            img TEXT DEFAULT '', emoji TEXT DEFAULT '', cat TEXT DEFAULT '', created_at REAL);
        CREATE TABLE IF NOT EXISTS barcodes(
            code TEXT PRIMARY KEY, name TEXT, brand TEXT DEFAULT '', qty_text TEXT DEFAULT '',
            qty REAL DEFAULT 1, unit TEXT DEFAULT 'шт', img TEXT DEFAULT '', cat TEXT DEFAULT '',
            emoji TEXT DEFAULT '', place TEXT DEFAULT 'fridge', shelf_days INTEGER DEFAULT 0,
            kcal REAL DEFAULT 0, source TEXT DEFAULT '', updated_at REAL);
        CREATE TABLE IF NOT EXISTS recipes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, emoji TEXT DEFAULT '🍽️', img TEXT DEFAULT '', cat TEXT DEFAULT '',
            level TEXT DEFAULT '', time_min INTEGER DEFAULT 0, servings INTEGER DEFAULT 2,
            ingredients TEXT DEFAULT '[]', steps TEXT DEFAULT '[]', source TEXT DEFAULT '',
            notes TEXT DEFAULT '', fav INTEGER DEFAULT 0, from_catalog TEXT DEFAULT '', created_at REAL);
        CREATE TABLE IF NOT EXISTS shop(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, qty TEXT DEFAULT '', done INTEGER DEFAULT 0, recipe TEXT DEFAULT '', created_at REAL);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        """)
        # 55 рецептов из TOFA Life Hub — один раз, при первом запуске
        if not con.execute("SELECT 1 FROM settings WHERE key='_seeded'").fetchone():
            try:
                with open(os.path.join(APP_DIR, "seed_recipes.json"), encoding="utf-8") as f:
                    for r in json.load(f):
                        con.execute(
                            "INSERT INTO recipes(name,emoji,cat,level,time_min,servings,ingredients,steps,from_catalog,created_at)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (r["name"], r.get("emoji") or "🍽️", r.get("cat") or "", r.get("level") or "",
                             int(r.get("time") or 0), int(r.get("serv") or 2),
                             json.dumps([{k: i[k] for k in ("n", "q", "k", "base")} for i in r["ing"]], ensure_ascii=False),
                             json.dumps(r["steps"], ensure_ascii=False), r["id"], time.time()))
            except FileNotFoundError:
                pass
            con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('_seeded','true')")


def row(r):
    return dict(r) if r else None


def recipe_row(r):
    d = dict(r)
    d["ingredients"] = json.loads(d["ingredients"] or "[]")
    d["steps"] = json.loads(d["steps"] or "[]")
    return d


def get_settings(con):
    s = dict(DEFAULT_SETTINGS)
    for r in con.execute("SELECT key, value FROM settings"):
        try:
            s[r["key"]] = json.loads(r["value"])
        except Exception:
            s[r["key"]] = r["value"]
    return s


def days_left(exp):
    if not exp:
        return None
    try:
        return (date.fromisoformat(exp[:10]) - date.today()).days
    except ValueError:
        return None


# ---------- поля ----------
ITEM_F = {"name": str, "qty": float, "unit": str, "place": str, "expires": str, "opened": int,
          "barcode": str, "img": str, "emoji": str, "cat": str}
BAR_F = {"name": str, "brand": str, "qty_text": str, "qty": float, "unit": str, "img": str, "cat": str,
         "emoji": str, "place": str, "shelf_days": int, "kcal": float}
REC_F = {"name": str, "emoji": str, "img": str, "cat": str, "level": str, "time_min": int, "servings": int,
         "source": str, "notes": str, "fav": int}
SHOP_F = {"name": str, "qty": str, "done": int, "recipe": str}


def clean(data, spec):
    out = {}
    for k, t in spec.items():
        if k in data:
            v = data[k]
            if t is str:
                out[k] = str(v if v is not None else "").strip()[:1000]
            elif t is int:
                out[k] = int(float(v or 0))
            else:
                out[k] = float(v or 0)
    return out


def insert(con, table, d):
    cur = con.execute(f"INSERT INTO {table}({','.join(d)}) VALUES({','.join('?' * len(d))})", list(d.values()))
    return cur.lastrowid


def update(con, table, key, kval, d):
    if d:
        con.execute(f"UPDATE {table} SET {','.join(k + '=?' for k in d)} WHERE {key}=?", list(d.values()) + [kval])


# ---------- сеть ----------
def http_get(url, accept="text/html,*/*", ua=BROWSER_UA, limit=3_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept,
                                               "Accept-Language": "ru,uk;q=0.9,hu;q=0.8,en;q=0.7"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read(limit).decode(r.headers.get_content_charset() or "utf-8", "replace"), r.geturl()


def tg_send(text):
    tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not (tok and chat):
        try:
            with open(os.environ.get("TOFA_CONFIG", "/config/report.json")) as f:
                c = json.load(f)
            tok, chat = c.get("TG_TOKEN"), c.get("TG_CHAT_ID")
        except Exception:
            return False
    if not (tok and chat):
        return False
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15).read()
        return True
    except Exception as e:
        log("Telegram:", e)
        return False


# ---------- штрихкоды: Open Food Facts ----------
# категория OFF → (эмодзи, своя категория, где хранить, срок в днях)
CATS = [
    ("frozen", "❄️", "Заморозка", "freezer", 90), ("ice-cream", "🍦", "Заморозка", "freezer", 90),
    ("eggs", "🥚", "Яйца", "fridge", 21), ("cheeses", "🧀", "Сыр", "fridge", 14),
    ("yogurts", "🥛", "Молочное", "fridge", 10), ("milks", "🥛", "Молочное", "fridge", 7),
    ("dairies", "🥛", "Молочное", "fridge", 7), ("butters", "🧈", "Молочное", "fridge", 30),
    ("sausages", "🌭", "Мясо", "fridge", 7), ("hams", "🥓", "Мясо", "fridge", 5),
    ("fishes", "🐟", "Рыба", "fridge", 3), ("seafood", "🦐", "Рыба", "fridge", 3),
    ("meats", "🥩", "Мясо", "fridge", 3), ("poultr", "🍗", "Мясо", "fridge", 3),
    ("breads", "🍞", "Хлеб", "pantry", 4), ("fruits", "🍎", "Фрукты", "fridge", 7),
    ("vegetables", "🥕", "Овощи", "fridge", 7), ("salads", "🥗", "Овощи", "fridge", 4),
    ("juices", "🧃", "Напитки", "pantry", 180), ("beverages", "🥤", "Напитки", "pantry", 180),
    ("sauces", "🫙", "Соусы", "fridge", 60), ("condiments", "🫙", "Соусы", "pantry", 180),
    ("chocolates", "🍫", "Сладкое", "pantry", 180), ("snacks", "🍪", "Сладкое", "pantry", 120),
    ("sweets", "🍬", "Сладкое", "pantry", 180), ("pastas", "🍝", "Крупы", "pantry", 365),
    ("cereals", "🌾", "Крупы", "pantry", 365), ("rices", "🍚", "Крупы", "pantry", 365),
    ("canned", "🥫", "Консервы", "pantry", 365), ("coffees", "☕", "Напитки", "pantry", 365),
    ("teas", "🍵", "Напитки", "pantry", 365), ("spices", "🧂", "Специи", "pantry", 365),
]
UNIT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|l|db|pcs)\b", re.I)


def off_lookup(code):
    url = (f"https://world.openfoodfacts.org/api/v2/product/{code}.json?fields=product_name,product_name_ru,"
           "product_name_uk,product_name_hu,product_name_en,generic_name,brands,quantity,image_front_small_url,"
           "image_front_url,categories_tags,nutriments")
    j = json.loads(http_get(url, "application/json", ua=UA)[0])
    if j.get("status") != 1:
        return None
    p = j.get("product") or {}
    name = next((p.get(k) for k in ("product_name_ru", "product_name_uk", "product_name_hu", "product_name",
                                    "product_name_en", "generic_name") if p.get(k)), "")
    tags = " ".join(p.get("categories_tags") or [])
    emoji, cat, place, days = "🛒", "", "fridge", 0
    for key, e, c, pl, d in CATS:
        if key in tags:
            emoji, cat, place, days = e, c, pl, d
            break
    qty_text = p.get("quantity") or ""
    qty, unit = 1, "шт"
    m = UNIT_RE.search(qty_text)
    if m:
        qty = float(m.group(1).replace(",", "."))
        unit = {"kg": "кг", "g": "г", "ml": "мл", "cl": "мл", "l": "л", "db": "шт", "pcs": "шт"}[m.group(2).lower()]
        if m.group(2).lower() == "cl":
            qty *= 10
    kcal = (p.get("nutriments") or {}).get("energy-kcal_100g") or 0
    return {"code": code, "name": name.strip(), "brand": (p.get("brands") or "").split(",")[0].strip(),
            "qty_text": qty_text, "qty": qty, "unit": unit, "img": p.get("image_front_small_url") or p.get("image_front_url") or "",
            "cat": cat, "emoji": emoji, "place": place, "shelf_days": days, "kcal": round(float(kcal or 0)),
            "source": "openfoodfacts"}


def barcode(code):
    code = re.sub(r"\D", "", code or "")
    if not 6 <= len(code) <= 14:
        raise ValueError("непохоже на штрихкод")
    with _lock, db() as con:
        r = con.execute("SELECT * FROM barcodes WHERE code=?", (code,)).fetchone()
    if r:
        return {"found": True, "cached": True, **row(r)}
    try:
        d = off_lookup(code)
    except Exception as e:
        log("OFF:", e)
        return {"found": False, "code": code, "error": "Open Food Facts не ответил"}
    if not d:
        return {"found": False, "code": code}
    with _lock, db() as con:
        d["updated_at"] = time.time()
        con.execute(f"INSERT OR REPLACE INTO barcodes({','.join(d)}) VALUES({','.join('?' * len(d))})", list(d.values()))
    return {"found": True, **d}


# ---------- импорт рецепта по ссылке (schema.org/Recipe) ----------
UNITS = (r"кг|г|гр|мг|мл|л|шт|штук[аи]?|ст\.?\s?л\.?|ч\.?\s?л\.?|стакан\w*|зубч\w*|щепотк\w*|пучо?к\w*|банк\w*|упаковк\w*|"
         r"kg|g|mg|ml|l|dl|cl|tbsp|tsp|cups?|oz|lbs?|pcs|pieces?|cloves?|"
         r"db|dkg|ek|kk|evőkanál|teáskanál|gerezd|csipet|bögre")
ING_RE = re.compile(r"^\s*((?:\d+[.,]?\d*|\d+/\d+|[½¼¾⅓⅔])(?:\s*[-–]\s*\d+[.,]?\d*)?)\s*(" + UNITS + r")?\.?\s+(.+)$", re.I)
BASE_RE = re.compile(r"^(соль|вода|специи|перец молот|черн\w* перец|перец черн|масло (растит|подсолн|оливк)|"
                     r"salt|water|black pepper|pepper|oil|olive oil|só|víz|bors|olaj)\b", re.I)


def strip_tags(s):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", str(s or "")))).strip()


def iso_minutes(s):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?", str(s or ""))
    if not m:
        return 0
    d, h, mi = (int(x or 0) for x in m.groups())
    return d * 1440 + h * 60 + mi


def parse_ingredient(s):
    s = strip_tags(s)
    m = ING_RE.match(s)
    if m:
        q = (m.group(1) + (" " + m.group(2) if m.group(2) else "")).strip()
        n = m.group(3).strip(" ,")
    else:
        # «Мука — 200 г» / «Яйца: 2 шт» / «Соль по вкусу»
        m2 = re.match(r"^(.+?)\s*[—–:-]\s*(.+)$", s) or re.match(r"^(.+?)\s+(по вкусу|щепотка|для жарки|для подачи)$", s, re.I)
        n, q = (m2.group(1).strip(), m2.group(2).strip()) if m2 else (s, "")
    n = n[:1].upper() + n[1:] if n else n
    return {"n": n[:120], "q": q[:40], "k": [], "base": bool(BASE_RE.match(n))}


def parse_steps(ins):
    out = []

    def walk(x):
        if isinstance(x, str):
            out.extend(p for p in (strip_tags(t) for t in re.split(r"\n+|(?<=\.)\s{2,}", x)) if p)
        elif isinstance(x, list):
            for y in x:
                walk(y)
        elif isinstance(x, dict):
            if x.get("itemListElement"):
                walk(x["itemListElement"])
            elif x.get("text") or x.get("name"):
                out.append(strip_tags(x.get("text") or x.get("name")))
    walk(ins)
    return [s for s in out if s][:60]


def import_recipe(url):
    if not re.match(r"^https?://[^/]+\.[^/]+", url or ""):
        raise ValueError("нужна ссылка, начинающаяся с https://")
    html, final = http_get(url)
    found = None
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>([\s\S]*?)</script>', html, re.I):
        try:
            stack = [json.loads(m.group(1).strip())]
        except Exception:
            continue
        while stack and not found:
            o = stack.pop()
            if isinstance(o, list):
                stack.extend(o)
            elif isinstance(o, dict):
                t = o.get("@type") or []
                if "Recipe" in (t if isinstance(t, list) else [t]):
                    found = o
                elif "@graph" in o:
                    stack.append(o["@graph"])
                elif isinstance(o.get("mainEntity"), (dict, list)):
                    stack.append(o["mainEntity"])
        if found:
            break
    if not found:
        raise ValueError("на странице нет разметки рецепта (schema.org/Recipe) — добавь рецепт вручную")
    img = found.get("image")
    if isinstance(img, list):
        img = img[0] if img else ""
    if isinstance(img, dict):
        img = img.get("url") or ""
    y = found.get("recipeYield")
    y = y[0] if isinstance(y, list) and y else y
    ym = re.search(r"\d+", str(y or ""))
    cat = found.get("recipeCategory")
    cat = cat[0] if isinstance(cat, list) and cat else cat
    tmin = iso_minutes(found.get("totalTime")) or (iso_minutes(found.get("prepTime")) + iso_minutes(found.get("cookTime")))
    ings = [parse_ingredient(s) for s in (found.get("recipeIngredient") or found.get("ingredients") or []) if strip_tags(s)]
    return {"name": strip_tags(found.get("name"))[:150], "img": urljoin(final, img) if img else "",
            "servings": int(ym.group(0)) if ym else 2, "time_min": tmin, "cat": strip_tags(cat)[:40],
            "ingredients": ings, "steps": parse_steps(found.get("recipeInstructions")),
            "notes": strip_tags(found.get("description"))[:500], "source": final, "emoji": "🍽️", "level": ""}


# ---------- сводка и напоминания ----------
def summary():
    with _lock, db() as con:
        st = get_settings(con)
        items = [row(r) for r in con.execute("SELECT name, expires FROM items")]
        shop_n = con.execute("SELECT COUNT(*) FROM shop WHERE done=0").fetchone()[0]
        rec_n = con.execute("SELECT COUNT(*) FROM recipes").fetchone()[0]
    soon = [i for i in items if (d := days_left(i["expires"])) is not None and 0 <= d <= st["notify_days"]]
    expired = [i for i in items if (d := days_left(i["expires"])) is not None and d < 0]
    return {"items": len(items), "soon": len(soon), "expired": len(expired), "shop": shop_n, "recipes": rec_n}


def reminder_text(con, st):
    lines, soon, gone = [], [], []
    for r in con.execute("SELECT name, expires, qty, unit FROM items WHERE expires<>'' ORDER BY expires"):
        d = days_left(r["expires"])
        if d is None:
            continue
        if d < 0:
            gone.append(f"• {r['name']} — просрочено {-d} дн.")
        elif d <= int(st["notify_days"]):
            soon.append(f"• {r['name']} — {'сегодня' if d == 0 else 'завтра' if d == 1 else f'через {d} дн.'}")
    if not soon and not gone:
        return ""
    if soon:
        lines += ["🧊 Скоро истекает:"] + soon
    if gone:
        lines += (["", "⚠️ Уже просрочено:"] if soon else ["⚠️ Уже просрочено:"]) + gone
    return "\n".join(lines)


def reminder_loop():
    while True:
        try:
            with _lock, db() as con:
                st = get_settings(con)
                today = date.today().isoformat()
                due = st.get("tg_notify") and datetime.now().hour >= int(st["notify_hour"]) and st.get("_last_notify") != today
                text = reminder_text(con, st) if due else ""
                if due:
                    con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('_last_notify',?)", (json.dumps(today),))
            if text:
                tg_send(text)
        except Exception as e:
            log("напоминание:", e)
        time.sleep(600)


# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def err(self, msg, code=400):
        self.send_json({"error": msg}, code)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5_000_000:
            raise ValueError("слишком большой запрос")
        return json.loads(self.rfile.read(n).decode() or "{}") if n else {}

    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not full.startswith(os.path.normpath(STATIC_DIR) + os.sep) or not os.path.isfile(full):
            full = os.path.join(STATIC_DIR, "index.html")
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".png": "image/png", ".svg": "image/svg+xml", ".webmanifest": "application/manifest+json",
                 ".txt": "text/plain; charset=utf-8"}.get(os.path.splitext(full)[1], "application/octet-stream")
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def route(self, method):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        if not path.startswith("/api"):
            return self.static(path) if method == "GET" else self.err("not found", 404)
        try:
            # сетевые запросы — без общей блокировки базы
            m = re.fullmatch(r"/api/barcode/(\d{6,14})", path)
            if m and method == "GET":
                return self.send_json(barcode(m.group(1)))
            if path == "/api/recipes/import" and method == "POST":
                return self.send_json(import_recipe(str(self.body().get("url") or "").strip()))
            if path == "/api/summary":
                return self.send_json(summary())
            if path == "/api/notify-test" and method == "POST":
                with _lock, db() as con:
                    text = reminder_text(con, get_settings(con)) or "🧊 Всё свежее — ничего не истекает."
                return self.send_json({"sent": tg_send(text), "text": text})
            with _lock, db() as con:
                return self.api(method, path, con)
        except KeyError as e:
            return self.err(str(e).strip("'"), 404)
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self.err(str(e))
        except Exception as e:  # noqa
            log("ошибка:", repr(e))
            return self.err(f"ошибка сервера: {e}", 500)

    def api(self, method, path, con):
        if path == "/api/health":
            return self.send_json({"ok": True})

        # ----- холодильник -----
        if path == "/api/items" and method == "GET":
            return self.send_json([row(r) for r in con.execute(
                "SELECT * FROM items ORDER BY CASE WHEN expires='' THEN 1 ELSE 0 END, expires, name")])
        if path == "/api/items" and method == "POST":
            b = self.body()
            d = clean(b, ITEM_F)
            if not d.get("name"):
                raise ValueError("нет названия")
            d["created_at"] = time.time()
            iid = insert(con, "items", d)
            # запомнить исправления для этого штрихкода, чтобы в следующий раз было сразу правильно
            if d.get("barcode") and b.get("remember"):
                bd = clean(b, BAR_F)
                bd["shelf_days"] = int(b.get("shelf_days") or 0)
                ex = con.execute("SELECT code FROM barcodes WHERE code=?", (d["barcode"],)).fetchone()
                bd["updated_at"] = time.time()
                if ex:
                    update(con, "barcodes", "code", d["barcode"], bd)
                else:
                    insert(con, "barcodes", {"code": d["barcode"], "source": "вручную", **bd})
            return self.send_json(row(con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()), 201)
        m = re.fullmatch(r"/api/items/(\d+)(/use)?", path)
        if m:
            iid = int(m.group(1))
            it = con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()
            if not it:
                raise KeyError("продукт не найден")
            if m.group(2) and method == "POST":
                used = float(self.body().get("qty") or it["qty"] or 0)
                left = round((it["qty"] or 0) - used, 3)
                if left <= 0:
                    con.execute("DELETE FROM items WHERE id=?", (iid,))
                    return self.send_json({"deleted": iid})
                con.execute("UPDATE items SET qty=? WHERE id=?", (left, iid))
                return self.send_json(row(con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()))
            if method == "PUT":
                update(con, "items", "id", iid, clean(self.body(), ITEM_F))
                return self.send_json(row(con.execute("SELECT * FROM items WHERE id=?", (iid,)).fetchone()))
            if method == "DELETE":
                con.execute("DELETE FROM items WHERE id=?", (iid,))
                return self.send_json({"deleted": iid})

        # ----- рецепты -----
        if path == "/api/recipes" and method == "GET":
            return self.send_json([recipe_row(r) for r in con.execute("SELECT * FROM recipes ORDER BY fav DESC, name")])
        if path == "/api/recipes" and method == "POST":
            b = self.body()
            d = clean(b, REC_F)
            if not d.get("name"):
                raise ValueError("нет названия")
            d["ingredients"] = json.dumps(b.get("ingredients") or [], ensure_ascii=False)
            d["steps"] = json.dumps(b.get("steps") or [], ensure_ascii=False)
            d["created_at"] = time.time()
            rid = insert(con, "recipes", d)
            return self.send_json(recipe_row(con.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()), 201)
        m = re.fullmatch(r"/api/recipes/(\d+)", path)
        if m:
            rid = int(m.group(1))
            if not con.execute("SELECT 1 FROM recipes WHERE id=?", (rid,)).fetchone():
                raise KeyError("рецепт не найден")
            if method == "PUT":
                b = self.body()
                d = clean(b, REC_F)
                for k in ("ingredients", "steps"):
                    if k in b:
                        d[k] = json.dumps(b[k] or [], ensure_ascii=False)
                update(con, "recipes", "id", rid, d)
                return self.send_json(recipe_row(con.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone()))
            if method == "DELETE":
                con.execute("DELETE FROM recipes WHERE id=?", (rid,))
                return self.send_json({"deleted": rid})

        # ----- покупки -----
        if path == "/api/shop" and method == "GET":
            return self.send_json([row(r) for r in con.execute("SELECT * FROM shop ORDER BY done, id DESC")])
        if path == "/api/shop" and method == "POST":
            b = self.body()
            names = b.get("names") or [b]
            have = {r["name"].lower() for r in con.execute("SELECT name FROM shop WHERE done=0")}
            added = 0
            for x in names:
                d = clean(x if isinstance(x, dict) else {"name": x}, SHOP_F)
                if d.get("name") and d["name"].lower() not in have:
                    d["created_at"] = time.time()
                    insert(con, "shop", d)
                    have.add(d["name"].lower())
                    added += 1
            return self.send_json({"added": added}, 201)
        if path == "/api/shop/to-fridge" and method == "POST":
            st = get_settings(con)
            exp = (date.today() + timedelta(days=int(st["default_days"]))).isoformat()
            got = con.execute("SELECT * FROM shop WHERE done=1").fetchall()
            for s in got:
                qm = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*(.*)", s["qty"] or "")
                insert(con, "items", {"name": s["name"], "qty": float(qm.group(1).replace(",", ".")) if qm else 1,
                                      "unit": (qm.group(2).strip() if qm else "") or "шт", "place": "fridge",
                                      "expires": exp, "emoji": "🛒", "created_at": time.time()})
            con.execute("DELETE FROM shop WHERE done=1")
            return self.send_json({"moved": len(got)})
        if path == "/api/shop/clear" and method == "POST":
            con.execute("DELETE FROM shop WHERE done=1")
            return self.send_json({"ok": True})
        m = re.fullmatch(r"/api/shop/(\d+)", path)
        if m:
            sid = int(m.group(1))
            if method == "PUT":
                update(con, "shop", "id", sid, clean(self.body(), SHOP_F))
                return self.send_json(row(con.execute("SELECT * FROM shop WHERE id=?", (sid,)).fetchone()))
            if method == "DELETE":
                con.execute("DELETE FROM shop WHERE id=?", (sid,))
                return self.send_json({"deleted": sid})

        # ----- настройки, резервная копия -----
        if path == "/api/settings" and method == "GET":
            return self.send_json({k: v for k, v in get_settings(con).items() if not k.startswith("_")})
        if path == "/api/settings" and method == "PUT":
            for k, v in self.body().items():
                if k in DEFAULT_SETTINGS:
                    con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, json.dumps(v)))
            return self.send_json({k: v for k, v in get_settings(con).items() if not k.startswith("_")})
        if path == "/api/export" and method == "GET":
            return self.send_json({
                "exported_at": time.time(),
                "items": [row(r) for r in con.execute("SELECT * FROM items")],
                "recipes": [recipe_row(r) for r in con.execute("SELECT * FROM recipes")],
                "shop": [row(r) for r in con.execute("SELECT * FROM shop")],
                "barcodes": [row(r) for r in con.execute("SELECT * FROM barcodes")],
                "settings": get_settings(con)})

        return self.err("not found", 404)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")


if __name__ == "__main__":
    init_db()
    threading.Thread(target=reminder_loop, daemon=True).start()
    log(f"TOFA Кухня: http://0.0.0.0:{PORT}  (база {DB_PATH})")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
