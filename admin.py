"""Панель управления AMURA (для владельца): /admin.
Вход — через Telegram: бот заказов принимает /start adm_<код> только от OWNER_CHAT_ID.
Настройки хранятся в МойСклад: «Сайт: скрыт» — флаг у товара, «Сайт: реквизиты» — текст у организации."""
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, g, has_request_context, jsonify, request, send_from_directory

import ig
import order_hook as oh
import team
import wa

bp = Blueprint("admin", __name__)
HERE = os.path.dirname(os.path.abspath(__file__))


@bp.after_request
def _stale_header(resp):
    if g.get("stale"):
        resp.headers["X-Stale"] = "1"
    return resp
ADMIN_HOURS = 24 * 14
ATTR_HIDDEN, ATTR_PAY, ATTR_BANNERS = "Сайт: скрыт", "Сайт: реквизиты", "Сайт: баннеры"
_logins = {}   # nonce -> {"t": время, "ok": bool}


def _sig(body):
    return hmac.new(oh.ORDER_SECRET, b"admin." + body.encode(), hashlib.sha256).hexdigest()[:32]


def make_admin_token(role="owner", chat=None):
    p = {"a": 1, "r": role, "e": int(time.time()) + ADMIN_HOURS * 3600}
    if chat:
        p["c"] = str(chat)
    body = oh._b64(json.dumps(p).encode())
    return body + "." + _sig(body)


_oname = {"t": 0.0, "v": "Владелец"}


def _owner_name():
    """Имя владельца из Telegram (кэш 1 час); без него — «Владелец»."""
    if time.time() - _oname["t"] > 3600 and oh.OWNER and oh.BOT:
        _oname["t"] = time.time()
        try:
            c = oh.tg("getChat", chat_id=oh.OWNER)["result"]
            n = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
            _oname["v"] = n or "Владелец"
        except Exception:
            pass
    return _oname["v"]


