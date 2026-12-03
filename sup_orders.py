"""Заказы у соседних бутиков (поставщиков) — схема владельца 05.11 и 02.12.2026: «Мы только продаём… если их товар — им в
Telegram приходит заказ, чтобы приготовили, мы идём забираем вместе с нашими товарами и отправляем всё вместе».

Как работает:
- заказ (опт или розница) с позициями сверх нашего остатка → по каждому поставщику запись «у поставщика» и сообщение
  соседу в Telegram (если он подключил бота): номер заказа, товар × шт, штрихкод, к какому времени приготовить,
  кнопки «Есть, готовлю» / «Нет в наличии». Данных покупателя и нашей цены продажи сосед не видит;
- ответ соседа — в заказе в системе AMURA (блок «У поставщиков», журнал заказа) и владельцу в Telegram;
  «Нет в наличии» ничего не отменяет — решает владелец или менеджер (замена или возврат позиции);
- нет ответа 30 минут — напоминание владельцу;
- «Забрал у поставщика» (кнопка в заказе или в листе «Забрать сегодня») → приёмка в МойСклад по цене поставщика,
  контрагент — поставщик. Без нажатия в МойСклад ничего не пишем."""
import json
import math
import time
from datetime import datetime, timedelta

import bg
import inbox
import order_hook as oh

STATES = {"new": "ждём ответа", "ready": "готовит", "none": "нет в наличии", "picked": "забрали"}
REMIND_AFTER = 1800                  # 30 минут без ответа — напоминание владельцу
PREP_HOURS = 2                       # «приготовьте к …» — через 2 часа, с округлением до получаса
OPEN_HOUR, CLOSE_HOUR = 10, 19       # после 19:00 — «завтра к 11:00»
_ready = [False]

COLS = "id, number, sup_id, kind, lines, status, at, answered, reminded, picked_at, picked_by, ms_supply, ms_error, note, ready_by"


def db():
    d = inbox.db()
    if not _ready[0]:
        pk = "SERIAL PRIMARY KEY" if inbox.PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        d.run(f"CREATE TABLE IF NOT EXISTS sup_order (id {pk}, number TEXT, sup_id INTEGER, kind TEXT DEFAULT 'opt', lines TEXT,"
              " status TEXT DEFAULT 'new', at DOUBLE PRECISION, answered DOUBLE PRECISION DEFAULT 0, reminded INTEGER DEFAULT 0,"
              " picked_at DOUBLE PRECISION DEFAULT 0, picked_by TEXT DEFAULT '', ms_supply TEXT DEFAULT '', ms_error TEXT DEFAULT '',"
              " note TEXT DEFAULT '', ready_by TEXT DEFAULT '')")
        d.run("CREATE INDEX IF NOT EXISTS sup_order_number ON sup_order (number)")
        d.c.commit()
        _ready[0] = True
    return d


def _row(r):
    x = dict(zip(COLS.split(", "), r))
    x["lines"] = json.loads(x["lines"] or "[]")
    return x


def get(oid):
    with db() as d:
        r = d.run(f"SELECT {COLS} FROM sup_order WHERE id=%s", (int(oid),), one=True)
    return _row(r) if r else None


def for_order(number):
    with db() as d:
        rows = d.run(f"SELECT {COLS} FROM sup_order WHERE number=%s ORDER BY id", (str(number),), many=True) or []
    return [_row(r) for r in rows]


def ready_by(now=None):
    """К какому времени сосед готовит: +2 часа (вверх до получаса) в рабочее время, иначе — следующий день к 11:00."""
    t = datetime.fromtimestamp(now or time.time(), oh.ALMATY) + timedelta(hours=PREP_HOURS)
    t = t.replace(second=0, microsecond=0)
    t += timedelta(minutes=(30 - t.minute % 30) % 30)
    if t.hour < OPEN_HOUR + 1:
        return t.replace(hour=OPEN_HOUR + 1, minute=0).strftime("%H:%M"), ""
    if t.hour >= CLOSE_HOUR or (t.hour == CLOSE_HOUR - 1 and t.minute > 30):
        return "11:00", "завтра"
    return t.strftime("%H:%M"), ""


