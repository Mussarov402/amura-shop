"""KPI: план продаж и бонусы сотрудников (владелец 26.11.2026). Подключаемый модуль «kpi», по умолчанию выключен.

Сотрудник KPI = пользователь системы AMURA (team.py; владелец — тоже). Продажи сотрудника:
  1) заказы, которые он создал или провёл в системе AMURA («Новый заказ», заказ из чата, статус «Подтвержден»/«Собран») —
     заказ закрепляется за первым, кто это сделал (таблица kpi_order, в МойСклад не пишем);
  2) переходный период — документы МойСклад под его «доп. логином МС» (напр. Руфина = «Mussarov 2-й»), если заказ
     не закреплён в системе за кем-то. Каждая отгрузка считается один раз.
Факт — по отгрузкам и розничным продажам месяца (Алматы) в МойСклад: выручка = сумма документа, себестоимость — как в
«Экономике розницы» (себестоимость товара МойСклад), ВП = выручка − себестоимость. Бонус — только с оплаченных отгрузок
(розничная продажа — оплачена). Учёт зарплаты не строим — только расчёт, «предварительно, до сверки себестоимости».

Схемы (все параметры — числа в настройках, ничего не зашито):
  pct   — % от оплаченной ВП сверх базы: (ВП − база) × % ;
  steps — ступени к плану: выполнение ≥ порог % → сумма (берётся самая высокая достигнутая);
  none  — оклад без бонуса.
Доступ сотрудника к своей карточке — право «KPI (своя карточка)» в «Команде». Хранение — настройка `kpi_conf`."""
import calendar
import math
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

import inbox
import order_hook as oh

bp = Blueprint("kpi", __name__)
KEY = "kpi_conf"
LOW_MARGIN = 8.0                   # маржа месяца ниже — подозрение на ошибку себестоимости (окт 5,5 %)
HIST = 6                           # месяцев в истории
SCHEMES = ("pct", "steps", "levels", "none")
WORKDAYS = [0, 1, 2, 3, 4, 5]       # рабочие дни по умолчанию: пн–сб, выходной вс (у сотрудника — своя настройка)
MARK_STATES = ("Подтвержден", "Собран")
SNAP = "kpi_snap:"                # снимок фактов месяца в настройках системы
FRESH = 600                        # текущий месяц пересчитывается в фоне раз в 10 минут
CALC = 4                           # версия расчёта: изменилась — все снимки (и история) пересчитываются
WORKERS = 4                        # параллельных запросов к МойСклад при расчёте   # «провёл заказ» в системе AMURA

# Черновик по слову владельца (26.11): Руфина, в МойСклад пока работает под «Mussarov 2-й» (admin2); схема ещё выбирается —
# черновик не начисляет. Сотрудника системы AMURA владелец выбирает в настройках.
DRAFT = {"emps": {
    "ruf": {"name": "Руфина", "chat": "", "msExtra": "f001c3c0-c9f6-11f0-0a80-0270000f3f89", "msExtraName": "Mussarov 2-й",
            "salary": 250000, "scheme": "pct", "base": 1100000, "pct": 15, "steps": [], "plans": {"2026-12": 1800000}, "draft": True},
}}

_cache, _lock, _ready = {}, threading.Lock(), [False]
_running, _errors, _poller = set(), {}, [None]


# ---------- закрепление заказов за сотрудником системы AMURA ----------
def _table(d):
    if not _ready[0]:
        d.run("CREATE TABLE IF NOT EXISTS kpi_order (number TEXT PRIMARY KEY, chat TEXT, name TEXT, how TEXT, at DOUBLE PRECISION)")
        _ready[0] = True


def attribute(number, chat, name, how):
    """Закрепить заказ за сотрудником (первый, кто создал или провёл, — навсегда)."""
    number, chat = str(number or "").strip(), str(chat or "").strip()
    if not number or not chat:
        return
    try:
        with inbox.db() as d:
            _table(d)
            d.run("INSERT INTO kpi_order (number, chat, name, how, at) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (number) DO NOTHING",
                  (number, chat, str(name or "")[:80], str(how or "")[:60], time.time()))
    except Exception as e:
        print("KPI: заказ не закреплён:", e, flush=True)


def mark(number, how, me=None):
    """Из панели: кто сейчас вошёл — тот и закрепляет заказ."""
    if me is None:
        try:
            import admin
            me = admin.who()
        except Exception:
            me = None
    if me and me.get("chat"):
        attribute(number, me["chat"], me.get("name"), how)


def attributed():
    """{номер заказа: chat сотрудника}."""
    try:
        with inbox.db() as d:
            _table(d)
            return {r[0]: r[1] for r in d.run("SELECT number, chat FROM kpi_order", many=True)}
    except Exception as e:
        print("KPI: закрепления не прочитаны:", e, flush=True)
        return {}


