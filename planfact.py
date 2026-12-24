"""План / факт на главной (владелец 24.12.2026): выручка и валовая прибыль за сегодня и с 1-го числа против плана,
сколько продавать в день до конца месяца, премии продавца (Руфина) и сборщика.

План по месяцам — в настройке plan_fact (правится в системе AMURA без кода). Дневной план = план месяца / дни плана
(все дни месяца, включая выходные; у мая 2027 план на 1–15 число). Факт — отчёт МойСклад «Прибыльность по товарам»
(отгрузки и розница минус возвраты, себестоимость — как в МойСклад), как в дашборде главной.
Премии: продавец — 4 %, сборщик — 2 % от валовой прибыли месяца сверх порога (6 400 000 ₸); до 24.12.2026 было 10 % и 5 %.
Цель плана — прирост капитала до 217 000 $ к 15.05.2027.

Считается заранее, в фоне (владелец 24.12.2026: «человек заходит в любое время и сразу видит готовые цифры»): раз в 3 минуты
сервер пересчитывает блок и сохраняет итог (plan_fact_last); главная сразу показывает сохранённое со временем обновления.
Факт прошедших дней хранится постоянно (plan_fact_days); последние 2 дня пересчитываются каждый раз (поздние правки
документов), весь месяц — раз в сутки ночью.
"""
import calendar
import json
import threading
import time
from datetime import datetime, timedelta

import bg

import inbox
import order_hook as oh

KEY = "plan_fact"
# выручка за месяц (₸), валовая прибыль за месяц (₸), дней в плане (0 — весь месяц).
# Январь и май — из плана владельца (254 516 и 374 668 ₸ прибыли в день); февраль–апрель — маржа по прямой от 13,7 % к 15 %:
# владелец назвал только выручку этих месяцев, прибыль правится в «План / факт → Изменить план».
DEFAULT = {
    "months": {
        "2027-01": {"revenue": 57600000, "profit": 7890000, "days": 0},
        "2027-02": {"revenue": 63000000, "profit": 8840000, "days": 0},
        "2027-03": {"revenue": 72200000, "profit": 10360000, "days": 0},
        "2027-04": {"revenue": 72200000, "profit": 10600000, "days": 0},
        "2027-05": {"revenue": 37500000, "profit": 5620020, "days": 15},
    },
    "bonus": {"threshold": 6400000, "seller": 4, "picker": 2, "sellerName": "Руфина", "pickerName": "Сборщик"},
    "goal": "Прирост капитала до 217 000 $ к 15 мая 2027",
}


def conf():
    try:
        with inbox.db() as d:
            v = json.loads(inbox.get_setting(d, KEY, "") or "null")
    except ValueError:
        v = None
    if not isinstance(v, dict):
        return json.loads(json.dumps(DEFAULT))
    out = json.loads(json.dumps(DEFAULT))
    out["months"] = v.get("months") if isinstance(v.get("months"), dict) else out["months"]
    bo = dict(v.get("bonus") or {})
    if (bo.get("seller"), bo.get("picker")) in ((10, 5), (10.0, 5.0)):     # старые ставки — владелец 24.12.2026: 4 % и 2 %
        bo.update(seller=4, picker=2)
    out["bonus"].update(bo)
    out["goal"] = str(v.get("goal", out["goal"]))[:200]
    return out