def _supplier_text(number, lines, at, day):
    """Сообщение соседу: только номер заказа, товары, штрихкоды и его цена — без покупателя и нашей цены продажи."""
    rows = "\n".join(f"• {l['name']} × {l['qty']} шт" + (f", штрихкод {l['barcode']}" if l.get("barcode") else "")
                     + (f", по {oh.fmt(l['cost'])} ₸" if l.get("cost") else "") for l in lines)
    return (f"🧺 AMURA, заказ № {number}\n{rows}\n\nПриготовьте, пожалуйста, {day + ' ' if day else ''}к {at} — мы заберём.\n"
            "Ответьте кнопкой ниже.")


def _kb(oid):
    return {"inline_keyboard": [[{"text": "✅ Есть, готовлю", "callback_data": f"sup:{oid}:ok"},
                                  {"text": "❌ Нет в наличии", "callback_data": f"sup:{oid}:no"}]]}


def create(number, lines, kind="opt"):
    """После записи заказа в МойСклад: позиции сверх нашего остатка — по поставщикам; соседям — Telegram, владельцу — сводка."""
    import suppliers
    by = {}
    for l in lines:
        if l.get("sup_qty") and l.get("sup"):
            by.setdefault(int(l["sup"]), []).append({"pid": l["id"], "name": l["name"], "qty": int(l["sup_qty"]),
                                                     "barcode": l.get("bar") or "", "cost": round(l.get("sup_cost") or 0),
                                                     "expiry": l.get("sup_exp") or ""})
    if not by:
        return []
    at, day = ready_by()
    owner, made = [], []
    for sid, ls in by.items():
        s = suppliers.get(sid) or {"name": "поставщик", "tg_chat": "", "contact": ""}
        with db() as d:
            oid = d.run("INSERT INTO sup_order (number, sup_id, kind, lines, status, at, ready_by) VALUES (%s,%s,%s,%s,'new',%s,%s)",
                        (str(number), sid, kind, json.dumps(ls, ensure_ascii=False), time.time(), (day + " " if day else "") + at), ins=True)
        made.append(oid)
        sent = False
        if s.get("tg_chat"):
            try:
                sent = bool(oh.tg("sendMessage", chat_id=s["tg_chat"], text=_supplier_text(number, ls, at, day), reply_markup=_kb(oid)))
            except Exception as e:
                print("Поставщик: заказ в Telegram не ушёл:", str(e)[:150], flush=True)
        rows = "\n".join(f"  • {l['name']} × {l['qty']} (по {oh.fmt(l['cost'])} ₸)" for l in ls)
        owner.append(f"• {s['name']}:\n{rows}\n  " + ("соседу отправлено в Telegram" if sent else
                     "⚠️ соседу не отправлено (Telegram не подключён)" + (f" — {s['contact']}" if s.get("contact") else "")))
    try:
        oh.tg("sendMessage", chat_id=oh.OWNER, text=f"🧺 Заказ № {number} ({'розница' if kind == 'retail' else 'опт'}): забрать у поставщиков\n"
              + "\n".join(owner) + f"\nГотовность: {day + ' ' if day else ''}к {at}")
    except Exception as e:
        print("Поставщики: сообщение владельцу не ушло:", str(e)[:150], flush=True)
    return made


def _log(number, text):
    try:
        import admin
        admin._olog(number, text, "поставщик")
    except Exception as e:
        print("Поставщики: журнал заказа:", str(e)[:150], flush=True)


