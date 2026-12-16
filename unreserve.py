"""Автоснятие резерва (задача Склада, владелец 11.12.2026: «Пусть делают»).

Раз в час: заказы покупателей в МойСклад старше N часов (по умолчанию 24) без оплаты и без отгрузки — резерв по их позициям
снимаем (reserve = 0 по позиции; количество и цены не трогаем), чтобы товар снова был свободен на сайтах.
Не трогаем: оплаченные и частично оплаченные, отгруженные (и частично), статусы кроме «Новый» и «Подтвержден» (собран, отгружен,
доставлен, возврат, отменён), заказы WB/Ozon (externalCode wb-/ozon-/ozon2-… — товар лежит до сдачи, оплата приходит позже),
заказы, где товар везёт сосед-поставщик (sup_orders: ждём ответа / готовит / забрали), непроведённые (их резерв ни на что не влияет).
Режим «проверка» (переключатель в «Настройках»): ничего не меняем, только список «что снимется». По умолчанию — проверка,
боевой — после сверки Складом списка проверки. В МойСклад есть и свой сценарий «Снятие резерва» — этот модуль страхует его.
В журнал заказа: «Резерв снят автоматически: 24 ч без оплаты и отгрузки». Модуль «Автоснятие резерва» в «Настройках».
"""
import json
import re
import time

import bg
import inbox
import order_hook as oh

STATES = ("Новый", "Подтвержден")                 # остальные статусы (Собран, Отгружен, …) не трогаем
MP_CODE = re.compile(r"^(wb|ozon)\d*-", re.I)      # заказы маркетплейсов (marketplaces.py: externalCode <канал>-<номер>)
RESERVABLE = ("product", "variant", "bundle")
HOURS_KEY, LIVE_KEY, LAST_KEY = "unreserve_hours", "unreserve_live", "unreserve_last"
SUP_ACTIVE = ("new", "ready", "picked")
EVERY = 3600
MSK = 3 * 3600                                     # время в МойСклад — московское


def hours():
    try:
        with inbox.db() as d:
            return max(1, min(24 * 30, int(float(inbox.get_setting(d, HOURS_KEY, "24") or 24))))
    except (TypeError, ValueError):
        return 24


def live():
    with inbox.db() as d:
        return inbox.get_setting(d, LIVE_KEY, "0") == "1"     # до сверки Склада (17.12.2026) — только проверка (Хиро, 16.12)


def settings(h=None, on_live=None):
    with inbox.db() as d:
        if h is not None:
            inbox.set_setting(d, HOURS_KEY, str(max(1, min(24 * 30, int(h)))))
        if on_live is not None:
            inbox.set_setting(d, LIVE_KEY, "1" if on_live else "0")
    return {"hours": hours(), "live": live()}


def last():
    with inbox.db() as d:
        try:
            return json.loads(inbox.get_setting(d, LAST_KEY, "") or "null")
        except ValueError:
            return None


def _state_hrefs():
    meta = oh.ms("GET", "/entity/customerorder/metadata", timeout=30)
    return {s["name"]: s["meta"]["href"] for s in meta.get("states", []) if s.get("name") in STATES}


def _sup_numbers():
    """Номера заказов, где товар везёт сосед-поставщик (заявка ещё жива)."""
    try:
        import sup_orders
        with sup_orders.db() as d:
            rows = d.run("SELECT number FROM sup_order WHERE status IN (%s, %s, %s)", SUP_ACTIVE, many=True) or []
        return {str(r[0]) for r in rows}
    except Exception as e:
        print("Автоснятие резерва: заявки поставщикам не прочитаны:", str(e)[:150], flush=True)
        return None                                 # не знаем — лучше пропустить прогон, чем снять резерв под товар соседа


def why_skip(o, sup):
    """Причина не трогать заказ (или "" — подходит)."""
    if (o.get("payedSum") or 0) > 0:
        return "есть оплата"
    if (o.get("shippedSum") or 0) > 0:
        return "есть отгрузка"
    if MP_CODE.match(str(o.get("externalCode") or "")):
        return "заказ маркетплейса"
    if str(o.get("name")) in sup:
        return "товар везёт поставщик"
    if not o.get("applicable", True):
        return "не проведён"
    if not (o.get("reservedSum") or 0) > 0:
        return "нет резерва"
    return ""


