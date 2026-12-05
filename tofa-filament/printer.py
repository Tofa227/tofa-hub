"""
TOFA3D Filament — связь с Bambu Lab P2S (только чтение).

Принтер остаётся в облачном режиме (Bambu Cloud / Handy / удалённая печать работают).
Сервер подключается к локальному MQTT принтера (порт 8883, пользователь bblp,
пароль = код доступа) и только СЛУШАЕТ отчёты. Команды не отправляются,
кроме запроса полного статуса (pushall).

После окончания печати файл задания (.3mf) скачивается по FTPS (порт 990),
из Metadata/slice_info.config берутся граммы по каждому филаменту,
они сопоставляются со слотами AMS → катушками склада и списываются.

Только стандартная библиотека Python.
"""

import ftplib
import io
import json
import os
import re
import socket
import ssl
import struct
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile

ACTIVE = {"PREPARE", "RUNNING", "PAUSE", "SLICING"}
ENDED = {"FINISH", "FAILED"}
EMPTY_UUID = {"", "0" * 32}
MQTT_PORT = int(os.environ.get("BAMBU_MQTT_PORT", "8883"))
FTP_PORT = int(os.environ.get("BAMBU_FTP_PORT", "990"))


def log(*a):
    print(time.strftime("%H:%M:%S"), "[printer]", *a, flush=True)


# ============================================================ мини-MQTT 3.1.1

def _str(s):
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def _packet(ptype, body):
    n, rl = len(body), b""
    while True:
        d, n = n % 128, n // 128
        rl += bytes([d | (0x80 if n else 0)])
        if not n:
            break
    return bytes([ptype]) + rl + body


class MiniMQTT:
    def __init__(self, host, user, password, port=8883, timeout=10):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.timeout = timeout
        self.sock = None
        self.buf = b""
        self.last_tx = 0
        self.pid = 0
        self.cert_der = None

    def connect(self):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        self.cert_der = self.sock.getpeercert(binary_form=True)
        cid = "tofa-" + uuid.uuid4().hex[:10]
        vh = _str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", 60)
        self._send(_packet(0x10, vh + _str(cid) + _str(self.user) + _str(self.password)))
        ptype, body = self._read_packet(deadline=time.time() + self.timeout)
        if ptype != 0x20:
            raise ConnectionError("нет CONNACK")
        rc = body[1] if len(body) > 1 else 255
        if rc != 0:
            raise ConnectionError({4: "неверный код доступа", 5: "нет авторизации"}.get(rc, f"MQTT rc={rc}"))
        self.sock.settimeout(1.0)

    def _send(self, data):
        self.sock.sendall(data)
        self.last_tx = time.time()

    def subscribe(self, topic):
        self.pid = (self.pid % 65000) + 1
        self._send(_packet(0x82, struct.pack("!H", self.pid) + _str(topic) + b"\x00"))

    def publish(self, topic, payload):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload)
        if isinstance(payload, str):
            payload = payload.encode()
        self._send(_packet(0x30, _str(topic) + payload))

    def ping_if_needed(self):
        if time.time() - self.last_tx > 30:
            self._send(b"\xc0\x00")

    def _try_parse(self):
        b = self.buf
        if len(b) < 2:
            return None
        mult, val, i = 1, 0, 1
        while True:
            if i >= len(b):
                return None
            d = b[i]
            val += (d & 127) * mult
            mult *= 128
            i += 1
            if not d & 128:
                break
            if i > 4:
                raise ConnectionError("битый пакет MQTT")
        if len(b) < i + val:
            return None
        ptype, body = b[0], b[i:i + val]
        self.buf = b[i + val:]
        return ptype, body

    def _read_packet(self, deadline):
        while True:
            p = self._try_parse()
            if p:
                return p
            if time.time() > deadline:
                return None
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, ssl.SSLWantReadError):
                continue
            if not chunk:
                raise ConnectionError("принтер закрыл соединение")
            self.buf += chunk

    def messages(self):
        """Генератор (topic, payload_bytes); раз в секунду отдаёт None для служебных дел."""
        while True:
            p = self._read_packet(deadline=time.time() + 1.0)
            if p is None:
                yield None
                continue
            ptype, body = p
            if ptype >> 4 == 3:
                qos = (ptype >> 1) & 3
                tl = struct.unpack("!H", body[:2])[0]
                topic = body[2:2 + tl].decode(errors="replace")
                off = 2 + tl + (2 if qos else 0)
                yield topic, body[off:]

    def close(self):
        try:
            self._send(b"\xe0\x00")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def serial_from_cert(der):
    """Серийник принтера = CN его TLS-сертификата."""
    if not der:
        return ""
    try:
        pem = ssl.DER_cert_to_PEM_cert(der)
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
            f.write(pem)
            path = f.name
        try:
            info = ssl._ssl._test_decode_cert(path)  # noqa
        finally:
            os.unlink(path)
        for rdn in info.get("subject", ()):
            for k, v in rdn:
                if k == "commonName":
                    return v.strip()
    except Exception as e:
        log("не удалось разобрать сертификат:", e)
    m = re.findall(rb"[0-9A-Z]{15}", der)
    return m[-1].decode() if m else ""


