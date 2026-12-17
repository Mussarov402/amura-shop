"""Приём заказов с сайта AMURA (сервис amura-shop-api на Render, см. app.py).

Подключение (уже сделано в app.py):
    from order_hook import bp as order_bp
    app.register_blueprint(order_bp)

Маршруты:
    GET  /catalog                  — живой каталог для сайта (МойСклад, кэш 150 сек).
                                     Всем — розничная цена; оптовику (вошёл в «Я», тег «опт» в МойСклад) — опт / от 10 шт / короб
    POST /order                    — заказ с сайта → МойСклад + Telegram владельцу + ссылка на PDF
    GET  /order/<номер>/pdf?t=...  — PDF-накладная (по подписанной ссылке)
    POST /tg/<TG_WEBHOOK_SECRET>   — вебхук бота заказов: /start <номер>_<подпись> → бот шлёт PDF

Переменные окружения:
    MS_TOKEN            токен МойСклад
    MOBIZON_API_KEY     ключ API mobizon.kz (вход по SMS)
    MOBIZON_FROM        имя отправителя SMS (необязательно)
    SMS_DAILY_LIMIT     максимум SMS в день (по умолчанию 300)
    ORDER_BOT_TOKEN     токен бота заказов (отдельный бот, напр. @amura_orders_bot)
    OWNER_CHAT_ID       chat_id владельца в Telegram
    MANAGER_CHAT_IDS    chat_id менеджеров через запятую (получают уведомления по клиентам; узнать: написать боту /id)
    TG_WEBHOOK_SECRET   случайная строка для адреса вебхука
    ORDER_SECRET        случайная строка для подписи ссылок на PDF
    PUBLIC_URL          https://api.amura.kz   (свой домен — переезд сервера без смены адресов вебхуков)
    SITE_URL            https://amura.kz   (адрес файлов сайта: img/index.json, catalog.json, фото; старый github.io — тоже amura.kz)
    WHOLESALE_TAG       тег контрагента в МойСклад, открывающий оптовые цены (по умолчанию «опт»)
"""
import bg
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, Response, jsonify, request

from pricebox import unseal
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

API = "https://api.moysklad.ru/api/remap/1.2"
MS_TOKEN = os.environ.get("MS_TOKEN", "")
BOT = os.environ.get("ORDER_BOT_TOKEN", "")
OWNER = os.environ.get("OWNER_CHAT_ID", "")
MANAGERS = [x.strip() for x in os.environ.get("MANAGER_CHAT_IDS", "").replace(";", ",").split(",") if x.strip() and x.strip() != OWNER]
HOOK_SECRET = os.environ.get("TG_WEBHOOK_SECRET", "")
ORDER_SECRET = os.environ.get("ORDER_SECRET", "").encode()
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
DEFAULT_API = "https://api.amura.kz"
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
if "github.io" in SITE_URL:       # репозиторий закрыт, GitHub Pages выключен (07.12.2026) — файлы сайта на amura.kz
    SITE_URL = "https://amura.kz"
OPT_URL = "https://opt.amura.kz"   # адрес оптового сайта для клиентов (SITE_URL — технический адрес файлов на GitHub Pages)
RTL_URL = "https://amura.kz"

TIER_MID = 10                  # цена типа «От 10шт» действует от 10 шт
LIVE_TTL = 90                  # сек: как часто сервер перечитывает МойСклад для сайта (оприходованный товар — на сайте за 2–4 минуты)
PRICE_RTL, PRICE_OPT, PRICE_MID, PRICE_BOX = "Розничная цена", "Оптовая цена", ("От 10шт",), "Короб"
WHOLESALE_TAG = os.environ.get("WHOLESALE_TAG", "опт").strip().lower()
RETAIL_SOURCE = "с розничного сайта"   # «Заказ с розничного сайта» в описании — по нему панель отделяет розничные заказы
RETAIL_MARK = "Заказ " + RETAIL_SOURCE
PUBLIC_WHOLESALE = os.environ.get("PRICE_MODE", "opt") == "opt"   # opt — опт видят все; retail — всем розница, опт по тегу
LOADER_CODE = "00308"          # «Услуга грузчика» (товар в МойСклад)
LOADER_PRICE = 1000
FEE_RATE = 0.0095
FEE_NAME = "Комиссия банка"
SHIPPING = {
    "kamaz": ("КАМАЗ", True), "rail": ("ЖД", True), "avia": ("Авиа", True),
    "kazpost": ("Казпочта", False), "courier": ("Курьер по городу", False), "pickup": ("Самовывоз", False),
    "cdek": ("СДЭК", False), "express": ("Срочный курьер", False),
}
RETAIL_SHIPPING = ("courier", "cdek", "pickup", "express")   # что из этого доступно — по городу (checkout.allowed)   # розничный сайт: без КАМАЗа, ЖД, авиа и Казпочты
RETAIL_TAG = "розница"   # метка покупателя в МойСклад: заходил или заказывал на розничном сайте (панель → Клиенты → «Розница»)
ALMATY = timezone(timedelta(hours=5))

bp = Blueprint("orders", __name__)
S = requests.Session()
S.headers.update({"Authorization": f"Bearer {MS_TOKEN}", "Accept-Encoding": "gzip",
                  "Content-Type": "application/json",
                  "Connection": "close"})   # без «залежавшихся» соединений: на них запрос висит до таймаута

_here = os.path.dirname(os.path.abspath(__file__))
pdfmetrics.registerFont(TTFont("DV", os.path.join(_here, "fonts", "DejaVuSans.ttf")))
pdfmetrics.registerFont(TTFont("DVB", os.path.join(_here, "fonts", "DejaVuSans-Bold.ttf")))
pdfmetrics.registerFontFamily("DV", normal="DV", bold="DVB", italic="DV", boldItalic="DVB")


# ---------- helpers ----------
def fmt(n):
    return f"{int(round(n)):,}".replace(",", " ")


def sign(number):
    return hmac.new(ORDER_SECRET, str(number).encode(), hashlib.sha256).hexdigest()[:12]


MS_PARALLEL = threading.BoundedSemaphore(int(os.environ.get("MS_PARALLEL", "4")))   # МойСклад: не больше 5 запросов одновременно


def ms(method, path, **kw):
    url = path if path.startswith("http") else API + path
    tmo = kw.pop("timeout", 30)
    for attempt in range(5):
        t0 = time.time()
        try:
            with MS_PARALLEL:              # при наплыве заказов запросы ждут очереди, а не получают отказ МойСклад
                r = S.request(method, url, timeout=(10, tmo), **kw)
        except requests.RequestException as e:
            print(f"МойСклад {method} {path[:60]} — нет ответа за {time.time() - t0:.0f} с: {e.__class__.__name__}", flush=True)
            if attempt >= 2 or method != "GET":   # запись не повторяем вслепую: МойСклад мог её уже принять (так появлялись дубли)
                raise
            time.sleep(2)
            continue
        if time.time() - t0 > 5:
            print(f"МойСклад {method} {path[:60]} — {time.time() - t0:.1f} с, {len(r.content)} байт", flush=True)
        if r.status_code == 429:           # лимит МойСклад: запрос не выполнен, повтор безопасен и для записи
            wait = int(r.headers.get("X-Lognex-Retry-TimeInterval", 0) or 0) / 1000
            time.sleep(max(wait, 0.5 * (attempt + 1)))
            continue
        if r.status_code >= 500:
            if method != "GET":            # запись могла пройти — пусть вызывающий проверит (заказ ищется по externalCode)
                raise requests.HTTPError(f"МойСклад {r.status_code}", response=r)
            if attempt >= 2:
                break
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"МойСклад {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}
    raise RuntimeError("МойСклад не отвечает")


PAY_MESSAGE_DEFAULT = """💳 Реквизиты для оплаты

Kaspi.kz:
Переводом на номер:
+7 776 632 2485
Айша М.

После оплаты пришлите, пожалуйста, чек сюда"""


def pay_text():
    """Сообщение с реквизитами — бот шлёт его клиенту сразу после накладной. Текст можно заменить переменной PAY_MESSAGE."""
    try:
        import admin
        saved = admin.pay_text_saved()       # текст из панели управления
    except Exception:
        saved = ""
    return saved or os.environ.get("PAY_MESSAGE", "").replace("\\n", "\n").strip() or PAY_MESSAGE_DEFAULT


SAFE_INLINE = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif", "application/pdf")


def safe_mime(mime):
    """Тип файла клиента для показа в браузере (аудит безопасности 07.12.2026): картинки, PDF, аудио и видео — как есть;
    остальное (SVG, HTML, XML и пр. — в них может быть скрипт) — только скачиванием. → (тип, можно ли показывать)."""
    m = str(mime or "").split(";")[0].strip().lower()
    if m in SAFE_INLINE or m.startswith(("audio/", "video/")):
        return m, True
    return "application/octet-stream", False


def meta(entity, eid):
    return {"meta": {"href": f"{API}/entity/{entity}/{eid}", "type": entity, "mediaType": "application/json"}}


def tg(method, **data):
    if not BOT:
        return None
    files = data.pop("_files", None)
    for _ in range(4):
        r = requests.post(f"https://api.telegram.org/bot{BOT}/{method}", data=data, files=files, timeout=30)
        j = r.json()
        if r.status_code == 429:           # Telegram просит подождать (много сообщений подряд)
            time.sleep(min(int((j.get("parameters") or {}).get("retry_after", 2)), 30) + 0.5)
            continue
        if not j.get("ok"):
            raise RuntimeError(f"Telegram {method}: {j.get('description', r.status_code)}")
        return j
    raise RuntimeError(f"Telegram {method}: лимит сообщений")


_notify_lock = threading.Lock()


def notify_bg(fn):
    """Уведомление владельцу в отдельном потоке; отправка по одной, чтобы при наплыве Telegram не отбрасывал сообщения."""
    def run():
        with _notify_lock:
            try:
                fn()
            except Exception as e:
                print("Уведомление:", e, flush=True)
            time.sleep(0.4)
    threading.Thread(target=run, daemon=True).start()


# ---------- оповещения владельцу ----------
_alerts = {}


def alert(key, text, every=600):
    """Пишет в лог и шлёт владельцу в Telegram, но не чаще раза в `every` секунд на один key."""
    print("ALERT", key, text, flush=True)
    now = time.time()
    if now - _alerts.get(key, 0) < every:
        return
    _alerts[key] = now
    try:
        tg("sendMessage", chat_id=OWNER, text="⚠️ Сайт AMURA: " + text)
    except Exception as e:
        print("Оповещение не отправлено:", e, flush=True)


# какие сообщения бот шлёт владельцу и сотрудникам (переключатели в панели: Обзор → Уведомления); ошибки сайта — всегда
NOTIF = {"msg": "Сообщения от клиентов",
         "handoff": "Клиент ждёт менеджера (передал ИИ), чеки и фото",
         "order": "Новый заказ с сайта (PDF накладной)",
         "invoice": "Клиент получил накладную",
         "newclient": "Новый клиент на сайте",
         "login": "Вход в панель",
         "review": "Новые отзывы о товарах",
         "audit": "Контроль учёта: утром замечания по приёмкам, минусам, оплатам поставщикам (только если есть)"}


def notif_settings():
    def load():
        import inbox
        with inbox.db() as d:
            return {k: inbox.get_setting(d, "notif_" + k, "1") == "1" for k in NOTIF}
    try:
        return cached("notif", 30, load)
    except Exception as e:
        print("Настройки уведомлений:", e, flush=True)
        return {k: True for k in NOTIF}


def notif_on(key):
    return notif_settings().get(key, True)


def _is_staff(chat):
    if str(chat) in {str(OWNER)} | set(MANAGERS):
        return True
    try:
        import team
        return str(chat) in team.notify_chats() or bool(team.by_chat(chat))
    except Exception:
        return False


def notify_staff(key, text, every=0, method="sendMessage", **data):
    """Уведомление по клиентам: владельцу и всем менеджерам (MANAGER_CHAT_IDS). Не чаще раза в `every` секунд на key."""
    now = time.time()
    if every and now - _alerts.get(key, 0) < every:
        return
    _alerts[key] = now
    try:
        import team
        extra = team.notify_chats()
    except Exception:
        extra = []
    for c in dict.fromkeys([OWNER] + MANAGERS + extra):
        if not c:
            continue
        try:
            j = tg(method, chat_id=c, **({"text": text} if method == "sendMessage" else {"caption": text[:200]}), **data)
            mk = re.match(r"^(?:inbox|pdf|photo):(\d+)$", key)
            if mk and j:                                   # ответ на это уведомление уйдёт клиенту этого диалога
                import inbox
                inbox.map_notice(c, j["result"]["message_id"], int(mk.group(1)))
        except Exception as e:
            print("Уведомление не отправлено", c, e, flush=True)


# ---------- кэш каталога и справочников ----------
_cache = {}
_names = {}                   # id товара/услуги -> (название, код): из каталога и уже прочитанных заказов


