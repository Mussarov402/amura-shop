"""Оплата Kaspi на розничном сайте через ApiPay.kz (независимый сервис поверх Kaspi Pay владельца, не официальная интеграция Kaspi).

Как работает: покупатель выбирает «Kaspi» и нажимает «Заказать и оплатить» — у нас сохраняется черновик (как у оплаты картой,
freedom.save_draft), в МойСклад пока ничего не пишем. Сервер сам считает сумму (товары + доставка, только целые тенге) и выставляет
счёт на номер телефона из заказа (POST /invoices, одной суммой amount, без корзины). Покупателю приходит push в приложении Kaspi,
счёт живёт 24 часа. Об оплате узнаём опросом GET /invoices/{id} (webhook пока не делаем): пока покупатель на экране — раз в 3–5 с,
дальше фоновая сверка раз в минуту всех неоплаченных; закрытые (отменён / истёк / ошибка) — ещё 24 часа, они могут стать оплаченными.
Оплачен — как у Freedom (freedom.after_paid): заказ из черновика в МойСклад сразу «Подтвержден», входящий платёж на счёт Kaspi
(«Счета» → способ «kaspi»), владельцу сообщение в Telegram. Счёт песочницы (is_sandbox) — тест: платёж в МойСклад не пишем.

Ключ — «Настройки → Ключи площадок» (в базе, зашифрован) или переменная сервера APIPAY_API_KEY (заголовок X-API-Key). Адрес — APIPAY_API (по умолчанию боевой).
Выключено по умолчанию: модуль «Оплата Kaspi» (kaspipay) в настройках; без ключа варианта «Kaspi» на сайте нет.
Справочник: https://apipay.kz/openapi.json (поля сверены 20.10.2026, версия 2.1.0)."""
import bg
import os
import re
import secrets
import threading
import time

import requests
from flask import Blueprint, jsonify, request

import freedom
import inbox
import modules
import order_hook as oh

bp = Blueprint("apipay", __name__)
bp.after_request(oh.cors)
API = os.environ.get("APIPAY_API", "https://api.apipay.kz/api/v1").rstrip("/")
ACTIVE = ("processing", "pending", "cancelling")        # счёт ещё может быть оплачен — опрашиваем
CLOSED = ("cancelled", "expired", "error")              # закрыт, но Kaspi может прислать «оплачен» — смотрим ещё сутки
WATCH_CLOSED = 86400
POLL_GAP = 3                                            # экран покупателя: не чаще раза в 3 с на счёт
TTL = 86400                                             # счёт по номеру живёт сутки
_ready = [False]
_lock = threading.Lock()
_seen = {}                                              # invoice_id → когда последний раз спрашивали ApiPay
RETRY_GAP = 600                                         # повтор «оплачен, но заказ / платёж не создан» — не чаще раза в 10 минут
_retry_at = [0.0]


def key():
    return os.environ.get("APIPAY_API_KEY", "").strip()


def keys_set():
    return bool(key())


RETIRED = False  # 05.11.2026 выключали; владелец 12.11.2026 вернул: на рознице Kaspi через ApiPay, пока Freedom ждёт документы


def available():
    """Вариант «Kaspi» на сайте: модуль включён владельцем и ключ вписан («Ключи площадок» или сервер)."""
    if RETIRED:
        return False
    try:
        return keys_set() and modules.enabled("kaspipay")
    except Exception:
        return False


def phone8(phone):
    """Номер из заказа → 8XXXXXXXXXX, как требует ApiPay. Не казахстанский мобильный (городской 71x/72x и т. п.) — пусто."""
    s = re.sub(r"\D", "", str(phone or ""))
    if len(s) == 11 and s[0] in "78":
        s = s[1:]
    return "8" + s if re.fullmatch(r"7[04-8]\d{8}", s) else ""


def shown(p8):
    return f"+7 {p8[1:4]} {p8[4:7]} {p8[7:9]} {p8[9:11]}" if len(p8) == 11 else p8


# ---------- запросы к ApiPay ----------
class ApiError(Exception):
    def __init__(self, code, error_code, message, meta=None):
        super().__init__(message)
        self.code, self.error_code, self.message, self.meta = code, error_code, message, meta or {}


