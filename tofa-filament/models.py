"""
TOFA3D Filament — библиотека нарезанных моделей (.gcode.3mf из Bambu Studio)
и отправка их на USB-накопитель принтера по FTPS.
"""

import io
import json
import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

import printer

TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r",
                     "s", "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya", "i", "yi", "ye", "g"]))


def slug(text, maxlen=40):
    out = []
    for ch in (text or "").lower():
        ch = TRANSLIT.get(ch, ch)
        ch = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode()
        out.append(ch)
    s = re.sub(r"[^a-z0-9]+", "-", "".join(out)).strip("-")
    return (s[:maxlen].strip("-")) or "model"


def printer_filename(model):
    """Имя файла на флешке принтера. По префиксу tofa_<id>_ сервер потом узнаёт модель."""
    return f"tofa_{model['id']}_{slug(model['name'])}.gcode.3mf"


def model_id_from_job(name):
    m = re.match(r"tofa_(\d+)_", name or "")
    return int(m.group(1)) if m else None


def analyze_3mf(path, thumb_dir, mid):
    """Пластины: [{'index':1,'seconds':3600,'grams':45.6,'filaments':[...],'thumb':True}]"""
    plates = []
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "Metadata/slice_info.config" not in names:
            raise ValueError("это не нарезанный файл: нет Metadata/slice_info.config. "
                             "В Bambu Studio: Файл → Экспорт → «Экспорт нарезанного файла пластины / всех пластин»")
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
        for p in root.iter("plate"):
            md = {m.get("key"): m.get("value") for m in p.findall("metadata")}
            idx = int(md.get("index") or len(plates) + 1)
            fils = []
            for f in p.findall("filament"):
                g = float(f.get("used_g") or 0)
                if g > 0:
                    fils.append({"id": int(f.get("id") or 0), "type": f.get("type") or "",
                                 "color": (f.get("color") or "")[:7].upper(), "grams": round(g, 2)})
            if not fils and f"Metadata/plate_{idx}.gcode" not in names:
                continue
            thumb = False
            for cand in (f"Metadata/plate_{idx}.png", f"Metadata/plate_{idx}_small.png", "Metadata/thumbnail.png"):
                if cand in names:
                    with open(os.path.join(thumb_dir, f"{mid}_p{idx}.png"), "wb") as out:
                        out.write(z.read(cand))
                    thumb = True
                    break
            plates.append({"index": idx, "seconds": int(float(md.get("prediction") or 0)),
                           "grams": round(sum(f["grams"] for f in fils), 2), "filaments": fils, "thumb": thumb})
    if not plates:
        raise ValueError("в файле нет нарезанных пластин")
    return plates


def upload_to_printer(host, code, local_path, remote_name, port=None):
    ftp = printer.ImplicitFTPS()
    ftp.connect(host, port or printer.FTP_PORT, timeout=30)
    ftp.login("bblp", code)
    ftp.prot_p()
    try:
        with open(local_path, "rb") as f:
            ftp.storbinary(f"STOR /{remote_name}", f, blocksize=64 * 1024)
        try:
            size = ftp.size(f"/{remote_name}")
        except Exception:
            size = None
        return size
    finally:
        try:
            ftp.quit()
        except Exception:
            pass
