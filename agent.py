"""Модуль «Рабочее место менеджера» (этап 1, 28.10.2026): сессия «AMURA — Менеджер WB/Ozon» работает с маркетплейсами через сервер
системы AMURA — ключи площадок остаются только на Render. Выключен по умолчанию.

API менеджера — /agent/api/*, доступ по заголовку Authorization: Bearer <MP_AGENT_TOKEN> (переменная на Render, отдельная от входа
владельца, действует только на эти маршруты). Проверка — hmac.compare_digest; не больше AGENT_RATE запросов в минуту; каждый вызов —
в журнал (кто, что, когда, ответ), журнал виден владельцу.
- Чтение: GET /agent/api/read/<магазин>/<что> — только методы из списка READ (сверены с документацией WB 28.10.2026 и Ozon Seller API),
  параметры — из разрешённых. /agent/api/calc — калькулятор прибыли. /agent/api/help — описание.
- Действия: менеджер ничего не делает сам — POST /agent/api/requests создаёт заявку. Заявка ждёт «Да» владельца в системе AMURA
  («Заказы → На согласование»), владельцу уходит сообщение в Telegram; после «Да» сервер выполняет действие своим ключом и сохраняет
  ответ площадки. Правила самостоятельности (настройки модуля, по умолчанию выключены): ответы на отзывы 4–5★, ответы на вопросы,
  ставки рекламы в кампаниях с дневным лимитом не выше X ₸. Деньги (пополнение бюджета) — всегда через «Да».
Этапы 2 (КИЗ) и 3 (Kaspi магазин) — не начинать без слова владельца."""
import hmac
import json
import os
import threading
import time
from datetime import datetime

from flask import Blueprint, abort, jsonify, request

import inbox
import marketplaces as mpk
import modules
import order_hook as oh

bp = Blueprint("agent", __name__)
AGENT_RATE = 60                                     # запросов в минуту
_hits, _hits_lock = [], threading.Lock()
_ready = [False]
SET = {"auto_reviews": "agent_auto_reviews", "auto_questions": "agent_auto_questions", "auto_bids": "agent_auto_bids",
       "auto_cards": "agent_auto_cards", "stop": "agent_auto_stop"}
# решение владельца 28.10.2026: отзывы 4–5★, вопросы и ставки в пределах дневного бюджета — без «Да» (включено по умолчанию);
# отзывы 1–3★, бюджет, запуск/остановка кампаний, цены, скидки, акции — всегда через «Да»; «Стоп» выключает всё автоматическое
DEFAULTS = {"auto_reviews": "1", "auto_questions": "1", "auto_bids": "1", "auto_cards": "1", "stop": "0"}   # карточки — слово владельца 29.10.2026


# ---------- база ----------
def db():
    d = inbox.db()
    if not _ready[0]:
        pk = "SERIAL PRIMARY KEY" if inbox.PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        d.run(f"CREATE TABLE IF NOT EXISTS agent_log (id {pk}, at DOUBLE PRECISION, ip TEXT, method TEXT, path TEXT, args TEXT, status INTEGER)")
        d.run(f"CREATE TABLE IF NOT EXISTS agent_req (id {pk}, at DOUBLE PRECISION, kind TEXT, shop TEXT, params TEXT, summary TEXT,"
              " comment TEXT, status TEXT, result TEXT, decided DOUBLE PRECISION, who TEXT)")
        d.run("CREATE TABLE IF NOT EXISTS agent_corridor (shop TEXT, ident TEXT, pid TEXT DEFAULT '', name TEXT DEFAULT '',"
              " base DOUBLE PRECISION DEFAULT 0, base_note TEXT DEFAULT '', lower DOUBLE PRECISION DEFAULT 0, upper DOUBLE PRECISION DEFAULT 0,"
              " price DOUBLE PRECISION DEFAULT 0, margin DOUBLE PRECISION DEFAULT 0, calc_at DOUBLE PRECISION DEFAULT 0, note TEXT DEFAULT '',"
              " complete INTEGER DEFAULT 0, last_change DOUBLE PRECISION DEFAULT 0, PRIMARY KEY (shop, ident))")
        d.run("CREATE TABLE IF NOT EXISTS agent_floor (shop TEXT, ident TEXT, name TEXT DEFAULT '', floor DOUBLE PRECISION DEFAULT 0,"
              " who TEXT DEFAULT '', at DOUBLE PRECISION DEFAULT 0, PRIMARY KEY (shop, ident))")
        d.c.commit()
        _ready[0] = True
    return d


def log(status, args=""):
    try:
        with db() as d:
            d.run("INSERT INTO agent_log (at, ip, method, path, args, status) VALUES (%s, %s, %s, %s, %s, %s)",
                  (time.time(), oh.client_ip() if request else "", request.method, request.path, str(args)[:500], status))
    except Exception as e:
        print("Журнал менеджера:", str(e)[:200], flush=True)


def setting(key, default=""):
    with inbox.db() as d:
        return inbox.get_setting(d, key, default)


def budget(key):
    """Дневной бюджет на рекламу магазина, ₸ (задаёт владелец). 0 — не задан: ставки только через «Да»."""
    v = setting(f"agent_bid_budget_{key}", "")
    return int(v) if v.isdigit() else 0


def rules():
    out = {k: setting(v, DEFAULTS[k]) == "1" for k, v in SET.items()}
    out["budgets"] = {c.key: budget(c.key) for c in mpk.channels() if isinstance(c, mpk.WB)}
    return out


# ---------- доступ ----------
def _guard():
    """Модуль выключен — 404; нет токена на Render или чужой токен — 401; чаще AGENT_RATE в минуту — 429."""
    if not modules.enabled("agent"):
        abort(404)
    want = os.environ.get("MP_AGENT_TOKEN", "").strip()
    got = request.headers.get("Authorization", "")
    got = got[7:].strip() if got.lower().startswith("bearer ") else ""
    if not want or not got or not hmac.compare_digest(got.encode(), want.encode()):
        log(401)
        return jsonify(ok=False, error="Нет доступа"), 401
    now = time.time()
    with _hits_lock:
        _hits[:] = [t for t in _hits if now - t < 60]
        if len(_hits) >= AGENT_RATE:
            log(429)
            return jsonify(ok=False, error=f"Не чаще {AGENT_RATE} запросов в минуту"), 429
        _hits.append(now)
    return None


@bp.before_request
def _before():
    if request.path.startswith("/agent/api/"):
        return _guard()


def shop(key, want=None):
    mpk.channels()
    ch = mpk.CHANNELS.get(key or "")
    if not ch or not ch.keys_set() or (want and not isinstance(ch, want)):
        return None
    return ch


# ---------- чтение: только методы из списка ----------
# имя → (площадка, метод, база WB / путь, разрешённые параметры, тело по умолчанию). WB — GET-параметры, Ozon — JSON-тело.
READ = {
    "wb": {
        "orders": ("GET", "statistics", "/api/v1/supplier/orders", ["dateFrom", "flag"], "заказы (Statistics API)"),
        "sales": ("GET", "statistics", "/api/v1/supplier/sales", ["dateFrom", "flag"], "продажи и возвраты (Statistics API)"),
        "fbs_new": ("GET", "marketplace", "/api/v3/orders/new", [], "новые сборочные задания FBS"),
        "warehouses": ("GET", "marketplace", "/api/v3/warehouses", [], "склады продавца"),
        "stocks": ("POST", "marketplace", "/api/v3/stocks/{warehouseId}", ["warehouseId", "chrtIds"], "остатки на складе FBS по chrtId"),
        "cards": ("POST", "content", "/content/v2/get/cards/list", ["settings"], "карточки (Content API)"),
        "subjects": ("GET", "content", "/content/v2/object/all", ["name", "limit", "offset", "parentID", "locale"], "предметы (поиск по названию)"),
        "brands": ("GET", "content", "/api/content/v1/brands", ["subjectId", "next"], "бренды предмета (по subjectId, пагинация next)"),
        "charcs": ("GET", "content", "/content/v2/object/charcs/{subjectId}", ["subjectId", "locale"], "характеристики предмета (справочник)"),
        "card_errors": ("POST", "content", "/content/v2/cards/error/list", ["cursor", "order"], "ошибки создания и правки карточек"),
        "cards_trash": ("POST", "content", "/content/v2/get/cards/trash", ["settings"], "карточки в корзине"),
        "prices": ("GET", "discounts-prices", "/api/v2/list/goods/filter", ["limit", "offset", "filterNmID"], "цены и скидки"),
        "feedbacks": ("GET", "feedbacks", "/api/v1/feedbacks", ["isAnswered", "nmId", "take", "skip", "order", "dateFrom", "dateTo"], "отзывы"),
        "questions": ("GET", "feedbacks", "/api/v1/questions", ["isAnswered", "nmId", "take", "skip", "order", "dateFrom", "dateTo"], "вопросы"),
        "unseen": ("GET", "feedbacks", "/api/v1/new-feedbacks-questions", [], "есть ли непросмотренные отзывы и вопросы"),
        "adverts_count": ("GET", "advert", "/adv/v1/promotion/count", [], "списки кампаний"),
        "adverts": ("GET", "advert", "/api/advert/v2/adverts", ["ids", "statuses", "payment_type"], "кампании: товары, ставки"),
        "advert_stats": ("GET", "advert", "/adv/v3/fullstats", ["ids", "beginDate", "endDate"], "статистика кампаний (≤31 дня)"),
        "advert_spend": ("GET", "advert", "/adv/v1/upd", ["from", "to"], "история затрат"),
        "advert_budgets": ("POST", "advert", "/api/advert/v2/budget", ["ids"], "остатки бюджетов кампаний"),
        "daily_limits": ("GET", "advert", "/api/advert/v0/daily-limits", ["advertIds"], "дневные лимиты кампаний"),
        "bid_recommendations": ("GET", "advert", "/api/advert/v0/bids/recommendations", ["nmId", "advertId"], "рекомендуемые ставки"),
        "balance": ("GET", "advert", "/adv/v1/balance", [], "баланс рекламного кабинета"),
        "search_report": ("POST", "seller-analytics", "/api/v2/search-report/report", ["*"], "поисковые запросы: основная страница"),
        "search_texts": ("POST", "seller-analytics", "/api/v2/search-report/product/search-texts", ["*"], "поисковые запросы по товару"),
        "search_orders": ("POST", "seller-analytics", "/api/v2/search-report/product/orders", ["*"], "заказы и позиции по запросам товара"),
        "funnel": ("POST", "seller-analytics", "/api/analytics/v3/sales-funnel/products", ["*"], "воронка карточек за период"),
        "realization": ("POST", "finance", "/api/finance/v1/sales-reports/detailed", ["dateFrom", "dateTo", "limit", "rrdId", "period", "fields"],
                        "детализация отчёта реализации"),
        "promotions": ("GET", "dp-calendar", "/api/v1/calendar/promotions", ["startDateTime", "endDateTime", "allPromo", "limit", "offset"], "акции"),
        "promotion_goods": ("GET", "dp-calendar", "/api/v1/calendar/promotions/nomenclatures", ["promotionID", "inAction", "limit", "offset"],
                            "товары для акции"),
    },
    "ozon": {
        "postings": ("POST", "", "/v4/posting/fbs/list", ["*"], "отправления FBS"),
        "stocks": ("POST", "", "/v4/product/info/stocks", ["*"], "остатки"),
        "products": ("POST", "", "/v3/product/list", ["*"], "список товаров"),
        "product_info": ("POST", "", "/v3/product/info/list", ["*"], "карточки товаров"),
        "product_attributes": ("POST", "", "/v4/product/info/attributes", ["*"], "характеристики карточек (filter {offer_id: [...]}, limit, last_id)"),
        "prices": ("POST", "", "/v5/product/info/prices", ["*"], "цены, комиссии"),
        "reviews": ("POST", "", "/v1/review/list", ["*"], "отзывы"),
        "questions": ("POST", "", "/v1/question/list", ["*"], "вопросы покупателей (filter {status: UNPROCESSED / PROCESSED / ALL}, last_id)"),
        "question_info": ("POST", "", "/v1/question/info", ["*"], "вопрос по question_id"),
        "question_answers": ("POST", "", "/v1/question/answer/list", ["*"], "ответы на вопрос (question_id, sku)"),
        "review_info": ("POST", "", "/v1/review/info", ["*"], "отзыв"),
        "review_comments": ("POST", "", "/v1/review/comment/list", ["*"], "комментарии к отзыву"),
        "analytics": ("POST", "", "/v1/analytics/data", ["*"], "аналитика (выручка, заказы)"),
        "queries": ("POST", "", "/v1/analytics/product-queries", ["*"], "поисковые запросы по товарам"),
        "transactions": ("POST", "", "/v3/finance/transaction/list", ["*"], "финансовые операции"),
        "transaction_totals": ("POST", "", "/v3/finance/transaction/totals", ["*"], "итоги начислений за период или по отправлению (date или posting_number)"),
        "cash_flow": ("POST", "", "/v1/finance/cash-flow-statement/list", ["*"], "периоды выплат: продажи, комиссии, услуги"),
        "realization": ("POST", "", "/v2/finance/realization", ["*"], "отчёт о реализации за месяц ({month, year})"),
        "realization_posting": ("POST", "", "/v1/finance/realization/posting", ["*"], "реализация по отправлениям за месяц ({month, year})"),
        "posting": ("POST", "", "/v3/posting/fbs/get", ["*"], "отправление FBS по posting_number, with.financial_data — начисления по нему"),
        "actions": ("GET", "", "/v1/actions", [], "акции"),
        "action_candidates": ("POST", "", "/v1/actions/candidates", ["*"], "товары, которые можно добавить в акцию"),
        "category_tree": ("POST", "", "/v1/description-category/tree", ["*"], "дерево категорий и типов товаров"),
        "category_attributes": ("POST", "", "/v1/description-category/attribute", ["*"], "характеристики категории и типа"),
        "attribute_values": ("POST", "", "/v1/description-category/attribute/values", ["*"], "справочник значений характеристики"),
        "attribute_search": ("POST", "", "/v1/description-category/attribute/values/search", ["*"], "поиск по справочнику значений"),
        "import_info": ("POST", "", "/v1/product/import/info", ["*"], "статус создания карточки (task_id)"),
        "pictures_info": ("POST", "", "/v2/product/pictures/info", ["*"], "статус загрузки картинок"),
        "seller_info": ("POST", "", "/v1/seller/info", ["*"], "кабинет продавца: название, юрлицо, рейтинги"),
        "certificates": ("POST", "", "/v1/product/certificate/list", ["*"], "сертификаты и декларации магазина (page, page_size, offer_id?)"),
        "certificate_types": ("GET", "", "/v1/product/certificate/types", [], "типы документов (type_code)"),
        "accordance_types": ("GET", "", "/v2/product/certificate/accordance-types/list", [], "типы соответствия (accordance_type_code)"),
    },
}


OZ_ALT = {"/v1/product/certificate/types": ("POST", "/v1/product/certificate/types"),
          "/v2/product/certificate/accordance-types/list": ("GET", "/v1/product/certificate/accordance-types/list")}


def read_get(ch, path):
    r = __import__("requests").get(ch.api() + path, timeout=30, headers={"Client-Id": ch.env("CLIENT_ID"), "Api-Key": ch.env("API_KEY")})
    j = mpk._json(r)
    if r.status_code >= 400:
        raise mpk.ApiError(r.status_code, str(j.get("message") or f"HTTP {r.status_code}")[:300])
    return j


def _wb_path(path, args):
    for k in ("warehouseId", "subjectId"):
        if "{" + k + "}" in path:
            path = path.replace("{" + k + "}", str(int(args.pop(k))))
    return path


def read(ch, name, args):
    kind = "wb" if isinstance(ch, mpk.WB) else "ozon"
    spec = READ[kind].get(name)
    if not spec:
        raise KeyError(name)
    method, base, path, allowed, _ = spec
    args = {k: v for k, v in args.items() if "*" in allowed or k in allowed}
    if kind == "wb":
        path = _wb_path(path, args)
        if method == "GET":
            return ch.req("GET", base, path, params=args)
        return ch.req("POST", base, path, json=args.get("_body", args))
    if method == "GET":
        r = __import__("requests").get(ch.api() + path, timeout=30, headers={"Client-Id": ch.env("CLIENT_ID"), "Api-Key": ch.env("API_KEY")})
        if r.status_code in (404, 405) and path in OZ_ALT:          # путь у Ozon менялся (v1 ↔ v2, GET ↔ POST) — пробуем другой
            alt = OZ_ALT[path]
            return ch.call(alt[1], {}) if alt[0] == "POST" else read_get(ch, alt[1])
        j = mpk._json(r)
        if r.status_code >= 400:
            raise mpk.ApiError(r.status_code, str(j.get("message") or f"HTTP {r.status_code}")[:300])
        return j
    return ch.call(path, args)


@bp.get("/agent/api/help")
def help_route():
    log(200)
    return jsonify(ok=True, shops=[{"id": c.key, "title": c.title, "type": "wb" if isinstance(c, mpk.WB) else "ozon", "keys": c.keys_set()}
                                   for c in mpk.channels()],
                   read={**{k: {n: {"params": v[3], "about": v[4]} for n, v in m.items()} for k, m in READ.items()},
                         "ms": {"products": {"params": ["codes", "folder", "offset", "photos"],
                                             "about": "товары МойСклад (и без остатка): описание, штрихкоды, себестоимость, вес, страна, "
                                                      "фото — публичные ссылки /pub/msimg/<код>/<n>.jpg"}}},
                   actions={k: {"params": v["params"], "about": v["about"]} for k, v in ACTIONS.items()},
                   rules=rules(), rate=f"{AGENT_RATE} запросов в минуту")