def who():
    """Кто вошёл: {"role": "owner"|"staff", "perms": [...], "name": ...} или None. Права сотрудника берутся из базы при каждом запросе —
    отключили человека, и доступ пропал сразу."""
    h = request.headers.get("Authorization", "")
    if not h.startswith("Bearer ") or not oh.ORDER_SECRET:
        return None
    try:
        body, sig = h[7:].split(".")
        if not hmac.compare_digest(sig, _sig(body)):
            return None
        d = json.loads(oh.base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if not d.get("a") or d["e"] <= time.time():
            return None
        if d.get("r", "owner") == "owner":
            return {"role": "owner", "perms": list(team.PERMS), "name": _owner_name(), "chat": str(oh.OWNER)}
        s = team.by_chat(d.get("c"))
        return {"role": "staff", "perms": s["perms"], "name": s["name"], "chat": str(d.get("c"))} if s else None
    except Exception:
        return None


def is_admin():
    w = who()
    return bool(w and w["role"] == "owner")


def guard(fn):
    """Только владелец."""
    def w(*a, **k):
        if not is_admin():
            return jsonify(ok=False, error="Войдите заново" if not who() else "Раздел только для владельца"), 401 if not who() else 403
        return fn(*a, **k)
    w.__name__ = fn.__name__
    return w


def need(perm):
    """Владелец или сотрудник с правом perm (inbox / orders / products)."""
    def deco(fn):
        def w(*a, **k):
            me = who()
            if not me:
                return jsonify(ok=False, error="Войдите заново"), 401
            if me["role"] != "owner" and perm not in me["perms"]:
                return jsonify(ok=False, error="Нет доступа к этому разделу"), 403
            return fn(*a, **k)
        w.__name__ = fn.__name__
        return w
    return deco


# ---------- вход ----------
def handle_admin_login(nonce, chat):
    """Вызывается из вебхука бота: /start adm_<код>. Входит владелец или сотрудник, добавленный в «Команда»."""
    v = _logins.get(nonce)
    me = None if str(chat) == str(oh.OWNER) else team.by_chat(chat)
    if str(chat) != str(oh.OWNER) and not me:
        oh.tg("sendMessage", chat_id=chat, text="У вас нет доступа к панели. Попросите владельца добавить вас в разделе «Команда».")
    elif not v:
        oh.tg("sendMessage", chat_id=chat, text="Ссылка устарела, обновите страницу входа.")
    elif v.get("asked"):
        oh.tg("sendMessage", chat_id=chat, text="По этой ссылке вход уже запрошен — ответьте на сообщение выше.")
    else:                                            # вход — только после «Да, это я» (аудит безопасности 07.12.2026)
        v.update(asked=True, role="owner" if not me else "staff", chat=str(chat))
        oh.login_ask(chat, "в систему AMURA", v.get("device", "неизвестное устройство"), v["t"], "a", nonce)


def login_answer(nonce, chat, yes):
    """Ответ на «Это вы входите в систему AMURA?»: «Да» — вход открыт в браузере; «Нет» — ссылка аннулирована, владельцу сообщение."""
    v = _logins.get(nonce)
    if not v or not v.get("asked") or v.get("ok") or v.get("denied") or str(v.get("chat")) != str(chat):
        return "Запрос входа устарел — обновите страницу входа."
    if not yes:
        v["denied"] = True
        who_ = "владелец" if v.get("role") == "owner" else "сотрудник"
        try:
            oh.tg("sendMessage", chat_id=oh.OWNER, text=f"⚠️ Кто-то пытался войти в систему AMURA по ссылке ({who_}, Telegram {chat}) — "
                  f"вход отклонён кнопкой «Нет, не я». Устройство: {v.get('device', '?')}, IP {v.get('ip', '?')}. "
                  "Не открывайте ссылки входа, присланные другими людьми.")
        except Exception as e:
            print("Оповещение об отклонённом входе не отправлено:", e, flush=True)
        return "Вход отклонён ❌ Владелец предупреждён."
    v["ok"] = True
    threading.Thread(target=_notify_login, args=(v.get("role", "owner"), str(chat), v.get("ip", "?")), daemon=True).start()
    return "Вход в систему AMURA подтверждён ✅ Вернитесь в браузер."


_codes = {}     # ключ входа -> {"code", "t", "tries", "chat", "role"}
_fails = {}     # chat -> время неверных вводов кода
_locked = {}    # chat -> до какого времени вход по коду закрыт


def _note_fail(chat):
    """Неверный код: после 8 промахов за 30 минут вход по коду для этого аккаунта закрывается на 30 минут, владельцу — оповещение."""
    now = time.time()
    h = [t for t in _fails.get(chat, []) if now - t < 1800] + [now]
    _fails[chat] = h
    if len(h) >= 8:
        _locked[chat] = now + 1800
        _fails.pop(chat, None)
        oh.alert("admlock", "кто-то подбирает код входа в панель — вход по коду закрыт на 30 минут.", every=600)


def _notify_login(role, chat, ip):
    if not oh.notif_on("login"):
        return
    try:
        oh.tg("sendMessage", chat_id=oh.OWNER, text=f"🔐 Вход в панель AMURA ({'владелец' if role == 'owner' else 'сотрудник'}), IP {ip}. Если это не вы — удалите сотрудника в «Команда» или смените токены.")
    except Exception as e:
        print("Оповещение о входе не отправлено:", e, flush=True)


def _find_login(username):
    """Кому слать код: владельцу — только по его @username, сотруднику — по @username из «Команды». Чужой/пустой @username — никому."""
    u = (username or "").strip().lstrip("@").lower()
    owner_u = ""
    try:
        owner_u = (oh.tg("getChat", chat_id=oh.OWNER)["result"].get("username") or "").lower() if oh.OWNER else ""
    except Exception:
        pass
    if oh.OWNER and (u == owner_u if owner_u else not u):      # владелец: по своему @username (без @username у владельца — пустое поле)
        return "owner", str(oh.OWNER)
    for st in team.staff():
        if st["active"] and st["username"].lower() == u:
            return "staff", st["chat"]
    return None, None


@bp.post("/admin/api/login/code")
def login_code():
    """Шаг 1: бот присылает одноразовый код в Telegram. Ответ всегда одинаковый, чтобы нельзя было подбирать @username."""
    if oh.too_many("admc:" + oh.client_ip(), limit=6, window=600):
        return jsonify(ok=False, error="Слишком много попыток, подождите 10 минут"), 429
    uname = ((request.get_json(silent=True) or {}).get("username") or "").strip().lstrip("@").lower()
    role, chat = _find_login(uname)
    now = time.time()
    for k in [k for k, v in _codes.items() if now - v["t"] > 300]:
        _codes.pop(k, None)
    if chat and _locked.get(chat, 0) > now:
        chat = None
    if chat and not oh.too_many("admt:" + chat, limit=3, window=600):
        code = f"{secrets.randbelow(900000) + 100000}"
        _codes[uname] = {"code": code, "t": now, "tries": 0, "chat": chat, "role": role}
        try:
            oh.tg("sendMessage", chat_id=chat, text=f"Код входа в панель AMURA: {code}\nДействует 5 минут. Никому его не сообщайте. Если это были не вы — просто проигнорируйте.")
        except Exception as e:
            print("Код входа не отправлен:", e, flush=True)
    return jsonify(ok=True)


@bp.post("/admin/api/login/verify")
def login_verify():
    """Шаг 2: человек вводит код со страницы бота."""
    if oh.too_many("admv:" + oh.client_ip(), limit=15, window=600):
        return jsonify(ok=False, error="Слишком много попыток, подождите 10 минут"), 429
    d = request.get_json(silent=True) or {}
    uname = (d.get("username") or "").strip().lstrip("@").lower()
    v = _codes.get(uname)
    if not v or time.time() - v["t"] > 300 or v["tries"] >= 5:
        _codes.pop(uname, None)
        return jsonify(ok=False, error="Код не подошёл или устарел. Запросите новый."), 400
    v["tries"] += 1
    if not hmac.compare_digest(str(d.get("code", "")).strip(), v["code"]):
        _note_fail(v["chat"])
        return jsonify(ok=False, error="Неверный код"), 400
    _codes.pop(uname, None)
    threading.Thread(target=_notify_login, args=(v["role"], v["chat"], oh.client_ip()), daemon=True).start()
    return jsonify(ok=True, token=make_admin_token(v["role"], v["chat"]), role=v["role"])


@bp.post("/admin/api/login")
def login_start():
    if oh.too_many("adm:" + oh.client_ip(), limit=10, window=600):
        return jsonify(ok=False, error="Слишком много попыток"), 429
    now = time.time()
    for k in [k for k, v in _logins.items() if now - v["t"] > 600]:
        _logins.pop(k, None)
    nonce = secrets.token_urlsafe(18).replace("-", "a").replace("_", "b")
    _logins[nonce] = {"t": now, "ok": False, "device": oh.device_of(request.headers.get("User-Agent")), "ip": oh.client_ip()}
    me = oh.tg("getMe")["result"]["username"] if oh.BOT else ""
    return jsonify(ok=True, nonce=nonce, link=f"https://t.me/{me}?start=adm_{nonce}")


@bp.get("/admin/api/login/poll")
def login_poll():
    v = _logins.get(request.args.get("nonce", ""))
    if not v:
        return jsonify(ok=False, error="Ссылка устарела"), 404
    if v.get("denied"):
        _logins.pop(request.args["nonce"], None)
        return jsonify(ok=False, error="Вход отклонён в Telegram"), 403
    if v["ok"]:
        _logins.pop(request.args["nonce"], None)
        return jsonify(ok=True, token=make_admin_token(v.get("role", "owner"), v.get("chat")))
    return jsonify(ok=True, token=None)


# ---------- настройки в МойСклад ----------
def _attr(entity, name, typ):
    def load():
        rows = oh.ms("GET", f"/entity/{entity}/metadata/attributes").get("rows", [])
        for r in rows:
            if r["name"] == name:
                return r
        return oh.ms("POST", f"/entity/{entity}/metadata/attributes", json={"name": name, "type": typ, "required": False})
    return oh.cached(f"attr:{entity}:{name}", 86400, load)


def hidden_ids():
    """id скрытых товаров (кэш 60 с); при ошибке МойСклад — последний известный список."""
    try:
        href = _attr("product", ATTR_HIDDEN, "boolean")["meta"]["href"]
        def load():
            ids, off = set(), 0
            while True:
                rows = oh.ms("GET", "/entity/product", params={"filter": f"{href}=true", "limit": 1000, "offset": off}, timeout=12)["rows"]
                ids |= {r["id"] for r in rows}
                if len(rows) < 1000:
                    return ids
                off += 1000
        return oh.cached("hidden", 60, load)
    except Exception as e:
        print("Скрытые товары не получены:", e, flush=True)
        v = oh._cache.get("hidden")
        return v[1] if v else set()


def pay_settings():
    org = oh.ms("GET", f"/entity/organization/{oh.organization()}")
    for a in org.get("attributes") or []:
        if a.get("name") == ATTR_PAY and a.get("value"):
            try:
                return json.loads(a["value"])
            except Exception:
                pass
    return {}


def pay_text_saved():
    """Текст реквизитов, который бот шлёт клиенту; пусто — используется прежний PAY_MESSAGE."""
    try:
        return (oh.cached("paytext", 60, pay_settings) or {}).get("text", "").strip()
    except Exception:
        return ""


# ---------- API ----------
@bp.get("/admin/manifest.webmanifest")
def panel_manifest():
    """Панель как приложение на экране телефона: своё имя и золотая иконка, чтобы не путать с магазином."""
    return jsonify({"name": "AMURA — панель управления", "short_name": "AMURA Панель", "start_url": "/admin", "scope": "/admin", "display": "standalone",
                    "background_color": "#0E3B2C", "theme_color": "#0E3B2C", "lang": "ru",
                    "icons": [{"src": "/admin/icon/192", "sizes": "192x192", "type": "image/png"},
                              {"src": "/admin/icon/512", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}), 200, {"Content-Type": "application/manifest+json"}


@bp.get("/admin/vendor/<name>")
def panel_vendor(name):
    """pdf.js для просмотра PDF и ZXing для сканера штрихкодов (свои копии: не зависим от внешних CDN)."""
    if name not in ("pdf.min.js", "pdf.worker.min.js", "zxing.min.js"):
        return "", 404
    return send_from_directory(os.path.join(HERE, "vendor"), name, max_age=30 * 86400, mimetype="application/javascript")


@bp.get("/admin/sw.js")
def panel_sw():
    """Service worker панели: push-уведомления со звуком и счётчик на иконке."""
    import push
    return push.SW_JS, 200, {"Content-Type": "application/javascript", "Service-Worker-Allowed": "/admin", "Cache-Control": "no-cache"}


@bp.route("/admin/api/notif", methods=["GET", "PUT"])
@guard
def notif():
    """Какие сообщения бот шлёт в Telegram владельцу и сотрудникам."""
    if request.method == "PUT":
        j = request.get_json(silent=True) or {}
        with inbox.db() as d:
            for k in oh.NOTIF:
                if k in j:
                    inbox.set_setting(d, "notif_" + k, "1" if j[k] else "0")
        oh._cache.pop("notif", None)
    st = oh.notif_settings()
    return jsonify(ok=True, items=[{"key": k, "title": t, "on": st.get(k, True)} for k, t in oh.NOTIF.items()])


@bp.get("/admin/api/pulse")
def pulse():
    """Для уведомлений в открытой панели: непрочитанные сообщения и номер последнего заказа."""
    me = who()
    if not me:
        return jsonify(ok=False, error="Войдите заново"), 401
    out = {"ok": True}
    with inbox.db() as d:
        if me["role"] == "owner" or "inbox" in me["perms"]:
            out["unread"] = int((d.run("SELECT COALESCE(SUM(unread),0) FROM conv", one=True) or [0])[0])
        if me["role"] == "owner" or "orders" in me["perms"]:
            out["lastOrder"] = inbox.get_setting(d, "last_order", "")
    return jsonify(out)


@bp.get("/admin/api/push/key")
def push_key():
    if not who():
        return jsonify(ok=False, error="Войдите заново"), 401
    import push
    return jsonify(ok=True, key=push.keys()[1])


@bp.post("/admin/api/push/sub")
def push_sub():
    me = who()
    if not me:
        return jsonify(ok=False, error="Войдите заново"), 401
    import push
    try:
        push.subscribe((request.get_json(silent=True) or {}).get("sub") or {}, me["chat"])
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    if (request.get_json(silent=True) or {}).get("test"):
        push.notify("Уведомления включены ✅", "Так будут приходить новые сообщения и заказы.", "/admin", only_chat=me["chat"])
    return jsonify(ok=True)


@bp.get("/admin/icon/<int:size>")
def panel_icon(size):
    if size not in (180, 192, 512):
        return "", 404
    return send_from_directory(HERE, f"panel-icon-{size}.png", max_age=86400)


@bp.get("/admin/spider.png")
def panel_spider():
    return send_from_directory(HERE, "spider.png", max_age=86400)


@bp.get("/admin")
def page():
    return send_from_directory(HERE, "admin.html", max_age=0)


@bp.get("/admin/api/overview")
@guard
def overview():
    v = oh._cache.get("live")
    items = v[1]["items"] if v else []
    ping = fresh("adm_ping", 30, _ms_ping)
    today = fresh("adm_today", 60, _ms_today)
    return jsonify(ok=True, products=len(items), hidden=len(hidden_ids()), ordersToday=len(today),
                   sumToday=sum(o["sum"] for o in today) / 100, catalogUpdated=(v[1]["updated"] if v else ""),
                   siteUpdated=oh._cache.get("site_updated", ""), msOk=ping["ok"], msSec=ping["sec"],
                   tgOk=bool(oh.BOT and oh.OWNER), sms=bool(oh.MOBIZON_KEY), wa=wa.configured())


@bp.route("/admin/api/planfact", methods=["GET", "PUT"])
@guard
def planfact_view():
    """План / факт на главной: сегодня, месяц с 1-го числа, премии. PUT — сохранить план (месяцы, премии)."""
    import planfact
    if request.method == "PUT":
        try:
            planfact.save(request.get_json(silent=True) or {})
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
    v = planfact.last()
    stale = not v or v["data"].get("date") != datetime.now(oh.ALMATY).strftime("%Y-%m-%d")
    if request.method == "PUT" or not v or request.args.get("fresh") == "1":
        try:                                        # план поменяли или ещё ни разу не считали — сразу (прошедшие дни — из базы)
            v = planfact.refresh()
            stale = False
        except Exception as e:
            if not v:
                return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150], plan=planfact.conf()), 502
    return jsonify(ok=True, plan=planfact.conf(), updatedAt=v["at"], stale=stale, **v["data"])


MS_TZ = timezone(timedelta(hours=int(os.environ.get("MS_TZ_HOURS", "3"))))   # время в МойСклад — по Москве


def _ms_time(dt):
    return dt.astimezone(MS_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _from_ms(s_):
    return datetime.strptime(s_[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=MS_TZ).astimezone(oh.ALMATY)


def _ms_all(path, flt, limit=1000, extra=None):
    out, off = [], 0
    while True:
        r = oh.ms("GET", path, params={"filter": flt, "limit": limit, "offset": off, **(extra or {})}, timeout=40)
        out += r.get("rows", [])
        off += limit
        if off >= (r.get("meta") or {}).get("size", 0) or off >= 10000:
            return out


def _profit_rows(a, b):
    """Отчёт «Прибыльность по товарам» за [a, b) целиком (по 1000 строк)."""
    out, off = [], 0
    while True:
        r = oh.ms("GET", "/report/profit/byproduct", params={"momentFrom": _ms_time(a), "momentTo": _ms_time(b - timedelta(seconds=1)),
                                                              "limit": 1000, "offset": off}, timeout=40)
        out += r.get("rows", [])
        off += 1000
        if off >= (r.get("meta") or {}).get("size", 0) or off >= 20000:
            return out


def _gross(rows):
    """Валовая прибыль = (продажи − себестоимость) − (возвраты − их себестоимость); всё в тенге."""
    sell = sum(r.get("sellSum", 0) for r in rows) / 100
    ret = sum(r.get("returnSum", 0) for r in rows) / 100
    cost = (sum(r.get("sellCostSum", 0) for r in rows) - sum(r.get("returnCostSum", 0) for r in rows)) / 100
    net = sell - ret
    return {"sales": net, "profit": net - cost, "margin": (net - cost) / net * 100 if net else 0}


def _src_of(desc):
    first = (desc or "").split("\n")[0].lower()
    if "ии-продажник" in first:
        return "ИИ-продажник (WhatsApp / Telegram)"
    if "из панели" in first:
        return "Панель (менеджер)"
    if "с сайта" in first:
        return "Сайт"
    return "МойСклад (вручную)"


def _dash_calc(d1, d2, p1=None, p2=None):
    """Сводка за даты [d1..d2] по Алматы и такой же прошлый период: заказы покупателей + чеки кассы."""
    import concurrent.futures as cf
    start = datetime.strptime(d1, "%Y-%m-%d").replace(tzinfo=oh.ALMATY)
    end = datetime.strptime(d2, "%Y-%m-%d").replace(tzinfo=oh.ALMATY) + timedelta(days=1)
    span = end - start
    pstart = start - span
    pend = start
    if p1 and p2:                                  # с чем сравнивать: та же неделя / те же числа прошлого месяца
        pstart = datetime.strptime(p1, "%Y-%m-%d").replace(tzinfo=oh.ALMATY)
        pend = datetime.strptime(p2, "%Y-%m-%d").replace(tzinfo=oh.ALMATY) + timedelta(days=1)
    hourly = span <= timedelta(days=1)
    rng = lambda a, b: f"moment>={_ms_time(a)};moment<{_ms_time(b)}"
    done = lambda a, b: rng(a, b) + ";applicable=true"              # только проведённые — как в МойСклад «Продажи»
    # прошлый период уже не меняется — его документы и отчёт держим в кэше час: МойСклад спрашиваем вдвое реже (ответ ~3,6 → ~2 с)
    today0 = datetime.now(oh.ALMATY).replace(hour=0, minute=0, second=0, microsecond=0)
    keep = lambda b: 3600 if b <= today0 else 60
    get = lambda path, flt, b: oh.cached(f"dq:{path}:{flt}", keep(b), lambda: _ms_all(path, flt))
    prof = lambda a, b: oh.cached(f"dp:{_ms_time(a)}:{_ms_time(b)}", keep(b), lambda: _profit_rows(a, b))
    with cf.ThreadPoolExecutor(8) as ex:
        f_o = ex.submit(get, "/entity/customerorder", rng(start, end), end)
        f_po = ex.submit(get, "/entity/customerorder", rng(pstart, pend), pend)
        f_r = ex.submit(get, "/entity/retaildemand", done(start, end), end)
        f_pr = ex.submit(get, "/entity/retaildemand", done(pstart, pend), pend)
        f_d = ex.submit(get, "/entity/demand", done(start, end), end)
        f_pd = ex.submit(get, "/entity/demand", done(pstart, pend), pend)
        f_rt = ex.submit(lambda: get("/entity/salesreturn", done(start, end), end) + get("/entity/retailsalesreturn", done(start, end), end))
        f_prt = ex.submit(lambda: get("/entity/salesreturn", done(pstart, pend), pend) + get("/entity/retailsalesreturn", done(pstart, pend), pend))
        f_t = ex.submit(prof, start, end)
        f_pt = ex.submit(prof, pstart, pend)
        orders, porders, retail, pretail = f_o.result(), f_po.result(), f_r.result(), f_pr.result()
        demands, pdemands, rets, prets = f_d.result(), f_pd.result(), f_rt.result(), f_prt.result()
        try:
            tops = f_t.result()
        except Exception as e:
            print("Дашборд: отчёт по товарам:", e, flush=True)
            tops = None
        try:
            ptops = f_pt.result()
        except Exception as e:
            print("Дашборд: отчёт по товарам (прошлый период):", e, flush=True)
            ptops = None
    gross = _gross(tops) if tops is not None else None
    pgross = _gross(ptops) if ptops is not None else None
    tops = tops or []
    states = {st["meta"]["href"].rsplit("/", 1)[-1]: st for st in fresh("adm_order_states", 600, _ms_states).get("states", [])}
    sid = lambda o: ((o.get("state") or {}).get("meta") or {}).get("href", "").rsplit("/", 1)[-1]
    cancelled = lambda o: "отмен" in (states.get(sid(o), {}).get("name", "")).lower()
    orders = [o for o in orders if not cancelled(o)]
    porders = [o for o in porders if not cancelled(o)]
    n = 24 if hourly else span.days
    bucket = (lambda t: t.hour) if hourly else (lambda t: (t.date() - start.date()).days)
    pbucket = (lambda t: t.hour) if hourly else (lambda t: (t.date() - pstart.date()).days)
    cur, prev, cnt = [0.0] * n, [0.0] * n, [0] * n
    # Выручка = продажи как в МойСклад: проведённые отгрузки + чеки кассы − возвраты
    for o in demands + retail:
        i = bucket(_from_ms(o["moment"]))
        if 0 <= i < n:
            cur[i] += o["sum"] / 100
            cnt[i] += 1
    for o in rets:
        i = bucket(_from_ms(o["moment"]))
        if 0 <= i < n:
            cur[i] -= o["sum"] / 100
    for o in pdemands + pretail:
        i = pbucket(_from_ms(o["moment"]))
        if 0 <= i < n:
            prev[i] += o["sum"] / 100
    for o in prets:
        i = pbucket(_from_ms(o["moment"]))
        if 0 <= i < n:
            prev[i] -= o["sum"] / 100
    src = {}
    for o in orders:
        k = _src_of(o.get("description"))
        a = src.setdefault(k, [0, 0.0])
        a[0] += 1
        a[1] += o["sum"] / 100
    if retail:
        src["Касса"] = [len(retail), sum(r["sum"] for r in retail) / 100]
    st_cnt = {}
    for o in orders:
        nm = states.get(sid(o), {}).get("name", "Без статуса")
        st_cnt[nm] = st_cnt.get(nm, 0) + 1
    order_of = {st.get("name"): i for i, st in enumerate(states.values())}
    agents = {}
    for o in orders:
        aid = ((o.get("agent") or {}).get("meta") or {}).get("href", "").rsplit("/", 1)[-1]
        a = agents.setdefault(aid, [0, 0.0])
        a[0] += 1
        a[1] += o["sum"] / 100
    top_ag = sorted(agents.items(), key=lambda x: -x[1][1])[:5]
    names = {}
    def agname(aid):
        try:
            return aid, oh.ms("GET", f"/entity/counterparty/{aid}", timeout=15).get("name", "")
        except Exception:
            return aid, ""
    with cf.ThreadPoolExecutor(5) as ex:
        names = dict(ex.map(agname, [a for a, _ in top_ag if a]))
    imgs = {}
    try:
        imgs = oh.cached("imgidx", 1800, oh._img_index)
    except Exception:
        pass
    def pid(r):
        return ((r.get("assortment") or {}).get("meta") or {}).get("href", "").rsplit("/", 1)[-1].split("?")[0]
    tops = sorted(tops, key=lambda r: -r.get("sellSum", 0))
    total = lambda L: sum(o["sum"] for o in L) / 100
    rev, prev_rev = total(demands) + total(retail) - total(rets), total(pdemands) + total(pretail) - total(prets)
    cnt_all, pcnt_all = len(demands) + len(retail), len(pdemands) + len(pretail)
    return {
        "from": d1, "to": d2, "hourly": hourly, "pfrom": pstart.strftime("%Y-%m-%d"), "pto": (pend - timedelta(days=1)).strftime("%Y-%m-%d"),
        "revenue": rev, "prevRevenue": prev_rev, "count": cnt_all, "prevCount": pcnt_all,
        "avg": rev / cnt_all if cnt_all else 0, "prevAvg": prev_rev / pcnt_all if pcnt_all else 0,
        "returns": total(rets), "shipped": total(demands), "retail": total(retail), "retailCount": len(retail), "shipCount": len(demands),
        "orders": {"count": len(orders), "sum": total(orders), "prevCount": len(porders), "prevSum": total(porders),
                   "paid": sum(o.get("payedSum", 0) for o in orders) / 100,
                   "unpaid": max(0.0, total(orders) - sum(o.get("payedSum", 0) for o in orders) / 100)},
        "series": cur, "prevSeries": prev, "seriesCount": cnt,
        "sources": sorted([{"name": k, "count": v[0], "sum": v[1]} for k, v in src.items()], key=lambda x: -x["sum"]),
        "states": sorted([{"name": k, "count": v, "color": "#%06x" % states_color(states, k)} for k, v in st_cnt.items()],
                         key=lambda x: order_of.get(x["name"], 99)),
        "topProducts": [{"name": r.get("assortment", {}).get("name", ""), "qty": r.get("sellQuantity", 0), "sum": r.get("sellSum", 0) / 100,
                         "profit": (r.get("sellSum", 0) - r.get("sellCostSum", 0)) / 100,
                         "img": f"{oh.SITE_URL}/img/{pid(r)}.webp" if pid(r) in imgs else ""} for r in tops[:7]],
        "salesTotal": gross["sales"] if gross else 0, "profitTotal": gross["profit"] if gross else 0,
        "gross": gross, "prevGross": pgross,
        "topClients": [{"name": names.get(a, "") or "Клиент", "count": v[0], "sum": v[1]} for a, v in top_ag],
    }


def states_color(states, name):
    for st in states.values():
        if st.get("name") == name:
            return st.get("color") or 0
    return 0


@bp.get("/admin/api/dash")
@guard
def dash():
    today = datetime.now(oh.ALMATY).strftime("%Y-%m-%d")
    d1, d2 = request.args.get("from", today), request.args.get("to", today)
    try:
        a, b = datetime.strptime(d1, "%Y-%m-%d"), datetime.strptime(d2, "%Y-%m-%d")
    except ValueError:
        return jsonify(ok=False, error="Неверные даты"), 400
    if b < a:
        d1, d2 = d2, d1
    if abs((b - a).days) > 400:
        return jsonify(ok=False, error="Период не больше 400 дней"), 400
    p1, p2 = request.args.get("pfrom", ""), request.args.get("pto", "")
    try:
        datetime.strptime(p1, "%Y-%m-%d"), datetime.strptime(p2, "%Y-%m-%d")
    except ValueError:
        p1 = p2 = None
    live = d2 >= today
    try:
        data = fresh(f"dash:{d1}:{d2}:{p1}:{p2}", 60 if live else 900, lambda: _dash_calc(d1, d2, p1, p2))   # повторно — сразу из кэша, свежие в фоне
    except Exception as e:
        print("Дашборд:", e, flush=True)
        return jsonify(ok=False, error="МойСклад долго отвечает — повторите через минуту"), 503
    return jsonify(ok=True, today=today, **data)


def _ms_ping():
    t0 = time.time()
    try:
        oh.ms("GET", "/entity/organization", params={"limit": 1}, timeout=6)
        ok = True
    except Exception:
        ok = False
    return {"ok": ok, "sec": round(time.time() - t0, 1)}


def _ms_today():
    day = datetime.now(oh.ALMATY).strftime("%Y-%m-%d")
    return oh.ms("GET", "/entity/customerorder", params={"filter": f"moment>={day} 00:00:00", "limit": 100}, timeout=12)["rows"]


_ord_total = [0]


def _ms_orders():
    r = oh.ms("GET", "/entity/customerorder", params={"order": "moment,desc", "limit": 30, "expand": "agent,state"}, timeout=12)
    _ord_total[0] = (r.get("meta") or {}).get("size", 0)
    return r["rows"]


def _ms_states():
    return oh.ms("GET", "/entity/customerorder/metadata", timeout=12)


_refreshing = set()


def warm():
    """Сразу после запуска сервера (каждое обновление на Render) загружаем то, что открывают первым: заказы, статусы,
    «Сегодня», каталог товаров. Иначе первое нажатие на раздел ждёт МойСклад до полуминуты и кажется, что система зависла."""
    time.sleep(3)
    for key, ttl, fn in (("adm_order_states", 600, _ms_states), ("adm_orders", 45, _ms_orders),
                         ("adm_today", 60, _ms_today), ("adm_ping", 30, _ms_ping)):
        try:
            oh.cached(key, ttl, fn)
        except Exception as e:
            print("Прогрев системы AMURA:", key, e.__class__.__name__, flush=True)
    try:
        oh.refresh(oh.LIVE_TTL)
    except Exception as e:
        print("Прогрев каталога:", e.__class__.__name__, flush=True)


def fresh(key, ttl, fn):
    """Данные из МойСклад с кэшем. Устарели — отдаём прошлые сразу, а обновляем в фоне (панель не ждёт МойСклад).
    Данных ещё нет (первый запрос) — ждём; если МойСклад завис, вместо ошибки в панели «обновите через минуту»."""
    v = oh._cache.get(key)
    if v and 0 <= time.time() - v[0] < ttl:
        return v[1]
    if v:
        if key not in _refreshing:
            _refreshing.add(key)
            threading.Thread(target=_refresh_bg, args=(key, fn), daemon=True).start()
        if has_request_context():
            g.stale = True                             # панель покажет эти данные и сама перезапросит свежие
        return v[1]
    try:
        return oh.cached(key, ttl, fn)
    except Exception as e:
        print("Панель:", key, e.__class__.__name__, flush=True)
        raise Busy()


def _refresh_bg(key, fn):
    try:
        oh._cache[key] = (time.time(), fn())
    except Exception as e:
        print("Панель (фон):", key, e.__class__.__name__, flush=True)
    finally:
        _refreshing.discard(key)


def _warm():
    """После запуска сервера заранее грузим то, что открывает панель: первый вход не ждёт МойСклад."""
    time.sleep(8)
    for key, ttl, fn in (("adm_ping", 30, _ms_ping), ("adm_today", 60, _ms_today), ("adm_orders", 45, _ms_orders), ("adm_order_states", 600, _ms_states)):
        try:
            oh._cache[key] = (time.time(), fn())
        except Exception as e:
            print("Прогрев панели:", key, e.__class__.__name__, flush=True)


if os.environ.get("PORT"):          # только на сервере, не в тестах и скриптах
    threading.Thread(target=_warm, daemon=True).start()


class Busy(Exception):
    pass


@bp.errorhandler(Busy)
def busy(_):
    return jsonify(ok=False, error="МойСклад долго отвечает — обновите через минуту"), 503


# ---------- клиенты: покупатели из МойСклад + переписка + заметки ----------
def _notes_db():
    d = inbox.db()
    d.run("CREATE TABLE IF NOT EXISTS client_note (key TEXT PRIMARY KEY, text TEXT, author TEXT, at DOUBLE PRECISION)")
    return d


_olog_ready = [False]


def _olog(number, text, who_name=None):
    """Журнал панели: кто и что сделал с заказом (в МойСклад все правки панели идут от одного API-пользователя)."""
    try:
        d = inbox.db()
        with d:
            if not _olog_ready[0]:
                d.run("CREATE TABLE IF NOT EXISTS order_log (number TEXT, at DOUBLE PRECISION, who TEXT, text TEXT)")
                d.run("CREATE INDEX IF NOT EXISTS order_log_n ON order_log (number)")
                _olog_ready[0] = True
            d.run("INSERT INTO order_log (number, at, who, text) VALUES (%s,%s,%s,%s)",
                  (str(number), time.time(), who_name or (who() or {}).get("name", "") or "Панель", text[:3000]))
    except Exception as e:
        print("Журнал заказа не записан:", e, flush=True)


def _cp_row(c):
    tgid = next((str(a.get("value") or "") for a in c.get("attributes") or [] if a.get("name") == oh.ATTR_TGID), "")
    return {"id": c["id"], "name": c.get("name", ""), "phone": c.get("phone", ""), "email": c.get("email", ""),
            "tags": c.get("tags") or [], "tg": tgid, "city": c.get("actualAddress", ""), "created": (c.get("created") or "")[:10],
            "priceType": ((c.get("priceType") or {}).get("meta") or {}).get("href", "").rstrip("/").rsplit("/", 1)[-1] if c.get("priceType") else ""}


def _chats_for(phone, tgid):
    """Диалоги клиента в «Сообщениях»: WhatsApp — по номеру, Telegram — по Telegram ID из МойСклад."""
    keys = []
    ph = oh.norm_phone(phone)
    if ph:
        keys.append("wa:" + ph)
    if tgid:
        keys.append(str(tgid))
    if not keys:
        return []
    with inbox.db() as d:
        rows = d.run("SELECT id, chat_id, last_at, last_text, unread FROM conv WHERE chat_id IN (" + ",".join(["%s"] * len(keys)) + ")", tuple(keys), many=True)
    return [{"id": r[0], "channel": inbox.channel(r[1]), "at": r[2], "text": r[3], "unread": r[4]} for r in rows]


@bp.get("/admin/api/clients")
@need("orders")
def clients():
    """Список: src=ms — покупатели из МойСклад (последние изменённые сверху, поиск по имени/телефону);
    src=retail — только покупатели розничного сайта;
    src=chat — все, кто писал в Telegram/WhatsApp."""
    q, page = str(request.args.get("q", "")).strip()[:60], max(0, int(request.args.get("page", 0) or 0))
    if request.args.get("src") == "chat":
        with inbox.db() as d:
            rows = d.run("SELECT id, name, username, chat_id, last_at, last_text, unread FROM conv WHERE last_at IS NULL OR last_at>0 ORDER BY last_at DESC LIMIT 300", many=True)
        out = [{"conv": r[0], "name": r[1], "username": r[2], "channel": inbox.channel(r[3]),
                "phone": wa.number(r[3]) if wa.is_wa(r[3]) else "", "at": r[4], "text": r[5], "unread": r[6]} for r in rows]
        if q:
            ql = q.lower()
            out = [x for x in out if ql in (x["name"] + " " + x["username"] + " " + x["phone"]).lower()]
        return jsonify(ok=True, clients=out[:100], more=False)
    params = {"limit": 50, "offset": page * 50, "order": "updated,desc"}
    if q:
        params["search"] = q
    retail = request.args.get("src") == "retail"           # покупатели розничного сайта (метка «розница»)
    if retail:
        params["filter"] = f"tags={oh.RETAIL_TAG}"
    rows = fresh(f"adm_cl:{'r' if retail else ''}:{q}:{page}", 60, lambda: oh.ms("GET", "/entity/counterparty", params=params, timeout=12)["rows"])
    return jsonify(ok=True, clients=[_cp_row(c) for c in rows], more=len(rows) == 50)


import contacts  # noqa: E402


@bp.get("/admin/api/contacts/meta")
@need("orders")
def contacts_meta():
    try:
        pts = contacts.price_types()
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150]), 502
    return jsonify(ok=True, priceTypes=pts, owner=is_admin(), pending=contacts.pending())


def _contact_result(fn):
    try:
        op = fn()
    except PermissionError as e:
        return jsonify(ok=False, error=str(e)), 403
    except LookupError as e:
        return jsonify(ok=False, error=str(e)), 404
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    for k in [k for k in list(oh._cache) if str(k).startswith("adm_cl:")]:   # список клиентов сразу с изменениями
        oh._cache.pop(k, None)
    return jsonify(ok=True, op=op)


@bp.post("/admin/api/contacts")
@need("orders")
def contacts_create():
    """Новый клиент / поставщик — двойная запись в МойСклад (тип цены задаёт только владелец)."""
    b = request.get_json(silent=True) or {}
    return _contact_result(lambda: contacts.create(b, (who() or {}).get("name", ""), is_admin()))


@bp.put("/admin/api/contacts/<agent_id>")
@need("orders")
def contacts_edit(agent_id):
    b = request.get_json(silent=True) or {}
    return _contact_result(lambda: contacts.edit(agent_id, b, (who() or {}).get("name", ""), is_admin()))


@bp.post("/admin/api/contacts/q/<op>/retry")
@need("orders")
def contacts_retry(op):
    o = contacts.retry(op)
    return jsonify(ok=True, op=o) if o else (jsonify(ok=False, error="Операция не найдена"), 404)


@bp.get("/admin/api/clients/<cid>")
@need("orders")
def client_card(cid):
    """Карточка: контакты, заказы и сумма покупок, долг/переплата (МойСклад), переписка, заметки.
    cid — id контрагента в МойСклад или «conv<номер>» для клиента, который только писал в мессенджер."""
    conv, cp = None, None
    if cid.startswith("conv"):
        with inbox.db() as d:
            conv = d.run("SELECT id, name, username, chat_id FROM conv WHERE id=%s", (int(cid[4:] or 0),), one=True)
        if not conv:
            return jsonify(ok=False, error="Клиент не найден"), 404
        try:                                        # ищем такого же покупателя в МойСклад
            if wa.is_wa(conv[3]):
                found = oh.ms("GET", "/entity/counterparty", params={"search": wa.number(conv[3])[-10:], "limit": 1}, timeout=10)["rows"]
            elif ig.is_ig(conv[3]):                 # у Instagram нет ни номера, ни Telegram ID — искать в МойСклад не по чему
                found = []
            else:
                found = oh.ms("GET", "/entity/counterparty", params={"filter": f"{oh.tg_attr()['meta']['href']}={conv[3]}", "limit": 1}, timeout=10)["rows"]
            cp = found[0] if found else None
        except Exception as e:
            print("Клиент: поиск в МойСклад:", e, flush=True)
    else:
        if not re.fullmatch(r"[0-9a-f-]{36}", cid):
            return jsonify(ok=False, error="Клиент не найден"), 404
        cp = oh.ms("GET", f"/entity/counterparty/{cid}", timeout=12)
    info = _cp_row(cp) if cp else {"id": "", "name": conv[1], "phone": wa.number(conv[3]) if wa.is_wa(conv[3]) else "",
                                   "email": "", "tags": [], "tg": conv[3] if inbox.channel(conv[3]) == "tg" else "", "city": "", "created": ""}
    if conv and not cp:
        info["username"] = conv[2]
    orders, total, paid, balance = [], 0.0, 0.0, None
    if cp:
        rows = oh.ms("GET", "/entity/customerorder", params={"filter": f"agent={oh.API}/entity/counterparty/{cp['id']}",
                                                            "order": "moment,desc", "limit": 50, "expand": "state"}, timeout=12)["rows"]
        for o in rows:
            st = o.get("state") or {}
            cancelled = bool(re.search(r"отмен", st.get("name", ""), re.I))
            if not cancelled:
                total += o["sum"] / 100
                paid += o.get("payedSum", 0) / 100
            orders.append({"number": o["name"], "id": o["id"], "date": o["moment"][:10], "sum": o["sum"] / 100, "paid": o.get("payedSum", 0) / 100,
                           "state": st.get("name", "Новый"), "color": "#%06x" % st["color"] if st.get("color") else "",
                           "pdf": f"{oh.PUBLIC_URL}/order/{o['name']}/pdf?t={oh.sign(o['name'])}"})
        try:                                        # баланс взаиморасчётов из МойСклад: минус — клиент должен, плюс — переплата
            balance = oh.ms("GET", f"/report/counterparty/{cp['id']}", timeout=10).get("balance", 0) / 100
        except Exception as e:
            print("Клиент: баланс не получен:", e, flush=True)
    chats = _chats_for(info["phone"], info["tg"])
    if conv and not any(c["id"] == conv[0] for c in chats):
        chats.append({"id": conv[0], "channel": inbox.channel(conv[3]), "at": 0, "text": "", "unread": 0})
    keys = [k for k in (("ms:" + cp["id"]) if cp else "", ("conv:" + str(conv[0])) if conv else "") if k]
    with _notes_db() as d:
        note = next((r for r in (d.run("SELECT text, author, at FROM client_note WHERE key=%s", (k,), one=True) for k in keys) if r), None)
    return jsonify(ok=True, client=info, orders=orders, stats={"count": len([o for o in orders if not re.search(r"отмен", o["state"], re.I)]),
                   "total": total, "paid": paid, "unpaid": max(0.0, total - paid), "balance": balance},
                   chats=chats, news=_news_of(info["phone"]), note={"key": keys[0], "text": note[0] if note else "", "author": note[1] if note else "", "at": note[2] if note else 0})


def _news_of(phone):
    try:
        return oh.get_news(phone)
    except Exception:
        return None


@bp.post("/admin/api/clients/news")
@need("orders")
def client_news():
    """Согласие на новости и акции: менеджер отмечает или снимает по просьбе клиента."""
    b = request.get_json(silent=True) or {}
    phone = oh.norm_phone(b.get("phone"))
    if not re.fullmatch(r"7\d{10}", phone):
        return jsonify(ok=False, error="У клиента нет номера телефона"), 400
    oh.save_news(phone, bool(b.get("on")), "менеджер: " + ((who() or {}).get("name") or ""))
    return jsonify(ok=True, news=oh.get_news(phone))


@bp.post("/admin/api/clients/note")
@need("orders")
def client_note():
    d_ = request.get_json(silent=True) or {}
    key, text = str(d_.get("key", ""))[:60], str(d_.get("text", "")).strip()[:4000]
    if not re.fullmatch(r"(ms:[0-9a-f-]{36}|conv:\d+)", key):
        return jsonify(ok=False, error="Неизвестный клиент"), 400
    with _notes_db() as d:
        d.run("DELETE FROM client_note WHERE key=%s", (key,))
        if text:
            d.run("INSERT INTO client_note (key, text, author, at) VALUES (%s,%s,%s,%s)", (key, text, (who() or {}).get("name", ""), time.time()))
    return jsonify(ok=True)


ORDER_SORT = {"date": "moment", "num": "name", "sum": "sum", "ship": "deliveryPlannedMoment"}   # фильтр «Сортировать по» (как в МС)


def _order_filter(a):
    """Фильтр заказов как в приложении МойСклад: статусы (несколько — «или»), организация, покупатель, номер, период.
    → строка filter для МС ('' — без фильтра). Даты — как в МС (московское время), как и время в списке."""
    f = []
    names = [x for x in (a.get("states") or "").split("|") if x.strip()][:30]
    if names:
        md = fresh("adm_order_states", 600, _ms_states)
        hrefs = [s["meta"]["href"] for s in md.get("states", []) if s["name"] in names]
        if not hrefs:
            raise ValueError("Таких статусов нет в МойСклад")
        f += ["state=" + h for h in hrefs]
    for key, ent in (("org", "organization"), ("agent", "counterparty")):
        v = (a.get(key) or "").strip()
        if v:
            if not re.fullmatch(r"[0-9a-f-]{36}", v):
                raise ValueError("Неверный фильтр")
            f.append(f"{'organization' if key == 'org' else 'agent'}={oh.API}/entity/{ent}/{v}")
    num = re.sub(r"[;=~<>]", "", (a.get("num") or "").strip())[:30]
    if num:
        f.append("name~" + num)
    for key, op, tm in (("from", ">=", "00:00:00"), ("to", "<=", "23:59:59")):
        v = (a.get(key) or "").strip()
        if v:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                raise ValueError("Дата — ГГГГ-ММ-ДД")
            f.append(f"moment{op}{v} {tm}")
    return ";".join(f)


@bp.get("/admin/api/orders")
@need("orders")
def orders():
    a = request.args
    q = a.get("q", "").strip()[:80]
    retail = a.get("kind") == "retail"  # вкладка «Розница»: только заказы с розничного сайта
    try:
        offset = max(0, int(a.get("offset", 0)))
    except ValueError:
        offset = 0
    try:
        filt = _order_filter(a)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Busy:
        return jsonify(ok=False, error="МойСклад долго отвечает — повторите через минуту"), 503
    sort = ORDER_SORT.get(a.get("sort") or "date", "moment")
    desc_ = a.get("dir") != "asc"
    custom = sort != "moment" or not desc_
    if q or offset or retail or filt or custom:    # поиск, фильтр, сортировка — по всем заказам МС; «Показать ещё»
        params = {"order": f"{sort},{'desc' if desc_ else 'asc'}" + (",moment,desc" if sort != "moment" else ""), "limit": 50,
                  "offset": offset, "expand": "agent,state"}
        if q:
            params["search"] = q
        fl = ([("description~" + oh.RETAIL_MARK)] if retail else []) + ([filt] if filt else [])
        if fl:
            params["filter"] = ";".join(fl)
        try:
            r = oh.ms("GET", "/entity/customerorder", params=params, timeout=20)
        except Exception as e:
            print("Заказы (поиск / фильтр / ещё):", e, flush=True)
            return jsonify(ok=False, error="МойСклад долго отвечает — повторите через минуту"), 503
        rows, total = r["rows"], (r.get("meta") or {}).get("size", 0)
        if q and not offset and not custom:
            rows.sort(key=lambda o: o.get("name", "").lstrip("0") != q.lstrip("0"))    # точный номер — первым
    else:
        rows = fresh("adm_orders", 45, _ms_orders)
        total = _ord_total[0] or len(rows)
        oh.pdf_prepare([(o["name"], o["id"], o.get("updated")) for o in rows[:30]])
    out = []
    for o in rows:
        desc = (o.get("description") or "").split("\n")
        out.append({"id": o["id"], "number": o["name"], "moment": o["moment"][:16], "client": o["agent"]["name"],
                    "city": _agent_city(o.get("agent") or {}),
                    "plan": (o.get("deliveryPlannedMoment") or "")[:16],
                    "retail": (o.get("description") or "").startswith(oh.RETAIL_MARK),
                    "ship": (desc[3][len("Отправка: "):] if len(desc) > 3 and desc[3].startswith("Отправка: ") else ""),
                    "sum": o["sum"] / 100, "state": (o.get("state") or {}).get("name", "Новый"),
                    "paid": (o.get("payedSum") or 0) / 100, "shippedSum": (o.get("shippedSum") or 0) / 100,       # оплата и отгрузка — из самого заказа МС
                    "mp": bool(re.match(r"Заказ с (Ozon|WB)", o.get("description") or "")),
                    "color": "#%06x" % ((o.get("state") or {}).get("color") or 0) if (o.get("state") or {}).get("color") else "",
                    "pdf": f"{oh.PUBLIC_URL}/order/{o['name']}/pdf?t={oh.sign(o['name'])}"})
    nxt = offset + len(rows)
    return jsonify(ok=True, orders=out, states=_order_states(), can_edit=True, total=total, next=nxt, more=nxt < total)


def _agent_city(ag):
    """Город покупателя из адреса контрагента (как «покупатель (город)» в МС): поле city, иначе — из фактического адреса."""
    full = ag.get("actualAddressFull") or {}
    c = (full.get("city") or "").strip()
    if not c:
        m = re.search(r"(?:^|,\s*)(?:г\.?\s*)([А-ЯЁA-Z][^,]{1,30})", ag.get("actualAddress") or "")
        c = m.group(1).strip() if m else ""
    return c[:40]


@bp.get("/admin/api/orders/<number>/suppliers")
@need("orders")
def order_suppliers(number):
    """Блок «У поставщиков» в заказе: кто, что, статус (ждём / готовит / нет / забрали)."""
    import sup_orders
    return jsonify(ok=True, items=[sup_orders.view(x) for x in sup_orders.for_order(number)], states=sup_orders.STATES)


@bp.post("/admin/api/sup-orders/<int:oid>/state")
@need("orders")
def sup_order_state(oid):
    """Сосед ответил по телефону — менеджер отмечает «готовит» или «нет в наличии»."""
    import sup_orders
    try:
        x = sup_orders.set_status(oid, (request.get_json(silent=True) or {}).get("status"), (who() or {}).get("name") or "менеджер")
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, item=sup_orders.view(x))