def call(method, path, **kw):
    r = requests.request(method, API + path, headers={"X-API-Key": key(), "Accept": "application/json"}, timeout=20, **kw)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code >= 400:
        msg = j.get("message") or ""
        if j.get("errors"):
            msg += " " + "; ".join(f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in j["errors"].items())
        raise ApiError(r.status_code, str(j.get("error_code") or j.get("error") or ""), (msg.strip() or f"HTTP {r.status_code}")[:300],
                       j.get("meta") if isinstance(j.get("meta"), dict) else None)
    return j


# ---------- база ----------
COLS = "invoice_id, number, order_id, agent_id, amount, phone, status, created, paid_at, closed_at, ms_payment, ms_error, note, test"


def db():
    if not _ready[0]:
        with freedom.db():                                # таблица черновиков (card_draft) — для сверки и after_paid
            pass
    d = inbox.db()
    if not _ready[0]:
        pk = "SERIAL PRIMARY KEY" if inbox.PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        # status — как у ApiPay (processing / pending / paid / cancelled / expired / error …) + наши: mismatch (сумма не совпала), refund (возврат отмечен)
        d.run(f"CREATE TABLE IF NOT EXISTS kaspi_pay (id {pk}, invoice_id INTEGER UNIQUE, number TEXT, order_id TEXT DEFAULT '', agent_id TEXT DEFAULT '',"
              " amount DOUBLE PRECISION, phone TEXT, status TEXT, created DOUBLE PRECISION, paid_at DOUBLE PRECISION DEFAULT 0,"
              " closed_at DOUBLE PRECISION DEFAULT 0, ms_payment TEXT DEFAULT '', ms_error TEXT DEFAULT '', note TEXT DEFAULT '', test INTEGER DEFAULT 0)")
        d.run("CREATE INDEX IF NOT EXISTS kaspi_pay_number ON kaspi_pay (number)")
        # отказы ApiPay при выставлении (счёт не создан) — для отчёта «Счета Kaspi» и тревоги «счета не выставляются»
        d.run(f"CREATE TABLE IF NOT EXISTS kaspi_fail (id {pk}, at DOUBLE PRECISION, number TEXT, http INTEGER, code TEXT, message TEXT)")
        d.c.commit()
        _ready[0] = True
    return d


def _row(r):
    x = dict(zip(COLS.split(", "), r))
    return {"invoiceId": x["invoice_id"], "paymentId": str(x["invoice_id"]), "number": x["number"], "orderId": x["order_id"] or "",
            "agent": x["agent_id"] or "", "amount": round(x["amount"] or 0), "phone": x["phone"] or "", "status": x["status"],
            "created": x["created"], "paidAt": x["paid_at"] or 0, "closedAt": x["closed_at"] or 0, "msPayment": x["ms_payment"] or "",
            "msError": x["ms_error"] or "", "note": x["note"] or "", "test": bool(x["test"])}


def by_invoice(iid):
    with db() as d:
        r = d.run(f"SELECT {COLS} FROM kaspi_pay WHERE invoice_id=%s", (int(iid),), one=True)
    return _row(r) if r else None


def last_for(number):
    with db() as d:
        r = d.run(f"SELECT {COLS} FROM kaspi_pay WHERE number=%s ORDER BY created DESC LIMIT 1", (str(number),), one=True)
    return _row(r) if r else None


def for_order(number):
    """Счета Kaspi по заказу (новые сверху) — для окна заказа в системе AMURA."""
    with db() as d:
        rows = d.run(f"SELECT {COLS} FROM kaspi_pay WHERE number=%s ORDER BY created DESC", (str(number),), many=True) or []
    return [_row(r) for r in rows]


def _set(iid, **f):
    with db() as d:
        d.run(f"UPDATE kaspi_pay SET {', '.join(k + '=%s' for k in f)} WHERE invoice_id=%s", (*f.values(), int(iid)))


# ---------- выставление счёта ----------
def _draft(number):
    if not re.fullmatch(r"D\d+", str(number)):
        raise ValueError("Оплата Kaspi — только при оформлении заказа на сайте")
    dr = freedom.get_draft(int(number[1:]))
    if not dr:
        raise ValueError("Заказ не найден")
    return dr