@bp.get("/agent/api/read/ms/products")
def ms_products_route():
    """Товары МойСклад для новых карточек (и без остатка): p={"codes": [...]} до 50 кодов или {"folder": "бренд", "offset": 0}
    — группа МС постранично по 50; "photos": false — без ссылок на фото (быстрее). Только чтение."""
    import ms_goods
    try:
        args = json.loads(request.args.get("p") or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        return jsonify(ok=False, error="p — JSON-объект параметров"), 400
    codes, folder = args.get("codes"), str(args.get("folder") or "").strip()
    if codes is not None and (not isinstance(codes, list) or not codes):
        return jsonify(ok=False, error="codes — список кодов"), 400
    if not codes and len(folder) < 2:
        return jsonify(ok=False, error="Нужны codes (список) или folder (часть названия группы МС)"), 400
    if codes and len(codes) > ms_goods.MAX_CODES:
        return jsonify(ok=False, error=f"Не больше {ms_goods.MAX_CODES} кодов за запрос"), 400
    try:
        items, missing, nxt = ms_goods.products(codes=codes, folder=folder, offset=args.get("offset") or 0,
                                                photos=args.get("photos", True) is not False)
    except Exception as e:
        log(502, f"ms/products: {str(e)[:150]}")
        return jsonify(ok=False, error=f"МойСклад: {str(e)[:300]}"), 502
    log(200, f"ms/products {len(items)}")
    return jsonify(ok=True, items=items, missing=missing, next=nxt,
                   units={"cost": "₸", "weight_kg": "кг", "volume_l": "л", "w_cm/h_cm/d_cm": "см (доп. поля МС)"})


@bp.get("/agent/api/read/<key>/<name>")
def read_route(key, name):
    ch = shop(key)
    if not ch:
        log(400, key)
        return jsonify(ok=False, error="Нет такого магазина с ключом"), 400
    try:
        args = json.loads(request.args.get("p") or "{}")
        if not isinstance(args, dict):
            raise ValueError
        # параметры можно передать и обычной строкой запроса (?isAnswered=false&take=50) — p важнее
        args = {**{k: v for k, v in request.args.items() if k != "p"}, **args}
    except ValueError:
        return jsonify(ok=False, error="p — JSON-объект параметров"), 400
    try:
        data = read(ch, name, dict(args))
    except KeyError:
        log(404, name)
        return jsonify(ok=False, error="Такого чтения нет — список в /agent/api/help"), 404
    except mpk.ApiError as e:
        log(502, f"{name}: {e.code}")
        return jsonify(ok=False, error=f"{ch.title}: {e.message}", code=e.code), 502
    log(200, f"{name} {json.dumps(args, ensure_ascii=False)[:300]}")
    return jsonify(ok=True, shop=ch.key, data=data)


@bp.get("/agent/api/calc")
def calc_route():
    import mp_calc
    q = request.args.get("q", "")
    items = mp_calc.search(q)
    if not items:
        log(404, q)
        return jsonify(ok=False, error="Товар не найден в МойСклад"), 404
    pid = items[0]["id"]
    st, prod = mp_calc.settings(), mp_calc.product(pid)
    chans = [mp_calc.channel_calc(ch, pid, prod, st) if ch.keys_set() else {"id": ch.key, "error": "нет ключа"} for ch in mpk.channels()]
    log(200, q)
    return jsonify(ok=True, product=prod, settings=st, channels=chans)


# ---------- действия: только через заявку ----------
def _wb_feedback(ch, p):
    return ch.req("POST", "feedbacks", "/api/v1/feedbacks/answer", json={"id": str(p["id"]), "text": p["text"]})


def _wb_question(ch, p):
    return ch.req("PATCH", "feedbacks", "/api/v1/questions", json={"id": str(p["id"]), "answer": {"text": p["text"]}, "state": "wbRu"})


def _wb_price(ch, p):
    row = {"nmID": int(p["nmID"])}
    for k in ("price", "discount"):
        if p.get(k) is not None:
            row[k] = int(p[k])
    return ch.req("POST", "discounts-prices", "/api/v2/upload/task", json={"data": [row]})


def _wb_get_card(ch, nm):
    cards = ch.req("POST", "content", "/content/v2/get/cards/list",
                   json={"settings": {"cursor": {"limit": 10}, "filter": {"textSearch": str(nm), "withPhoto": -1}}}).get("cards") or []
    c = next((x for x in cards if int(x.get("nmID") or 0) == nm), None)
    cursor = {"limit": 100}
    for _ in range(0 if c else 10):                 # свежая карточка ещё не в поиске WB (textSearch) — листаем список, новые первыми
        j = ch.req("POST", "content", "/content/v2/get/cards/list",
                   json={"settings": {"sort": {"ascending": False}, "cursor": cursor, "filter": {"withPhoto": -1}}})
        page = j.get("cards") or []
        c = next((x for x in page if int(x.get("nmID") or 0) == nm), None)
        cur = j.get("cursor") or {}
        if c or len(page) < 100 or not cur.get("nmID"):
            break
        cursor = {"limit": 100, "updatedAt": cur.get("updatedAt"), "nmID": cur.get("nmID")}
    if not c:
        raise mpk.ApiError(404, "карточка не найдена в нашем кабинете")
    return c


DOC_FIELDS = ("id", "type", "number", "productNumber", "tradeName", "applicant", "startDate", "endDate", "isEndless")


def wb_docs(d, keep_id=True):
    """documents карточки для /content/v2/cards/update — только поля схемы (ответ cards/list содержит и служебные).
    WB перезаписывает documents целиком, поэтому неизменённые документы передаём тоже — с id."""
    d = d if isinstance(d, dict) else {"items": d or []}
    items = [{k: x[k] for k in DOC_FIELDS if k in x and (keep_id or k != "id")} for x in d.get("items") or [] if isinstance(x, dict)]
    return {"excludeDocuments": bool(d.get("excludeDocuments")), "items": items}


def _wb_body(c):
    """Тело /content/v2/cards/update из карточки: метод перезаписывает карточку, поэтому передаём всё, что в ней есть;
    характеристики — как {id, value}. Фото, видео и ярлыки этим методом не меняются (документация WB)."""
    body = {k: c[k] for k in ("nmID", "vendorCode", "brand", "title", "description", "dimensions", "sizes", "gtin", "kizMarked") if k in c}
    if c.get("documents"):
        body["documents"] = wb_docs(c["documents"])
    body["characteristics"] = [{"id": x["id"], "value": x.get("value")} for x in c.get("characteristics") or [] if x.get("id")]
    return body


def _wb_card_text(ch, p):
    """Текст карточки: берём карточку целиком и меняем только title / description."""
    body = _wb_body(_wb_get_card(ch, int(p["nmID"])))
    for k in ("title", "description"):
        if p.get(k):
            body[k] = p[k]
    return ch.req("POST", "content", "/content/v2/cards/update", json=[body])


CARD_FIELDS = ("characteristics", "dimensions", "title", "description", "documents", "brand")


def _wb_charcs(ch, subject):
    j = ch.req("GET", "content", f"/content/v2/object/charcs/{int(subject)}", params={"locale": "ru"})
    return {int(x["charcID"]): x for x in j.get("data") or [] if x.get("charcID")}


def check_chars(chars, ref):
    """Значения характеристик по справочнику предмета: charcType 1 — список строк (не больше maxCount), 4 — одно число,
    0 — не используется. → список {id, value} или ValueError."""
    out = []
    for x in chars:
        cid = int(x.get("id"))
        r = ref.get(cid)
        if not r:
            raise ValueError(f"характеристики {cid} нет в справочнике предмета")
        t, v = int(r.get("charcType") or 0), x.get("value")
        if t == 0:
            raise ValueError(f"«{r.get('name')}» не используется в этом предмете")
        if t == 4:
            v = v[0] if isinstance(v, list) and len(v) == 1 else v
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"«{r.get('name')}» — одно число" + (f" ({r['unitName']})" if r.get("unitName") else ""))
            v = int(v) if v == int(v) else v
        else:
            v = [str(i).strip() for i in (v if isinstance(v, list) else [v]) if str(i).strip()]
            if not v:
                raise ValueError(f"«{r.get('name')}» — пустое значение")
            if int(r.get("maxCount") or 0) and len(v) > int(r["maxCount"]):
                raise ValueError(f"«{r.get('name')}» — не больше {r['maxCount']} значений")
        out.append({"id": cid, "value": v})
    return out


def _wb_card_update(ch, p):
    """Характеристики (по справочнику предмета), габариты, название, описание. Прежние значения тронутых полей — в ответ
    (поле before) для кнопки «Вернуть как было». p["_restore"] — откат: характеристики заменяются целиком прежним списком."""
    c = _wb_get_card(ch, int(p["nmID"]))
    body, before = _wb_body(c), {}
    if p.get("characteristics") is not None:
        before["characteristics"] = body["characteristics"]
        if p.get("_restore"):
            body["characteristics"] = p["characteristics"]
        else:
            new = check_chars(p["characteristics"], _wb_charcs(ch, c.get("subjectID")))
            ids = {x["id"] for x in new}
            body["characteristics"] = [x for x in body["characteristics"] if x["id"] not in ids] + new
    if p.get("dimensions"):
        before["dimensions"] = body.get("dimensions") or {}
        body["dimensions"] = {**(body.get("dimensions") or {}), **p["dimensions"]}
    for k in ("title", "description", "brand"):
        if p.get(k):
            before[k] = body.get(k, "")
            body[k] = p[k]
    if p.get("documents"):                      # заменяют все документы карточки; откат — прежние, без id (WB мог их удалить)
        before["documents"] = body.get("documents") or {"excludeDocuments": False, "items": []}
        body["documents"] = wb_docs(p["documents"], keep_id=not p.get("_restore"))
    res = _wb_ok(ch.req("POST", "content", "/content/v2/cards/update", json=[body]))
    return {"before": before, "nmID": int(p["nmID"]), "response": res}


def _wb_trash(ch, p):
    """В корзину WB (не удаление: из корзины можно вернуть; WB сам удаляет через 30 дней, если нет остатков). p["_recover"] — вернуть."""
    nms = [int(x) for x in p["nmIDs"]]
    path = "/content/v2/cards/recover" if p.get("_recover") else "/content/v2/cards/delete/trash"
    return {"nmIDs": nms, "response": ch.req("POST", "content", path, json={"nmIDs": nms})}


def _wb_merge(ch, p):
    """Склейка карточек WB (/content/v2/cards/moveNm): targetIMT — объединить nmIDs в эту склейку; без него — разъединить."""
    body = {"nmIDs": [int(x) for x in p["nmIDs"]]}
    if p.get("targetIMT"):
        body = {"targetIMT": int(p["targetIMT"]), **body}
    res = ch.req("POST", "content", "/content/v2/cards/moveNm", json=body)
    _wb_ok(res)
    return {"request": body, "response": res}


WB_NEW = ("subjectID", "vendorCode", "title", "description", "brand", "dimensions", "characteristics", "sizes", "photos")
PHOTO_TRIES, PHOTO_WAIT = 4, 5                       # новая карточка появляется в списке не сразу — ждём до ~20 с


def _wb_ok(res):
    """Контент WB отвечает 200 и при ошибке — тогда error: true и текст."""
    if isinstance(res, dict) and res.get("error"):
        raise mpk.ApiError(200, "WB: " + (str(res.get("errorText") or "") + " " + json.dumps(res.get("additionalErrors") or "", ensure_ascii=False)).strip()[:400])
    return res


def _wb_find_vendor(ch, vendor):
    cards = ch.req("POST", "content", "/content/v2/get/cards/list",
                   json={"settings": {"cursor": {"limit": 10}, "filter": {"textSearch": vendor, "withPhoto": -1}}}).get("cards") or []
    return next((c for c in cards if str(c.get("vendorCode")) == vendor), None)


def _wb_card_create(ch, p):
    """Новая карточка WB: POST /content/v2/cards/upload без цены (цена — отдельно, wb_price через «Да»).
    Фото — /content/v3/media/save, когда карточка появится в списке (nmID); не появилась за ~20 с — фото отдельной заявкой wb_card_media."""
    c = {k: p[k] for k in ("vendorCode", "title", "description", "brand") if p.get(k)}
    if p.get("dimensions"):
        c["dimensions"] = p["dimensions"]
    if p.get("characteristics"):
        c["characteristics"] = check_chars(p["characteristics"], _wb_charcs(ch, p["subjectID"]))
    c["sizes"] = p["sizes"]
    res = _wb_ok(ch.req("POST", "content", "/content/v2/cards/upload", json=[{"subjectID": int(p["subjectID"]), "variants": [c]}]))
    out = {"vendorCode": p["vendorCode"], "response": res, "nmID": None}
    for i in range(PHOTO_TRIES if p.get("photos") else 0):
        time.sleep(PHOTO_WAIT)
        card = _wb_find_vendor(ch, p["vendorCode"])
        if card:
            out["nmID"] = card.get("nmID")
            out["photos"] = _wb_ok(ch.req("POST", "content", "/content/v3/media/save", json={"nmId": int(card["nmID"]), "data": p["photos"]}))
            break
    else:
        if p.get("photos"):
            out["photos"] = "карточка ещё не появилась в списке WB — фото пришлите заявкой wb_card_media, когда будет nmID (чтение cards или card_errors)"
    return out


def _wb_media(ch, p):
    """Фото карточки WB по ссылкам (/content/v3/media/save). Метод заменяет все фото — прежние ссылки сохраняем для отката."""
    before = [x.get("big") for x in _wb_get_card(ch, int(p["nmID"])).get("photos") or [] if x.get("big")]
    res = _wb_ok(ch.req("POST", "content", "/content/v3/media/save", json={"nmId": int(p["nmID"]), "data": p["photos"]}))
    return {"nmID": int(p["nmID"]), "before": before, "response": res}


def ean_ok(s):
    """EAN-8 / EAN-13 / UPC-A (12) с верной контрольной цифрой."""
    s = str(s).strip()
    if not s.isdigit() or len(s) not in (8, 12, 13):
        return False
    d = [int(x) for x in s]
    body = d[:-1][::-1]
    return (10 - sum(x * (3 if i % 2 == 0 else 1) for i, x in enumerate(body)) % 10) % 10 == d[-1]


def add_sku(sizes, chrt, ean):
    """Новый список размеров карточки: EAN дописан к skus размера chrt. Баркоды не удаляются никогда — проверяем."""
    out = []
    for s in sizes:
        s = dict(s, skus=list(s.get("skus") or []))
        if str(s.get("chrtID")) == str(chrt) and ean not in s["skus"]:
            s["skus"].append(ean)
        out.append(s)
    if len(out) != len(sizes) or any(not set(map(str, a.get("skus") or [])) <= set(map(str, b["skus"])) for a, b in zip(sizes, out)):
        raise ValueError("штрихкоды карточки удалять нельзя")
    return out


def barcode_rows(ch, items):
    """Таблица для владельца: nmID — название WB — EAN — товар МойСклад (код, название). Проверяем, что EAN нет на других карточках."""
    prods = ch.products()
    try:
        bar = {str(i.get("barcode")): i for i in oh.panel_catalog().values() if i.get("barcode")}
    except Exception:
        bar = {}
    rows = []
    for it in items:
        sizes = {r: x for r, x in prods.items() if str(x.get("nm")) == str(it["nmID"])}
        if not sizes:
            raise ValueError(f"карточки {it['nmID']} нет в кабинете {ch.title}")
        if it.get("chrtID"):
            if str(it["chrtID"]) not in sizes:
                raise ValueError(f"у карточки {it['nmID']} нет размера {it['chrtID']}")
        elif len(sizes) > 1:
            raise ValueError(f"у карточки {it['nmID']} несколько размеров — укажите chrtID")
        else:
            it["chrtID"] = int(next(iter(sizes)))
        if it["ean"] in sizes[str(it["chrtID"])]["barcodes"]:
            raise ValueError(f"EAN {it['ean']} уже есть у карточки {it['nmID']}")
        other = next((x for r, x in prods.items() if it["ean"] in x["barcodes"]), None)
        if other:
            raise ValueError(f"EAN {it['ean']} уже стоит на другой карточке WB — {other.get('nm')} «{other['name'][:60]}»")
        ms = bar.get(it["ean"]) or {}
        rows.append({"nmID": it["nmID"], "chrtID": it["chrtID"], "wb": sizes[str(it["chrtID"])]["name"], "ean": it["ean"],
                     "msCode": ms.get("code") or "", "msName": ms.get("name") or "нет в МойСклад"})
    return rows


def _wb_barcodes(ch, p):
    """Заводской EAN в sizes[].skus существующих карточек WB (/content/v2/cards/update; WB разрешает только добавлять баркоды).
    Пакетом, одним запросом. После — сброс кэша пар «маркетплейс ↔ МойСклад», чтобы остатки пошли сразу."""
    bodies, added = [], []
    for it in p["items"]:
        body = _wb_body(_wb_get_card(ch, int(it["nmID"])))
        body["sizes"] = add_sku(body.get("sizes") or [], it["chrtID"], str(it["ean"]))
        bodies.append(body)
        added.append({"nmID": int(it["nmID"]), "ean": str(it["ean"])})
    res = _wb_ok(ch.req("POST", "content", "/content/v2/cards/update", json=bodies))
    for k in [k for k in oh._cache if k.startswith("mp_map_wb")]:
        oh._cache.pop(k, None)
    return {"added": added, "response": res}


def _noshow(ch, p):
    """«Не выставлять» товар в магазине: остаток уходит 0 со следующей сверкой. Только «Да»."""
    hide = p.get("hide", True) is not False
    mpk.set_noshow(ch, p["id"], hide, "менеджер, «Да» владельца")
    return {"id": p["id"], "hide": hide}


def _wb_bid(ch, p):
    return ch.req("PATCH", "advert", "/api/advert/v1/bids", json={"bids": [{"advert_id": int(p["advert_id"]), "nm_bids": [
        {"nm_id": int(p["nm_id"]), "bid_kopecks": int(round(float(p["bid"]) * 100)), "placement": p.get("placement", "combined")}]}]})


def _wb_campaign(ch, p):
    act = p["action"]
    return ch.req("GET", "advert", f"/adv/v0/{act}", params={"id": int(p["advert_id"])})


def _wb_deposit(ch, p):
    return ch.req("POST", "advert", "/adv/v1/budget/deposit", params={"id": int(p["advert_id"])},
                  json={"sum": int(p["sum"]), "type": int(p.get("source", 1)), "return": True})


def _wb_promo(ch, p):
    check_floor("wb_promotion", ch, p)
    return ch.req("POST", "dp-calendar", "/api/v1/calendar/promotions/upload",
                  json={"data": {"promotionID": int(p["promotionID"]), "uploadNow": True, "nomenclatures": [int(x) for x in p["nmIDs"]]}})


OZ_ITEM = ("offer_id", "name", "description_category_id", "type_id", "price", "old_price", "currency_code", "vat", "barcode",
           "depth", "width", "height", "dimension_unit", "weight", "weight_unit", "images", "primary_image", "attributes", "complex_attributes")


def oz_currency(ch):
    """Валюта кабинета Ozon (цены всех товаров в одной валюте договора): currency_code из /v5/product/info/prices; кэш 6 ч.
    Товаров ещё нет — OZON_CURRENCY[_N] на Render; не знаем — None."""
    def load():
        r = ch.call("/v5/product/info/prices", {"filter": {"visibility": "ALL"}, "cursor": "", "limit": 1})
        it = (r.get("items") or ch.res(r).get("items") or [{}])[0]
        return str((it.get("price") or {}).get("currency_code") or "")
    try:
        cur = oh.cached(f"oz_cur:{ch.key}", 6 * 3600, load)
    except mpk.ApiError:
        cur = ""
    return (cur or ch.env("CURRENCY") or "").upper() or None


MONEY = ("price", "old_price", "min_price")
OZ_AUTO = ("auto_action_enabled", "auto_add_to_ozon_actions_list_enabled")          # ENABLED / DISABLED / UNKNOWN


def oz_money(ch, p):
    """Цена заявки Ozon — в ₸ (как во всей системе), если не указан currency_code. → (цены для Ozon {price, old_price?},
    валюта, пояснение). Кабинет не в тенге — пересчёт по курсу покупки МиГ (запасной — НБ РК), как в калькуляторе."""
    import mp_calc
    if p.get("currency_code"):
        cur = str(p["currency_code"]).upper()
        return {k: float(p[k]) for k in MONEY if p.get(k) is not None}, cur, f"цена в {cur} — как прислал менеджер"
    cur = oz_currency(ch)
    if not cur:
        raise ValueError("не знаю валюту кабинета Ozon — укажите currency_code или OZON_CURRENCY на Render")
    if cur in ("KZT", "398"):
        return {k: float(p[k]) for k in MONEY if p.get(k) is not None}, "KZT", ""
    rate, note = mp_calc.to_kzt(1, cur)
    if not rate:
        raise ValueError(f"нет курса {cur} — цену не пересчитать")
    out = {k: round(float(p[k]) / rate) for k in MONEY if p.get(k) is not None}
    return out, cur, ", ".join(f"{p[k]} ₸ → {out[k]} {cur}" for k in out) + f" ({note})"