@bp.post("/admin/api/sup-orders/<int:oid>/picked")
@need("orders")
def sup_order_picked(oid):
    """«Забрал у поставщика» → приёмка в МойСклад по цене поставщика (только по нажатию)."""
    import sup_orders
    try:
        x = sup_orders.picked(oid, (who() or {}).get("name") or "")
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    oh._cache.pop("adm_orders", None)
    return jsonify(ok=True, item=sup_orders.view(x))


@bp.get("/admin/api/sup-orders/pickup")
@need("orders")
def sup_pickup():
    """Лист «Забрать сегодня»: по поставщикам — адрес, контакт, позиции, номера заказов."""
    import sup_orders
    return jsonify(ok=True, groups=sup_orders.pickup())


@bp.get("/admin/api/orders/filters")
@need("orders")
def order_filters():
    """Для окна «Фильтр» заказов: статусы МС (с цветом) и организации."""
    try:
        orgs = fresh("adm_orgs", 3600, lambda: oh.ms("GET", "/entity/organization", params={"limit": 100}, timeout=15).get("rows", []))
        states = _order_states()
    except Busy:
        return jsonify(ok=False, error="МойСклад долго отвечает — повторите через минуту"), 503
    return jsonify(ok=True, states=states, orgs=[{"id": o["id"], "name": o.get("name") or ""} for o in orgs if not o.get("archived")])


def _order_states():
    md = fresh("adm_order_states", 600, _ms_states)
    return [{"name": s["name"], "color": "#%06x" % s["color"] if s.get("color") else ""} for s in md.get("states", [])]


@bp.post("/admin/api/orders/state")
@need("orders")
def order_state():
    """Сменить статус заказа в МойСклад (тот же, что в самом МойСклад)."""
    b = request.get_json(silent=True) or {}
    num, name = str(b.get("number", "")).strip(), str(b.get("state", "")).strip()
    if not num or not name:
        return jsonify(ok=False, error="Не указан заказ или статус"), 400
    try:
        md = fresh("adm_order_states", 600, _ms_states)
        st = next((s for s in md.get("states", []) if s["name"] == name), None)
        if not st:
            return jsonify(ok=False, error="Такого статуса нет в МойСклад"), 400
        oid = str(b.get("id", ""))
        if not oh.re.fullmatch(r"[0-9a-f-]{36}", oid):
            rows = oh.ms("GET", "/entity/customerorder", params={"filter": f"name={num}", "limit": 1}, timeout=30).get("rows", [])
            if not rows:
                return jsonify(ok=False, error="Заказ не найден в МойСклад"), 404
            oid = rows[0]["id"]
        oh.ms("PUT", f"/entity/customerorder/{oid}", json={"state": {"meta": st["meta"]}}, timeout=30)
        _olog(num, f"Статус → «{name}»")
        import kpi
        if name in kpi.MARK_STATES:                # KPI: провёл заказ (если его ещё никто не создал/не провёл в системе)
            kpi.mark(num, "статус «" + name + "»")
        if name == "Собран":                      # Express: собрали — курьер вызывается сам (Обзор → Доставка → автовызов)
            import courier
            threading.Thread(target=courier.auto_express, args=(num, oid), daemon=True, name="xauto-" + num).start()
    except Busy:
        return jsonify(ok=False, error="МойСклад долго отвечает — повторите через минуту"), 503
    except Exception as e:
        return jsonify(ok=False, error="Не удалось сменить статус: " + str(e)[:200]), 502
    oh._cache.pop("adm_orders", None)
    return jsonify(ok=True)


def _order_fetch(number):
    """Заказ и его позиции. Если в запросе есть id (из списка), поиск по номеру не нужен — это быстрее."""
    oid = request.args.get("id", "")
    if oh.re.fullmatch(r"[0-9a-f-]{36}", oid):
        o = oh.ms("GET", f"/entity/customerorder/{oid}", params={"expand": "agent,state"}, timeout=30)
        if o.get("name") != number:
            return None, None
    else:
        rows = oh.ms("GET", "/entity/customerorder", params={"filter": f"name={number}", "limit": 1, "expand": "agent,state"}, timeout=30).get("rows", [])
        if not rows:
            return None, None
        o = rows[0]
    return o, oh.order_positions(o["id"])


@bp.get("/admin/api/orders/<number>")
@need("orders")
def order_detail(number):
    try:
        o, pos = _order_fetch(number)
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150]), 502
    if not o:
        return jsonify(ok=False, error="Заказ не найден"), 404
    lines, loader, fee = [], 0, 0
    try:
        imgs = oh.cached("imgidx", 1800, oh._img_index)
    except Exception:
        imgs = {}
    for p in pos:
        a, price, qty = p["assortment"], p["price"] / 100, p["quantity"]
        if a.get("code") == oh.LOADER_CODE:
            loader += price * qty
        elif a["meta"]["type"] == "service" and a.get("name") == oh.FEE_NAME:
            fee += price * qty
        else:
            lines.append({"pos": p["id"], "type": a["meta"]["type"], "id": a["id"], "name": a["name"], "code": a.get("code", ""),
                          "qty": int(qty), "price": price, "img": f"{oh.SITE_URL}/img/{a['id']}.webp" if a["id"] in imgs else "",
                          "reserve": int(p.get("reserve") or 0), "shipped": int(p.get("shipped") or 0)})
    sig = oh.sign(o["name"])
    return jsonify(ok=True, number=o["name"], id=o["id"], moment=o.get("moment", "")[:16],
                   pdf=f"{oh.PUBLIC_URL}/order/{o['name']}/pdf?t={sig}", xlsx=f"{oh.PUBLIC_URL}/order/{o['name']}/xlsx?t={sig}&id={o['id']}", client=o["agent"]["name"], state=(o.get("state") or {}).get("name", ""), states=_order_states(),
                   description=o.get("description") or "", consent=_consent_of(o["name"]), lines=lines, loader=loader, fee=fee, total=o["sum"] / 100,
                   feeRate=oh.FEE_RATE, hasFee=any(p["assortment"].get("name") == oh.FEE_NAME for p in pos),
                   store=(o.get("store") or {}).get("meta", {}).get("href", "").rstrip("/").rsplit("/", 1)[-1],
                   reserved=any((l["reserve"] or 0) > 0 for l in lines if l["type"] in RESERVABLE),
                   shipOps=shipments.enabled(), demands=len(o.get("demands") or []), shipOp=shipments.for_order(o["id"]),
                   cardPay=_card_pay(o["name"]), kaspiPay=_kaspi_pay(o["name"]), clientCancel=_client_cancel(o["name"]),
                   paid=(o.get("payedSum") or 0) / 100, shippedSum=(o.get("shippedSum") or 0) / 100,
                   mp=bool(re.match(r"Заказ с (Ozon|WB)", o.get("description") or "")), payIn=_pay_in(o))


def _pay_in(o):
    """«Принять оплату» в карточке заказа (как в «Деньгах»): только владелец и при включённых «Платежах»; контрагент и баланс —
    из зеркала, отгрузка с долгом — для привязки платежа. МойСклад не спрашиваем (05.12.2026: карточка не ждёт МС)."""
    try:
        import payments
        if not is_admin() or not payments.enabled():
            return None
        aid = (o.get("agent") or {}).get("id") or ""
        with mirror.db() as d:
            b = d.run("SELECT balance FROM ms_agent_balance WHERE agent_id=%s", (aid,), one=True)
        doc = None
        for m in o.get("demands") or []:
            x = payments.doc_due(((m.get("meta") or {}).get("href") or "").rstrip("/").rsplit("/", 1)[-1])
            if x and x["applicable"] and x["due"] > 0.5:
                doc = {"id": x["id"], "number": x["number"], "due": x["due"], "cur": x["cur"], "rate": x["rate"], "dueCur": x["dueCur"],
                       "title": "отгрузке"}
                break
        return {"agent": {"id": aid, "name": (o.get("agent") or {}).get("name") or "", "balance": (b[0] if b else 0) or 0}, "doc": doc}
    except Exception as e:
        print("Карточка заказа: «Принять оплату» недоступна:", str(e)[:150], flush=True)
        return None


def _kaspi_pay(number):
    """Счета Kaspi (ApiPay) по заказу: оплачен / отменён / истёк; не записанные в МойСклад повторит фоновая сверка."""
    try:
        import apipay
        return [r for r in apipay.for_order(number) if r["status"] not in ("processing", "pending", "cancelling")]
    except Exception as e:
        print("Оплата Kaspi: не прочитана:", str(e)[:200], flush=True)
        return []


def _card_pay(number):
    """Оплаты картой Freedom Pay по заказу (номер платежа — для споров); не записанные в МойСклад — ещё раз."""
    try:
        import freedom
        rows = freedom.for_order(number)
        if any(r["status"] == "paid" and not r["msPayment"] and not r["test"] for r in rows):
            oh.notify_bg(freedom.retry_ms)
        return rows
    except Exception as e:
        print("Оплата картой: не прочитана:", str(e)[:200], flush=True)
        return []


def _client_cancel(number):
    try:
        import client_cancel
        c = client_cancel.get(number)
        if c and not c["done"] and c["kaspiRefund"]["status"] in ("pending", "processing", "sending"):
            c = client_cancel.poll(number) or c            # открыли заказ — сразу сверяем возврат с ApiPay
        if c:
            import apipay
            c["kaspiCan"] = bool(client_cancel.kaspi_invoice(number)) and apipay.keys_set()
        return c
    except Exception as e:
        print("Отмена покупателем: не прочитана:", str(e)[:200], flush=True)
        return None