def save(b):
    """Проверка и запись плана: месяцы ГГГГ-ММ, суммы — целые ≥ 0, дни 0..31, проценты 0..100."""
    months = {}
    for k, m in (b.get("months") or {}).items():
        if not (isinstance(k, str) and len(k) == 7 and k[4] == "-" and k[:4].isdigit() and k[5:].isdigit() and 1 <= int(k[5:]) <= 12):
            raise ValueError(f"Месяц «{k}» — в виде ГГГГ-ММ")
        try:
            rev, pr, days = round(float(m.get("revenue") or 0)), round(float(m.get("profit") or 0)), int(m.get("days") or 0)
        except (TypeError, ValueError, AttributeError):
            raise ValueError(f"{k}: суммы — числа")
        if rev < 0 or pr < 0 or not 0 <= days <= 31:
            raise ValueError(f"{k}: суммы не меньше 0, дней — от 0 до 31")
        months[k] = {"revenue": rev, "profit": pr, "days": days}
    bo = b.get("bonus") or {}
    try:
        bonus = {"threshold": round(float(bo.get("threshold", 0))), "seller": float(bo.get("seller", 0)), "picker": float(bo.get("picker", 0)),
                 "sellerName": str(bo.get("sellerName") or "Продавец")[:40], "pickerName": str(bo.get("pickerName") or "Сборщик")[:40]}
    except (TypeError, ValueError):
        raise ValueError("Премии: порог и проценты — числа")
    if bonus["threshold"] < 0 or not (0 <= bonus["seller"] <= 100 and 0 <= bonus["picker"] <= 100):
        raise ValueError("Премии: порог не меньше 0, проценты от 0 до 100")
    v = {"months": months, "bonus": bonus, "goal": str(b.get("goal") or "")[:200]}
    with inbox.db() as d:
        inbox.set_setting(d, KEY, json.dumps(v, ensure_ascii=False))
    return conf()


def plan_day(c, day):
    """План на день (выручка, прибыль) и план месяца; (None, …) — на этот месяц плана нет или день вне плана."""
    m = c["months"].get(day.strftime("%Y-%m"))
    if not m:
        return None, None, 0
    n = m.get("days") or calendar.monthrange(day.year, day.month)[1]
    if day.day > n:
        return None, m, n
    return {"revenue": m["revenue"] / n, "profit": m["profit"] / n}, m, n


def calc(now, fact):
    """fact(a, b) → {"sales", "profit"} за [a, b). Всё, что показывает блок, — в целых тенге."""
    c = conf()
    d0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    m0 = d0.replace(day=1)
    pd, pm, n = plan_day(c, d0)
    pct = lambda f, p: round(f / p * 100) if p else None
    out = {"date": d0.strftime("%Y-%m-%d"), "goal": c["goal"], "hasPlan": bool(pm),
           "nextPlan": min((k for k in c["months"] if k > d0.strftime("%Y-%m")), default="")}
    today = fact(d0, d0 + timedelta(days=1))
    out["today"] = {"factRevenue": round(today["sales"]), "factProfit": round(today["profit"]),
                    "planRevenue": round(pd["revenue"]) if pd else None, "planProfit": round(pd["profit"]) if pd else None}
    out["today"]["pctRevenue"] = pct(today["sales"], pd and pd["revenue"])
    out["today"]["pctProfit"] = pct(today["profit"], pd and pd["profit"])
    import concurrent.futures as cf
    days = [m0 + timedelta(days=i) for i in range(d0.day - 1)]     # прошлые дни месяца — каждый отдельно (для графика), сегодня — уже есть
    with cf.ThreadPoolExecutor(6) as ex:
        past = list(ex.map(lambda x: fact(x, x + timedelta(days=1)), days))
    daily = past + [today]
    month = {"sales": sum(x["sales"] for x in daily), "profit": sum(x["profit"] for x in daily)}
    mon = {"factRevenue": round(month["sales"]), "factProfit": round(month["profit"]), "daysInPlan": n, "day": d0.day,
           "daysInMonth": calendar.monthrange(d0.year, d0.month)[1],
           "daily": [{"day": i + 1, "revenue": round(x["sales"]), "profit": round(x["profit"])} for i, x in enumerate(daily)]}
    if pm:
        upto = min(d0.day, n)
        mon["planDailyRevenue"], mon["planDailyProfit"] = round(pm["revenue"] / n), round(pm["profit"] / n)
        mon.update(planRevenueToDate=round(pm["revenue"] / n * upto), planProfitToDate=round(pm["profit"] / n * upto),
                   planRevenue=pm["revenue"], planProfit=pm["profit"])
        mon["pctRevenue"] = pct(month["sales"], mon["planRevenueToDate"])
        mon["pctProfit"] = pct(month["profit"], mon["planProfitToDate"])
        left = max(n - d0.day, 0)                       # дней плана после сегодняшнего
        mon["daysLeft"] = left
        mon["needRevenuePerDay"] = round(max(pm["revenue"] - month["sales"], 0) / left) if left else round(max(pm["revenue"] - month["sales"], 0))
        mon["needProfitPerDay"] = round(max(pm["profit"] - month["profit"], 0) / left) if left else round(max(pm["profit"] - month["profit"], 0))
    out["month"] = mon
    b = c["bonus"]
    over = max(month["profit"] - b["threshold"], 0)
    out["bonus"] = {"threshold": b["threshold"], "over": round(over), "seller": round(over * b["seller"] / 100),
                    "picker": round(over * b["picker"] / 100), "sellerPct": b["seller"], "pickerPct": b["picker"],
                    "sellerName": b["sellerName"], "pickerName": b["pickerName"],
                    "toThreshold": round(max(b["threshold"] - month["profit"], 0))}
    return out