AUTO_OZ_CREATE = {"ozon", "ozon2"}    # новые карточки — сразу по правилу «Карточки» с проверкой минимума маржи 15 %: Ozon KZ / Cosmo
                                      # (02.11.2026) и основной Ozon «AMURA» (ИП AMURA, KZT — решение владельца 05.11.2026)


def oz_new_floor(ch, p):
    """Безубыточность новой карточки Ozon, ₸ — по калькулятору, консервативно: себестоимость из МойСклад (товар — по артикулу
    или штрихкоду) и самые высокие ставки Ozon среди товаров этого магазина (своих ставок у новой карточки ещё нет),
    налог и ДРР — из настроек калькулятора. → (безубыточность, пояснение); не посчитать — ValueError с причиной."""
    import mp_calc
    keys = {str(p.get(k) or "").strip().lower() for k in ("offer_id", "barcode")} - {""}
    pid = next((i["id"] for i in oh.panel_catalog().values()
                if keys & {str(i.get(k) or "").strip().lower() for k in ("code", "article", "barcode")}), None)
    if not pid and str(p.get("offer_id") or "").strip():        # товара нет в каталоге с остатком — ищем во всём МойСклад
        pid = mpk.ms_by_codes([p["offer_id"]]).get(str(p["offer_id"]).strip().lower())
    if not pid and str(p.get("barcode") or "").strip():
        pid = mpk.ms_by_barcode(p["barcode"])
    if not pid:
        raise ValueError("товара с таким артикулом или штрихкодом нет в МойСклад — себестоимость неизвестна")
    cost = mp_calc.product(pid).get("cost")
    if cost is None:
        raise ValueError("в МойСклад нет закупочной цены товара")
    r = ch.call("/v5/product/info/prices", {"filter": {"visibility": "ALL"}, "cursor": "", "limit": 1000})
    items = r.get("items") or ch.res(r).get("items") or []
    if not items:
        raise ValueError("в магазине ещё нет товаров — ставок Ozon для расчёта нет")
    num = lambda v: float(v or 0)
    cur = str(((items[0].get("price") or {}).get("currency_code")) or "KZT")
    pct = max(num((i.get("commissions") or {}).get("sales_percent_fbs")) for i in items)
    fixed = max(num((i.get("commissions") or {}).get("fbs_direct_flow_trans_max_amount")) + num((i.get("commissions") or {}).get("fbs_deliv_to_customer_amount"))
                + num((i.get("commissions") or {}).get("fbs_first_mile_max_amount")) + num(i.get("acquiring")) for i in items)
    fixed_kzt = mp_calc.to_kzt(fixed, cur)[0]
    if fixed_kzt is None:
        raise ValueError(f"нет курса {cur}")
    st = mp_calc.settings()
    fixed_kzt += float(st.get("pack") or 0)                 # упаковка, ₸ за единицу
    total_pct = pct + (st.get("tax") or 0) + (st.get("cash") or 0) + (st.get("ads") or 0)
    if total_pct >= 100:
        raise ValueError("ставки и налог больше 100 % цены")
    zero = (cost + fixed_kzt) / (1 - total_pct / 100)
    if total_pct + mp_calc.MIN_MARGIN >= 100:
        raise ValueError("ставки, налог и маржа больше 100 % цены")
    zero = (cost + fixed_kzt) / (1 - (total_pct + mp_calc.MIN_MARGIN) / 100)   # не безубыточность, а минимум для маржи 15 %
    return round(zero), (f"себестоимость {round(cost)} ₸, комиссия до {pct:g} %, налог {st.get('tax') or 0:g} %, снятие {st.get('cash') or 0:g} %, ДРР {st.get('ads') or 0:g} %, "
                         f"логистика и эквайринг до {round(fixed_kzt)} ₸ (самые высокие ставки магазина)")


def _oz_card_create(ch, p):
    """Новая карточка Ozon: POST /v3/product/import (Ozon требует цену в том же запросе — поэтому всегда через «Да»).
    Ответ — task_id; статус и ошибки модерации — чтение import_info."""
    item = {k: p[k] for k in OZ_ITEM if p.get(k) not in (None, "", [])}
    money, cur, note = oz_money(ch, p)
    item.update({k: f"{v:g}" for k, v in money.items()}, currency_code=cur)
    item.setdefault("dimension_unit", "mm")
    item.setdefault("weight_unit", "g")
    item.setdefault("vat", "0")
    r = ch.call("/v3/product/import", {"items": [item]})
    return {"task_id": (ch.res(r) or {}).get("task_id"), "offer_id": item["offer_id"], "price_kzt": p["price"] if not p.get("currency_code") else None,
            "price": money["price"], "currency": cur, "note": note, "response": r}


def _oz_pictures(ch, p):
    body = {"product_id": int(p["product_id"]), "images": p["images"]}
    for k in ("color_image", "images360"):
        if p.get(k):
            body[k] = p[k]
    try:
        return ch.call("/v1/product/pictures/import", body)
    except mpk.ApiError as e:
        if "obsolete" not in (e.message or "").lower() and e.code != 404:
            raise
    try:                                   # Ozon выключил v1 («obsolete method cannot be used», 06.11.2026) — пробуем v2
        return ch.call("/v2/product/pictures/import", body)
    except mpk.ApiError as e:
        raise mpk.ApiError(e.code, f"Ozon выключил загрузку картинок v1, v2 не принял ({e.message[:150]}) — "
                                   "обновите фото повторной ozon_card_create с images") from None


def oz_attrs(ch, offer):
    """Характеристики товара Ozon: /v4/product/info/attributes → {(id, complex_id): {id, complex_id, values}}."""
    r = ch.call("/v4/product/info/attributes", {"filter": {"offer_id": [str(offer)], "visibility": "ALL"}, "limit": 1})
    it = next((x for x in (r.get("result") or ch.res(r).get("result") or []) if str(x.get("offer_id")) == str(offer)), None)
    if not it:
        raise mpk.ApiError(404, f"товара {offer} нет в кабинете Ozon")
    return {(int(a["id"]), int(a.get("complex_id") or 0)): {"id": int(a["id"]), "complex_id": int(a.get("complex_id") or 0),
            "values": [{k: v for k, v in x.items() if k in ("dictionary_value_id", "value")} for x in a.get("values") or []]}
            for a in it.get("attributes") or []}


def _oz_card_update(ch, p):
    """Характеристики карточки Ozon (/v1/product/attributes/update), например rich-контент (11254). Прежние значения тронутых
    характеристик — в before для «Вернуть как было»; характеристики, которых не было, при откате очищаются (values: [])."""
    cur = oz_attrs(ch, p["offer_id"])
    new = [{"id": int(a["id"]), "complex_id": int(a.get("complex_id") or 0), "values": a["values"]} for a in p["attributes"]]
    before = [cur.get((a["id"], a["complex_id"])) or {"id": a["id"], "complex_id": a["complex_id"], "values": []} for a in new]
    r = ch.call("/v1/product/attributes/update", {"items": [{"offer_id": str(p["offer_id"]), "attributes": new}]})
    return {"offer_id": str(p["offer_id"]), "before": {"attributes": before}, "task_id": r.get("task_id") or ch.res(r).get("task_id"), "response": r}


CERT_MAX = 20 * 1024 * 1024
CERT_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}


def _cert_no(x):
    return "".join(str(x or "").upper().split()).replace("№", "N")


def oz_certs(ch):
    """Все сертификаты и декларации магазина Ozon (/v1/product/certificate/list, по страницам)."""
    out = []
    for page in range(1, 51):
        r = ch.call("/v1/product/certificate/list", {"page": page, "page_size": 1000})
        res = r.get("result") if isinstance(r.get("result"), dict) else r
        part = res.get("certificates") or []
        out += part
        if page >= int(res.get("page_count") or 1) or not part:
            break
    return out


def _iso_day(v):
    v = str(v or "").strip()
    if len(v) == 10 and v[2] == "." and v[5] == ".":                  # 03.04.2025 → 2025-04-03
        v = f"{v[6:]}-{v[3:5]}-{v[:2]}"
    return v + "T00:00:00Z" if len(v) == 10 else v


def _cert_file(url):
    import requests
    from urllib.parse import urlparse
    if not str(url or "").startswith("https://"):
        raise ValueError("file_url — публичная ссылка https:// на PDF или фото декларации")
    ext = "." + urlparse(url).path.rsplit(".", 1)[-1].lower() if "." in urlparse(url).path.rsplit("/", 1)[-1] else ""
    r = requests.get(url, timeout=60, stream=True, headers={"User-Agent": "amura-agent/1.0"})
    r.raise_for_status()
    data = r.raw.read(CERT_MAX + 1, decode_content=True)
    if len(data) > CERT_MAX:
        raise ValueError("файл декларации больше 20 МБ")
    mime = CERT_TYPES.get(ext) or ("application/pdf" if data[:4] == b"%PDF" else "image/png" if data[:4] == b"\x89PNG"
                                   else "image/jpeg" if data[:2] == b"\xff\xd8" else "")
    if not mime:
        raise ValueError("файл декларации — PDF, JPG или PNG")
    name = "declaration" + {v: k for k, v in CERT_TYPES.items()}[mime].replace(".jpeg", ".jpg")
    return name, data, mime


def _oz_cert(ch, p):
    """Декларация/сертификат Ozon: есть с тем же номером — берём её, нет — создаём (/v1/product/certificate/create, multipart
    с файлом); затем привязываем к товарам по offer_id (/v1/product/certificate/bind). Повтор не создаёт вторую."""
    import requests
    num = _cert_no(p["number"])
    have = next((c for c in oz_certs(ch) if _cert_no(c.get("certificate_number") or c.get("number")) == num), None)
    created = False
    if have:
        cid = have.get("certificate_id") or have.get("id")
    else:
        if not p.get("file_url"):
            raise ValueError("Ozon создаёт декларацию только с файлом: пришлите file_url (PDF декларации или выписка из реестра ФСА)")
        fname, data, mime = _cert_file(p["file_url"])
        form = {"name": p["name"], "number": p["number"], "type_code": p["type_code"], "issue_date": _iso_day(p["issue_date"]),
                "expire_date": _iso_day(p["expire_date"])}
        if p.get("accordance_type_code"):
            form["accordance_type_code"] = p["accordance_type_code"]
        r = requests.post(ch.api() + "/v1/product/certificate/create", data=form, files={"files": (fname, data, mime)}, timeout=120,
                          headers={"Client-Id": ch.env("CLIENT_ID"), "Api-Key": ch.env("API_KEY")})
        j = mpk._json(r)
        if r.status_code >= 400:
            raise mpk.ApiError(r.status_code, str(j.get("message") or f"HTTP {r.status_code}")[:300])
        res = j.get("result")
        cid = j.get("id") or (res.get("id") if isinstance(res, dict) else res)
        if not cid:
            raise mpk.ApiError(502, "Ozon не вернул id созданной декларации: " + str(j)[:200])
        created = True
    offers = [str(x) for x in p.get("offer_ids") or []]
    out = {"certificate_id": cid, "number": p["number"], "created": created}
    if offers:
        info = ch.call("/v3/product/info/list", {"offer_id": offers})
        items = info.get("items") or ch.res(info).get("items") or []
        pids = {str(i.get("offer_id")): int(i["id"]) for i in items if i.get("id")}
        out["not_found"] = [o for o in offers if o not in pids]
        if pids:
            out["bind"] = ch.call("/v1/product/certificate/bind", {"certificate_id": int(cid), "product_id": list(pids.values())})
            out["bound"] = sorted(pids)
    return out


def _oz_review(ch, p):
    return ch.call("/v1/review/comment/create", {"review_id": str(p["id"]), "text": p["text"], "mark_review_as_processed": True})


def _oz_question(ch, p):
    """Ответ на вопрос покупателя Ozon (/v1/question/answer/create): Ozon требует question_id, sku товара и текст."""
    return ch.call("/v1/question/answer/create", {"question_id": str(p["id"]), "sku": int(p["sku"]), "text": p["text"]})


def _oz_price(ch, p):
    """Цена Ozon: в заявке — ₸ (или в currency_code), Ozon получает цену в валюте кабинета."""
    money, cur, note = oz_money(ch, p)
    row = {"offer_id": str(p["offer_id"]), "currency_code": cur, **{k: f"{v:g}" for k, v in money.items()},
           **{k: p[k] for k in OZ_AUTO if p.get(k)}}
    if "min_price" in money:                    # Ozon учитывает минимальную цену в автоакциях, только если включить
        row["min_price_for_auto_actions_enabled"] = True
    r = ch.call("/v1/product/import/prices", {"prices": [row]})
    return {"price_kzt": p.get("price") if not p.get("currency_code") else None, "price": money.get("price"), "min_price": money.get("min_price"),
            "currency": cur, "note": note, "response": r}


# ---------- «Мин. цена в акциях»: пол цены товара в ₸ (слово владельца 30.10.2026) ----------
def floor_of(key, ident):
    with db() as d:
        r = d.run("SELECT floor FROM agent_floor WHERE shop=%s AND ident=%s", (key, str(ident)), one=True)
    return float(r[0]) if r and r[0] else 0.0


def floor_set(ch, ident, value, who):
    """Пол цены товара в магазине, ₸; 0 — снять. ident: WB — nmID, Ozon — offer_id."""
    ident = str(ident).strip()
    name = next((g["name"] for g in mpk.goods(ch) or [] if g["id"] == ident), "")
    with db() as d:
        d.run("DELETE FROM agent_floor WHERE shop=%s AND ident=%s", (ch.key, ident))
        if value:
            d.run("INSERT INTO agent_floor (shop, ident, name, floor, who, at) VALUES (%s, %s, %s, %s, %s, %s)",
                  (ch.key, ident, name, float(value), who, time.time()))
    return {"ident": ident, "floor": float(value or 0)}


def floor_rows():
    with db() as d:
        rs = d.run("SELECT shop, ident, name, floor, who, at FROM agent_floor ORDER BY shop, name, ident", many=True) or []
    return [dict(zip(("shop", "ident", "name", "floor", "who", "at"), r)) for r in rs]


def _kzt(amount, cur):
    """Сумма площадки → ₸ (WB currencyCode 398 / KZT, Ozon — валюта кабинета) по курсу МиГ, как калькулятор."""
    cur = str(cur or "KZT").upper()
    if cur in ("KZT", "398", ""):
        return float(amount)
    import mp_calc
    v = mp_calc.to_kzt(float(amount), {"643": "RUB"}.get(cur, cur))[0]
    if not v:
        raise ValueError(f"нет курса {cur} — не сравнить с минимальной ценой")
    return v


def oz_pid2offer(ch):
    """product_id Ozon → offer_id (пол цены хранится по offer_id)."""
    return {ref: x["offer"] for ref, x in mpk.mapping(ch)["products"].items()}


def wb_plan(ch, promo, states=("true", "false")):
    """Товары акции WB с плановой ценой: nmID → (planPrice, валюта). Для автоакций WB этот метод не работает (документация WB)."""
    out = {}
    for in_action in states:
        for off in range(0, 10000, 1000):
            rows = (ch.req("GET", "dp-calendar", "/api/v1/calendar/promotions/nomenclatures",
                           params={"promotionID": int(promo), "inAction": in_action, "limit": 1000, "offset": off}).get("data") or {}).get("nomenclatures") or []
            for x in rows:
                out[str(x.get("id"))] = (float(x.get("planPrice") or 0), x.get("currencyCode"), bool(x.get("inAction")))
            if len(rows) < 1000:
                break
    return out


def check_floor(kind, ch, p):
    """Акция ниже «Мин. цены в акциях» — отказ (ValueError). WB: плановая цена акции; Ozon: action_price в валюте кабинета."""
    low = []
    if kind == "wb_promotion":
        floors = {str(nm): floor_of(ch.key, nm) for nm in p["nmIDs"]}
        if any(floors.values()):
            plan = wb_plan(ch, p["promotionID"])
            for nm, f in floors.items():
                if f and nm in plan and plan[nm][0] and _kzt(plan[nm][0], plan[nm][1]) < f:
                    low.append(f"{nm}: цена в акции {round(_kzt(plan[nm][0], plan[nm][1]))} ₸ < минимум {round(f)} ₸")
    elif kind == "ozon_promotion":
        offers, cur = oz_pid2offer(ch), None
        for x in p["products"]:
            f = floor_of(ch.key, offers.get(str(x["product_id"]), ""))
            if f:
                cur = cur or oz_currency(ch) or "KZT"
                v = _kzt(x["action_price"], cur)
                if v < f:
                    low.append(f"{offers[str(x['product_id'])]}: цена в акции {round(v)} ₸ < минимум {round(f)} ₸")
    if low:
        raise ValueError("ниже минимальной цены в акциях — " + "; ".join(low)[:600])