def init(number):
    """Счёт по черновику «D<id>»: сумма — из черновика (браузеру не доверяем), номер — из заказа. Уже есть живой счёт — он и возвращается."""
    dr = _draft(number)
    if dr["status"] == "cancelled":
        raise ValueError("Заказ отменён — оформите его заново из корзины")
    if dr["status"] != "new":
        raise ValueError("Заказ уже оплачен")
    if time.time() - dr["created"] > freedom.DRAFT_TTL:
        raise ValueError("Время на оплату истекло — оформите заказ заново")
    amount = int(dr["total"])
    if amount < 1 or amount != dr["total"]:
        raise ValueError("Сумма заказа не определена")
    cancel_others(dr["cid"], dr["id"])     # в Kaspi у покупателя должен висеть один счёт — по этому заказу (тест 18.11: оплатили вчерашний)
    p8 = phone8((dr["data"].get("d") or {}).get("phone"))
    if not p8:
        raise ValueError("Счёт Kaspi выставляется на казахстанский мобильный номер — укажите его в заказе или оплатите картой")
    with _lock:
        cur = last_for(number)
        if cur and cur["status"] in ACTIVE:
            return cur
        if cur and cur["status"] == "paid":
            raise ValueError("Заказ уже оплачен")
        body = {"phone_number": p8, "amount": amount, "description": "Заказ AMURA Cosmetics на сайте amura.kz",
                "external_order_id": number, "internal_comment": f"Розница amura.kz, черновик {number}",
                # один ключ на черновик: ApiPay не даст второй живой счёт, а после отмены / истечения выставит новый
                "external_order_id_idempotency": f"amura-{number}-{int(dr['created'])}"}
        try:
            j = call("POST", "/invoices", json=body)
        except ApiError as e:
            print("ApiPay: счёт не выставлен:", e.code, e.error_code, e.message[:200], flush=True)
            failed(number, e)
            raise ValueError("Kaspi сейчас не принимает счёт, попробуйте позже или оплатите картой") from e
        iid = int(j["id"])
        with db() as d:
            d.run(f"INSERT INTO kaspi_pay ({COLS}) VALUES (%s, %s, '', %s, %s, %s, %s, %s, 0, 0, '', '', '', 0)",
                  (iid, number, dr["cid"] or "", amount, p8, str(j.get("status") or "processing"), time.time()))
    refresh(iid, force=True)
    return by_invoice(iid)


KNOWN = ("kaspi_session_expired", "kaspi_session_invalid", "tariff_inactive", "kyc_rejected", "kyc_daily_limit_reached")
# лимит тарифа (apipay.kz/openapi.json, RateLimitCap, 429 + Retry-After): tariff_limit_reached — оплаченный тариф
# (meta.mode: daily — суточный, monthly — бюджет 30-дневного блока), trial_daily_limit — пробный, outstanding_org_limit — много неоплаченных
LIMIT = ("tariff_limit_reached", "trial_daily_limit", "outstanding_org_limit")
OTHER_ALERT = 2                                         # прочие отказы: столько за час — тревога


def failed(number, e):
    """Отказ ApiPay при выставлении: в журнал отказов; лимит и известные — тревога сразу, прочие — со второго за час."""
    code = e.error_code or f"HTTP {e.code}"
    with db() as d:
        d.run("INSERT INTO kaspi_fail (at, number, http, code, message) VALUES (%s, %s, %s, %s, %s)",
              (time.time(), str(number), int(e.code or 0), code, e.message[:300]))
    if e.error_code in LIMIT:
        m = e.meta or {}
        what = ("тарифа на 30 дней" if m.get("mode") == "monthly" else "тарифа на сутки") if e.error_code == "tariff_limit_reached" else \
            "пробного тарифа на сутки" if e.error_code == "trial_daily_limit" else "неоплаченных счетов"
        oh.alert("kaspipay_limit", f"Kaspi-счета не выставляются: исчерпан лимит {what}" + (f" ({m['limit']} счетов)" if m.get("limit") else "")
                 + f" — ApiPay ответил «{e.error_code}». Покупатели сейчас могут оплатить только картой. Тариф — в кабинете ApiPay")
    elif e.error_code in KNOWN:
        oh.alert("kaspipay", f"оплата Kaspi на сайте не работает: ApiPay ответил «{e.error_code}» — {e.message[:200]}. Проверьте кабинет ApiPay")
    else:
        skip = KNOWN + LIMIT
        with db() as d:
            n = (d.run(f"SELECT COUNT(*) FROM kaspi_fail WHERE at >= %s AND code NOT IN ({', '.join(['%s'] * len(skip))})",
                       (time.time() - 3600, *skip), one=True) or [0])[0]
        if n >= OTHER_ALERT:
            oh.alert("kaspipay_fail", f"Kaspi-счета не выставляются: за час {n} отказов ApiPay, последний — «{code}»: {e.message[:200]}")