def _positions(oid):
    """Позиции заказа без названий товаров (нужны только id, резерв и тип) — быстрее oh.order_positions."""
    rows, off = [], 0
    while True:
        part = oh.ms("GET", f"/entity/customerorder/{oid}/positions", params={"limit": 1000, "offset": off}, timeout=30).get("rows", [])
        rows += part
        if len(part) < 1000 or off > 10000:
            return rows
        off += 1000


def candidates(now=None):
    """Заказы под снятие резерва → [{id, number, moment, sum, agent, positions: [{id, reserve}]}]."""
    h = hours()
    cut = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime((now or time.time()) + MSK - h * 3600))
    sup = _sup_numbers()
    if sup is None:
        raise RuntimeError("заявки поставщикам не прочитаны")
    out = []
    for name, href in _state_hrefs().items():
        off = 0
        while True:
            rows = oh.ms("GET", "/entity/customerorder", timeout=60, params={
                "filter": f"state={href};applicable=true;moment<{cut}", "limit": 1000, "offset": off}).get("rows", [])
            for o in rows:
                if why_skip(o, sup):
                    continue
                pos = [{"id": p["id"], "reserve": p.get("reserve") or 0} for p in _positions(o["id"])
                       if (p.get("reserve") or 0) > 0 and p["assortment"]["meta"]["type"] in RESERVABLE]
                if pos:
                    out.append({"id": o["id"], "number": o.get("name", ""), "moment": (o.get("moment") or "")[:16], "state": name,
                                "sum": round((o.get("sum") or 0) / 100), "positions": pos})
            if len(rows) < 1000 or off > 20000:
                break
            off += 1000
    out.sort(key=lambda x: x["moment"])
    return out


def release(o, h):
    """Снять резерв по позициям заказа. Перед записью — свежая проверка: оплату или отгрузку могли провести только что."""
    fresh = oh.ms("GET", f"/entity/customerorder/{o['id']}", params={"expand": "state"}, timeout=30)
    if (fresh.get("state") or {}).get("name") not in STATES or why_skip(fresh, set()) not in ("", "нет резерва"):
        return 0
    n = 0
    for p in o["positions"]:
        oh.ms("PUT", f"/entity/customerorder/{o['id']}/positions/{p['id']}", json={"reserve": 0}, timeout=30)
        n += 1
        time.sleep(0.1)
    return n


def run(force_dry=False):
    """Один прогон. → итог (он же сохраняется для «Настроек»)."""
    h, is_live = hours(), live() and not force_dry
    res = {"at": int(time.time()), "hours": h, "live": is_live, "orders": [], "error": ""}
    try:
        found = candidates()
    except Exception as e:
        res["error"] = str(e)[:300]
        found = []
    done = 0
    for o in found:
        item = {k: o[k] for k in ("number", "moment", "state", "sum")}
        item["positions"] = len(o["positions"])
        item["units"] = sum(p["reserve"] for p in o["positions"])
        if is_live:
            try:
                item["released"] = release(o, h)
            except Exception as e:
                item["error"] = str(e)[:150]
                item["released"] = 0
            if item["released"]:
                done += 1
                _log(o["number"], f"Резерв снят автоматически: {h} ч без оплаты и отгрузки")
        res["orders"].append(item)
    if done:
        for k in [k for k in list(oh._cache) if isinstance(k, str) and k.startswith("ostk:")]:
            oh._cache.pop(k, None)
        _drop_stock_cache()
    with inbox.db() as d:
        inbox.set_setting(d, LAST_KEY, json.dumps(res, ensure_ascii=False)[:60000])
    print(f"Автоснятие резерва ({'боевой' if is_live else 'проверка'}, {h} ч): заказов {len(found)}, снято {done}"
          + (f", ошибка: {res['error']}" if res["error"] else ""), flush=True)
    return res


def _log(number, text):
    try:
        import admin
        admin._olog(number, text, who_name="Система")
    except Exception as e:
        print("Автоснятие резерва: журнал заказа:", str(e)[:150], flush=True)


def _drop_stock_cache():
    """Свободный остаток на сайтах — заново из МойСклад, а не из кэша."""
    for k in [k for k in list(oh._cache) if isinstance(k, str) and k.startswith(("stock", "live"))]:
        oh._cache.pop(k, None)


def _loop():
    import modules
    time.sleep(300)                                 # после старта — дать подняться остальному
    while True:
        try:
            if modules.enabled("unreserve"):
                run()
        except Exception as e:
            print("Автоснятие резерва:", str(e)[:200], flush=True)
        time.sleep(EVERY)


def start():
    bg.start(_loop, name="unreserve")