DAYS_KEY, LAST_KEY, FULL_KEY = "plan_fact_days", "plan_fact_last", "plan_fact_full"
EVERY = 180
RECHECK_DAYS = 2                                    # прошедшие дни, которые всё равно пересчитываем: правки задним числом
_lock = threading.Lock()


def _get(key, default):
    try:
        with inbox.db() as d:
            v = json.loads(inbox.get_setting(d, key, "") or "null")
        return v if v is not None else default
    except ValueError:
        return default


def _put(key, v):
    with inbox.db() as d:
        inbox.set_setting(d, key, json.dumps(v, ensure_ascii=False))


def _ms_fact(a, b):
    """Факт за [a, b) из МойСклад: отчёт «Прибыльность по товарам» — как в дашборде главной."""
    import admin
    return admin._gross(admin._profit_rows(a, b))


def refresh(now=None, full=False, raw=None):
    """Пересчитать блок и сохранить. Прошедшие дни — из базы (кроме последних RECHECK_DAYS и всех при full), сегодня — заново."""
    raw = raw or _ms_fact
    with _lock:
        now = now or datetime.now(oh.ALMATY)
        d0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days = _get(DAYS_KEY, {})
        fresh_from = d0 - timedelta(days=RECHECK_DAYS)

        def fact(a, b):
            if b > d0:                              # сегодня — всегда из МойСклад
                return raw(a, b)
            k = a.strftime("%Y-%m-%d")
            if not full and a < fresh_from and k in days:
                return days[k]
            v = raw(a, b)
            days[k] = {"sales": v["sales"], "profit": v["profit"]}
            return v
        data = calc(now, fact)
        keep = (d0 - timedelta(days=400)).strftime("%Y-%m-%d")         # больше года не храним
        _put(DAYS_KEY, {k: v for k, v in days.items() if k >= keep})
        out = {"at": int(time.time()), "data": data}
        _put(LAST_KEY, out)
        return out


def last():
    v = _get(LAST_KEY, None)
    return v if isinstance(v, dict) and v.get("data") else None


def _loop():
    time.sleep(20)
    while True:
        try:
            now = datetime.now(oh.ALMATY)
            full = now.hour >= 4 and _get(FULL_KEY, "") != now.strftime("%Y-%m-%d")   # раз в сутки — весь месяц заново
            refresh(now, full=full)
            if full:
                _put(FULL_KEY, now.strftime("%Y-%m-%d"))
        except Exception as e:
            print("План / факт: фоновый пересчёт:", str(e)[:200], flush=True)
        time.sleep(EVERY)


def start():
    bg.start(_loop, name="planfact")