@bp.post("/admin/api/orders/<number>/refunded")
@guard
def client_refunded(number):
    """Владелец вернул деньги покупателю, отменившему оплаченный заказ: исходящий платёж в МойСклад (статья «Возврат»)."""
    import client_cancel
    try:
        c = client_cancel.refund_done(number, (who() or {}).get("name", ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    oh._cache.pop("adm_orders", None)
    return jsonify(ok=True, cancel=c)


@bp.post("/admin/api/orders/<number>/kaspi-refund")
@guard
def client_kaspi_refund(number):
    """«Вернуть через Kaspi»: возврат по счёту ApiPay (полный). Итог — сразу или фоновой сверкой; ошибка — по-русски, ничего не отмечено."""
    import client_cancel
    try:
        c = client_cancel.kaspi_refund(number, (who() or {}).get("name", ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    oh._cache.pop("adm_orders", None)
    return jsonify(ok=True, cancel=c)


@bp.post("/admin/api/kaspipay/<int:iid>/refund")
@guard
def kaspi_refund(iid):
    """Возврат делается в Kaspi Pay / кабинете ApiPay — здесь только отметка."""
    import apipay
    try:
        apipay.mark_refund(iid, (who() or {}).get("name", ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True)


@bp.route("/admin/api/unreserve", methods=["GET", "PUT", "POST"])
@need("orders")
def unreserve_admin():
    """Автоснятие резерва: настройки (срок в часах, режим) и последний прогон; POST — прогон сейчас (проверка, без записи)."""
    import unreserve
    if request.method == "PUT":
        if not is_admin():
            return jsonify(ok=False, error="Менять может только владелец"), 403
        b = request.get_json(silent=True) or {}
        try:
            unreserve.settings(h=int(b["hours"]) if b.get("hours") is not None else None,
                               on_live=bool(b["live"]) if "live" in b else None)
        except (TypeError, ValueError):
            return jsonify(ok=False, error="Срок — число часов"), 400
    if request.method == "POST":                   # МойСклад отвечает не сразу — прогон в фоне, итог придёт в «last»
        import threading
        threading.Thread(target=unreserve.run, kwargs={"force_dry": True}, daemon=True, name="unreserve-dry").start()
    return jsonify(ok=True, **unreserve.settings(), last=unreserve.last(), on=modules.enabled("unreserve"))


@bp.get("/admin/api/kaspipay/report")
@guard
def kaspi_report():
    """«Счета Kaspi»: сколько счетов ApiPay выставили по дням, чем кончились, повторные, отказы — против лимита тарифа. Только чтение."""
    import apipay
    try:
        days = int(request.args.get("days") or 21)
    except ValueError:
        days = 21
    return jsonify(ok=True, **apipay.report(days))


@bp.put("/admin/api/kaspipay/limit")
@guard
def kaspi_limit():
    import apipay
    try:
        n = apipay.set_day_limit((request.get_json(silent=True) or {}).get("limit"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Лимит — число счетов в день, от 1"), 400
    return jsonify(ok=True, limit=n)


@bp.post("/admin/api/cardpay/<pg_order>/refund")
@guard
def card_refund(pg_order):
    """Возврат делается вручную в кабинете Freedom Pay — здесь только отметка."""
    import freedom
    try:
        freedom.mark_refund(pg_order, (who() or {}).get("name", ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True)


import shipments  # noqa: E402


@bp.post("/admin/api/orders/<number>/ship")
@need("orders")
def order_ship_create(number):
    """Отгрузка из заказа прямо в системе (флаг feat_ship_ops, по умолчанию выключен) — без дублей с отгрузкой сценария МойСклад."""
    if not shipments.enabled():
        return jsonify(ok=False, error="Отгрузка из системы выключена"), 403
    oid = request.args.get("id", "")
    if not oh.re.fullmatch(r"[0-9a-f-]{36}", oid):
        return jsonify(ok=False, error="Нет id заказа"), 400
    try:
        op = shipments.create(oid, (who() or {}).get("name", ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150]), 502
    if op and op["status"] == "sent":
        _olog(number, f"Отгружен из системы: отгрузка №{op['msNumber']}", (who() or {}).get("name"))
    return jsonify(ok=True, op=op)


@bp.route("/admin/api/ship/flag", methods=["GET", "POST"])
@guard
def ship_flag():
    if request.method == "POST":
        shipments.set_enabled(bool((request.get_json(silent=True) or {}).get("on")))
    return jsonify(ok=True, enabled=shipments.enabled())


@bp.post("/admin/api/orders/bulk")
@need("orders")
def orders_bulk():
    """Массово по выбранным заказам: сменить статус ({"action": "state", "state": "Собран"}) или удалить ({"action": "delete"}).
    Удаляет только владелец; заказ с действующей заявкой курьера Яндекса не удаляется — сначала отмените заявку."""
    b = request.get_json(silent=True) or {}
    act = b.get("action")
    items = [x for x in (b.get("orders") or []) if isinstance(x, dict) and x.get("number")][:100]
    if not items or act not in ("state", "delete"):
        return jsonify(ok=False, error="Не выбраны заказы или действие"), 400
    if act == "delete" and (who() or {}).get("role") != "owner":
        return jsonify(ok=False, error="Удалять заказы может только владелец"), 403
    st = None
    if act == "state":
        name = str(b.get("state", "")).strip()
        md = fresh("adm_order_states", 600, _ms_states)
        st = next((x for x in md.get("states", []) if x["name"] == name), None)
        if not st:
            return jsonify(ok=False, error="Такого статуса нет в МойСклад"), 400
    import courier
    res, me_kpi = {}, who()
    for x in items:
        num = str(x["number"])[:20]
        try:
            oid = str(x.get("id") or "")
            if not oh.re.fullmatch(r"[0-9a-f-]{36}", oid):
                rows = oh.ms("GET", "/entity/customerorder", params={"filter": f"name={num}", "limit": 1}, timeout=30).get("rows", [])
                if not rows:
                    res[num] = "не найден"
                    continue
                oid = rows[0]["id"]
            if act == "state":
                oh.ms("PUT", f"/entity/customerorder/{oid}", json={"state": {"meta": st["meta"]}}, timeout=30)
                _olog(num, f"Статус → «{st['name']}» (массово)")
                import kpi
                if st["name"] in kpi.MARK_STATES:
                    kpi.mark(num, "статус «" + st["name"] + "»", me_kpi)
                if st["name"] == "Собран":
                    threading.Thread(target=courier.auto_express, args=(num, oid), daemon=True, name="xauto-" + num).start()
            else:
                with courier.db() as d:
                    row = courier._row(d, num)
                if row and row["claim"] and row["status"] not in courier.DONE and row["status"] not in ("new", "estimating", "ready_for_approval"):
                    res[num] = "у заказа едет курьер Яндекса — сначала отмените заявку"
                    continue
                oh.ms("DELETE", f"/entity/customerorder/{oid}", timeout=30)
                _olog(num, "Заказ удалён из панели")
            res[num] = "ok"
        except Busy:
            res[num] = "МойСклад долго отвечает — повторите"
        except Exception as e:
            msg = str(e)
            res[num] = "есть связанные документы (отгрузка, платёж) — удалите их в МойСклад или поставьте статус «Отменен»" if "связ" in msg.lower() or "1052" in msg or "linked" in msg.lower() else msg[:150]
    oh._cache.pop("adm_orders", None)
    return jsonify(ok=True, result=res)


@bp.post("/admin/api/orders/assembly")
@need("orders")
def orders_assembly():
    """Лист сборки: по выбранным заказам — товары всех заказов (сумма штук) и состав каждого заказа."""
    want = [x for x in ((request.get_json(silent=True) or {}).get("orders") or []) if isinstance(x, dict)][:60]
    def one(x):
        oid, num = str(x.get("id") or ""), str(x.get("number") or "")[:20]
        if oh.re.fullmatch(r"[0-9a-f-]{36}", oid):
            o = oh.ms("GET", f"/entity/customerorder/{oid}", params={"expand": "agent"}, timeout=30)
        else:
            rows = oh.ms("GET", "/entity/customerorder", params={"filter": f"name={num}", "limit": 1, "expand": "agent"}, timeout=30).get("rows", [])
            o = rows[0] if rows else None
        if not o:
            return {"number": num, "error": "не найден"}
        lines = [{"id": p["assortment"]["id"], "name": p["assortment"].get("name", ""), "code": p["assortment"].get("code", ""), "qty": int(p["quantity"])}
                 for p in oh.order_positions(o["id"]) if p["assortment"]["meta"]["type"] in RESERVABLE]
        desc = (o.get("description") or "").split("\n")
        ship = next((l[len("Отправка: "):] for l in desc if l.startswith("Отправка: ")), "")
        return {"number": o["name"], "client": (o.get("agent") or {}).get("name", ""), "ship": ship, "lines": lines}
    from concurrent.futures import ThreadPoolExecutor
    try:
        with ThreadPoolExecutor(4) as ex:                  # МойСклад: не больше 5 запросов одновременно
            res = list(ex.map(one, want))
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150]), 502
    return jsonify(ok=True, orders=res)


# ---------- наклейки на пакеты: PDF точного размера (термопринтер / A4), телефон печатает его через «Поделиться» ----------
LABEL_SIZES = {"t58": (58, 40), "t75": (75, 120), "a4": (210, 297)}
_labels = {}                       # токен → (время, pdf); воркер один (gunicorn --workers 1), живут 30 минут


def labels_pdf(items, fmt):
    import io
    from reportlab.lib.units import mm
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas
    W, H = LABEL_SIZES.get(fmt, LABEL_SIZES["a4"])
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W * mm, H * mm))
    c.setTitle("Наклейки AMURA")
    small = fmt == "t58"
    lw, lh = (105, 74.25) if fmt == "a4" else (W, H)
    pad = (3 if small else 6) * mm
    for i, x in enumerate(items):
        if fmt == "a4":
            k = i % 8
            if i and not k:
                c.showPage()
            ox, oy = (k % 2) * lw * mm, H * mm - (k // 2 + 1) * lh * mm
            c.setDash(1, 2)
            c.setLineWidth(0.3)
            c.setStrokeGray(0.6)
            c.rect(ox, oy, lw * mm, lh * mm)
            c.setDash()
        else:
            if i:
                c.showPage()
            ox, oy = 0, 0
        left, top, width = ox + pad, oy + lh * mm - pad, lw * mm - 2 * pad
        y = top
        fs = 7 if small else 10
        c.setFillGray(0)
        c.setFont("DVB", fs)
        c.drawString(left, y - fs, "AMURA")
        kind = str(x.get("kind") or "")[:20]
        if kind:
            kw = c.stringWidth(kind, "DVB", fs) + 3 * mm
            c.setStrokeGray(0)
            c.setLineWidth(0.6)
            c.rect(left + width - kw, y - fs - 1.2 * mm, kw, fs + 1.8 * mm)
            c.drawString(left + width - kw + 1.5 * mm, y - fs, kind)
        y -= fs + (2 if small else 4) * mm
        big = 20 if small else 40 if fmt == "t75" else 32
        c.setFont("DVB", big)
        c.drawString(left, y - big * 0.8, "№" + str(x.get("num") or "")[:20])
        y -= big * 0.8 + (1.5 if small else 3) * mm
        for text, font, size, maxl in ((x.get("name"), "DVB", 8.5 if small else 13, 1), (x.get("addr"), "DV", 7.5 if small else 11, 2 if small else 4)):
            for line in simpleSplit(str(text or ""), font, size, width)[:maxl]:
                c.setFont(font, size)
                c.drawString(left, y - size, line)
                y -= size * 1.2
            y -= 1 * mm
        foot = " · ".join(v for v in (str(x.get("slot") or ""), ("тел. …" + str(x.get("phone"))[-4:]) if x.get("phone") else "") if v)
        if foot and not small:
            c.setFont("DV", 9 if fmt == "a4" else 10)
            for j, line in enumerate(reversed(simpleSplit(foot, "DV", 10, width)[:2])):
                c.drawString(left, oy + pad + j * 12, line)
    c.save()
    return buf.getvalue()


@bp.post("/admin/api/labels")
@need("orders")
def labels_make():
    b = request.get_json(silent=True) or {}
    items = [x for x in (b.get("items") or []) if isinstance(x, dict)][:200]
    if not items:
        return jsonify(ok=False, error="Нет заказов для наклеек"), 400
    fmt = b.get("fmt") if b.get("fmt") in LABEL_SIZES else "a4"
    now = time.time()
    for k in [k for k, v in _labels.items() if now - v[0] > 1800]:
        _labels.pop(k, None)
    tok = secrets.token_urlsafe(18)
    _labels[tok] = (now, labels_pdf(items, fmt))
    return jsonify(ok=True, url=f"/labels/{tok}.pdf")


@bp.post("/admin/api/orders/shiplabels")
@need("orders")
def shiplabels_make():
    """Адресные этикетки своих заказов (сайт и опт) — 75×120 или 58×40 мм, по номерам заказов МойСклад (владелец 13.11.2026)."""
    import ship_label
    b = request.get_json(silent=True) or {}
    nums = [str(x) for x in (b.get("numbers") or []) if str(x).strip()][:ship_label.MAX]
    if not nums:
        return jsonify(ok=False, error="Нет заказов для этикеток"), 400
    fmt = b.get("fmt") if b.get("fmt") in ship_label.SIZES else "t75"
    try:
        items = ship_label.load(nums)
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150]), 502
    if not items:
        return jsonify(ok=False, error="Заказы не найдены в МойСклад"), 404
    now = time.time()
    for k in [k for k, v in _labels.items() if now - v[0] > 1800]:
        _labels.pop(k, None)
    tok = secrets.token_urlsafe(18)
    _labels[tok] = (now, ship_label.pdf(items, fmt, ship_label.shop_phone(), barcode=b.get("barcode") is True))
    return jsonify(ok=True, url=f"/labels/{tok}.pdf", count=len(items))


@bp.post("/admin/api/stickers")
def stickers_make():
    """Свои наклейки: произвольный текст → PDF на термопринтер (58×40 / 75×120), ссылка как у этикеток заказов."""
    import stickers
    if not _can_plabels() and not (who() and "orders" in who()["perms"]):
        return jsonify(ok=False, error="Нет доступа"), 401
    if not modules.enabled("stickers"):
        return jsonify(ok=False, error="Модуль «Свои наклейки» выключен"), 404
    b = request.get_json(silent=True) or {}
    try:
        data, n = stickers.pdf(b.get("text", ""), stickers.opts(b))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    now = time.time()
    for k in [k for k, v in _labels.items() if now - v[0] > 1800]:
        _labels.pop(k, None)
    tok = secrets.token_urlsafe(18)
    _labels[tok] = (now, data)
    return jsonify(ok=True, url=f"/labels/{tok}.pdf", count=n)


@bp.route("/admin/api/stickers/templates", methods=["GET", "POST"])
@bp.route("/admin/api/stickers/templates/<int:tid>", methods=["DELETE"])
def stickers_templates(tid=None):
    import stickers
    if not _can_plabels() and not (who() and "orders" in who()["perms"]):
        return jsonify(ok=False, error="Нет доступа"), 401
    if request.method == "POST":
        b = request.get_json(silent=True) or {}
        try:
            stickers.save_template(b.get("name"), b.get("text", ""), stickers.opts(b))
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
    elif request.method == "DELETE":
        stickers.delete_template(tid)
    return jsonify(ok=True, items=stickers.templates())


@bp.get("/labels/<tok>.pdf")
def labels_get(tok):
    from flask import Response
    v = _labels.get(tok)
    if not v:
        return "Наклейки устарели — нажмите «Печать наклеек» ещё раз", 404
    return Response(v[1], mimetype="application/pdf", headers={"Content-Disposition": "inline; filename=AMURA-labels.pdf", "Cache-Control": "no-store"})


RESERVABLE = ("product", "variant", "bundle")       # резервируются товары, модификации и комплекты (не услуги)


def _stock_of(ids, store):
    """Остаток, резерв и доступно по позициям — из ассортимента МойСклад, те же цифры, что в его карточке товара
    (отчёт «текущие остатки» отдавал остаток 0 при товаре на складе). Со складом заказа — по этому складу."""
    flt = f"stockStore={oh.API}/entity/store/{store};" if store else ""
    out = {}
    for k in range(0, len(ids), 50):
        part = ids[k:k + 50]
        data = oh.ms("GET", "/entity/assortment", params={"filter": flt + ";".join("id=" + i for i in part), "limit": 100}, timeout=20)
        for r in data.get("rows", []):
            st, rs = r.get("stock") or 0, r.get("reserve") or 0
            out[r.get("id")] = {"stock": st, "reserve": rs, "free": st - rs}
    return out


@bp.get("/admin/api/orders/<number>/stock")
@need("orders")
def order_stock(number):
    """Остаток, резерв и доступно по позициям заказа — как колонки в МойСклад (на складе заказа)."""
    store = str(request.args.get("store", ""))
    store = store if oh.re.fullmatch(r"[0-9a-f-]{36}", store) else ""
    ids = sorted({i for i in str(request.args.get("ids", "")).split(",") if oh.re.fullmatch(r"[0-9a-f-]{36}", i)})[:300]
    try:
        v = oh.cached(f"ostk:{store}:{hash(tuple(ids))}", 60, lambda: _stock_of(ids, store))
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:150]), 502
    zero = {"stock": 0, "reserve": 0, "free": 0}
    return jsonify(ok=True, items={i: v.get(i, zero) for i in ids})


@bp.post("/admin/api/orders/<number>/reserve")
@need("orders")
def order_reserve(number):
    """Поставить или снять резерв по всем товарам заказа."""
    on = bool((request.get_json(silent=True) or {}).get("on"))
    try:
        o, pos = _order_fetch(number)
        if not o:
            return jsonify(ok=False, error="Заказ не найден"), 404
        if on and not o.get("store"):
            return jsonify(ok=False, error="У заказа не указан склад — резерв поставить нельзя"), 400
        positions = []
        for p in pos:
            a = p["assortment"]
            e = {"id": p["id"], "quantity": p["quantity"], "price": p["price"], "assortment": {"meta": a["meta"]}}
            for k in ("discount", "vat", "vatEnabled"):
                if k in p:
                    e[k] = p[k]
            if a["meta"]["type"] in RESERVABLE:
                e["reserve"] = p["quantity"] if on else 0
            positions.append(e)
        oh.ms("PUT", f"/entity/customerorder/{o['id']}", json={"positions": positions}, timeout=55)
    except Exception as e:
        return jsonify(ok=False, error="Не удалось: " + str(e)[:200]), 502
    _olog(number, "Резерв поставлен" if on else "Резерв снят")
    for k in [k for k in list(oh._cache) if isinstance(k, str) and k.startswith("ostk:")]:   # в кэше бывают ключи-кортежи (каталог)
        oh._cache.pop(k, None)
    return jsonify(ok=True, reserved=on)


@bp.post("/admin/api/orders/new")
@need("orders")
def order_new():
    """Новый заказ из панели: тот же путь, что и с сайта (контрагент по телефону, резерв, комиссия, грузчик, PDF)."""
    d = request.get_json(silent=True) or {}
    key = "panel:" + (str(d.get("orderKey") or "")[:64] or secrets.token_hex(8))
    hit = oh._orders.get(key)                       # двойное нажатие «Создать» не создаёт второй заказ
    if hit:
        return jsonify(**hit[1])
    me = who() or {}
    payload, status = oh.order_core(d, key, "", None, source=f"из панели ({me.get('name') or 'менеджер'})", panel=True)
    data = payload.pop("_data", None)
    if status != 200:
        return jsonify(**payload), status
    asked = {str(p.get("id")): int(p.get("qty") or 0) for p in (d.get("items") or [])}
    got = {l["id"]: l["qty"] for l in (data or {}).get("lines", [])}
    names = {x["id"]: x["name"] for x in _all_items()[0]}
    short = [names.get(i, "товар") + (f" — {got[i]} из {n} шт." if i in got else " — нет в наличии")
             for i, n in asked.items() if got.get(i, 0) < n]
    out = dict(ok=True, number=payload["number"], total=payload["total"], short=short)
    _olog(payload["number"], f"Создан в панели: {len(got)} поз. на {payload['total']:,.0f} ₸".replace(",", " "), me.get("name"))
    import kpi
    kpi.mark(payload["number"], "создал заказ", me)       # KPI: заказ закреплён за тем, кто его создал
    oh._orders[key] = (time.time(), out)
    oh._cache.pop("adm_orders", None)
    return jsonify(**out)


@bp.get("/admin/api/orders/ship")
@need("orders")
def order_ship():
    return jsonify(ok=True, ship=[{"key": k, "name": v[0], "loader": v[1]} for k, v in oh.SHIPPING.items()],
                   loader=oh.LOADER_PRICE, feeRate=oh.FEE_RATE)


_RU, _EN = "йцукенгшщзхъфывапролджэячсмитьбюё", "qwertyuiop[]asdfghjkl;'zxcvbnm,.`"
_RU2EN, _EN2RU = str.maketrans(_RU, _EN), str.maketrans(_EN, _RU)


def smart_find(items, q, limit=30):
    """Поиск товара как в кассе МойСклад: куски слов в любом порядке («dark sun», «сел санскр»), код,
    и набор в неправильной раскладке («вфкл ыгт» = «dark sun»)."""
    q = q.lower().replace("ё", "е").strip()
    toks = [t for t in re.split(r"\s+", q) if t]
    if not toks:
        return []
    variants = [{t, t.translate(_RU2EN), t.translate(_EN2RU).replace("ё", "е")} for t in toks]
    res = []
    for i in items:
        hay = (i["name"] + " " + (i.get("brand") or "") + " " + (i.get("code") or "") + " " + (i.get("article") or "") + " "
               + (i.get("barcode") or "")).lower().replace("ё", "е")
        flat = re.sub(r"[\s\-_.,/+()]", "", hay)               # «spf50» найдёт «SPF 50+», «watergel» — «Water-Gel»
        score = 0
        for vs in variants:
            best = 0
            for v in vs:
                if re.search(r"(^|[\s\-_/(.,+])" + re.escape(v), hay):
                    best = 3                                      # совпало с началом слова
                    break
                if v in hay or (len(v) > 2 and v in flat):
                    best = max(best, 1)
            if not best:
                break
            score += best
        else:
            code = (i.get("code") or "").lower()
            if q == code or q.lstrip("0") == code.lstrip("0"):
                score += 100
            if q in hay:
                score += 5
            res.append((-score, i.get("qty", 0) <= 0, i["name"].lower(), i))
    res.sort(key=lambda r: r[:3])
    return [r[3] for r in res[:limit]]


_api_uid = [None]
def _consent_of(number):
    try:
        return oh.order_consent(number)
    except Exception as e:
        print("Журнал согласий:", str(e)[:150], flush=True)
        return None


_DIFF_NAMES = {"description": "комментарий", "agent": "контрагент", "moment": "дата", "applicable": "проведение", "deliveryPlannedMoment": "план. дата отгрузки",
               "store": "склад", "organization": "организация", "project": "проект", "salesChannel": "канал продаж", "attributes": "доп. поля",
               "rate": "валюта", "contract": "договор", "vatEnabled": "НДС", "name": "номер", "owner": "владелец", "group": "отдел"}


def _nm(v):
    return (v or {}).get("name", "") if isinstance(v, dict) else str(v or "")


def _audit_text(ev):
    t = ev.get("eventType")
    if t == "create":
        return "Заказ создан"
    if t == "delete":
        return "Заказ удалён"
    if t == "print":
        return "Печать / выгрузка документа"
    if t != "update":
        return t or ""
    out = []
    for k, v in (ev.get("diff") or {}).items():
        if k == "state":
            out.append(f"Статус: «{_nm(v.get('oldValue'))}» → «{_nm(v.get('newValue'))}»")
        elif k == "sum":
            out.append(f"Сумма: {v.get('oldValue', 0):,.0f} → {v.get('newValue', 0):,.0f} ₸".replace(",", " "))
        elif k == "positions":
            for pv in v if isinstance(v, list) else []:
                a, b_ = pv.get("oldValue"), pv.get("newValue")
                nm = _nm((b_ or a or {}).get("assortment")) or "товар"
                if b_ and not a:
                    out.append(f"＋ {nm} — {b_.get('quantity', 0):g} шт. × {b_.get('price', 0):,.0f} ₸".replace(",", " "))
                elif a and not b_:
                    out.append(f"− {nm} ({a.get('quantity', 0):g} шт.)")
                elif a and b_:
                    if a.get("quantity") != b_.get("quantity"):
                        out.append(f"{nm}: {a.get('quantity', 0):g} → {b_.get('quantity', 0):g} шт.")
                    if a.get("price") != b_.get("price"):
                        out.append(f"{nm}: цена {a.get('price', 0):,.0f} → {b_.get('price', 0):,.0f} ₸".replace(",", " "))
        elif k in ("shipmentAddress", "shipmentAddressFull", "updated", "payedSum", "shippedSum", "invoicedSum", "reservedSum"):
            continue
        else:
            out.append("Изменено: " + _DIFF_NAMES.get(k, k))
    return "\n".join(out)


@bp.get("/admin/api/orders/<number>/history")
@need("orders")
def order_history(number):
    """История заказа: правки из панели (кто из команды) + журнал МойСклад (правки прямо в МойСклад и сценарии)."""
    items, warn = [], ""
    try:
        with inbox.db() as d:
            rows = d.run("SELECT at, who, text FROM order_log WHERE number=%s ORDER BY at DESC LIMIT 200", (str(number),), many=True)
        items += [{"at": r[0], "who": r[1], "text": r[2], "src": "panel"} for r in rows]
    except Exception:
        pass                                           # таблицы ещё нет — правок из панели не было
    panel_at = [i["at"] for i in items]
    oid = request.args.get("id", "")
    try:
        if not oh.re.fullmatch(r"[0-9a-f-]{36}", oid):
            rr = oh.ms("GET", "/entity/customerorder", params={"filter": f"name={number}", "limit": 1}, timeout=15)["rows"]
            oid = rr[0]["id"] if rr else ""
        if oid:
            if _api_uid[0] is None:
                try:
                    _api_uid[0] = oh.ms("GET", "/context/employee", timeout=10).get("uid", "")
                except Exception:
                    _api_uid[0] = ""
            evs = oh.ms("GET", f"/entity/customerorder/{oid}/audit", params={"limit": 100}, timeout=20).get("rows", [])
            for ev in evs:
                txt = _audit_text(ev)
                if not txt:
                    continue
                try:
                    at = datetime.strptime(ev["moment"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(hours=3))).timestamp()  # время МойСклад — Москва
                except Exception:
                    at = 0
                uid = ev.get("uid", "")
                if uid and uid == _api_uid[0] and ev.get("eventType") == "update" and any(abs(at - p) < 120 for p in panel_at):
                    continue                           # та же правка, что уже записана панелью с именем сотрудника
                who_ = "Сценарий МойСклад" if uid.startswith("system@") else ("Сайт / панель" if uid and uid == _api_uid[0] else uid.split("@")[0])
                items.append({"at": at, "who": who_, "text": txt, "src": "ms"})
    except Exception as e:
        print("История заказа из МойСклад:", e, flush=True)
        warn = "Журнал МойСклад сейчас не ответил — показаны только правки из панели"
    items.sort(key=lambda i: -i["at"])
    return jsonify(ok=True, items=items[:200], warn=warn)


@bp.get("/admin/api/orders-search")
@need("orders")
def order_search():
    q = request.args.get("q", "").strip().lower()
    if len(q) < 2:
        return jsonify(ok=True, items=[])
    shown, hid = _all_items()
    v = oh._cache.get("live")
    gone = (v[1].get("outItems") if v else None) or []          # нет в наличии — тоже находятся и добавляются
    pool = {i["id"]: i for i in gone + hid + shown}
    try:                                                         # плюс ВСЕ товары МойСклад: давно без остатка и в минусе (архив — нет)
        for i in oh.panel_search(q, 50):                         # МС ищет по search=запрос, но шире нашего — фильтруем ниже
            pool.setdefault(i["id"], i)
    except Exception as e:
        print("Поиск по всем товарам МойСклад:", str(e)[:150], flush=True)
    # только совпавшие с запросом (все слова в любом порядке, части слов; код, артикул, штрихкод) — как в МойСклад
    out = smart_find(list(pool.values()), q, 60)
    grp = lambda i: 0 if i.get("qty", 0) > 0 else (1 if i.get("qty", 0) == 0 else 2)   # noqa: E731
    out.sort(key=grp)                                            # сначала в наличии, потом 0, потом минус (внутри — по совпадению)
    return jsonify(ok=True, items=[{"type": "product", "id": i["id"], "name": i["name"], "code": i.get("code", ""), "qty": i.get("qty", 0),
                                    "price": oh.unit_price(i, 1, True), "img": oh.img_url(i.get("img"))} for i in out[:40]])


@bp.put("/admin/api/orders/<number>")
@need("orders")
def order_edit(number):
    """Правка заказа: состав, цены, комментарий. Комиссия банка пересчитывается сама."""
    b = request.get_json(silent=True) or {}
    lines = b.get("lines") or []
    if not isinstance(lines, list) or not lines:
        return jsonify(ok=False, error="В заказе должен остаться хотя бы один товар"), 400
    try:
        o, pos = _order_fetch(number)
        if not o:
            return jsonify(ok=False, error="Заказ не найден"), 404
        positions, goods, loader = [], 0, 0
        prod = [p for p in pos if p["assortment"]["meta"]["type"] in RESERVABLE]
        keep_res = not prod or any((p.get("reserve") or 0) > 0 for p in prod)
        try:
            free = oh.panel_catalog()
        except Exception:
            free = {}
        if len(lines) > 1000:
            return jsonify(ok=False, error="Слишком много позиций"), 400
        for l in lines:
            qty, price = int(float(l.get("qty") or 0)), float(l.get("price") or 0)
            if qty <= 0 or price < 0 or not oh.re.fullmatch(r"[0-9a-f-]{36}", str(l.get("id", ""))) or l.get("type") not in ("product", "bundle", "variant", "service"):
                return jsonify(ok=False, error="Проверьте количество и цены"), 400
            p = {"quantity": qty, "price": round(price * 100), "assortment": oh.meta(l["type"], l["id"])}
            if l["type"] in RESERVABLE and keep_res:            # резерв остаётся как был: сняли — правка его не ставит
                p["reserve"] = qty
                if not l.get("pos"):                            # новая строка: резерв не больше остатка (нет в наличии — без резерва)
                    p["reserve"] = min(qty, max(0, int((free.get(l["id"]) or {}).get("qty") or 0)))
            if l.get("pos") and oh.re.fullmatch(r"[0-9a-f-]{36}", str(l["pos"])):
                p["id"] = l["pos"]
            positions.append(p)
            goods += qty * price
        had_fee = False
        for p in pos:                                  # грузчик остаётся как был, комиссия банка пересчитывается
            a = p["assortment"]
            if a.get("code") == oh.LOADER_CODE:
                loader += p["price"] / 100 * p["quantity"]
                positions.append({"id": p["id"], "quantity": p["quantity"], "price": p["price"], "assortment": {"meta": a["meta"]}})
            elif a["meta"]["type"] == "service" and a.get("name") == oh.FEE_NAME:
                had_fee = True
                feep = {"id": p["id"], "quantity": 1, "assortment": {"meta": a["meta"]}}
                positions.append(feep)
        if had_fee:
            feep["price"] = int((goods + loader) * oh.FEE_RATE + 0.5) * 100
        body = {"positions": positions}
        if "description" in b:
            body["description"] = str(b.get("description") or "")[:2000]
        oh.ms("PUT", f"/entity/customerorder/{o['id']}", json=body, timeout=55)
    except Exception as e:
        return jsonify(ok=False, error="Не удалось сохранить: " + str(e)[:200]), 502
    try:                                               # что поменялось — в журнал
        old = {p["assortment"]["id"]: (p["assortment"].get("name", ""), int(p["quantity"]), p["price"] / 100) for p in pos
               if p["assortment"].get("code") != oh.LOADER_CODE and p["assortment"].get("name") != oh.FEE_NAME}
        new = {str(l["id"]): (str(l.get("name") or ""), int(float(l["qty"])), float(l["price"])) for l in lines}
        ch = []
        for i, (n, q, pr) in new.items():
            if i not in old:
                ch.append(f"＋ {n or 'товар'} — {q} шт. × {pr:,.0f} ₸".replace(",", " "))
            else:
                n0, q0, p0 = old[i]
                if q != q0:
                    ch.append(f"{n or n0}: {q0} → {q} шт.")
                if abs(pr - p0) > 0.009:
                    ch.append(f"{n or n0}: цена {p0:,.0f} → {pr:,.0f} ₸".replace(",", " "))
        ch += [f"− {n} ({q} шт.)" for i, (n, q, _) in old.items() if i not in new]
        if "description" in b and str(b.get("description") or "")[:2000] != (o.get("description") or ""):
            ch.append("Изменён комментарий")
        if ch:
            _olog(number, "\n".join(ch))
    except Exception as e:
        print("Журнал правки заказа:", e, flush=True)
    oh._cache.pop("adm_orders", None)
    oh._pdfs.pop(str(number), None)                 # старый PDF больше не верен — собираем новый в фоне
    oh.pdf_prepare([(number, o["id"])])
    return jsonify(ok=True)


def _all_items():
    v = oh._cache.get("live")
    data = v[1] if v else oh.refresh(oh.LIVE_TTL)
    return data["items"], data.get("hiddenItems", [])


@bp.get("/admin/api/brands")
@need("products")
def brands():
    shown, hid = _all_items()
    b = {}
    for i in shown + hid + _gone_items():
        r = b.setdefault(i.get("brand") or "Без бренда", {"brand": i.get("brand") or "Без бренда", "total": 0, "hidden": 0})
        r["total"] += 1
    for i in hid:
        b[i.get("brand") or "Без бренда"]["hidden"] += 1
    return jsonify(ok=True, brands=sorted(b.values(), key=lambda r: r["brand"].lower()))


def _gone_items():
    """Товары без остатка — в списке «Товары на сайте» видны выключенными. Берутся из своей базы (зеркало МойСклад),
    если её нет — из живого каталога (там только те, что ушли в ноль недавно). Кэш 10 минут."""
    v = oh._cache.get("gone")
    if v and 0 <= time.time() - v[0] < 600:
        return v[1]
    shown, hid = _all_items()
    have = {i["id"] for i in shown + hid}
    live = oh._cache.get("live")
    out = {i["id"]: dict(i, qty=0) for i in ((live[1].get("outItems") if live else None) or []) if i["id"] not in have}
    try:
        with mirror.db() as d:
            rows = d.run("SELECT id, code, name, folder, prices FROM ms_product WHERE kind='product' AND archived=0 AND deleted=0", many=True) or []
        for pid, code, name, folder, prices in rows:
            if pid in have or pid in out or code == oh.LOADER_CODE:
                continue
            pr = json.loads(prices or "{}")
            out[pid] = {"id": pid, "code": code or "", "name": name or "", "brand": (folder or "").split("/")[0].strip(), "qty": 0,
                        "rtl": pr.get(oh.PRICE_RTL, 0), "opt": pr.get(oh.PRICE_OPT, 0)}
    except Exception as e:
        print("Товары без остатка из своей базы не прочитаны:", e, flush=True)
    res = list(out.values())
    oh._cache["gone"] = (time.time(), res)
    return res


def _filtered(q, brand, gone=True):
    """Товары списка «Товары на сайте» по поиску и бренду — как их видит владелец. gone — с товарами без остатка (в конце списка)."""
    shown, hid = _all_items()
    hidset = {i["id"] for i in hid}
    q = (q or "").strip().lower()
    rows = [i for i in shown + hid + (_gone_items() if gone else [])
            if (not brand or (i.get("brand") or "Без бренда") == brand)
            and (not q or q in (i["name"] + " " + i.get("brand", "") + " " + i.get("code", "")).lower())]
    return rows, hid, hidset


@bp.get("/admin/api/products")
@need("products")
def products():
    rows, hid, hidset = _filtered(request.args.get("q", ""), request.args.get("brand", ""))
    rows.sort(key=lambda i: (i["qty"] <= 0, i["id"] not in hidset, i["name"]))
    size = min(max(int(request.args.get("size", 100) or 100), 10), 200)
    start = max(int(request.args.get("offset", 0) or 0), 0)
    out = sum(i["qty"] <= 0 for i in rows)
    return jsonify(ok=True, total=len(rows), outHere=out, hiddenTotal=len(hid),
                   hiddenHere=sum(i["id"] in hidset for i in rows), items=[
        {"id": i["id"], "code": i.get("code", ""), "name": i["name"], "brand": i.get("brand", ""), "qty": i["qty"],
         "rtl": i.get("rtl", 0), "opt": i.get("opt", 0), "hidden": i["id"] in hidset, "out": i["qty"] <= 0} for i in rows[start:start + size]])


def _set_hidden(ids, val):
    meta = _attr("product", ATTR_HIDDEN, "boolean")["meta"]
    for k in range(0, len(ids), 200):          # МойСклад обновляет пачкой одним запросом
        oh.ms("POST", "/entity/product", json=[{"meta": oh.meta("product", i)["meta"], "attributes": [{"meta": meta, "value": val}]}
                                                for i in ids[k:k + 200]], timeout=40)
    oh._cache.pop("hidden", None)
    oh._cache.pop("live", None)       # каталог пересоберётся с новой видимостью


@bp.post("/admin/api/products/<pid>/hidden")
@need("products")
def set_hidden(pid):
    if not oh.re.fullmatch(r"[0-9a-f-]{36}", pid):
        return jsonify(ok=False, error="Неверный товар"), 400
    _set_hidden([pid], bool((request.get_json(silent=True) or {}).get("hidden")))
    return jsonify(ok=True)


@bp.post("/admin/api/brands/hidden")
@need("products")
def set_brand_hidden():
    d = request.get_json(silent=True) or {}
    shown, hid = _all_items()
    brand, val = d.get("brand", ""), bool(d.get("hidden"))
    ids = [i["id"] for i in (shown if val else hid) if (i.get("brand") or "Без бренда") == brand]
    _set_hidden(ids, val)
    return jsonify(ok=True, changed=len(ids))


@bp.post("/admin/api/products/hidden-all")
@need("products")
def set_all_hidden():
    """Общий переключатель над списком: скрыть или показать все найденные товары (с учётом поиска и бренда)."""
    d = request.get_json(silent=True) or {}
    rows, _, hidset = _filtered(d.get("q", ""), d.get("brand", ""), gone=False)   # без остатка на сайт и так не выходят
    val = bool(d.get("hidden"))
    ids = [i["id"] for i in rows if (i["id"] in hidset) != val]
    if ids:
        _set_hidden(ids, val)
    return jsonify(ok=True, changed=len(ids))


@bp.route("/admin/api/pay", methods=["GET", "PUT"])
@guard
def pay():
    if request.method == "PUT":
        text = str((request.get_json(silent=True) or {}).get("text", "")).strip()[:3000]
        data = json.dumps({"text": text, "by": "admin", "at": datetime.now(oh.ALMATY).strftime("%d.%m.%Y %H:%M")}, ensure_ascii=False)
        oh.ms("PUT", f"/entity/organization/{oh.organization()}", json={"attributes": [{"meta": _attr("organization", ATTR_PAY, "text")["meta"], "value": data}]})
        oh._cache.pop("paytext", None)
        return jsonify(ok=True)
    s = pay_settings()
    return jsonify(ok=True, text=s.get("text") or oh.pay_text(), at=s.get("at", ""))


# ---------- баннеры главной ----------
# Оптовый сайт — баннеры в доп. поле организации МойСклад (как раньше); розничный — в нашей базе (setting banners_retail).
# Один стандарт на оба сайта (решение владельца 11.11.2026): компьютер 3:1 (1800×600), телефон 16:9 (1280×720, поле imgM).
# Картинки из панели сжимаем в WebP при загрузке; на сайте их не режем — вписываем целиком.
BANNER_IMG_MAX = 8 * 1024 * 1024
BANNER_IMG_TYPES = ("image/jpeg", "image/png", "image/webp")
BANNER_KINDS = {"d": (1800, 600, "3:1 — 1800×600"), "m": (1280, 720, "16:9 — 1280×720")}
BANNER_TTL = 3600            # список баннеров меняется только из панели, а она сбрасывает кэш сама
_bimg_ready = [False]


def banner_webp(data, width):
    """Картинка → WebP не шире width, ~200 КБ. Возвращает (bytes, w, h) исходника."""
    import io
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    w0, h0 = im.size
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "A" in im.getbands() or im.mode == "P" else "RGB")
    if im.width > width:
        im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
    out = b""
    for q in (80, 70, 60, 50):
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=q, method=6)
        out = buf.getvalue()
        if len(out) <= 250 * 1024:
            break
    return out, w0, h0