def cancel_active(number):
    """Покупатель ушёл платить картой — живой счёт Kaspi по этому черновику отменяем, чтобы не заплатить дважды."""
    p = last_for(number)
    if not p or p["status"] not in ("processing", "pending"):
        return
    try:
        call("POST", f"/invoices/{p['invoiceId']}/cancel")
        refresh(p["invoiceId"], force=True)
    except Exception as e:
        print("ApiPay: счёт не отменён:", str(e)[:200], flush=True)


def cancel_others(cid, keep):
    """Покупатель оформил новый заказ: его прежние неоплаченные черновики с живым счётом Kaspi отменяем (счёт — в ApiPay, черновик — «cancelled»).
    Иначе в приложении Kaspi висят два счёта, и можно оплатить старый — со старым способом доставки и суммой.
    Старый всё-таки успели оплатить — побеждает оплата (как в cancel)."""
    if not cid:
        return
    with freedom.db() as d:
        rows = d.run("SELECT id FROM card_draft WHERE cid=%s AND status='new' AND id<>%s AND created>%s",
                     (cid, int(keep), time.time() - 2 * freedom.DRAFT_TTL), many=True) or []
    for (did,) in rows:
        try:
            cancel(f"D{did}")
        except Exception as e:
            print("ApiPay: прежний заказ не отменён:", did, str(e)[:200], flush=True)


def cancel(number):
    """Покупатель нажал «Отменить заказ»: живой счёт Kaspi отменяем в ApiPay, черновик — «cancelled» (в МойСклад его и не было).
    Оплата успела пройти (сейчас или позже, пока сверка ещё смотрит счёт) — побеждает оплата: refresh создаст заказ как обычно.
    Возвращает (черновик, последний счёт) после отмены."""
    dr = _draft(number)
    did = dr["id"]
    p = last_for(number)
    if dr["status"] == "new" and p and p["status"] in ACTIVE:
        if keys_set():
            try:
                call("POST", f"/invoices/{p['invoiceId']}/cancel")
            except Exception as e:
                print("ApiPay: счёт не отменён:", str(e)[:200], flush=True)
            p = refresh(p["invoiceId"], force=True) or p
    with freedom._draft_lock:
        dr = freedom.get_draft(did)
        if dr["status"] == "new" and not (p and p["status"] in ("paid", "mismatch")):
            freedom._dset(did, status="cancelled")
            dr = freedom.get_draft(did)
    return dr, (last_for(number) if p else None)


# ---------- статус: опрос ApiPay ----------
def refresh(iid, force=False):
    """Спрашиваем ApiPay о счёте и записываем статус. Стал «оплачен» — проверяем сумму и запускаем after_paid (один раз)."""
    p = by_invoice(iid)
    if not p or p["status"] in ("paid", "mismatch", "refund"):
        return p
    now = time.time()
    if not force and now - _seen.get(iid, 0) < POLL_GAP:
        return p
    _seen[iid] = now
    try:
        j = call("GET", f"/invoices/{iid}")
    except Exception as e:
        print("ApiPay: статус счёта не получен:", iid, str(e)[:200], flush=True)
        return p
    st = str(j.get("status") or p["status"])
    test = 1 if j.get("is_sandbox") else 0
    run = False
    with _lock:
        p = by_invoice(iid)
        if p["status"] in ("paid", "mismatch", "refund"):
            return p
        if st == "paid":
            try:
                amount = float(j.get("amount") or 0)
            except (TypeError, ValueError):
                amount = 0
            if abs(amount - p["amount"]) > 0.5:
                _set(iid, status="mismatch", test=test, note=f"Сумма {amount:.0f} вместо {p['amount']}")
                oh.alert("kaspipay", f"оплата Kaspi по заказу {p['number']}: сумма {amount:.0f} ₸ вместо {p['amount']} ₸ — проверьте в кабинете ApiPay")
                return by_invoice(iid)
            _set(iid, status="paid", test=test, paid_at=now, note="")
            dr = freedom.get_draft(int(p["number"][1:])) if p["number"].startswith("D") else None
            if dr and dr["status"] in ("new", "cancelled"):      # оплата пришла в момент отмены — побеждает оплата: заказ создаём как обычно
                freedom._dset(dr["id"], status="paid")
                run = True
            elif dr:                                             # черновик уже оплачен картой — деньги пришли дважды
                _set(iid, note="Заказ уже был оплачен — верните деньги в Kaspi Pay")
                oh.alert("kaspipay", f"двойная оплата: счёт Kaspi № {iid} ({oh.fmt(p['amount'])} ₸) оплачен, а заказ уже оплачен раньше. "
                                     "Верните деньги покупателю в Kaspi Pay")
        else:
            note = str(j.get("error_message") or "")[:300] if st == "error" else p["note"]
            closed = p["closedAt"] or (now if st in CLOSED else 0)
            _set(iid, status=st, test=test, closed_at=closed, note=note)
    if run:
        oh.notify_bg(lambda: after_paid(iid))
    return by_invoice(iid)