def cached(key, ttl, fn):
    """Кэш в памяти. Метка из будущего (часы сервера убегали вперёд — после разморозки VPS 03.12.2026) — устаревшая,
    иначе данные «застывают», пока реальное время её не догонит."""
    v = _cache.get(key)
    if v and 0 <= time.time() - v[0] < ttl:
        return v[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def currencies():
    """Валюты МойСклад: id → (ISO, курс к тенге), кэш 10 минут. МС не ответил — прежний справочник; его нет — ошибка
    (без курса цену в валюте посчитать нельзя, а прочитать её как тенге — продать в сотни раз дешевле)."""
    import pricefx
    try:
        m = cached("currencies", 600, lambda: pricefx.cur_map(ms("GET", "/entity/currency", params={"limit": 100}, timeout=15).get("rows")))
        _cache["currencies_last"] = (time.time(), m)
        return m
    except Exception:
        last = _cache.get("currencies_last")
        if last:
            return last[1]
        raise


def _cur_safe():
    """Для каталога: нет справочника валют — пустой: цены с валютой МС не определить → 0, товар не попадёт в каталог
    (безопаснее, чем продать по цене в валюте как в тенге)."""
    try:
        return currencies()
    except Exception as e:
        print("Валюты МойСклад не получены:", str(e)[:150], flush=True)
        return {}


def _price(row, name):
    """Цена типа МС в тенге: цена в валюте (например, «Короб» в $) — по курсу МС (pricefx)."""
    import pricefx
    return pricefx.sale(row, name, _cur_safe())[0]


def _brand(row):
    for a in row.get("attributes", []) or []:
        if a.get("name") == "Бренд":
            v = a.get("value")
            return v.get("name") if isinstance(v, dict) else str(v)
    return (row.get("pathName") or "").split("/")[0].strip()


ATTR_INCI = "Состав"          # доп. поле товара в МойСклад (текст): состав INCI, как на упаковке — блок «Состав» в карточке на сайте


def _inci(row):
    for a in row.get("attributes", []) or []:
        if a.get("name") == ATTR_INCI:
            return str(a.get("value") or "").strip()[:4000]
    return ""


def _img_index():
    try:
        return _site_get(f"{SITE_URL}/img/index.json", timeout=15).json()
    except Exception:
        return {}


def _countries():
    rows = ms("GET", "/entity/country", params={"limit": 1000}).get("rows", [])
    return {r["id"]: r["name"] for r in rows}


def _country(row):
    href = (row.get("country") or {}).get("meta", {}).get("href", "")
    if not href:
        return ""
    try:
        return cached("countries", 86400, _countries).get(href.rsplit("/", 1)[-1], "")
    except Exception:
        return ""


def _barcode(row):
    for b in row.get("barcodes") or []:
        for v in b.values():
            if isinstance(v, str) and v.isdigit():
                return v
    return ""


def _site_get(url, **kw):
    import opt_site                      # amura.kz не отвечает по TLS — файлы с GitHub Pages напрямую
    return opt_site.site_get(url, **kw)


def _products():
    """Карточки товаров (названия, цены, упаковки, фото) — из выгрузки catalog.json на сайте.
    Её обновляет GitHub Actions; большой список товаров МойСклад отдаёт серверу Render слишком медленно.
    Остатки при этом берутся из МойСклад напрямую (быстрый отчёт), см. _stock()."""
    r = _site_get(f"{SITE_URL}/catalog.json", timeout=20, headers={"Cache-Control": "no-cache"})
    r.raise_for_status()
    d = r.json()
    b = _site_get(f"{SITE_URL}/prices.bin", timeout=20, headers={"Cache-Control": "no-cache"})
    b.raise_for_status()
    opt = unseal(b.content, MS_TOKEN)        # id -> [опт, от 10 шт, короб, шт в коробе]
    _cache["site_updated"] = d.get("updated", "")
    out = []
    for i in d["items"]:
        o, m, bx, bq = opt.get(i["id"], (0, 0, 0, 0))
        out.append({"_site": True, **i, "rtl": i.get("rtl", 0), "opt": o, "mid": m, "box": bx, "boxQty": bq or i.get("boxQty", 0)})
    return out


def _delta():
    """Товары, изменённые в МойСклад после выгрузки catalog.json (цены, названия, новинки) — маленький быстрый запрос.
    Время в фильтре МойСклад — московское, выгрузка подписана временем Алматы (на 2 часа вперёд)."""
    try:
        base = datetime.strptime(_cache["site_updated"], "%d.%m.%Y %H:%M")
    except Exception:
        return []
    since = (base - timedelta(hours=2, minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for offset in range(0, 500, 100):
        d = ms("GET", "/entity/product", params={"filter": f"updated>{since}", "limit": 100, "offset": offset,
                                                   "order": "updated,asc"}, timeout=12)
        part = d.get("rows", [])
        rows += part
        if len(part) < 100:
            break
    print(f"Изменённых товаров после выгрузки: {len(rows)}", flush=True)
    return rows


_miss = {}                    # id -> (время, строка товара или None): товары с остатком, которых нет в выгрузке
MISS_TTL, MISS_NONE_TTL, MISS_MAX, MISS_PACK = 600, 1800, 400, 40


def _missing(have, stock):
    """Товары с остатком, которых нет ни в catalog.json, ни в _delta: приняли или оприходовали после выгрузки
    (updated у товара от этого не меняется, а выгрузка берёт только товары в наличии). Догружаем из МойСклад пачками
    по MISS_PACK, помним 10 минут; id, которых нет среди товаров (модификации, комплекты, архив), — 30 минут."""
    now = time.time()
    want = [i for i, q in stock.items() if (q or 0) > 0 and i not in have]
    keep = set(want)
    for i in [i for i in _miss if i not in keep]:
        del _miss[i]
    fresh = lambda i: i in _miss and now - _miss[i][0] < (MISS_TTL if _miss[i][1] else MISS_NONE_TTL)
    need = [i for i in want if not fresh(i)][:MISS_MAX]
    for k in range(0, len(need), MISS_PACK):
        part = need[k:k + MISS_PACK]
        try:
            rows = ms("GET", "/entity/product", params={"filter": ";".join(f"id={i}" for i in part), "limit": 100}, timeout=12).get("rows", [])
        except Exception as e:             # не вышло — догрузим на следующем обновлении
            print("Догрузка товаров с остатком:", e, flush=True)
            break
        got = {r["id"]: r for r in rows}
        for i in part:
            _miss[i] = (now, got.get(i))
    if need:
        print(f"Товаров с остатком вне выгрузки: {len(want)}, запрошено из МойСклад: {len(need)}", flush=True)
    return [_miss[i][1] for i in want if i in _miss and _miss[i][1]]


def img_url(img):
    """Ссылка на фото товара из живого каталога: своя миниатюра (img/<id>.webp на сайте) или фото с сервера (/pimg/<id>)."""
    return "" if not img else img if re.match(r"https?://", img) else f"{SITE_URL}/{img}"


def _stock():
    """Доступный остаток (остаток − резерв) по всем товарам — лёгкий быстрый отчёт МойСклад."""
    data = ms("GET", "/report/stock/all/current", params={"stockType": "freeStock"}, timeout=12)   # 3 попытки по 12 с < 60 с воркера gunicorn
    rows = data if isinstance(data, list) else data.get("rows", [])
    return {r["assortmentId"]: r.get("freeStock", r.get("stock", 0)) for r in rows}


_weights = {}                 # id товара → вес из карточки МойСклад, кг (заполняет build_live)


def build_live(products, stock=None):
    stock = _stock() if stock is None else stock
    imgs = cached("imgidx", 1800, _img_index)
    new_since = (datetime.now(ALMATY) - timedelta(days=21)).strftime("%Y-%m-%d")
    items, descs, incis, out = [], {}, {}, []           # out — нет в наличии: только для заказов из системы AMURA, клиентам не уходит
    try:
        import admin
        hidden = admin.hidden_ids()          # товары, скрытые в панели управления
    except Exception:
        hidden = set()
    for r in products:
        _names[r["id"]] = (r.get("name", ""), r.get("code", ""))   # справочник названий для позиций заказов
        if r.get("weight"):
            _weights[r["id"]] = float(r["weight"])                  # вес из карточки, кг — для цены доставки (dlv_quote.py)
        if r.get("_site"):                 # строка из catalog.json — цены уже готовы, обновляем только остаток
            qty = int(stock.get(r["id"], 0) or 0)
            row = {k: v for k, v in r.items() if k not in ("_site", "desc", "inci")} | {"qty": qty}
            (items if qty > 0 else out).append(row)
            descs[r["id"]], incis[r["id"]] = r.get("desc", ""), r.get("inci", "")
            continue
        if r.get("code") == LOADER_CODE or r.get("archived"):      # как в export_catalog.py: служебные и архивные не показываем
            continue
        qty = int(stock.get(r["id"], 0) or 0)
        import pricefx
        bq = max([int(p.get("quantity", 0)) for p in (r.get("packs") or []) if p.get("quantity", 0) > 1] or [0])
        opt, mid, box, bq_ok, fx = pricefx.tiers(r, _cur_safe(), (PRICE_OPT, PRICE_MID, PRICE_BOX), bq)
        rtl = _price(r, PRICE_RTL)
        descs[r["id"]], incis[r["id"]] = (r.get("description") or "")[:4000], _inci(r)
        if opt <= 0 and rtl <= 0:
            continue
        upd = r.get("updated", "")
        (items if qty > 0 else out).append({
            "id": r["id"], "name": r.get("name", ""), "brand": _brand(r), "group": (r.get("pathName") or "").strip(), "code": r.get("code", ""),
            "article": r.get("article", ""), "country": _country(r), "barcode": _barcode(r), "qty": qty,
            "opt": opt, "mid": mid, "box": box, "boxQty": bq, "rtl": rtl, **({"fx": fx} if fx else {}),
            "img": f"img/{r['id']}.webp" if r["id"] in imgs else (f"{PUBLIC_URL or DEFAULT_API}/pimg/{r['id']}"
                                                                   if (r.get("images") or {}).get("meta", {}).get("size", 0) > 0 else None),
            "updated": upd[:10], "isNew": upd[:10] >= new_since,
        })
    hid_items = [i for i in items if i["id"] in hidden]      # скрытые: клиентам не отдаются, видны только в панели
    items = [i for i in items if i["id"] not in hidden]
    _cache["descs"] = (time.time(), descs)
    _cache["incis"] = (time.time(), incis)
    # описание и состав не входят в живой каталог (он уходит клиентам каждые 2 минуты) — отдаётся по /product/<id>
    return {"updated": datetime.now(ALMATY).strftime("%d.%m.%Y %H:%M"), "items": items, "hiddenItems": hid_items, "outItems": out}


def _fx_fix(data):
    """Цены в валюте — по курсу МС сейчас (выгрузка каталога могла посчитать по вчерашнему); страховка от цены в валюте,
    прочитанной как тенге (pricefx.guard)."""
    import pricefx
    try:
        iso = {i: r for i, r in currencies().values()}
    except Exception as e:
        print("Курс валют МойСклад не получен:", str(e)[:150], flush=True)
        iso = {}
    for key in ("items", "hiddenItems", "outItems"):
        for i in data.get(key) or []:
            if i.get("fx"):
                pricefx.reprice(i, iso)
            bad = pricefx.guard(i)
            if bad:
                print(f"Цена тира {bad} у {i.get('code')} меньше 100 ₸ при опте {i.get('opt')} — скрыта (валюта?)", flush=True)
    return data


def tier_of(item, qty):
    if item.get("box") and item.get("boxQty") and qty >= item["boxQty"]:
        return "box"
    if item.get("mid") and qty >= TIER_MID:
        return "mid"
    return "opt"


_panel_extra = {}            # id → (время, товар): товары МойСклад вне живого каталога (давно без остатка, минус) — для заказов из системы


def ms_item(r, qty=None):
    """Строка товара МойСклад (product или строка /entity/assortment) → товар как в живом каталоге (цены опт/от 10/короб/розница)."""
    import pricefx
    bq = max([int(p.get("quantity", 0)) for p in (r.get("packs") or []) if p.get("quantity", 0) > 1] or [0])
    opt, mid, box, _, fx = pricefx.tiers(r, _cur_safe(), (PRICE_OPT, PRICE_MID, PRICE_BOX), bq)
    if qty is None:
        qty = r.get("quantity", r.get("stock", 0))
    return {"id": r["id"], "name": r.get("name", ""), "brand": _brand(r), "code": r.get("code", ""), "article": r.get("article", ""),
            "barcode": _barcode(r), "qty": int(qty or 0), "opt": opt, "mid": mid, "box": box, "boxQty": bq,
            "rtl": _price(r, PRICE_RTL), **({"fx": fx} if fx else {}), "img": None}


def panel_search(q, limit=30):
    """Поиск по ВСЕМ товарам МойСклад (кроме архивных) — название, код, артикул, штрихкод; с остатком 0 и в минусе.
    Только для заказов из системы AMURA: сайты по-прежнему показывают только наличие."""
    rows = ms("GET", "/entity/assortment", params={"search": q, "filter": "archived=false;type=product", "limit": limit},
              timeout=15).get("rows", [])
    now, out = time.time(), []
    for r in rows:
        if r.get("code") == LOADER_CODE or (r.get("meta") or {}).get("type") != "product":
            continue
        it = ms_item(r)
        _panel_extra[it["id"]] = (now, it)
        out.append(it)
    for k in [k for k, v in _panel_extra.items() if now - v[0] > 3600]:
        _panel_extra.pop(k, None)
    return out


def panel_item(pid):
    """Товар для заказа из системы, если его нет в живом каталоге: из найденных поиском или прямо из МойСклад."""
    hit = _panel_extra.get(pid)
    if hit and 0 <= time.time() - hit[0] < 3600:
        return hit[1]
    if not re.fullmatch(r"[0-9a-f-]{36}", str(pid or "")):
        return None
    try:
        r = ms("GET", f"/entity/product/{pid}", timeout=15)
    except Exception as e:
        print("Товар для заказа не получен:", str(e)[:150], flush=True)
        return None
    if r.get("archived"):
        return None
    try:
        st = ms("GET", "/report/stock/all/current", params={"stockType": "freeStock", "filter": f"assortmentId={pid}"}, timeout=12)
        rows = st if isinstance(st, list) else st.get("rows", [])
        qty = (rows[0].get("freeStock", rows[0].get("stock", 0)) if rows else 0)
    except Exception:
        qty = 0
    it = ms_item(r, qty)
    _panel_extra[pid] = (time.time(), it)
    return it


def panel_catalog():
    """Для заказов из системы AMURA: товары в наличии, скрытые, без остатка — и найденные поиском по всему МойСклад."""
    data = live(max_age=60)
    out = {k: v[1] for k, v in _panel_extra.items()}
    out.update({i["id"]: i for i in (data.get("outItems") or []) + (data.get("hiddenItems") or []) + data["items"]})
    return out


_live_lock = threading.Lock()
_last_hit = [0.0]


def refresh(max_age):
    """Обновляет кэш: карточки раз в 10 минут, остатки — когда данные старше max_age."""
    with _live_lock:
        v = _cache.get("live")
        if v and 0 <= time.time() - v[0] < max_age:
            return v[1]
        products = cached("products", 600, _products)
        try:
            extra = cached("delta", 120, _delta)
        except Exception as e:             # не получилось — работаем по выгрузке, остатки всё равно живые
            print("Изменения товаров не получены:", e, flush=True)
            extra = []
        if extra:
            ids = {r["id"] for r in extra}
            products = [p for p in products if p["id"] not in ids] + extra
        stock = _stock()
        try:
            products = products + _missing({p["id"] for p in products}, stock)
        except Exception as e:
            print("Товары вне выгрузки не получены:", e, flush=True)
        data = build_live(products, stock)
        _fx_fix(data)
        try:
            import site_price
            data = site_price.apply(data)            # «Новая модель цен» розницы (владелец 08.11.2026): rtl = цена сайта
        except Exception as e:
            print("Цены сайта не применены:", str(e)[:150], flush=True)
        try:
            import badge
            data = badge.apply(data)                 # синяя галочка «оригинал»: товар → бренд → по умолчанию (владелец 25.11.2026)
        except Exception as e:
            print("Галочка «оригинал» не применена:", str(e)[:150], flush=True)
        _cache["live"] = (time.time(), data)
        return data


def _background():
    """Пока сайтом пользуются, держим каталог свежим в фоне — клиенты не ждут МойСклад."""
    fails, alerted = 0, False
    while True:
        time.sleep(20)
        if time.time() - _last_hit[0] > 1200:
            continue
        try:
            refresh(LIVE_TTL)
            if alerted:
                try:
                    tg("sendMessage", chat_id=OWNER, text="✅ Сайт AMURA: связь с МойСклад восстановилась")
                except Exception as e:
                    print("Оповещение не отправлено:", e, flush=True)
            fails, alerted = 0, False
        except Exception as e:
            fails += 1
            print("Фоновое обновление каталога:", e, flush=True)
            if fails >= 3:
                alerted = True
                alert("bg", f"каталог не обновляется из МойСклад ({fails} раз подряд): {str(e)[:300]}")


def _probe():
    time.sleep(3)
    try:
        t0 = time.time(); ms("GET", "/entity/organization", params={"limit": 1}, timeout=20)
        print(f"Проверка МойСклад: ответ за {time.time() - t0:.1f} с", flush=True)
        t0 = time.time(); st = _stock()
        print(f"Проверка остатков: {len(st)} позиций за {time.time() - t0:.1f} с", flush=True)
    except Exception as e:
        print("Проверка МойСклад не прошла:", e, flush=True)
        alert("probe", f"при запуске сервера МойСклад не ответил: {str(e)[:300]}")


bg.start(_background)
bg.start(_probe)


def live(max_age=LIVE_TTL):
    _last_hit[0] = time.time()
    v = _cache.get("live")
    if v and 0 <= time.time() - v[0] < max_age:
        return v[1]
    if v and max_age >= LIVE_TTL:         # посетитель не ждёт МойСклад: отдаём последние данные, обновляем в фоне
        if not _live_lock.locked():
            threading.Thread(target=_refresh_quiet, args=(max_age,), daemon=True).start()
        return v[1]
    return refresh(max_age)


def _refresh_quiet(max_age):
    try:
        refresh(max_age)
    except Exception as e:
        print("Обновление каталога:", e, flush=True)


def catalog():
    return {i["id"]: i for i in live(max_age=60)["items"]}   # для заказа — остатки не старше минуты


@bp.route("/product/<pid>")
def product_route(pid):
    """Описание и состав товара для карточки (если их нет в catalog.json — например, товар добавлен после выгрузки)."""
    descs, incis = (_cache.get("descs") or (0, {}))[1], (_cache.get("incis") or (0, {}))[1]
    if pid not in descs:
        if not re.fullmatch(r"[0-9a-f-]{36}", pid):
            return jsonify(error="not found"), 404
        try:
            p = ms("GET", f"/entity/product/{pid}")
            descs[pid], incis[pid] = (p.get("description") or "")[:4000], _inci(p)
        except Exception:
            return jsonify(error="not found"), 404
    resp = jsonify(desc=descs[pid], inci=incis.get(pid, ""))
    resp.headers["Cache-Control"] = "public, max-age=600"
    return resp


_pimg = {}                    # id -> (время, байты, тип) — фото товаров, которых ещё нет в выгрузке
PIMG_TTL, PIMG_MAX, PIMG_SIZE = 21600, 200, 800


def _pimg_fetch(pid):
    rows = ms("GET", f"/entity/product/{pid}/images", params={"limit": 1}, timeout=15).get("rows", [])
    if not rows:
        return b"", ""
    r = S.get(rows[0]["meta"]["downloadHref"], timeout=(10, 30), allow_redirects=True, headers={"Content-Type": None})
    r.raise_for_status()
    try:
        from PIL import Image                # как миниатюры выгрузки: большая сторона 800, webp
        im = Image.open(io.BytesIO(r.content)).convert("RGB")
        im.thumbnail((PIMG_SIZE, PIMG_SIZE))
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=80)
        return buf.getvalue(), "image/webp"
    except Exception:
        return r.content, r.headers.get("Content-Type", "image/jpeg")


@bp.route("/pimg/<pid>")
def pimg_route(pid):
    """Фото товара, который приняли после выгрузки (своей миниатюры на сайте ещё нет): из МойСклад, в памяти 6 часов.
    Только товары живого каталога — чтобы сервер не отдавал любые картинки МойСклад. С выгрузкой ссылка сменится на img/<id>.webp."""
    cur = (_cache.get("live") or (0, {}))[1]
    if not re.fullmatch(r"[0-9a-f-]{36}", pid) or pid not in {i["id"] for i in cur.get("items", []) + cur.get("hiddenItems", [])}:
        return "", 404
    v = _pimg.get(pid)
    if not v or time.time() - v[0] > (PIMG_TTL if v[1] else 600):
        try:
            data, ctype = _pimg_fetch(pid)
        except Exception as e:
            print("Фото товара из МойСклад:", pid, e, flush=True)
            return "", 502
        if len(_pimg) >= PIMG_MAX:
            _pimg.pop(min(_pimg, key=lambda k: _pimg[k][0]), None)
        v = _pimg[pid] = (time.time(), data, ctype)
    if not v[1]:
        return "", 404
    resp = Response(v[1], mimetype=v[2])
    resp.headers["Cache-Control"] = "public, max-age=21600"
    return resp


def is_wholesale(cid):
    """Оптовик = у контрагента тег «опт» или выбран тип цены «Оптовая цена». Проверка раз в 5 минут."""
    if PUBLIC_WHOLESALE:
        return True
    if not cid:
        return False
    def check():
        cp = ms("GET", f"/entity/counterparty/{cid}", params={"expand": "priceType"}, timeout=10)
        tags = {t.strip().lower() for t in cp.get("tags") or []}
        return WHOLESALE_TAG in tags or (cp.get("priceType") or {}).get("name") == PRICE_OPT
    try:
        return cached("ws:" + cid, 300, check)
    except Exception as e:
        print("Проверка оптовика не удалась:", e, flush=True)
        v = _cache.get("ws:" + cid)
        return v[1] if v else False


def view_items(items, wholesale):
    """Что видит клиент: оптовик — опт / от 10 шт / короб; остальные — только розничную цену."""
    if wholesale:
        return [{k: v for k, v in i.items() if k not in ("rtl", "group")} for i in items if i.get("opt", 0) > 0]
    return [{k: v for k, v in i.items() if k not in ("rtl", "group")} | {"opt": i["rtl"], "mid": 0, "box": 0}
            for i in items if i.get("rtl", 0) > 0]


SITES = {"opt": "Оптовый сайт", "rtl": "Розничный сайт"}
SITE_CLOSED = "Магазин временно не принимает заказы. Напишите нам в WhatsApp — поможем."


def site_on(kind):
    """Включён ли сайт: kind = «opt» (оптовый opt.amura.kz) или «rtl» (розничный amura.kz). Выключатели — в «Обзоре» (кэш 15 с)."""
    def get():
        import inbox
        with inbox.db() as d:
            return inbox.get_setting(d, "site_off_" + kind, "") != "1"
    try:
        return cached("siteon:" + kind, 15, get)
    except Exception:
        return True


CONSENT_TXT = "Согласие с офертой, обработкой и трансграничной передачей персональных данных"
# текст галочки (юрист, короткий — 03.11.2026) — тот же, что на обоих сайтах; версия — редакция текста и дата политики
CONSENT_TEXT = ("Принимаю условия оферты и согласен на обработку персональных данных, в том числе их передачу за рубеж, "
                "по Политике конфиденциальности")
CONSENT_TEXT_VER = "текст от 03.11.2026"


def consent_ver():
    """«политика от ДД.ММ.ГГГГ» — из retail/legal/requisites.json (privacy_date), чтобы версия совпадала с опубликованной страницей."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "retail", "legal", "requisites.json"), encoding="utf-8") as f:
            r = json.load(f)
        return f"{CONSENT_TEXT_VER}, политика от " + (r.get("privacy_date") or r.get("date") or "")
    except Exception:
        return "политика"


def consent_time():
    return datetime.now(ALMATY).strftime("%d.%m.%Y %H:%M") + " (Алматы)"


def save_consent(cid, how):
    """Клиент отметил «Я принимаю условия оферты…» — храним у клиента (наша база): факт, дату и время, версию и текст."""
    import inbox
    with inbox.db() as d:
        inbox.set_setting(d, "consent:" + cid, json.dumps({"t": int(time.time()), "at": consent_time(), "how": how, "ver": consent_ver(),
                                                           "text": CONSENT_TEXT}, ensure_ascii=False))


def _consent_db():
    import inbox
    d = inbox.db()
    if not _consent_ready[0]:
        pk = "SERIAL PRIMARY KEY" if inbox.PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        d.run(f"CREATE TABLE IF NOT EXISTS consent_log (id {pk}, t DOUBLE PRECISION, at TEXT, number TEXT, cid TEXT, site TEXT, "
              "ver TEXT, text TEXT, ip TEXT, ua TEXT)")
        d.c.commit()
        _consent_ready[0] = True
    return d


_consent_ready = [False]


def log_order_consent(number, ip, cid, site, device=True):
    """Журнал согласий (доказательство для Юриста): заказ, время (Алматы), версия текста и политики, сам текст, IP и устройство.
    В описание заказа МойСклад и комментарий системы AMURA больше не пишется (владелец 06.11.2026)."""
    from flask import has_request_context
    ua = (request.headers.get("User-Agent") or "")[:300] if device and has_request_context() else ""
    with _consent_db() as d:
        d.run("INSERT INTO consent_log (t, at, number, cid, site, ver, text, ip, ua) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
              (time.time(), consent_time(), str(number), cid or "", site, consent_ver(), CONSENT_TEXT, (ip or "")[:64], ua))


def order_consent(number):
    """Последняя запись журнала согласий по номеру заказа → {at, ver, site} или None (старые заказы — в их комментарии)."""
    with _consent_db() as d:
        r = d.run("SELECT t, at, ver, site FROM consent_log WHERE number=%s ORDER BY id DESC LIMIT 1", (str(number),), one=True)
    return {"t": r[0], "at": r[1], "ver": r[2], "site": r[3]} if r else None


PAY_CARD_TXT = "Оплата: картой на сайте"   # клиент выбрал «Картой сейчас» — в «Моих заказах» у неоплаченного кнопка «Оплатить»
NEWS_TXT = "Новости и акции AMURA (SMS, e-mail, мессенджеры)"


def pay_first_on():
    """Розница: заказ создаётся только после оплаты (картой или Kaspi) — когда хотя бы один способ включён и ключи вписаны."""
    try:
        import apipay
        import freedom
        return freedom.available() or apipay.available()
    except Exception:
        return False


def save_news(phone, on, how):
    """Розница: необязательная галочка «Хочу получать новости и акции» — храним по номеру (по нему же находим клиента в рассылках)."""
    phone = norm_phone(phone)
    if not phone:
        return
    import inbox
    with inbox.db() as d:
        inbox.set_setting(d, "news:" + phone, json.dumps({"on": bool(on), "t": int(time.time()), "at": consent_time(), "how": how}, ensure_ascii=False))


def get_news(phone):
    """None — клиент галочку не видел (опт, старые клиенты); иначе {"on": да/нет, "at": когда}."""
    phone = norm_phone(phone)
    if not phone:
        return None
    import inbox
    with inbox.db() as d:
        v = inbox.get_setting(d, "news:" + phone, "")
    return json.loads(v) if v else None


def get_consent(cid):
    import inbox
    with inbox.db() as d:
        v = inbox.get_setting(d, "consent:" + cid, "")
    return json.loads(v) if v else None


def set_site(kind, on):
    import inbox
    with inbox.db() as d:
        inbox.set_setting(d, "site_off_" + kind, "" if on else "1")
    _cache.pop("siteon:" + kind, None)


OPT_MIN_DEFAULT = 20000                    # минимальный заказ на оптовом сайте, ₸ (как на баннере; решение владельца 13.10)


def opt_min():
    """Минимальная сумма товаров в заказе с оптового сайта (0 — без минимума). Меняется в «Обзоре → Сайты» (кэш 15 с)."""
    def get():
        import inbox
        with inbox.db() as d:
            return max(0, int(float(inbox.get_setting(d, "opt_min_order", str(OPT_MIN_DEFAULT)) or 0)))
    try:
        return cached("optmin", 15, get)
    except Exception:
        return OPT_MIN_DEFAULT


MIN_FREE_TAG = "без минимума"             # метка контрагента в МойСклад: минимальная сумма для него не действует


def min_exempt(cid):
    """Постоянный покупатель — минимальный заказ не действует: уже есть заказы в МойСклад или метка «без минимума».
    МойСклад не ответил — не мешаем заказу (лучше принять, чем потерять постоянного клиента). Кэш 10 минут."""
    if not cid:
        return False
    def check():
        cp = ms("GET", f"/entity/counterparty/{cid}", timeout=10)
        if MIN_FREE_TAG in {t.strip().lower() for t in cp.get("tags") or []}:
            return True
        r = ms("GET", "/entity/customerorder", params={"filter": f"agent={API}/entity/counterparty/{cid}", "limit": 1}, timeout=10)
        return (r.get("meta") or {}).get("size", len(r.get("rows") or [])) > 0
    try:
        return cached("minfree:" + cid, 600, check)
    except Exception as e:
        print("Проверка постоянного покупателя не удалась:", str(e)[:200], flush=True)
        return True


def set_opt_min(v):
    import inbox
    with inbox.db() as d:
        inbox.set_setting(d, "opt_min_order", str(max(0, int(v))))
    _cache.pop("optmin", None)


RTL_MAX_DEFAULT = 5                        # розница: не больше стольких штук одного товара в заказе (от перекупов; решение владельца 17.10)


def rtl_max():
    """Сколько штук одного товара можно заказать на amura.kz (0 — без ограничения). Меняется в «Настройках → Сайты» (кэш 15 с)."""
    def get():
        import inbox
        with inbox.db() as d:
            return max(0, int(float(inbox.get_setting(d, "rtl_max_qty", str(RTL_MAX_DEFAULT)) or 0)))
    try:
        return cached("rtlmax", 15, get)
    except Exception:
        return RTL_MAX_DEFAULT


def set_rtl_max(v):
    import inbox
    with inbox.db() as d:
        inbox.set_setting(d, "rtl_max_qty", str(max(0, int(v))))
    _cache.pop("rtlmax", None)


def scan_on():
    """Сканер штрихкода в поиске сайтов (опт и розница; владелец 17.12.2026 — по умолчанию включён). «Настройки → Сайты» (кэш 15 с)."""
    def get():
        import inbox
        with inbox.db() as d:
            return inbox.get_setting(d, "site_scan_off", "") != "1"
    try:
        return cached("scanon", 15, get)
    except Exception:
        return True


def set_scan(on):
    import inbox
    with inbox.db() as d:
        inbox.set_setting(d, "site_scan_off", "" if on else "1")
    _cache.pop("scanon", None)


@bp.route("/catalog")
def catalog_route():
    try:
        data = live()
    except Exception as e:
        print("Каталог: ошибка МойСклад:", e, flush=True)
        v = _cache.get("live")
        if not v:
            return jsonify(error=str(e)[:200]), 502
        data = v[1]                        # МойСклад не ответил — отдаём последние данные
    ws = False if request.args.get("mode") == "retail" else is_wholesale(session_cid())   # розничный сайт — всегда розница
    try:
        import suppliers                                          # товары соседей «под заказ» — отдельные выключатели опта и розницы
        if request.args.get("mode") != "retail" and suppliers.live_on():
            data = suppliers.augment(data)
        elif request.args.get("mode") == "retail" and suppliers.retail_on():
            data = suppliers.augment_retail(data)
    except Exception as e:
        print("Поставщики: каталог без них:", str(e)[:200], flush=True)
    closed = not site_on("rtl" if request.args.get("mode") == "retail" else "opt")
    try:
        import sources
        promo = request.args.get("mode") == "retail" and sources.promo_available()   # промокод — только на розничном сайте
    except Exception:
        promo = False
    mn = 0 if request.args.get("mode") == "retail" else opt_min()   # минимальный заказ — только оптовый сайт
    mx = rtl_max() if request.args.get("mode") == "retail" else 0    # розница: не больше N шт одного товара
    if mn and session_cid() and min_exempt(session_cid()):         # вошёл постоянный покупатель — минимума для него нет
        mn = 0
    try:
        import freedom
        card = request.args.get("mode") == "retail" and freedom.available()   # «Оплатить картой» — только розница, модуль включён и ключи есть
    except Exception:
        card = False
    try:
        import apipay
        kaspi = request.args.get("mode") == "retail" and apipay.available()   # «Kaspi» (ApiPay) — тоже только розница
    except Exception:
        kaspi = False
    hits = {}
    if request.args.get("mode") == "retail":                     # розница: «Хиты продаж» и порядок «Популярные» (пересчёт раз в сутки)
        try:
            import hits as _hits
            h = _hits.public()
            hits = {"hits": h["hits"], "pop": h["pop"]} if h["pop"] else {}
        except Exception:
            hits = {}
    scan_off = not scan_on()
    ck = ("catjson", ws, closed, promo, mn, mx, card, kaspi, scan_off, len(json.dumps(hits)) and hash(json.dumps(hits)))   # JSON и gzip — раз на обновление каталога
    hit = _cache.get(ck)
    if hit and hit[0] is data:
        body = hit[1]
    else:
        its = view_items(data["items"], ws)
        if data.get("supRetail"):                                 # розница: поставщик скрыт — без sup и его цены
            import suppliers
            its = suppliers.public_retail(its)
        raw = json.dumps({"updated": data["updated"], "wholesale": ws, "items": its} | ({"poNote": data["poNote"]} if data.get("poNote") else {}) | ({"supRetail": True} if data.get("supRetail") else {}) | ({"closed": SITE_CLOSED} if closed else {}) | ({"promo": True} if promo else {}) | ({"minOrder": mn} if mn else {}) | ({"maxQty": mx} if request.args.get("mode") == "retail" else {}) | ({"cardPay": True} if card else {}) | ({"kaspiPay": True} if kaspi else {}) | ({"scanOff": True} if scan_off else {}) | hits,
                         ensure_ascii=False, separators=(",", ":")).encode()
        body = (raw, gzip.compress(raw, 6))
        _cache[ck] = (data, body)
    gz = "gzip" in request.headers.get("Accept-Encoding", "")
    resp = Response(body[1] if gz else body[0], mimetype="application/json")
    if gz:
        resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Cache-Control"] = "private, max-age=60"
    resp.headers["Vary"] = "Authorization, Accept-Encoding"
    return resp


def organization():
    return cached("org", 86400, lambda: ms("GET", "/entity/organization", params={"limit": 1})["rows"][0]["id"])


STORE_ID = os.environ.get("MS_STORE_ID", "64e7ab5b-168d-11f0-0a80-0db0000b91a2")   # «Основной склад»


def store_id():
    """Склад для новых заказов: без него сценарий МойСклад создаёт отгрузку черновиком (провести нельзя)."""
    if STORE_ID:
        return STORE_ID
    def find():
        rows = ms("GET", "/entity/store", params={"limit": 100})["rows"]
        live = [r for r in rows if not r.get("archived")]
        return next((r["id"] for r in live if r.get("name") == "Основной склад"), (live or rows)[0]["id"])
    return cached("store", 86400, find)


LOADER_ID = os.environ.get("LOADER_ID", "5c6dc5bf-3baa-11f0-0a80-031800089db8")      # «Услуга грузчика» (код 00308)
FEE_ID = os.environ.get("FEE_SERVICE_ID", "f5b6ae93-bd87-11f1-0a80-05d1002f5db2")   # услуга «Комиссия банка»


def loader_id():
    if LOADER_ID:                  # известный id — без медленного поиска в МойСклад
        return LOADER_ID
    return cached("loader", 86400, lambda: ms("GET", "/entity/product",
                                                params={"filter": f"code={LOADER_CODE}", "limit": 1})["rows"][0]["id"])


DELIVERY_NAME = "Доставка"


def delivery_service_id():
    """Услуга «Доставка» в МойСклад (для розничных заказов); нет — создаём."""
    def find_or_create():
        rows = ms("GET", "/entity/service", params={"filter": f"name={DELIVERY_NAME}", "limit": 1})["rows"]
        if rows:
            return rows[0]["id"]
        return ms("POST", "/entity/service", json={"name": DELIVERY_NAME})["id"]
    return cached("dlvsvc", 86400, find_or_create)


def fee_service_id():
    if FEE_ID:
        return FEE_ID
    def find_or_create():
        rows = ms("GET", "/entity/service", params={"filter": f"name={FEE_NAME}", "limit": 1})["rows"]
        if rows:
            return rows[0]["id"]
        return ms("POST", "/entity/service", json={"name": FEE_NAME})["id"]
    return cached("fee", 86400, find_or_create)


def unit_price(item, qty, wholesale=True):
    if not wholesale:
        return item.get("rtl", 0)
    if item.get("box") and item.get("boxQty") and qty >= item["boxQty"]:
        return item["box"]
    if item.get("mid") and qty >= TIER_MID:
        return item["mid"]
    return item["opt"]


_agents = {}


_retail_marked = set()


def mark_retail(cid):
    """Пометить покупателя меткой «розница» (один раз; повторно МойСклад не дёргаем)."""
    if not cid or cid in _retail_marked:
        return
    tags = ms("GET", f"/entity/counterparty/{cid}").get("tags") or []
    if RETAIL_TAG not in tags:
        ms("PUT", f"/entity/counterparty/{cid}", json={"tags": sorted(set(tags + [RETAIL_TAG]))})
    _retail_marked.add(cid)


def find_or_create_agent(name, phone, telegram, city):
    ck = phone[-10:] if phone else "@" + telegram.lower()
    hit = _agents.get(ck)
    if hit and 0 <= time.time() - hit[0] < 3600:
        return hit[1]
    aid = _find_or_create_agent(name, phone, telegram, city)
    _agents[ck] = (time.time(), aid)
    return aid


def _find_or_create_agent(name, phone, telegram, city):
    if phone:
        r = cp_by_phone(phone)
        if r:
            return r["id"]
    if telegram:
        rows = ms("GET", "/entity/counterparty", params={"search": f"@{telegram}", "limit": 5})["rows"]
        for r in rows:
            if f"@{telegram}".lower() in (r.get("description", "") + " " + r.get("name", "")).lower():
                return r["id"]
    body = {"name": f"{name} ({city})", "companyType": "individual", "tags": ["сайт"],
            "actualAddress": city,
            "description": "Клиент с сайта" + (f"\nTelegram: @{telegram}" if telegram else "")}
    if phone:
        body["phone"] = "+" + phone
    return ms("POST", "/entity/counterparty", json=body)["id"]


# ---------- rate limit ----------
_hits = {}
_lock = threading.Lock()


def too_many(ip, limit=5, window=600):
    now = time.time()
    with _lock:
        h = [t for t in _hits.get(ip, []) if now - t < window]
        h.append(now)
        _hits[ip] = h
        return len(h) > limit


# ---------- CORS ----------
@bp.after_request
def cors(resp):
    origin = request.headers.get("Origin", "")
    allowed = {SITE_URL.split("/amura-shop")[0], "https://mussarov402.github.io", "https://amura.kz", "https://www.amura.kz", "https://opt.amura.kz", "https://admin.amura.kz"}
    if origin in allowed:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Allow-Methods"] = "POST, GET, PATCH, PUT, OPTIONS"
    return resp


# ---------- POST /order ----------
_orders = {}                  # ключ заказа -> (время, ответ): повтор не создаёт второй заказ
_orders_lock = threading.Lock()
_key_locks = {}               # ключ заказа -> [время, замок]


def _order_key(d):
    """Повтор того же заказа (тот же ключ и тот же состав) — тот же ответ. Ключ тот же, но корзина, доставка или адрес
    другие (клиент поменял корзину после сбоя связи) — это новый заказ, а не ответ по старому (иначе оплата ушла бы за старый)."""
    k = str(d.get("orderKey") or "")[:64]
    if k:
        pvz = d.get("pvz") if isinstance(d.get("pvz"), dict) else {}
        what = json.dumps([d.get("shipping"), d.get("city"), d.get("address"), pvz.get("code"), d.get("promo"), d.get("clientTotal"),
                           sorted((str(p.get("id")), p.get("qty")) for p in (d.get("items") or []) if isinstance(p, dict))],
                          ensure_ascii=False, default=str)
        return "k:" + k + ":" + hashlib.sha1(what.encode()).hexdigest()[:12]
    raw = json.dumps([d.get("phone"), d.get("telegram"), d.get("shipping"),
                      sorted((str(p.get("id")), p.get("qty")) for p in (d.get("items") or []))])
    return "h:" + hashlib.sha1(raw.encode()).hexdigest()


@bp.route("/order", methods=["POST", "OPTIONS"])
def create_order():
    if request.method == "OPTIONS":
        return "", 204
    d = request.get_json(silent=True) or {}
    key = _order_key(d)
    with _orders_lock:
        now = time.time()
        for k in [k for k, v in _orders.items() if now - v[0] > 600]:
            del _orders[k]
        for k in [k for k, v in _key_locks.items() if now - v[0] > 600 and not v[1].locked()]:
            del _key_locks[k]
        lk = _key_locks.setdefault(key, [now, threading.Lock()])
        lk[0] = now
    with lk[1]:                                # разные заказы идут параллельно; повтор того же заказа ждёт и получает тот же ответ
        if key in _orders:
            return _orders[key][1]
        resp = _create_order_impl(key)
        if not isinstance(resp, tuple):        # ошибки (tuple) не кэшируем — повтор разрешён
            _orders[key] = (time.time(), resp)
        return resp


def _post_order(body):
    """Создаёт заказ один раз. Если ответ МойСклад не дошёл — ищем заказ по externalCode, а не создаём второй."""
    try:
        return ms("POST", "/entity/customerorder", json=body, timeout=10)
    except requests.RequestException as e:
        print("Заказ: ответ МойСклад не дошёл, ищу по externalCode:", e.__class__.__name__, flush=True)
    looked = False
    for _ in range(4):
        try:
            rows = ms("GET", "/entity/customerorder", params={"filter": f"externalCode={body['externalCode']}", "limit": 1},
                      timeout=8)["rows"]
            looked = True
            if rows:
                return rows[0]
        except Exception as e:
            print("Заказ: поиск по externalCode не удался:", e, flush=True)
        time.sleep(2)
    if looked:                                 # точно знаем, что заказа нет — создаём ещё раз
        return ms("POST", "/entity/customerorder", json=body, timeout=20)
    raise RuntimeError("МойСклад не подтвердил создание заказа")


def _create_order_impl(key):
    if not site_on("rtl" if (request.get_json(silent=True) or {}).get("mode") == "retail" else "opt"):
        return jsonify(ok=False, error=SITE_CLOSED), 503
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    d = request.get_json(silent=True) or {}
    me = session_cid()
    if me:                                            # вошедший клиент: в заказ — его подтверждённый номер (SMS / Telegram)
        mine = norm_phone(ms("GET", f"/entity/counterparty/{me}").get("phone"))
        if len(mine) < 10:
            return jsonify(ok=False, error="Подтвердите номер телефона в кабинете — без него заказ не оформить", needPhone=True), 403
        d = {**d, "phone": mine}
    if len(norm_phone(d.get("phone"))) < 10:          # номер обязателен (слово владельца 01.11.2026), Telegram — дополнительно
        return jsonify(ok=False, error="Укажите номер телефона — он нужен для связи по заказу"), 400
    payload, status = order_core(d, key, ip, me)
    payload.pop("_data", None)
    if status == 200 and payload.get("ok") and me and d.get("consent") is True:   # согласие — и в учётной записи
        try:
            save_consent(me, "заказ на сайте")
        except Exception:
            pass
    if status == 200 and payload.get("ok") and payload.get("number"):
        import meta_capi
        if meta_capi.configured() and d.get("adsConsent") is True:   # покупка — в Meta с сервера: переменные Render и согласие посетителя
            kw = dict(number=payload["number"], total=payload.get("total"), items=d.get("items") or [],
                      site="retail" if d.get("mode") == "retail" else "opt", ip=ip, ua=request.headers.get("User-Agent", "")[:400],
                      url=request.headers.get("Referer", "")[:500], fbp=str(d.get("fbp") or "")[:200], fbc=str(d.get("fbc") or "")[:300])
            notify_bg(lambda: meta_capi.send_purchase(**kw))
    return jsonify(**payload) if status == 200 else (jsonify(**payload), status)


def _sup_cost(item):
    try:
        import suppliers
        o = suppliers.offers().get(suppliers._bar(item.get("barcode")))
        return o["cost"] if o else 0
    except Exception:
        return 0


def _qty(v):
    """Количество из запроса: только целое от 1 до 100 000; «1.5», «abc», NaN, бесконечность — 0 (позиция пропускается)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    if f != f or f in (float("inf"), float("-inf")):
        return 0
    return int(f) if 0 < f <= 100000 else 0


def _sup_exp(item):
    try:
        import suppliers
        o = suppliers.offers().get(suppliers._bar(item.get("barcode")))
        return o.get("expiry") or "" if o else ""
    except Exception:
        return ""


def _panel_comment(d, panel):
    """Комментарий менеджера к заказу — только для заказов из системы AMURA (panel=True); у сайта описание прежнее."""
    if not panel:
        return ""
    c = str(d.get("comment") or "").strip()[:1000]
    return f"\nКомментарий: {c}" if c else ""


def order_core(d, key, ip, me, source="с сайта", panel=False, paid=None):
    """Создание заказа в МойСклад (общее для сайта, ИИ-продажника и панели). Возвращает (словарь, http-статус).
    panel=True: заказ создаёт менеджер — без лимита частоты, оптовые цены, менеджер может задать свою цену.
    Розница с оплатой картой (payFirst): сначала только черновик у нас и оплата; заказ в МойСклад — после оплаты,
    повторным вызовом с paid=черновик (цены, доставка и итог — как на момент оплаты, остаток проверяется заново)."""
    if not panel and not paid and too_many(ip):
        return dict(ok=False, error="Слишком много заказов подряд, подождите 10 минут"), 429
    name = str(d.get("name", "")).strip()[:80]
    city = str(d.get("city", "")).strip()[:80]
    phone = re.sub(r"\D", "", str(d.get("phone", "")))[:15]
    if len(phone) == 11 and phone[0] == "8":
        phone = "7" + phone[1:]
    elif len(phone) == 10:
        phone = "7" + phone
    telegram = re.sub(r"[^A-Za-z0-9_]", "", str(d.get("telegram", "")))[:32]
    ship = d.get("shipping")
    retail_req = not panel and str(d.get("mode", "")) == "retail"
    if retail_req and ship not in RETAIL_SHIPPING:
        ship = None
    if retail_req and not me:                       # розница: заказ только после входа / регистрации
        return dict(ok=False, error="Войдите или зарегистрируйтесь, чтобы оформить заказ", login=True), 401
    if not name or not city or ship not in SHIPPING or not (len(phone) >= 10 or len(telegram) >= 4):
        return dict(ok=False, error="Заполните имя, контакт, город и способ отправки"), 400

    # Цены и остатки пересчитываются на сервере по МойСклад — цены из браузера не используются
    try:
        cat = catalog()
    except Exception as e:
        print("Заказ: МойСклад не ответил по остаткам:", e, flush=True)
        v = _cache.get("live")
        if not v:
            return dict(ok=False, error="Склад сейчас не отвечает, попробуйте через минуту"), 503
        cat = {i["id"]: i for i in v[1]["items"]}
    sup_on = False
    if not panel:                                                   # товары поставщиков (остаток у нас + у соседа)
        try:
            import suppliers
            if retail_req and suppliers.retail_on():                # розница: все способы доставки (забираем и отправляем вместе)
                cat = {i["id"]: i for i in suppliers.augment_retail(live(max_age=60))["items"]}
                sup_on = True
            elif not retail_req and not paid and suppliers.live_on():   # опт: только наш курьер по Алматы
                cat = {i["id"]: i for i in suppliers.augment(live(max_age=60))["items"]}
                sup_on = suppliers.partner_ok(ship, city)
        except Exception as e:
            print("Поставщики: заказ без них:", str(e)[:200], flush=True)
    retail = retail_req                                             # заказ с розничного сайта (amura.kz)
    site = not panel and source == "с сайта"                       # заказ с сайта (не панель и не ИИ) — для модуля «Источники»
    src, disc = None, 0
    if site:
        try:
            import sources
            src, disc = sources.for_order(d)
        except Exception as e:
            print("Источники: источник заказа не определён:", str(e)[:200], flush=True)
    if retail:
        source = RETAIL_SOURCE
    ws = True if panel else (False if retail else is_wholesale(me))
    lines = []
    mx = rtl_max() if retail else 0
    if panel:                                                       # менеджер может добавить и товар, которого нет в наличии
        try:
            cat = panel_catalog()
        except Exception as e:
            print("Заказ из системы: полный каталог не получен:", str(e)[:200], flush=True)
    if paid:                                                        # оплачено — состав и цены из черновика, остаток проверяем сейчас
        short = []
        for l in paid["lines"]:
            item = cat.get(l["id"]) or {}
            stock = int(item.get("qty") or 0)
            if stock < l["qty"]:
                short.append(f"{l['name']}: нужно {l['qty']}, в наличии {max(stock, 0)}")
            line = {"id": l["id"], "name": l["name"], "qty": l["qty"], "price": l["price"], "reserve": min(l["qty"], max(stock, 0))}
            if "own" in item and sup_on:                            # оплачено, а часть — у соседа: резерв только на наше
                own = max(int(item.get("own") or 0), 0)
                line["reserve"] = min(l["qty"], own)
                if l["qty"] > own:
                    line.update(sup=item.get("sup"), sup_qty=l["qty"] - own, sup_cost=_sup_cost(item), bar=item.get("barcode") or "",
                                sup_exp=_sup_exp(item))
            lines.append(line)
        if short:
            return dict(ok=False, error="Не хватает товара — " + "; ".join(short), short=True), 409
    items_in = d.get("items") if isinstance(d.get("items"), list) else []
    for p in ([] if paid else items_in[:1000 if panel else 200]):
        if not isinstance(p, dict):                                 # мусор вместо позиции — пропускаем (аудит 07.12.2026: было 500)
            continue
        item = cat.get(str(p.get("id")))
        if not item and panel:                                      # из системы: товар без остатка вне каталога — из МойСклад
            item = panel_item(str(p.get("id")))
        qty = _qty(p.get("qty"))
        if not item or qty <= 0:
            continue
        stock = int(item.get("qty") or 0)
        own = int(item.get("own", stock) or 0)
        if "own" in item and not sup_on:                            # поставщик — только курьер по Алматы; иначе только наш остаток
            stock = max(own, 0)
        if mx and qty > mx:                                         # розница: не больше N шт одного товара (перекупы, конкуренты)
            return dict(ok=False, error=f"Не больше {mx} шт одного товара в заказе: {item['name']}"), 400
        if not panel:
            qty = min(qty, stock)
        price = unit_price(item, qty, ws)
        if disc:                                                    # промокод источника со скидкой — только по настройке владельца
            price = sources.apply_discount(price, disc)
        if panel and p.get("price") not in (None, ""):
            try:
                price = max(0, round(float(p["price"])))
            except (TypeError, ValueError):
                pass
        if qty <= 0 or price <= 0:
            continue
        line = {"id": item["id"], "name": item["name"], "qty": qty, "price": price, "reserve": min(qty, max(stock, 0))}   # резерв — не больше остатка
        fxt = (item.get("fx") or {}).get(tier_of(item, qty)) if ws else None
        if fxt and fxt.get("rate") and price == unit_price(item, qty, ws):                       # цена типа МС в валюте — строка в заказ
            import pricefx
            line["fx"] = pricefx.note(item["name"], tier_of(item, qty), fxt, price)
        if "own" in item:                                           # часть сверх нашего остатка — у поставщика, резерв только на наше
            line["reserve"] = min(qty, max(own, 0))
            if qty > max(own, 0):
                line.update(sup=item.get("sup"), sup_qty=qty - max(own, 0), sup_cost=_sup_cost(item), bar=item.get("barcode") or "",
                            sup_exp=_sup_exp(item))
        lines.append(line)
    if not lines:
        return dict(ok=False, error="Корзина пуста или товаров нет в наличии"), 400

    ship_name, need_loader = SHIPPING[ship]
    sup_desc, sup_tg = "", ""
    if any(l.get("sup_qty") for l in lines):                       # позиции у поставщиков — пометка в заказе и владельцу
        try:
            import suppliers
            sup_desc, sup_tg = suppliers.order_note(lines)
        except Exception as e:
            print("Поставщики: пометка заказа не собрана:", str(e)[:200], flush=True)
    logistics = str(d.get("logistics", "")).strip()[:80]
    recipient = str(d.get("recipient", "")).strip()[:100]
    zipcode = re.sub(r"\D", "", str(d.get("zip", "")))[:6]
    address = str(d.get("address", "")).strip()[:200]
    if need_loader and not logistics:
        return dict(ok=False, error="Укажите, через какую логистику отправить"), 400
    if ship == "kazpost" and not (recipient and len(zipcode) == 6 and address):
        return dict(ok=False, error="Для Казпочты укажите ФИО, индекс и адрес"), 400
    goods = sum(l["qty"] * l["price"] for l in lines)
    mn = opt_min() if site and not retail else 0                   # оптовый сайт: заказ от минимальной суммы (панель и ИИ — без ограничения)
    if goods < mn:                                                 # постоянный (по входу или по номеру телефона) — без минимума
        try:
            cid = me or ((cp_by_phone(phone) or {}).get("id") if phone else None)
        except Exception:
            cid = None
        if cid and min_exempt(cid):
            mn = 0
    if goods < mn:
        return dict(ok=False, error=f"Минимальный заказ для новых покупателей — {fmt(mn)} ₸. Добавьте товаров ещё на {fmt(mn - goods)} ₸"), 400
    dlv = 0
    if retail and paid:                          # оплачено — доставка как в черновике
        dlv, ship_name = paid["dlv"], paid["shipName"]
    elif retail:                                 # розница: цена доставки — по настройкам, считаем здесь (как на WB)
        import checkout
        dlv, ship_name, err = checkout.order_delivery(d, ship, city, goods, lines=lines)
        if err:
            return dict(ok=False, error=err), 400
    else:
        if ship == "courier" and not address:
            return dict(ok=False, error="Укажите адрес доставки по Алматы"), 400
        if ship == "cdek" and not address:
            return dict(ok=False, error="Укажите город и адрес пункта СДЭК"), 400
        if ship in ("courier", "cdek"):
            ship_name += f" — {address}"
    if need_loader:
        ship_name += f" — {logistics}"
    elif ship == "kazpost":
        ship_name += f" — {recipient}, {zipcode}, {address}"
    loader = LOADER_PRICE if need_loader else 0
    fee = 0 if retail else int((goods + loader) * FEE_RATE + 0.5)  # как Math.round на сайте; рознице комиссию не берём
    total = goods + loader + fee + dlv
    if paid and total != paid["total"]:
        return dict(ok=False, error=f"Сумма заказа {fmt(total)} ₸ не совпала с оплатой {fmt(paid['total'])} ₸"), 409
    if retail and not paid and d.get("payFirst") is True and pay_first_on():
        import freedom                            # оплата картой: в МойСклад пока ничего не пишем — черновик и сразу оплата
        did = freedom.save_draft(me, {"d": {k: v for k, v in d.items() if not str(k).startswith("_")}, "key": key,
                                       "lines": [{k: l[k] for k in ("id", "name", "qty", "price")} for l in lines],
                                       "dlv": dlv, "shipName": ship_name, "total": total, "name": name, "city": city})
        return dict(ok=True, draft=did, total=total, payToken=freedom.draft_token(did)), 200

    try:
        agent = me or find_or_create_agent(name, phone, telegram, city)
        positions = [{"quantity": l["qty"], "price": l["price"] * 100, "reserve": l["reserve"],   # резерв товара под заказ (не больше остатка)
                      "assortment": meta("product", l["id"])} for l in lines]
        if loader:
            positions.append({"quantity": 1, "price": loader * 100, "assortment": meta("product", loader_id())})
        if fee:
            positions.append({"quantity": 1, "price": fee * 100, "assortment": meta("service", fee_service_id())})
        if dlv:
            positions.append({"quantity": 1, "price": dlv * 100, "assortment": meta("service", delivery_service_id())})
        contact = f"WhatsApp +{phone}" if phone else f"Telegram @{telegram}"
        order = _post_order({
            "externalCode": "site-" + hashlib.sha1(key.encode()).hexdigest()[:24],
            "organization": meta("organization", organization()),
            "store": meta("store", store_id()),          # склад сразу: отгрузка по сценарию проводится, а не остаётся черновиком
            "agent": meta("counterparty", agent),
            "shipmentAddress": city,
            "description": f"Заказ {source}\n{name}, {contact}\nГород: {city}\nОтправка: {ship_name}" + _panel_comment(d, panel) + sup_desc
                           + (f"\nИсточник: {src['code']}" + (f" (промокод {src['promo']}, скидка {disc:g}%)" if disc else "") if src else "")
                           + (f"\n{NEWS_TXT}: {'да' if d['news'] else 'нет'}" if retail and isinstance(d.get("news"), bool) else "")
                           + (f"\n{PAY_CARD_TXT}" if retail and d.get("pay") == "card" else "")
                           + (f"\n{paid['note']}" if paid and paid.get("note") else "")
                           + ("".join(f"\n{l['fx']}" for l in lines if l.get("fx"))),
            "positions": positions,
            **({"state": {"meta": paid["state"]}} if paid and paid.get("state") else {}),   # оплачен — сразу «Подтвержден» (к сборке)
        })
    except Exception as e:
        # МойСклад упал — заказ всё равно не теряем: шлём владельцу
        tg("sendMessage", chat_id=OWNER, text=f"⚠️ Заказ с сайта НЕ записан в МойСклад ({e})\n\n{json.dumps(d, ensure_ascii=False)[:3500]}")
        return dict(ok=False, error="Не удалось сохранить заказ, менеджер уже получил его и свяжется с вами"), 502

    number = order["name"]
    if not panel and d.get("consent") is True:   # согласие — в журнал согласий (наша база), не в комментарий заказа (владелец 06.11.2026)
        try:
            log_order_consent(number, "" if paid else ip, me or agent, "rtl" if retail else "opt", device=not paid)   # после оплаты — запрос платёжки, не клиента
        except Exception as e:
            print("Журнал согласий: не записано для заказа", number, str(e)[:150], flush=True)
    if sup_tg:                                    # у соседей: запись в «У поставщиков», соседу — Telegram с кнопками, владельцу — сводка
        try:
            import sup_orders
            sup_orders.create(number, lines, "retail" if retail else "opt")
        except Exception as e:
            print("Поставщики: заказ у соседей не оформлен:", str(e)[:200], flush=True)
            try:
                tg("sendMessage", chat_id=OWNER, text=f"🧺 Заказ № {number}: {sup_tg}")
            except Exception:
                pass
    if retail and isinstance(d.get("news"), bool):
        try:                                      # галочка не отмечена — прежнее «да» не снимаем (отказаться — через менеджера, в карточке клиента)
            if d["news"] or get_news(phone) is None:
                save_news(phone, d["news"], f"заказ № {number}")
        except Exception as e:
            print("Новости и акции: не сохранено:", e, flush=True)
    if retail:                                   # модуль «Аналитика»: строки заказа для воронки карточек
        import analytics
        analytics.record_order(number, lines, src["code"] if src else d.get("ref"))
    if site:
        try:
            import sources
            sources.record_order(order.get("id", ""), number, src["code"] if src else "", lines, retail)
        except Exception as e:
            print("Источники:", str(e)[:200], flush=True)
    if retail:
        try:                                   # «Экономика заказа» в описание МС (в фоне: себестоимость — запросы к МС)
            import retail_econ
            retail_econ.write_bg(order.get("id", ""), delay=3)
        except Exception as e:
            print("Розница: экономика заказа", str(e)[:150], flush=True)

        def _mark():
            try:
                mark_retail(agent)
            except Exception as e:
                print("Розница: метка покупателя не поставлена:", str(e)[:200], flush=True)
        notify_bg(_mark)
    tok = sign(number)
    data = {"number": number, "date": datetime.now(ALMATY).strftime("%d.%m.%Y %H:%M"), "name": name,
            "contact": contact, "city": city, "ship": ship_name, "lines": lines,
            "loader": loader, "fee": fee, "delivery": dlv, "total": total}
    def notify_owner():                        # PDF и Telegram — в фоне, клиент не ждёт
        try:
            pdf = build_pdf(data)
            pdf_store(number, pdf)             # накладная откроется мгновенно, без запроса в МойСклад
            caption = f"🛒 Заказ {source} № {number}\n{name} · {contact}\n{city} · {ship_name}"[:1000]   # состав и суммы — в PDF
            try:                                   # push в панель: звук и счётчик на иконке
                import push
                push.notify(f"🛒 Заказ № {number}", f"{name} · {fmt(total)} ₸ · {city}", "/admin#orders", perm="orders", tag=f"o{number}")
            except Exception as e:
                print("Push о заказе:", e, flush=True)
            try:                                   # номер последнего заказа — для счётчика новых заказов в панели
                import inbox
                with inbox.db() as d:
                    inbox.set_setting(d, "last_order", str(number))
            except Exception as e:
                print("Последний заказ не сохранён:", e, flush=True)
            if notif_on("order"):
                tg("sendDocument", chat_id=OWNER, caption=caption, _files={"document": (f"AMURA-{number}.pdf", pdf, "application/pdf")})
                print(f"Заказ {number}: уведомление владельцу отправлено", flush=True)
        except Exception as e:                 # заказ уже в МойСклад — сбой Telegram не должен ломать ответ клиенту
            print("Заказ", number, "Telegram не ответил:", e, flush=True)
            alert("notify", f"заказ № {number} записан в МойСклад, но PDF в Telegram не ушёл: {str(e)[:200]}")

    notify_bg(notify_owner)
    if retail and "Яндекс Экспресс" in ship_name:
        def notify_express():                  # срочный: сотрудникам — собрать сейчас; курьер вызовется после «Собран»
            text = f"🔥 Express № {number} — собрать срочно. {name}, {fmt(total)} ₸. Курьер вызовется сам после «Отметить собранным»."
            try:
                import push
                push.notify(f"🔥 Express № {number}", "Собрать срочно — курьер выедет после «Собран»", "/admin#express", perm="orders", tag=f"x{number}")
            except Exception as e:
                print("Push Express:", e, flush=True)
            notify_staff(f"x{number}", text)
        notify_bg(notify_express)

    return dict(ok=True, number=number, orderId=order.get("id", ""), total=total, startToken=f"{number}_{tok}",
                pdfUrl=f"{PUBLIC_URL}/order/{number}/pdf?t={tok}", _data=data), 200


# ---------- PDF ----------
def order_positions(oid):
    """Все позиции заказа. Без expand: с полными карточками товаров МойСклад на больших заказах не успевает ответить.
    Названия берём из справочника каталога, недостающие — короткими пачками."""
    rows, off = [], 0
    while True:
        part = ms("GET", f"/entity/customerorder/{oid}/positions", params={"limit": 1000, "offset": off}, timeout=25)["rows"]
        rows += part
        if len(part) < 1000 or off > 10000:
            break
        off += 1000
    need = {}
    for p in rows:
        a = p["assortment"]
        a["id"] = a["meta"]["href"].rstrip("/").rsplit("/", 1)[-1]
        if a["id"] not in _names:
            need.setdefault(a["meta"]["type"], []).append(a["id"])
    for typ, ids in need.items():
        ids = list(dict.fromkeys(ids))
        for k in range(0, len(ids), 40):
            part = ids[k:k + 40]
            try:
                for r in ms("GET", f"/entity/{typ}", params={"filter": ";".join(f"id={i}" for i in part), "limit": 100}, timeout=20)["rows"]:
                    _names[r["id"]] = (r.get("name", ""), r.get("code", ""))
            except Exception as e:
                print("Названия позиций пачкой не получены:", typ, e, flush=True)
            for i in part:
                if i not in _names:
                    try:
                        r = ms("GET", f"/entity/{typ}/{i}", timeout=15)
                        _names[i] = (r.get("name", ""), r.get("code", ""))
                    except Exception as e:
                        print("Название позиции не получено:", i, e, flush=True)
    for p in rows:
        a = p["assortment"]
        a["name"], a["code"] = _names.get(a["id"], ("Товар", ""))
    return rows


def order_from_ms(number, oid=None):
    if oid:                                    # id известен (из списка заказов) — без поиска по номеру, быстрее
        o = ms("GET", f"/entity/customerorder/{oid}", params={"expand": "agent"}, timeout=15)
        if o.get("name") != str(number):
            return None
    else:
        rows = ms("GET", "/entity/customerorder", params={"filter": f"name={number}", "limit": 1, "expand": "agent"}, timeout=15)["rows"]
        if not rows:
            return None
        o = rows[0]
    o["positions"] = {"rows": order_positions(o["id"])}
    desc = (o.get("description") or "").split("\n")
    lines, loader, fee = [], 0, 0
    for p in o["positions"]["rows"]:
        a, price, qty = p["assortment"], p["price"] / 100, p["quantity"]
        if a.get("code") == LOADER_CODE:
            loader += price * qty
        elif a["meta"]["type"] == "service" and a.get("name") == FEE_NAME:
            fee += price * qty
        else:
            lines.append({"id": a.get("id", ""), "name": a["name"], "code": a.get("code", ""), "qty": int(qty), "price": price})
    who = desc[1] if len(desc) > 1 else o["agent"]["name"]
    return {"number": o["name"],
            "date": datetime.strptime(o["moment"][:16], "%Y-%m-%d %H:%M").strftime("%d.%m.%Y %H:%M"),
            "name": who.split(",")[0], "contact": ",".join(who.split(",")[1:]).strip(),
            "city": (desc[2].replace("Город: ", "") if len(desc) > 2 else ""),
            "ship": (desc[3].replace("Отправка: ", "") if len(desc) > 3 else ""),
            "lines": lines, "loader": loader, "fee": fee, "total": o["sum"] / 100}


def build_pdf(o):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm,
                            title=f"AMURA — заказ {o['number']}")
    h = ParagraphStyle("h", fontName="DVB", fontSize=15, leading=19)
    n = ParagraphStyle("n", fontName="DV", fontSize=9.5, leading=13)
    c = ParagraphStyle("c", fontName="DV", fontSize=9, leading=11.5)
    el = [Paragraph(f"Заказ покупателя № {o['number']} от {o['date']}", h), Spacer(1, 4 * mm),
          Paragraph("<b>Поставщик:</b> AMURA Cosmetics, Казахстан", n),
          Paragraph(f"<b>Покупатель:</b> {o['name']}, {o['contact']}", n),
          Paragraph(f"<b>Город:</b> {o['city']} &nbsp;&nbsp; <b>Отправка:</b> {o['ship']}", n), Spacer(1, 5 * mm)]
    rows = [["№", "Товар", "Кол-во", "Цена, ₸", "Сумма, ₸"]]
    for i, l in enumerate(o["lines"], 1):
        rows.append([str(i), Paragraph(l["name"], c), fmt(l["qty"]), fmt(l["price"]), fmt(l["qty"] * l["price"])])
    k = len(rows)
    if o["loader"]:
        rows.append(["", "Услуга грузчика", "1", fmt(o["loader"]), fmt(o["loader"])])
    if o.get("fee"):
        rows.append(["", f"{FEE_NAME} 0,95%", "", "", fmt(o["fee"])])
    if o.get("delivery"):
        rows.append(["", DELIVERY_NAME, "", "", fmt(o["delivery"])])
    rows.append(["", "Итого к оплате", "", "", fmt(o["total"])])
    t = Table(rows, colWidths=[9 * mm, 95 * mm, 18 * mm, 28 * mm, 30 * mm], repeatRows=1)
    t.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), "DV", 9), ("FONT", (0, 0), (-1, 0), "DVB", 9), ("FONT", (0, -1), (-1, -1), "DVB", 10),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0E3B2C")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ALIGN", (2, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, k - 1), 0.4, colors.HexColor("#C9D3CE")),
        ("LINEABOVE", (0, k), (-1, k), 0.8, colors.HexColor("#0E3B2C")),
        ("LINEABOVE", (0, -1), (-1, -1), 0.8, colors.HexColor("#0E3B2C")),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    el += [t, Spacer(1, 6 * mm)]
    el += [Paragraph("Цены указаны в тенге. Менеджер свяжется с вами для подтверждения, оплаты и отправки.", n)]
    doc.build(el)
    return buf.getvalue()