def floor_watch(now=None):
    """Сторож акций (раз в сутки): наш товар в акции с ценой ниже «Мин. цены в акциях» — владельцу Telegram и push,
    Ozon — заявка на выход (ozon_promotion_exit, через «Да»), WB — тревога «выйти в кабинете» (API выхода из акции у WB нет).
    Автоакции WB по API не читаются (nomenclatures для них неприменим) — их Сторож не видит."""
    from datetime import datetime, timedelta, timezone
    now = now or time.time()
    floors = {}
    for f in floor_rows():
        floors.setdefault(f["shop"], {})[f["ident"]] = f
    found, errors = [], []
    for key, fl in floors.items():
        ch = shop(key)
        if not ch:
            continue
        try:
            if isinstance(ch, mpk.WB):
                t = datetime.fromtimestamp(now, timezone.utc)
                promos = (ch.req("GET", "dp-calendar", "/api/v1/calendar/promotions", params={
                    "startDateTime": (t - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "endDateTime": (t + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ"), "allPromo": "true", "limit": 1000}
                ).get("data") or {}).get("promotions") or []
                for pr in promos:
                    if pr.get("type") == "auto" or str(pr.get("endDateTime") or "") < t.strftime("%Y-%m-%dT%H:%M:%S"):
                        continue
                    for nm, (plan, cur, _) in wb_plan(ch, pr["id"], ("true",)).items():
                        f = fl.get(nm)
                        if f and plan and _kzt(plan, cur) < f["floor"]:
                            found.append({"shop": key, "title": ch.title, "promo": pr["id"], "promoName": pr.get("name") or "", "ident": nm,
                                          "name": f["name"], "price": round(_kzt(plan, cur)), "floor": round(f["floor"])})
            else:
                offers, cur = oz_pid2offer(ch), oz_currency(ch) or "KZT"
                j = read(ch, "actions", {})
                acts = j.get("result") if isinstance(j, dict) else j
                for a in acts or []:
                    if not a.get("is_participating") and not a.get("participating_products_count"):
                        continue
                    prods = []
                    for off in range(0, 5000, 100):
                        part = (ch.call("/v1/actions/products", {"action_id": a["id"], "limit": 100, "offset": off}).get("result") or {}).get("products") or []
                        prods += part
                        if len(part) < 100:
                            break
                    for x in prods:
                        off = offers.get(str(int(x.get("id") or 0)), "")
                        f = fl.get(off)
                        if f and _kzt(x.get("action_price") or 0, cur) < f["floor"]:
                            found.append({"shop": key, "title": ch.title, "promo": a["id"], "promoName": a.get("title") or "", "ident": off,
                                          "pid": int(x["id"]), "name": f["name"], "price": round(_kzt(x["action_price"], cur)), "floor": round(f["floor"])})
        except (mpk.ApiError, ValueError, KeyError) as e:
            errors.append(f"{ch.title}: {getattr(e, 'message', str(e))}"[:300])
    _floor_alert(found)
    with inbox.db() as d:
        inbox.set_setting(d, "agent_floor_watch", json.dumps({"at": int(now), "found": found, "errors": errors}, ensure_ascii=False)[:20000])
    return found, errors


def _floor_alert(found):
    """Находки сторожа: Ozon — по заявке на выход на акцию (повтор не создаём, пока открыта прежняя); всем — сообщение владельцу."""
    import push
    by = {}
    for x in found:
        by.setdefault((x["shop"], x["promo"]), []).append(x)
    for (key, promo), xs in by.items():
        ch = shop(key)
        lines = "\n".join(f"• {x['ident']} {x['name'][:50]}: {x['price']} ₸ < минимум {x['floor']} ₸" for x in xs)
        what = f"{xs[0]['title']}, акция {promo} «{xs[0]['promoName'][:60]}»"
        if isinstance(ch, mpk.Ozon):
            pids = sorted({x["pid"] for x in xs})
            with db() as d:
                open_ = [r for r in d.run("SELECT params FROM agent_req WHERE status='new' AND kind='ozon_promotion_exit' AND shop=%s", (key,), many=True) or []
                         if json.loads(r[0]).get("action_id") == int(promo)]
            if open_:
                continue
            p = {"action_id": int(promo), "product_ids": pids}
            with db() as d:
                rid = d.run("INSERT INTO agent_req (at, kind, shop, params, summary, comment, status, result, decided, who) "
                            "VALUES (%s, %s, %s, %s, %s, %s, 'new', '', 0, '')",
                            (time.time(), "ozon_promotion_exit", key, json.dumps(p), summary("ozon_promotion_exit", ch, p) + " — цена ниже минимальной",
                             "сторож акций"), ins=True)
            text = f"⚠️ {what}: цена ниже минимальной\n{lines}\n\nЗаявка на выход № {rid}: Система AMURA → Заказы → На согласование"
        else:
            text = f"⚠️ {what}: цена ниже минимальной\n{lines}\n\nУ WB нет API выхода из акции — выйдите в кабинете WB"
        oh.notify_bg(lambda text=text: oh.tg("sendMessage", chat_id=oh.OWNER, text=text))
        push.notify("Акция ниже минимальной цены", f"{what}: {len(xs)} товар(а)", "/admin", perm="orders", tag=f"floor-{key}-{promo}")


CLEAR_KEY = "agent_clearance"


def clearance(key=None):
    """Распродажа WB «в ноль»: {магазин: {nmID: когда добавлен}}; с key — артикулы этого магазина."""
    try:
        v = json.loads(setting(CLEAR_KEY, "") or "{}")
    except ValueError:
        v = {}
    return v.get(key) or {} if key else v


def _clearance(ch, p):
    v = clearance()
    cur = v.setdefault(ch.key, {})
    for nm in p["nmIDs"]:
        if p["on"]:
            cur.setdefault(str(nm), time.time())
        else:
            cur.pop(str(nm), None)
    with db() as d:
        inbox.set_setting(d, CLEAR_KEY, json.dumps(v))
    return {"on": p["on"], "nmIDs": p["nmIDs"], "total": len(cur)}


MARGIN_KEY = "agent_item_margin"


def item_margins(key=None):
    """Свой порог маржи товара для подтяжки и ограничения в акциях: {магазин: {nmID / offer_id: %}} (владелец 05.12.2026:
    «раскачать карточку» — Dr.Althea 345 с маржой 1 %)."""
    try:
        v = json.loads(setting(MARGIN_KEY, "") or "{}")
    except ValueError:
        v = {}
    return v.get(key) or {} if key else v


def goal_margin(kind, ch, ident, default):
    """Маржа, к которой тянем цену: распродажа «в ноль» — 0; свой порог товара; иначе общий. → (маржа, вид: sale / item / "")."""
    ident = str(ident)
    if kind == "wb_price" and ident in clearance(ch.key):
        return 0.0, "sale"
    m = item_margins(ch.key).get(ident)
    if m is not None:
        return float(m), "item"
    return default, ""


def _item_margin(ch, p):
    v = item_margins()
    cur = v.setdefault(ch.key, {})
    if p["margin"] is None:
        cur.pop(p["id"], None)
    else:
        cur[p["id"]] = p["margin"]
    with db() as d:
        inbox.set_setting(d, MARGIN_KEY, json.dumps(v))
    return {"id": p["id"], "margin": p["margin"], "total": len(cur)}


def _floor(ch, p):
    return floor_set(ch, p["id"], p["floor"], "менеджер, «Да» владельца")


def _oz_exit(ch, p):
    """Выйти из акции Ozon: /v1/actions/products/deactivate."""
    return ch.call("/v1/actions/products/deactivate", {"action_id": int(p["action_id"]), "product_ids": [int(x) for x in p["product_ids"]]})


def _oz_promo(ch, p):
    check_floor("ozon_promotion", ch, p)
    return ch.call("/v1/actions/products/activate", {"action_id": int(p["action_id"]), "products": [
        {"product_id": int(x["product_id"]), "action_price": float(x["action_price"]), **({"stock": int(x["stock"])} if x.get("stock") else {})}
        for x in p["products"]]})


def _txt(p):
    t = str(p.get("text") or "").strip()
    if not 2 <= len(t) <= 5000:
        raise ValueError("текст ответа — от 2 до 5000 символов")
    return t


# вид → магазин, обязательные параметры, описание, исполнитель, деньги ли (деньги — всегда через «Да»)
ACTIONS = {
    "wb_feedback_answer": {"shop": mpk.WB, "params": ["id", "text"], "about": "ответ на отзыв WB", "run": _wb_feedback},
    "wb_question_answer": {"shop": mpk.WB, "params": ["id", "text"], "about": "ответ на вопрос WB", "run": _wb_question},
    "wb_price": {"shop": mpk.WB, "params": ["nmID", "price?", "discount?"], "about": "цена (₸) и/или скидка (%) WB", "run": _wb_price},
    "wb_card_text": {"shop": mpk.WB, "params": ["nmID", "title?", "description?"], "about": "название и/или описание карточки WB",
                     "run": _wb_card_text},
    "wb_card_trash": {"shop": mpk.WB, "params": ["nmIDs"], "about": "убрать карточки WB в корзину (архив) — всегда через «Да»; "
                      "вернуть — кнопка владельца «Вернуть как было» (/content/v2/cards/recover)", "run": _wb_trash},
    "wb_card_merge": {"shop": mpk.WB, "params": ["nmIDs", "targetIMT?"], "about": "склейка карточек WB (/content/v2/cards/moveNm): "
                      "targetIMT + nmIDs (до 30, один предмет) — объединить в эту склейку; только nmIDs — разъединить (каждая — своя склейка)",
                      "run": _wb_merge},
    "wb_card_update": {"shop": mpk.WB, "params": ["nmID", "characteristics?", "dimensions?", "title?", "description?", "documents?", "brand?"],
                       "about": "карточка WB: характеристики [{id, value}] по справочнику charcs, габариты {length, width, height, weightBrutto}, "
                                "название (≤60), описание, документы [{type, number, startDate, endDate}] (заменяют все документы карточки), бренд. Цену, vendorCode, штрихкоды и фото не меняет", "run": _wb_card_update},
    "wb_card_create": {"shop": mpk.WB, "params": ["subjectID", "vendorCode", "title", "sizes", "description?", "brand?", "dimensions?",
                                                   "characteristics?", "photos?"],
                       "about": "новая карточка WB (/content/v2/cards/upload) без цены — цена отдельно, wb_price через «Да». "
                                "sizes — [{skus: [EAN], techSize?, wbSize?}]; фото — https-ссылки (/content/v3/media/save). Правило «Карточки»",
                       "run": _wb_card_create},
    "wb_card_media": {"shop": mpk.WB, "params": ["nmID", "photos"], "about": "фото карточки WB по https-ссылкам (/content/v3/media/save) — "
                      "заменяет все фото; прежние сохраняются для «Вернуть как было». Правило «Карточки»", "run": _wb_media},
    "wb_card_barcodes": {"shop": mpk.WB, "params": ["items"], "about": "добавить заводской EAN в карточки WB — items [{nmID, ean, chrtID?}]. "
                         "Баркоды только добавляются, удалить нельзя. Всегда через «Да»", "run": _wb_barcodes},
    "wb_clearance": {"shop": mpk.WB, "params": ["nmIDs", "on?"],
                     "about": "распродажа WB «в ноль» (владелец 30.11.2026): nmIDs (до 200) — ежедневная подтяжка их не поднимает до маржи 15 %, "
                              "только не даёт уйти в минус: цена для покупателя ниже цены «в ноль» (zeroPrice калькулятора, все % WB) — "
                              "поднимет до неё; on: false — снять с распродажи (снова к марже 15 %). Список — чтение /agent/api/clearance. "
                              "Всегда через «Да»", "run": _clearance},
    "price_margin": {"shop": None, "params": ["id", "margin?"],
                     "about": "свой порог маржи товара, % (владелец 05.12.2026): id — nmID WB или offer_id Ozon; подтяжка цен и ограничение "
                              "в акциях Ozon тянут этот товар только до этой маржи вместо общей (WB 10 %, Ozon 15 %, акции 10 %). "
                              "margin пусто / null — снять (снова общий порог). Список — чтение /agent/api/margins. Всегда через «Да»",
                     "run": _item_margin},
    "price_floor": {"shop": None, "params": ["id", "floor"], "about": "мин. цена в акциях, ₸: id — nmID WB или offer_id Ozon; floor 0 — снять. "
                    "Акции ниже неё сервер не принимает; раз в сутки проверяет акции. Всегда через «Да»", "run": _floor},
    "ozon_promotion_exit": {"shop": mpk.Ozon, "params": ["action_id", "product_ids"], "about": "выйти из акции Ozon (/v1/actions/products/deactivate)",
                            "run": _oz_exit},
    "mp_noshow": {"shop": None, "params": ["id", "hide?"], "about": "не выставлять товар в магазине (остаток 0): id — nmID WB или offer_id Ozon; "
                  "hide: false — снова выставлять. Всегда через «Да»", "run": _noshow},
    "wb_bid": {"shop": mpk.WB, "params": ["advert_id", "nm_id", "bid", "placement?"], "about": "ставка в кампании WB, ₸ (combined/search/recommendations)",
               "run": _wb_bid},
    "wb_campaign": {"shop": mpk.WB, "params": ["advert_id", "action"], "about": "кампания WB: start / pause / stop", "run": _wb_campaign},
    "wb_budget_deposit": {"shop": mpk.WB, "params": ["advert_id", "sum", "source?"], "about": "пополнить бюджет кампании WB, ₸ (всегда через «Да»)",
                          "run": _wb_deposit, "money": True},
    "wb_promotion": {"shop": mpk.WB, "params": ["promotionID", "nmIDs"], "about": "добавить товары в акцию WB", "run": _wb_promo},
    "ozon_review_answer": {"shop": mpk.Ozon, "params": ["id", "text"], "about": "ответ на отзыв Ozon", "run": _oz_review},
    "ozon_question_answer": {"shop": mpk.Ozon, "params": ["id", "sku", "text"], "about": "ответ на вопрос покупателя Ozon (id вопроса, sku товара)", "run": _oz_question},
    "ozon_price": {"shop": mpk.Ozon, "params": ["offer_id", "price?", "old_price?", "min_price?", "currency_code?", "auto_action_enabled?",
                                                 "auto_add_to_ozon_actions_list_enabled?"],
                   "about": "цена Ozon в ₸ (сервер пересчитает в валюту кабинета по курсу МиГ) или в currency_code; min_price — ниже неё Ozon "
                            "не опустит цену в автоакциях; auto_action_enabled / auto_add_to_ozon_actions_list_enabled — ENABLED / DISABLED / UNKNOWN",
                   "run": _oz_price},
    "ozon_card_create": {"shop": mpk.Ozon, "params": ["offer_id", "name", "description_category_id", "type_id", "price", "depth", "width",
                                                       "height", "weight", "attributes", "images?", "primary_image?", "barcode?", "old_price?",
                                                       "currency_code?", "vat?", "dimension_unit?", "weight_unit?", "complex_attributes?"],
                         "about": "новая карточка Ozon (/v3/product/import). Ozon требует цену в том же запросе. Ozon AMURA (ozon) и Ozon KZ (ozon2) — сразу по правилу "
                                  "«Карточки», цена не ниже минимальной цены для маржи 15 % по калькулятору; другие кабинеты — через «Да». Картинки — публичные https-ссылки",
                         "run": _oz_card_create},
    "ozon_card_update": {"shop": mpk.Ozon, "params": ["offer_id", "attributes"],
                         "about": "характеристики карточки Ozon (/v1/product/attributes/update): attributes [{id, complex_id?, values: [{value} | "
                                  "{dictionary_value_id}]}], id — из category_attributes; например 11254 «Rich-контент JSON». Правило «Карточки», "
                                  "у владельца «Вернуть как было». Статус — чтение import_info по task_id", "run": _oz_card_update},
    "ozon_pictures": {"shop": mpk.Ozon, "params": ["product_id", "images", "color_image?", "images360?"],
                      "about": "картинки карточки Ozon по https-ссылкам (/v1/product/pictures/import), правило «Карточки»", "run": _oz_pictures},
    "ozon_certificate": {"shop": mpk.Ozon, "params": ["number", "name", "type_code", "issue_date", "expire_date", "accordance_type_code?",
                                                       "file_url?", "offer_ids?"],
                         "about": "декларация/сертификат Ozon: с тем же номером уже есть — берём её, нет — создаём (нужен file_url: https на PDF/JPG/PNG); "
                                  "затем привязываем к товарам offer_ids. Даты — ГГГГ-ММ-ДД или ДД.ММ.ГГГГ; type_code и accordance_type_code — "
                                  "чтения certificate_types и accordance_types; список — чтение certificates. Правило «Карточки»", "run": _oz_cert},
    "ozon_promotion": {"shop": mpk.Ozon, "params": ["action_id", "products"], "about": "добавить товары в акцию Ozon (product_id, action_price, stock?)",
                       "run": _oz_promo},
}


def validate(kind, p):
    a = ACTIONS[kind]
    miss = [k for k in a["params"] if not k.endswith("?") and p.get(k) in (None, "", [])]
    if miss:
        raise ValueError("нет параметров: " + ", ".join(miss))
    if kind.endswith("_answer"):
        p["text"] = _txt(p)
    if kind == "wb_campaign" and p["action"] not in ("start", "pause", "stop"):
        raise ValueError("action — start, pause или stop")
    if kind == "ozon_price":
        if all(p.get(k) is None for k in ("price", "min_price")) and not any(p.get(k) for k in OZ_AUTO):
            raise ValueError("нужна цена, min_price или настройка автоакций")
        for k in OZ_AUTO:
            if p.get(k) and p[k] not in ("ENABLED", "DISABLED", "UNKNOWN"):
                raise ValueError(f"{k} — ENABLED, DISABLED или UNKNOWN")
        for k in MONEY:
            if p.get(k) is not None:
                try:
                    if float(p[k]) <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError(f"{k} — положительное число")
    if kind == "wb_price" and p.get("price") is None and p.get("discount") is None:
        raise ValueError("нужна цена или скидка")
    if kind == "wb_card_text" and not (p.get("title") or p.get("description")):
        raise ValueError("нужно название или описание")
    if kind in ("ozon_card_create", "ozon_pictures"):
        pics = list(p.get("images") or []) + [p[k] for k in ("primary_image", "color_image") if p.get(k)] + list(p.get("images360") or [])
        if not all(isinstance(u, str) and u.startswith("https://") for u in pics):
            raise ValueError("картинки — публичные ссылки https://")
        if kind == "ozon_pictures" and not 1 <= len(p["images"]) <= 30:
            raise ValueError("images — от 1 до 30 ссылок")
    if kind == "ozon_card_create":
        bad = [k for k in p if k not in OZ_ITEM]
        if bad:
            raise ValueError("лишние поля: " + ", ".join(bad))
        try:
            if float(p["price"]) <= 0 or any(float(p[k]) <= 0 for k in ("depth", "width", "height", "weight")):
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("цена, габариты и вес — положительные числа")
        if not isinstance(p["attributes"], list) or not all(isinstance(a, dict) and a.get("id") and isinstance(a.get("values"), list)
                                                             for a in p["attributes"]):
            raise ValueError("attributes — список {id, values: [{value | dictionary_value_id}]}")
    if kind == "ozon_certificate":
        if p.get("offer_ids") is not None and not (isinstance(p["offer_ids"], list) and len(p["offer_ids"]) <= 1000):
            raise ValueError("offer_ids — список артикулов Ozon (до 1000)")
        if p.get("file_url") and not str(p["file_url"]).startswith("https://"):
            raise ValueError("file_url — публичная ссылка https://")
        for k in ("issue_date", "expire_date"):
            v = _iso_day(p[k])
            if len(v) < 10 or not v[:4].isdigit():
                raise ValueError(f"{k} — дата ГГГГ-ММ-ДД или ДД.ММ.ГГГГ")
    if kind == "wb_card_merge":
        nms = p["nmIDs"] if isinstance(p["nmIDs"], list) else [p["nmIDs"]]
        try:
            q = {"nmIDs": list(dict.fromkeys(int(x) for x in nms))}
            if p.get("targetIMT") not in (None, "", 0):
                q["targetIMT"] = int(p["targetIMT"])
        except (TypeError, ValueError):
            raise ValueError("nmIDs — список артикулов WB, targetIMT — число (imtID склейки)")
        if not 1 <= len(q["nmIDs"]) <= 30:
            raise ValueError("nmIDs — от 1 до 30 артикулов")
        p = q
    if kind == "price_margin":
        ident = str(p.get("id") or "").strip()[:60]
        if not ident:
            raise ValueError("id — nmID WB или offer_id Ozon")
        m = p.get("margin")
        if m in (None, ""):
            m = None
        else:
            try:
                m = float(str(m).replace(",", "."))
            except ValueError:
                raise ValueError("margin — число, %")
            if not 0 <= m <= 50:
                raise ValueError("margin — от 0 до 50 %")
        p = {"id": ident, "margin": m}
    if kind == "wb_clearance":
        nms = p["nmIDs"] if isinstance(p["nmIDs"], list) else [p["nmIDs"]]
        try:
            q = {"nmIDs": sorted({int(x) for x in nms}), "on": p.get("on", True) not in (False, 0, "false", "0")}
        except (TypeError, ValueError):
            raise ValueError("nmIDs — список артикулов WB")
        if not 1 <= len(q["nmIDs"]) <= 200:
            raise ValueError("nmIDs — от 1 до 200 артикулов")
        p = q
    if kind == "wb_card_trash":
        nms = p["nmIDs"] if isinstance(p["nmIDs"], list) else [p["nmIDs"]]
        try:
            p = {"nmIDs": sorted({int(x) for x in nms})}
        except (TypeError, ValueError):
            raise ValueError("nmIDs — список артикулов WB")
        if not 1 <= len(p["nmIDs"]) <= 1000:
            raise ValueError("nmIDs — от 1 до 1000 артикулов")
    if kind in ("wb_card_create", "wb_card_media"):
        bad = [k for k in p if k not in {x.rstrip("?") for x in a["params"]}]
        if bad:
            raise ValueError("лишние поля: " + ", ".join(bad) + (" — цену ставит wb_price через «Да»" if "price" in bad else ""))
        pics = p.get("photos") or []
        if not isinstance(pics, list) or not all(isinstance(u, str) and u.startswith("https://") for u in pics):
            raise ValueError("photos — список публичных ссылок https:// прямо на файл")
        if len(pics) > 30 or (kind == "wb_card_media" and not pics):
            raise ValueError("photos — от 1 до 30 ссылок")
    if kind == "wb_card_create":
        if len(str(p["title"])) > 60 or len(str(p["vendorCode"])) > 72:
            raise ValueError("название — до 60 символов, vendorCode — до 72")
        if not isinstance(p["sizes"], list) or not p["sizes"]:
            raise ValueError("sizes — [{skus: [EAN]}]")
        for s in p["sizes"]:
            if not isinstance(s, dict) or set(s) - {"skus", "techSize", "wbSize"}:
                raise ValueError("sizes — только skus, techSize, wbSize" + (" (цену ставит wb_price через «Да»)" if isinstance(s, dict) and "price" in s else ""))
            s["skus"] = [str(x).strip() for x in s.get("skus") or []]
            bad = [x for x in s["skus"] if not ean_ok(x)]
            if not s["skus"] or bad:
                raise ValueError("skus — заводские EAN-13 (EAN-8) с верной контрольной цифрой" + (": " + ", ".join(bad) if bad else ""))
        if p.get("characteristics") is not None and (not isinstance(p["characteristics"], list)
                                                     or not all(isinstance(x, dict) and x.get("id") for x in p["characteristics"])):
            raise ValueError("characteristics — список {id, value}")
    if kind == "ozon_card_update":
        if set(p) - {"offer_id", "attributes"}:
            raise ValueError("ozon_card_update — только offer_id и attributes (название — тоже характеристика, id из category_attributes)")
        at = p["attributes"]
        if not isinstance(at, list) or not 1 <= len(at) <= 100 or not all(
                isinstance(a, dict) and not set(a) - {"id", "complex_id", "values"} and str(a.get("id", "")).isdigit()
                and isinstance(a.get("values"), list) and all(isinstance(v, dict) and v and not set(v) - {"value", "dictionary_value_id"}
                                                              for v in a["values"]) for a in at):
            raise ValueError("attributes — [{id, complex_id?, values: [{value} | {dictionary_value_id}]}]")
        if len({(int(a["id"]), int(a.get("complex_id") or 0)) for a in at}) != len(at):
            raise ValueError("характеристика повторяется")
        p = {"offer_id": str(p["offer_id"]).strip(), "attributes": at}
    if kind == "price_floor":
        if set(p) - {"id", "floor"}:
            raise ValueError("price_floor — {id, floor}")
        try:
            p = {"id": str(p["id"]).strip(), "floor": round(float(p["floor"]))}
        except (TypeError, ValueError):
            raise ValueError("floor — число, ₸")
        if p["floor"] < 0 or not p["id"]:
            raise ValueError("price_floor — id и floor ≥ 0 (0 — снять)")
    if kind == "ozon_promotion_exit":
        try:
            p = {"action_id": int(p["action_id"]), "product_ids": sorted({int(x) for x in p["product_ids"]})}
        except (TypeError, ValueError):
            raise ValueError("ozon_promotion_exit — action_id и product_ids (список)")
        if not p["product_ids"]:
            raise ValueError("product_ids — хотя бы один товар")
    if kind == "mp_noshow":
        if set(p) - {"id", "hide"} or not isinstance(p.get("hide", True), bool):
            raise ValueError("mp_noshow — {id, hide: true | false}")
        p = {"id": str(p["id"]).strip(), "hide": p.get("hide", True)}
    if kind == "wb_card_barcodes":
        items = p["items"] if isinstance(p["items"], list) else []
        if not 1 <= len(items) <= 100:
            raise ValueError("items — от 1 до 100 карточек [{nmID, ean}]")
        out = []
        for it in items:
            if not isinstance(it, dict) or set(it) - {"nmID", "ean", "chrtID"}:
                raise ValueError("items — [{nmID, ean, chrtID?}]; штрихкоды через это действие только добавляются")
            try:
                row = {"nmID": int(it["nmID"]), "ean": str(it["ean"]).strip(), **({"chrtID": int(it["chrtID"])} if it.get("chrtID") else {})}
            except (KeyError, TypeError, ValueError):
                raise ValueError("items — [{nmID, ean, chrtID?}]")
            if not ean_ok(row["ean"]):
                raise ValueError(f"{row['ean']} — не заводской EAN (8, 12 или 13 цифр с верной контрольной)")
            out.append(row)
        if len({(x["nmID"], x["ean"]) for x in out}) != len(out):
            raise ValueError("в заявке повторяется карточка с тем же EAN")
        p = {"items": out}
    if kind == "wb_card_update":
        allowed = {x.rstrip("?") for x in a["params"]}
        bad = [k for k in p if k not in allowed]
        if bad:
            raise ValueError("эти поля через wb_card_update не меняются: " + ", ".join(bad))
        if not any(p.get(k) for k in CARD_FIELDS):
            raise ValueError("нужно хотя бы одно поле: " + ", ".join(CARD_FIELDS))
        if p.get("title") and len(p["title"]) > 60:
            raise ValueError("название — не длиннее 60 символов")
        if p.get("brand") is not None:
            p["brand"] = str(p["brand"]).strip()
            if not p["brand"] or len(p["brand"]) > 100:
                raise ValueError("бренд — от 1 до 100 символов")
        if p.get("documents"):
            p["documents"] = check_docs(p["documents"])
        if p.get("characteristics") is not None and (not isinstance(p["characteristics"], list)
                                                     or not all(isinstance(x, dict) and x.get("id") for x in p["characteristics"])):
            raise ValueError("characteristics — список {id, value}")
    if kind in ("wb_card_update", "wb_card_create") and p.get("dimensions"):
        d = p["dimensions"]
        if not isinstance(d, dict) or set(d) - {"length", "width", "height", "weightBrutto"}:
            raise ValueError("dimensions — {length, width, height, weightBrutto}")
        for k, v in d.items():
            try:
                ok = float(v) > 0 and (k == "weightBrutto" or float(v) == int(float(v)))
            except (TypeError, ValueError):
                ok = False
            if not ok:
                raise ValueError(f"{k} — положительное число" + ("" if k == "weightBrutto" else ", целое, см"))
            d[k] = float(v) if k == "weightBrutto" else int(float(v))
    return p


def _dt(v, name):
    v = str(v or "").strip()
    if len(v) == 10:
        v += "T00:00:00Z"
    try:
        datetime.strptime(v[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise ValueError(f"{name} — дата ГГГГ-ММ-ДД")
    return v


def check_docs(d):
    """Новые документы карточки WB: список [{type 1–9, number, startDate, endDate | isEndless, id?…}] → объект documents.
    Заменяют все документы карточки; excludeDocuments («документы не нужны») через заявку не ставится."""
    items = d.get("items") if isinstance(d, dict) else d
    if isinstance(d, dict) and d.get("excludeDocuments"):
        raise ValueError("excludeDocuments через заявку не ставится — WB сотрёт все документы")
    if not isinstance(items, list) or not items:
        raise ValueError("documents — список [{type, number, startDate, endDate}]")
    out = []
    for x in items:
        if not isinstance(x, dict) or set(x) - set(DOC_FIELDS):
            raise ValueError("документ — только поля " + ", ".join(DOC_FIELDS))
        try:
            t = int(x.get("type"))
        except (TypeError, ValueError):
            t = 0
        if t not in (1, 2, 3, 4, 5, 7, 8, 9) or not str(x.get("number") or "").strip():
            raise ValueError("документ — type (1 сертификат, 2 декларация, 3 СГР…) и number")
        doc = {**x, "type": t, "number": str(x["number"]).strip(), "startDate": _dt(x.get("startDate"), "startDate")}
        if x.get("isEndless"):
            doc.pop("endDate", None)
        else:
            doc["endDate"] = _dt(x.get("endDate"), "endDate")
            if doc["endDate"] <= doc["startDate"]:
                raise ValueError("endDate — позже startDate")
        out.append(doc)
    return {"excludeDocuments": False, "items": out}


def summary(kind, ch, p):
    a = ACTIONS[kind]["about"]
    detail = {"wb_feedback_answer": lambda: f"отзыв {p['id']}: «{p['text'][:300]}»", "wb_question_answer": lambda: f"вопрос {p['id']}: «{p['text'][:300]}»",
              "ozon_review_answer": lambda: f"отзыв {p['id']}: «{p['text'][:300]}»",
              "ozon_question_answer": lambda: f"вопрос {p['id']}: «{p['text'][:300]}»",
              "wb_price": lambda: f"nmID {p['nmID']}: " + ", ".join(x for x in (f"цена {p['price']} ₸" if p.get("price") is not None else "",
                                                                                 f"скидка {p['discount']} %" if p.get("discount") is not None else "") if x),
              "ozon_price": lambda: f"{p['offer_id']}: " + ", ".join(x for x in (
                  f"цена {p['price']} {p.get('currency_code') or '₸'}" if p.get("price") is not None else "",
                  f"до скидки {p['old_price']}" if p.get("old_price") else "",
                  f"мин. цена в автоакциях {p['min_price']} {p.get('currency_code') or '₸'}" if p.get("min_price") is not None else "",
                  *(f"{dict(auto_action_enabled='автоакции', auto_add_to_ozon_actions_list_enabled='автодобавление в акции')[k]}: "
                    f"{dict(ENABLED='вкл', DISABLED='выкл', UNKNOWN='как было')[p[k]]}" for k in OZ_AUTO if p.get(k))) if x),
              "wb_bid": lambda: f"кампания {p['advert_id']}, nmID {p['nm_id']}: ставка {p['bid']} ₸ ({p.get('placement', 'combined')})",
              "wb_campaign": lambda: f"кампания {p['advert_id']}: {dict(start='запустить', pause='пауза', stop='завершить')[p['action']]}",
              "wb_budget_deposit": lambda: f"кампания {p['advert_id']}: пополнить на {p['sum']} ₸",
              "wb_card_text": lambda: f"nmID {p['nmID']}: " + ("название «" + p["title"][:120] + "» " if p.get("title") else "") + ("новое описание" if p.get("description") else ""),
              "wb_card_merge": lambda: (f"в склейку {p['targetIMT']}: " if p.get("targetIMT") else "разъединить: ") + "nmID " + ", ".join(map(str, p["nmIDs"]))[:300],
              "wb_card_trash": lambda: ("вернуть из корзины" if p.get("_recover") else "в корзину") + " nmID " + ", ".join(map(str, p["nmIDs"]))[:300],
              "wb_card_update": lambda: f"nmID {p['nmID']}: " + "; ".join(x for x in (
                  ("характеристики " + ", ".join(f"{c['id']}={c.get('value')}" for c in p["characteristics"])[:300]) if p.get("characteristics") else "",
                  ("габариты " + ", ".join(f"{k} {v}" for k, v in p["dimensions"].items())) if p.get("dimensions") else "",
                  ("название «" + p["title"] + "»") if p.get("title") else "", "новое описание" if p.get("description") else "",
                  ("бренд «" + p["brand"] + "»") if p.get("brand") else "",
                  ("документы: " + ", ".join(f"{d['number']} до {str(d.get('endDate') or 'бессрочно')[:10]}" for d in p["documents"]["items"]))
                  if p.get("documents") else "") if x),
              "wb_promotion": lambda: f"акция {p['promotionID']}: товары {', '.join(map(str, p['nmIDs']))[:200]}",
              "ozon_promotion": lambda: f"акция {p['action_id']}: {len(p['products'])} товаров",
              "ozon_card_create": lambda: f"новая карточка {p['offer_id']} «{p['name'][:120]}», цена {p['price']} {p.get('currency_code') or '₸'}, "
                                          f"категория {p['description_category_id']}/{p['type_id']}, картинок {len(p.get('images') or [])}"
                                          + (f" (минимальная цена для маржи 15 % — {p['_floor']['zero']} ₸)" if p.get("_floor") else "")
                                          + (f" (минимальная цена не посчитана: {p['_floor_why']} — нужно «Да»)" if p.get("_floor_why") else ""),
              "ozon_pictures": lambda: f"картинки товара {p['product_id']}: {len(p['images'])} шт.",
              "ozon_certificate": lambda: f"декларация {p['number']}" + (f" → {len(p['offer_ids'])} товаров" if p.get("offer_ids") else ""),
              "wb_card_create": lambda: f"новая карточка {p['vendorCode']} «{p['title']}», предмет {p['subjectID']}, EAN "
                                        + ", ".join(x for s in p["sizes"] for x in s["skus"]) + f", фото {len(p.get('photos') or [])}",
              "ozon_card_update": lambda: f"{p['offer_id']}: характеристики " + ", ".join(
                  f"{a['id']}" + (" (rich-контент)" if int(a["id"]) == 11254 else "") + f" = {json.dumps(a['values'], ensure_ascii=False)[:120]}"
                  for a in p["attributes"])[:500],
              "wb_clearance": lambda: ("на распродажу «в ноль» (без маржи 15 %, не ниже цены «в ноль»): " if p["on"]
                                       else "снять с распродажи (снова к марже 15 %): ") + ", ".join(map(str, p["nmIDs"]))[:600]
                                      + f" — {len(p['nmIDs'])} шт.",
              "price_margin": lambda: f"{p['id']}: " + (f"свой порог маржи {p['margin']:g} % для подтяжки и акций" if p["margin"] is not None
                                                        else "снять свой порог маржи (снова общий)")
                                      + (f" (сейчас {item_margins(ch.key)[p['id']]:g} %)" if p["id"] in item_margins(ch.key) else ""),
              "price_floor": lambda: f"{p['id']}: мин. цена в акциях " + (f"{p['floor']} ₸" if p["floor"] else "— снять")
                                     + (f" (сейчас {round(floor_of(ch.key, p['id']))} ₸)" if floor_of(ch.key, p["id"]) else ""),
              "ozon_promotion_exit": lambda: f"акция {p['action_id']}: выйти товарам {', '.join(map(str, p['product_ids']))[:200]}",
              "mp_noshow": lambda: ("не выставлять (остаток 0): " if p["hide"] else "снова выставлять: ") + p["id"] + (
                  f" «{next((g['name'] for g in mpk.goods(ch) or [] if g['id'] == p['id']), '')[:80]}»"),
              "wb_card_media": lambda: f"nmID {p['nmID']}: фото {len(p['photos'])} шт. (заменят прежние)",
              "wb_card_barcodes": lambda: "; ".join(f"{r['nmID']} «{r['wb'][:50]}» + EAN {r['ean']} → МойСклад {r['msCode']} {r['msName'][:60]}".strip()
                                                    for r in p.get("_rows") or [])[:1500] or f"{len(p['items'])} карточек"}[kind]()
    return f"{ch.title}: {a} — {detail}"


def auto_ok(kind, ch, p):
    """Можно ли без «Да» по правилам владельца. Деньги — никогда. Оценку отзыва и лимит кампании проверяем у площадки сами."""
    if ACTIONS[kind].get("money"):
        return False
    r = rules()
    if r["stop"]:
        return False
    if kind in ("wb_card_update", "wb_card_create", "wb_card_media", "wb_card_merge", "ozon_pictures", "ozon_card_update", "ozon_certificate"):   # штрихкоды (wb_card_barcodes) — только «Да»
        return r["auto_cards"]
    if kind == "ozon_card_create":            # Ozon KZ — сразу, если цена проверена на безубыточность; Ozon RU — через «Да»
        return r["auto_cards"] and ch.key in AUTO_OZ_CREATE and bool(p.get("_floor"))
    if kind in ("wb_question_answer", "ozon_question_answer"):
        return r["auto_questions"]
    if kind == "wb_feedback_answer" and r["auto_reviews"]:
        fb = (ch.req("GET", "feedbacks", "/api/v1/feedback", params={"id": str(p["id"])}).get("data") or {})
        return int(fb.get("productValuation") or 0) >= 4
    if kind == "ozon_review_answer" and r["auto_reviews"]:
        return int(ch.call("/v1/review/info", {"review_id": str(p["id"])}).get("rating") or 0) >= 4
    if kind == "wb_bid" and r["auto_bids"] and budget(ch.key) > 0:
        lim = ch.req("GET", "advert", "/api/advert/v0/daily-limits", params={"advertIds": str(int(p["advert_id"]))})
        x = next((a for a in lim.get("adverts") or [] if int(a.get("advertId") or 0) == int(p["advert_id"])), None)
        return bool(x and x.get("enabled") and 0 < float(x.get("dailyLimit") or 0) <= budget(ch.key))   # без лимита — только через «Да»
    return False


FULL_RESULT = ("wb_card_update", "wb_card_media", "wb_card_barcodes", "ozon_card_update")


def execute(rid, who):
    """Выполнить одобренную заявку ключом магазина; результат и статус — в заявку."""
    with db() as d:
        row = d.run("SELECT kind, shop, params FROM agent_req WHERE id=%s", (rid,), one=True)
    kind, key, params = row[0], row[1], json.loads(row[2])
    ch = shop(key, ACTIONS[kind]["shop"])
    try:
        if not ch:
            raise mpk.ApiError(0, "у магазина нет ключа на Render")
        res, status = ACTIONS[kind]["run"](ch, params), "done"
    except (mpk.ApiError, ValueError, KeyError, TypeError) as e:
        res, status = {"error": getattr(e, "message", str(e))}, "error"
        if kind == "wb_price" and "already set" in res["error"].lower():   # WB: такие цена и скидка уже стоят — делать нечего
            res, status = {"note": "уже стоит: эти цена и скидка уже в кабинете WB"}, "done"
    with db() as d:
        txt = json.dumps(res, ensure_ascii=False, default=str)
        d.run("UPDATE agent_req SET status=%s, result=%s, decided=%s, who=%s WHERE id=%s",   # карточка — целиком: в ней прежняя версия для отката
              (status, txt if kind in FULL_RESULT else txt[:4000], time.time(), who, rid))
    if status == "done" and kind in PRICE_KINDS:
        price_changed(key, ident_of(kind, params))
    return status, res


@bp.post("/agent/api/requests")
def create_route():
    b = request.get_json(silent=True) or {}
    kind, key, p = b.get("kind"), b.get("shop"), dict(b.get("params") or {})
    if kind not in ACTIONS:
        log(400, kind)
        return jsonify(ok=False, error="Такого действия нет — список в /agent/api/help"), 400
    ch = shop(key, ACTIONS[kind]["shop"])
    if not ch:
        log(400, f"{kind} {key}")
        return jsonify(ok=False, error="Нет такого магазина с ключом для этого действия"), 400
    try:
        p = validate(kind, p)
        if kind == "wb_card_barcodes":            # таблица для владельца и проверка, что EAN нет на других карточках
            p["_rows"] = barcode_rows(ch, p["items"])
        if kind in ("wb_promotion", "ozon_promotion"):
            check_floor(kind, ch, p)
        if kind == "ozon_card_create" and ch.key in AUTO_OZ_CREATE:      # Ozon KZ: цена не ниже минимума для маржи 15 %
            try:
                zero, why = oz_new_floor(ch, p)
            except Exception as e:                    # МойСклад или Ozon не ответили — не гадаем, заявка ждёт «Да»
                zero, why = None, getattr(e, "message", str(e))[:200]
            if zero is not None:
                price = float(p["price"]) if not p.get("currency_code") else (__import__("mp_calc").to_kzt(float(p["price"]), p["currency_code"])[0] or 0)
                if price < zero:
                    raise ValueError(f"цена {round(price)} ₸ ниже минимальной цены для маржи {__import__("mp_calc").MIN_MARGIN:g} %: минимум {zero} ₸ ({why})")
                p["_floor"] = {"zero": zero, "note": why}
            else:
                p["_floor_why"] = why                 # не посчитать — заявка ждёт «Да», причина видна владельцу
        text = summary(kind, ch, p)
    except mpk.ApiError as e:
        log(502, f"{kind}: {e.message}")
        return jsonify(ok=False, error=e.message), 502
    except (ValueError, KeyError, TypeError) as e:
        log(400, f"{kind}: {e}")
        return jsonify(ok=False, error=str(e)), 400
    rid, status, auto, res = new_request(kind, ch, p, str(b.get("comment") or ""), text)
    log(200, f"{kind} #{rid}" + (f" auto {status}" if auto else ""))
    return jsonify(ok=True, id=rid, status=status, auto=auto, **({"result": res} if auto else {}))


def _same_open(kind, key, p):
    """Открытая заявка того же вида на тот же товар (цены — по nmID/offer_id, остальное — те же параметры) → №."""
    with db() as d:
        rs = d.run("SELECT id, params FROM agent_req WHERE status='new' AND kind=%s AND shop=%s ORDER BY id DESC", (kind, key), many=True) or []
    for rid, raw in rs:
        q = json.loads(raw or "{}")
        try:
            if (ident_of(kind, q) == ident_of(kind, p)) if kind in PRICE_KINDS else (q == p):
                return rid
        except (KeyError, TypeError, ValueError):
            continue
    return None


def new_request(kind, ch, p, comment, text):
    """Заявка: по правилу — выполняем сразу; иначе — в «На согласование» и сообщение владельцу. → (№, статус, авто, ответ).
    Та же заявка уже ждёт «Да» — обновляем её, вторую не создаём и владельцу второй раз не пишем."""
    why = ""
    try:
        auto, why = False, ""
        if kind == "wb_price":
            try:
                auto, why = wb_first_price(ch, p)
            except Exception as e:                       # не проверили — причина в заявке (раньше была только в журнале), дальше «Да»
                print("Первая цена WB:", str(e)[:200], flush=True)
                why = f"первая цена: проверка не удалась — {getattr(e, 'message', None) or str(e) or e.__class__.__name__}"[:220] + " — через «Да»"
        raise_why = ""
        if kind in PRICE_KINDS and not auto and not why:
            try:
                auto, raise_why = raise_to_min(kind, ch, p)
                why = raise_why if auto else ""
            except Exception as e:
                print("Подтяжка цены:", str(e)[:200], flush=True)
        if kind in PRICE_KINDS:
            if not auto and not why:
                auto, why = price_auto(kind, ch, p)       # не подошло под подтяжку — коридор
                why = why or raise_why
        else:
            auto = auto_ok(kind, ch, p)
    except (mpk.ApiError, ValueError, KeyError) as e:
        auto, why = False, (f"коридор не проверен: {getattr(e, 'message', str(e))}" if kind in PRICE_KINDS else "")
    if why:
        text += f" ({why})"
    if not auto and kind == "wb_price" and p.get("price") is not None and p.get("discount") is None:
        try:                                         # цена в кабинете при подаче: «неактуальна» в close_same — только для повышений
            p["_was"] = round(cur_price(ch, ident_of(kind, p))[2], 2)
        except Exception as e:
            print("Цена WB при подаче заявки:", str(e)[:120], flush=True)
    if not auto:
        old = _same_open(kind, ch.key, p)
        if old:
            with db() as d:
                d.run("UPDATE agent_req SET params=%s, summary=%s, comment=%s, at=%s WHERE id=%s AND status='new'",
                      (json.dumps(p, ensure_ascii=False), text, comment[:1000], time.time(), old))
            return old, "new", False, None
    with db() as d:
        rid = d.run("INSERT INTO agent_req (at, kind, shop, params, summary, comment, status, result, decided, who) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 'new', '', 0, '')",
                    (time.time(), kind, ch.key, json.dumps(p, ensure_ascii=False), text, comment[:1000]), ins=True)
    if auto:
        status, res = execute(rid, "правило владельца")
        if status == "done" and why.startswith("подтяжка"):
            raised(why)
        if status == "done" and kind in SUPERSEDE:
            try:
                close_superseded()
            except Exception as e:
                print("Заявки на карточки — сверка:", str(e)[:150], flush=True)
        return rid, status, True, res
    ask_owner(rid, text, comment)
    return rid, "new", False, None


ASK_EVERY = 600                       # заявки на «Да» — одним сообщением раз в 10 минут (владелец 03.11.2026: «убери это, мешает»)
_ask = {"items": [], "timer": None}
_ask_lock = threading.Lock()


def ask_owner(rid, text, comment=""):
    with _ask_lock:
        _ask["items"].append(f"№ {rid}: {text}" + (f" — {comment}" if comment else ""))
        now = ASK_EVERY <= 0
        if not now and _ask["timer"] is None:
            _ask["timer"] = threading.Timer(ASK_EVERY, flush_asks)
            _ask["timer"].daemon = True
            _ask["timer"].start()
    if now:
        flush_asks()


_raise = {"items": [], "timer": None}


def raised(why):
    """Поднятые цены — одной сводкой владельцу раз в 10 минут: товар, было → стало."""
    with _ask_lock:
        _raise["items"].append(why.split(": ", 1)[-1])
        now = ASK_EVERY <= 0
        if not now and _raise["timer"] is None:
            _raise["timer"] = threading.Timer(ASK_EVERY, flush_raised)
            _raise["timer"].daemon = True
            _raise["timer"].start()
    if now:
        flush_raised()


def flush_raised():
    with _ask_lock:
        items, _raise["items"], _raise["timer"] = _raise["items"], [], None
    if not items:
        return
    text = (f"📈 Подняли цены до минимальной маржи (WB {WB_RAISE_MARGIN:g} %, Ozon {__import__('mp_calc').MIN_MARGIN:g} %) ({len(items)}):\n" + "\n".join(x[:300] for x in items[:40])
            + ("\n…" if len(items) > 40 else "") + "\n\nОстановить: Заказы → На согласование → «Стоп»")
    oh.notify_bg(lambda: oh.tg("sendMessage", chat_id=oh.OWNER, text=text))


def flush_asks():
    with _ask_lock:
        items, _ask["items"], _ask["timer"] = _ask["items"], [], None
    if not items:
        return
    with db() as d:                      # что уже решено или выполнено за эти минуты — не напоминаем
        open_ = {r[0] for r in d.run("SELECT id FROM agent_req WHERE status='new'", many=True) or []}
    items = [x for x in items if int(x.split(":", 1)[0][2:]) in open_]
    if not items:
        return
    text = (f"🧑‍💼 Менеджер WB/Ozon просит согласовать ({len(items)}):\n" + "\n".join(x[:700] for x in items[:30])
            + ("\n…" if len(items) > 30 else "") + "\n\nСистема AMURA → Заказы → На согласование")
    oh.notify_bg(lambda: oh.tg("sendMessage", chat_id=oh.OWNER, text=text))


GUARD_MARGIN = 10.0    # «блок в автоакциях на 10% маржи… на все карточки и будущие, также и на Озон» (владелец 03.11.2026)


def oz_guard(ch):
    """Ограничение для акций Ozon: min_price = цена для маржи 10 % по калькулятору (в валюте кабинета), включаем его учёт
    в автоакциях. Цену товара не меняем; стоящий min_price выше нашего не снижаем. «Стоп» — не выставляем. → (выставлено, ошибки)."""
    import mp_calc
    if rules()["stop"]:
        return 0, ["нажат «Стоп»"]
    items, cursor = [], ""
    for _ in range(20):
        r = ch.call("/v5/product/info/prices", {"filter": {"visibility": "ALL"}, "cursor": cursor, "limit": 1000})
        res = r if r.get("items") is not None else ch.res(r)
        items += res.get("items") or []
        cursor = res.get("cursor") or ""
        if not cursor or len(res.get("items") or []) < 1000:
            break
    rows, errors, low = [], [], []
    for it in items:
        offer, pr = str(it.get("offer_id") or ""), it.get("price") or {}
        cur = str(pr.get("currency_code") or "KZT").upper()
        price = float(pr.get("price") or 0)
        if not offer or price <= 0:
            continue
        try:
            pid, _ = ms_match(ch, offer)
            if not pid:
                continue
            rate = 1.0 if cur in ("KZT", "398") else (mp_calc.to_kzt(1, cur)[0] or 0)
            if not rate:
                raise ValueError(f"нет курса {cur}")
            gm = goal_margin("ozon_price", ch, offer, GUARD_MARGIN)[0]   # свой порог товара (05.12.2026) — вместо 10 %
            lower, _, err = min_price_for(ch, pid, price * rate, gm)
            if err:
                raise ValueError(err)
            target = round(lower / rate, 2 if cur not in ("KZT", "398") else 0)
            if target > price:                       # цена товара ниже цены для маржи 10 % — Ozon не даст min_price выше цены
                low.append(f"{offer}: цена {pr.get('price')} {cur}, для маржи 10 % — {target:g}")
                target = price
            if float(pr.get("min_price") or 0) >= target:
                continue
            row = {"offer_id": offer, "currency_code": cur, "price": str(pr.get("price")), "min_price": f"{target:g}",
                   "min_price_for_auto_actions_enabled": True}
            if float(pr.get("old_price") or 0) > price:
                row["old_price"] = str(pr.get("old_price"))
            rows.append(row)
        except Exception as e:
            errors.append(f"{offer}: {str(e)[:80]}")
    done = 0
    for k in range(0, len(rows), 100):
        r = ch.call("/v1/product/import/prices", {"prices": rows[k:k + 100]})
        for x in r.get("result") or ch.res(r).get("result") or []:
            if x.get("updated"):
                done += 1
            else:
                errors.append(f"{x.get('offer_id')}: {str(x.get('errors'))[:80]}")
    return done, errors + [f"ниже маржи 10 % (ограничение = цене): {x}" for x in low]


def guard_all():
    """Все магазины Ozon: ограничение для акций по марже 10 % — одной сводкой владельцу."""
    total, errs, names = 0, [], []
    for ch in mpk.channels():
        if not isinstance(ch, mpk.Ozon):
            continue
        try:
            n, e = oz_guard(ch)
        except Exception as ex:
            n, e = 0, [str(getattr(ex, "message", ex))[:200]]
        total += n
        errs += [f"{ch.title}: {x}" for x in e[:5]]
        if n:
            names.append(f"{ch.title} — {n}")
    print("Ограничение для акций Ozon:", total, "; ".join(errs)[:500], flush=True)
    if total and oh.OWNER:
        text = (f"🛡 Ограничение для акций выставлено: {total} товаров ({', '.join(names)}) — минимальная цена для маржи "
                f"{GUARD_MARGIN:g} %, ниже неё Ozon не добавит товар в акции." + (f"\nНе удалось: {len(errs)}" if errs else ""))
        oh.notify_bg(lambda: oh.tg("sendMessage", chat_id=oh.OWNER, text=text))
    return total


def same_in_cabinet(kind, ch, p):
    """Цена (и скидка WB) заявки уже стоит в кабинете — делать нечего."""
    if p.get("price") is None or (kind == "ozon_price" and (p.get("min_price") is not None or any(p.get(k) for k in OZ_AUTO))):
        return False
    buyer, disc, full = cur_price(ch, ident_of(kind, p))
    if kind == "wb_price":
        return abs(full - float(p["price"])) < 1 and (p.get("discount") is None or abs(float(p["discount"]) - disc) < 0.01)
    if p.get("currency_code"):
        return False
    return abs(buyer - float(p["price"])) < 1


SUPERSEDE = {"ozon_card_create": "offer_id", "wb_card_create": "vendorCode"}   # новая карточка: ключ — артикул продавца


def close_superseded():
    """Ждущая «Да» заявка на карточку, если позже такую же (вид, магазин, артикул) уже выполнили другой заявкой, — «неактуальна»:
    иначе «Да» по старой вернёт старую цену (Менеджер WB/Ozon, 06.11.2026). На площадку ничего не отправляем. → сколько закрыто."""
    n = 0
    with db() as d:
        for kind, key in SUPERSEDE.items():
            done = {}
            for rid, shop_, raw in d.run("SELECT id, shop, params FROM agent_req WHERE status='done' AND kind=%s", (kind,), many=True) or []:
                ident = str(json.loads(raw or "{}").get(key) or "").strip().lower()
                if ident:
                    done[(shop_, ident)] = max(done.get((shop_, ident), 0), rid)
            for rid, shop_, raw in d.run("SELECT id, shop, params FROM agent_req WHERE status='new' AND kind=%s", (kind,), many=True) or []:
                ident = str(json.loads(raw or "{}").get(key) or "").strip().lower()
                newer = done.get((shop_, ident), 0)
                if ident and newer > rid:
                    d.run("UPDATE agent_req SET status='rejected', result=%s, decided=%s, who=%s WHERE id=%s AND status='new'",
                          (json.dumps({"note": f"неактуальна: выполнено заявкой № {newer}"}, ensure_ascii=False), time.time(),
                           "система (выполнено другой заявкой)", rid))
                    n += 1
    if n:
        print(f"Заявки на карточки закрыты как выполненные другой заявкой: {n}", flush=True)
    return n


def close_same():
    """Ждущие «Да» заявки на цены: уже стоит в кабинете — «выполнено (уже стоит)»; WB-повышение (при подаче цена в кабинете была
    ниже заявки), где цена в кабинете уже не ниже цены заявки (и больше 0), — «неактуальна» (владелец 04.11.2026: «Да, закрой»; и дальше автоматически). На площадку ничего не уходит,
    владельцу не пишем. Запускается после деплоя и раз в 10 минут."""
    with db() as d:
        rs = d.run("SELECT id, shop, params, kind FROM agent_req WHERE status='new' AND kind IN ('wb_price', 'ozon_price')", many=True) or []
    n = stale = 0
    for rid, key, raw, kind in rs:
        ch = shop(key, mpk.WB if kind == "wb_price" else mpk.Ozon)
        try:
            p = json.loads(raw)
            if ch and same_in_cabinet(kind, ch, p):
                with db() as d:
                    d.run("UPDATE agent_req SET status='done', result=%s, decided=%s, who=%s WHERE id=%s AND status='new'",
                          (json.dumps({"note": "уже стоит: цена в кабинете совпадает с заявкой"}, ensure_ascii=False), time.time(),
                           "система (уже стоит)", rid))
                n += 1
            elif (ch and kind == "wb_price" and p.get("price") is not None and p.get("discount") is None
                  and p.get("_was") is not None and float(p["price"]) > float(p["_was"])):
                # только заявки на повышение (при подаче в кабинете было ниже): у снижения «в кабинете уже не ниже» значит,
                # что заявка как раз актуальна (Менеджер WB/Ozon, 12.12.2026, № 3080); без цены при подаче — не закрываем
                full = cur_price(ch, ident_of(kind, p))[2]
                if full > 0 and full >= float(p["price"]):       # «Да, закрой» (владелец 04.11.2026): в кабинете уже не ниже заявки
                    with db() as d:
                        d.run("UPDATE agent_req SET status='rejected', result=%s, decided=%s, who=%s WHERE id=%s AND status='new'",
                              (json.dumps({"note": f"неактуальна: в кабинете WB уже {round(full)} ₸ ≥ {round(float(p['price']))} ₸ в заявке"},
                                          ensure_ascii=False), time.time(), "система (неактуальна)", rid))
                    stale += 1
            time.sleep(0.7 if kind == "wb_price" else 0)              # лимит WB на чтение цен
        except Exception as e:
            print(f"Цена № {rid} — сверка с кабинетом:", str(e)[:120], flush=True)
    print(f"Заявки на цены закрыты: «уже стоит» — {n}, неактуальные (в кабинете уже не ниже) — {stale}", flush=True)
    try:
        stale += close_superseded()
    except Exception as e:
        print("Заявки на карточки — сверка:", str(e)[:150], flush=True)
    return n + stale


def raise_all(only_wb=False):
    """«Пересчитай все позиции на WB и Ozon, подними к нашей экономике» (владелец 03.11.2026): по всем карточкам WB и Ozon,
    где цена для покупателя ниже минимума для маржи 15 % (с упаковкой), — заявка на подтяжку до минимума (округление вверх
    до …90 ₸). Выполняется правилом подтяжки (только повышение, не выше минимума + 100 ₸); сводка — «📈 Подняли цены».
    only_wb — только WB: каждый день в 9:00 («На вб цены тоже постоянно мониторь, чтобы маржа не падала», владелец 30.11.2026)."""
    import math
    import mp_calc
    if rules()["stop"]:
        return 0, 0
    made = done = 0
    for ch in mpk.channels():
        kind = "wb_price" if isinstance(ch, mpk.WB) else "ozon_price"
        if only_wb and kind != "wb_price":
            continue
        try:
            mp = mpk.mapping(ch)
        except Exception as e:
            print(f"Подтяжка всех {ch.key}:", str(e)[:150], flush=True)
            continue
        idents = sorted({str(x.get("nm")) if kind == "wb_price" else x["offer"] for ref, x in mp["products"].items()
                         if mp["ref"].get(ref) and not x.get("archived") and (x.get("nm") or kind == "ozon_price")})
        for ident in idents:
            time.sleep(2.0 if kind == "wb_price" else 0.7)   # лимит WB «цены и скидки» — 10 запросов за 6 с, на товар их до трёх
            try:
                buyer, disc, full = cur_price(ch, ident)
                if not full:
                    continue
                pid, _ = ms_match(ch, ident)
                m, why_m = goal_margin(kind, ch, ident, WB_RAISE_MARGIN if kind == "wb_price" else mp_calc.MIN_MARGIN)
                sale = why_m == "sale"                                           # распродажа «в ноль» — только не в минус
                lower, _, err = min_price_for(ch, pid, buyer, m) if pid else (None, "", "нет пары")
                if err or not lower or buyer >= lower:
                    continue
                target = int(math.ceil((lower + 10) / 100.0) * 100 - 10)          # …90 ₸, не больше минимума + 100
                if kind == "wb_price":
                    p = {"nmID": int(ident), "price": int(math.ceil(target / (1 - disc / 100)))}
                else:
                    p = {"offer_id": ident, "price": target}
                p = validate(kind, p)
                text = summary(kind, ch, p)
                rid, status, auto, _ = new_request(kind, ch, p, "Распродажа «в ноль»: цена ниже нуля — подтяжка до цены «в ноль» (владелец 30.11.2026)"
                                                   if sale else f"Подтяжка до своего порога маржи товара {m:g} % (владелец 05.12.2026)" if why_m == "item"
                                                   else f"Подтяжка всех карточек до маржи {m:g} % (владелец 03.11 и 01.12.2026)", text)
                made += 1
                done += status == "done"
            except Exception as e:
                msg = str(getattr(e, "message", e))
                if "429" in msg:                                                  # лимит — подождать и не терять товар
                    time.sleep(10)
                print(f"Подтяжка {ch.key} {ident}:", msg[:150], flush=True)
    print(f"Подтяжка всех карточек: заявок {made}, выполнено {done}", flush=True)
    return made, done


def pack_default():
    """Упаковка 500 ₸ за единицу (владелец 03.11.2026) — один раз; дальше владелец меняет сам в настройках расчёта."""
    if setting("mp_pack_default_v1", ""):
        return False
    import mp_calc
    mpk.set_setting(mp_calc.SETTINGS["pack"], "500")
    with db() as d:
        inbox.set_setting(d, "mp_pack_default_v1", "1")
    return True


def recheck_first_prices():
    """Заявки wb_price, ждущие «Да», ещё раз по правилу первой цены (после смены правила) — подходящие выполняем. → сколько."""
    with db() as d:
        rs = d.run("SELECT id, shop, params, kind FROM agent_req WHERE status='new' AND kind IN ('wb_price', 'ozon_price') ORDER BY id",
                   many=True) or []
    done, why_count = 0, {}
    for rid, key, raw, kind in rs:
        ch = shop(key, mpk.WB if kind == "wb_price" else mpk.Ozon)
        if not ch:
            continue
        try:
            p = json.loads(raw)
            ok, why = wb_first_price(ch, p) if kind == "wb_price" else (False, "")
            if not ok and not why:
                ok, why = raise_to_min(kind, ch, p, explain=True)
            if not ok and not why:
                r = rules()
                why = ("нажат «Стоп»" if r["stop"] else "правило «Карточки» выключено" if not r["auto_cards"]
                       else "цена уже стоит" if p.get("price") is not None and not float(p.get("discount") or 0) else "скидка или без цены")
        except Exception as e:
            print(f"Первая цена № {rid}:", str(e)[:200], flush=True)
            continue
        if not ok:
            short = why.split(":")[0][:80]
            why_count[short] = why_count.get(short, 0) + 1
            print(f"Цена № {rid} {p.get('nmID') or p.get('offer_id')}: {why}", flush=True)
        if ok:
            with db() as d:
                d.run("UPDATE agent_req SET summary=summary || %s WHERE id=%s AND status='new'", (f" ({why})", rid))
            if execute(rid, "правило владельца")[0] == "done" and why.startswith("подтяжка"):
                raised(why)
            done += 1
    if why_count:
        print("Цены ждут «Да»:", "; ".join(f"{k} — {v}" for k, v in why_count.items()), flush=True)
    return done


COLS = "id, at, kind, shop, params, summary, comment, status, result, decided, who"


def rows(status=None, limit=100):
    with db() as d:
        q = f"SELECT {COLS} FROM agent_req" + (" WHERE status=%s" if status else "") + " ORDER BY id DESC LIMIT %s"
        out = d.run(q, ((status, limit) if status else (limit,)), many=True) or []
    res = []
    for r in out:
        x = dict(zip(COLS.split(", "), r))
        x["params"] = json.loads(x["params"] or "{}")
        try:
            x["result"] = json.loads(x["result"]) if x["result"] else None
        except ValueError:
            pass
        res.append(x)
    return res


@bp.get("/agent/api/requests")
def list_route():
    log(200)
    return jsonify(ok=True, items=rows(request.args.get("status") or None))


# ---------- цены в коридоре (правило владельца 28.10.2026, по умолчанию выключено) ----------
PRICE_KINDS = ("wb_price", "ozon_price")
PR = {"on": ("agent_price_rule", "0"), "margin": ("agent_price_margin", "20"), "margin_new": ("agent_price_margin_new", "15")}
STEP_PCT, GAP, UP_PCT, NEW_DAYS = 5, 86400, 15, 30
CCOLS = "shop, ident, pid, name, base, base_note, lower, upper, price, margin, calc_at, note, complete, last_change"


def price_rules():
    v = {k: setting(key, dflt) for k, (key, dflt) in PR.items()}
    num = lambda x, d: float(x) if x.replace(".", "", 1).isdigit() else d
    return {"on": v["on"] == "1", "margin": num(v["margin"], 20.0), "margin_new": num(v["margin_new"], 15.0)}


def ident_of(kind, p):
    return str(int(p["nmID"])) if kind == "wb_price" else str(p["offer_id"])


def corr_row(key, ident):
    with db() as d:
        r = d.run(f"SELECT {CCOLS} FROM agent_corridor WHERE shop=%s AND ident=%s", (key, ident), one=True)
    return dict(zip(CCOLS.split(", "), r)) if r else None


def corr_put(key, ident, **f):
    with db() as d:
        if d.run("SELECT 1 FROM agent_corridor WHERE shop=%s AND ident=%s", (key, ident), one=True):
            d.run(f"UPDATE agent_corridor SET {', '.join(k + '=%s' for k in f)} WHERE shop=%s AND ident=%s", (*f.values(), key, ident))
        else:
            d.run(f"INSERT INTO agent_corridor (shop, ident{''.join(', ' + k for k in f)}) VALUES (%s, %s{', %s' * len(f)})", (key, ident, *f.values()))


def price_changed(key, ident):
    corr_put(key, ident, last_change=time.time())


def ms_match(ch, ident):
    """Товар площадки → (id товара МойСклад, ключи для первой продажи: nmID / SKU Ozon).
    Товара нет в сопоставлении, а ему больше 2 минут — пересобираем один раз (карточку могли только что создать)."""
    pid, keys = _ms_match(ch, mpk.mapping(ch), ident)
    v = oh._cache.get(f"mp_map_{ch.key}")
    if not pid and v and time.time() - v[0] > 120:
        oh._cache.pop(f"mp_map_{ch.key}", None)
        pid, keys = _ms_match(ch, mpk.mapping(ch), ident)
    return pid, keys


def _ms_match(ch, mp, ident):
    if isinstance(ch, mpk.WB):
        ref = next((r for r, x in mp["products"].items() if str(x.get("nm")) == ident), None)
        return (mp["ref"].get(ref) if ref else None), [ident]
    ref = next((r for r, x in mp["products"].items() if x.get("offer") == ident), None)
    return mp["offer"].get(ident) or (mp["ref"].get(ref) if ref else None), ((mp["products"].get(ref) or {}).get("skus") or []) if ref else []


def cur_price(ch, ident):
    """Текущая цена для покупателя в кабинете → (цена, скидка продавца %, цена до скидки)."""
    if isinstance(ch, mpk.WB):
        try:
            g = ((ch.req("GET", "discounts-prices", "/api/v2/list/goods/filter", params={"limit": 1, "offset": 0, "filterNmID": int(ident)})
                  .get("data") or {}).get("listGoods") or [{}])[0]
        except mpk.ApiError as e:
            if e.code != 400:
                raise
            # свежая карточка (в т. ч. после склейки moveNm) без цены: WB отвечает 400 «Invalid request parameters»
            # вместо пустого списка — как в калькуляторе (mp_calc.wb_rates), считаем «цены ещё нет» (05.11.2026, #1880)
            print(f"WB цены: nmID {ident} — 400, считаем без цены: {e.message[:120]}", flush=True)
            g = {}
        sz = (g.get("sizes") or [{}])[0]
        return float(sz.get("discountedPrice") or sz.get("price") or 0), float(g.get("discount") or 0), float(sz.get("price") or 0)
    import mp_calc
    r = ch.call("/v5/product/info/prices", {"filter": {"offer_id": [ident], "visibility": "ALL"}, "cursor": "", "limit": 1})
    it = ((r.get("items") or ch.res(r).get("items") or [{}])[0]).get("price") or {}
    v = mp_calc.to_kzt(float(it.get("price") or 0), it.get("currency_code") or "KZT")[0] or 0   # коридор — в ₸
    return v, 0.0, v


def corridor(ch, ident):
    """Пересчёт коридора товара: нижняя — минимальная цена калькулятора для маржи (20 %, товар моложе 30 дней с первой продажи —
    15 %; настройки владельца), верхняя — базовая +15 %. Базовую задаёт владелец, иначе — цена на момент первого расчёта."""
    import mp_calc
    from datetime import timedelta
    pid, keys = ms_match(ch, ident)
    if not pid:
        raise ValueError("товар площадки не связан с товаром МойСклад")
    f = mp_calc.facts(ch)                              # первая продажа — из отчёта реализации WB / транзакций Ozon за 90 дней
    firsts = [x for x in ((f.get("first") or {}).get(str(k)) for k in keys) if x]
    young = bool(firsts) and min(firsts) >= (datetime.now(mpk.ALMATY) - timedelta(days=NEW_DAYS)).strftime("%Y-%m-%d")
    pr = price_rules()                                 # продаж ещё нет или отчёт не загружен — строже: обычная маржа
    margin = pr["margin_new"] if young else pr["margin"]
    prod = mp_calc.product(pid)
    c = mp_calc.channel_calc(ch, pid, prod, dict(mp_calc.settings(), margin=margin))
    price, disc, _ = cur_price(ch, ident)
    old = corr_row(ch.key, ident) or {}
    base, base_note = old.get("base") or 0, old.get("base_note") or ""
    if not base:
        base, base_note = price, f"цена на момент включения правила ({datetime.now(mpk.ALMATY):%d.%m.%Y})"
    lower = c.get("minPrice") if not c.get("error") else None
    missing = [x["label"] for x in c.get("lines") or [] if x.get("sum") is None]
    note = (c.get("error") or "") or (f"маржа {margin:g} %" + (" (товар моложе 30 дней)" if young else "")
                                      + ("; без строк: " + ", ".join(missing) if missing else ""))
    row = {"pid": pid, "name": prod["name"], "base": base, "base_note": base_note, "lower": lower or 0, "upper": round(base * (1 + UP_PCT / 100)),
           "price": price, "margin": margin, "calc_at": time.time(), "note": note, "complete": 1 if (lower and not missing) else 0}
    corr_put(ch.key, ident, **row)
    return dict(row, disc=disc, shop=ch.key, ident=ident, last_change=old.get("last_change") or 0)


WB_ASSUME = {"acquiring": 2.5, "processing": 150}  # % от цены и ₸ за штуку — допущения владельца от 03.11.2026 (до первых продаж)
WB_ASSUME_NOTE = "эквайринг 2,5 %, приёмка и обработка 150 ₸ (допущения владельца от 03.11.2026)"
FIRST_MARGIN = 15.0     # первая цена новой карточки WB — сразу, если не ниже цены для маржи 15 % (минимальная маржа маркетплейсов, mp_calc.MIN_MARGIN)


def min_price_for(ch, pid, price, margin):
    """Минимальная цена для покупателя, ₸, для маржи margin по калькулятору → (минимум, пояснение, ошибка).
    WB без продаж: эквайринг и приёмка — по допущениям владельца (WB_ASSUME); других пустых строк быть не должно."""
    import mp_calc
    c = mp_calc.channel_calc(ch, pid, mp_calc.product(pid), dict(mp_calc.settings(), margin=margin), price_override=price)
    if c.get("error"):
        return None, "", c["error"]
    lower, note = c.get("minPrice"), ""
    gaps = {x["key"] for x in c.get("lines") or [] if x.get("sum") is None}
    if gaps and isinstance(ch, mpk.WB) and gaps <= set(WB_ASSUME):    # продаж ещё нет — приёмка и эквайринг по допущению
        known_pct = sum(x["pct"] for x in c["lines"] if x.get("pct") is not None and x.get("sum") is not None)
        fixed = sum(x["sum"] for x in c["lines"] if x.get("pct") is None and x.get("sum") is not None)
        known_pct += WB_ASSUME["acquiring"] if "acquiring" in gaps else 0
        fixed += WB_ASSUME["processing"] if "processing" in gaps else 0
        den = 1 - (known_pct + margin) / 100
        lower = round(fixed / den) if den > 0 else None
        note = f"; продаж ещё нет — {WB_ASSUME_NOTE}"
        gaps = set()
    if gaps:
        return None, "", "нет строк: " + ", ".join(x["label"] for x in c["lines"] if x["key"] in gaps)
    if not lower:
        return None, "", "минимальная цена не посчитана"
    return lower, note, ""


WB_RAISE_MARGIN = 10.0  # подтяжка WB (ежедневная и правило) — до маржи 10 % («поднять до 10–15 % маржи», владелец 01.12.2026); Ozon — 15 %
RAISE_SLACK = 100       # подтяжка до минимума для маржи 15 % — не выше минимума больше чем на 100 ₸ (слово владельца 03.11.2026)


def raise_to_min(kind, ch, p, explain=False):
    """«Сам подними без моего да все карточки на 15% маржи» (владелец 03.11.2026): WB, Ozon KZ и Ozon RU, только повышение,
    новая цена для покупателя не выше минимума для маржи 15 % + 100 ₸, скидку и автоакции не трогаем; «Стоп» выключает.
    → (можно ли, почему); ("", "") — правило к заявке не относится."""
    import mp_calc
    no = lambda why: (False, f"не подтяжка: {why}" if explain else "")   # noqa: E731
    if rules()["stop"] or p.get("price") is None:
        return no("«Стоп» или нет цены")
    if kind == "wb_price":
        if not isinstance(ch, mpk.WB):
            return no("не WB")
    elif p.get("min_price") is not None or any(p.get(k) for k in OZ_AUTO):   # Ozon KZ и RU («на все карточки», 03.11.2026)
        return no("min_price или автоакции")
    ident = ident_of(kind, p)
    buyer, disc, full = cur_price(ch, ident)
    if not full:
        return no("цены ещё нет")                          # это первая цена, у неё своё правило
    if kind == "wb_price" and p.get("discount") is not None and float(p["discount"]) != disc:
        return no(f"меняется скидка {disc:g} → {float(p['discount']):g} %")   # та же скидка — не смена
    if kind == "wb_price":
        new = float(p["price"]) * (1 - disc / 100)
    else:
        new = float(p["price"]) if not p.get("currency_code") else (mp_calc.to_kzt(float(p["price"]), p["currency_code"])[0] or 0)
    if new <= buyer:
        return no(f"не повышение: сейчас {round(buyer)} ₸, в заявке {round(new)} ₸")
    pid, _ = ms_match(ch, ident)
    if not pid:
        return False, f"подтяжка до маржи {WB_RAISE_MARGIN if kind == 'wb_price' else mp_calc.MIN_MARGIN:g} %: товар не связан с МойСклад — через «Да»"
    m, why_m = goal_margin(kind, ch, ident, WB_RAISE_MARGIN if kind == "wb_price" else mp_calc.MIN_MARGIN)
    sale = why_m == "sale"                                            # распродажа «в ноль» (30.11) или свой порог товара (05.12)
    goal = "цены «в ноль» (распродажа)" if sale else f"маржи {m:g} %" + (" (свой порог товара)" if why_m == "item" else "")
    lower, note, err = min_price_for(ch, pid, new, m)
    if err:
        return False, f"подтяжка до {goal}: расчёт неполный ({err}) — через «Да»"
    if new > lower + RAISE_SLACK:
        return False, f"выше {'цены «в ноль»' if sale else f'минимума для маржи {m:g} %'} ({round(lower)} ₸) больше чем на {RAISE_SLACK} ₸ — через «Да»"
    name = mp_calc.product(pid).get("name") or ident
    return True, f"подтяжка до {goal}: {name} — было {round(buyer)} ₸ → стало {round(new)} ₸ (минимум {round(lower)} ₸{note})"


def wb_first_price(ch, p):
    """Первая цена новой карточки WB без «Да»: правило «Карточки» включено, в кабинете цены ещё нет (0), скидку не трогаем,
    цена не ниже минимальной цены калькулятора для маржи 15 % и все строки расчёта есть. → (можно ли, почему)."""
    r = rules()
    if not r["auto_cards"] or r["stop"] or p.get("price") is None or float(p.get("discount") or 0):
        return False, ""
    nm = str(int(p["nmID"]))
    if cur_price(ch, nm)[2] > 0:
        return False, ""                                   # цена уже стоит — дальше обычные правила (коридор или «Да»)
    import mp_calc
    pid, _ = ms_match(ch, nm)
    if not pid:
        return False, "первая цена: товар не связан с МойСклад — через «Да»"
    lower, note, err = min_price_for(ch, pid, float(p["price"]), FIRST_MARGIN)
    if err:
        return False, f"первая цена: расчёт неполный ({err}) — через «Да»"
    if float(p["price"]) < lower:
        return False, f"первая цена ниже маржи {FIRST_MARGIN:g} %: минимум {round(lower)} ₸{note} — через «Да»"
    return True, f"первая цена новой карточки, не ниже маржи {FIRST_MARGIN:g} % (минимум {round(lower)} ₸{note})"


def price_auto(kind, ch, p):
    """Цена без «Да», если правило включено, цена внутри коридора, шаг не больше 5 % и цену не меняли сутки. → (можно ли, почему)."""
    if not price_rules()["on"]:
        return False, ""
    if rules()["stop"]:
        return False, "автоматическое остановлено"
    if kind == "ozon_price" and (p.get("price") is None or p.get("min_price") is not None or any(p.get(k) for k in OZ_AUTO)):
        return False, "минимальная цена и автоакции — через «Да»"
    ident = ident_of(kind, p)
    c = corridor(ch, ident)
    if kind == "wb_price":
        if p.get("price") is None or (p.get("discount") is not None and float(p["discount"]) != c["disc"]):
            return False, "меняется скидка — через «Да»"
        new = float(p["price"]) * (1 - c["disc"] / 100)
    else:
        import mp_calc
        new = float(p["price"]) if not p.get("currency_code") else (mp_calc.to_kzt(float(p["price"]), p["currency_code"])[0] or 0)
    if not c["complete"]:
        return False, f"нижняя граница неполная ({c['note']}) — через «Да»"
    if new < c["lower"]:
        return False, f"ниже коридора: минимум {round(c['lower'])} ₸"
    if new > c["upper"]:
        return False, f"выше коридора: максимум {round(c['upper'])} ₸"
    step = abs(new - c["price"]) / c["price"] * 100 if c["price"] else 100
    if step > STEP_PCT:
        return False, f"шаг {step:.1f} % — больше {STEP_PCT} %"
    if 0 <= time.time() - (c["last_change"] or 0) < GAP:
        return False, "цену этого товара меняли меньше суток назад"
    return True, f"в коридоре {round(c['lower'])}–{round(c['upper'])} ₸, шаг {step:.1f} %"


def recheck_corridors():
    """Раз в день: нижняя граница выросла выше текущей цены — заявка на повышение владельцу на «Да» (сами не поднимаем)."""
    if not price_rules()["on"]:
        return 0
    with db() as d:
        items = d.run("SELECT shop, ident FROM agent_corridor", many=True) or []
    made = 0
    for key, ident in items:
        ch = shop(key)
        if not ch:
            continue
        try:
            c = corridor(ch, ident)
        except (mpk.ApiError, ValueError) as e:
            print(f"Коридор {key} {ident}:", str(e)[:200], flush=True)
            continue
        if not c["lower"] or c["lower"] <= c["price"]:
            continue
        kind = "wb_price" if isinstance(ch, mpk.WB) else "ozon_price"
        with db() as d:
            open_ = [r for r in d.run("SELECT params FROM agent_req WHERE status='new' AND kind=%s AND shop=%s", (kind, key), many=True) or []
                     if ident_of(kind, json.loads(r[0])) == ident]
        if open_:
            continue
        import math
        p = ({"nmID": int(ident), "price": int(math.ceil(c["lower"] / (1 - c["disc"] / 100)))} if kind == "wb_price"
             else {"offer_id": ident, "price": int(math.ceil(c["lower"]))})
        text = summary(kind, ch, p) + f" — нижняя граница коридора {round(c['lower'])} ₸ выше текущей цены {round(c['price'])} ₸"
        with db() as d:
            rid = d.run("INSERT INTO agent_req (at, kind, shop, params, summary, comment, status, result, decided, who) "
                        "VALUES (%s, %s, %s, %s, %s, %s, 'new', '', 0, '')",
                        (time.time(), kind, key, json.dumps(p, ensure_ascii=False), text, "пересчёт коридора: ставки и себестоимость изменились"),
                        ins=True)
        oh.notify_bg(lambda rid=rid, text=text: oh.tg("sendMessage", chat_id=oh.OWNER,
                                                      text=f"📈 Нужно поднять цену (№ {rid}):\n{text}\n\nСистема AMURA → Заказы → На согласование"))
        made += 1
    return made


# ---------- система AMURA: владелец ----------
def _owner():
    import admin
    me = admin.who()
    if not me:
        return jsonify(ok=False, error="Войдите заново"), 401
    if me["role"] != "owner":
        return jsonify(ok=False, error="Только владелец"), 403
    if not modules.enabled("agent"):
        return jsonify(ok=False, error="Модуль выключен"), 404
    return None


@bp.get("/admin/api/agent")
def owner_view():
    err = _owner()
    if err:
        return err
    with db() as d:
        lg = d.run("SELECT at, ip, method, path, args, status FROM agent_log ORDER BY id DESC LIMIT 100", many=True) or []
    return jsonify(ok=True, items=rows(request.args.get("status") or None), rules=rules(),
                   wbShops=[{"key": c.key, "title": c.title} for c in mpk.channels() if isinstance(c, mpk.WB)],
                   shops=[{"key": c.key, "title": c.title, "wb": isinstance(c, mpk.WB)} for c in mpk.channels() if c.keys_set()],
                   priceRules=price_rules(), corridor=corr_rows(), floors=floor_rows(), floorWatch=watch_state(),
                   token=bool(os.environ.get("MP_AGENT_TOKEN", "").strip()),
                   log=[dict(zip(("at", "ip", "method", "path", "args", "status"), r)) for r in lg])


@bp.post("/admin/api/agent/<int:rid>")
def decide(rid):
    err = _owner()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    with db() as d:
        row = d.run("SELECT status, kind, params FROM agent_req WHERE id=%s", (rid,), one=True)
    if not row:
        return jsonify(ok=False, error="Нет такой заявки"), 404
    if row[0] != "new":
        return jsonify(ok=False, error="Заявка уже решена"), 409
    if b.get("decision") == "no":
        with db() as d:
            d.run("UPDATE agent_req SET status='rejected', decided=%s, who='владелец' WHERE id=%s", (time.time(), rid))
        return jsonify(ok=True, status="rejected")
    if b.get("decision") != "yes":
        return jsonify(ok=False, error="decision — yes или no"), 400
    if b.get("text") and row[1].endswith("_answer"):                  # владелец поправил текст ответа
        p = json.loads(row[2])
        p["text"] = b["text"]
        try:
            p = validate(row[1], p)
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
        with db() as d:
            d.run("UPDATE agent_req SET params=%s WHERE id=%s", (json.dumps(p, ensure_ascii=False), rid))
    status, res = execute(rid, "владелец")
    return jsonify(ok=True, status=status, result=res)


def watch_state():
    try:
        return json.loads(setting("agent_floor_watch", "") or "null")
    except ValueError:
        return None


@bp.get("/agent/api/margins")
def margins_route():
    """Свои пороги маржи товаров (магазин → [{id, margin}])."""
    log(200, "margins")
    return jsonify(ok=True, margins={k: [{"id": i, "margin": m} for i, m in sorted(v.items())] for k, v in item_margins().items()})


@bp.get("/agent/api/clearance")
def clearance_route():
    """Распродажа WB «в ноль»: какие артикулы в списке (магазин → [{nmID, since}])."""
    log(200, "clearance")
    return jsonify(ok=True, clearance={k: [{"nmID": int(nm), "since": at} for nm, at in sorted(v.items())] for k, v in clearance().items()})


@bp.get("/agent/api/floor")
def floor_route():
    log(200, "floor")
    return jsonify(ok=True, floors=floor_rows(), watch=watch_state())


@bp.post("/admin/api/agent/floor")
def set_floor():
    """Владелец сам задаёт «Мин. цену в акциях» (₸; 0 — снять)."""
    err = _owner()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    ch = shop(b.get("shop"))
    try:
        v = round(float(b.get("floor") or 0))
        if not ch or not str(b.get("id") or "").strip() or v < 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Магазин, товар (nmID или артикул Ozon) и цена ≥ 0"), 400
    floor_set(ch, b["id"], v, "владелец")
    return jsonify(ok=True, floors=floor_rows())


@bp.post("/admin/api/agent/floor-watch")
def run_floor_watch():
    err = _owner()
    if err:
        return err
    found, errors = floor_watch()
    return jsonify(ok=True, floorWatch=watch_state())


@bp.post("/admin/api/agent/rules")
def set_rules():
    err = _owner()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    wb = {c.key for c in mpk.channels() if isinstance(c, mpk.WB)}
    with inbox.db() as d:
        for k in ("auto_reviews", "auto_questions", "auto_bids", "stop"):
            if k in b:
                inbox.set_setting(d, SET[k], "1" if b[k] else "0")
        for key, v in (b.get("budgets") or {}).items():
            if key not in wb:
                return jsonify(ok=False, error="Нет такого магазина WB"), 400
            try:
                v = max(0, int(v or 0))
            except (TypeError, ValueError):
                return jsonify(ok=False, error="Бюджет — целое число ₸"), 400
            inbox.set_setting(d, f"agent_bid_budget_{key}", str(v))
    return jsonify(ok=True, rules=rules())


# ---------- сводка владельцу раз в день: что сделано без «Да» ----------
DIGEST_HOUR = 21                                     # по Алматы


def digest(now=None):
    """Сообщение владельцу: заявки, выполненные по правилам за последние сутки. Пусто — ничего не шлём."""
    now = now or time.time()
    with db() as d:
        got = d.run("SELECT id, summary, status FROM agent_req WHERE who='правило владельца' AND decided>=%s ORDER BY id",
                    (now - 86400,), many=True) or []
    if not got:
        return ""
    lines = [f"№ {i} {'✓' if st == 'done' else '✗'} {sm[:300]}" for i, sm, st in got]
    return (f"🧑‍💼 Менеджер WB/Ozon без согласования за сутки ({len(got)}):\n" + "\n".join(lines[:40])
            + ("\n…" if len(lines) > 40 else "") + "\n\nОстановить всё автоматическое: Заказы → На согласование → «Стоп»")


def _digest_loop():
    try:
        time.sleep(90)                       # после деплоя: ждущие первые цены WB — по новому правилу
        if modules.enabled("agent"):
            pack_default()
            try:                                     # проверка себестоимости по приёмкам (Хиро, 03.11.2026) — в журнал
                import mp_calc
                for code in ("00890", "00988", "00615"):
                    pid = next((i["id"] for i in oh.panel_catalog().values() if str(i.get("code")) == code), None)
                    p = mp_calc.product(pid) if pid else {}
                    print(f"Себестоимость {code}: {p.get('cost')} ₸ — {p.get('costNote', 'нет товара')}", flush=True)
            except Exception as e:
                print("Себестоимость, проверка:", str(e)[:150], flush=True)
            close_same()
            print("Цены выполнены по правилу (первая цена, подтяжка до 15 %):", recheck_first_prices(), flush=True)
            if not setting("agent_raise_all_v2", ""):                     # один раз: все карточки — к марже 15 % с упаковкой
                raise_all()                                                # (v2 — с себестоимостью по приёмкам; отметка — после
                with db() as d:                                            # прохода, чтобы перезапуск сервера его не обрывал)
                    inbox.set_setting(d, "agent_raise_all_v2", "1")
            guard_all()
    except Exception as e:
        print("Первые цены WB:", str(e)[:200], flush=True)
    while True:
        time.sleep(600)
        try:
            if modules.enabled("agent"):
                close_same()                         # раз в 10 минут: заявки на цены, которые уже неактуальны
        except Exception as e:
            print("Закрытие неактуальных заявок:", str(e)[:200], flush=True)
        try:
            from datetime import datetime
            t = datetime.now(mpk.ALMATY)
            day = t.strftime("%Y-%m-%d")
            if t.hour >= 9 and modules.enabled("agent") and setting("agent_recheck_day", "") != day:
                with inbox.db() as d:
                    inbox.set_setting(d, "agent_recheck_day", day)
                recheck_corridors()
                try:
                    guard_all()                      # новые карточки Ozon — ограничение для акций раз в сутки
                except Exception as e:
                    print("Ограничение для акций:", str(e)[:200], flush=True)
                try:
                    floor_watch()
                except Exception as e:
                    print("Сторож акций:", str(e)[:200], flush=True)
                try:
                    raise_all(only_wb=True)          # WB — к марже 10 % каждый день (владелец 30.11 и 01.12.2026); Ozon — через «Да»
                except Exception as e:
                    print("Подтяжка WB:", str(e)[:200], flush=True)
            if t.hour >= DIGEST_HOUR and modules.enabled("agent") and setting("agent_digest_day", "") != day:
                text = digest()
                with inbox.db() as d:
                    inbox.set_setting(d, "agent_digest_day", day)
                if text:
                    oh.tg("sendMessage", chat_id=oh.OWNER, text=text)
        except Exception as e:
            print("Сводка менеджера:", str(e)[:200], flush=True)


if os.environ.get("PORT"):
    import bg
    bg.start(_digest_loop)


def corr_rows():
    with db() as d:
        rs = d.run(f"SELECT {CCOLS} FROM agent_corridor ORDER BY shop, name", many=True) or []
    return [dict(zip(CCOLS.split(", "), r)) for r in rs]


@bp.post("/admin/api/agent/price-rules")
def set_price_rules():
    err = _owner()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    with inbox.db() as d:
        if "on" in b:
            inbox.set_setting(d, PR["on"][0], "1" if b["on"] else "0")
        for k in ("margin", "margin_new"):
            if k in b:
                try:
                    v = float(b[k])
                except (TypeError, ValueError):
                    return jsonify(ok=False, error="Маржа — числом, %"), 400
                if not 0 <= v < 90:
                    return jsonify(ok=False, error="Маржа — от 0 до 89 %"), 400
                inbox.set_setting(d, PR[k][0], f"{v:g}")
    return jsonify(ok=True, priceRules=price_rules())


@bp.post("/admin/api/agent/corridor")
def set_corridor():
    """Добавить товар в коридор / задать базовую цену / пересчитать: {shop, ident (nmID WB или offer_id Ozon), base?}."""
    err = _owner()
    if err:
        return err
    b = request.get_json(silent=True) or {}
    ch, ident = shop(str(b.get("shop") or "")), str(b.get("ident") or "").strip()
    if not ch or not ident:
        return jsonify(ok=False, error="Укажите магазин и артикул (WB — nmID, Ozon — артикул продавца)"), 400
    if b.get("base") not in (None, ""):
        try:
            base = max(0.0, float(b["base"]))
        except (TypeError, ValueError):
            return jsonify(ok=False, error="Базовая цена — числом, ₸"), 400
        corr_put(ch.key, ident, base=base, base_note="задана владельцем" if base else "")
    try:
        row = corridor(ch, ident)
    except (mpk.ApiError, ValueError) as e:
        return jsonify(ok=False, error=getattr(e, "message", str(e))), 400
    return jsonify(ok=True, row=row)


@bp.post("/admin/api/agent/<int:rid>/revert")
def revert(rid):
    """«Вернуть как было» для изменения карточки WB: прежние значения тронутых полей (сохранены в ответе заявки) — обратно."""
    err = _owner()
    if err:
        return err
    with db() as d:
        row = d.run("SELECT kind, shop, status, result FROM agent_req WHERE id=%s", (rid,), one=True)
    if not row or row[0] not in ("wb_card_update", "wb_card_trash", "wb_card_media", "ozon_card_update") or row[2] != "done":
        return jsonify(ok=False, error="Вернуть можно только выполненное изменение карточки или перенос в корзину"), 400
    res = json.loads(row[3] or "{}")
    if res.get("reverted"):
        return jsonify(ok=False, error=f"Уже возвращено (заявка № {res['reverted']})"), 409
    ch = shop(row[1], mpk.Ozon if row[0] == "ozon_card_update" else mpk.WB)
    if row[0] == "ozon_card_update":
        p = {"offer_id": res.get("offer_id"), "attributes": (res.get("before") or {}).get("attributes") or [], "_restore": True}
        what, enough = f"вернуть характеристики как было — {p['offer_id']}", bool(p["attributes"])
    elif row[0] == "wb_card_trash":
        p = {"nmIDs": res.get("nmIDs") or [], "_recover": True}
        what = f"вернуть из корзины — nmID {', '.join(map(str, p['nmIDs']))[:200]}"
        enough = bool(p["nmIDs"])
    elif row[0] == "wb_card_media":
        p = {"nmID": res.get("nmID"), "photos": res.get("before") or [], "_restore": True}
        what, enough = f"вернуть прежние фото — nmID {p['nmID']}", bool(p["photos"])
    else:
        before = res.get("before") or {}
        p = {"nmID": res.get("nmID"), "_restore": True, **{k: v for k, v in before.items() if v not in (None, {})}}
        what, enough = f"вернуть карточку как было — nmID {p['nmID']}", len(p) > 2
    if not ch or not enough:
        return jsonify(ok=False, error="Нечего возвращать или у магазина нет ключа"), 400
    with db() as d:
        nid = d.run("INSERT INTO agent_req (at, kind, shop, params, summary, comment, status, result, decided, who) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 'new', '', 0, '')",
                    (time.time(), row[0], ch.key, json.dumps(p, ensure_ascii=False), f"{ch.title}: {what}", f"откат заявки № {rid}"), ins=True)
    status, out = execute(nid, "владелец (откат)")
    if status == "done":
        res["reverted"] = nid
        with db() as d:
            d.run("UPDATE agent_req SET result=%s WHERE id=%s", (json.dumps(res, ensure_ascii=False, default=str), rid))
    return jsonify(ok=status == "done", id=nid, status=status, result=out, **({} if status == "done" else {"error": "WB не принял откат"}))


# ---------- реальная стоимость доставки (Хиро / Аналитик, 07.11.2026) — только расчёт, ничего не заказывает ----------
@bp.get("/agent/api/report/delivery_estimate")
def delivery_estimate_report():
    """Последний расчёт dlv_estimate: Яндекс Алматы, СДЭК пункт и дверь, 0,5 и 1,5 кг (ср / медиана / p90, ₸).
    ?run=1 — пересчитать в фоне (цены у Яндекса и СДЭК только запрашиваются, заказов нет). Адреса клиентов не отдаём."""
    import re as _re
    import delivery_estimate
    started = delivery_estimate.run_bg() if request.args.get("run") == "1" else False
    out = delivery_estimate.last()
    r = dict(out.get("result") or {})
    if r.get("errors"):
        r["errors"] = [_re.sub(r"«[^»]*»", "«…»", e) if e.startswith("Яндекс") else e for e in r["errors"]]
    log(200, "delivery_estimate" + (" run" if started else ""))
    return jsonify(ok=True, running=out.get("running"), started=started, result=r or None)


# ---------- габариты для расчёта коробок S/M/L (Аналитик, слово владельца 03.11.2026) — только чтение, без ПД ----------
@bp.get("/agent/api/report/dims")
def dims_report():
    """Все товары в наличии: код, название, габариты и вес — из МойСклад (Вес, Объём, «Ширина/Высота/Глубина, см»),
    из карточек WB (dimensions, см и кг) и Ozon (depth/width/height в мм, weight в г); тариф WB «короб» по складу кабинета
    и логистика Ozon FBS по 5 товарам разного объёма. Ничего не меняет."""
    import delivery
    import mp_calc
    cat = {i["id"]: i for i in oh.live(max_age=300)["items"]}           # товары в наличии
    ms = {}
    for off in range(0, 5000, 1000):
        rows = oh.ms("GET", "/entity/product", params={"limit": 1000, "offset": off}, timeout=30).get("rows") or []
        for r in rows:
            if r.get("id") in cat:
                at = {a.get("name"): a.get("value") for a in r.get("attributes") or []}
                ms[r["id"]] = {"weight_kg": r.get("weight") or None, "volume_l": r.get("volume") or None,
                               **{k: at.get(n) for k, n in zip(("w_cm", "h_cm", "d_cm"), delivery.DIM_ATTRS)}}
        if len(rows) < 1000:
            break
    out = {i: {"code": c.get("code", ""), "name": c.get("name", ""), "qty": c.get("qty"), "ms": ms.get(i) or {}} for i, c in cat.items()}
    shops, extra = {}, {}
    for ch in mpk.channels():
        try:
            mp = mpk.mapping(ch)
        except Exception as e:
            shops[ch.key] = f"ошибка: {str(e)[:150]}"
            continue
        if isinstance(ch, mpk.WB):
            for ref, x in mp["products"].items():
                pid = mp["ref"].get(ref)
                if pid in out:
                    d = x.get("dims") or {}
                    out[pid][ch.key] = {"nmID": x.get("nm"), "l_cm": d.get("length"), "w_cm": d.get("width"), "h_cm": d.get("height"),
                                        "weight_kg": d.get("weightBrutto")}
            try:
                extra[ch.key] = {"box_tariff": mp_calc.wb_box(ch)}
            except Exception as e:
                extra[ch.key] = {"box_tariff": f"ошибка: {str(e)[:150]}"}
        else:
            offers = {x["offer"]: mp["ref"].get(ref) for ref, x in mp["products"].items() if mp["ref"].get(ref) in out}
            last = ""
            for _ in range(10):
                r = ch.call("/v4/product/info/attributes", {"filter": {"visibility": "ALL"}, "limit": 1000, "last_id": last})
                res = r if r.get("result") is not None else ch.res(r)
                for it in res.get("result") or []:
                    pid = offers.get(str(it.get("offer_id") or ""))
                    if pid:
                        out[pid][ch.key] = {"offer_id": it.get("offer_id"), "depth": it.get("depth"), "width": it.get("width"),
                                            "height": it.get("height"), "dimension_unit": it.get("dimension_unit"),
                                            "weight": it.get("weight"), "weight_unit": it.get("weight_unit")}
                last = res.get("last_id") or ""
                if not last or len(res.get("result") or []) < 1000:
                    break
            sample = sorted((v[ch.key] for v in out.values() if v.get(ch.key) and v[ch.key].get("depth")),
                            key=lambda d: float(d["depth"] or 0) * float(d["width"] or 0) * float(d["height"] or 0))
            pick = [sample[int(k * (len(sample) - 1) / 4)] for k in range(5)] if len(sample) >= 5 else sample
            logi = []
            for d in pick:
                try:
                    pr = ch.call("/v5/product/info/prices", {"filter": {"offer_id": [d["offer_id"]], "visibility": "ALL"}, "cursor": "", "limit": 1})
                    it = ((pr.get("items") or ch.res(pr).get("items") or [{}])[0])
                    c = it.get("commissions") or {}
                    logi.append({**d, "currency": (it.get("price") or {}).get("currency_code"),
                                 **{k: c.get(k) for k in ("fbs_first_mile_max_amount", "fbs_direct_flow_trans_max_amount",
                                                          "fbs_deliv_to_customer_amount", "sales_percent_fbs")}})
                except Exception as e:
                    logi.append({**d, "error": str(e)[:150]})
            extra[ch.key] = {"fbs_logistics_sample": logi}
        shops[ch.key] = ch.title
    log(200, f"dims {len(out)}")
    return jsonify(ok=True, shops=shops, items=list(out.values()), tariffs=extra,
                   units={"ms": "вес кг, объём л, ШВГ см", "wb": "см, кг", "ozon": "dimension_unit / weight_unit"})