def set_status(oid, status, who=""):
    """Ответ соседа (кнопка в Telegram) или отметка менеджера, если сосед ответил по телефону."""
    import suppliers
    if status not in ("ready", "none"):
        raise ValueError("Статус: готовит или нет в наличии")
    x = get(oid)
    if not x:
        raise ValueError("Запись не найдена")
    if x["status"] == "picked":
        raise ValueError("Уже забрали — статус не меняем")
    with db() as d:
        d.run("UPDATE sup_order SET status=%s, answered=%s WHERE id=%s", (status, time.time(), int(oid)))
    s = suppliers.get(x["sup_id"]) or {"name": "поставщик"}
    what = ", ".join(f"{l['name']} × {l['qty']}" for l in x["lines"])
    _log(x["number"], f"Поставщик «{s['name']}»: {STATES[status]} ({what})" + (f" — отметил {who}" if who else ""))
    if status == "none":
        oh.tg("sendMessage", chat_id=oh.OWNER, text=f"❌ Заказ № {x['number']}: у поставщика «{s['name']}» нет в наличии — {what}.\n"
              "Ничего не отменено: решите — замена или убрать позицию из заказа (и вернуть деньги, если оплачено).")
    elif not who:
        oh.tg("sendMessage", chat_id=oh.OWNER, text=f"✅ Заказ № {x['number']}: «{s['name']}» готовит — {what}. Забрать к {x['ready_by']}.")
    return get(oid)


def on_callback(cq):
    """Кнопки соседа в Telegram: sup:<id>:ok|no. Отвечать может только чат, привязанный к этому поставщику."""
    import suppliers
    data = str(cq.get("data") or "")
    chat = str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
    try:
        _, oid, ans = data.split(":")
        x = get(int(oid))
        s = suppliers.get(x["sup_id"]) if x else None
        if not s or not s.get("tg_chat") or str(s["tg_chat"]) != chat:
            oh.tg("answerCallbackQuery", callback_query_id=cq.get("id"), text="Этот заказ не для вас")
            return
        if x["status"] == "picked":
            oh.tg("answerCallbackQuery", callback_query_id=cq.get("id"), text="Заказ уже забрали, спасибо")
            return
        x = set_status(int(oid), "ready" if ans == "ok" else "none")
        oh.tg("answerCallbackQuery", callback_query_id=cq.get("id"), text="Спасибо, передали в AMURA")
        msg = cq.get("message") or {}
        oh.tg("editMessageText", chat_id=chat, message_id=msg.get("message_id"),
              text=(msg.get("text") or "") + ("\n\n✅ Вы ответили: есть, готовите." if ans == "ok" else "\n\n❌ Вы ответили: нет в наличии."))
    except Exception as e:
        print("Поставщик: ответ из Telegram не принят:", str(e)[:150], flush=True)


def remind():
    """Нет ответа 30 минут — напоминание владельцу (один раз)."""
    import suppliers
    now = time.time()
    with db() as d:
        rows = d.run(f"SELECT {COLS} FROM sup_order WHERE status='new' AND reminded=0 AND at < %s AND at > %s",
                     (now - REMIND_AFTER, now - 3 * 86400), many=True) or []
    for r in rows:
        x = _row(r)
        s = suppliers.get(x["sup_id"]) or {"name": "поставщик", "contact": ""}
        with db() as d:
            d.run("UPDATE sup_order SET reminded=1 WHERE id=%s", (x["id"],))
        oh.tg("sendMessage", chat_id=oh.OWNER, text=f"⏰ Заказ № {x['number']}: поставщик «{s['name']}» не ответил 30 минут — "
              + ", ".join(f"{l['name']} × {l['qty']}" for l in x["lines"]) + (f". Позвоните: {s['contact']}" if s.get("contact") else ""))
    return len(rows)


def _loop():
    while True:
        time.sleep(60)
        try:
            remind()
        except Exception as e:
            print("Поставщики: напоминание:", str(e)[:150], flush=True)


def start():
    bg.start(_loop)


def _agent(s):
    """Контрагент-поставщик в МойСклад: сохранённый, найденный по названию или новый (только при «Забрал у поставщика»)."""
    import suppliers
    if s.get("ms_agent"):
        return s["ms_agent"]
    rows = oh.ms("GET", "/entity/counterparty", params={"filter": f"name={s['name']}", "limit": 1}, timeout=20).get("rows") or []
    aid = rows[0]["id"] if rows else oh.ms("POST", "/entity/counterparty", json={"name": s["name"], "companyType": "individual",
                                                                                   "description": "Поставщик (соседний бутик) — из системы AMURA"},
                                           timeout=20)["id"]
    with suppliers.db() as d:
        d.run("UPDATE supplier SET ms_agent=%s WHERE id=%s", (aid, s["id"]))
    return aid


