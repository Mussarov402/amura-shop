"""Доставка в корзине розничного сайта (amura.kz) — как на WB: способ получения, цена и срок сразу.

Способы: «Курьер» (по Алматы — Яндекс, с выбором дня и интервала; в другие города — СДЭК до двери),
«Пункт выдачи СДЭК» (список пунктов и постаматов города), «Самовывоз».
Цена для клиента — ступени по сумме товаров из настроек доставки (delivery.price); СДЭК до двери —
всегда дороже на door_extra (по умолчанию 1 000 ₸) и никогда не бесплатна. Сроки СДЭК — из калькулятора СДЭК.
Сервер пересчитывает цену доставки при заказе сам (order_core), цене из браузера не верим.
"""
import re
import time

from flask import Blueprint, jsonify, request

import delivery
import order_hook as oh

bp = Blueprint("checkout", __name__)
bp.after_request(oh.cors)


def is_almaty(city):
    return "алмат" in str(city or "").lower() or "almaty" in str(city or "").lower()


def door_extra():
    return int(delivery.conf()["rules"].get("door_extra", 1000) or 0)


def allowed(city, pickup=False):
    """Способы получения на рознице: Алматы — Яндекс «в течение дня», пункт СДЭК, Express; другие города — пункт выдачи СДЭК.
    Самовывоз на сайте — выключателем «Самовывоз на розничном сайте» (Настройки → Доставка; владелец 11.11.2026: «только доставкой»,
    17.11.2026: временно включить для теста оплаты Kaspi); pickup=True — заказ из системы AMURA."""
    if not is_almaty(city):
        return ("cdek",)
    out = ("courier", "cdek", "express") if delivery.express_state()["open"] else ("courier", "cdek")
    return out + ("pickup",) if pickup or delivery.conf()["rules"].get("rpickup") else out


def free_all():
    """Порог бесплатной доставки — один на все способы, кроме Express (Настройки → Доставка, по умолчанию 50 000 ₸)."""
    return int(delivery.conf()["rules"].get("free_all", 50000) or 0)


def client_price(goods_sum, method, city):
    """Цена доставки для клиента: у каждого способа своя цена (Настройки → Доставка), бесплатно — от общего порога; Express всегда платно."""
    r = delivery.conf()["rules"]
    if method == "pickup":
        return 0
    if method == "express":
        return int(r["express_price"])
    free = free_all()
    return 0 if free and goods_sum >= free else int(r["sdd_price"] if method == "courier" else r["cdek_price"])


def rates():
    r, free = delivery.conf()["rules"], free_all()
    return {"courier": {"price": r["sdd_price"], "free": free}, "express": {"price": r["express_price"], "free": 0},
            "cdek": {"price": r["cdek_price"], "free": free}}


# ---------- СДЭК: город, сроки, пункты выдачи (с кэшем — СДЭК отвечает не мгновенно) ----------
CDEK_TIMEOUT = 6          # сек: СДЭК не ответил — корзина не ждёт (сайт ждёт ответа сервера до 20 с)
CDEK_PAUSE = 300          # после сбоя 5 минут не обращаемся к СДЭК — ответ сразу, без ожидания
_cdek_down = [0.0]


def _cdek():
    c = delivery.conf()["svc"]["cdek"]
    if not (c.get("client_id") and c.get("secret")):
        return None
    if time.time() - _cdek_down[0] < CDEK_PAUSE:
        raise RuntimeError("СДЭК недавно не ответил — пауза")
    cd = delivery.Cdek(c)
    try:
        tok = oh.cached("cdek_tok", 3000, lambda: cd.token(timeout=CDEK_TIMEOUT))
    except Exception:
        _cdek_down[0] = time.time()
        raise
    return cd, tok


def _cdek_get(fn):
    """Запрос к СДЭК: при сбое — пауза CDEK_PAUSE, чтобы следующие корзины не ждали таймаута."""
    try:
        return fn()
    except Exception:
        _cdek_down[0] = time.time()
        raise


def cdek_city_code(city):
    city = re.sub(r"\s+", " ", str(city or "")).strip()
    if not city:
        return None
    def find():
        x = _cdek()
        if not x:
            return None
        cd, tok = x
        r = oh.requests.get(cd.base + "/location/cities", params={"country_codes": "KZ", "city": city, "size": 1},
                            headers={"Authorization": "Bearer " + tok}, timeout=CDEK_TIMEOUT)
        r.raise_for_status()
        j = r.json() or []
        return j[0]["code"] if j else None
    return oh.cached("cdek_city:" + city.lower(), 86400, lambda: _cdek_get(find))