# ---------- настройки ----------
def conf():
    with inbox.db() as d:
        raw = inbox.get_setting(d, KEY, "")
    try:
        c = json.loads(raw) if raw else json.loads(json.dumps(DRAFT))
    except ValueError:
        c = json.loads(json.dumps(DRAFT))
    c.setdefault("emps", {})
    return c


def _save(c):
    with inbox.db() as d:
        inbox.set_setting(d, KEY, json.dumps(c, ensure_ascii=False))
    with _lock:
        _cache.clear()


def _num(v, name, lo=0, hi=10 ** 10):
    try:
        x = float(str(v).replace(" ", "").replace(",", ".")) if str(v).strip() != "" else 0
    except ValueError:
        raise ValueError(f"{name}: нужно число")
    if not lo <= x <= hi:
        raise ValueError(f"{name}: от {lo} до {hi}")
    return round(x, 2) if x != int(x) else int(x)


def set_emp(eid, b):
    c = conf()
    eid = str(eid or "").strip()
    if b.get("delete"):
        c["emps"].pop(eid, None)
        _save(c)
        return c, eid
    if not eid:
        eid = "e" + secrets.token_hex(4)
    e = c["emps"].setdefault(eid, {"plans": {}, "steps": [], "scheme": "pct"})
    if "chat" in b:
        chat = str(b["chat"] or "").strip()[:40]
        if chat and any(k != eid and x.get("chat") == chat for k, x in c["emps"].items()):
            raise ValueError("Этот сотрудник уже есть в KPI")
        e["chat"] = chat
    if "name" in b:
        e["name"] = str(b["name"] or "").strip()[:60]
    if "msExtra" in b:
        e["msExtra"] = str(b["msExtra"] or "").strip()[:40]
        e["msExtraName"] = str(b.get("msExtraName") or "").strip()[:80] if e["msExtra"] else ""
        if e["msExtra"] and any(k != eid and x.get("msExtra") == e["msExtra"] for k, x in c["emps"].items()):
            raise ValueError("Этот логин МойСклад уже привязан к другому сотруднику")
    if "salary" in b:
        e["salary"] = _num(b["salary"], "Оклад")
    if "scheme" in b:
        if b["scheme"] not in SCHEMES:
            raise ValueError("Неизвестная схема")
        e["scheme"] = b["scheme"]
    if "base" in b:
        e["base"] = _num(b["base"], "База")
    if "pct" in b:
        e["pct"] = _num(b["pct"], "Процент", 0, 100)
    if "steps" in b:
        st = []
        for s in b["steps"] or []:
            if str(s.get("at", "")).strip() == "" and str(s.get("sum", "")).strip() == "":
                continue
            st.append({"at": _num(s.get("at"), "Порог %", 0, 1000), "sum": _num(s.get("sum"), "Сумма ступени")})
        e["steps"] = sorted(st, key=lambda s: s["at"])
    if "planBy" in b:
        if b["planBy"] not in ("vp", "rev"):
            raise ValueError("План: по ВП или по выручке")
        e["planBy"] = b["planBy"]
    if "scope" in b:
        if b["scope"] not in ("own", "company"):
            raise ValueError("Охват: личные продажи или вся компания")
        e["scope"] = b["scope"]
    if "levels" in b:
        lv = []
        for x in b["levels"] or []:
            if str(x.get("from", "")).strip() == "" and str(x.get("pct", "")).strip() == "":
                continue
            lv.append({"from": _num(x.get("from"), "Уровень: от"), "pct": _num(x.get("pct"), "Уровень: %", 0, 100)})
        e["levels"] = sorted(lv, key=lambda x: x["from"])
    if "workdays" in b:
        wd = sorted({int(x) for x in b["workdays"] or [] if str(x).isdigit() and 0 <= int(x) <= 6})
        if not wd:
            raise ValueError("Отметьте хотя бы один рабочий день")
        e["workdays"] = wd
    if "plan" in b:
        m = str(b.get("month") or month_key(_now()))
        if len(m) != 7 or m[4] != "-":
            raise ValueError("Месяц: ГГГГ-ММ")
        p = _num(b["plan"], "План")
        e.setdefault("plans", {})
        if p:
            e["plans"][m] = p
        else:
            e["plans"].pop(m, None)
    if "draft" in b:
        e["draft"] = bool(b["draft"])
    if not e.get("chat") and not e.get("msExtra"):
        raise ValueError("Выберите сотрудника системы AMURA (или логин МойСклад)")
    _save(c)
    return c, eid


def plan_for(e, m):
    """План месяца: свой или последний заданный раньше."""
    ps = (e or {}).get("plans") or {}
    if m in ps:
        return ps[m]
    prev = [k for k in ps if k < m]
    return ps[max(prev)] if prev else 0