# ---------- после оплаты: заказ, МойСклад, владелец ----------
def order_draft(iid):
    """Как freedom.order_draft: оплаченный черновик → заказ в МойСклад сразу «Подтвержден». Повтор не создаёт второй заказ."""
    p = by_invoice(iid)
    did = int(p["number"][1:])
    with freedom._draft_lock:
        dr = freedom.get_draft(did)
        if not dr:
            return False, "черновик не найден"
        if dr["status"] == "ordered":
            _set(iid, number=dr["number"], order_id=dr["order_id"])
            return True, ""
        data = dr["data"]
        md = oh.cached("ms_order_states", 3600, lambda: oh.ms("GET", "/entity/customerorder/metadata", timeout=15))
        st = next((x for x in md.get("states", []) if x.get("name") == freedom.PAID_STATE), None)
        note = f"Оплачено Kaspi (ApiPay), счёт №{iid}" + (" — ТЕСТ, песочница ApiPay, без денег" if p["test"] else "")
        try:
            res, code = oh.order_core(data["d"], f"draft-{did}", "", dr["cid"],
                                      paid={k: data[k] for k in ("lines", "dlv", "shipName", "total")} | {"note": note, "state": st and st["meta"]})
        except Exception as e:
            res, code = {"error": str(e)[:300]}, 500
        if code == 200:
            freedom._dset(did, status="ordered", number=str(res["number"]), order_id=res.get("orderId", ""), error="")
            _set(iid, number=str(res["number"]), order_id=res.get("orderId", ""))
            return True, ""
        why = res.get("error") or "ошибка"
        freedom._dset(did, status="failed", error=why[:300], tries=dr["tries"] + 1)
    if dr["tries"] == 0:
        oh.alert("kaspipay", f"оплата Kaspi получена ({oh.fmt(p['amount'])} ₸{', ТЕСТ' if p['test'] else ''}, счёт ApiPay № {iid}), "
                             f"но заказ не создан: {why}. Пробую ещё раз каждые 10 минут; возврат — в Kaspi Pay")
    return False, why


def post_ms(iid):
    """Входящий платёж к заказу в МойСклад на счёт Kaspi. externalCode — номер счёта ApiPay: повтор не создаст второй платёж."""
    p = by_invoice(iid)
    if not p or p["status"] != "paid" or p["msPayment"] or p["test"]:
        return p
    ext = f"apipay-{iid}"
    try:
        found = oh.ms("GET", "/entity/paymentin", params={"filter": f"externalCode={ext}", "limit": 1}, timeout=20).get("rows") or []
        row = found[0] if found else None
        if row is None:
            body = {"externalCode": ext, "organization": oh.meta("organization", oh.organization()), "agent": oh.meta("counterparty", p["agent"]),
                    "applicable": True, "sum": p["amount"] * 100,
                    "paymentPurpose": f"Оплачено Kaspi (ApiPay), счёт №{iid}, заказ №{p['number']}"[:255],
                    "description": f"Из системы AMURA: оплата Kaspi на сайте, счёт ApiPay №{iid}"}
            if p["orderId"]:
                body["operations"] = [{**oh.meta("customerorder", p["orderId"]), "linkedSum": p["amount"] * 100}]
            acc = freedom._ms_account("kaspi")
            if acc:
                body["organizationAccount"] = acc
            row = oh.ms("POST", "/entity/paymentin", json=body, timeout=30)
        _set(iid, ms_payment=row.get("name") or row.get("id") or "", ms_error="")
    except Exception as e:
        _set(iid, ms_error=str(e)[:300])
        print("ApiPay: платёж в МойСклад не записан:", str(e)[:200], flush=True)
    return by_invoice(iid)