def banner_warn(w, h, kind):
    want_w, want_h, label = BANNER_KINDS[kind]
    if abs(w / max(h, 1) - want_w / want_h) > 0.03:
        return f"Нужно {label}, а у картинки {w}×{h} — на сайте впишется целиком с полями по краям"
    if w < want_w * 0.8:
        return f"Картинка {w}×{h} — маловата, нужно {label}: может быть нечёткой"
    return ""


def _bimg_db():
    d = inbox.db()
    if not _bimg_ready[0]:
        blob = "BYTEA" if inbox.PG else "BLOB"
        d.run(f"CREATE TABLE IF NOT EXISTS banner_img (id TEXT PRIMARY KEY, mime TEXT, data {blob}, at DOUBLE PRECISION)")
        d.c.commit()
        _bimg_ready[0] = True
    return d


def _site():
    return "retail" if request.args.get("site") == "retail" else "opt"


def _clean_banners(d):
    slides = []
    for s in (d.get("slides") or [])[:8]:
        title = str(s.get("title", "")).strip()[:80]
        img = str(s.get("img", "")).strip()[:300]
        if not title and not img:
            continue
        bg = str(s.get("bg", ""))
        out = {"title": title, "text": str(s.get("text", "")).strip()[:200],
               "bg": bg if oh.re.fullmatch(r"#[0-9a-fA-F]{6}", bg) else "#14503C"}
        if oh.re.match(r"https?://", img):
            out["img"] = img
            img_m = str(s.get("imgM", "")).strip()[:300]
            if oh.re.match(r"https?://", img_m):
                out["imgM"] = img_m
        tags = [str(t).strip()[:24] for t in (s.get("tags") or []) if str(t).strip()][:4]
        if tags:
            out["tags"] = tags
        link = s.get("link") or {}
        for k in ("brand", "q", "url"):
            if str(link.get(k, "")).strip():
                out["link"] = {k: str(link[k]).strip()[:200]}
        if link.get("sort") in ("new",):
            out["link"] = {"sort": "new"}
        if out.get("link") and str(s.get("button", "")).strip():
            out["button"] = str(s["button"]).strip()[:30]
        if s.get("off"):
            out["off"] = True
        slides.append(out)
    return {"autoplaySec": min(max(int(d.get("autoplaySec") or 6), 3), 20), "size": "m", "slides": slides}


def banners_saved():
    org = oh.ms("GET", f"/entity/organization/{oh.organization()}")
    for a in org.get("attributes") or []:
        if a.get("name") == ATTR_BANNERS and a.get("value"):
            try:
                return json.loads(a["value"])
            except Exception:
                return None
    return None


def banners_retail():
    with inbox.db() as d:
        raw = inbox.get_setting(d, "banners_retail", "")
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return None


@bp.get("/banners")
def banners_public():
    """Баннеры для сайта (?site=retail — розничного); пусто — сайт показывает свои баннеры по умолчанию."""
    retail = _site() == "retail"
    try:
        d = oh.cached("banners_retail" if retail else "banners", BANNER_TTL, banners_retail if retail else banners_saved)
    except Exception:
        d = None
    if not d:
        return jsonify(error="none"), 404
    body = {"autoplaySec": d.get("autoplaySec", 6), "size": "m", "slides": [s for s in d.get("slides") or [] if not s.get("off")]}
    resp = jsonify(**body)
    resp.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=600"
    resp.add_etag()
    return oh.cors(resp.make_conditional(request))


@bp.get("/banners/img/<bid>")
def banner_img(bid):
    if not re.fullmatch(r"[a-f0-9]{24}", bid):
        return jsonify(error="none"), 404
    with _bimg_db() as d:
        r = d.run("SELECT data, mime FROM banner_img WHERE id=%s", (bid,), one=True)
    if not r:
        return jsonify(error="none"), 404
    data, mime = bytes(r[0]), r[1]
    if mime != "image/webp" and len(data) > 300 * 1024:      # загруженные до сжатия (PNG по 2 МБ) — сжимаем один раз и сохраняем
        try:
            data, mime = banner_webp(data, 1800)[0], "image/webp"
            with _bimg_db() as d:
                d.run("UPDATE banner_img SET data=%s, mime=%s WHERE id=%s", (data, mime, bid))
        except Exception as e:
            print("Баннеры: сжатие", bid, e, flush=True)
            data, mime = bytes(r[0]), r[1]
    resp = oh.cors(oh.Response(data, mimetype=mime))
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@bp.post("/admin/api/banners/upload")
@guard
def banner_upload():
    """Картинка баннера из панели (?kind=d — компьютер, m — телефон): сжимаем в WebP и отдаём по постоянной ссылке /banners/img/<id>."""
    f = request.files.get("file")
    if not f:
        return jsonify(ok=False, error="Файл не выбран"), 400
    mime = (f.mimetype or "").lower()
    if mime not in BANNER_IMG_TYPES:
        return jsonify(ok=False, error="Нужна картинка JPG, PNG или WEBP"), 400
    data = f.read()
    if len(data) > BANNER_IMG_MAX:
        return jsonify(ok=False, error="Картинка больше 8 МБ — уменьшите её"), 413
    kind = request.args.get("kind") if request.args.get("kind") in BANNER_KINDS else "d"
    try:
        webp, w, h = banner_webp(data, BANNER_KINDS[kind][0])
    except Exception:
        return jsonify(ok=False, error="Не получилось открыть картинку — сохраните её как JPG или PNG"), 400
    bid = secrets.token_hex(12)
    with _bimg_db() as d:
        d.run("INSERT INTO banner_img (id, mime, data, at) VALUES (%s,%s,%s,%s)", (bid, "image/webp", webp, time.time()))
    root = request.url_root.replace("http://", "https://", 1).rstrip("/")
    return jsonify(ok=True, url=f"{root}/banners/img/{bid}", w=w, h=h, kb=round(len(webp) / 1024), was_kb=round(len(data) / 1024),
                   warn=banner_warn(w, h, kind))


@bp.route("/admin/api/banners", methods=["GET", "PUT"])
@guard
def banners_admin():
    retail = _site() == "retail"
    if request.method == "PUT":
        d = _clean_banners(request.get_json(silent=True) or {})
        raw = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
        if retail:
            with inbox.db() as db_:
                inbox.set_setting(db_, "banners_retail", raw)
            oh._cache.pop("banners_retail", None)
            return jsonify(ok=True, **d)
        if len(raw) > 4000:
            return jsonify(ok=False, error="Слишком много текста — сократите баннеры"), 400
        oh.ms("PUT", f"/entity/organization/{oh.organization()}", json={"attributes": [{"meta": _attr("organization", ATTR_BANNERS, "text")["meta"], "value": raw}]})
        oh._cache.pop("banners", None)
        return jsonify(ok=True, **d)
    if retail:
        d = banners_retail()
        return jsonify(ok=True, saved=bool(d), **_clean_banners(d or {"slides": RETAIL_BANNERS_DEFAULT}))
    d = banners_saved()
    if not d:                                  # ещё не сохраняли — берём баннеры, которые сейчас на сайте
        try:
            d = oh._site_get(f"{oh.SITE_URL}/banners.json", timeout=10).json()
        except Exception:
            d = {"autoplaySec": 6, "slides": []}
    return jsonify(ok=True, saved=bool(banners_saved is not None and d), **_clean_banners(d))