def bonus(e, vp_paid, plan, fact=None, level_fact=None):
    """→ (бонус, пояснение). vp_paid — ВП с оплаченного (база бонуса); fact — факт по метрике плана (выручка или ВП)."""
    s = (e or {}).get("scheme") or "none"
    fact = vp_paid if fact is None else fact
    if s == "pct":
        base, pct = e.get("base") or 0, e.get("pct") or 0
        over = max(0, vp_paid - base)
        return round(over * pct / 100), f"{_fmt_pct(pct)} от оплаченной ВП сверх {_fmt(base)} ₸"
    if s == "steps":
        if not plan:
            return 0, "ступени к плану — план не задан"
        done = fact / plan * 100
        got = [st for st in e.get("steps") or [] if done >= st["at"]]
        if not got:
            return 0, f"ступени к плану — выполнено {done:.0f} %, первая ступень не достигнута"
        st = got[-1]
        return round(st["sum"]), f"ступень {_fmt_pct(st['at'])} плана → {_fmt(st['sum'])} ₸"
    if s == "levels":
        lv = level_info(e, fact if level_fact is None else level_fact, vp_paid)
        if not lv["cur"]:
            return 0, "уровни — первый уровень не достигнут"
        return lv["bonus"], f"уровень от {_fmt(lv['cur']['from'])} ₸ → {_fmt_pct(lv['cur']['pct'])} от оплаченной ВП"
    return 0, "оклад без бонуса"


def level_info(e, fact, vp_paid, margin=None, share=None, by="vp"):
    """Схема «Уровни»: достигнутый уровень (Y % ко всей оплаченной ВП месяца), до следующего — сколько осталось и каким
    станет бонус (оплаченная ВП растёт пропорционально метрике — оценка)."""
    lv = sorted((e or {}).get("levels") or [], key=lambda x: x["from"])
    cur = next((x for x in reversed(lv) if fact >= x["from"]), None)
    nxt = next((x for x in lv if fact < x["from"]), None)
    out = {"cur": cur, "next": nxt, "bonus": round(vp_paid * cur["pct"] / 100) if cur else 0, "left": None, "nextBonus": None}
    # Таблица «выполнишь порог → бонус ≈»: ВП на пороге = порог × маржа (план по выручке) или сам порог (план по ВП),
    # × % уровня × оплаченная доля. Оценка: итог — по оплаченным продажам.
    m = margin if margin is not None else (vp_paid / fact if fact else 0)
    sh = share if share is not None else 1.0
    out["table"] = [{"from": x["from"], "pct": x["pct"], "cur": x is cur,
                     "est": round((x["from"] * m if by == "rev" else x["from"]) * x["pct"] / 100 * sh)} for x in lv]
    if nxt:
        out["left"] = round(nxt["from"] - fact)
        out["nextBonus"] = next(r["est"] for r in out["table"] if r["from"] == nxt["from"])
    return out


def staff_levels(lv):
    """Сотруднику — только тенге: пороги, оценки бонуса, остаток до следующего; без процентов."""
    if not lv:
        return lv
    strip = lambda x: {k: v for k, v in x.items() if k != "pct"} if isinstance(x, dict) else x   # noqa: E731
    return {**{k: strip(v) for k, v in lv.items() if k != "table"}, "table": [strip(r) for r in lv.get("table") or []]}


def _fmt(v):
    return f"{round(v):,}".replace(",", " ")


def _fmt_pct(v):
    return (f"{v:g}").replace(".", ",") + " %"


# ---------- даты (магазин — Алматы, МойСклад — Москва, на 2 часа раньше) ----------
def _now():
    return datetime.now(oh.ALMATY)


def month_key(d):
    return d.strftime("%Y-%m")


def _month_bounds(m):
    y, mo = int(m[:4]), int(m[5:7])
    days = calendar.monthrange(y, mo)[1]
    start = datetime(y, mo, 1) - timedelta(hours=2)                 # 00:00 Алматы = 22:00 Москвы накануне
    end = datetime(y, mo, days) + timedelta(days=1) - timedelta(hours=2, seconds=1)
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"), days


def _months_back(m, n):
    y, mo = int(m[:4]), int(m[5:7])
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{mo:02d}")
        mo -= 1
        if mo == 0:
            y, mo = y - 1, 12
    return out


# ---------- МойСклад (только чтение) ----------
def _id(meta_holder):
    return str(((meta_holder or {}).get("meta") or {}).get("href", "")).rstrip("/").split("/")[-1].split("?")[0]


def _rows(path, params, page=1000):
    out, off = [], 0
    while True:
        r = oh.ms("GET", path, params={"limit": page, "offset": off, **params}, timeout=60)
        rows = r if isinstance(r, list) else r.get("rows", [])
        out += rows
        off += page
        if isinstance(r, list) or off >= (r.get("meta") or {}).get("size", 0) or not rows:
            return out


def _profit(frm, to):
    """«Прибыльность по сотрудникам» МойСклад: {id сотрудника МС: {sell, cost, vp}} — итоги компании и сверка."""
    out = {}
    for r in _rows("/report/profit/byemployee", {"momentFrom": frm, "momentTo": to}):
        eid = _id(r.get("employee")) or r.get("employeeId") or ""
        out[eid] = {"sell": ((r.get("sellSum") or 0) - (r.get("returnSum") or 0)) / 100,
                    "cost": ((r.get("sellCostSum") or 0) - (r.get("returnCostSum") or 0)) / 100,
                    "vp": (r.get("profit") or 0) / 100}
    return out