def after_paid(iid):
    p = by_invoice(iid)
    if not p or p["status"] != "paid":
        return
    if p["number"].startswith("D"):
        ok, why = order_draft(iid)
        if not ok:
            return
        p = by_invoice(iid)
    if not p["test"]:                                                # тестовые (песочница) в МойСклад не пишем
        p = post_ms(iid) or p
    try:
        freedom.to_assembly(p, how="Kaspi", who="ApiPay", test_note=f"ТЕСТ: оплата Kaspi в песочнице ApiPay, без денег, счёт №{iid}")
    except Exception as e:
        print("ApiPay: статус заказа не сменён:", str(e)[:200], flush=True)
    text = (f"🟥 Оплачен заказ № {p['number']} через Kaspi, {oh.fmt(p['amount'])} ₸{' (ТЕСТ, песочница ApiPay)' if p['test'] else ''}\n"
            f"Счёт ApiPay № {iid}, номер {shown(p['phone'])}\nЗаказ передан в сборку."
            + (f"\n⚠️ В МойСклад платёж не записан: {p['msError']}" if p["msError"] else ""))
    try:
        oh.tg("sendMessage", chat_id=oh.OWNER, text=text)
    except Exception as e:
        print("ApiPay: уведомление владельцу не ушло:", str(e)[:200], flush=True)
    try:
        import push
        push.notify(f"🟥 Оплачен заказ № {p['number']}", f"{oh.fmt(p['amount'])} ₸ через Kaspi", "/admin#orders", perm="orders", tag=f"pay{p['number']}")
    except Exception as e:
        print("Push об оплате:", e, flush=True)


def mark_refund(iid, who=""):
    """Возврат — в Kaspi Pay / кабинете ApiPay вручную; здесь только отметка."""
    p = by_invoice(iid)
    if not p or p["status"] != "paid":
        raise ValueError("Оплата не найдена")
    _set(iid, status="refund", note=(f"Возврат отмечен: {who}" if who else "Возврат отмечен")[:300])
    return by_invoice(iid)


# ---------- адреса для сайта ----------
def _token():
    number, _, tok = str((request.get_json(silent=True) or {}).get("token") or "").partition("_")
    if not re.fullmatch(r"D\d{1,12}", number) or not secrets.compare_digest(tok, oh.sign(number)):
        return None
    return number


def _view(p, number):
    """Что видит покупатель: статус счёта, номер телефона; оплачен — номер заказа (появляется через секунды)."""
    out = {"ok": True, "status": p["status"] if p else "none", "phone": shown(p["phone"]) if p else "", "total": p["amount"] if p else 0}
    if p and p["status"] == "error":
        out["error"] = "Kaspi не принял счёт" + (f": {p['note']}" if p["note"] else "")
    dr = freedom.get_draft(int(number[1:]))
    if dr:
        out.update(draft=dr["status"], number=dr["number"], total=dr["total"])
    return out


@bp.route("/pay/kaspi/init", methods=["POST", "OPTIONS"])
def init_route():
    """Сайт: «Оплатить через Kaspi» — счёт на номер из заказа. Доступ — по подписи черновика (payToken из ответа на заказ)."""
    if request.method == "OPTIONS":
        return "", 204
    if not available():
        return jsonify(ok=False, error="Оплата Kaspi пока недоступна"), 404
    number = _token()
    if not number:
        return jsonify(ok=False, error="Заказ не найден"), 404
    if oh.too_many("kaspipay:" + number, limit=10, window=3600):
        return jsonify(ok=False, error="Слишком много попыток, подождите"), 429
    try:
        return jsonify(_view(init(number), number))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        print("ApiPay: ошибка выставления счёта:", str(e)[:200], flush=True)
        return jsonify(ok=False, error="Kaspi сейчас не принимает счёт, попробуйте позже или оплатите картой"), 502