# такие же баннеры по умолчанию у розничного сайта (retail/banners.js) — показываются, пока в панели ничего не сохранено
RETAIL_BANNERS_DEFAULT = [
    {"title": "Корейская косметика с доставкой", "text": "Оригинальный уход со склада в Алматы. Доставка по городу и по всему Казахстану.",
     "tags": ["Оригинал", "Доставка по Казахстану"], "bg": "#14503C"},
    {"title": "Новинки недели", "text": "Свежие поступления — смотрите первыми.", "button": "Смотреть новинки",
     "link": {"sort": "new"}, "bg": "#1E3A5F"},
]


# ---------- инбокс и ИИ ----------
import inbox  # noqa: E402


@bp.get("/admin/api/inbox/status")
@need("inbox")
def inbox_status():
    with inbox.db() as d:
        return jsonify(ok=True, persistent=inbox.PG, key=bool(inbox.OPENAI_KEY), aiOn=inbox.ai_on(d), model=inbox.OPENAI_MODEL,
                       unread=(d.run("SELECT COALESCE(SUM(unread),0) FROM conv", one=True) or [0])[0])


@bp.get("/admin/api/inbox/convs")
@need("inbox")
def inbox_convs():
    with inbox.db() as d:
        rows = d.run("SELECT id, name, username, status, unread, last_at, last_text, chat_id FROM conv WHERE last_at IS NULL OR last_at>0 ORDER BY last_at DESC LIMIT 100", many=True)   # пустые диалоги (клиенты, добавленные в группу) — не показываем
    return jsonify(ok=True, convs=[{"id": r[0], "name": r[1], "username": r[2], "status": r[3], "unread": r[4], "at": r[5], "text": r[6],
                                    "channel": inbox.channel(r[7]), "phone": wa.number(r[7]) if wa.is_wa(r[7]) else "",
                                    "line": wa.line_name(r[7]) if wa.is_wa(r[7]) else ""} for r in rows])


def _msg_json(m):
    media = None
    if len(m) > 5 and m[5]:
        try:
            media = json.loads(m[5])
            media["url"] = f"/admin/api/inbox/file/{media['id']}?t={_sig('fl' + media['id'])}"
        except Exception:
            media = None
    return {"id": m[0], "role": m[1], "text": m[2], "at": m[4], "media": media, "edited": (m[6] if len(m) > 6 else None) or 0,
            "photo": (f"/admin/api/inbox/photo/{m[3]}?t={_sig('ph' + m[3])}" if m[3] else "")}


@bp.get("/admin/api/inbox/conv/<int:cid>")
@need("inbox")
def inbox_conv(cid):
    with inbox.db() as d:
        c = d.run("SELECT id, name, username, status, chat_id FROM conv WHERE id=%s", (cid,), one=True)
        if not c:
            return jsonify(ok=False, error="Диалог не найден"), 404
        d.run("UPDATE conv SET unread=0 WHERE id=%s", (cid,))
        ms_ = d.run("SELECT id, role, text, photo, at, media, edited FROM msg WHERE conv_id=%s ORDER BY id DESC LIMIT 100", (cid,), many=True)[::-1]
    lastc = max([m[4] for m in ms_ if m[1] == "client"] or [0])
    isw, ch = wa.is_wa(c[4]), inbox.channel(c[4])
    age = time.time() - lastc
    opn = age < 86400 - 60 if isw else age < 7 * 86400 - 60 if ch == "ig" else True      # WhatsApp — 24 ч, Instagram — 7 дней (после 24 ч с меткой «ответ менеджера»)
    return jsonify(ok=True, conv={"id": c[0], "name": c[1], "username": c[2], "status": c[3], "channel": ch,
                                  "phone": wa.number(c[4]) if isw else "", "line": wa.line_name(c[4]) if isw else "",
                                  "open": opn, "late": ch == "ig" and age >= 86400 - 60},
                   messages=[_msg_json(m) for m in ms_])


@bp.post("/admin/api/inbox/conv/<int:cid>/send")
@need("inbox")
def inbox_send(cid):
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()[:3500]
    if not text:
        return jsonify(ok=False, error="Пустое сообщение"), 400
    with inbox.db() as d:
        c = d.run("SELECT chat_id FROM conv WHERE id=%s", (cid,), one=True)
        if not c:
            return jsonify(ok=False, error="Диалог не найден"), 404
        try:
            ext = inbox.send_text(c[0], text)
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:300]), 502
        inbox.save_msg(d, cid, "manager", text, ext=ext)
        d.run("UPDATE conv SET status='manager' WHERE id=%s", (cid,))     # менеджер ответил — ИИ молчит
    return jsonify(ok=True)


@bp.post("/admin/api/inbox/conv/<int:cid>/msg/<int:mid>/edit")
@need("inbox")
def inbox_edit(cid, mid):
    """Изменить отправленный текст (менеджера или ИИ). Telegram и чат сайта — правка на месте, WhatsApp и Instagram — «Исправление» отдельным сообщением."""
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()[:3500]
    if not text:
        return jsonify(ok=False, error="Пустое сообщение"), 400
    with inbox.db() as d:
        c = d.run("SELECT chat_id FROM conv WHERE id=%s", (cid,), one=True)
        m = d.run("SELECT role, text, photo, media, ext FROM msg WHERE id=%s AND conv_id=%s", (mid, cid), one=True)
        if not c or not m:
            return jsonify(ok=False, error="Сообщение не найдено"), 404
        if m[0] not in ("manager", "ai") or m[2] or m[3]:
            return jsonify(ok=False, error="Изменить можно только свой текст без вложений"), 400
        if text == (m[1] or ""):
            return jsonify(ok=True, inplace=True)
        try:
            inplace = inbox.edit_text(c[0], m[4], text)
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:300]), 502
        d.run("UPDATE msg SET text=%s, edited=%s WHERE id=%s", (text, time.time(), mid))
        last = d.run("SELECT id FROM msg WHERE conv_id=%s ORDER BY id DESC LIMIT 1", (cid,), one=True)
        if last and last[0] == mid:
            d.run("UPDATE conv SET last_text=%s WHERE id=%s", (text[:120], cid))
    return jsonify(ok=True, inplace=inplace)


@bp.post("/admin/api/inbox/conv/<int:cid>/status")
@need("inbox")
def inbox_set_status(cid):
    st = (request.get_json(silent=True) or {}).get("status")
    if st not in ("ai", "manager", "closed"):
        return jsonify(ok=False, error="Неверный статус"), 400
    with inbox.db() as d:
        d.run("UPDATE conv SET status=%s WHERE id=%s", (st, cid))
    return jsonify(ok=True)


MAX_UPLOAD = 20 * 1024 * 1024        # лимит Telegram на скачивание файлов ботом


def _ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        import shutil
        return shutil.which("ffmpeg")


def _convert(data, args, suffix_in=".bin"):
    """Прогоняет аудио через ffmpeg. Возвращает байты или None, если ffmpeg недоступен или упал."""
    import subprocess
    import tempfile
    exe = _ffmpeg()
    if not exe:
        return None
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in" + suffix_in)
        out = os.path.join(td, "out" + args[-1])
        open(src, "wb").write(data)
        r = subprocess.run([exe, "-y", "-loglevel", "error", "-i", src] + args[:-1] + [out], capture_output=True, timeout=60)
        return open(out, "rb").read() if r.returncode == 0 and os.path.exists(out) else None


def _send_file_wa(chat, data, name, mime, kind, caption, dur):
    """Файл менеджера -> WhatsApp. Возвращает (media, photo) для записи в диалог."""
    if kind == "voice":
        ogg = _convert(data, ["-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", "-application", "voip", ".ogg"],      # WhatsApp принимает голосовые только в моно
                       ".m4a" if ("mp4" in mime or "m4a" in mime) else ".webm")
        if not ogg:
            raise RuntimeError("Не удалось подготовить голосовое для WhatsApp")
        return {"t": "voice", "id": "wa:" + wa.send_media(chat, "audio", ogg, "voice.ogg", "audio/ogg"), "dur": int(float(dur or 0))}, None
    if mime in ("image/jpeg", "image/png") and len(data) <= 5 * 1024 * 1024:
        return None, "wa:" + wa.send_media(chat, "image", data, name, mime, caption)
    if mime in ("video/mp4", "video/3gpp") and len(data) <= 16 * 1024 * 1024:
        return {"t": "video", "id": "wa:" + wa.send_media(chat, "video", data, name, mime, caption), "dur": 0}, None
    return {"t": "doc", "id": "wa:" + wa.send_media(chat, "document", data, name, mime, caption), "name": name, "size": len(data), "mime": mime}, None


def _send_file_ig(chat, data, name, mime, kind, caption, dur):
    """Файл менеджера -> Instagram (голосовое — аудиовложением m4a). Возвращает (media, photo) для записи в диалог."""
    if kind == "voice":
        m4a = _convert(data, ["-vn", "-ac", "1", "-c:a", "aac", "-b:a", "64k", ".m4a"],
                       ".m4a" if ("mp4" in mime or "m4a" in mime) else ".ogg" if "ogg" in mime else ".webm")
        if not m4a and ("mp4" in mime or "m4a" in mime or "aac" in mime):
            m4a = data
        if not m4a:
            raise RuntimeError("Не удалось подготовить голосовое для Instagram")
        return {"t": "voice", "id": ig.send_media(chat, "audio", m4a, "voice.m4a", "audio/mp4"), "dur": int(float(dur or 0))}, None
    if mime in ("image/jpeg", "image/png", "image/gif") and len(data) <= 8 * 1024 * 1024:
        return None, ig.send_media(chat, "image", data, name, mime, caption)
    if mime.startswith("video/") and len(data) <= 25 * 1024 * 1024:
        return {"t": "video", "id": ig.send_media(chat, "video", data, name, mime, caption), "dur": 0}, None
    if mime.startswith("audio/"):
        return {"t": "voice", "id": ig.send_media(chat, "audio", data, name, mime, caption), "dur": 0}, None
    return {"t": "doc", "id": ig.send_media(chat, "file", data, name, mime, caption), "name": name, "size": len(data), "mime": mime}, None


@bp.post("/admin/api/inbox/conv/<int:cid>/send-file")
@need("inbox")
def inbox_send_file(cid):
    """Менеджер отправляет клиенту фото, файл, голосовое (kind=voice) или видеокружок (kind=round) из панели."""
    f = request.files.get("file")
    if not f:
        return jsonify(ok=False, error="Файл не выбран"), 400
    data = f.read()
    if len(data) > MAX_UPLOAD:
        return jsonify(ok=False, error="Файл больше 20 МБ"), 413
    caption = str(request.form.get("caption", "")).strip()[:900]
    kind, mime = request.form.get("kind", ""), (f.mimetype or "application/octet-stream")
    name = (f.filename or "file").replace("/", "_")[:80]
    with inbox.db() as d:
        c = d.run("SELECT chat_id FROM conv WHERE id=%s", (cid,), one=True)
        if not c:
            return jsonify(ok=False, error="Диалог не найден"), 404
        try:
            deliver_file(d, cid, c[0], data, name, mime, kind, caption, request.form.get("dur", 0))
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:300]), 502
        d.run("UPDATE conv SET status='manager' WHERE id=%s", (cid,))
    return jsonify(ok=True)


def deliver_file(d, cid, chat, data, name, mime, kind="", caption="", dur=0):
    """Отправить файл клиенту в его мессенджер и записать в диалог (из чата панели и из рассылок). Ошибка отправки — исключение."""
    if kind == "round":                                 # видеокружок: квадрат 384×384, mp4 — как «кружок» Telegram
        mp4 = _convert(data, ["-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=384:384", "-c:v", "libx264", "-preset", "veryfast",
                              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", ".mp4"],
                       ".mp4" if "mp4" in mime else ".webm")
        if mp4:
            data, mime, name = mp4, "video/mp4", "round.mp4"
    media, photo = None, None
    text = caption if kind != "voice" else ""
    if str(chat).startswith("web:"):                    # чат сайта: файл храним у себя, сайт заберёт опросом
        import webchat
        fid = webchat.store(chat, data, mime, name)
        if mime.startswith("image/") and kind != "voice":
            photo = fid
        else:
            media = {"t": "voice" if kind == "voice" else "video" if kind == "round" else "doc", "id": fid, "name": name, "size": len(data), "mime": mime}
            if kind == "round":
                media["round"] = 1
        inbox.save_msg(d, cid, "manager", text, photo, media=media)
        return
    if wa.is_wa(chat) or ig.is_ig(chat):
        media, photo = (_send_file_wa if wa.is_wa(chat) else _send_file_ig)(chat, data, name, mime, kind, caption, dur)
        if kind == "round" and media:                   # кружков там нет — уходит обычным видео, в панели показываем кружком
            media["round"] = 1
        inbox.save_msg(d, cid, "manager", text, photo, media=media)
        return
    if kind == "voice":
        dur = int(float(dur or 0))
        if "mp4" in mime or "m4a" in mime or "aac" in mime:
            voice, vname, vmime = data, "voice.m4a", "audio/mp4"
        else:                                           # webm/ogg с Opus -> ogg для голосового Telegram
            ogg = _convert(data, ["-vn", "-c:a", "libopus", "-b:a", "32k", ".ogg"], ".webm")
            voice, vname, vmime = ogg or data, "voice.ogg" if ogg else name, "audio/ogg" if ogg else mime
        try:
            j = oh.tg("sendVoice", chat_id=chat, duration=dur, _files={"voice": (vname, voice, vmime)})
            media = {"t": "voice", "id": j["result"]["voice"]["file_id"], "dur": dur}
        except Exception:                               # не приняли как голосовое — отправим как файл
            j = oh.tg("sendDocument", chat_id=chat, _files={"document": (vname, voice, vmime)})
            media = {"t": "doc", "id": j["result"]["document"]["file_id"], "name": vname, "size": len(voice)}
    elif kind == "round" and mime == "video/mp4":
        dur = int(float(dur or 0))
        try:
            j = oh.tg("sendVideoNote", chat_id=chat, duration=dur, length=384, _files={"video_note": ("round.mp4", data, mime)})
            media = {"t": "video", "id": j["result"]["video_note"]["file_id"], "dur": dur, "round": 1}
        except Exception:                               # не приняли как кружок — обычное видео
            j = oh.tg("sendVideo", chat_id=chat, _files={"video": ("round.mp4", data, mime)})
            media = {"t": "video", "id": j["result"]["video"]["file_id"], "dur": dur, "round": 1}
    elif mime.startswith("image/") and len(data) <= 10 * 1024 * 1024 and mime != "image/gif":
        j = oh.tg("sendPhoto", chat_id=chat, caption=caption, _files={"photo": (name, data, mime)})
        photo = j["result"]["photo"][-1]["file_id"]
    elif mime.startswith("video/") and len(data) <= 20 * 1024 * 1024:
        j = oh.tg("sendVideo", chat_id=chat, caption=caption, _files={"video": (name, data, mime)})
        media = {"t": "video", "id": j["result"]["video"]["file_id"], "dur": j["result"]["video"].get("duration", 0)}
    else:
        j = oh.tg("sendDocument", chat_id=chat, caption=caption, _files={"document": (name, data, mime)})
        media = {"t": "doc", "id": j["result"]["document"]["file_id"], "name": name, "size": len(data), "mime": mime}
    inbox.save_msg(d, cid, "manager", text, photo, media=media)


@bp.post("/admin/api/inbox/conv/<int:cid>/send-location")
@need("inbox")
def inbox_send_location(cid):
    """Геопозиция менеджера: Telegram и WhatsApp — точкой на карте, Instagram и сайт — ссылкой на карту."""
    b = request.get_json(silent=True) or {}
    try:
        lat, lon = float(b.get("lat")), float(b.get("lon"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Нет координат"), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return jsonify(ok=False, error="Неверные координаты"), 400
    link = f"https://maps.google.com/?q={lat:.6f},{lon:.6f}"
    text = "📍 Геопозиция\n" + link
    with inbox.db() as d:
        c = d.run("SELECT chat_id FROM conv WHERE id=%s", (cid,), one=True)
        if not c:
            return jsonify(ok=False, error="Диалог не найден"), 404
        chat = c[0]
        try:
            if wa.is_wa(chat):
                wa.send_location(chat, lat, lon)
            elif inbox.channel(chat) == "tg":
                oh.tg("sendLocation", chat_id=chat, latitude=lat, longitude=lon)
            else:
                inbox.send_text(chat, text)
        except Exception as e:
            return jsonify(ok=False, error=str(e)[:300]), 502
        inbox.save_msg(d, cid, "manager", text)
        d.run("UPDATE conv SET status='manager' WHERE id=%s", (cid,))
    return jsonify(ok=True)


@bp.get("/admin/api/inbox/file/<path:file_id>")
def inbox_file(file_id):
    """Файл из Telegram для показа в панели (голосовые, видео, документы). ?fmt=mp3 — перекодировать для браузеров без Opus (iPhone)."""
    if not oh.ORDER_SECRET or not oh.hmac.compare_digest(request.args.get("t", ""), _sig("fl" + file_id)):
        return "", 403
    if file_id.startswith(("wa:", "ig:", "web:")):
        try:
            data, mime = _media_mod(file_id).download(file_id)
        except Exception as e:
            return str(e), 502
        fname = "file" + (mimetypes.guess_extension(mime.split(";")[0]) or "")
    else:
        info = oh.tg("getFile", file_id=file_id)["result"]
        r = oh.requests.get(f"https://api.telegram.org/file/bot{oh.BOT}/{info['file_path']}", timeout=60)
        data, fname = r.content, info["file_path"].rsplit("/", 1)[-1]
        mime = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        if fname.endswith((".oga", ".ogg")):
            mime = "audio/ogg"
    if request.args.get("fmt") == "mp3":
        out = _convert(data, ["-vn", "-c:a", "libmp3lame", "-b:a", "48k", ".mp3"], os.path.splitext(fname)[1] or ".ogg")
        if out:
            data, mime = out, "audio/mpeg"
    import io
    from flask import send_file
    mime, inline = oh.safe_mime(mime)                    # HTML / SVG из мессенджера — только скачиванием (аудит 07.12.2026)
    return send_file(io.BytesIO(data), mimetype=mime, conditional=True, max_age=86400,       # conditional — поддержка Range, без неё Safari не играет аудио
                     as_attachment=bool(request.args.get("dl")) or not inline, download_name=request.args.get("name") or fname)


def _media_mod(file_id):
    if file_id.startswith("web:"):
        import webchat
        return webchat
    return ig if file_id.startswith("ig:") else wa


@bp.get("/admin/api/inbox/photo/<path:file_id>")
def inbox_photo(file_id):
    t = request.args.get("t", "")
    if not oh.ORDER_SECRET or not oh.hmac.compare_digest(t, _sig("ph" + file_id)):
        return "", 403
    if file_id.startswith(("wa:", "ig:", "web:")):
        try:
            data, mime = _media_mod(file_id).download(file_id)
        except Exception as e:
            return str(e), 502
        m, inline = oh.safe_mime(mime)
        return oh.Response(data, mimetype=m if inline else "application/octet-stream",
                           headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
                                    **({} if inline else {"Content-Disposition": "attachment; filename=file"})})
    info = oh.tg("getFile", file_id=file_id)["result"]
    r = oh.requests.get(f"https://api.telegram.org/file/bot{oh.BOT}/{info['file_path']}", timeout=30)
    return oh.Response(r.content, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@bp.route("/admin/api/ai", methods=["GET", "PUT"])
@guard
def ai_settings():
    with inbox.db() as d:
        if request.method == "PUT":
            j = request.get_json(silent=True) or {}
            if "enabled" in j:
                inbox.set_setting(d, "ai_enabled", "1" if j["enabled"] else "0")
            for k, on in (j.get("channels") or {}).items():          # ИИ по каналам: wa / ig / tg / web
                if k in inbox.AI_CHANNELS:
                    inbox.set_setting(d, "ai_ch_" + k, "1" if on else "0")
            if "rules" in j:
                inbox.set_setting(d, "rules", str(j["rules"]).strip()[:6000] or inbox.DEFAULT_RULES)
            if "rulesRtl" in j:                                          # правила поддержки amura.kz (розница)
                inbox.set_setting(d, "rules_rtl", str(j["rulesRtl"]).strip()[:8000] or inbox.RETAIL_RULES)
            return jsonify(ok=True)
        kb = d.run("SELECT id, title, body FROM kb ORDER BY id", many=True)
        return jsonify(ok=True, enabled=inbox.get_setting(d, "ai_enabled", "1") == "1", key=bool(inbox.OPENAI_KEY), model=inbox.OPENAI_MODEL,
                       channels=inbox.ai_channels(d),
                       persistent=inbox.PG, rules=inbox.get_setting(d, "rules", inbox.DEFAULT_RULES),
                       rulesRtl=inbox.get_setting(d, "rules_rtl", inbox.RETAIL_RULES),
                       kb=[{"id": r[0], "title": r[1], "body": r[2]} for r in kb])


@bp.post("/admin/api/ai/kb")
@guard
def kb_save():
    j = request.get_json(silent=True) or {}
    title, body = str(j.get("title", "")).strip()[:120], str(j.get("body", "")).strip()[:4000]
    if not title or not body:
        return jsonify(ok=False, error="Заполните заголовок и текст"), 400
    with inbox.db() as d:
        if j.get("id"):
            d.run("UPDATE kb SET title=%s, body=%s, at=%s WHERE id=%s", (title, body, time.time(), int(j["id"])))
        else:
            d.run("INSERT INTO kb (title, body, at) VALUES (%s,%s,%s)", (title, body, time.time()))
    return jsonify(ok=True)


@bp.delete("/admin/api/ai/kb/<int:kid>")
@guard
def kb_delete(kid):
    with inbox.db() as d:
        d.run("DELETE FROM kb WHERE id=%s", (kid,))
    return jsonify(ok=True)


@bp.post("/admin/api/ai/test")
@guard
def ai_test():
    j = request.get_json(silent=True) or {}
    text = str(j.get("text", "")).strip()[:500]
    hist = [("client" if m.get("role") == "client" else "ai", str(m.get("text", ""))[:500])
            for m in (j.get("history") or [])[-12:] if isinstance(m, dict) and m.get("text")]
    image = str(j.get("image", ""))
    if not image.startswith("data:image/") or len(image) > 3_000_000:
        image = None
    if not text and not image:
        return jsonify(ok=False, error="Напишите вопрос"), 400
    if not inbox.OPENAI_KEY:
        return jsonify(ok=False, error="Ключ OPENAI_API_KEY не добавлен в Render"), 400
    with inbox.db() as d:
        reply, hand = inbox.ai_reply(d, hist, text, image, retail=bool(j.get("retail")))
        reply = inbox.clean_reply(reply)
    return jsonify(ok=True, reply=reply, handoff=hand)


# ---------- кто я и команда ----------
@bp.get("/admin/api/me")
def me():
    w = who()
    if not w:
        return jsonify(ok=False, error="Войдите заново"), 401
    return jsonify(ok=True, **w)


@bp.get("/admin/api/team")
@guard
def team_list():
    bot = oh.tg("getMe")["result"]["username"] if oh.BOT else ""
    return jsonify(ok=True, staff=team.staff(force=True), invites=team.invites(), perms=team.PERMS, bot=bot, persist=bool(inbox.PG))


@bp.post("/admin/api/team/invite")
@guard
def team_invite():
    d = request.get_json(silent=True) or {}
    code = team.create_invite(d.get("name"), d.get("perms") or [], d.get("notify", True))
    bot = oh.tg("getMe")["result"]["username"]
    return jsonify(ok=True, code=code, link=f"https://t.me/{bot}?start=stf_{code}")


@bp.route("/admin/api/team/<int:sid>", methods=["PATCH", "DELETE"])
@guard
def team_edit(sid):
    if request.method == "DELETE":
        team.remove(sid)
    else:
        team.update(sid, request.get_json(silent=True) or {})
    return jsonify(ok=True)


@bp.delete("/admin/api/team/invite/<code>")
@guard
def team_invite_del(code):
    team.remove_invite(code)
    return jsonify(ok=True)


# ---------- каналы: подключение WhatsApp без правки сервера ----------
def _mask(v):
    return ("•" * 8 + v[-4:]) if len(v) > 6 else ""


@bp.route("/admin/api/channels", methods=["GET", "PUT"])
@guard
def channels():
    if request.method == "PUT":
        b = request.get_json(silent=True) or {}
        with inbox.db() as d:
            for k in ("phone_id", "token", "secret", "app_id", "config_id", "config_coex"):
                v = str(b.get(k, "")).strip()
                if v and "•" not in v:                  # маска означает «не менять»
                    inbox.set_setting(d, "wa_" + k, v)
                elif k in b and not v:
                    inbox.set_setting(d, "wa_" + k, "")
            if "name" in b:                             # подпись основного номера в чатах
                inbox.set_setting(d, "wa_name", str(b.get("name", "")).strip()[:40])
            if isinstance(b.get("lines"), list):        # переименование / отключение дополнительных номеров
                keep = {str(x.get("phone_id")): str(x.get("name", "")).strip()[:40] for x in b["lines"] if isinstance(x, dict)}
                wa.save_lines(d, [dict(x, name=keep[x["phone_id"]]) for x in wa.extra_lines() if x["phone_id"] in keep])
        wa.reset_cache()                                # читаем только после записи (коммит при выходе из with)
    c = wa.cfg()
    base = (oh.PUBLIC_URL or request.url_root).rstrip("/")
    return jsonify(ok=True, tg={"ok": bool(oh.BOT and oh.OWNER)}, persist=bool(inbox.PG),
                   wa={"ok": wa.configured(), "phone_id": c["phone_id"], "token": _mask(c["token"]), "secret": _mask(c["secret"]),
                       "app_id": c["app_id"], "config_id": c["config_id"], "config_coex": c["config_coex"],
                       "ready": bool(c["app_id"] and c["config_id"] and c["secret"]), "readyCoex": bool(c["app_id"] and (c["config_coex"] or c["config_id"]) and c["secret"]),
                       "url": f"{base}/wa/{oh.HOOK_SECRET}", "verify": oh.HOOK_SECRET, "name": wa.primary_name(),
                       "lines": [{"phone_id": x["phone_id"], "name": x.get("name", ""), "phone": x.get("phone", "")} for x in wa.extra_lines()]},
                   ig=_ig_info(base))


def _ig_info(base):
    c = ig.cfg()
    own = bool(c["secret"]) and c["secret"] != wa.cfg().get("secret")          # пусто — используется App Secret от WhatsApp
    return {"ok": ig.configured(), "page_id": c["page_id"], "token": _mask(c["token"]), "secret": _mask(c["secret"]) if own else "",
            "shared_secret": bool(c["secret"]) and not own, "page": c.get("page_name", ""), "username": c.get("username", ""),
            "url": f"{base}/ig/{oh.HOOK_SECRET}", "verify": oh.HOOK_SECRET}


@bp.post("/admin/api/channels/ig")
@guard
def ig_connect():
    """Instagram: «Сохранить и проверить» — проверка токена страницы, подписка на сообщения, сохранение настроек."""
    b = request.get_json(silent=True) or {}
    base = (oh.PUBLIC_URL or request.url_root).rstrip("/")
    try:
        j = ig.connect(str(b.get("page_id", "")), str(b.get("token", "")), str(b.get("secret", "")), f"{base}/ig/{oh.HOOK_SECRET}", oh.HOOK_SECRET, base)
    except oh.requests.exceptions.RequestException:
        return jsonify(ok=False, error="Не удалось связаться с Meta. Повторите через минуту."), 502
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:800]), 400
    return jsonify(ok=True, **j)


@bp.post("/admin/api/channels/wa-test")
@guard
def wa_test():
    try:
        j = wa.check(str((request.get_json(silent=True) or {}).get("phone_id", "")))
        return jsonify(ok=True, name=j.get("verified_name", ""), phone=j.get("display_phone_number", ""), quality=j.get("quality_rating", ""))
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:300]), 400