def _company(prof):
    sell = sum(x["sell"] for x in prof.values())
    vp = sum(x["vp"] for x in prof.values())
    return {"revenue": round(sell), "vp": round(vp), "margin": round(vp / sell * 100, 1) if sell else 0}


def _unit_cost(pid):
    import retail_econ
    v, _ = retail_econ._cost(pid)
    return v


def _par(fn, items):
    """Параллельно, не больше WORKERS запросов к МойСклад сразу (лимит МС — 5; общий семафор в order_hook.ms)."""
    items = list(items)
    if len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        return list(ex.map(fn, items))


def _positions(doc):
    """[(товар, количество, цена ₸)] без услуг."""
    rows = [(_id(p.get("assortment")), p.get("quantity") or 0, (p.get("price") or 0) / 100 * (1 - (p.get("discount") or 0) / 100))
            for p in _rows(f"/entity/{doc['kind']}/{doc['id']}/positions", {})
            if ((p.get("assortment") or {}).get("meta") or {}).get("type") != "service"]
    return rows


def _byop(doc):
    """Себестоимость позиций документа так же, как в отчётах прибыльности МойСклад (партии на момент отгрузки):
    отчёт «Остатки по документам». → {товар: (себестоимость, название)}."""
    r = oh.ms("GET", "/report/stock/byoperation",
              params={"filter": f"operation={oh.API}/entity/{doc['kind']}/{doc['id']}"}, timeout=60)
    out = {}
    for row in r.get("rows") or []:
        for p in row.get("positions") or []:
            pid = _id(p)
            c, n = out.get(pid, (0.0, p.get("name") or ""))
            out[pid] = (max(c, (p.get("cost") or 0) / 100), n)
    return out


def _doc_cost(doc):
    """→ {cost, miss: [названия без себестоимости], est: себестоимость не из МС-партий}. Кэш 1 час."""
    k = ("cost", doc["kind"], doc["id"])
    with _lock:
        hit = _cache.get(k)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    pos = _positions(doc)
    try:
        ms = _byop(doc)
    except Exception as e:
        print("KPI: себестоимость документа из МС не получена:", str(e)[:150], flush=True)
        ms = None
    if ms is not None:
        # поле «cost» отчёта — за единицу или за всю строку: считаем оба, выбор — в compute() по сверке с прибыльностью МС
        unit = whole = 0.0
        miss, seen = [], set()
        for pid, q, _ in pos:
            c, name = ms.get(pid) or (0, "")
            if not c:
                miss.append(name or pid)
                continue
            unit += c * q
            if pid not in seen:
                whole += c
            seen.add(pid)
        res = {"unit": unit, "whole": whole, "miss": miss, "est": False}
    else:
        cost, miss = 0.0, []
        for pid, q, _ in pos:
            v = _unit_cost(pid)
            if v is None:
                miss.append(pid)
            else:
                cost += v * q
        res = {"unit": cost, "whole": cost, "miss": miss, "est": True}
    with _lock:
        _cache[k] = (time.time(), res)
    return res


def _costs(docs):
    """{id документа: себестоимость} — пачками, параллельно (не больше WORKERS запросов к МС)."""
    return dict(zip([d["id"] for d in docs], _par(_doc_cost, docs)))