@bp.route("/pay/kaspi/cancel", methods=["POST", "OPTIONS"])
def cancel_route():
    """Сайт: «Отменить заказ» на экране счёта Kaspi и в «Моих заказах». Товары черновика — обратно в корзину (lines)."""
    if request.method == "OPTIONS":
        return "", 204
    number = _token()
    if not number:
        return jsonify(ok=False, error="Заказ не найден"), 404
    try:
        dr, p = cancel(number)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    out = _view(p, number)
    out["lines"] = [{"id": l["id"], "qty": l["qty"]} for l in (dr["data"].get("lines") or [])]
    return jsonify(out)


@bp.route("/pay/kaspi/status", methods=["POST", "OPTIONS"])
def status_route():
    """Экран «Счёт отправлен в Kaspi»: сайт спрашивает раз в 3–5 с, сервер — ApiPay не чаще раза в 3 с на счёт."""
    if request.method == "OPTIONS":
        return "", 204
    number = _token()
    if not number:
        return jsonify(ok=False, error="Заказ не найден"), 404
    p = last_for(number)
    if p and keys_set():
        p = refresh(p["invoiceId"]) or p
    return jsonify(_view(p, number))


# ---------- отчёт «Счета Kaspi» (только чтение, владелец) ----------
LIMIT_KEY = "kaspipay_daily_limit"                     # лимит счетов в день по тарифу — число в настройке, по умолчанию 30 (тариф «Старт»)
DEFAULT_LIMIT = 30
_tariff = {"at": 0.0, "v": None}


def day_limit():
    with inbox.db() as d:
        v = inbox.get_setting(d, LIMIT_KEY, "")
    try:
        return max(1, int(v)) if str(v).strip() else DEFAULT_LIMIT
    except ValueError:
        return DEFAULT_LIMIT


def set_day_limit(n):
    n = int(n)
    if not 1 <= n <= 100000:
        raise ValueError("Лимит — число счетов в день, от 1")
    with inbox.db() as d:
        inbox.set_setting(d, LIMIT_KEY, str(n))
    return n


def tariff():
    """Тариф и расход лимита из ApiPay (GET /tariff, daily_usage — то же, что в кабинете); раз в 5 минут, без ключа или с ошибкой — None."""
    if not keys_set():
        return None
    if time.time() - _tariff["at"] < 300:
        return _tariff["v"]
    v = None
    try:
        j = call("GET", "/tariff")
        u = j.get("daily_usage") or {}
        v = {"tier": j.get("tier_label") or j.get("tier") or "", "status": j.get("status") or "", "limit": j.get("daily_limit"),
             "today": u.get("count"), "todayLimit": u.get("limit"), "light": u.get("status") or "", "mode": u.get("mode") or "daily",
             "periodUsed": u.get("period_used"), "periodLimit": u.get("period_limit"), "stopped": bool(u.get("hard_limited")),
             "expires": j.get("expires_at") or ""}
    except Exception as e:
        print("ApiPay: тариф не получен:", str(e)[:150], flush=True)
    _tariff.update(at=time.time(), v=v)
    return v