_pdfs = {}                    # номер заказа -> PDF (последние 200)
_odata = {}                   # номер заказа -> данные, по которым собран PDF (для Excel без второго запроса в МойСклад)


def pdf_store(number, pdf, o=None):
    _pdfs[str(number)] = pdf
    if o:
        _odata[str(number)] = o
    while len(_pdfs) > 200:
        k = next(iter(_pdfs))
        _pdfs.pop(k)
        _odata.pop(k, None)


_thumbs = {}                   # id товара -> PNG-миниатюра для Excel (или b"" — фото нет)


def _thumb_png(pid):
    """Фото товара для Excel: webp с сайта → PNG 96×96 на белом фоне (Excel не показывает webp)."""
    if pid in _thumbs:
        return _thumbs[pid]
    data = b""
    try:
        path = os.path.join(_here, "img", f"{pid}.webp")
        if os.path.exists(path):
            with open(path, "rb") as f:
                raw = f.read()
        else:
            r = _site_get(f"{SITE_URL}/img/{pid}.webp", timeout=6)
            raw = r.content if r.ok else b""
        if raw:
            from PIL import Image
            im = Image.open(io.BytesIO(raw)).convert("RGBA")
            im.thumbnail((96, 96))
            bg = Image.new("RGB", (96, 96), "white")
            bg.paste(im, ((96 - im.width) // 2, (96 - im.height) // 2), im)
            out = io.BytesIO()
            bg.save(out, "PNG", optimize=True)
            data = out.getvalue()
    except Exception as e:
        print("Фото для Excel:", pid, e, flush=True)
    if len(_thumbs) > 2000:
        _thumbs.clear()
    _thumbs[pid] = data
    return data


def build_xlsx(o):
    from concurrent.futures import ThreadPoolExecutor
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XImage
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = f"Заказ {o['number']}"[:31]
    ws.append([f"Заказ покупателя № {o['number']} от {o['date']}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Покупатель: {o['name']}, {o['contact']}"])
    ws.append([f"Город: {o['city']}    Отправка: {o['ship']}"])
    ws.append([])
    ws.append(["№", "Фото", "Код", "Товар", "Кол-во", "Цена, ₸", "Сумма, ₸"])
    for c in ws[5]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0E3B2C")
    ids = list({l.get("id") for l in o["lines"] if l.get("id")})
    with ThreadPoolExecutor(8) as ex:                    # фото подтягиваются параллельно
        pics = dict(zip(ids, ex.map(_thumb_png, ids)))
    for i, l in enumerate(o["lines"], 1):
        r = 5 + i
        ws.append([i, "", l.get("code", ""), l["name"], l["qty"], l["price"], f"=E{r}*F{r}"])
        png = pics.get(l.get("id"))
        if png:
            img = XImage(io.BytesIO(png))
            img.width = img.height = 60
            ws.add_image(img, f"B{r}")
        ws.row_dimensions[r].height = 48
    last = 5 + len(o["lines"])
    if o["loader"]:
        ws.append(["", "", "", "Услуга грузчика", 1, o["loader"], o["loader"]])
    if o.get("fee"):
        ws.append(["", "", "", f"{FEE_NAME} 0,95%", "", "", o["fee"]])
    ws.append(["", "", "", "Итого к оплате", "", "", o["total"]])
    ws.cell(ws.max_row, 4).font = ws.cell(ws.max_row, 7).font = Font(bold=True)
    for row in ws.iter_rows(min_row=6, max_row=ws.max_row, min_col=6, max_col=7):
        for c in row:
            c.number_format = "#,##0"
    for col, w in zip("ABCDEFG", (5, 10, 9, 56, 8, 11, 13)):
        ws.column_dimensions[col].width = w
    for r in range(6, last + 1):
        for c in range(1, 8):
            ws.cell(r, c).alignment = Alignment(wrap_text=(c == 4), vertical="center")
    ws.freeze_panes = "A6"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


_pdf_busy = set()
_pdf_fail = {}                # номер -> время неудачи: не долбим МойСклад повторами
_pdf_ver = {}                 # номер заказа -> время изменения заказа в МойСклад, по которому собран PDF


def pdf_prepare(orders):
    """Заранее собрать PDF для заказов [(номер, id, время изменения)]: «PDF» в панели открывается сразу.
    Заказ изменили (в панели или прямо в МойСклад) — PDF пересобирается."""
    todo = []
    for n, i, *u in orders:
        n, upd = str(n), (u[0] if u else None)
        if n in _pdf_busy or (n in _pdfs and (upd is None or _pdf_ver.get(n) == upd)) or time.time() - _pdf_fail.get(n, 0) < 900:
            continue
        todo.append((n, i, upd))
    if not todo:
        return
    _pdf_busy.update(n for n, _, _ in todo)

    def run():
        for n, i, upd in todo:
            try:
                o = order_from_ms(n, i)
                if o:
                    pdf_store(n, build_pdf(o), o)
                    _pdf_ver[n] = upd
            except Exception as e:
                _pdf_fail[n] = time.time()
                print("PDF заранее не собран:", n, e, flush=True)
            finally:
                _pdf_busy.discard(n)
    threading.Thread(target=run, daemon=True).start()


@bp.route("/order/<number>/pdf")
def order_pdf(number):
    if not hmac.compare_digest(sign(number), request.args.get("t", "")):
        return "Ссылка недействительна", 403
    pdf = _pdfs.get(str(number))
    if pdf is None:
        try:
            o = order_from_ms(number)
        except Exception as e:                 # МойСклад завис — не пугаем клиента ошибкой и не шлём оповещение
            print("PDF заказа", number, "— МойСклад не ответил:", e, flush=True)
            return Response("МойСклад отвечает медленно. Обновите страницу через минуту.", 503, mimetype="text/plain; charset=utf-8",
                            headers={"Retry-After": "30"})
        if not o:
            return "Заказ не найден", 404
        pdf = build_pdf(o)
        pdf_store(number, pdf, o)
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="AMURA-{number}.pdf"'})


@bp.route("/order/<number>/xlsx")
def order_xlsx(number):
    if not hmac.compare_digest(sign(number), request.args.get("t", "")):
        return "Ссылка недействительна", 403
    o = _odata.get(str(number)) if str(number) in _pdfs else None
    if o is None:
        try:
            o = order_from_ms(number, request.args.get("id") if re.fullmatch(r"[0-9a-f-]{36}", request.args.get("id", "")) else None)
        except Exception as e:
            print("Excel заказа", number, "— МойСклад не ответил:", e, flush=True)
            return Response("МойСклад отвечает медленно. Попробуйте через минуту.", 503, mimetype="text/plain; charset=utf-8")
        if not o:
            return "Заказ не найден", 404
    return Response(build_xlsx(o), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="AMURA-{number}.xlsx"'})


# ---------- бот: /start <номер>_<подпись> ----------
@bp.route("/alert-test/<secret>")
def alert_test(secret):
    """Проверка оповещений: открыть ссылку — владельцу придёт тестовое сообщение."""
    if not HOOK_SECRET or not hmac.compare_digest(secret, HOOK_SECRET):
        return "", 403
    alert("test", "тест оповещений — всё работает", every=0)
    return jsonify(ok=True)


@bp.route("/tg/<secret>", methods=["POST"])
def tg_webhook(secret):
    if not HOOK_SECRET or not hmac.compare_digest(secret, HOOK_SECRET):
        return "", 403
    u = request.get_json(silent=True) or {}
    if u.get("callback_query"):
        if str(u["callback_query"].get("data") or "").startswith("lg:"):      # «Это вы входите?» — система AMURA и сайт
            login_callback(u["callback_query"])
            return "", 200
        if str(u["callback_query"].get("data") or "").startswith("sup:"):     # сосед-поставщик: «Есть, готовлю» / «Нет в наличии»
            import sup_orders
            sup_orders.on_callback(u["callback_query"])
            return "", 200
        handle_owner_callback(u["callback_query"])
        return "", 200
    msg = u.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    text = msg.get("text", "")
    if not chat:
        return "", 200
    if str(chat) in _tg_wait and not text.startswith("/"):    # вход через Telegram ждёт номер — не в «Сообщения»
        handle_tg_phone(msg, chat)
        return "", 200
    if msg.get("reply_to_message") and _is_staff(chat):   # менеджер ответил на уведомление о клиенте — текст или голос клиенту
        try:
            import inbox
            if inbox.staff_reply(chat, msg):
                return "", 200
        except Exception as e:
            print("Ответ менеджера из Telegram:", e, flush=True)
    if text.strip().split("@")[0] == "/id":          # менеджер узнаёт свой chat_id, чтобы владелец добавил его в уведомления
        tg("sendMessage", chat_id=chat, text=f"Ваш chat_id: {chat}\nПередайте его владельцу, чтобы получать уведомления.")
        return "", 200
    sm = re.match(r"^/start\s+stf_([A-Za-z0-9]{10,40})$", text.strip())
    if sm:                                           # сотрудник открыл ссылку-приглашение из панели
        try:
            import team
            st = team.accept_invite(sm.group(1), chat, msg.get("from") or {})
        except Exception as e:
            print("Приглашение не принято:", e, flush=True)
            st = None
        if st:
            tg("sendMessage", chat_id=chat, text=f"{st['name']}, вы добавлены в команду AMURA ✅\nУведомления по клиентам будут приходить сюда. Вход в панель: страница /admin, введите свой @username и код из этого чата.")
            tg("sendMessage", chat_id=OWNER, text=f"✅ В команду добавлен: {st['name']}" + (f" (@{st['username']})" if st["username"] else ""))
        else:
            tg("sendMessage", chat_id=chat, text="Приглашение недействительно или устарело. Попросите владельца создать новое.")
        return "", 200
    pm = re.match(r"^/start\s+sup_([A-Za-z0-9]{10,40})$", text.strip())
    if pm:                                           # сосед-поставщик подключает Telegram по ссылке из «Поставщиков»
        import suppliers
        nm = suppliers.bind_tg(pm.group(1), chat)
        if nm:
            tg("sendMessage", chat_id=chat, text=f"Готово ✅ Вы подключены к AMURA как поставщик «{nm}». Сюда будут приходить заказы: "
               "что приготовить и к какому времени. Отвечайте кнопками под сообщением.")
            tg("sendMessage", chat_id=OWNER, text=f"✅ Поставщик «{nm}» подключил Telegram — заказы будут приходить ему с кнопками.")
        else:
            tg("sendMessage", chat_id=chat, text="Ссылка недействительна или уже использована. Попросите AMURA прислать новую.")
        return "", 200
    am = re.match(r"^/start\s+adm_([A-Za-z0-9]{20,40})$", text.strip())
    if am:
        import admin
        admin.handle_admin_login(am.group(1), chat)
        return "", 200
    lm = re.match(r"^/start\s+login_([A-Za-z0-9]{20,40})$", text.strip())
    if lm:
        handle_tg_login(lm.group(1), msg.get("from") or {}, chat)
        return "", 200
    m = re.match(r"^/start\s+(\S+?)_([0-9a-f]{12})$", text.strip())
    if m and hmac.compare_digest(sign(m.group(1)), m.group(2)):
        o = order_from_ms(m.group(1))
        if o:
            sent = tg("sendDocument", chat_id=chat, caption=f"Ваш заказ AMURA № {o['number']} на {fmt(o['total'])} ₸.",
                      _files={"document": (f"AMURA-{o['number']}.pdf", build_pdf(o), "application/pdf")})
            tg("sendMessage", chat_id=chat, text=pay_text())   # реквизиты — только в мессенджер клиента, не на сайте и не в PDF
            try:                                   # клиент появляется в «Сообщениях» панели — можно сразу ему написать
                import inbox
                doc_id = ((sent or {}).get("result") or {}).get("document", {}).get("file_id", "")
                inbox.note_invoice(chat, msg.get("from") or {}, o["number"], o["total"], doc_id)
            except Exception as e:
                print("Накладная: диалог в панели не создан:", e, flush=True)
            user = (msg.get("from") or {}).get("username", "")
            if notif_on("invoice"):
                tg("sendMessage", chat_id=OWNER, text=f"Клиент @{user or chat} получил накладную по заказу № {o['number']}")
            return "", 200
    doc = msg.get("document") or {}
    media = msg.get("voice") or msg.get("audio") or msg.get("video_note")                # голосовые, аудио, «кружки»
    pdf = doc if (doc.get("mime_type") == "application/pdf" or str(doc.get("file_name", "")).lower().endswith(".pdf")) else None
    vid = msg.get("video")
    if msg.get("photo") or media or vid or doc or (text and not text.startswith("/")):
        try:                                       # обычное сообщение клиента — в инбокс (ИИ или менеджер)
            import inbox
            photo = msg["photo"][-1]["file_id"] if msg.get("photo") else (doc["file_id"] if doc.get("mime_type", "").startswith("image/") else None)
            voice = media["file_id"] if media else None
            att = None                                                                        # вложение для показа в панели
            if msg.get("voice") or msg.get("audio"):
                att = {"t": "voice" if msg.get("voice") else "audio", "id": media["file_id"], "dur": media.get("duration", 0)}
            elif vid or msg.get("video_note"):
                v = vid or msg["video_note"]
                att = {"t": "video", "id": v["file_id"], "dur": v.get("duration", 0)}
            elif doc and not str(doc.get("mime_type", "")).startswith("image/"):
                att = {"t": "doc", "id": doc["file_id"], "name": doc.get("file_name", "файл"), "size": doc.get("file_size", 0), "mime": doc.get("mime_type", "")}
            cap = text or msg.get("caption", "")
            if att and att["t"] == "doc" and not pdf:
                cap = (f"📎 Файл «{att['name']}»" + (f"\n{cap}" if cap else ""))
            elif att and att["t"] == "video":
                cap = "🎥 Видео" + (f"\n{cap}" if cap else "")
            threading.Thread(target=inbox.on_client_message, args=(chat, msg.get("from") or {}, cap, photo, voice, ({"id": pdf["file_id"], "name": pdf.get("file_name", "документ.pdf"), "size": pdf.get("file_size", 0)} if pdf else None), att), daemon=True).start()
            return "", 200
        except Exception as e:
            print("Инбокс недоступен:", e, flush=True)
    tg("sendMessage", chat_id=chat, text="Здравствуйте! Это бот заказов AMURA. Оформите заказ на сайте — и накладная придёт сюда.")
    return "", 200


# =====================================================================
#  Раздел «Я»: вход по SMS-коду (Mobizon) или через Telegram, история заказов.
#  Все данные клиента — в МойСклад (контрагент с тегом «сайт» + доп. поле «Сайт: Telegram ID»).
#  Сессия — подписанный токен (без базы данных).
# =====================================================================
import base64
import secrets

SESSION_DAYS = 180
ATTR_TGID = "Сайт: Telegram ID"
MOBIZON_KEY = os.environ.get("MOBIZON_API_KEY", "")
MOBIZON_FROM = os.environ.get("MOBIZON_FROM", "")            # имя отправителя, если зарегистрировано
SMS_DAILY_LIMIT = int(os.environ.get("SMS_DAILY_LIMIT", "300"))
SMS_TEXT = "AMURA: код для входа {code}. Никому не сообщайте его."


def _b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def make_token(cid):
    body = _b64(json.dumps({"c": cid, "e": int(time.time()) + SESSION_DAYS * 86400}).encode())
    return body + "." + hmac.new(ORDER_SECRET, body.encode(), hashlib.sha256).hexdigest()[:32]


def session_cid():
    h = request.headers.get("Authorization", "")
    return token_cid(h[7:]) if h.startswith("Bearer ") else None


def token_cid(tok):
    """Контрагент по токену входа покупателя (кабинет на сайте); None — токен неверный или истёк."""
    try:
        body, sig = str(tok or "").split(".")
        if not hmac.compare_digest(sig, hmac.new(ORDER_SECRET, body.encode(), hashlib.sha256).hexdigest()[:32]):
            return None
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return live_cid(data["c"]) if data["e"] > time.time() else None
    except Exception:
        return None


_live = {}     # cid -> (время, cid главной карточки)


def live_cid(cid):
    """Карточку-дубль, сведённую в архив («Дубль → Имя (id)»), заменяет главной — чтобы вход и заказы шли туда."""
    hit = _live.get(cid)
    if hit and 0 <= time.time() - hit[0] < 3600:
        return hit[1]
    try:
        cp = ms("GET", f"/entity/counterparty/{cid}")
    except Exception:
        return cid
    to = cid
    if cp.get("archived"):
        m = re.search(r"Дубль → .*\(([0-9a-f-]{36})\)", cp.get("description") or "")
        main = cp_by_phone(cp["phone"]) if not m and cp.get("phone") else None
        to = m.group(1) if m else (main or {}).get("id", cid)
    _live[cid] = (time.time(), to)
    return to


def tg_attr():
    def load():
        rows = ms("GET", "/entity/counterparty/metadata/attributes").get("rows", [])
        for r in rows:
            if r["name"] == ATTR_TGID:
                return r
        return ms("POST", "/entity/counterparty/metadata/attributes", json={"name": ATTR_TGID, "type": "string", "required": False})
    return cached("tgattr", 86400, load)


def set_tg_id(cid, tg_id):
    ms("PUT", f"/entity/counterparty/{cid}", json={"attributes": [{"meta": tg_attr()["meta"], "value": str(tg_id)}]})


# ---------- избранное клиента: поле «Сайт: избранное» в карточке контрагента МойСклад ----------
ATTR_FAV = "Сайт: избранное"
FAV_MAX = 300


def fav_attr():
    def load():
        rows = ms("GET", "/entity/counterparty/metadata/attributes").get("rows", [])
        for r in rows:
            if r["name"] == ATTR_FAV:
                return r
        return ms("POST", "/entity/counterparty/metadata/attributes", json={"name": ATTR_FAV, "type": "text", "required": False})
    return cached("favattr", 86400, load)


def _clean_ids(ids):
    out = []
    for i in ids or []:
        i = str(i)
        if re.fullmatch(r"[0-9a-f-]{36}", i) and i not in out:
            out.append(i)
    return out[:FAV_MAX]


@bp.route("/fav", methods=["GET", "PUT", "OPTIONS"])
def fav():
    if request.method == "OPTIONS":
        return "", 204
    cid = session_cid()
    if not cid:
        return jsonify(ok=False, error="Войдите заново"), 401
    meta_ = fav_attr()["meta"]
    if request.method == "PUT":
        ids = _clean_ids((request.get_json(silent=True) or {}).get("ids"))
        ms("PUT", f"/entity/counterparty/{cid}", json={"attributes": [{"meta": meta_, "value": " ".join(ids)}]})
        return jsonify(ok=True, ids=ids)
    cp = ms("GET", f"/entity/counterparty/{cid}")
    val = next((a.get("value") or "" for a in cp.get("attributes") or [] if a.get("name") == ATTR_FAV), "")
    return jsonify(ok=True, ids=_clean_ids(str(val).split()))


def norm_phone(v):
    d = re.sub(r"\D", "", str(v or ""))[:15]
    if len(d) == 11 and d[0] == "8":
        d = "7" + d[1:]
    elif len(d) == 10:
        d = "7" + d
    return d


def _phone_searches(p10):
    # МойСклад ищет подстрокой, а номер в карточке бывает записан как угодно:
    # «+7 (701) 234-56-78», «8 701 234 56 78», «87012345678» — пробуем разные куски
    return [p10, f"{p10[3:6]}-{p10[6:8]}-{p10[8:]}", f"{p10[3:6]} {p10[6:8]} {p10[8:]}", p10[3:]]


def _mirror_agent_ids(p10):
    """Клиенты с этим номером из копии базы (если она включена) — поиск по цифрам, без оглядки на формат."""
    try:
        import mirror
        if not mirror.enabled():
            return []
        with mirror.db() as d:
            rows = d.run("SELECT id, phone FROM ms_agent WHERE deleted=0 AND archived=0 AND phone LIKE %s",
                         ("%" + p10[-2:],), many=True)
        return [r[0] for r in rows if norm_phone(r[1])[-10:] == p10]
    except Exception:
        return []


def cp_by_phone(phone):
    """Ищет клиента по номеру, как бы номер ни был записан в МойСклад, — чтобы не плодить дубли."""
    p10 = norm_phone(phone)[-10:]
    if len(p10) < 10:
        return None
    live = []
    for cid in _mirror_agent_ids(p10):
        try:
            r = ms("GET", f"/entity/counterparty/{cid}")
        except Exception:
            continue
        if not r.get("archived") and norm_phone(r.get("phone", ""))[-10:] == p10:
            live.append(r)
    if live:                      # несколько карточек с номером — берём самую старую, как и при поиске в МойСклад
        return min(live, key=lambda r: r.get("created") or "")
    seen = set()
    for q in _phone_searches(p10):
        rows = ms("GET", "/entity/counterparty", params={"search": q, "limit": 50})["rows"]
        hits = [r for r in rows if r["id"] not in seen and norm_phone(r.get("phone", ""))[-10:] == p10]
        if hits:
            hits.sort(key=lambda r: (bool(r.get("archived")), r.get("created") or ""))
            return hits[0]
        seen.update(r["id"] for r in rows)
    return None


def cp_by_tg(tg_id, username):
    href = tg_attr()["meta"]["href"]
    # и архивные: у сведённого дубля остался Telegram ID — ведём клиента в главную карточку
    rows = ms("GET", "/entity/counterparty", params={"filter": f"{href}={tg_id};archived=true;archived=false", "limit": 5})["rows"]
    rows.sort(key=lambda r: bool(r.get("archived")))
    if rows:
        cid = live_cid(rows[0]["id"])
        return rows[0] if cid == rows[0]["id"] else ms("GET", f"/entity/counterparty/{cid}")
    if username:
        for r in ms("GET", "/entity/counterparty", params={"search": f"@{username}", "limit": 5})["rows"]:
            if f"@{username}".lower() in (r.get("description", "") + " " + r.get("name", "")).lower():
                return r
    return None


def profile(cp):
    desc = cp.get("description") or ""
    tgu = re.search(r"Telegram: @(\w+)", desc)
    name = re.sub(r"\s*\([^)]*\)$", "", cp.get("name", ""))
    return {"name": "" if name == "Новый клиент сайта" else name, "phone": norm_phone(cp.get("phone", "")),
            "telegram": tgu.group(1) if tgu else "", "city": cp.get("actualAddress", "") or ""}


def client_ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()


# ---------- вход по SMS ----------
class _SmsStore:
    """Коды SMS и счётчики — в базе (setting), а не в памяти процесса: перезапуск сервера или другой процесс
    не делают присланный код «неверным» (05.11.2026). В базе только хэш кода, время и число попыток."""
    PFX = "smscode:"

    def _db(self):
        import inbox
        return inbox, inbox.db()

    def get(self, phone, default=None):
        inbox, db = self._db()
        with db as d:
            v = inbox.get_setting(d, self.PFX + phone, "")
        try:
            return json.loads(v) if v else default
        except Exception:
            return default

    def __setitem__(self, phone, v):
        inbox, db = self._db()
        with db as d:
            inbox.set_setting(d, self.PFX + phone, json.dumps(v))

    def pop(self, phone, default=None):
        v = self.get(phone, default)
        inbox, db = self._db()
        with db as d:
            d.run("DELETE FROM setting WHERE key=%s", (self.PFX + phone,))
        return v


_codes = _SmsStore()   # phone -> {"h": hash кода, "t": время, "tries": n, "sent": [время отправок за час]}


def _sms_day_add(n=0):
    """Сколько SMS отправлено сегодня (Алматы); n=1 — плюс одна. Хранится в базе (setting «smsday»)."""
    import inbox
    today = datetime.now(ALMATY).strftime("%Y-%m-%d")
    with inbox.db() as d:
        try:
            v = json.loads(inbox.get_setting(d, "smsday", "") or "{}")
        except Exception:
            v = {}
        cnt = v.get("n", 0) if v.get("d") == today else 0
        if n:
            cnt += n
            inbox.set_setting(d, "smsday", json.dumps({"d": today, "n": cnt}))
    return cnt


def _tail(phone):
    return "…" + str(phone)[-4:]


def send_sms(phone, text):
    params = {"output": "json", "api": "v1", "apiKey": MOBIZON_KEY, "recipient": phone, "text": text}
    if MOBIZON_FROM:
        params["from"] = MOBIZON_FROM
    r = requests.post("https://api.mobizon.kz/service/message/sendsmsmessage", data=params, timeout=20).json()
    if r.get("code") != 0:
        raise RuntimeError(r.get("message") or "SMS не отправлено")


@bp.route("/auth/sms/send", methods=["POST", "OPTIONS"])
def auth_sms_send():
    if request.method == "OPTIONS":
        return "", 204
    if not MOBIZON_KEY:
        return jsonify(ok=False, error="Вход по SMS пока недоступен. Войдите через Telegram"), 503
    phone = norm_phone((request.get_json(silent=True) or {}).get("phone"))
    if not re.fullmatch(r"77\d{9}", phone):
        return jsonify(ok=False, error="Укажите казахстанский номер: +7 7__ ___ __ __"), 400
    now = time.time()
    prev = _codes.get(phone) or {}
    sent = [t for t in prev.get("sent", []) if now - t < 3600]      # не больше 3 кодов в час на номер — тоже из базы
    if too_many("smsip:" + client_ip(), limit=5, window=3600) or len(sent) >= 3:
        return jsonify(ok=False, error="Слишком много кодов. Попробуйте через час или войдите через Telegram"), 429
    if prev.get("t") and now - prev["t"] < 60:
        return jsonify(ok=False, error="Код уже отправлен, подождите минуту"), 429
    if _sms_day_add() >= SMS_DAILY_LIMIT:
        return jsonify(ok=False, error="Вход по SMS временно недоступен. Войдите через Telegram"), 503
    code = f"{secrets.randbelow(1000000):06d}"
    try:
        send_sms(phone, SMS_TEXT.format(code=code))
    except Exception as e:
        print(f"SMS не отправлено ({_tail(phone)}): {str(e)[:200]}", flush=True)   # причина отказа Mobizon — в журнал, без номера
        return jsonify(ok=False, error=f"Не удалось отправить SMS: {e}"), 502
    if _sms_day_add(1) == SMS_DAILY_LIMIT:
        tg("sendMessage", chat_id=OWNER, text=f"⚠️ Сайт: за сегодня отправлено {SMS_DAILY_LIMIT} SMS — лимит, вход по SMS остановлен до завтра")
    _codes[phone] = {"h": hashlib.sha256((code + phone).encode()).hexdigest(), "t": now, "tries": 0, "sent": sent + [now]}
    return jsonify(ok=True)


def login_phone(phone, name="", cid=None, tg_note=""):
    """Вход по проверенному номеру (SMS или Telegram «Поделиться номером»): тот же клиент МойСклад, что и раньше по этому номеру.
    Нет такого — номер записываем клиенту cid (вошёл раньше без номера / меняет номер), иначе новый. → (cp, новый ли)."""
    cp = cp_by_phone(phone)       # номер подтверждён — если клиент уже покупал, увидит свою историю
    if not cp and cid:
        ms("PUT", f"/entity/counterparty/{cid}", json={"phone": "+" + phone})
        cp = ms("GET", f"/entity/counterparty/{cid}")
    new = cp is None
    if new:
        cp = ms("POST", "/entity/counterparty", json={
            "name": name or "Новый клиент сайта", "companyType": "individual", "tags": ["сайт"],
            "phone": "+" + phone, "description": "Клиент с сайта" + (f"\n{tg_note}" if tg_note else "")})
    elif "сайт" not in (cp.get("tags") or []):
        ms("PUT", f"/entity/counterparty/{cp['id']}", json={"tags": sorted(set((cp.get("tags") or []) + ["сайт"]))})
    return cp, new


@bp.route("/auth/sms/verify", methods=["POST", "OPTIONS"])
def auth_sms_verify():
    if request.method == "OPTIONS":
        return "", 204
    d = request.get_json(silent=True) or {}
    phone, code = norm_phone(d.get("phone")), re.sub(r"\D", "", str(d.get("code", "")))
    v = _codes.get(phone)
    if not v or not v.get("h") or time.time() - v.get("t", 0) > 600:
        return jsonify(ok=False, error="Код устарел, запросите новый"), 400
    v["tries"] = v.get("tries", 0) + 1
    if v["tries"] > 5:
        _codes[phone] = {"sent": v.get("sent", [])}             # код сгорел, счётчик отправок за час остаётся
        return jsonify(ok=False, error="Слишком много попыток, запросите новый код"), 429
    if not hmac.compare_digest(v.get("h", ""), hashlib.sha256((code + phone).encode()).hexdigest()):
        _codes[phone] = v
        return jsonify(ok=False, error="Неверный код"), 400
    _codes[phone] = {"sent": v.get("sent", [])}
    cp, new = login_phone(phone, cid=session_cid())        # вошёл без номера (Telegram) и подтверждает его — тот же клиент
    if d.get("consent") is True:
        try:
            save_consent(cp["id"], "вход по SMS")
        except Exception:
            pass
    return jsonify(ok=True, token=make_token(cp["id"]), needProfile=new or not profile(cp)["city"])


# ---------- вход через Telegram ----------
_tg_login = {}   # nonce -> {"t": время, "token": ..., "new": bool}


def device_of(ua):
    """Устройство и браузер по User-Agent — для подтверждения входа в боте («iPhone · Safari»)."""
    u = str(ua or "")
    dev = ("iPhone" if "iPhone" in u else "iPad" if "iPad" in u else "Android" if "Android" in u else "Windows" if "Windows" in u
           else "Mac" if "Macintosh" in u else "Linux" if "Linux" in u else "")
    br = ("Яндекс Браузер" if "YaBrowser" in u else "Edge" if "Edg/" in u else "Opera" if "OPR/" in u else "Firefox" if "Firefox" in u
          else "Chrome" if ("Chrome" in u or "CriOS" in u) else "Safari" if "Safari" in u else "")
    return " · ".join(x for x in (dev, br) if x) or "неизвестное устройство"


def login_ask(chat, what, device, at, prefix, nonce):
    """«Это вы входите?» с кнопками — вход выдаётся только после «Да» в том же чате (аудит безопасности 07.12.2026:
    чужая ссылка входа, открытая по ошибке, больше не отдаёт доступ тому, кто её прислал)."""
    when = datetime.fromtimestamp(at, ALMATY).strftime("%d.%m %H:%M")
    tg("sendMessage", chat_id=chat, text=f"🔐 Это вы входите {what}?\nУстройство: {device}\nВремя: {when} (Алматы)\n\n"
       "Если вы не нажимали «Войти» сами — нажмите «Нет».",
       reply_markup=json.dumps({"inline_keyboard": [[{"text": "✅ Да, это я", "callback_data": f"lg:{prefix}:{nonce}:ok"},
                                                      {"text": "❌ Нет, не я", "callback_data": f"lg:{prefix}:{nonce}:no"}]]}))


def login_callback(cq):
    """Кнопки «Да, это я» / «Нет, не я»: lg:a:<nonce> — система AMURA, lg:c:<nonce> — сайт (вход покупателя)."""
    data, chat = str(cq.get("data") or ""), str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
    parts = data.split(":")
    if len(parts) != 4:
        return
    _, kind, nonce, ans = parts
    if kind == "a":
        import admin
        text = admin.login_answer(nonce, chat, ans == "ok")
    else:
        text = _tg_answer(nonce, chat, ans == "ok")
    try:
        tg("answerCallbackQuery", callback_query_id=cq.get("id"), text=text[:190])
        msg = cq.get("message") or {}
        tg("editMessageText", chat_id=chat, message_id=msg.get("message_id"), text=(msg.get("text") or "") + "\n\n" + text)
    except Exception as e:
        print("Подтверждение входа: ответ не показан:", str(e)[:150], flush=True)


def _tg_answer(nonce, chat, yes):
    v = _tg_login.get(nonce)
    if not v or not v.get("pending") or str(v.get("chat")) != str(chat):
        return "Запрос входа устарел — нажмите «Войти через Telegram» на сайте ещё раз."
    p = v.pop("pending")
    if not yes:
        _tg_login.pop(nonce, None)
        alert("tglogin", f"покупатель (Telegram {chat}) отклонил вход на сайт: «это не я» — устройство {v.get('device', '?')}. "
              "Возможна попытка входа по чужой ссылке.", every=60)
        return "Вход отменён ❌ Никто не вошёл в ваш аккаунт."
    v.update(token=p["token"], cid=p["cid"], new=p["new"])
    return "Готово, вы вошли в AMURA ✅ Вернитесь на сайт."


@bp.route("/auth/tg/start", methods=["POST", "OPTIONS"])
def auth_tg_start():
    if request.method == "OPTIONS":
        return "", 204
    if too_many("tg:" + client_ip(), limit=20, window=600):
        return jsonify(ok=False, error="Слишком много попыток"), 429
    now = time.time()
    for k in [k for k, v in _tg_login.items() if now - v["t"] > 900]:
        _tg_login.pop(k, None)
    nonce = secrets.token_urlsafe(18).replace("-", "a").replace("_", "b")
    _tg_login[nonce] = {"t": now, "token": None, "new": False, "me": session_cid(), "device": device_of(request.headers.get("User-Agent")),
                        "site": RTL_URL if request.headers.get("Origin", "") in (RTL_URL, "https://www.amura.kz") else OPT_URL}
    return jsonify(ok=True, nonce=nonce)


@bp.route("/auth/tg/poll")
def auth_tg_poll():
    v = _tg_login.get(request.args.get("nonce", ""))
    if not v:
        return jsonify(ok=False, error="Ссылка устарела, нажмите «Войти через Telegram» ещё раз"), 404
    if v["token"]:
        _tg_login.pop(request.args["nonce"], None)
        if request.args.get("consent") == "1" and v.get("cid"):      # галочка согласия отмечена до входа (оба сайта)
            try:
                save_consent(v["cid"], "вход через Telegram")
            except Exception:
                pass
        return jsonify(ok=True, token=v["token"], needProfile=v["new"])
    return jsonify(ok=True, token=None)


_tg_wait = {}   # chat -> nonce: вход ждёт номер («📱 Поделиться номером»)
TG_ASK = "Чтобы войти, поделитесь номером телефона — кнопка ниже. Номер нужен для связи по заказам."
TG_KB = json.dumps({"keyboard": [[{"text": "📱 Поделиться номером", "request_contact": True}]], "resize_keyboard": True, "one_time_keyboard": True})


def handle_tg_login(nonce, user, chat):
    """/start login_<nonce>: вход не выдаём сразу — просим номер кнопкой (слово владельца 01.11.2026: номер обязателен)."""
    v = _tg_login.get(nonce)
    if not v:
        tg("sendMessage", chat_id=chat, text="Ссылка для входа устарела. Нажмите «Войти через Telegram» на сайте ещё раз.")
        return
    v.update(user=user, chat=chat)
    _tg_wait[str(chat)] = nonce
    tg("sendMessage", chat_id=chat, text=TG_ASK, reply_markup=TG_KB)


def handle_tg_phone(msg, chat):
    """Ответ в чате, где вход ждёт номер. Принимаем только свой контакт (contact.user_id == from.id — номер проверен Telegram).
    Текст или чужой контакт — просим нажать кнопку, вход не выдаём. Клиент — тот же, что по SMS с этим номером."""
    nonce = _tg_wait.get(str(chat))
    v = _tg_login.get(nonce or "")
    if not v:
        _tg_wait.pop(str(chat), None)
        tg("sendMessage", chat_id=chat, text="Ссылка для входа устарела. Нажмите «Войти через Telegram» на сайте ещё раз.",
           reply_markup=json.dumps({"remove_keyboard": True}))
        return
    c, frm = msg.get("contact") or {}, msg.get("from") or {}
    if not c or not frm.get("id") or str(c.get("user_id") or "") != str(frm["id"]):
        tg("sendMessage", chat_id=chat, text=("Это не ваш номер. " if c else "") + "Пожалуйста, нажмите кнопку «📱 Поделиться номером» ниже — "
           "так Telegram подтвердит ваш номер.", reply_markup=TG_KB)
        return
    phone = norm_phone(c.get("phone_number"))
    if len(phone) < 10:
        tg("sendMessage", chat_id=chat, text="Не удалось прочитать номер. Нажмите кнопку «📱 Поделиться номером» ещё раз.", reply_markup=TG_KB)
        return
    user = v.get("user") or frm
    tg_id, username = str(user.get("id", chat)), user.get("username", "")
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or username or ""
    note = f"Telegram: @{username}" if username else f"Telegram ID: {tg_id}"
    old = v.get("me") or (cp_by_tg(tg_id, username) or {}).get("id")      # вошёл раньше через Telegram без номера — тот же клиент
    cp, new = login_phone(phone, name, cid=old, tg_note=note)
    set_tg_id(cp["id"], tg_id)
    if username and f"@{username}".lower() not in (cp.get("description") or "").lower():     # Telegram — дополнительно к номеру
        ms("PUT", f"/entity/counterparty/{cp['id']}", json={"description": ((cp.get("description") or "").rstrip() + "\n" + note).strip()})
    _tg_wait.pop(str(chat), None)
    v["pending"] = {"token": make_token(cp["id"]), "cid": cp["id"], "new": new or not profile(cp)["city"]}   # выдаём после «Да»
    tg("sendMessage", chat_id=chat, text="Номер получен ✅", reply_markup=json.dumps({"remove_keyboard": True}))
    login_ask(chat, "на сайт AMURA", v.get("device", "неизвестное устройство"), v["t"], "c", nonce)
    tg("sendMessage", chat_id=chat, text="Сайт AMURA:",
       reply_markup=json.dumps({"inline_keyboard": [[{"text": "Открыть сайт", "url": v.get("site", OPT_URL) + "/#me"}]]}))


def handle_owner_callback(cq):
    return None   # подтверждение владельцем больше не нужно — номер подтверждает SMS


# ---------- профиль и история ----------
def _ms_conflict(e):
    """МойСклад 412 с кодом 3007: объект одновременно изменён другим запросом."""
    t = str(e)
    return t.startswith("МойСклад 412") and "3007" in t


@bp.route("/me", methods=["GET", "PATCH", "OPTIONS"])
def me():
    if request.method == "OPTIONS":
        return "", 204
    cid = session_cid()
    if not cid:
        return jsonify(ok=False, error="Войдите заново"), 401
    if request.method == "PATCH":
        d = request.get_json(silent=True) or {}
        name, city = str(d.get("name", "")).strip()[:80], str(d.get("city", "")).strip()[:80]
        if not name or not city:
            return jsonify(ok=False, error="Укажите имя и город"), 400
        ph = ""                                      # номер — только подтверждённый (SMS или Telegram), не из поля (01.11.2026)

        def put(cur):
            body = {"name": f"{name} ({city})", "actualAddress": city}
            ms("PUT", f"/entity/counterparty/{cid}", json=body)
        cur = ms("GET", f"/entity/counterparty/{cid}")
        try:
            put(cur)
        except RuntimeError as e:
            if not _ms_conflict(e):
                raise
            # 412 [3007] — контрагента в этот момент сохранял соседний запрос (телефон шлёт PATCH подряд): перечитываем и повторяем один раз
            time.sleep(0.5)
            try:
                put(ms("GET", f"/entity/counterparty/{cid}"))
            except RuntimeError as e2:
                if not _ms_conflict(e2):
                    raise
                return jsonify(ok=False, error="Не удалось сохранить, попробуйте ещё раз"), 409
        if not cur.get("actualAddress") and notif_on("newclient"):        # первое заполнение профиля — сообщаем владельцу
            tg("sendMessage", chat_id=OWNER, text=f"🆕 Клиент на сайте: {name}, {city}" + (f", {cur.get('phone') or ('+' + ph if ph else '')}"))
    cp = ms("GET", f"/entity/counterparty/{cid}")
    return jsonify(ok=True, profile=profile(cp), orders=client_orders(cid))


def client_orders(cid):
    """Заказы покупателя для «Моих заказов» и ИИ поддержки amura.kz: последние 30, черновики «Ожидает оплаты», отслеживание курьера."""
    orders = []
    rows = ms("GET", "/entity/customerorder", params={
        "filter": f"agent={API}/entity/counterparty/{cid}", "order": "moment,desc", "limit": 30,
        "expand": "state,positions.assortment"})["rows"]
    for o in rows:
        items, count, extra = [], 0, 0
        for p in o.get("positions", {}).get("rows", []):
            a = p.get("assortment", {})
            if a.get("meta", {}).get("type") == "product" and a.get("code") != LOADER_CODE:
                items.append({"id": a["id"], "name": a.get("name", ""), "qty": int(p["quantity"]), "price": p["price"] / 100})
                count += int(p["quantity"])
            else:
                extra += p["price"] * p["quantity"] / 100          # доставка, грузчик, комиссия — для «Моих заказов» на рознице
        ship = next((ln[len("Отправка: "):] for ln in (o.get("description") or "").splitlines() if ln.startswith("Отправка: ")), "")
        orders.append({"number": o["name"], "date": datetime.strptime(o["moment"][:16], "%Y-%m-%d %H:%M").strftime("%d.%m.%Y"),
                       "status": (o.get("state") or {}).get("name", "Новый"), "sum": o["sum"] / 100,
                       "count": count, "items": items, "ship": ship, "extra": extra,
                       "paid": bool(o["sum"]) and (o.get("payedSum") or 0) >= o["sum"],
                       "payCard": f"{o['name']}_{sign(o['name'])}" if (PAY_CARD_TXT in (o.get("description") or "") and (o.get("payedSum") or 0) < o["sum"]
                                                                        and not re.search(r"отмен|возврат", (o.get("state") or {}).get("name", ""), re.I)) else "",
                       "pdfUrl": f"{PUBLIC_URL}/order/{o['name']}/pdf?t={sign(o['name'])}"})
    def _kaspi_status(n):                            # последний счёт Kaspi по черновику: cancelled / expired / error — покупатель видит, что случилось
        try:
            import apipay
            k = apipay.last_for(n)
            return k["status"] if k else ""
        except Exception:
            return ""
    try:                                             # розница с оплатой картой: неоплаченные черновики — «Ожидает оплаты» (сутки)
        import freedom
        for dr in freedom.my_drafts(cid):
            ls = dr["data"].get("lines") or []
            orders.insert(0, {"number": "", "draft": dr["id"], "date": datetime.fromtimestamp(dr["created"], ALMATY).strftime("%d.%m.%Y"),
                              "status": "Ожидает оплаты", "sum": dr["total"], "count": sum(l["qty"] for l in ls),
                              "items": [{"id": l["id"], "name": l["name"], "qty": l["qty"], "price": l["price"]} for l in ls],
                              "ship": dr["data"].get("shipName", ""), "extra": dr["data"].get("dlv", 0), "paid": False,
                              "payCard": freedom.draft_token(dr["id"]), "pdfUrl": "", "kaspi": _kaspi_status("D" + str(dr["id"]))})
    except Exception as e:
        print("Мои заказы: черновики не получены:", e, flush=True)
    try:                                             # уже оплачено картой (тест тоже) — «Оплатить» не показываем
        import freedom
        paid = freedom.paid_numbers([o["number"] for o in orders if o["payCard"]])
        for o in orders:
            if o["number"] in paid:
                o["payCard"], o["paid"] = "", True
    except Exception as e:
        print("Мои заказы: оплаты картой не проверены:", e, flush=True)
    try:                                             # отслеживание курьера Яндекса — только своих заказов
        import courier
        tr = courier.client_tracks(cid)
        for o in orders:
            if o["number"] in tr:
                o["track"] = tr[o["number"]]
    except Exception as e:
        print("Кабинет: отслеживание", str(e)[:200], flush=True)
    try:                                             # отмена оплаченного покупателем: можно ли ещё, ждёт ли возврата
        import client_cancel as cc
        mine, tr = cc.for_agent(cid), {o["number"] for o in orders if o.get("track")}
        by_num = {o["name"]: o for o in rows}
        for o in orders:
            c = mine.get(o["number"])
            if c:
                o["refund"] = {"sum": c["amount"], "done": c["done"]}
            elif o["number"] in by_num:
                o["canCancel"] = cc.can_cancel(by_num[o["number"]], tr)
    except Exception as e:
        print("Мои заказы: отмена не проверена:", str(e)[:200], flush=True)
    return orders


@bp.route("/me/cancel", methods=["POST", "OPTIONS"])
def me_cancel():
    """«Отменить заказ» у оплаченного, ещё не отгруженного заказа. Деньги возвращает владелец (client_cancel.py)."""
    if request.method == "OPTIONS":
        return "", 204
    cid = session_cid()
    if not cid:
        return jsonify(ok=False, error="Войдите заново"), 401
    number = str((request.get_json(silent=True) or {}).get("number") or "").strip()
    if not re.fullmatch(r"\d{1,12}", number):
        return jsonify(ok=False, error="Заказ не найден"), 404
    if too_many("mecancel:" + cid, limit=10, window=3600):
        return jsonify(ok=False, error="Слишком много попыток, подождите"), 429
    import client_cancel as cc
    try:
        c = cc.cancel(cid, number)
    except LookupError as e:
        return jsonify(ok=False, error=str(e)), 404
    except ValueError as e:
        return jsonify(ok=False, error=str(e), shipped=str(e) == cc.SHIPPED), 409
    except Exception as e:
        print("Отмена покупателем:", str(e)[:200], flush=True)
        return jsonify(ok=False, error="Не получилось отменить, попробуйте ещё раз или напишите в поддержку"), 502
    return jsonify(ok=True, refund={"sum": c["amount"], "done": False})


@bp.route("/me/push", methods=["GET", "POST", "OPTIONS"])
def me_push():
    """GET — публичный ключ для подписки; POST {sub} — включить уведомления о доставке на этом устройстве."""
    if request.method == "OPTIONS":
        return "", 204
    import push
    if request.method == "GET":
        return jsonify(ok=True, key=push.keys()[1])
    cid = session_cid()
    if not cid:
        return jsonify(ok=False, error="Войдите заново"), 401
    try:
        push.subscribe_client((request.get_json(silent=True) or {}).get("sub") or {}, cid)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True)


@bp.route("/me/track", methods=["GET", "OPTIONS"])
def me_track():
    """Лёгкий опрос для сайта (раз в 1,5 мин, пока есть заказ в пути): статусы доставки своих заказов, без МойСклад."""
    if request.method == "OPTIONS":
        return "", 204
    cid = session_cid()
    if not cid:
        return jsonify(ok=False, error="Войдите заново"), 401
    import courier
    return jsonify(ok=True, tracks=courier.client_tracks(cid))