@bp.post("/admin/api/channels/wa-connect")
@guard
def wa_connect():
    """Финал кнопки «Подключить WhatsApp»: страница прислала code из окна Facebook и id номера."""
    b = request.get_json(silent=True) or {}
    code, pid, wid = str(b.get("code", "")), str(b.get("phone_id", "") or ""), str(b.get("waba_id", ""))
    coex = bool(b.get("coex"))
    if not code:
        return jsonify(ok=False, error="Facebook не передал данные номера. Попробуйте ещё раз и дойдите до конца."), 400
    base = (oh.PUBLIC_URL or request.url_root).rstrip("/")
    try:
        page = str(b.get("redirect", "")).split("#")[0][:300]
        origin = request.url_root.rstrip("/")
        reds = []
        for ru in ("", None, page, origin, origin + "/", origin + "/admin", "https://www.facebook.com/connect/login_success.html"):      # None — параметр не передавать
            if ru not in reds and (ru is None or ru == "" or ru.startswith("http")):
                reds.append(ru)
        j = wa.connect(code, pid, wid, f"{base}/wa/{oh.HOOK_SECRET}", oh.HOOK_SECRET, coex, reds, add=bool(b.get("add")), name=str(b.get("name", "")))
    except oh.requests.exceptions.RequestException:
        return jsonify(ok=False, error="Не удалось связаться с Meta. Повторите через минуту."), 502
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:1200]), 400
    return jsonify(ok=True, name=j.get("verified_name", ""), phone=j.get("display_phone_number", ""))


@bp.post("/admin/api/channels/wa-token")
@guard
def wa_token():
    """Запасное подключение: токен системного пользователя (если окно Facebook не отдало код)."""
    b = request.get_json(silent=True) or {}
    tok_, pid, wid = str(b.get("token", "")).strip(), str(b.get("phone_id", "")).strip(), str(b.get("waba_id", "")).strip()
    if not tok_ or "•" in tok_:
        return jsonify(ok=False, error="Вставьте токен целиком"), 400
    base = (oh.PUBLIC_URL or request.url_root).rstrip("/")
    try:
        j = wa.connect_token(tok_, pid, f"{base}/wa/{oh.HOOK_SECRET}", oh.HOOK_SECRET, wid, add=bool(b.get("add")), name=str(b.get("name", "")))
    except oh.requests.exceptions.RequestException:
        return jsonify(ok=False, error="Не удалось связаться с Meta. Повторите через минуту."), 502
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:1200]), 400
    return jsonify(ok=True, name=j.get("verified_name", ""), phone=j.get("display_phone_number", ""))


# ---------- зеркало МойСклад (этап 1 миграции, только чтение; раздел панели #mirror — только владелец) ----------
import mirror  # noqa: E402


@bp.get("/admin/api/mirror")
@guard
def mirror_status():
    return jsonify(ok=True, **mirror.status())


@bp.post("/admin/api/mirror/flag")
@guard
def mirror_flag():
    on = bool((request.get_json(silent=True) or {}).get("on"))
    mirror.set_enabled(on)
    if on:
        mirror.tick_bg()
    return jsonify(ok=True, **mirror.status())


@bp.post("/admin/api/mirror/sync")
@guard
def mirror_sync():
    return jsonify(ok=True, started=mirror.tick_bg(), **mirror.status())


@bp.post("/admin/api/mirror/recon")
@guard
def mirror_recon():
    return jsonify(ok=True, started=mirror.recon_bg(), **mirror.status())


@bp.get("/admin/api/mirror/stock")
@guard
def mirror_stock():
    return jsonify(ok=True, items=mirror.stock_of(request.args.get("q", "")))


# ---------- модуль «Доставка»: подключение Яндекс / СДЭК, склад, цена для клиента (только владелец) ----------
import delivery  # noqa: E402


@bp.route("/admin/api/delivery", methods=["GET", "POST"])
@guard
def delivery_conf():
    if request.method == "POST":
        delivery.save(request.get_json(silent=True) or {})
    return jsonify(ok=True, **delivery.public_conf())


@bp.route("/admin/api/delivery/estimate", methods=["GET", "POST"])
@guard
def delivery_estimate_route():
    import delivery_estimate
    if request.method == "POST":
        delivery_estimate.run_bg()
    return jsonify(ok=True, **delivery_estimate.last())


@bp.post("/admin/api/delivery/test")
@guard
def delivery_test():
    svc = str((request.get_json(silent=True) or {}).get("svc", ""))
    try:
        msg = delivery.test(svc)
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:300]), 400
    return jsonify(ok=True, message=msg)


# ---------- модуль «Финансы» → «Счета»: куда поступают деньги (только владелец) ----------
import finance  # noqa: E402


def _fin_who():
    return (who() or {}).get("name", "") or "Владелец"


@bp.get("/admin/api/accounts")
@guard
def fin_state():
    return jsonify(ok=True, **finance.state())


@bp.post("/admin/api/accounts/save")
@guard
def fin_save():
    try:
        finance.save_account(request.get_json(silent=True) or {}, _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, **finance.state())


@bp.post("/admin/api/accounts/<int:aid>/delete")
@guard
def fin_delete(aid):
    try:
        finance.delete_account(aid, _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, **finance.state())


@bp.post("/admin/api/accounts/routes")
@guard
def fin_routes():
    finance.save_routes(request.get_json(silent=True) or {}, _fin_who())
    return jsonify(ok=True, **finance.state())


# ---------- отзывы о товарах (Товары → Отзывы) ----------
@bp.get("/admin/api/reviews")
@need("products")
def reviews_list():
    import reviews
    st = request.args.get("status", "new")
    st = st if st in ("new", "ok", "hidden") else "new"
    with reviews.db() as d:
        rows = d.run(f"SELECT {reviews.COLS} FROM review WHERE status=%s ORDER BY at DESC LIMIT 200", (st,), many=True)
        cnt = dict(d.run("SELECT status, COUNT(*) FROM review GROUP BY status", many=True))
    return jsonify(ok=True, items=[reviews._row(r, admin=True) for r in rows], counts={k: int(cnt.get(k, 0)) for k in ("new", "ok", "hidden")},
                   **reviews.conf())


@bp.post("/admin/api/reviews/settings")
@need("products")
def reviews_settings():
    import reviews
    j = request.get_json(silent=True) or {}
    with reviews.db() as d:
        for k in ("on", "premod"):
            if k in j:
                inbox.set_setting(d, "reviews_" + k, "1" if j[k] else "0")
    return jsonify(ok=True, **reviews.conf())


@bp.post("/admin/api/reviews/<int:rid>")
@need("products")
def reviews_update(rid):
    import reviews
    j = request.get_json(silent=True) or {}
    with reviews.db() as d:
        if j.get("status") in ("ok", "hidden", "new"):
            d.run("UPDATE review SET status=%s WHERE id=%s", (j["status"], rid))
        if "answer" in j:
            d.run("UPDATE review SET answer=%s WHERE id=%s", (str(j["answer"]).strip()[:1500], rid))
        if j.get("delete"):
            d.run("DELETE FROM review WHERE id=%s", (rid,))
    oh._cache.pop("rv_sum", None)
    return jsonify(ok=True)


# ---------- сайты: выключатели оптового и розничного (только владелец) ----------
@bp.route("/admin/api/sites", methods=["GET", "PUT"])
@guard
def sites_admin():
    if request.method == "PUT":
        b = request.get_json(silent=True) or {}
        if b.get("id") in oh.SITES and "on" in b:
            oh.set_site(b["id"], bool(b["on"]))
        if "scan" in b:
            oh.set_scan(bool(b["scan"]))
        if "rtlMax" in b:
            try:
                oh.set_rtl_max(float(b["rtlMax"] or 0))
            except (TypeError, ValueError):
                return jsonify(ok=False, error="Количество — число"), 400
        if "optMin" in b:
            try:
                oh.set_opt_min(float(b["optMin"] or 0))
            except (TypeError, ValueError):
                return jsonify(ok=False, error="Минимальная сумма — число"), 400
    return jsonify(ok=True, optMin=oh.opt_min(), rtlMax=oh.rtl_max(), scan=oh.scan_on(), sites=[{"id": k, "title": t, "on": oh.site_on(k)} for k, t in oh.SITES.items()])


# ---------- подключаемые модули (по умолчанию выключены; см. modules.py) ----------
import modules  # noqa: E402


@bp.get("/admin/api/modules/on")
def modules_on():
    if not who():
        return jsonify(ok=False, error="Войдите заново"), 401
    return jsonify(ok=True, on=modules.on_map())


@bp.route("/admin/api/modules", methods=["GET", "PUT"])
@guard
def modules_admin():
    if request.method == "PUT":
        b = request.get_json(silent=True) or {}
        try:
            modules.update(str(b.get("id", "")), on=(bool(b["on"]) if "on" in b else None), src=b.get("source"))
        except KeyError:
            return jsonify(ok=False, error="Нет такого модуля"), 404
    import freedom      # «Оплата картой»: видно ли серверу ключи Freedom Pay (сами ключи не показываем)
    keys = {"merchant": bool(freedom.merchant()), "secret": bool(freedom.secret()), "test": freedom.testing()}
    import apipay       # «Оплата Kaspi»: вписан ли ключ ApiPay (сам ключ не показываем)
    return jsonify(ok=True, modules=modules.listing(), cardpayKeys=keys, kaspipayKeys={"key": apipay.keys_set()})


@bp.get("/admin/api/finance")
@guard
def finance_money():
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    return jsonify(ok=True, source=modules.source("finance"), **mirror.finance_view())


import payments  # noqa: E402


def _pay_off(need_flag=True):
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    if need_flag and not payments.enabled():
        return jsonify(ok=False, error="Платежи из системы выключены"), 403
    return None


@bp.route("/admin/api/money/ops", methods=["GET", "POST"])
@guard
def money_ops():
    off = _pay_off(request.method == "POST")
    if off:
        return off
    if request.method == "POST":
        b = request.get_json(silent=True) or {}
        try:
            op = payments.create(str(b.get("dir", "")), str(b.get("agent", "")), b.get("sum"), str(b.get("account", "")),
                                 str(b.get("expense", "")), str(b.get("day", "")), str(b.get("descr", "")), _fin_who(),
                                 str(b.get("doc", "")))
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
        except Exception as e:
            return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:200]), 502
        return jsonify(ok=True, op=op)
    return jsonify(ok=True, enabled=payments.enabled(), ops=payments.recent())


import reports  # noqa: E402


def _days():
    try:
        return int(request.args.get("days", 30))
    except ValueError:
        return 30


@bp.get("/admin/api/reports/profit")
@guard
def report_profit():
    """Прибыль по товарам или клиентам за период — из нашей копии МойСклад, только чтение."""
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    return jsonify(ok=True, **reports.profit(_days(), "agent" if request.args.get("by") == "agent" else "product"))


@bp.get("/admin/api/reports/turnover")
@guard
def report_turnover():
    """Обороты товаров за период (приход, расход, остаток) — из нашей копии МойСклад, только чтение."""
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    return jsonify(ok=True, **reports.turnover(_days(), request.args.get("q", "")[:100]))


@bp.get("/admin/api/reports/shifts")
@guard
def report_shifts():
    """Кассовые смены за период и их чеки — из нашей копии МойСклад, только просмотр (без ОФД и без записи в МойСклад)."""
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    return jsonify(ok=True, **reports.shifts(_days()))


@bp.get("/admin/api/reports/shifts/<shift_id>")
@guard
def report_shift(shift_id):
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    s = reports.shift(shift_id)
    if not s:
        return jsonify(ok=False, error="Смена не найдена"), 404
    return jsonify(ok=True, shift=s)


import audit  # noqa: E402


@bp.get("/admin/api/audit")
@guard
def audit_view():
    """Контроль учёта: замечания по приёмкам, минусам, поставщикам и продажам без себестоимости — только чтение."""
    try:
        res = audit.check()
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:200]), 500
    return jsonify(ok=True, **res)


_report_files = {}      # короткая ссылка на Excel отчёта: токен → (время, параметры); живёт час


@bp.post("/admin/api/reports/export")
@guard
def report_export():
    """Отчёт в Excel: подписанная ссылка на файл (скачивается без входа, как PDF заказов), живёт час."""
    if not modules.enabled("finance"):
        return jsonify(ok=False, error="Модуль «Финансы» выключен"), 404
    b = request.get_json(silent=True) or {}
    kind = str(b.get("kind", "product"))
    kind = kind if kind in ("product", "agent", "turn") else "product"
    try:
        days = int(b.get("days", 30))
    except (TypeError, ValueError):
        days = 30
    now = time.time()
    for k in [k for k, v in _report_files.items() if now - v[0] > 3600]:
        _report_files.pop(k, None)
    tok = secrets.token_hex(12)
    _report_files[tok] = (now, (kind, days, str(b.get("q", ""))[:100]))
    return jsonify(ok=True, url=f"/admin/report-files/{tok}.xlsx?t={_sig('rx' + tok)}")


@bp.get("/admin/report-files/<tok>.xlsx")
def report_file(tok):
    if not hmac.compare_digest(_sig("rx" + tok), request.args.get("t", "")) or tok not in _report_files:
        return "Ссылка устарела — выгрузите отчёт заново", 404
    from flask import Response
    kind, days, q = _report_files[tok][1]
    body = sources.xlsx(days) if kind == "sources" else reports.xlsx(kind, days, q)
    return Response(body, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=AMURA-report.xlsx", "Cache-Control": "private, max-age=3600"})


# ---------- модуль «Источники»: откуда пришли покупатели (только владелец) ----------
import sources  # noqa: E402


def _src_off():
    return None if modules.enabled("sources") else (jsonify(ok=False, error="Модуль «Источники» выключен"), 404)


@bp.route("/admin/api/sources", methods=["GET", "POST"])
@guard
def sources_admin():
    """Список источников и отчёт за период; POST — добавить или изменить источник."""
    off = _src_off()
    if off:
        return off
    if request.method == "POST":
        b = request.get_json(silent=True) or {}
        if set(b) == {"promoRetail"}:                    # выключатель промокодов на розничном сайте
            sources.set_promo_retail(bool(b["promoRetail"]))
        else:
            try:
                sources.save(b)
            except ValueError as e:
                return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, sources=sources.all_sources(), report=sources.report(_days()), promoRetail=sources.promo_retail_on())


@bp.post("/admin/api/sources/export")
@guard
def sources_export():
    off = _src_off()
    if off:
        return off
    try:
        days = int((request.get_json(silent=True) or {}).get("days", 30))
    except (TypeError, ValueError):
        days = 30
    now = time.time()
    for k in [k for k, v in _report_files.items() if now - v[0] > 3600]:
        _report_files.pop(k, None)
    tok = secrets.token_hex(12)
    _report_files[tok] = (now, ("sources", days, ""))
    return jsonify(ok=True, url=f"/admin/report-files/{tok}.xlsx?t={_sig('rx' + tok)}")


# ---------- модуль «Пожелания клиентов» (раздел — владелец; «В пожелания» из чата — у кого есть «Сообщения») ----------
import wishes  # noqa: E402


