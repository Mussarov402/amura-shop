"""Свои наклейки (владелец 17.12.2026: «нужна доп функция, куда вбиваю свои данные и распечатываю в виде стикеров WB»).

Произвольный текст на термопринтер: каждая строка поля — строка на наклейке, пустая строка — новая наклейка.
Размер 58×40 мм (как WB, по умолчанию) или 75×120 мм (как Ozon); одна наклейка — одна страница, без полей.
Шрифт подбирается сам, чтобы всё влезло без обрезки (DV/DVB — кириллица). Первая строка — жирная и крупнее (галочка).
Выравнивание слева или по центру. Штрихкод Code128 или QR из строки N (по желанию). Копии каждой наклейки.
Шаблоны (текст и настройки) — в нашей базе, таблица sticker_tpl.
"""
import io
import json
import time

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.units import mm
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas

import inbox
import order_hook  # noqa: F401  — шрифты DV/DVB регистрируются там

SIZES = {"58x40": (58, 40), "75x120": (75, 120)}
MAX_PAGES = 500
MAX_TEXT = 20000
LEAD = 1.18


def blocks(text):
    """Текст поля → наклейки: [[строки]]; пустая строка разделяет наклейки, пробелы по краям строк убираем."""
    out, cur = [], []
    for ln in str(text or "").replace("\r\n", "\n").replace("\r", "\n")[:MAX_TEXT].split("\n"):
        ln = ln.strip()
        if ln:
            cur.append(ln)
        elif cur:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def opts(b):
    """Настройки из запроса — с проверкой и значениями по умолчанию."""
    size = b.get("size") if b.get("size") in SIZES else "58x40"
    try:
        copies = max(1, min(100, int(b.get("copies") or 1)))
    except (TypeError, ValueError):
        copies = 1
    try:
        code_line = max(0, min(50, int(b.get("codeLine") or 0)))
    except (TypeError, ValueError):
        code_line = 0
    return {"size": size, "copies": copies, "bold": b.get("bold") is not False, "align": "center" if b.get("align") == "center" else "left",
            "codeLine": code_line, "code": "qr" if b.get("code") == "qr" else "bar"}


def _fit(lines, width, height, big, bold_first):
    """Самый крупный шрифт, при котором все строки (с переносами) влезают в высоту и ширину. Первая строка — на 25 % крупнее."""
    size = big
    while True:
        out = []
        for i, t in enumerate(lines):
            first = bold_first and i == 0
            s = size * (1.25 if first else 1)
            f = "DVB" if first else "DV"
            out += [(w, f, s) for w in simpleSplit(t, f, s, width)]
        from reportlab.pdfbase.pdfmetrics import stringWidth
        wide = any(stringWidth(t, f, s) > width + 0.5 for t, f, s in out)    # одно длинное слово не переносится — тоже уменьшаем
        if (sum(s * LEAD for _, _, s in out) <= height and not wide) or size <= 4:
            return out
        size -= 0.25


def _code(c, kind, value, x, y, w, h):
    if kind == "qr":
        q = QrCodeWidget(value)
        b = q.getBounds()
        side = min(w, h)
        d = Drawing(side, side, transform=[side / (b[2] - b[0]), 0, 0, side / (b[3] - b[1]), 0, 0])
        d.add(q)
        renderPDF.draw(d, c, x + (w - side) / 2, y)
        return side
    dr = createBarcodeDrawing("Code128", value=value, barHeight=h, humanReadable=False, barWidth=0.33 * mm)
    sc = min(w / dr.width, 2.2)
    dr.scale(sc, 1)
    dr.width *= sc
    renderPDF.draw(dr, c, x + (w - dr.width) / 2, y)
    return h


def pdf(text, o):
    """PDF наклеек: каждая наклейка × copies, одна на страницу. ValueError — пусто или слишком много."""
    bs = blocks(text)
    if not bs:
        raise ValueError("Введите текст наклейки")
    if len(bs) * o["copies"] > MAX_PAGES:
        raise ValueError(f"Слишком много: {len(bs) * o['copies']} наклеек, можно до {MAX_PAGES} за раз")
    W, H = SIZES[o["size"]]
    small = o["size"] == "58x40"
    pad = (2 if small else 4) * mm
    width, big = W * mm - 2 * pad, (18 if small else 30)     # с крупного и вниз, пока не влезет: короткая наклейка — крупно
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W * mm, H * mm))
    c.setTitle("Наклейки AMURA")
    first = True
    for lines in bs:
        code_val = lines[o["codeLine"] - 1] if o["codeLine"] and o["codeLine"] <= len(lines) else ""
        body = [ln for i, ln in enumerate(lines) if not (code_val and i == o["codeLine"] - 1)] or [code_val]
        for _ in range(o["copies"]):
            if not first:
                c.showPage()
            first = False
            bottom = pad
            if code_val:
                ch = (H * mm - 2 * pad) * (0.45 if o["code"] == "qr" else 0.28)
                try:
                    bottom += _code(c, o["code"], code_val, pad, pad, width, ch) + 1.5 * mm
                except Exception:              # строка не годится для Code128 (не латиница) — печатаем QR
                    bottom += _code(c, "qr", code_val, pad, pad, width, ch) + 1.5 * mm
            out = _fit(body, width, H * mm - pad - bottom, big, o["bold"])
            y = H * mm - pad
            for t, f, s in out:
                c.setFont(f, s)
                if o["align"] == "center":
                    c.drawCentredString(W * mm / 2, y - s, t)
                else:
                    c.drawString(pad, y - s, t)
                y -= s * LEAD
    c.save()
    return buf.getvalue(), len(bs) * o["copies"]


_ready = [False]


def db():
    d = inbox.db()
    if not _ready[0]:
        pk = "SERIAL PRIMARY KEY" if inbox.PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        d.run(f"CREATE TABLE IF NOT EXISTS sticker_tpl (id {pk}, name TEXT, text TEXT, opts TEXT, at DOUBLE PRECISION)")
        d.c.commit()
        _ready[0] = True
    return d


def templates():
    with db() as d:
        rows = d.run("SELECT id, name, text, opts FROM sticker_tpl ORDER BY name", many=True) or []
    return [{"id": r[0], "name": r[1], "text": r[2], "opts": json.loads(r[3] or "{}")} for r in rows]


def save_template(name, text, o):
    name = str(name or "").strip()[:80]
    if not name:
        raise ValueError("Введите название шаблона")
    if not blocks(text):
        raise ValueError("Шаблон без текста")
    with db() as d:
        old = d.run("SELECT id FROM sticker_tpl WHERE name=%s", (name,), one=True)
        if old:
            d.run("UPDATE sticker_tpl SET text=%s, opts=%s, at=%s WHERE id=%s", (str(text)[:MAX_TEXT], json.dumps(o), time.time(), old[0]))
            return old[0]
        return d.run("INSERT INTO sticker_tpl (name, text, opts, at) VALUES (%s, %s, %s, %s)",
                     (name, str(text)[:MAX_TEXT], json.dumps(o), time.time()), ins=True)


def delete_template(tid):
    with db() as d:
        d.run("DELETE FROM sticker_tpl WHERE id=%s", (int(tid),))