def cdek_eta(city):
    """{"pvz": (мин, макс дней), "door": (мин, макс)} — по самому дешёвому тарифу каждого вида."""
    code = cdek_city_code(city)
    if not code:
        return {}
    def calc():
        cd, tok = _cdek()
        src = cdek_city_code("Алматы")
        r = delivery.conf()["rules"]
        r_ = oh.requests.post(cd.base + "/calculator/tarifflist", headers={"Authorization": "Bearer " + tok}, timeout=CDEK_TIMEOUT, json={
            "from_location": {"code": src}, "to_location": {"code": code},
            "packages": [{"weight": max(300, r["weight"] * 2), "length": r["box_w"], "width": r["box_h"], "height": r["box_d"]}]})
        r_.raise_for_status()
        best = {}
        for t in r_.json().get("tariff_codes", []):
            kind = "door" if t.get("delivery_mode") in (1, 3) else "pvz" if t.get("delivery_mode") in (2, 4, 6, 7) else None
            if kind and t.get("delivery_sum") is not None and (kind not in best or t["delivery_sum"] < best[kind][0]):
                best[kind] = (t["delivery_sum"], t.get("period_min"), t.get("period_max"))
        return {k: (v[1], v[2]) for k, v in best.items()}
    return oh.cached("cdek_eta:" + str(code), 6 * 3600, lambda: _cdek_get(calc))


def cdek_points(city):
    code = cdek_city_code(city)
    if not code:
        return []
    def load():
        cd, tok = _cdek()
        r = oh.requests.get(cd.base + "/deliverypoints", params={"city_code": code, "country_code": "KZ"},
                            headers={"Authorization": "Bearer " + tok}, timeout=CDEK_TIMEOUT)
        r.raise_for_status()
        out = []
        for p in r.json() or []:
            if p.get("is_handout") is False:
                continue
            loc = p.get("location") or {}
            out.append({"code": p.get("code"), "name": p.get("name") or "", "address": loc.get("address") or loc.get("address_full") or "",
                        "type": "Постамат" if p.get("type") == "POSTAMAT" else "Пункт выдачи", "hours": p.get("work_time") or "",
                        "lat": loc.get("latitude"), "lon": loc.get("longitude")})
        out.sort(key=lambda x: x["address"])
        return out[:300]
    return oh.cached("cdek_pvz:" + str(code), 6 * 3600, lambda: _cdek_get(load))


def _days(p):
    if not p or p[0] is None:
        return ""
    a, b = p
    return f"{a} дн." if not b or a == b else f"{a}–{b} дн."


def options(city, goods_sum):
    c = delivery.conf()
    alm = is_almaty(city)
    eta, err = {}, ""
    if city and "cdek" in allowed(city):          # Алматы — без СДЭК, ничего не ждём
        try:
            eta = cdek_eta(city)
        except Exception as e:
            err = "Сроки СДЭК сейчас недоступны"
            print("Корзина: сроки СДЭК:", str(e)[:200], flush=True)
    slots = delivery.slots_ahead(days=4) if alm else []
    ff = free_all()
    rng = lambda p: [p[0], p[1] or p[0]] if p and p[0] is not None else None  # noqa: E731
    all_methods = {
        "courier": {"id": "courier", "name": "В течение дня", "price": client_price(goods_sum, "courier", city),
                    "note": "Яндекс, привезём за 4 часа в выбранное окно", "days": None},
        "pickup": {"id": "pickup", "name": "Самовывоз", "price": 0, "note": c["store"].get("wh_addr") or "Со склада в Алматы", "days": None},
        "express": {"id": "express", "name": "Express", "price": client_price(goods_sum, "express", city),
                    "note": "Яндекс Экспресс, за 1–2 часа", "days": None},
        "cdek": {"id": "cdek", "name": "Пункт выдачи СДЭК", "price": client_price(goods_sum, "cdek", city),
                 "note": "Пункты и постаматы СДЭК" + (f", {_days(eta.get('pvz'))}" if eta.get("pvz") else ""), "days": rng(eta.get("pvz"))},
    }
    methods = [all_methods[m] for m in allowed(city)]
    return {"almaty": alm, "methods": methods, "rates": rates(), "slots": slots, "freeFrom": ff, "doorExtra": door_extra(),
            "tiers": c["tiers"], "hours": c["store"].get("wh_hours") or "", "warn": err,
            "express": ({**delivery.express_state(), "hours": delivery.express_hours_text()} if alm else None)}