def picked(oid, who=""):
    """«Забрал у поставщика» → приёмка в МойСклад по цене поставщика (склад заказов). Повторно не создаём."""
    import suppliers
    x = get(oid)
    if not x:
        raise ValueError("Запись не найдена")
    if x["status"] == "picked" and x["ms_supply"]:
        return x
    s = suppliers.get(x["sup_id"])
    if not s:
        raise ValueError("Поставщик удалён — приёмку оформите в МойСклад вручную")
    pos = [{"quantity": l["qty"], "price": round(l.get("cost") or 0) * 100, "assortment": oh.meta("product", l["pid"])} for l in x["lines"]]
    try:
        sup = oh.ms("POST", "/entity/supply", json={
            "organization": oh.meta("organization", oh.organization()), "store": oh.meta("store", oh.store_id()),
            "agent": oh.meta("counterparty", _agent(s)), "positions": pos,
            "description": f"Забрали у поставщика «{s['name']}» для заказа № {x['number']} (система AMURA{', ' + who if who else ''})"}, timeout=30)
    except Exception as e:
        with db() as d:
            d.run("UPDATE sup_order SET ms_error=%s WHERE id=%s", (str(e)[:300], int(oid)))
        raise ValueError("МойСклад не принял приёмку: " + str(e)[:200])
    with db() as d:
        d.run("UPDATE sup_order SET status='picked', picked_at=%s, picked_by=%s, ms_supply=%s, ms_error='' WHERE id=%s",
              (time.time(), who[:80], str(sup.get("name") or sup.get("id") or ""), int(oid)))
    _log(x["number"], f"Забрали у поставщика «{s['name']}»: приёмка МойСклад № {sup.get('name', '')}")
    return get(oid)


def view(x, sups=None):
    import suppliers
    s = (sups or {}).get(x["sup_id"]) or suppliers.get(x["sup_id"]) or {}
    return {"id": x["id"], "number": x["number"], "kind": x["kind"], "sup": x["sup_id"], "supName": s.get("name") or "поставщик удалён",
            "address": s.get("address") or "", "contact": s.get("contact") or "", "tg": bool(s.get("tg_chat")),
            "lines": [{k: l.get(k) for k in ("name", "qty", "barcode", "cost", "expiry")} for l in x["lines"]],
            "sum": sum(round(l.get("cost") or 0) * l["qty"] for l in x["lines"]), "status": x["status"], "statusName": STATES.get(x["status"], x["status"]),
            "at": x["at"], "answered": x["answered"], "readyBy": x["ready_by"], "msSupply": x["ms_supply"], "msError": x["ms_error"],
            "pickedBy": x["picked_by"]}


def pickup():
    """Лист «Забрать сегодня»: всё, что ещё не забрали (за 3 дня), по поставщикам — адрес, контакт, позиции, номера заказов."""
    import suppliers
    sups = {s["id"]: s for s in suppliers.all_suppliers()}
    with db() as d:
        rows = d.run(f"SELECT {COLS} FROM sup_order WHERE status IN ('new', 'ready') AND at > %s ORDER BY id",
                     (time.time() - 3 * 86400,), many=True) or []
    by = {}
    for r in rows:
        v = view(_row(r), sups)
        g = by.setdefault(v["sup"], {"sup": v["sup"], "supName": v["supName"], "address": v["address"], "contact": v["contact"],
                                     "items": [], "sum": 0})
        g["items"].append(v)
        g["sum"] += v["sum"]
    return sorted(by.values(), key=lambda g: g["supName"])


def retail_price(cost, pct, discount=0, f=None):
    """Розничная цена товара соседа без нашей rtl: (цена соседа − скидка) × (1 + наценка %) ÷ (1 − % расходов), вверх до 10 ₸."""
    import suppliers
    f = suppliers.fees() if f is None else f
    share = sum(f.values()) / 100
    if not cost or cost <= 0 or pct is None or share >= 0.9:
        return 0
    base = max(float(cost) - float(discount or 0), 0) * (1 + float(pct) / 100)
    return int(math.ceil(round(base / (1 - share), 6) / 10) * 10)