# ============================================================ FTPS (implicit TLS)

class ImplicitFTPS(ftplib.FTP_TLS):
    """Bambu: implicit TLS на 990 + повтор TLS-сессии на канале данных."""

    def __init__(self, *a, **kw):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        # FTP-сервер принтера (vsftpd) требует повтор TLS-сессии на канале данных; с TLS 1.3 это
        # работает ненадёжно и даёт «426 Failure reading network stream» — держимся TLS 1.2
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        super().__init__(*a, context=ctx, **kw)

    def connect(self, host="", port=990, timeout=-999, source_address=None):
        self.host, self.port = host, port
        if timeout != -999:
            self.timeout = timeout
        raw = socket.create_connection((host, port), self.timeout)
        self.af = raw.family
        self.sock = self.context.wrap_socket(raw, server_hostname=host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    # Bambu не отвечает на TLS close_notify (unwrap) — без него передача не зависает
    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                data = conn.recv(blocksize)
                if not data:
                    break
                callback(data)
        return self.voidresp()

    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
            # При ОТПРАВКЕ принтеру нужен корректный конец TLS (close_notify), иначе он отвечает
            # «426 Failure reading network stream». Ждём недолго: если принтер не ответит — не страшно.
            try:
                conn.settimeout(10)
                conn.unwrap()
            except (OSError, ssl.SSLError):
                pass
        return self.voidresp()


def ftp_fetch_3mf(host, code, name, gcode_file, port=990, max_bytes=300 * 1024 * 1024):
    """Ищет .3mf задания на накопителе принтера. Возвращает (bytes, путь) или (None, причина)."""
    ftp = ImplicitFTPS()
    ftp.connect(host, port, timeout=20)
    ftp.login("bblp", code)
    ftp.prot_p()
    try:
        wanted = []
        if gcode_file and gcode_file.lower().endswith(".3mf") and not gcode_file.startswith("http"):
            wanted.append(gcode_file if gcode_file.startswith("/") else "/" + gcode_file)
        base = (name or "").strip()
        cands = {f"{base}.gcode.3mf".lower(), f"{base}.3mf".lower()} if base else set()
        found_any = []
        for d in ("/cache", "/", "/model", "/sdcard", "/data"):
            try:
                names = ftp.nlst(d)
            except ftplib.all_errors:
                continue
            for n in names:
                fn = n.rsplit("/", 1)[-1]
                full = n if n.startswith("/") else (d.rstrip("/") + "/" + fn)
                if fn.lower().endswith(".3mf"):
                    found_any.append(full)
                    if fn.lower() in cands:
                        wanted.append(full)
        for path in wanted:
            buf = io.BytesIO()
            try:
                ftp.retrbinary(f"RETR {path}", buf.write)
            except ftplib.all_errors:
                continue
            if buf.tell() > max_bytes:
                break
            return buf.getvalue(), path
        return None, f"файл «{base}» не найден на накопителе (найдено .3mf: {len(found_any)})"
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


def parse_slice_info(data, plate=None):
    """Граммы по филаментам из 3MF: [{'id':1,'type':'PLA','color':'#FFFFFF','grams':12.3}]."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("Metadata/slice_info.config")
    root = ET.fromstring(xml)
    plates = []
    for p in root.iter("plate"):
        idx = None
        for md in p.findall("metadata"):
            if md.get("key") == "index":
                idx = int(md.get("value") or 0)
        fils = []
        for f in p.findall("filament"):
            g = float(f.get("used_g") or 0)
            if g > 0:
                fils.append({"id": int(f.get("id") or 0), "type": f.get("type") or "",
                             "color": (f.get("color") or "")[:7].upper(), "grams": round(g, 2)})
        plates.append((idx, fils))
    if not plates:
        return []
    if plate is not None:
        for idx, fils in plates:
            if idx == plate:
                return fils
    with_f = [f for _, f in plates if f]
    return with_f[0] if len(with_f) == 1 else (plates[0][1] if plates else [])


# ============================================================ помощники AMS

def _hex(c):
    c = (c or "").lstrip("#")
    return ("#" + c[:6].upper()) if len(c) >= 6 else ""


def _rgb(h):
    h = h.lstrip("#")
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return (128, 128, 128)


def color_dist(a, b):
    return sum((x - y) ** 2 for x, y in zip(_rgb(a), _rgb(b))) ** 0.5


def _base_type(t):
    t = (t or "").upper()
    for k in ("PETG", "PLA", "ABS", "ASA", "TPU", "PA", "PC", "PVA", "HIPS", "PET"):
        if k in t:
            return k
    return t


def _num(v):
    try:
        v = float(v)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def slot_name(ams_id, tray_id):
    if ams_id in (254, 255):
        return "Внешняя"
    if ams_id >= 128:
        return f"HT{ams_id - 127}"
    return f"{chr(65 + ams_id)}{tray_id + 1}"


def deep_merge(dst, src, key=None):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v, k)
        elif isinstance(v, list) and isinstance(dst.get(k), list) and v and all(
                isinstance(x, dict) and "id" in x for x in v):
            old = {str(x.get("id")): x for x in dst[k] if isinstance(x, dict)}
            for x in v:
                i = str(x["id"])
                if k == "tray" or i not in old:
                    old[i] = dict(x)          # лоток заменяем целиком (пустой = только id)
                else:
                    deep_merge(old[i], x, k)
            dst[k] = sorted(old.values(), key=lambda x: int(x["id"]) if str(x["id"]).isdigit() else 999)
        else:
            dst[k] = v


# ============================================================ основной класс

class PrinterLink:
    def __init__(self, db_factory, lock, get_settings, use_grams):
        self.db, self.lock = db_factory, lock
        self.get_settings, self.use_grams = get_settings, use_grams
        self.state = {}
        self.slock = threading.Lock()
        self.connected = False
        self.error = "не настроен"
        self.serial = ""
        self.last_msg = 0
        self.job = None
        self.last_result = None
        self._reconnect = threading.Event()
        self._ams_sig = None
        self._persist_t = 0

    # ---------- настройки ----------
    def cfg(self):
        with self.lock, self.db() as con:
            s = self.get_settings(con)
            j = con.execute("SELECT value FROM settings WHERE key='_printer_job'").fetchone()
            lr = con.execute("SELECT value FROM settings WHERE key='_printer_last'").fetchone()
        if self.job is None and j:
            try:
                self.job = json.loads(j["value"])
            except Exception:
                pass
        if self.last_result is None and lr:
            try:
                self.last_result = json.loads(lr["value"])
            except Exception:
                pass
        return s

    def _save_kv(self, key, val):
        with self.lock, self.db() as con:
            con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                        (key, json.dumps(val, ensure_ascii=False)))

    def reconnect(self):
        self._reconnect.set()

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="printer").start()

    # ---------- цикл подключения ----------
    def _run(self):
        backoff = 5
        while True:
            s = self.cfg()
            ip, code = (s.get("printer_ip") or "").strip(), (s.get("printer_code") or "").strip()
            if not ip or not code:
                self.connected, self.error = False, "не настроен"
                self._reconnect.wait(10)
                self._reconnect.clear()
                continue
            cli = MiniMQTT(ip, "bblp", code, port=MQTT_PORT)
            try:
                cli.connect()
                self.serial = (s.get("printer_serial") or "").strip() or serial_from_cert(cli.cert_der)
                if not self.serial:
                    raise ConnectionError("не удалось узнать серийный номер — впиши его в настройках")
                cli.subscribe(f"device/{self.serial}/report")
                cli.publish(f"device/{self.serial}/request",
                            {"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
                self.connected, self.error, backoff = True, "", 5
                log("подключено", ip, self.serial)
                for m in cli.messages():
                    if self._reconnect.is_set():
                        self._reconnect.clear()
                        raise ConnectionResetError("переподключение")
                    if m is None:
                        cli.ping_if_needed()
                        if self.last_msg and time.time() - self.last_msg > 120:
                            raise TimeoutError("принтер молчит 2 минуты")
                        continue
                    self.last_msg = time.time()
                    try:
                        self._on_report(json.loads(m[1].decode(errors="replace")))
                    except Exception as e:
                        log("ошибка разбора отчёта:", repr(e))
            except Exception as e:
                self.connected = False
                self.error = str(e) or e.__class__.__name__
                if not isinstance(e, ConnectionResetError):
                    log("нет связи:", self.error)
            finally:
                cli.close()
            if self._reconnect.wait(0 if self.error == "переподключение" else backoff):
                self._reconnect.clear()
            backoff = min(backoff * 2, 60)

    # ---------- отчёты ----------
    def _on_report(self, msg):
        p = msg.get("print")
        if not isinstance(p, dict):
            return
        with self.slock:
            deep_merge(self.state, p)
        self._sync_ams()
        self._track_job()

    def trays(self):
        with self.slock:
            st = json.loads(json.dumps(self.state))
        out = []
        for unit in (st.get("ams") or {}).get("ams") or []:
            try:
                a = int(unit.get("id"))
            except (TypeError, ValueError):
                continue
            for t in unit.get("tray") or []:
                try:
                    i = int(t.get("id"))
                except (TypeError, ValueError):
                    continue
                out.append(self._tray(a, i, t, unit))
        ext = st.get("vt_tray")
        exts = [ext] if isinstance(ext, dict) else (st.get("vir_slot") or [])
        for t in exts:
            if isinstance(t, dict):
                out.append(self._tray(255, 0, t, {}))
        return out

    @staticmethod
    def _tray(a, i, t, unit):
        typ = (t.get("tray_type") or "").strip()
        rem = t.get("remain")
        uid = (t.get("tray_uuid") or "").strip()
        return {"slot": slot_name(a, i), "ams": a, "tray": i, "empty": not typ, "type": typ,
                "name": (t.get("tray_sub_brands") or "").strip(), "color": _hex(t.get("tray_color")),
                "remain": rem if isinstance(rem, (int, float)) and rem >= 0 else None,
                "uuid": "" if uid in EMPTY_UUID else uid, "humidity": unit.get("humidity"),
                "weight": _num(t.get("tray_weight")), "spool_w": None,
                "tmin": _num(t.get("nozzle_temp_min")), "tmax": _num(t.get("nozzle_temp_max")),
                "idx": (t.get("tray_info_idx") or "").strip()}

    def tray_now_slot(self):
        with self.slock:
            tn = str((self.state.get("ams") or {}).get("tray_now", "255"))
        if not tn.isdigit():
            return ""
        n = int(tn)
        if n == 255:
            return ""
        if n == 254:
            return "Внешняя"
        return slot_name(n // 4, n % 4) if n < 64 else ""

    def _sync_ams(self):
        """Катушки Bambu с RFID: привязка по UUID метки, слот обновляется сам."""
        trays = [t for t in self.trays() if t["uuid"]]
        sig = tuple((t["slot"], t["uuid"]) for t in trays)
        if sig == self._ams_sig:
            return
        self._ams_sig = sig
        with self.lock, self.db() as con:
            for t in trays:
                sp = con.execute("SELECT id, ams_slot FROM spools WHERE tray_uuid=? AND archived=0",
                                 (t["uuid"],)).fetchone()
                if sp:
                    if sp["ams_slot"] != t["slot"]:
                        con.execute("UPDATE spools SET ams_slot='' WHERE ams_slot=? AND id<>?", (t["slot"], sp["id"]))
                        con.execute("UPDATE spools SET ams_slot=?, updated_at=? WHERE id=?",
                                    (t["slot"], time.time(), sp["id"]))
                    continue
                cur = con.execute("SELECT id, tray_uuid FROM spools WHERE ams_slot=? AND archived=0",
                                  (t["slot"],)).fetchone()
                if cur and not cur["tray_uuid"]:
                    con.execute("UPDATE spools SET tray_uuid=? WHERE id=?", (t["uuid"], cur["id"]))
                elif cur and cur["tray_uuid"] != t["uuid"]:
                    # в слоте теперь другая катушка Bambu — старую считаем вынутой
                    con.execute("UPDATE spools SET ams_slot='' WHERE id=?", (cur["id"],))

    # ---------- отслеживание печати ----------
    def _job_key(self, st):
        tid = str(st.get("task_id") or "")
        if tid and tid != "0":
            return f"{tid}:{st.get('subtask_id') or ''}"
        return f"{st.get('subtask_name') or ''}:{st.get('gcode_file') or ''}"

    def _track_job(self):
        with self.slock:
            st = dict(self.state)
        gs = st.get("gcode_state") or ""
        key = self._job_key(st)
        name = st.get("subtask_name") or "печать"
        pct = st.get("mc_percent")
        now = time.time()
        changed = False
        if gs in ACTIVE:
            j = self.job
            if j and not j.get("done") and j["key"] != key and j.get("name") == name:
                j["key"], changed = key, True
            elif not j or j["key"] != key or j.get("done"):
                self.job = {"key": key, "name": name, "start": now, "gcode_file": st.get("gcode_file") or "",
                            "trays_seen": [], "percent": 0,
                            "start_remain": {t["slot"]: t["remain"] for t in self.trays() if t["remain"] is not None}}
                changed = True
                log("началась печать:", name)
            j = self.job
            if st.get("gcode_file") and j.get("gcode_file") != st.get("gcode_file"):
                j["gcode_file"], changed = st["gcode_file"], True
            ts = self.tray_now_slot()
            if ts and ts not in j["trays_seen"]:
                j["trays_seen"].append(ts)
                changed = True
            if isinstance(pct, (int, float)):
                j["percent"] = pct
            if st.get("mapping") and j.get("mapping") != st.get("mapping"):
                j["mapping"], changed = list(st["mapping"]), True
        elif gs in ENDED and self.job and not self.job.get("done") and self.job["key"] == key:
            j = self.job
            j.update(done=True, end=now, result=gs,
                     percent=pct if isinstance(pct, (int, float)) else j.get("percent", 0),
                     end_remain={t["slot"]: t["remain"] for t in self.trays() if t["remain"] is not None},
                     snapshot_trays=self.trays())
            self._save_kv("_printer_job", j)
            log("печать завершена:", j["name"], gs, f"{j['percent']}%")
            threading.Thread(target=self._finalize_safe, args=(dict(j),), daemon=True).start()
            return
        if self.job and (changed or now - self._persist_t > 60):
            self._persist_t = now
            self._save_kv("_printer_job", self.job)

    def _finalize_safe(self, job):
        try:
            self._finalize(job)
        except Exception as e:
            log("ошибка обработки печати:", repr(e))
            self._notify(f"⚠️ Печать «{job.get('name')}» закончилась, но списать не получилось: {e}")

    # ---------- списание ----------
    def _map_filaments(self, fils, job):
        trays = [t for t in job.get("snapshot_trays") or self.trays() if not t["empty"]]
        if not trays:
            with self.lock, self.db() as con:
                trays = [{"slot": r["ams_slot"], "type": r["material"], "color": r["color_hex"], "empty": False}
                         for r in con.execute("SELECT * FROM spools WHERE ams_slot<>'' AND archived=0")]
        seen = job.get("trays_seen") or []
        with self.slock:
            mapping = list(job.get("mapping") or self.state.get("mapping") or [])
        used, out = set(), []
        for f in fils:
            slot = None
            # 1) таблица mapping из отчёта (новые прошивки)
            if 0 < f["id"] <= len(mapping):
                v = mapping[f["id"] - 1]
                if isinstance(v, int):
                    if v < 64:
                        cand = slot_name(v // 4, v % 4)
                    elif 128 <= v < 136:
                        cand = slot_name(v, 0)
                    elif v in (254, 255) or v == 65279:
                        cand = "Внешняя"
                    elif 256 <= v < 65535:
                        cand = slot_name(v >> 8, v & 0xFF)
                    else:
                        cand = None
                    t = next((x for x in trays if x["slot"] == cand), None)
                    if t and _base_type(t["type"]) == _base_type(f["type"]):
                        slot = cand
            # 2) одна нить и один лоток за печать
            if not slot and len(fils) == 1 and len(seen) == 1:
                slot = seen[0]
            # 3) тип + ближайший цвет (сначала среди использованных лотков)
            if not slot:
                pool = [t for t in trays if _base_type(t["type"]) == _base_type(f["type"]) and t["slot"] not in used]
                pref = [t for t in pool if t["slot"] in seen] or pool
                if pref:
                    slot = min(pref, key=lambda t: color_dist(t["color"] or "#808080", f["color"] or "#808080"))["slot"]
            if slot:
                used.add(slot)
            out.append({**f, "slot": slot or ""})
        return out

    def _finalize(self, job):
        s = self.cfg()
        ip, code = s.get("printer_ip"), s.get("printer_code")
        factor = 1.0
        if job.get("result") == "FAILED":
            factor = max(0.0, min(1.0, float(job.get("percent") or 0) / 100))
        items, method, note = [], "", ""
        plate = None
        m = re.search(r"plate_(\d+)", job.get("gcode_file") or "")
        if m:
            plate = int(m.group(1))

        data, info = None, ""
        mm = re.match(r"tofa_(\d+)_", job.get("name") or "")
        model_id = int(mm.group(1)) if mm else None
        if model_id:
            local = os.path.join(os.environ.get("DATA_DIR", "/data"), "models", f"{model_id}.gcode.3mf")
            if os.path.isfile(local):
                with open(local, "rb") as f:
                    data, info = f.read(), local
        if not data:
            try:
                data, info = ftp_fetch_3mf(ip, code, job.get("name"), job.get("gcode_file"), port=FTP_PORT)
            except Exception as e:
                data, info = None, f"FTPS: {e}"
        if data:
            fils = parse_slice_info(data, plate)
            for f in self._map_filaments(fils, job):
                items.append({"slot": f["slot"], "grams": round(f["grams"] * factor, 2),
                              "type": f["type"], "color": f["color"]})
            method = "по файлу задания"
        else:
            note = info
            # запасной вариант: падение % на метках Bambu
            sr, er = job.get("start_remain") or {}, job.get("end_remain") or {}
            with self.lock, self.db() as con:
                for slot, a in sr.items():
                    b = er.get(slot)
                    if b is None or a is None or b >= a:
                        continue
                    sp = con.execute("SELECT net_weight FROM spools WHERE ams_slot=? AND archived=0", (slot,)).fetchone()
                    if sp:
                        items.append({"slot": slot, "grams": round((a - b) / 100 * float(sp["net_weight"] or 1000), 1)})
            if items:
                method = "по % RFID-меток (приблизительно)"

        if model_id:
            with self.lock, self.db() as con:
                r = con.execute("SELECT name FROM models WHERE id=?", (model_id,)).fetchone()
            if r:
                job["name"] = r["name"]
        hours = max(0.0, (job.get("end", time.time()) - job.get("start", time.time())) / 3600)
        auto = bool(s.get("auto_deduct", True))
        lines, total_g, mat_cost, unmapped = [], 0.0, 0.0, []
        with self.lock, self.db() as con:
            for it in items:
                sp = con.execute("SELECT * FROM spools WHERE ams_slot=? AND archived=0", (it["slot"],)).fetchone() \
                    if it["slot"] else None
                it["spool_id"] = sp["id"] if sp else None
                total_g += it["grams"]
                if sp:
                    pg = (sp["price"] if sp["price"] is not None else s["default_price"]) / (sp["net_weight"] or s["default_weight"] or 1000)
                    mat_cost += it["grams"] * pg
                else:
                    mat_cost += it["grams"] * s["default_price"] / (s["default_weight"] or 1000)
                    unmapped.append(it["slot"] or it.get("type", "?"))
            cost = mat_cost + hours * s["printer_watt"] / 1000 * s["kwh_price"] + hours * s["wear_per_hour"]
            res = "" if job.get("result") == "FINISH" else f" (прервана на {job.get('percent', 0)}%)"
            cur = con.execute(
                "INSERT INTO prints(ts,name,qty,hours,grams,cost,price,items,deducted,source,note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), (job.get("name") or "печать") + res, 1, hours, total_g, cost, 0,
                 json.dumps(items, ensure_ascii=False), 1 if auto and items else 0, "printer",
                 "; ".join(x for x in (method, note) if x)))
            pid = cur.lastrowid
            if model_id and job.get("result") == "FINISH":
                con.execute("UPDATE models SET printed=printed+1, last_printed=? WHERE id=?", (time.time(), model_id))
            for it in items:
                if auto and it["spool_id"] and it["grams"] > 0:
                    rem = self.use_grams(con, it["spool_id"], it["grams"], f"P2S: {job.get('name')}"[:200], pid)
                    sp = con.execute("SELECT * FROM spools WHERE id=?", (it["spool_id"],)).fetchone()
                    warn = " ⚠️ заканчивается" if rem < float(s.get("low_grams") or 0) else ""
                    lines.append(f"• {it['slot']} #{sp['id']} {sp['material']} {sp['name']}: −{it['grams']:.1f} г → {rem:.0f} г{warn}")
                elif it["spool_id"]:
                    lines.append(f"• {it['slot']} #{it['spool_id']}: {it['grams']:.1f} г (не списано)")
                else:
                    lines.append(f"• {it['slot'] or '?'} {it.get('type', '')}: {it['grams']:.1f} г — слот не привязан")

        self.last_result = {"ts": time.time(), "name": job.get("name"), "result": job.get("result"),
                            "grams": total_g, "items": items, "method": method, "note": note, "print_id": pid}
        self._save_kv("_printer_last", self.last_result)
        head = "✅" if job.get("result") == "FINISH" else "⛔"
        txt = f"{head} P2S: «{job.get('name')}»{res}\n⏱ {hours:.1f} ч · {total_g:.1f} г · себест. ≈{cost:.0f} {s['currency']}\n"
        txt += "\n".join(lines) if lines else f"Расход определить не удалось ({note}). Спиши вручную в приложении."
        if method and "RFID" in method:
            txt += "\n(приблизительно, по % на метках)"
        log(txt.replace("\n", " | "))
        if s.get("tg_notify", True):
            self._notify(txt)

    # ---------- Telegram ----------
    def _notify(self, text):
        tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
        if not (tok and chat):
            try:
                with open(os.environ.get("TOFA_CONFIG", "/config/report.json")) as f:
                    c = json.load(f)
                tok, chat = c.get("TG_TOKEN"), c.get("TG_CHAT_ID")
            except Exception:
                return
        if not (tok and chat):
            return
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15).read()
        except Exception as e:
            log("Telegram:", e)

    # ---------- для API ----------
    def status(self):
        with self.slock:
            st = self.state
            out = {k: st.get(k) for k in ("gcode_state", "mc_percent", "mc_remaining_time", "subtask_name",
                                          "layer_num", "total_layer_num", "nozzle_temper", "bed_temper",
                                          "nozzle_target_temper", "bed_target_temper")}
        out.update(connected=self.connected, error=self.error, serial=self.serial,
                   last_msg=self.last_msg, tray_now=self.tray_now_slot(),
                   job=({k: self.job.get(k) for k in ("name", "start", "trays_seen", "percent", "done", "result")}
                        if self.job else None),
                   last_result=self.last_result)
        trays = self.trays()
        with self.lock, self.db() as con:
            for t in trays:
                sp = con.execute("SELECT id, name, material, remaining, color_hex FROM spools "
                                 "WHERE ams_slot=? AND archived=0", (t["slot"],)).fetchone()
                t["spool"] = dict(sp) if sp else None
        out["trays"] = trays
        return out