def _wish_off():
    return None if modules.enabled("wishes") else (jsonify(ok=False, error="Модуль «Пожелания клиентов» выключен"), 404)


@bp.get("/admin/api/wishes")
@guard
def wishes_admin():
    return _wish_off() or jsonify(ok=True, **wishes.report(_days()))


@bp.post("/admin/api/wishes/<int:wid>")
@guard
def wish_mark(wid):
    off = _wish_off()
    if off:
        return off
    try:
        wishes.set_status(wid, str((request.get_json(silent=True) or {}).get("status", "")))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True)


@bp.post("/admin/api/wishes/from-msg")
@need("inbox")
def wish_from_msg():
    off = _wish_off()
    if off:
        return off
    try:
        wishes.from_message(int((request.get_json(silent=True) or {}).get("msg") or 0))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True)


_wish_files = {}


@bp.post("/admin/api/wishes/export")
@guard
def wish_export():
    off = _wish_off()
    if off:
        return off
    try:
        days = int((request.get_json(silent=True) or {}).get("days", 30))
    except (TypeError, ValueError):
        days = 30
    now = time.time()
    for k in [k for k, v in _wish_files.items() if now - v[0] > 3600]:
        _wish_files.pop(k, None)
    tok = secrets.token_hex(12)
    _wish_files[tok] = (now, days)
    return jsonify(ok=True, url=f"/admin/wish-files/{tok}.xlsx?t={_sig('wx' + tok)}")


@bp.get("/admin/wish-files/<tok>.xlsx")
def wish_file(tok):
    if not hmac.compare_digest(_sig("wx" + tok), request.args.get("t", "")) or tok not in _wish_files:
        return "Ссылка устарела — выгрузите заново", 404
    from flask import Response
    return Response(wishes.xlsx(_wish_files[tok][1]), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=AMURA-wishes.xlsx", "Cache-Control": "private, max-age=3600"})


@bp.post("/admin/api/money/transfer")
@guard
def money_transfer():
    """Перемещение денег между своими счётом и кассой — два документа в МойСклад (расход + приход)."""
    off = _pay_off()
    if off:
        return off
    b = request.get_json(silent=True) or {}
    try:
        ops = payments.transfer(str(b.get("from", "")), str(b.get("to", "")), b.get("sum"), str(b.get("day", "")), str(b.get("descr", "")), _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:200]), 502
    return jsonify(ok=True, ops=ops)


@bp.post("/admin/api/money/expense")
@guard
def money_expense():
    """«− Расход»: сумма, статья, откуда, дата, на что; контрагент необязателен (служебный «Прочие расходы»)."""
    off = _pay_off()
    if off:
        return off
    b = request.get_json(silent=True) or {}
    try:
        op = payments.expense(b.get("sum"), str(b.get("expense", "")), str(b.get("account", "")), str(b.get("day", "")),
                              str(b.get("descr", "")), _fin_who(), str(b.get("agent", "") or ""))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:200]), 502
    return jsonify(ok=True, op=op)


@bp.post("/admin/api/money/ops/flag")
@guard
def money_ops_flag():
    off = _pay_off(False)
    if off:
        return off
    payments.set_enabled(bool((request.get_json(silent=True) or {}).get("on")))
    return jsonify(ok=True, enabled=payments.enabled())


@bp.post("/admin/api/money/ops/<op_id>/retry")
@guard
def money_ops_retry(op_id):
    off = _pay_off()
    if off:
        return off
    op = payments.retry(op_id)
    return jsonify(ok=True, op=op) if op else (jsonify(ok=False, error="Операция не найдена"), 404)


@bp.get("/admin/api/money/meta")
@guard
def money_meta():
    off = _pay_off()
    if off:
        return off
    try:
        return jsonify(ok=True, **payments.meta(), **payments.recency())
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не ответил: " + str(e)[:200]), 502


@bp.get("/admin/api/money/agents")
@guard
def money_agents():
    off = _pay_off(False)
    if off:
        return off
    return jsonify(ok=True, agents=payments.agents(request.args.get("q", "")[:100]))


@bp.get("/admin/api/money/agents/<agent_id>")
@guard
def money_agent_card(agent_id):
    off = _pay_off(False)
    if off:
        return off
    c = payments.card(agent_id, request.args.get("q", ""), request.args.get("group", ""))
    return jsonify(ok=True, agent=c, enabled=payments.enabled()) if c else (jsonify(ok=False, error="Контрагент не найден"), 404)


@bp.get("/admin/api/money/debts")
@guard
def money_debts():
    off = _pay_off(False)
    if off:
        return off
    a = request.args
    try:
        off_n = max(0, int(a.get("offset", 0)))
    except ValueError:
        off_n = 0
    return jsonify(ok=True, **payments.debts("us" if a.get("side") == "us" else "we", a.get("q", "")[:100], 50, off_n))



@bp.get("/admin/api/warehouse")
@need("warehouse")
def warehouse_stock():
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    a = request.args
    try:
        off = max(0, int(a.get("offset") or 0))
    except ValueError:
        off = 0
    return jsonify(ok=True, source=modules.source("warehouse"),
                   **mirror.warehouse_view(a.get("q", "")[:100], a.get("store", "")[:64], a.get("mode", "all"), 50, off))


# ---------- Склад: приёмка и списание с двойной записью в МойСклад (флаг feat_wh_ops, см. whops.py) ----------
import whops  # noqa: E402


def _rate_arg(v):
    """Курс из формы: число > 0 или None (тогда — текущий курс валюты МойСклад)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 100000 else None


@bp.route("/admin/api/warehouse/ops", methods=["GET", "POST"])
@need("warehouse")
def warehouse_ops():
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    if request.method == "POST":
        if not whops.enabled():
            return jsonify(ok=False, error="Приёмка и списание из панели выключены"), 403
        b = request.get_json(silent=True) or {}
        try:
            kind = str(b.get("kind", ""))
            op = whops.create(kind, str(b.get("store", "")), b.get("lines") or [],
                              str(b.get("agent", "")), str(b.get("descr", "")), _fin_who(), str(b.get("store2", "")),
                              demand_id=str(b.get("order", "")) if kind == "supply" else "", cur=str(b.get("cur", ""))[:3],
                              rate=_rate_arg(b.get("rate")))
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
        return jsonify(ok=True, op=op)
    return jsonify(ok=True, enabled=whops.enabled(), ops=whops.recent(), inv=inventory.recent() if whops.enabled() else [],
                   currencies=mirror.currencies())


@bp.post("/admin/api/warehouse/ops/flag")
@guard
def warehouse_ops_flag():
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    whops.set_enabled(bool((request.get_json(silent=True) or {}).get("on")))
    return jsonify(ok=True, enabled=whops.enabled())


@bp.post("/admin/api/warehouse/ops/<op_id>/retry")
@need("warehouse")
def warehouse_ops_retry(op_id):
    if not whops.enabled():
        return jsonify(ok=False, error="Приёмка и списание из панели выключены"), 403
    op = whops.retry(op_id)
    if not op:
        return jsonify(ok=False, error="Операция не найдена"), 404
    return jsonify(ok=True, op=op)


import inventory  # noqa: E402


def _inv_off():
    if not whops.enabled():
        return jsonify(ok=False, error="Складские операции из системы выключены"), 403
    return None


@bp.route("/admin/api/warehouse/inventory", methods=["GET", "POST"])
@need("warehouse")
def warehouse_inventory():
    off = _inv_off()
    if off:
        return off
    if request.method == "POST":
        try:
            return jsonify(ok=True, inv=inventory.start(str((request.get_json(silent=True) or {}).get("store", "")), _fin_who()))
        except ValueError as e:
            return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, inv=inventory.recent())


@bp.route("/admin/api/warehouse/inventory/<inv_id>", methods=["GET", "PUT", "DELETE"])
@need("warehouse")
def warehouse_inventory_one(inv_id):
    off = _inv_off()
    if off:
        return off
    try:
        if request.method == "PUT":
            b = request.get_json(silent=True) or {}
            return jsonify(ok=True, inv=inventory.save(inv_id, b.get("lines") or [], str(b.get("descr", ""))))
        if request.method == "DELETE":
            inventory.delete(inv_id)
            return jsonify(ok=True)
    except LookupError as e:
        return jsonify(ok=False, error=str(e)), 404
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    o = inventory.get(inv_id)
    return jsonify(ok=True, inv=o) if o else (jsonify(ok=False, error="Инвентаризация не найдена"), 404)


@bp.post("/admin/api/warehouse/inventory/<inv_id>/conduct")
@need("warehouse")
def warehouse_inventory_conduct(inv_id):
    off = _inv_off()
    if off:
        return off
    try:
        return jsonify(ok=True, inv=inventory.conduct(inv_id, _fin_who()))
    except LookupError as e:
        return jsonify(ok=False, error=str(e)), 404
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400


@bp.get("/admin/api/returns/<demand_id>")
@guard
def return_lines(demand_id):
    """Возврат покупателя: позиции отгрузки — сколько отгружено, возвращено и можно вернуть."""
    if not whops.enabled():
        return jsonify(ok=False, error="Складские операции из системы выключены"), 403
    kind = "purchasereturn" if request.args.get("type") == "supply" else "salesreturn"
    dm = whops.demand_lines(demand_id, kind)
    return jsonify(ok=True, demand=dm) if dm else (jsonify(ok=False, error="Документ не найден"), 404)


@bp.post("/admin/api/returns")
@guard
def return_create():
    """Возврат по документу — покупателя (salesreturn по отгрузке) или поставщику (purchasereturn по приёмке, kind=purchasereturn).
    Только владелец: меняет и склад, и взаиморасчёты."""
    if not whops.enabled():
        return jsonify(ok=False, error="Складские операции из системы выключены"), 403
    b = request.get_json(silent=True) or {}
    try:
        op = whops.create_return(str(b.get("demand", "")), b.get("lines") or [], str(b.get("descr", "")), _fin_who(),
                                 "purchasereturn" if b.get("kind") == "purchasereturn" else "salesreturn")
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    if op and op["status"] == "sent":
        import payments
        payments._bg(payments.refresh, op["agent"])      # взаиморасчёты сразу из МойСклад
    return jsonify(ok=True, op=op)


import reorder  # noqa: E402


@bp.get("/admin/api/warehouse/reorder")
@need("warehouse")
def warehouse_reorder():
    """Что дозаказать: остаток меньше cover дней продаж (по зеркалу, только чтение)."""
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    a = request.args
    try:
        days, cover, target = int(a.get("days", 28)), int(a.get("cover", 14)), int(a.get("target", 30))
    except ValueError:
        days, cover, target = 28, 14, 30
    return jsonify(ok=True, **reorder.suggest(days, cover, target, a.get("q", "")[:100]))


import labels as plabels  # noqa: E402  (этикетки и ценники товаров; наклейки заказов — labels_pdf выше)

_plabel_jobs = {}        # короткая ссылка на PDF этикеток: токен → (время, параметры); живёт час


def _can_plabels():
    me = who()
    return bool(me and (me["role"] == "owner" or {"products", "warehouse"} & set(me["perms"])))


@bp.get("/admin/api/product-labels/meta")
def product_labels_meta():
    if not _can_plabels():
        return jsonify(ok=False, error="Нет доступа"), 401
    return jsonify(ok=True, priceTypes=plabels.price_types([i for i in request.args.get("ids", "").split(",") if i][:500]))


@bp.post("/admin/api/product-labels")
def product_labels_job():
    """Этикетки / ценники со штрихкодом: проверяем и отдаём подписанную ссылку на PDF (открывается без входа, живёт час)."""
    if not _can_plabels():
        return jsonify(ok=False, error="Нет доступа"), 401
    b = request.get_json(silent=True) or {}
    args = (b.get("items") or [])[:500], str(b.get("kind", "label")), str(b.get("size", "58x40")), str(b.get("priceType", ""))[:100]
    try:
        plabels.pdf(*args)                          # проверка сразу: ошибка — здесь, а не в просмотрщике
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    now = time.time()
    for k in [k for k, v in _plabel_jobs.items() if now - v[0] > 3600]:
        _plabel_jobs.pop(k, None)
    tok = secrets.token_hex(12)
    _plabel_jobs[tok] = (now, args)
    return jsonify(ok=True, url=f"/admin/product-labels/{tok}.pdf?t={_sig('lb' + tok)}")


@bp.get("/admin/product-labels/<tok>.pdf")
def product_labels_file(tok):
    if not hmac.compare_digest(_sig("lb" + tok), request.args.get("t", "")) or tok not in _plabel_jobs:
        return "Ссылка устарела — сформируйте этикетки заново", 404
    from flask import Response
    return Response(plabels.pdf(*_plabel_jobs[tok][1]), mimetype="application/pdf",
                    headers={"Content-Disposition": "inline; filename=AMURA-labels.pdf", "Cache-Control": "private, max-age=3600"})


@bp.get("/admin/api/warehouse/agents")
@need("warehouse")
def warehouse_agents():
    if not whops.enabled():
        return jsonify(ok=False, error="Приёмка и списание из панели выключены"), 403
    return jsonify(ok=True, agents=whops.agents(request.args.get("q", "")[:100]))


@bp.get("/admin/api/warehouse/docs")
@need("warehouse")
def warehouse_docs():
    """Документы склада из зеркала (только просмотр): приёмки, списания, оприходования, перемещения, инвентаризации."""
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    try:
        off = max(0, int(request.args.get("offset") or 0))
    except ValueError:
        off = 0
    t = request.args.get("type", "supply")
    if t not in mirror.STOCK_DOCS:
        return jsonify(ok=False, error="Неизвестный вид документа"), 400
    return jsonify(ok=True, **mirror.wh_docs(t, off))


@bp.post("/admin/api/warehouse/docs/<doc_id>/currency")
@guard
def warehouse_doc_currency(doc_id):
    """Сменить валюту приёмки / возврата поставщику в МойСклад (только владелец): {"cur": "USD"|"KZT", "rate": 472.9 (необязательно)}.
    Цифры цен не меняются — меняется валюта и курс документа."""
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    d = mirror.wh_doc(doc_id)
    if not d:
        return jsonify(ok=False, error="Документ не найден"), 404
    b = request.get_json(silent=True) or {}
    try:
        r = whops.set_currency(d["type"], doc_id, str(b.get("cur", ""))[:3], b.get("rate"), _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, error="МойСклад не принял: " + str(e)[:200]), 502
    return jsonify(ok=True, **r)


@bp.get("/admin/api/warehouse/docs/<doc_id>")
@need("warehouse")
def warehouse_doc(doc_id):
    if not modules.enabled("warehouse"):
        return jsonify(ok=False, error="Модуль «Склад» выключен"), 404
    d = mirror.wh_doc(doc_id)
    if not d:
        return jsonify(ok=False, error="Документ не найден"), 404
    return jsonify(ok=True, doc=d)


# ---------- карточки товаров: фото (в МойСклад, с очередью) и одно видео (у нас), см. cards.py ----------
import cards  # noqa: E402


def _cards_on():
    return None if modules.enabled("cards") else (jsonify(ok=False, error="Модуль «Карточки товаров» выключен"), 404)


def _photo_url(pid, iid, size):
    return f"/admin/api/cards/img/{pid}/{iid}/{size}?t={_sig('ci' + pid + iid + size)}"


@bp.get("/admin/api/cards/<pid>")
@need("products")
def card_get(pid):
    off = _cards_on()
    if off:
        return off
    c = cards.card(pid)
    if not c:
        return jsonify(ok=False, error="Товар не найден"), 404
    try:
        uoms = cards.uoms(c["uom"]) if c["kind"] == "product" else []
    except Exception:                    # МойСклад не ответил — карточка открывается, единицу просто не показываем
        uoms = []
    return jsonify(ok=True, card=c, uoms=uoms)


@bp.get("/admin/api/cards/<pid>/photos")
@need("products")
def card_photos(pid):
    off = _cards_on()
    if off:
        return off
    try:
        ph = cards.photos(pid)
    except Exception as e:
        return jsonify(ok=False, error=f"МойСклад не отдал фото: {str(e)[:120]}"), 502
    return jsonify(ok=True, photos=[{**x, "mini": _photo_url(pid, x["id"], "mini"), "full": _photo_url(pid, x["id"], "full")} for x in ph],
                   pending=cards.pending(pid), max=cards.MS_PHOTOS_MAX)


@bp.get("/admin/api/cards/img/<pid>/<iid>/<size>")
def card_img(pid, iid, size):
    """Фото товара из МойСклад для показа в системе (ссылка подписана — <img> не умеет передавать вход)."""
    if size not in ("mini", "full") or not oh.ORDER_SECRET or not oh.hmac.compare_digest(request.args.get("t", ""), _sig("ci" + pid + iid + size)):
        return "", 403
    try:
        r = cards.photo_bytes(pid, iid, size)
    except Exception as e:
        return str(e)[:200], 502
    if not r:
        return "", 404
    resp = oh.Response(r[1], mimetype=r[0])
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@bp.post("/admin/api/cards/<pid>/photos")
@need("products")
def card_photo_add(pid):
    off = _cards_on()
    if off:
        return off
    f = request.files.get("file")
    if not f:
        return jsonify(ok=False, error="Файл не выбран"), 400
    try:
        st = cards.add_photo(pid, f.read(cards.PHOTO_MAX + 1), f.mimetype, _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, photo=st)


@bp.post("/admin/api/cards/photo-q/<op>/retry")
@need("products")
def card_photo_retry(op):
    off = _cards_on()
    if off:
        return off
    st = cards.retry_photo(op)
    if not st:
        return jsonify(ok=False, error="Не найдено"), 404
    return jsonify(ok=True, photo=st)


@bp.delete("/admin/api/cards/<pid>/photos/<iid>")
@need("products")
def card_photo_del(pid, iid):
    off = _cards_on()
    if off:
        return off
    try:
        cards.delete_photo(pid, iid)
    except Exception as e:
        return jsonify(ok=False, error=str(e)[:200]), 502
    return jsonify(ok=True)


@bp.route("/admin/api/cards/<pid>/video", methods=["POST", "DELETE"])
@need("products")
def card_video(pid):
    off = _cards_on()
    if off:
        return off
    if request.method == "DELETE":
        cards.delete_video(pid)
        return jsonify(ok=True, video=None)
    f = request.files.get("file")
    if not f:
        return jsonify(ok=False, error="Файл не выбран"), 400
    if not (f.mimetype or "").startswith("video/"):
        return jsonify(ok=False, error="Нужен видеофайл"), 400
    try:
        v = cards.set_video(pid, f.stream, f.filename or "", _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, video=v)


@bp.get("/media/product/<pid>.mp4")
def card_video_file(pid):
    """Видео товара — открытая ссылка (товарный ролик, пригодится сайту), с перемоткой (Range)."""
    if not modules.enabled("cards"):
        return "", 404
    v = cards.video_path(pid)
    if not v:
        return "", 404
    from flask import send_file
    resp = send_file(v[1], mimetype=v[0], conditional=True, max_age=86400)     # с диска, частями (Range), без чтения целиком в память
    return oh.cors(resp)


@bp.post("/admin/api/cards/<pid>/edit")
@guard
def card_edit(pid):
    """Правка карточки (название, артикул, цены, закупка, штрихкоды) — только владелец; в МойСклад через очередь."""
    off = _cards_on()
    if off:
        return off
    try:
        r = cards.edit(pid, request.get_json(silent=True) or {}, _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, edit=r, card=cards.card(pid))


@bp.post("/admin/api/cards/edit-q/<op>/retry")
@guard
def card_edit_retry(op):
    off = _cards_on()
    if off:
        return off
    r = cards.retry_edit(op)
    if not r:
        return jsonify(ok=False, error="Не найдено"), 404
    return jsonify(ok=True, edit=r, card=cards.card(r["pid"]))


@bp.get("/admin/api/cards/new-meta")
@guard
def card_new_meta():
    off = _cards_on()
    if off:
        return off
    try:
        m = cards.new_meta()
    except Exception as e:
        return jsonify(ok=False, error=f"МойСклад не отдал папки и виды цен: {str(e)[:150]}"), 502
    return jsonify(ok=True, pending=cards.new_pending(), **m)


@bp.get("/admin/api/cards/uom-find")
@guard
def card_uom_find():
    """Массовая смена единицы измерения — поиск товаров и список единиц (только владелец)."""
    off = _cards_on()
    if off:
        return off
    try:
        r = cards.uom_find(request.args.get("q", "")[:100])
        return jsonify(ok=True, uoms=cards.uoms(), **r)
    except Exception as e:
        return jsonify(ok=False, error=f"МойСклад не отдал единицы измерения: {str(e)[:150]}"), 502


@bp.post("/admin/api/cards/uom-bulk")
@guard
def card_uom_bulk():
    """Одна единица измерения для нескольких товаров — только владелец; по каждому товару свой результат."""
    off = _cards_on()
    if off:
        return off
    b = request.get_json(silent=True) or {}
    try:
        return jsonify(ok=True, results=cards.bulk_uom(b.get("ids") or [], str(b.get("uom") or ""), _fin_who()))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, error=f"МойСклад не ответил: {str(e)[:150]}"), 502


@bp.post("/admin/api/cards/new")
@guard
def card_new():
    """Новый товар — только владелец; создаётся в МойСклад через очередь (externalCode, без дублей)."""
    off = _cards_on()
    if off:
        return off
    try:
        r = cards.create(request.get_json(silent=True) or {}, _fin_who())
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, error=f"МойСклад не ответил: {str(e)[:150]}"), 502
    return jsonify(ok=True, new=r)


@bp.post("/admin/api/cards/new-q/<op>/retry")
@guard
def card_new_retry(op):
    off = _cards_on()
    if off:
        return off
    r = cards.retry_new(op)
    if not r:
        return jsonify(ok=False, error="Не найдено"), 404
    return jsonify(ok=True, new=r)
