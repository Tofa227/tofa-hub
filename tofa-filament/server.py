#!/usr/bin/env python3
"""
TOFA3D Filament — склад филамента и калькулятор печати.
Самостоятельный сервер: Python 3 (только стандартная библиотека) + SQLite.

Данные: /data/filament.db  (папка монтируется с хоста)
Интерфейс: /app/static/index.html
Порт: 8080 внутри контейнера.
"""

import json
import os
import re
import sqlite3
import threading
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote, urljoin
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import html as htmlmod

import models
import printer

DATA_DIR = os.environ.get("DATA_DIR", "/data")
STATIC_DIR = os.environ.get("STATIC_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "static"))
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.path.join(DATA_DIR, "filament.db")
MODELS_DIR = os.path.join(DATA_DIR, "models")
PHOTOS_DIR = os.path.join(DATA_DIR, "photos")
MAX_PHOTO = 8 * 1024 * 1024
MAX_UPLOAD = 300 * 1024 * 1024

os.makedirs(MODELS_DIR, exist_ok=True)
_lock = threading.Lock()

SPOOL_FIELDS = ["brand", "material", "name", "color_hex", "net_weight", "spool_weight",
                "remaining", "price", "location", "ams_slot", "notes", "archived", "bought_at", "tray_uuid",
                "img", "link", "place", "barcode"]

DEFAULT_SETTINGS = {
    "currency": "Ft", "kwh_price": 70, "printer_watt": 150, "wear_per_hour": 100,
    "fail_pct": 10, "markup_pct": 100, "round_to": 100, "low_grams": 200,
    "default_price": 7000, "default_weight": 1000, "label_size": "50x30",
    "public_url": "",
    "printer_ip": "", "printer_code": "", "printer_serial": "",
    "auto_deduct": True, "tg_notify": True,
    "eur_rate": 400,
    "camera_url": "http://192.168.1.101:8090",   # USB-камера через ustreamer
    "camera_source": "printer",                    # printer | usb | off
    "go2rtc_url": "http://192.168.1.101:1984",     # go2rtc переводит RTSPS принтера в видео для браузера
    # стеллажи: полки нумеруются сверху (1 = верхняя), места на полке слева направо
    "racks": [{"id": "S1", "name": "Чёрный стеллаж", "rows": 5, "cols": 2},
              {"id": "S2", "name": "Серый стеллаж", "rows": 4, "cols": 2}],
    "revision_days": 30,
}
PRINTER_KEYS = {"printer_ip", "printer_code", "printer_serial"}
LINK = None


def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS spools(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            brand TEXT DEFAULT '', material TEXT DEFAULT 'PLA', name TEXT DEFAULT '',
            color_hex TEXT DEFAULT '#888888',
            net_weight REAL DEFAULT 1000, spool_weight REAL DEFAULT 250,
            remaining REAL DEFAULT 1000, price REAL,
            location TEXT DEFAULT '', ams_slot TEXT DEFAULT '', notes TEXT DEFAULT '',
            archived INTEGER DEFAULT 0, bought_at TEXT DEFAULT '',
            created_at REAL, updated_at REAL);
        CREATE TABLE IF NOT EXISTS usage(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            spool_id INTEGER, ts REAL, grams REAL, reason TEXT DEFAULT '', print_id INTEGER);
        CREATE TABLE IF NOT EXISTS prints(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL, name TEXT, qty INTEGER, hours REAL, grams REAL,
            cost REAL, price REAL, items TEXT, deducted INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS codes(
            code TEXT PRIMARY KEY, brand TEXT, material TEXT, name TEXT, color_hex TEXT,
            net_weight REAL, spool_weight REAL, price REAL, link TEXT, img TEXT, updated_at REAL);
        CREATE TABLE IF NOT EXISTS revisions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at REAL, finished_at REAL, items TEXT, applied INTEGER DEFAULT 0, note TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS shop(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT DEFAULT '', link TEXT DEFAULT '', img TEXT DEFAULT '', material TEXT DEFAULT '',
            color_hex TEXT DEFAULT '#888888', brand TEXT DEFAULT '',
            price REAL DEFAULT 0, kg REAL DEFAULT 1, qty INTEGER DEFAULT 1, done INTEGER DEFAULT 0, created_at REAL);
        CREATE TABLE IF NOT EXISTS ideas(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT DEFAULT '', link TEXT DEFAULT '', img TEXT DEFAULT '', author TEXT DEFAULT '',
            profile TEXT DEFAULT '', tag TEXT DEFAULT '', material TEXT DEFAULT 'PLA',
            grams REAL DEFAULT 0, minutes REAL DEFAULT 0, created_at REAL);
        CREATE TABLE IF NOT EXISTS models(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, product TEXT DEFAULT '', notes TEXT DEFAULT '', orig_name TEXT, size INTEGER,
            plates TEXT, created_at REAL, printed INTEGER DEFAULT 0, last_printed REAL,
            sent_at REAL, sent_name TEXT DEFAULT '');
        """)
        for sql in ("ALTER TABLE spools ADD COLUMN tray_uuid TEXT DEFAULT ''",
                    "ALTER TABLE prints ADD COLUMN source TEXT DEFAULT ''",
                    "ALTER TABLE prints ADD COLUMN note TEXT DEFAULT ''",
                    "ALTER TABLE spools ADD COLUMN img TEXT DEFAULT ''",
                    "ALTER TABLE spools ADD COLUMN link TEXT DEFAULT ''",
                    "ALTER TABLE spools ADD COLUMN place TEXT DEFAULT ''",
                    "ALTER TABLE spools ADD COLUMN barcode TEXT DEFAULT ''"):
            try:
                con.execute(sql)
            except sqlite3.OperationalError:
                pass
        # каталог MakerWorld из TOFA Life Hub — один раз, при первом запуске новой версии
        if not con.execute("SELECT 1 FROM settings WHERE key='_ideas_seeded'").fetchone():
            for it in SEED_IDEAS:
                con.execute("INSERT INTO ideas(name,link,img,author,profile,tag,grams,minutes,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                            (*it, time.time()))
            con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('_ideas_seeded','true')")


MW_IMG = "https://makerworld.bblmw.com/makerworld/model/{}?x-oss-process=image/resize,w_600/ignore-error,1"
SEED_IDEAS = [  # name, link, img, author, profile, tag, grams, minutes
    ("Сова-флекси, брелок", "https://makerworld.com/models/3192029", MW_IMG.format("US3ba7efdb22d1d9/design/11d4340bc9e90e5a.jpg"),
     "Goomol DIY", "0.2 мм · 15% · 2 стола (AMS)", "Брелоки", 51, 218),
    ("Призрачная леди — хранительница храма", "https://makerworld.com/models/1855829", MW_IMG.format("US66865ec861bdf2/design/2025-10-04_b35124fe4c4be8.png"),
     "StrabonZ", "одноцветная · 0.16 мм · 15%", "Фигурки", 48, 190),
    ("Беззубик — флекси-драконы + брелок", "https://makerworld.com/models/2111474", MW_IMG.format("US36d2291decd9d2/design/2025-12-13_20ffbfef7e5678.jpg"),
     "tristan (3dtmn)", "0.12 мм · 10% · 2 стола (AMS)", "Игрушки", 220, 1067),
    ("Тверкающий Гостфейс", "https://makerworld.com/models/1796793", MW_IMG.format("US9586770665c394/design/2025-09-15_d14c8919233368.jpg"),
     "Starlayer Studio", "0.2 мм · 8% · 2 стола", "Фигурки", 53, 297),
    ("Hollow Knight — мини-фигурка", "https://makerworld.com/models/1490707", MW_IMG.format("US3d7309ec3a0d8e/design/2025-06-05_f9afdb98792df.png"),
     "Lawson3D", "0.16 мм · 15% · 2 стола", "Фигурки", 12, 78),
    ("Флекси-самоед, игрушка / брелок", "https://makerworld.com/models/3088448", MW_IMG.format("US21e4c7ca1a296b/design/0ec897f227525576.png"),
     "Fluffy Tails", "0.2 мм · 15% · 3 стола (AMS)", "Игрушки", 213, 765),
]
SHOP_FIELDS = {"name": str, "link": str, "img": str, "material": str, "color_hex": str, "brand": str,
               "price": float, "kg": float, "qty": int, "done": int}
IDEA_FIELDS = {"name": str, "link": str, "img": str, "author": str, "profile": str, "tag": str, "material": str,
               "grams": float, "minutes": float}


def clean_fields(data, spec):
    out = {}
    for k, t in spec.items():
        if k in data:
            v = data[k]
            out[k] = (str(v or "").strip()[:500] if t is str else t(float(v or 0)) if t is int else float(v or 0))
    return out


# ---------- «цена и фото по ссылке» (раньше — Cloudflare Worker в TOFA Life Hub) ----------
UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
MATERIALS = ["PETG-CF", "PLA-CF", "PETG HF", "PETG", "PLA Matte", "PLA Silk", "PLA", "ABS", "ASA", "TPU", "PA", "PC"]


def http_get(url, accept="text/html,*/*"):
    req = Request(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "hu,en;q=0.8,ru;q=0.6"})
    with urlopen(req, timeout=15) as r:
        return r.read(2_000_000).decode(r.headers.get_content_charset() or "utf-8", "replace"), r.geturl()


_go2rtc_ok = {}


def _http_err_text(e):
    try:
        return f"{e} — {e.read(300).decode('utf-8', 'replace').strip()}"
    except Exception:  # noqa
        return str(e)


def go2rtc_stream(base, name, src):
    """Прописать камеру принтера в go2rtc (один раз; заново — если сменился IP)."""
    if _go2rtc_ok.get(name) == src:
        return
    from urllib.parse import quote
    mask = lambda u: re.sub(r"//[^@/]*@", "//***@", u or "")  # go2rtc прячет логин и код в ответе
    def have():
        with urlopen(f"{base}/api/streams", timeout=5) as r:
            cur = json.loads(r.read() or b"{}") or {}
        return name in cur, [mask(p.get("url")) for p in ((cur.get(name) or {}).get("producers") or [])]
    exists, urls = have()
    if not exists or mask(src) not in urls:
        try:
            if exists:
                urlopen(Request(f"{base}/api/streams?src={quote(name)}", method="DELETE"), timeout=5).close()
            urlopen(Request(f"{base}/api/streams?name={quote(name)}&src={quote(src, safe='')}", method="PUT"),
                    timeout=10).close()
        except HTTPError as e:
            exists, urls = have()  # go2rtc мог создать поток, но ответить ошибкой — проверяем
            if not exists or mask(src) not in urls:
                raise RuntimeError(_http_err_text(e))
    _go2rtc_ok[name] = src


def fetch_photo(sid, url):
    """Скачать фото катушки к себе: ссылки магазинов со временем умирают или не дают картинку чужим сайтам."""
    try:
        req = Request(url, headers={"User-Agent": UA, "Accept": "image/*,*/*", "Referer": url})
        with urlopen(req, timeout=15) as r:
            if not (r.headers.get_content_type() or "").startswith("image/"):
                return False
            data = r.read(MAX_PHOTO + 1)
        if len(data) > MAX_PHOTO:
            return False
        os.makedirs(PHOTOS_DIR, exist_ok=True)
        with open(os.path.join(PHOTOS_DIR, f"spool_{sid}.jpg"), "wb") as f:
            f.write(data)
        return True
    except Exception as e:  # noqa
        print(f"фото катушки #{sid}: {e}", flush=True)
        return False


def revision_reminder():
    """Раз в сутки: если с прошлой ревизии прошло больше N дней — напомнить в Telegram (не чаще раза в 3 дня)."""
    while True:
        time.sleep(3600)
        try:
            with _lock, db() as con:
                st = get_settings(con)
                days = float(st.get("revision_days") or 0)
                if not days:
                    continue
                last = con.execute("SELECT MAX(finished_at) m FROM revisions").fetchone()["m"]
                first = con.execute("SELECT MIN(created_at) m FROM spools").fetchone()["m"]
                base = last or first
                rem = con.execute("SELECT value FROM settings WHERE key='_rev_reminded'").fetchone()
                reminded = float(rem["value"]) if rem else 0
                now = time.time()
                if not base or now - base < days * 86400 or now - reminded < 3 * 86400:
                    continue
                con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('_rev_reminded', ?)", (str(now),))
            ago = f"{int((now - last) / 86400)} дн. назад" if last else "ещё ни разу"
            LINK._notify(f"📦 Пора сделать ревизию филамента (последняя — {ago}).\n"
                         "Склад → Ревизия: взвесь катушки и сверь с базой.")
        except Exception as e:  # noqa
            print("напоминание о ревизии:", e, flush=True)


def backfill_photos():
    """Один раз: катушкам, пришедшим из «Покупок» раньше (ссылка лежит в заметках), найти фото по ссылке."""
    with _lock, db() as con:
        rows = con.execute("SELECT id, notes FROM spools WHERE img='' AND link='' AND notes LIKE 'http%'").fetchall()
    for r in rows:
        url = r["notes"].strip()
        if " " in url or "\n" in url:
            continue
        try:
            img = link_meta(url).get("image") or ""
        except Exception:  # noqa
            img = ""
        with _lock, db() as con:
            con.execute("UPDATE spools SET link=?, img=?, notes='' WHERE id=?", (url, img, r["id"]))
        if img:
            fetch_photo(r["id"], img)


def parse_meta(html, base):
    def meta(name):
        m = re.search(r'<meta[^>]+(?:property|name|itemprop)=["\']' + re.escape(name) + r'["\'][^>]*>', html, re.I)
        if not m:
            return ""
        c = re.search(r'content=["\']([^"\']*)["\']', m.group(0), re.I)
        return htmlmod.unescape(c.group(1)).strip() if c else ""
    res = {"title": "", "image": "", "price": 0, "currency": ""}
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>([\s\S]*?)</script>', html, re.I):
        try:
            stack = [json.loads(m.group(1).strip())]
        except Exception:
            continue
        while stack:
            o = stack.pop()
            if isinstance(o, list):
                stack.extend(o)
                continue
            if not isinstance(o, dict):
                continue
            if "@graph" in o:
                stack.append(o["@graph"])
            t = o.get("@type") or []
            t = t if isinstance(t, list) else [t]
            if "Product" in t or "ProductGroup" in t:
                res["title"] = res["title"] or htmlmod.unescape(str(o.get("name") or ""))
                img = o.get("image")
                img = img[0] if isinstance(img, list) and img else img
                res["image"] = res["image"] or (img if isinstance(img, str) else (img or {}).get("url", "") if isinstance(img, dict) else "")
                offers = o.get("offers") or []
                offers = offers if isinstance(offers, list) else [offers]
                if not offers and o.get("hasVariant"):
                    for v in (o["hasVariant"] if isinstance(o["hasVariant"], list) else [o["hasVariant"]]):
                        vo = v.get("offers") or []
                        offers += vo if isinstance(vo, list) else [vo]
                for of in offers:
                    if not isinstance(of, dict):
                        continue
                    ps = of.get("priceSpecification") or {}
                    try:
                        p = float(re.sub(r"[\s\u00a0]", "", str(of.get("price") or of.get("lowPrice") or ps.get("price") or "")).replace(",", "."))
                    except ValueError:
                        p = 0
                    if p > 0:
                        res["price"] = res["price"] or p
                        res["currency"] = res["currency"] or of.get("priceCurrency") or ps.get("priceCurrency") or ""
                        break
    if not res["title"]:
        t = re.search(r"<title[^>]*>([^<]*)", html, re.I)
        res["title"] = meta("og:title") or (htmlmod.unescape(t.group(1)).strip() if t else "")
    res["image"] = res["image"] or meta("og:image") or meta("og:image:secure_url") or meta("twitter:image")
    if not res["price"]:
        p = meta("product:price:amount") or meta("og:price:amount") or meta("price")
        if not p:
            mm = re.search(r'itemprop=["\']price["\'][^>]*content=["\']([\d.,\s]+)["\']', html, re.I)
            p = mm.group(1) if mm else ""
        p = re.sub(r"\s", "", p)
        p = re.sub(r",(\d{1,2})$", r".\1", p).replace(",", "")
        try:
            res["price"] = float(p) if p else 0
        except ValueError:
            res["price"] = 0
        res["currency"] = res["currency"] or meta("product:price:currency") or meta("og:price:currency") or meta("priceCurrency")
    if res["image"] and not res["image"].startswith("http"):
        res["image"] = urljoin(base, res["image"])
    return res


def makerworld(url):
    """MakerWorld: название, автор, обложка, вес и время из первого профиля печати (если сайт отдаст)."""
    mid = re.search(r"/models/(\d+)", url).group(1)
    out = {"title": "", "image": "", "author": "", "profile": "", "grams": 0, "minutes": 0}
    try:
        j = json.loads(http_get(f"https://makerworld.com/api/v1/design-service/design/{mid}", "application/json")[0])
        out["title"] = j.get("title") or ""
        out["image"] = j.get("coverUrl") or ""
        out["author"] = (j.get("designCreator") or {}).get("name") or ""
        inst = [i for i in (j.get("instances") or []) if i.get("weight")]
        if inst:
            i = inst[0]
            out["profile"] = i.get("title") or ""
            out["grams"] = round(float(i.get("weight") or 0), 1)
            out["minutes"] = round(float(i.get("prediction") or 0) / 60)
    except Exception:
        pass
    if not out["title"]:
        try:
            html, base = http_get(url)
            m = parse_meta(html, base)
            out["title"], out["image"] = re.sub(r"\s*[-|]\s*MakerWorld.*$", "", m["title"]), out["image"] or m["image"]
        except Exception:
            pass
    return out


def link_meta(url):
    if not re.match(r"^https?://[^/]+\.[^/]+", url or ""):
        raise ValueError("нужна ссылка, начинающаяся с https://")
    if re.search(r"makerworld\.com/.*models/\d+", url):
        m = makerworld(url)
        if not m["title"]:
            raise ValueError("MakerWorld не ответил — впиши данные вручную")
        return {"kind": "makerworld", **m}
    html, final = http_get(url)
    res = parse_meta(html, final)
    if not res["price"] and re.search(r"/products/[^/?#]+", final):  # Shopify (store.bambulab.com и др.)
        try:
            u = urlparse(final)
            v = parse_qs(u.query).get("variant", [None])[0]
            j = json.loads(http_get(f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}.js", "application/json")[0])
            vr = next((x for x in j.get("variants", []) if str(x.get("id")) == v), (j.get("variants") or [None])[0])
            if vr:
                res["price"] = vr["price"] / 100
            res["title"] = res["title"] or j.get("title", "")
            fi = j.get("featured_image") or ""
            res["image"] = res["image"] or ("https:" + fi if fi.startswith("//") else fi)
        except Exception:
            pass
    t = (res["title"] or "") + " " + url
    a = re.search(r"(\d+(?:[.,]\d+)?)\s*kg", t, re.I)
    b = re.search(r"\b(250|500|750|1000|2000|3000)\s*g\b", t, re.I)
    res["kg"] = float(a.group(1).replace(",", ".")) if a else (int(b.group(1)) / 1000 if b else 0)
    up = t.upper()
    res["material"] = next((m for m in MATERIALS if m.upper() in up), "")
    res["brand"] = next((b for b in ["Bambu Lab", "eSun", "Elegoo", "Sunlu", "Polymaker", "Prusament", "Jayo", "Kingroon", "Fiberlogy", "Spectrum", "3DJake"]
                         if b.upper() in up), "")
    return {"kind": "shop", **res}


def row(r):
    return dict(r) if r else None


def get_settings(con):
    s = dict(DEFAULT_SETTINGS)
    for r in con.execute("SELECT key, value FROM settings WHERE key NOT LIKE '\\_%' ESCAPE '\\'"):
        try:
            s[r["key"]] = json.loads(r["value"])
        except Exception:
            s[r["key"]] = r["value"]
    return s


def summary():
    """Короткая сводка для виджета Homepage (TOFA Home)."""
    with _lock, db() as con:
        st = get_settings(con)
        sp = [dict(r) for r in con.execute("SELECT remaining, net_weight, price FROM spools WHERE archived=0")]
        models_n = con.execute("SELECT COUNT(*) FROM models").fetchone()[0]
        buy_n = con.execute("SELECT COUNT(*) FROM shop WHERE done=0").fetchone()[0]
        since = time.time() - 30 * 86400
        g30 = con.execute("SELECT COALESCE(SUM(grams),0) FROM prints WHERE ts>?", (since,)).fetchone()[0]
    low = sum(1 for x in sp if (x["remaining"] or 0) < float(st.get("low_grams") or 0))
    names = {"IDLE": "ожидание", "PREPARE": "подготовка", "RUNNING": "печать", "PAUSE": "пауза",
             "FINISH": "готово", "FAILED": "остановлена", "SLICING": "нарезка"}
    if not LINK or not LINK.connected:
        pstate, pct = ("не настроен" if not st.get("printer_ip") else "нет связи"), None
    else:
        with LINK.slock:
            gs, pct = LINK.state.get("gcode_state"), LINK.state.get("mc_percent")
        pstate = names.get(gs, gs or "—")
        if gs in ("RUNNING", "PAUSE") and isinstance(pct, (int, float)):
            pstate += f" {pct}%"
    return {"spools": len(sp), "kg": round(sum(x["remaining"] or 0 for x in sp) / 1000, 2), "low": low,
            "models": models_n, "grams_30d": round(g30), "printer": pstate, "percent": pct, "buy": buy_n}


def model_row(con, mid):
    r = con.execute("SELECT * FROM models WHERE id=?", (mid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["plates"] = json.loads(d["plates"] or "[]")
    return d


def remember_code(con, sid):
    """Катушка со штрихкодом пополняет справочник: следующую такую же заполним по коду."""
    sp = con.execute("SELECT * FROM spools WHERE id=?", (sid,)).fetchone()
    if not sp or not sp["barcode"]:
        return
    con.execute("INSERT OR REPLACE INTO codes(code, brand, material, name, color_hex, net_weight, spool_weight, price, "
                "link, img, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (sp["barcode"], sp["brand"], sp["material"], sp["name"], sp["color_hex"], sp["net_weight"],
                 sp["spool_weight"], sp["price"], sp["link"], sp["img"] if (sp["img"] or "").startswith("http") else "",
                 time.time()))


def clean_spool(data, partial=False):
    out = {}
    for k in SPOOL_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k in ("net_weight", "spool_weight", "remaining", "price"):
            v = None if v in ("", None) else float(v)
            if v is not None and v < 0:
                v = 0.0
        elif k == "tray_uuid":
            v = str(v or "").strip()[:64]
        elif k == "barcode":
            v = re.sub(r"\s+", "", str(v or ""))[:64]
        elif k == "archived":
            v = 1 if v else 0
        elif k == "color_hex":
            v = str(v or "#888888").strip()
            if not v.startswith("#"):
                v = "#" + v
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
                v = "#888888"
        else:
            v = str(v or "").strip()[:200]
        out[k] = v
    return out


def use_grams(con, spool_id, grams, reason="", print_id=None):
    sp = con.execute("SELECT * FROM spools WHERE id=?", (spool_id,)).fetchone()
    if not sp:
        raise KeyError(f"катушка #{spool_id} не найдена")
    new_rem = max(0.0, float(sp["remaining"] or 0) - float(grams))
    con.execute("UPDATE spools SET remaining=?, updated_at=? WHERE id=?", (new_rem, time.time(), spool_id))
    con.execute("INSERT INTO usage(spool_id, ts, grams, reason, print_id) VALUES(?,?,?,?,?)",
                (spool_id, time.time(), float(grams), reason, print_id))
    return new_rem


class Handler(BaseHTTPRequestHandler):
    server_version = "TofaFilament/1.0"

    def log_message(self, fmt, *args):
        pass  # тихо, чтобы не засорять логи

    # ---------- helpers ----------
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
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode() or "{}")

    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not full.startswith(os.path.normpath(STATIC_DIR)) or not os.path.isfile(full):
            full = os.path.join(STATIC_DIR, "index.html")
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript",
                 ".css": "text/css", ".png": "image/png", ".svg": "image/svg+xml",
                 ".json": "application/json", ".webmanifest": "application/manifest+json"
                 }.get(os.path.splitext(full)[1], "application/octet-stream")
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---------- routing ----------
    def route(self, method):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not path.startswith("/api"):
            if method == "GET":
                return self.static(path)
            return self.err("not found", 404)
        try:
            mm = re.fullmatch(r"/api/models(?:/(\d+)(/file|/send|/thumb/\d+)?)?", path)
            if mm and (method == "POST" and not mm.group(1) or (mm.group(2) or "").startswith(("/file", "/thumb"))
                       or mm.group(2) == "/send"):
                return self.models_io(method, mm)
            if path in ("/api/camera/stream", "/api/camera/snapshot") and method == "GET":
                return self.camera(path.rsplit("/", 1)[1])
            pm = re.fullmatch(r"/api/spools/(\d+)/photo", path)
            if pm:
                return self.spool_photo(method, int(pm.group(1)))
            if path == "/api/link-meta" and method == "GET":
                return self.send_json(link_meta(parse_qs(urlparse(self.path).query).get("url", [""])[0]))
            if path == "/api/summary" and method == "GET":
                return self.send_json(summary())
            if path == "/api/printer" and method == "GET":
                return self.send_json(LINK.status())
            if path == "/api/printer/reconnect" and method == "POST":
                LINK.reconnect()
                return self.send_json({"ok": True})
            with _lock, db() as con:
                return self.api(method, path, con)
        except KeyError as e:
            return self.err(str(e).strip("'"), 404)
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self.err(f"неверные данные: {e}")
        except Exception as e:  # noqa
            return self.err(f"ошибка сервера: {e}", 500)

    # ---------- камера: прокси к ustreamer (так она работает и через https/Tailscale, и снаружи) ----------
    def camera(self, what):
        with _lock, db() as con:
            st = get_settings(con)
        src = st.get("camera_source") or "printer"
        if src == "off":
            raise KeyError("камера выключена в настройках")
        if src == "printer":
            base = (st.get("go2rtc_url") or "").rstrip("/")
            ip, code = (st.get("printer_ip") or "").strip(), (st.get("printer_code") or "").strip()
            if not base or not ip or not code:
                return self.err("укажи IP и код принтера, и адрес go2rtc в настройках", 400)
            try:
                go2rtc_stream(base, "p2s", f"rtsps://bblp:{code}@{ip}:322/streaming/live/1")
            except Exception as e:  # noqa
                return self.err(f"go2rtc недоступен: {e}", 502)
            url = f"{base}/api/stream.mp4?src=p2s" if what == "stream" else f"{base}/api/frame.jpeg?src=p2s"
        else:
            base = (st.get("camera_url") or "").rstrip("/")
            if not base:
                raise KeyError("камера не настроена")
            url = f"{base}/{what}"
        try:
            r = urlopen(url, timeout=15)
        except HTTPError as e:
            return self.err(f"камера недоступна: {_http_err_text(e)}", 502)
        except Exception as e:  # noqa
            return self.err(f"камера недоступна: {e}", 502)
        with r:
            self.send_response(200)
            self.send_header("Content-Type", r.headers.get("Content-Type", "image/jpeg"))
            self.send_header("Cache-Control", "no-store")
            if what == "snapshot":
                data = r.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:  # поток идёт, пока зритель не закроет страницу
                while True:
                    chunk = r.read1(65536) if hasattr(r, "read1") else r.read(16384)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    # ---------- фото катушки: своё (загружено) или скачанное по ссылке, хранится у нас ----------
    def spool_photo(self, method, sid):
        full = os.path.join(PHOTOS_DIR, f"spool_{sid}.jpg")
        with _lock, db() as con:
            sp = con.execute("SELECT img FROM spools WHERE id=?", (sid,)).fetchone()
        if not sp:
            raise KeyError(f"катушка #{sid} не найдена")
        if method == "GET":
            if not os.path.isfile(full) and sp["img"].startswith("http"):
                fetch_photo(sid, sp["img"])
            if not os.path.isfile(full):
                raise KeyError("фото нет")
            return self.send_file(full, "image/jpeg")
        if method == "POST":  # тело — сама картинка (браузер уже уменьшил её до ~800px)
            n = int(self.headers.get("Content-Length") or 0)
            if not n or n > MAX_PHOTO:
                raise ValueError("пустой или слишком большой файл")
            data = self.rfile.read(n)
            os.makedirs(PHOTOS_DIR, exist_ok=True)
            with open(full, "wb") as f:
                f.write(data)
            img = "upload:" + str(int(time.time()))
        elif method == "DELETE":
            if os.path.isfile(full):
                os.remove(full)
            img = ""
        else:
            raise KeyError("not found")
        with _lock, db() as con:
            con.execute("UPDATE spools SET img=?, updated_at=? WHERE id=?", (img, time.time(), sid))
        return self.send_json({"ok": True, "img": img})

    # ---------- модели: загрузка / файлы / отправка (без глобальной блокировки) ----------
    def models_io(self, method, mm):
        mid, sub = mm.group(1), mm.group(2) or ""
        if not mid and method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if not n or n > MAX_UPLOAD:
                return self.err("пустой файл или больше 300 МБ")
            orig = unquote(self.headers.get("X-Filename") or "model.gcode.3mf")[:200]
            tmp = os.path.join(MODELS_DIR, f"upload-{time.time_ns()}.tmp")
            with open(tmp, "wb") as f:
                left = n
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            try:
                with _lock, db() as con:
                    cur = con.execute("INSERT INTO models(name, orig_name, size, created_at, plates) VALUES(?,?,?,?,?)",
                                      (re.sub(r"(\.gcode)?\.3mf$", "", orig, flags=re.I), orig, n, time.time(), "[]"))
                    mid = cur.lastrowid
                try:
                    plates = models.analyze_3mf(tmp, MODELS_DIR, mid)
                except Exception as e:
                    with _lock, db() as con:
                        con.execute("DELETE FROM models WHERE id=?", (mid,))
                    raise ValueError(str(e) if isinstance(e, ValueError) else f"не удалось прочитать 3MF: {e}")
                os.replace(tmp, os.path.join(MODELS_DIR, f"{mid}.gcode.3mf"))
                with _lock, db() as con:
                    con.execute("UPDATE models SET plates=? WHERE id=?", (json.dumps(plates), mid))
                    return self.send_json(model_row(con, mid), 201)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        mid = int(mid)
        with _lock, db() as con:
            m = model_row(con, mid)
            s = get_settings(con)
        if not m:
            raise KeyError(f"модель #{mid} не найдена")
        if sub == "/file":
            return self.send_file(os.path.join(MODELS_DIR, f"{mid}.gcode.3mf"), "application/octet-stream",
                                  models.printer_filename(m))
        if sub.startswith("/thumb/"):
            return self.send_file(os.path.join(MODELS_DIR, f"{mid}_p{int(sub[7:])}.png"), "image/png")
        if sub == "/send" and method == "POST":
            if not s.get("printer_ip") or not s.get("printer_code"):
                raise ValueError("принтер не настроен")
            name = models.printer_filename(m)
            try:
                steps = []
                size = models.upload_to_printer(s["printer_ip"], s["printer_code"],
                                                os.path.join(MODELS_DIR, f"{mid}.gcode.3mf"), name, log=steps)
            except Exception as e:
                print("отправка на принтер:", " → ".join(steps), "→", repr(e), flush=True)
                return self.err(f"не удалось отправить на принтер: {e} (шаги: {' → '.join(steps)})", 502)
            with _lock, db() as con:
                con.execute("UPDATE models SET sent_at=?, sent_name=? WHERE id=?", (time.time(), name, mid))
            return self.send_json({"ok": True, "name": name, "size": size})
        return self.err("not found", 404)

    def send_file(self, full, ctype, download=None):
        if not os.path.isfile(full):
            raise KeyError("файл не найден")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(os.path.getsize(full)))
        self.send_header("Cache-Control", "max-age=86400")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        with open(full, "rb") as f:
            while True:
                b = f.read(1 << 20)
                if not b:
                    break
                self.wfile.write(b)

    def api(self, method, path, con):
        m = re.fullmatch(r"/api/spools/(\d+)(/use|/weigh)?", path)

        if path == "/api/health":
            return self.send_json({"ok": True, "version": "5.9 (штрихкоды и AMS)"})
        if path == "/api/printer/ftp-test":
            st = get_settings(con)
            if not st.get("printer_ip") or not st.get("printer_code"):
                raise ValueError("принтер не настроен")
            return self.send_json(models.ftp_test(st["printer_ip"], st["printer_code"]))

        if path == "/api/spools" and method == "GET":
            rows = [row(r) for r in con.execute("SELECT * FROM spools ORDER BY archived, id")]
            return self.send_json(rows)

        if path == "/api/spools" and method == "POST":
            d = clean_spool(self.body())
            d.setdefault("remaining", d.get("net_weight", 1000))
            d["created_at"] = d["updated_at"] = time.time()
            keys = ",".join(d)
            cur = con.execute(f"INSERT INTO spools({keys}) VALUES({','.join('?' * len(d))})", list(d.values()))
            remember_code(con, cur.lastrowid)
            return self.send_json(row(con.execute("SELECT * FROM spools WHERE id=?", (cur.lastrowid,)).fetchone()), 201)

        if m and not m.group(2):
            sid = int(m.group(1))
            sp = con.execute("SELECT * FROM spools WHERE id=?", (sid,)).fetchone()
            if not sp:
                raise KeyError(f"катушка #{sid} не найдена")
            if method == "GET":
                out = row(sp)
                out["usage"] = [row(r) for r in con.execute(
                    "SELECT * FROM usage WHERE spool_id=? ORDER BY ts DESC LIMIT 50", (sid,))]
                return self.send_json(out)
            if method == "PUT":
                d = clean_spool(self.body(), partial=True)
                if d.get("place"):  # на одном месте — одна катушка: прежнюю «снимаем с полки»
                    con.execute("UPDATE spools SET place='' WHERE place=? AND id<>?", (d["place"], sid))
                if "img" in d and d["img"] != sp["img"]:
                    try:
                        os.remove(os.path.join(PHOTOS_DIR, f"spool_{sid}.jpg"))
                    except OSError:
                        pass
                if d:
                    d["updated_at"] = time.time()
                    con.execute(f"UPDATE spools SET {','.join(k + '=?' for k in d)} WHERE id=?",
                                list(d.values()) + [sid])
                    remember_code(con, sid)
                return self.send_json(row(con.execute("SELECT * FROM spools WHERE id=?", (sid,)).fetchone()))
            if method == "DELETE":
                try:
                    os.remove(os.path.join(PHOTOS_DIR, f"spool_{sid}.jpg"))
                except OSError:
                    pass
                con.execute("DELETE FROM spools WHERE id=?", (sid,))
                con.execute("DELETE FROM usage WHERE spool_id=?", (sid,))
                return self.send_json({"deleted": sid})

        if m and m.group(2) == "/use" and method == "POST":
            b = self.body()
            rem = use_grams(con, int(m.group(1)), float(b.get("grams", 0)), str(b.get("reason", ""))[:200])
            return self.send_json({"remaining": rem})

        if m and m.group(2) == "/weigh" and method == "POST":
            # Взвешивание: общий вес на весах минус пустая катушка = остаток
            sid = int(m.group(1))
            sp = con.execute("SELECT * FROM spools WHERE id=?", (sid,)).fetchone()
            if not sp:
                raise KeyError(f"катушка #{sid} не найдена")
            gross = float(self.body().get("gross", 0))
            rem = max(0.0, gross - float(sp["spool_weight"] or 0))
            diff = float(sp["remaining"] or 0) - rem
            con.execute("UPDATE spools SET remaining=?, updated_at=? WHERE id=?", (rem, time.time(), sid))
            con.execute("INSERT INTO usage(spool_id, ts, grams, reason) VALUES(?,?,?,?)",
                        (sid, time.time(), diff, f"взвешивание: {gross:.0f} г брутто"))
            return self.send_json({"remaining": rem, "diff": diff})

        if path == "/api/prints" and method == "GET":
            rows = []
            for r in con.execute("SELECT * FROM prints ORDER BY ts DESC LIMIT 200"):
                d = row(r)
                d["items"] = json.loads(d["items"] or "[]")
                rows.append(d)
            return self.send_json(rows)

        if path == "/api/prints" and method == "POST":
            b = self.body()
            items = b.get("items") or []
            qty = max(1, int(b.get("qty") or 1))
            cur = con.execute(
                "INSERT INTO prints(ts,name,qty,hours,grams,cost,price,items,deducted) VALUES(?,?,?,?,?,?,?,?,?)",
                (time.time(), str(b.get("name") or "Без названия")[:200], qty, float(b.get("hours") or 0),
                 float(b.get("grams") or 0), float(b.get("cost") or 0), float(b.get("price") or 0),
                 json.dumps(items, ensure_ascii=False), 1 if b.get("deduct") else 0))
            pid = cur.lastrowid
            if b.get("deduct"):
                for it in items:
                    if it.get("spool_id") and float(it.get("grams") or 0) > 0:
                        use_grams(con, int(it["spool_id"]), float(it["grams"]) * qty,
                                  f"печать: {b.get('name') or ''}"[:200], pid)
            return self.send_json({"id": pid}, 201)

        if path == "/api/printer/link" and method == "POST":
            # привязать катушку к слоту AMS (spool_id = null — отвязать)
            b = self.body()
            slot, sid = str(b.get("slot") or "")[:20], b.get("spool_id")
            if not slot:
                raise ValueError("нет слота")
            con.execute("UPDATE spools SET ams_slot='' WHERE ams_slot=?", (slot,))
            if sid:
                uid = str(b.get("uuid") or "").strip()[:64]
                if uid:
                    con.execute("UPDATE spools SET tray_uuid='' WHERE tray_uuid=?", (uid,))
                con.execute("UPDATE spools SET ams_slot=?, tray_uuid=CASE WHEN ?<>'' THEN ? ELSE tray_uuid END, "
                            "updated_at=? WHERE id=?", (slot, uid, uid, time.time(), int(sid)))
            return self.send_json({"ok": True})

        pm = re.fullmatch(r"/api/prints/(\d+)", path)
        if pm and method == "DELETE":
            pid = int(pm.group(1))
            if parse_qs(urlparse(self.path).query).get("restore") == ["1"]:
                for u in con.execute("SELECT * FROM usage WHERE print_id=?", (pid,)).fetchall():
                    con.execute("UPDATE spools SET remaining=remaining+?, updated_at=? WHERE id=?",
                                (u["grams"], time.time(), u["spool_id"]))
                con.execute("DELETE FROM usage WHERE print_id=?", (pid,))
            con.execute("DELETE FROM prints WHERE id=?", (pid,))
            return self.send_json({"deleted": int(pm.group(1))})

        if path == "/api/models" and method == "GET":
            return self.send_json([model_row(con, r["id"]) for r in con.execute("SELECT id FROM models ORDER BY id DESC")])

        mdm = re.fullmatch(r"/api/models/(\d+)", path)
        if mdm:
            mid = int(mdm.group(1))
            if not model_row(con, mid):
                raise KeyError(f"модель #{mid} не найдена")
            if method == "GET":
                return self.send_json(model_row(con, mid))
            if method == "PUT":
                b = self.body()
                for k in ("name", "product", "notes"):
                    if k in b:
                        con.execute(f"UPDATE models SET {k}=? WHERE id=?", (str(b[k] or "").strip()[:200], mid))
                return self.send_json(model_row(con, mid))
            if method == "DELETE":
                con.execute("DELETE FROM models WHERE id=?", (mid,))
                for fn in os.listdir(MODELS_DIR):
                    if fn == f"{mid}.gcode.3mf" or fn.startswith(f"{mid}_p"):
                        os.unlink(os.path.join(MODELS_DIR, fn))
                return self.send_json({"deleted": mid})

        # ---------- покупки филамента ----------
        if path == "/api/shop" and method == "GET":
            return self.send_json([row(r) for r in con.execute("SELECT * FROM shop ORDER BY done, id DESC")])
        if path == "/api/shop" and method == "POST":
            d = clean_fields(self.body(), SHOP_FIELDS)
            if not d.get("name"):
                raise ValueError("нет названия")
            d["created_at"] = time.time()
            cur = con.execute(f"INSERT INTO shop({','.join(d)}) VALUES({','.join('?' * len(d))})", list(d.values()))
            return self.send_json(row(con.execute("SELECT * FROM shop WHERE id=?", (cur.lastrowid,)).fetchone()), 201)
        if path == "/api/shop/shelve" and method == "POST":
            # купленное → катушки на складе (каждая катушка — отдельная запись)
            st, made = get_settings(con), []
            for it in con.execute("SELECT * FROM shop WHERE done=1").fetchall():
                net = round((it["kg"] or 1) * 1000)
                for _ in range(max(1, it["qty"] or 1)):
                    cur = con.execute(
                        "INSERT INTO spools(brand,material,name,color_hex,net_weight,remaining,price,link,img,bought_at,created_at,updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (it["brand"] or "", it["material"] or "PLA", it["name"], it["color_hex"] or "#888888", net, net,
                         it["price"] or st.get("default_price"), it["link"] or "", it["img"] or "",
                         time.strftime("%Y-%m-%d"), time.time(), time.time()))
                    made.append(cur.lastrowid)
            con.execute("DELETE FROM shop WHERE done=1")
            return self.send_json({"spools": made})
        shm = re.fullmatch(r"/api/shop/(\d+)", path)
        if shm:
            iid = int(shm.group(1))
            if method == "PUT":
                d = clean_fields(self.body(), SHOP_FIELDS)
                if d:
                    con.execute(f"UPDATE shop SET {','.join(k + '=?' for k in d)} WHERE id=?", list(d.values()) + [iid])
                return self.send_json(row(con.execute("SELECT * FROM shop WHERE id=?", (iid,)).fetchone()))
            if method == "DELETE":
                con.execute("DELETE FROM shop WHERE id=?", (iid,))
                return self.send_json({"deleted": iid})

        # ---------- идеи с MakerWorld ----------
        if path == "/api/ideas" and method == "GET":
            return self.send_json([row(r) for r in con.execute("SELECT * FROM ideas ORDER BY id DESC")])
        if path == "/api/ideas" and method == "POST":
            d = clean_fields(self.body(), IDEA_FIELDS)
            if not d.get("name"):
                raise ValueError("нет названия")
            d["created_at"] = time.time()
            cur = con.execute(f"INSERT INTO ideas({','.join(d)}) VALUES({','.join('?' * len(d))})", list(d.values()))
            return self.send_json(row(con.execute("SELECT * FROM ideas WHERE id=?", (cur.lastrowid,)).fetchone()), 201)
        idm = re.fullmatch(r"/api/ideas/(\d+)", path)
        if idm:
            iid = int(idm.group(1))
            if method == "PUT":
                d = clean_fields(self.body(), IDEA_FIELDS)
                if d:
                    con.execute(f"UPDATE ideas SET {','.join(k + '=?' for k in d)} WHERE id=?", list(d.values()) + [iid])
                return self.send_json(row(con.execute("SELECT * FROM ideas WHERE id=?", (iid,)).fetchone()))
            if method == "DELETE":
                con.execute("DELETE FROM ideas WHERE id=?", (iid,))
                return self.send_json({"deleted": iid})

        # ---------- справочник заводских штрихкодов: код → данные катушки ----------
        cm = re.fullmatch(r"/api/codes/([^/]+)", path)
        if cm and method == "GET":
            code = re.sub(r"\s+", "", unquote(cm.group(1)))[:64]
            c = con.execute("SELECT * FROM codes WHERE code=?", (code,)).fetchone()
            sp = [row(r) for r in con.execute("SELECT id, name, material, brand, remaining, place, ams_slot, archived, color_hex "
                                              "FROM spools WHERE barcode=? ORDER BY archived, id", (code,))]
            return self.send_json({"code": code, "known": bool(c), "data": row(c) if c else None, "spools": sp})

        # ---------- ревизия: сверка базы с весами ----------
        if path == "/api/revisions" and method == "GET":
            out = []
            for r in con.execute("SELECT * FROM revisions ORDER BY id DESC LIMIT 24"):
                d = row(r)
                d["items"] = json.loads(d["items"] or "[]")
                out.append(d)
            return self.send_json(out)
        if path == "/api/revisions" and method == "POST":
            cur = con.execute("SELECT id FROM revisions WHERE finished_at IS NULL").fetchone()
            if not cur:
                items = [{"spool_id": r["id"], "name": r["name"] or r["material"], "material": r["material"],
                          "color_hex": r["color_hex"], "place": r["place"], "ams_slot": r["ams_slot"],
                          "location": r["location"], "spool_weight": r["spool_weight"] or 0,
                          "db": r["remaining"] or 0, "status": "pending"}
                         for r in con.execute("SELECT * FROM spools WHERE archived=0")]
                cur = con.execute("INSERT INTO revisions(started_at, items) VALUES(?,?)",
                                  (time.time(), json.dumps(items, ensure_ascii=False)))
                rid = cur.lastrowid
            else:
                rid = cur["id"]
            r = con.execute("SELECT * FROM revisions WHERE id=?", (rid,)).fetchone()
            d = row(r)
            d["items"] = json.loads(d["items"])
            return self.send_json(d)
        rv = re.fullmatch(r"/api/revisions/(\d+)(/item|/finish)?", path)
        if rv:
            rid = int(rv.group(1))
            r = con.execute("SELECT * FROM revisions WHERE id=?", (rid,)).fetchone()
            if not r:
                raise KeyError("ревизия не найдена")
            items = json.loads(r["items"] or "[]")
            if method == "DELETE" and not rv.group(2):
                if r["finished_at"]:
                    raise ValueError("завершённую ревизию удалить нельзя")
                con.execute("DELETE FROM revisions WHERE id=?", (rid,))
                return self.send_json({"deleted": rid})
            if r["finished_at"]:
                raise ValueError("ревизия уже завершена")
            if rv.group(2) == "/item" and method == "PUT":
                b = self.body()
                it = next((i for i in items if i["spool_id"] == int(b.get("spool_id", 0))), None)
                if not it:
                    raise KeyError("катушки нет в этой ревизии")
                if b.get("missing"):
                    it.update(status="missing", gross=None, fact=None, diff=None)
                elif b.get("same"):
                    it.update(status="ok", gross=None, fact=it["db"], diff=0)
                elif b.get("reset"):
                    it.update(status="pending", gross=None, fact=None, diff=None)
                else:
                    gross = float(b.get("gross"))
                    fact = max(0.0, gross - float(it.get("spool_weight") or 0))
                    diff = fact - float(it["db"])
                    it.update(gross=gross, fact=fact, diff=diff, status="ok" if abs(diff) <= 15 else "diff")
                if "place" in b:
                    it["found_place"] = str(b.get("place") or "")[:40]
                con.execute("UPDATE revisions SET items=? WHERE id=?", (json.dumps(items, ensure_ascii=False), rid))
                return self.send_json(it)
            if rv.group(2) == "/finish" and method == "POST":
                b = self.body()
                applied = 0
                if b.get("apply", True):
                    for it in items:
                        sp = con.execute("SELECT * FROM spools WHERE id=?", (it["spool_id"],)).fetchone()
                        if not sp:
                            continue
                        if it.get("fact") is not None and abs(it.get("diff") or 0) > 0.5:
                            # остаток мог измениться за время ревизии (печать) — считаем от текущего значения
                            delta = float(sp["remaining"] or 0) - float(it["fact"])
                            con.execute("UPDATE spools SET remaining=?, updated_at=? WHERE id=?",
                                        (it["fact"], time.time(), sp["id"]))
                            con.execute("INSERT INTO usage(spool_id, ts, grams, reason) VALUES(?,?,?,?)",
                                        (sp["id"], time.time(), delta, f"ревизия: {it['gross']:.0f} г брутто"))
                            applied += 1
                        if it.get("found_place") is not None and it["found_place"] != sp["place"]:
                            if it["found_place"]:
                                con.execute("UPDATE spools SET place='' WHERE place=? AND id<>?", (it["found_place"], sp["id"]))
                            con.execute("UPDATE spools SET place=? WHERE id=?", (it["found_place"], sp["id"]))
                        if it["status"] == "missing" and b.get("archive_missing"):
                            con.execute("UPDATE spools SET archived=1, ams_slot='', place='' WHERE id=?", (sp["id"],))
                con.execute("UPDATE revisions SET finished_at=?, applied=?, items=? WHERE id=?",
                            (time.time(), applied, json.dumps(items, ensure_ascii=False), rid))
                return self.send_json({"ok": True, "applied": applied})

        if path == "/api/settings" and method == "GET":
            return self.send_json(get_settings(con))

        if path == "/api/settings" and method == "PUT":
            b = self.body()
            old = get_settings(con)
            for k, v in b.items():
                if k in DEFAULT_SETTINGS:
                    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)",
                                (k, json.dumps(v, ensure_ascii=False)))
            new = get_settings(con)
            if any(old.get(k) != new.get(k) for k in PRINTER_KEYS):
                threading.Timer(0.5, LINK.reconnect).start()
            return self.send_json(new)

        if path == "/api/export" and method == "GET":
            out = {
                "exported_at": time.time(),
                "spools": [row(r) for r in con.execute("SELECT * FROM spools")],
                "usage": [row(r) for r in con.execute("SELECT * FROM usage")],
                "prints": [row(r) for r in con.execute("SELECT * FROM prints")],
                "settings": get_settings(con),
                "shop": [row(r) for r in con.execute("SELECT * FROM shop")],
                "ideas": [row(r) for r in con.execute("SELECT * FROM ideas")],
            }
            return self.send_json(out)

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
    threading.Thread(target=backfill_photos, daemon=True).start()
    threading.Thread(target=revision_reminder, daemon=True).start()
    LINK = printer.PrinterLink(db, _lock, get_settings, use_grams)
    LINK.start()
    print(f"TOFA3D Filament: http://0.0.0.0:{PORT}  (база {DB_PATH})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