def report(days=21, now=None):
    """По дням (Алматы): выставлено / оплачено / отменено / истекло / ошибка / ждёт, повторные на один заказ, отказы ApiPay (счёт не создан);
    итог за месяц против лимита тарифа. Тестовые счета (песочница) не считаем."""
    from datetime import datetime, timedelta, timezone
    tz = timezone(timedelta(hours=5))
    now = now or time.time()
    days = max(1, min(int(days), 92))
    today = datetime.fromtimestamp(now, tz).date()
    first = min(today - timedelta(days=days - 1), today.replace(day=1))
    since = datetime(first.year, first.month, first.day, tzinfo=tz).timestamp()
    with db() as d:
        rows = d.run("SELECT number, status, created FROM kaspi_pay WHERE created >= %s AND test=0 ORDER BY created",
                     (since - 3 * 86400,), many=True) or []
        fails = d.run("SELECT at, code FROM kaspi_fail WHERE at >= %s", (since,), many=True) or []
    by = {}

    def day(t):
        k = datetime.fromtimestamp(t, tz).date().isoformat()
        return by.setdefault(k, {"day": k, "issued": 0, "paid": 0, "cancelled": 0, "expired": 0, "error": 0, "waiting": 0,
                                 "repeat": 0, "orders": 0, "refused": 0, "limitHit": 0})
    seen = set()
    for number, status, created in rows:
        again = number in seen
        seen.add(number)
        if created < since:
            continue
        x = day(created)
        x["issued"] += 1
        x["repeat"] += again
        x["orders"] += not again
        k = ("paid" if status in ("paid", "refund", "mismatch") else status if status in ("cancelled", "expired", "error")
             else "waiting")
        x[k] += 1
    for at, code in fails:
        x = day(at)
        x["refused"] += 1
        x["limitHit"] += code in LIMIT
    limit = day_limit()
    out = []
    for i in range((today - first).days + 1):
        k = (first + timedelta(days=i)).isoformat()
        x = by.get(k) or day(datetime.fromisoformat(k).replace(tzinfo=tz).timestamp() + 3600)
        x["over"] = x["issued"] >= limit
        out.append(x)
    win = [x for x in out if x["day"] >= (today - timedelta(days=days - 1)).isoformat()]
    mon = [x for x in out if x["day"] >= today.replace(day=1).isoformat()]

    def tot(xs):
        t = {k: sum(x[k] for x in xs) for k in ("issued", "paid", "cancelled", "expired", "error", "waiting", "repeat", "orders", "refused", "limitHit")}
        t["days"] = len(xs)
        t["avg"] = round(t["issued"] / len(xs), 1) if xs else 0
        t["max"] = max((x["issued"] for x in xs), default=0)
        t["maxDay"] = next((x["day"] for x in xs if xs and x["issued"] == t["max"] and t["max"]), "")
        t["repeatPct"] = round(100 * t["repeat"] / t["issued"]) if t["issued"] else 0
        t["paidPct"] = round(100 * t["paid"] / t["issued"]) if t["issued"] else 0
        t["capacity"] = limit * len(xs)
        t["usePct"] = round(100 * t["issued"] / t["capacity"]) if xs else 0
        t["daysAtLimit"] = sum(x["over"] for x in xs)
        return t
    return {"limit": limit, "days": list(reversed(win)), "window": tot(win),
            "month": dict(tot(mon), title=today.strftime("%m.%Y")), "tariff": tariff()}


# ---------- фоновая сверка ----------
def sweep():
    """Все неоплаченные счета за 2 суток + закрытые за последние 24 ч (могут стать оплаченными); оплаченные без заказа / без МойСклад — ещё раз."""
    now = time.time()
    try:                                               # «Вернуть через Kaspi» (client_cancel.py): итог возврата — опросом, вебхуков нет
        import client_cancel
        client_cancel.poll_pending()
    except Exception as e:
        print("ApiPay: сверка возвратов:", str(e)[:200], flush=True)
    with db() as d:
        rows = d.run("SELECT invoice_id FROM kaspi_pay WHERE created>%s AND (status IN ('processing', 'pending', 'cancelling') "
                     "OR (status IN ('cancelled', 'expired', 'error') AND closed_at>%s))", (now - 2 * TTL, now - WATCH_CLOSED), many=True) or []
        # заказ не создался (failed) или создание прервалось перезапуском сервера (paid дольше 2 минут)
        again = d.run("SELECT p.invoice_id FROM kaspi_pay p JOIN card_draft c ON p.number='D' || c.id WHERE p.status='paid' "
                      "AND (c.status='failed' OR (c.status='paid' AND p.paid_at<%s)) AND c.created>%s", (now - 120, now - 3 * 86400), many=True) or []
        nopay = d.run("SELECT invoice_id FROM kaspi_pay WHERE status='paid' AND ms_payment='' AND test=0 AND number NOT LIKE 'D%%' AND paid_at>%s",
                      (now - 7 * 86400,), many=True) or []
    for (iid,) in rows:
        refresh(iid, force=True)
    if now - _retry_at[0] < RETRY_GAP:                 # счета опрашиваем раз в минуту, а заказ в МойСклад повторяем раз в 10 минут
        return
    _retry_at[0] = now
    for (iid,) in again + nopay:
        try:
            after_paid(iid) if (iid,) in again else post_ms(iid)
        except Exception as e:
            print("ApiPay: повтор после оплаты:", str(e)[:200], flush=True)


def _loop():
    while True:
        time.sleep(60)
        try:
            if keys_set():
                sweep()
        except Exception as e:
            print("ApiPay: фоновая сверка:", str(e)[:200], flush=True)


def start():
    bg.start(_loop)