@bp.get("/delivery/options")
def options_route():
    try:
        s = max(0, int(float(request.args.get("sum", 0) or 0)))
    except ValueError:
        s = 0
    return jsonify(ok=True, **options(str(request.args.get("city", ""))[:80], s))


@bp.route("/delivery/quote", methods=["POST", "OPTIONS"])
def quote_route():
    """Сайт: настоящая цена доставки для выбранного способа, адреса, окна, пункта СДЭК и товаров корзины (dlv_quote.py)."""
    if request.method == "OPTIONS":
        return "", 204
    b = request.get_json(silent=True) or {}
    if oh.too_many("dlvq:" + (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0]), limit=240, window=600):
        return jsonify(ok=False, error="Слишком много запросов"), 429
    ship, city = str(b.get("ship", ""))[:20], str(b.get("city", ""))[:80]
    try:
        goods = max(0, int(float(b.get("sum") or 0)))
    except (TypeError, ValueError):
        goods = 0
    lines = [{"id": str(x.get("id", ""))[:40], "qty": max(1, min(999, int(x.get("qty") or 1)))}
             for x in (b.get("items") or [])[:100] if isinstance(x, dict)]
    slot = b.get("slot") if isinstance(b.get("slot"), dict) else None
    pvz = b.get("pvz") if isinstance(b.get("pvz"), dict) else None
    if ship not in allowed(city, pickup=True):
        return jsonify(ok=False, error="Способ недоступен"), 400
    import dlv_quote
    q = dlv_quote.quote(ship, city, goods, lines, str(b.get("address", ""))[:200], slot, pvz)
    return jsonify(ok=True, ship=ship, price=q["price"], real=q["real"])


@bp.get("/delivery/pvz")
def pvz_route():
    city = str(request.args.get("city", ""))[:80]
    try:
        pts = cdek_points(city)
    except Exception as e:
        print("Корзина: пункты СДЭК:", str(e)[:200], flush=True)
        return jsonify(ok=False, error="Список пунктов сейчас недоступен — впишите адрес пункта вручную", points=[])
    return jsonify(ok=True, points=pts)