def _day(moment):
    """День месяца по Алматы из времени МойСклад (Москва, на 2 часа раньше)."""
    try:
        return (datetime.strptime(str(moment)[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=2)).day
    except ValueError:
        return 0


def _docs(frm, to):
    """Отгрузки (с номером заказа) и розничные продажи месяца."""
    flt = f"moment>={frm};moment<={to};applicable=true"
    out = []
    for d in _rows("/entity/demand", {"filter": flt, "expand": "customerOrder"}, page=100):
        s = (d.get("sum") or 0) / 100
        out.append({"kind": "demand", "id": d.get("id"), "order": str((d.get("customerOrder") or {}).get("name") or ""),
                    "owner": _id(d.get("owner")), "sum": s, "paid": min(s, (d.get("payedSum") or 0) / 100),
                    "day": _day(d.get("moment"))})
    try:
        for d in _rows("/entity/retaildemand", {"filter": flt}):
            s = (d.get("sum") or 0) / 100
            out.append({"kind": "retaildemand", "id": d.get("id"), "order": "", "owner": _id(d.get("owner")), "sum": s, "paid": s,
                        "day": _day(d.get("moment"))})
    except Exception as e:
        print("KPI: розничные продажи не получены:", e, flush=True)
    return out


def assign(docs, emps, attr):
    """{id сотрудника KPI: [документы]} — каждый документ не больше одного раза.
    Заказ, закреплённый в системе AMURA, — у того, за кем закреплён; незакреплённый — по доп. логину МойСклад."""
    by_chat = {str(e.get("chat")): k for k, e in emps.items() if e.get("chat")}
    by_ms = {e.get("msExtra"): k for k, e in emps.items() if e.get("msExtra")}
    out = {k: [] for k in emps}
    for d in docs:
        who = attr.get(d["order"]) if d["order"] else None
        k = by_chat.get(str(who)) if who else by_ms.get(d["owner"])
        if k:
            out[k].append(d)
    return out


def _sig(c):
    """Кто чьи продажи: меняется — факты пересчитываются."""
    return json.dumps([CALC] + sorted([k, str(e.get("chat") or ""), str(e.get("msExtra") or "")] for k, e in c["emps"].items()))


def _mode(raw, todo, check_docs, prof, extra):
    """«unit» или «whole»: что ближе к себестоимости из «Прибыльности по сотрудникам» МС по доп. логинам;
    сверять не с чем — что ближе к обычной марже (себестоимость ≈ 85 % выручки)."""
    if check_docs:
        ms_cost = sum((prof.get(x) or {}).get("cost", 0) for x in extra)
        if ms_cost:
            du = abs(sum(raw[d["id"]]["unit"] for d in check_docs) - ms_cost)
            dw = abs(sum(raw[d["id"]]["whole"] for d in check_docs) - ms_cost)
            return "unit" if du <= dw else "whole"
    sell = sum(d["sum"] for d in todo.values()) or 1
    u = sum(v["unit"] for v in raw.values()) or 1
    w = sum(v["whole"] for v in raw.values()) or 1
    return "unit" if abs(math.log(u / sell / 0.85)) <= abs(math.log(w / sell / 0.85)) else "whole"


def compute(m, c=None):
    """Факты месяца по каждому сотруднику KPI (без плана и бонуса — они из настроек на лету). Долго: только в фоне."""
    c = c or conf()
    t0 = time.time()
    frm, to, _ = _month_bounds(m)
    docs = _docs(frm, to)
    attr = attributed()
    parts = assign(docs, c["emps"], attr)
    mine = [d for ds in parts.values() for d in ds]
    extra = {e.get("msExtra") for e in c["emps"].values() if e.get("msExtra")}
    check_docs = [d for d in docs if d["owner"] in extra]                 # для сверки с отчётом МС по доп. логину
    todo = {d["id"]: d for d in mine + check_docs}
    raw = _costs(list(todo.values()))
    prof = _profit(frm, to)
    mode = _mode(raw, todo, check_docs, prof, extra)
    costs = {k: {"cost": v[mode], "miss": v["miss"], "est": v["est"]} for k, v in raw.items()}
    emps = {}
    for k, ds in parts.items():
        miss = [n for d in ds for n in costs[d["id"]]["miss"]]
        e = c["emps"][k]
        f = {"rev": sum(d["sum"] for d in ds), "paid": sum(d["paid"] for d in ds),
             "cost": sum(costs[d["id"]]["cost"] for d in ds), "miss": len(miss), "missNames": sorted(set(miss))[:10],
             "est": sum(1 for d in ds if costs[d["id"]]["est"]),
             "count": len(ds), "fromSystem": sum(1 for d in ds if d["order"] and d["order"] in attr),
             "nPaid": sum(1 for d in ds if d["sum"] and d["paid"] >= d["sum"] - 0.5)}
        byday = {}
        for d in ds:                                                       # ВП по дням — для недельного ориентира
            byday[str(d.get("day") or 0)] = byday.get(str(d.get("day") or 0), 0) + d["sum"] - costs[d["id"]]["cost"]
        f["byday"] = {k: round(v) for k, v in byday.items()}
        byrev = {}
        for d in ds:
            byrev[str(d.get("day") or 0)] = byrev.get(str(d.get("day") or 0), 0) + d["sum"]
        f["bydayRev"] = {k: round(v) for k, v in byrev.items()}
        if e.get("msExtra"):                                              # сверка: наш расчёт по логину МС = отчёт МС?
            ours = [d for d in check_docs if d["owner"] == e["msExtra"]]
            o_rev = sum(d["sum"] for d in ours)
            o_vp = o_rev - sum(costs[d["id"]]["cost"] for d in ours)
            r = prof.get(e["msExtra"]) or {"sell": 0, "vp": 0}
            f["check"] = {"login": e.get("msExtraName") or "", "msVp": round(r["vp"]), "msSell": round(r["sell"]),
                          "ourVp": round(o_vp), "ourSell": round(o_rev)}
        emps[k] = f
    crev = {}
    for d in docs:                                                         # компания: выручка по дням и оплаченная доля
        crev[str(d.get("day") or 0)] = crev.get(str(d.get("day") or 0), 0) + d["sum"]
    comp = _company(prof)
    comp.update(bydayRev={k: round(v) for k, v in crev.items()}, docSum=round(sum(d["sum"] for d in docs)),
                docPaid=round(sum(d["paid"] for d in docs)))
    snap = {"month": m, "at": time.time(), "secs": round(time.time() - t0, 1), "sig": _sig(c),
            "company": comp, "emps": emps}
    with inbox.db() as d:
        inbox.set_setting(d, SNAP + m, json.dumps(snap, ensure_ascii=False))
    print(f"KPI: {m} посчитан за {snap['secs']} с, документов {len(todo)}", flush=True)
    return snap


def snapshot(m):
    with inbox.db() as d:
        raw = inbox.get_setting(d, SNAP + m, "")
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _job(m):
    try:
        compute(m)
    except Exception as e:
        print(f"KPI: {m} не посчитан:", str(e)[:300], flush=True)
        with _lock:
            _errors[m] = (time.time(), str(e)[:200])
    finally:
        with _lock:
            _running.discard(m)


def _spawn(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True, name="kpi-" + "-".join(map(str, args))).start()


def ensure(m, force=False):
    """Снимок месяца свежий? Нет — пересчёт в фоне (один на месяц). → идёт ли расчёт."""
    s = snapshot(m)
    cur = m == month_key(_now())
    stale = (s is None or force or s.get("sig") != _sig(conf())
             or (cur and not 0 <= time.time() - (s.get("at") or 0) <= FRESH))      # метка из будущего (часы сервера) — тоже пересчёт
    if not stale:
        return False
    with _lock:
        if m in _running:
            return True
        if not force and m in _errors and time.time() - _errors[m][0] < FRESH:
            return False                     # МойСклад не ответил — следующая попытка через 10 минут (или «Обновить»)
        _running.add(m)
        _errors.pop(m, None)
    _spawn(_job, m)
    return True


def _poll():
    time.sleep(90)
    while True:
        try:
            import modules
            if modules.enabled("kpi"):
                ensure(month_key(_now()))
        except Exception as e:
            print("KPI: фоновый пересчёт:", e, flush=True)
        time.sleep(FRESH)


def start_poller():
    """Пересчёт текущего месяца раз в FRESH секунд, пока модуль включён (экран всегда открывается сразу)."""
    import bg
    if bg.in_master():
        bg.start(start_poller)
        return
    if bg.STANDBY:
        return
    if _poller[0] is None:
        _poller[0] = threading.Thread(target=_poll, daemon=True, name="kpi-poll")
        _poller[0].start()


# ---------- расчёт карточки (быстро, из снимка) ----------
EMPTY = {"rev": 0, "paid": 0, "cost": 0, "miss": 0, "count": 0, "fromSystem": 0, "nPaid": 0}


def week(plan, byday, m, now):
    """Недельный ориентир из месячного плана (неделя пн–вс по Алматы, внутри месяца):
    нужно на неделю = (план − ВП до начала недели) × дней недели в месяце / дней от начала недели до конца месяца
    (неполная неделя — пропорционально календарным дням); сделано за неделю; темп — против равномерного по дням месяца."""
    if not plan or m != month_key(now):
        return None
    _, _, days = _month_bounds(m)
    day = now.day
    start = max(1, day - now.weekday())
    end = min(days, day + (6 - now.weekday()))
    v = {int(k): x for k, x in (byday or {}).items() if str(k).isdigit()}
    before = sum(x for k, x in v.items() if 0 < k < start)
    done = sum(x for k, x in v.items() if start <= k <= day)
    left = max(0, plan - before)
    need = left * (end - start + 1) / (days - start + 1)
    fact = sum(x for k, x in v.items() if 0 < k <= day)
    ahead = fact - plan * day / days
    return {"from": start, "to": end, "need": round(need), "done": round(done),
            "pct": round(done / need * 100, 1) if need else None, "ahead": round(ahead)}


def today(plan, byday, m, now, workdays=None):
    """Дневной ориентир: (план − факт на начало дня) / оставшиеся рабочие дни месяца, включая сегодня."""
    if not plan or m != month_key(now):
        return None
    _, _, days = _month_bounds(m)
    wd = set(workdays or WORKDAYS)
    v = {int(k): x for k, x in (byday or {}).items() if str(k).isdigit()}
    d0 = now.day
    before = sum(x for k, x in v.items() if 0 < k < d0)
    done = v.get(d0, 0)
    first = now.replace(day=1)
    left = [d for d in range(d0, days + 1) if (first.weekday() + d - 1) % 7 in wd]
    if now.weekday() not in wd:
        return {"off": True, "done": round(done), "need": 0, "pct": None, "left": len(left)}
    need = max(0, plan - before) / len(left) if left else max(0, plan - before)
    return {"off": False, "need": round(need), "done": round(done), "pct": round(done / need * 100, 1) if need else None,
            "left": len(left)}


def card(eid, e, m, f, now=None, comp=None, prev_margin=None):
    now = now or _now()
    _, _, days = _month_bounds(m)
    cur = m == month_key(now)
    day = now.day if cur else days
    f = f or EMPTY
    rev, paid, cost = f["rev"], f["paid"], f["cost"]
    vp = rev - cost
    share = max(0.0, min(1.0, paid / rev)) if rev else 0.0
    vp_paid = vp * share
    plan_by, scope = e.get("planBy") or "vp", e.get("scope") or "own"
    comp = comp or {}
    if scope == "company":                                                # охват — вся компания (итоги МС за месяц)
        c_share = max(0.0, min(1.0, (comp.get("docPaid") or 0) / comp["docSum"])) if comp.get("docSum") else 0.0
        c_vp, c_rev = comp.get("vp") or 0, comp.get("revenue") or 0
        base_vp = c_vp * c_share
        fact = c_rev if plan_by == "rev" else c_vp
        c_m = c_vp / c_rev if c_rev else 0
        byday = {k: (x if plan_by == "rev" else x * c_m) for k, x in (comp.get("bydayRev") or {}).items()}
    else:
        base_vp = vp_paid
        fact = rev if plan_by == "rev" else vp
        byday = f.get("bydayRev") if plan_by == "rev" else f.get("byday")
    plan = plan_for(e, m)
    forecast = fact / day * days if cur and day else fact
    margin = round(vp / rev * 100, 1) if rev else 0
    b, how = bonus(e, base_vp, plan, fact if plan_by == "rev" or scope == "company" else base_vp, level_fact=fact)
    draft = bool(e.get("draft"))
    b_shown = 0 if draft else b
    salary = e.get("salary") or 0
    if scope == "company":
        cur_m, cur_share = (c_m, c_share)
    else:
        cur_m, cur_share = ((vp / rev) if rev else 0, share)
    lv_m = cur_m if cur_m > 0 else (prev_margin or 0)                          # месяц только начался — маржа прошлого
    lv_sh = cur_share if (rev if scope != "company" else comp.get("docSum")) else 1.0
    lv = level_info(e, fact, base_vp, margin=lv_m, share=lv_sh, by=plan_by) if (e.get("scheme") == "levels" and e.get("levels")) else None
    if lv and draft:
        lv = {**lv, "draft": True}
    return {"id": eid, "name": e.get("name") or "", "chat": e.get("chat") or "", "msExtraName": e.get("msExtraName") or "",
            "month": m, "plan": plan, "planBy": plan_by, "scope": scope, "fact": round(fact), "vp": round(vp),
            "pct": round(fact / plan * 100, 1) if plan else None,
            "forecast": round(forecast), "forecastPct": round(forecast / plan * 100, 1) if plan else None,
            "revenue": round(rev), "cost": round(cost), "noCost": f["miss"], "margin": margin,
            "lowMargin": bool(rev) and margin < LOW_MARGIN, "count": f["count"], "fromSystem": f["fromSystem"],
            "paid": round(paid), "debt": round(rev - paid), "nPaid": f["nPaid"],
            "vpPaid": round(vp_paid), "baseVp": round(base_vp), "salary": salary, "bonus": b_shown, "bonusCalc": b,
            "bonusHow": how, "total": salary + b_shown, "scheme": e.get("scheme") or "", "draft": draft, "day": day,
            "days": days, "pending": f is EMPTY, "missNames": f.get("missNames") or [], "est": f.get("est") or 0,
            "check": f.get("check"), "week": week(plan, byday, m, now), "today": today(plan, byday, m, now, e.get("workdays")),
            "levels": lv}


def view(m, only=None, force=False):
    """Ответ экрана сразу: последний снимок + идёт ли пересчёт. Без снимка — ready=False («Считаю…»)."""
    c = conf()
    computing = ensure(m, force)
    s = snapshot(m)
    with _lock:
        err = (_errors.get(m) or (0, ""))[1]
    base = {"month": m, "computing": computing, "error": err if not s else "", "ready": bool(s)}
    if not s:
        return {**base, "cards": [], "company": None, "at": None}
    emps = s.get("emps") or {}
    ps = snapshot(_months_back(m, 2)[1]) or {}

    def prev_m(k, e):
        """Маржа прошлого месяца — для оценки уровней, пока в этом месяце продаж нет."""
        if (e.get("scope") or "own") == "company":
            pc = ps.get("company") or {}
            return (pc.get("vp") or 0) / pc["revenue"] if pc.get("revenue") else 0
        pf = (ps.get("emps") or {}).get(k) or {}
        return (pf.get("rev", 0) - pf.get("cost", 0)) / pf["rev"] if pf.get("rev") else 0
    cards = [card(k, e, m, emps.get(k), comp=s.get("company"), prev_margin=prev_m(k, e))
             for k, e in c["emps"].items() if only is None or k == only]
    at = datetime.fromtimestamp(s["at"], oh.ALMATY).strftime("%d.%m %H:%M")
    return {**base, "cards": cards, "company": s.get("company"), "at": at, "secs": s.get("secs")}


def history(eid, n=HIST):
    """Из снимков месяцев (прошлые месяцы не меняются — считаются один раз); недостающие — в фоне, по одному."""
    c = conf()
    e = c["emps"].get(eid)
    if not e:
        return [], False
    out, pending = [], False
    for m in _months_back(month_key(_now()), n):
        s = snapshot(m)
        if not s or s.get("sig") != _sig(c):
            pending = True
            _queue_hist(m)
            if not s:
                out.append({"month": m, "pending": True})
                continue
        x = card(eid, e, m, (s.get("emps") or {}).get(eid), comp=s.get("company"))
        out.append({k: x[k] for k in ("month", "plan", "vp", "fact", "planBy", "pct", "vpPaid", "bonus", "bonusCalc", "revenue", "margin",
                                      "lowMargin", "debt", "draft", "count")})
    return out, pending


_hist_q = []


def _queue_hist(m):
    """Прошлые месяцы — по одному за раз, чтобы не занимать МойСклад."""
    with _lock:
        if m in _hist_q or m in _running:
            return
        _hist_q.append(m)
        start = len(_hist_q) == 1
    if start:
        _spawn(_hist_worker)


def _hist_worker():
    while True:
        with _lock:
            if not _hist_q:
                return
            m = _hist_q[0]
            busy = m in _running
            if not busy:
                _running.add(m)
        if not busy:
            _job(m)
        with _lock:
            _hist_q.pop(0)


def ms_employees():
    """Логины МойСклад для «доп. логина» в настройках."""
    try:
        return [{"id": r.get("id"), "name": r.get("name") or r.get("fullName") or ""}
                for r in _rows("/entity/employee", {"filter": "archived=false"})]
    except Exception:
        return []


# ---------- API ----------
def _who():
    import admin
    import modules
    me = admin.who()
    if not me:
        return None, (jsonify(ok=False, error="Войдите заново"), 401)
    if not modules.enabled("kpi"):
        return None, (jsonify(ok=False, error="Модуль «KPI» выключен"), 404)
    return me, None


def _own(me, c):
    return next((k for k, e in c["emps"].items() if e.get("chat") and str(e["chat"]) == str(me.get("chat"))), None)


STAFF_KEYS = ("id", "name", "month", "plan", "vp", "pct", "forecast", "forecastPct", "vpPaid", "bonus", "bonusCalc", "bonusHow",
              "draft", "day", "days", "pending", "week", "today", "levels", "planBy", "scope", "fact",
              "salary", "total")             # оклад — свой, сотрудник видит (решение владельца 29.11.2026)


def _team():
    import team
    rows = [{"chat": str(oh.OWNER), "name": "Владелец", "kpi": True}]
    return rows + [{"chat": s["chat"], "name": s["name"], "kpi": "kpi" in s["perms"]} for s in team.staff() if s.get("active")]


def _month_arg():
    m = request.args.get("month") or month_key(_now())
    return m if len(m) == 7 and m[4] == "-" and m[:4].isdigit() and m[5:].isdigit() else month_key(_now())


@bp.get("/admin/api/kpi")
def route_get():
    """Отвечает сразу из снимка; пересчёт — в фоне (раз в 10 минут, по кнопке «Обновить» — сразу)."""
    me, err = _who()
    if err:
        return err
    m = _month_arg()
    if me["role"] != "owner":
        if "kpi" not in me["perms"]:
            return jsonify(ok=False, error="Нет доступа к KPI — его даёт владелец в «Команде»"), 403
        eid = _own(me, conf())
        if not eid:
            return jsonify(ok=True, staff=True, ready=True, cards=[], month=m)
        v = view(m, only=eid)
        v["cards"] = [{**{k: x[k] for k in STAFF_KEYS}, "levels": staff_levels(x["levels"]),
                       "bonusHow": "по уровням" if x["scheme"] == "levels" else x["bonusHow"]} for x in v["cards"]]
        v.pop("company", None)
        return jsonify(ok=True, staff=True, **v)
    v = view(m, force=request.args.get("refresh") == "1")
    return jsonify(ok=True, staff=False, lowMargin=LOW_MARGIN, team=_team(), conf=conf(), **v)


@bp.get("/admin/api/kpi/history")
def route_history():
    me, err = _who()
    if err:
        return err
    if me["role"] != "owner":
        return jsonify(ok=False, error="История — только владелец"), 403
    items, pending = history(request.args.get("id", ""))
    return jsonify(ok=True, items=items, pending=pending, lowMargin=LOW_MARGIN)


@bp.get("/admin/api/kpi/employees")
def route_employees():
    me, err = _who()
    if err:
        return err
    if me["role"] != "owner":
        return jsonify(ok=False, error="Только владелец"), 403
    return jsonify(ok=True, items=ms_employees())


@bp.put("/admin/api/kpi/settings")
def route_put():
    me, err = _who()
    if err:
        return err
    if me["role"] != "owner":
        return jsonify(ok=False, error="Настройки KPI — только владелец"), 403
    b = request.get_json(silent=True) or {}
    try:
        c, eid = set_emp(b.get("id"), b)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, id=eid, conf=c)
