"""Товары соседних бутиков (02.12.2026): розница amura.kz за выключателем (по умолчанию ВЫКЛ), продавец скрыт; правила доставки
«под заказ»; сосед в Telegram — кнопки «Есть, готовлю» / «Нет в наличии» без данных покупателя; напоминание через 30 минут;
«Забрал у поставщика» → приёмка в МойСклад только по нажатию; срок годности из таблицы."""
import json
import os
import sys
import tempfile
import time
import unittest

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from flask import Flask  # noqa: E402

import admin  # noqa: E402
import checkout  # noqa: E402
import modules  # noqa: E402
import order_hook as oh  # noqa: E402
import sup_orders as so  # noqa: E402
import suppliers as sp  # noqa: E402

OUR = {"id": "p1", "name": "Anua тонер", "barcode": "8809640730000", "qty": 1, "rtl": 9990, "opt": 7000}
NO_RTL = {"id": "p2", "name": "COSRX эссенция", "barcode": "8809416470000", "qty": 0, "rtl": 0, "opt": 0}


class SupRetail(unittest.TestCase):
    def setUp(self):
        with sp.db() as d:
            for t in ("supplier", "sup_item", "sup_review"):
                d.run(f"DELETE FROM {t}")
            d.run("DELETE FROM setting WHERE key LIKE 'sup_%'")
        with so.db() as d:
            d.run("DELETE FROM sup_order")
        sp._offers["t"] = sp._aug_r["t"] = 0.0
        sp._aug_r["data"] = None
        modules.update("suppliers", on=True)
        self.addCleanup(lambda: modules.update("suppliers", on=False))
        self.tg, self.ms, self.log = [], [], []
        self.patch(oh, "tg", lambda method, **k: self.tg.append((method, k)) or {"ok": True, "result": {"username": "amura_bot"}})
        self.patch(oh, "BOT", "x")

        def ms(method, path, json=None, **k):
            self.ms.append((method, path, json, k.get("params")))
            if path == "/entity/counterparty" and method == "GET":
                return {"rows": []}
            if path == "/entity/counterparty":
                return {"id": "agent-sup"}
            if path == "/entity/supply":
                return {"id": "sup-doc", "name": "00412"}
            raise AssertionError((method, path))
        self.patch(oh, "ms", ms)
        self.patch(oh, "organization", lambda: "org-1")
        self.patch(oh, "store_id", lambda: "store-1")
        self.patch(admin, "_olog", lambda number, text, who=None: self.log.append((number, text)))
        self.patch(admin, "who", lambda: {"role": "owner", "perms": ["orders"], "name": "Руфина"})
        with sp.db() as d:
            self.sid = d.run("INSERT INTO supplier (name, contact, markup, discount, src, url, secret, price_type, active, created, address) "
                             "VALUES ('Бутик 2 этаж', '+7 701 000 00 00', 150, 0, 'file', '', '', '', 1, %s, 'ТЦ, 2 этаж, бутик 14')",
                             (time.time(),), ins=True)
        sp.store(self.sid, [{"barcode": OUR["barcode"], "name": "Anua", "stock": 3, "price": 5000, "expiry": "05.2027"},
                            {"barcode": NO_RTL["barcode"], "name": "COSRX", "stock": 2, "price": 4000}])
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        app.register_blueprint(sp.bp)
        self.c = app.test_client()

    def patch(self, obj, name, val):
        old = getattr(obj, name)
        setattr(obj, name, val)
        self.addCleanup(lambda: setattr(obj, name, old))

    def set(self, **b):
        r = self.c.put("/admin/api/suppliers/settings", json=b)
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()

    def test_retail_off_by_default_then_fields(self):
        self.assertFalse(sp.retail_on())
        data = {"items": [OUR], "outItems": [NO_RTL], "updated": "x"}
        v = sp.augment_retail(data)
        a = {i["id"]: i for i in v["items"]}
        self.assertEqual((a["p1"]["own"], a["p1"]["pq"], a["p1"]["qty"], a["p1"]["po"], a["p1"]["rtl"]), (1, 3, 4, False, 9990))
        self.assertNotIn("p2", a)                                   # нет нашей rtl и нет розничной наценки — не показываем
        self.assertTrue(v["supRetail"])
        self.assertEqual(v["poNote"], "под заказ, +1 день")
        pub = sp.public_retail(v["items"])
        self.assertNotIn("sup", json.dumps(pub))
        j = self.set(retail=True, rtlPct="40")
        self.assertTrue(j["retail"])
        self.assertEqual(j["rtlPct"], 40.0)
        sp._aug_r["data"] = None
        a = {i["id"]: i for i in sp.augment_retail(data)["items"]}
        f = sp.fees()
        self.assertEqual(a["p2"]["rtl"], so.retail_price(4000, 40, 0, f))     # 4000 × 1,4 ÷ (1 − 6,5 %) → 5990
        self.assertEqual(a["p2"]["rtl"], 5990)
        self.assertTrue(a["p2"]["po"])
        self.assertEqual(self.c.put("/admin/api/suppliers/settings", json={"rtlPct": "много"}).status_code, 400)

    def test_delivery_rules_for_po(self):
        po = [{"id": "p2", "qty": 1, "sup_qty": 1}]
        self.assertEqual(checkout._order_delivery({"address": "Абая 1"}, "express", "Алматы", 10000, False, po)[2], checkout.PO_EXPRESS)
        today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 5 * 3600))
        err = checkout._order_delivery({"address": "Абая 1", "slot": {"date": today, "from": "18:00"}}, "courier", "Алматы", 10000, False, po)[2]
        self.assertEqual(err, checkout.PO_SLOT)
        self.patch(checkout, "allowed", lambda city, pickup=False: ("courier", "cdek", "pickup", "express"))
        _, text, err = checkout._order_delivery({}, "pickup", "Алматы", 10000, False, po)
        self.assertEqual((text, err), ("Самовывоз — с завтра (товар под заказ)", None))
        self.patch(checkout, "_real", lambda *a, **k: 1500)
        _, text, err = checkout._order_delivery({"pvz": {"code": "ALM1", "address": "Абая 2"}}, "cdek", "Астана", 10000, False, po)
        self.assertIn("срок +1 день", text)
        _, text, err = checkout._order_delivery({"pvz": {"code": "ALM1", "address": "Абая 2"}}, "cdek", "Астана", 10000, False, [{"id": "p1", "qty": 1}])
        self.assertNotIn("под заказ", text)                         # без позиций соседа — как раньше

    def test_tg_bind_and_order_flow(self):
        link = self.c.post(f"/admin/api/suppliers/{self.sid}/tg").get_json()["link"]
        code = link.rsplit("sup_", 1)[1]
        self.assertTrue(link.startswith("https://t.me/amura_bot?start=sup_"))
        self.assertEqual(sp.bind_tg(code, 555), "Бутик 2 этаж")
        self.assertIsNone(sp.bind_tg(code, 777))                    # ссылка одноразовая
        lines = [{"id": "p1", "name": "Anua тонер", "qty": 2, "price": 9990, "sup": self.sid, "sup_qty": 1, "sup_cost": 5000,
                  "bar": OUR["barcode"], "sup_exp": "05.2027"}, {"id": "p9", "name": "Наш крем", "qty": 1, "price": 5000}]
        oid = so.create("2600", lines, "retail")[0]
        to_sup = [k for m, k in self.tg if m == "sendMessage" and k.get("chat_id") == "555"][0]
        self.assertIn("заказ № 2600", to_sup["text"])
        self.assertIn("Anua тонер × 1 шт, штрихкод 8809640730000, по 5 000 ₸", to_sup["text"])
        for secret in ("9990", "Айгерим", "+7", "Абая"):           # ни покупателя, ни нашей цены продажи
            self.assertNotIn(secret, to_sup["text"])
        self.assertEqual(to_sup["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"sup:{oid}:ok")
        owner = [k["text"] for m, k in self.tg if m == "sendMessage" and k.get("chat_id") == oh.OWNER][-1]
        self.assertIn("соседу отправлено в Telegram", owner)
        cq = lambda chat, ans: {"id": "q1", "data": f"sup:{oid}:{ans}", "message": {"chat": {"id": chat}, "message_id": 9, "text": "t"}}
        so.on_callback(cq(777, "ok"))                               # чужой чат — не принимаем
        self.assertEqual(so.get(oid)["status"], "new")
        so.on_callback(cq(555, "no"))
        self.assertEqual(so.get(oid)["status"], "none")
        self.assertIn("Ничего не отменено", [k["text"] for m, k in self.tg if m == "sendMessage" and k.get("chat_id") == oh.OWNER][-1])
        self.assertTrue(any("нет в наличии" in t for _, t in self.log))
        r = self.c.get("/admin/api/orders/2600/suppliers").get_json()["items"][0]
        self.assertEqual((r["supName"], r["statusName"], r["address"], r["lines"][0]["expiry"]), ("Бутик 2 этаж", "нет в наличии", "ТЦ, 2 этаж, бутик 14", "05.2027"))
        self.assertEqual(self.c.post(f"/admin/api/sup-orders/{oid}/state", json={"status": "ready"}).get_json()["item"]["status"], "ready")

    def test_remind_pickup_and_supply(self):
        lines = [{"id": "p1", "name": "Anua тонер", "qty": 2, "price": 9990, "sup": self.sid, "sup_qty": 2, "sup_cost": 5000, "bar": OUR["barcode"]}]
        oid = so.create("2601", lines, "opt")[0]
        self.assertIn("Telegram не подключён", [k["text"] for m, k in self.tg if k.get("chat_id") == oh.OWNER][-1])
        self.assertEqual(so.remind(), 0)
        with so.db() as d:
            d.run("UPDATE sup_order SET at=%s WHERE id=%s", (time.time() - 1900, oid))
        self.assertEqual(so.remind(), 1)
        self.assertIn("не ответил 30 минут", [k["text"] for m, k in self.tg if k.get("chat_id") == oh.OWNER][-1])
        self.assertEqual(so.remind(), 0)                            # один раз
        g = self.c.get("/admin/api/sup-orders/pickup").get_json()["groups"]
        self.assertEqual((g[0]["supName"], g[0]["address"], g[0]["sum"], g[0]["items"][0]["number"]), ("Бутик 2 этаж", "ТЦ, 2 этаж, бутик 14", 10000, "2601"))
        self.assertEqual([m for m in self.ms if m[0] == "POST"], [])  # без нажатия в МойСклад ничего
        r = self.c.post(f"/admin/api/sup-orders/{oid}/picked").get_json()
        self.assertEqual((r["item"]["status"], r["item"]["msSupply"]), ("picked", "00412"))
        sup = [m for m in self.ms if m[1] == "/entity/supply"][0][2]
        self.assertEqual(sup["agent"]["meta"]["href"].rsplit("/", 1)[1], "agent-sup")
        self.assertEqual(sup["positions"], [{"quantity": 2, "price": 500000, "assortment": oh.meta("product", "p1")}])
        self.c.post(f"/admin/api/sup-orders/{oid}/picked")
        self.assertEqual(len([m for m in self.ms if m[1] == "/entity/supply"]), 1)   # повторно не создаём
        self.assertEqual(self.c.get("/admin/api/sup-orders/pickup").get_json()["groups"], [])
        self.assertEqual(sp.get(self.sid)["ms_agent"], "agent-sup")

    def test_catalog_route_retail(self):
        data = {"items": [OUR], "outItems": [NO_RTL], "updated": "03.12.2026 22:00"}
        self.patch(oh, "live", lambda *a, **k: data)
        app = Flask(__name__)
        app.register_blueprint(oh.bp)
        c = app.test_client()
        off = c.get("/catalog?mode=retail").get_json()
        self.assertNotIn("supRetail", off)
        self.assertNotIn("pq", json.dumps(off))                     # выключено — ответ как раньше
        self.set(retail=True)
        on = c.get("/catalog?mode=retail").get_json()
        it = on["items"][0]
        self.assertEqual((on["supRetail"], on["poNote"]), (True, "под заказ, +1 день"))
        self.assertEqual((it["own"], it["pq"], it["qty"], it["po"], it["opt"]), (1, 3, 4, False, 9990))
        self.assertNotIn("sup", it)
        self.assertNotIn("cost", it)
        self.assertNotIn("Бутик", json.dumps(on, ensure_ascii=False))
        opt = c.get("/catalog").get_json()                          # опт — свой выключатель (выключен)
        self.assertNotIn("pq", json.dumps(opt))

    def test_expiry_column(self):
        rows = [["Штрихкод", "Название", "Остаток", "Цена", "Срок годности"], ["8809640730000", "Anua", "5", "4000", "05.2027"]]
        self.assertEqual(sp.parse_rows(rows)[0]["expiry"], "05.2027")
        self.assertEqual(sp.offers()[OUR["barcode"]]["expiry"], "05.2027")

    def test_ready_by(self):
        import datetime as dt
        at = lambda h, m: dt.datetime(2026, 12, 3, h, m, tzinfo=oh.ALMATY).timestamp()
        self.assertEqual(so.ready_by(at(12, 10)), ("14:30", ""))
        self.assertEqual(so.ready_by(at(18, 0)), ("11:00", "завтра"))
        self.assertEqual(so.ready_by(at(7, 0)), ("11:00", ""))


if __name__ == "__main__":
    unittest.main()