def geo_city(lat, lon):
    """Координаты покупателя → название города по OpenStreetMap (для подсказки «Ваш город — …?» на сайте).
    Кэш по округлённым координатам (~1 км), чтобы не дёргать OSM на каждый заход."""
    key = f"geocity:{lat:.2f},{lon:.2f}"

    def find():
        r = oh.requests.get("https://nominatim.openstreetmap.org/reverse", timeout=8,
                            params={"lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "format": "json", "zoom": 10, "addressdetails": 1},
                            headers={"User-Agent": "amura.kz shop (admin@amura.kz)", "Accept-Language": "ru"})
        r.raise_for_status()
        a = (r.json() or {}).get("address") or {}
        if a.get("country_code") not in (None, "kz"):
            return ""
        name = a.get("city") or a.get("town") or a.get("village") or a.get("municipality") or ""
        return re.sub(r"^(город|г\.|посёлок|поселок|село|аул)\s+", "", str(name), flags=re.I).strip()

    return oh.cached(key, 86400 * 30, find)


@bp.get("/geo/city")
def geo_city_route():
    try:
        lat, lon = float(request.args.get("lat", "")), float(request.args.get("lon", ""))
    except ValueError:
        return jsonify(ok=False, city=""), 400
    if not (40 <= lat <= 56 and 46 <= lon <= 88):   # вне Казахстана — не спрашиваем OSM
        return jsonify(ok=True, city="")
    try:
        return jsonify(ok=True, city=geo_city(lat, lon))
    except Exception as e:
        print("Сайт: город по геопозиции:", str(e)[:200], flush=True)
        return jsonify(ok=False, city="")


@bp.route("/me/retail", methods=["POST", "OPTIONS"])
def me_retail():
    """Клиент вошёл на розничном сайте — метка «розница» в МойСклад (видна в панели → Клиенты)."""
    if request.method == "OPTIONS":
        return "", 204
    cid = oh.session_cid()
    if not cid:
        return jsonify(ok=False, error="Войдите заново"), 401
    try:
        oh.mark_retail(cid)
    except Exception as e:
        print("Розница: метка покупателя не поставлена:", str(e)[:200], flush=True)
        return jsonify(ok=False, error="Не получилось, попробуем позже"), 502
    return jsonify(ok=True)


# ---------- для order_core: розничный заказ ----------
def order_delivery(d, ship, city, goods_sum, panel=False, lines=None):
    """(цена, текст для описания, ошибка) для розничного заказа; цена считается здесь, не в браузере.
    panel=True — заказ оформляет менеджер в системе AMURA: самовывоз ему доступен.
    Цена — настоящая, по API служб (dlv_quote.py); сайт присылает показанную цену (dlvShown) — не совпала, заказ не принимаем."""
    price, text, err = _order_delivery(d, ship, city, goods_sum, panel, lines)
    shown = d.get("dlvShown")
    if not err and isinstance(shown, (int, float)) and not isinstance(shown, bool) and round(shown) != price:
        return price, text, f"Цена доставки обновилась: {oh.fmt(price)} ₸ — проверьте сумму"
    return price, text, err


def _real(ship, city, goods_sum, lines, address="", slot=None, pvz=None):
    import dlv_quote
    return dlv_quote.quote(ship, city, goods_sum, lines or [], address, slot, pvz)["price"]


PO_EXPRESS = "Express недоступен: в заказе есть товары под заказ"
PO_SLOT = "Выберите окно на завтра или позже: в заказе есть товары под заказ"


def _tomorrow():
    from datetime import datetime, timedelta
    return (datetime.now(oh.ALMATY) + timedelta(days=1)).strftime("%Y-%m-%d")


def _order_delivery(d, ship, city, goods_sum, panel, lines):
    """Позиции «под заказ» (у соседа, 02.12.2026): Express нельзя, курьер по Алматы и самовывоз — с завтра, СДЭК — срок +1 день."""
    po = any(l.get("sup_qty") for l in lines or [])
    if po and ship == "express":
        return 0, "", PO_EXPRESS
    price, text, err = _order_delivery0(d, ship, city, goods_sum, panel, lines, po)
    if po and not err:
        text += {"pickup": " — с завтра (товар под заказ)", "cdek": " — срок +1 день (товар под заказ)"}.get(ship, "")
        if ship == "courier" and not is_almaty(city):                  # курьер СДЭК до двери в другой город
            text += " — срок +1 день (товар под заказ)"
    return price, text, err


def _order_delivery0(d, ship, city, goods_sum, panel, lines, po=False):
    address = str(d.get("address", "")).strip()[:200]
    if ship not in allowed(city, pickup=panel):
        if ship == "express" and is_almaty(city):
            x = delivery.express_state()
            return 0, "", f"Express сейчас не принимаем{', откроется ' + x['next'] if x['next'] else ''}. Выберите доставку в течение дня"
        return 0, "", ("По Алматы — пункт выдачи СДЭК, курьер в течение дня или Express" if is_almaty(city)
                       else "В ваш город доставляем в пункт выдачи СДЭК")
    if ship == "pickup":
        return 0, "Самовывоз", None
    if ship == "cdek":
        pvz = d.get("pvz") or {}
        code = re.sub(r"[^\w-]", "", str(pvz.get("code", "")))[:20]
        where = str(pvz.get("address") or address).strip()[:200]
        if not where:
            return 0, "", "Выберите пункт выдачи СДЭК"
        return _real("cdek", city, goods_sum, lines, pvz=pvz), f"Пункт выдачи СДЭК — {where}" + (f" (код {code})" if code else ""), None
    if not address:
        return 0, "", "Укажите адрес доставки"
    if ship == "express":
        return _real("express", city, goods_sum, lines, address), f"Срочный курьер по Алматы (Яндекс Экспресс) — {address}", None
    if is_almaty(city):
        slot = d.get("slot") or {}
        when = ""
        if po and not (slot.get("date") and slot.get("from") and str(slot["date"]) >= _tomorrow()):
            return 0, "", PO_SLOT
        if slot.get("date") and slot.get("from"):
            ok = any(s["date"] == slot["date"] and s["from"] == slot.get("from") for s in delivery.slots_ahead(days=7))
            if not ok:
                return 0, "", "Этот интервал уже недоступен — выберите другой"
            when = f", {slot['date'][8:10]}.{slot['date'][5:7]} {slot.get('name', '')} {slot['from']}–{slot.get('to', '')}".rstrip()
        return _real("courier", city, goods_sum, lines, address, slot if when else None), f"Курьер по Алматы (Яндекс) — {address}{when}", None
    return client_price(goods_sum, "courier", city), f"Курьер СДЭК до двери — {address}", None
