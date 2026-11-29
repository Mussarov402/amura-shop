"""Товар без остатка: в системе AMURA находится и добавляется в заказ (резерв — не больше остатка), сайт по-прежнему не продаёт его."""
import json
import os
import sys
import tempfile
import time
import unittest

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.makedirs(os.path.join(ROOT, "fonts"), exist_ok=True)
for _f in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
    if not os.path.exists(os.path.join(ROOT, "fonts", _f)):
        import shutil
        shutil.copy(os.path.join(ROOT, _f), os.path.join(ROOT, "fonts", _f))

from flask import Flask  # noqa: E402
import admin  # noqa: E402
import order_hook as oh  # noqa: E402

IN = {"id": "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12, "name": "Крем", "brand": "Anua", "code": "001", "qty": 3, "opt": 5000, "mid": 0, "box": 0, "boxQty": 0, "rtl": 6690}
OUT = {"id": "b" * 8 + "-bbbb-bbbb-bbbb-" + "b" * 12, "name": "Тонер Anua", "brand": "Anua", "code": "002", "qty": 0, "opt": 4000, "mid": 0, "box": 0, "boxQty": 0, "rtl": 5000}


class ZeroStock(unittest.TestCase):
    def setUp(self):
        self.posted = []
        data = {"updated": "x", "items": [dict(IN)], "hiddenItems": [], "outItems": [dict(OUT)]}
        old = oh._cache.get("live")
        oh._cache["live"] = (time.time() + 1e6, data)
        self.addCleanup(lambda: oh._cache.__setitem__("live", old) if old else oh._cache.pop("live", None))
        for name, val in {"too_many": lambda *a, **k: False, "find_or_create_agent": lambda *a: "agent-1", "organization": lambda: "org-1",
                          "store_id": lambda: "store-1", "fee_service_id": lambda: "fee-1", "notify_bg": lambda fn: None, "is_wholesale": lambda cid: True,
                          "opt_min": lambda: 0,
                          "live": lambda max_age=None: data, "catalog": lambda: {i["id"]: i for i in data["items"]},
                          "_post_order": lambda body: self.posted.append(body) or {"name": "1700", "id": "o1"}}.items():
            if hasattr(oh, name):
                self.patch(oh, name, val)

    def patch(self, obj, name, val):
        old = getattr(obj, name)
        setattr(obj, name, val)
        self.addCleanup(lambda: setattr(obj, name, old))

    def order(self, panel, items):
        d = {"name": "К", "phone": "+77010000000", "city": "Алматы", "shipping": "pickup", "items": items}
        return oh.order_core(d, "k%d%s" % (len(self.posted), panel), "1.1.1.1", None, panel=panel)

    def test_panel_adds_out_of_stock_without_reserve(self):
        res, st = self.order(True, [{"id": IN["id"], "qty": 5}, {"id": OUT["id"], "qty": 2}])
        self.assertEqual(st, 200)
        pos = {p["assortment"]["meta"]["href"].rsplit("/", 1)[1]: p for p in self.posted[-1]["positions"] if "product/" in p["assortment"]["meta"]["href"]}
        self.assertEqual((pos[IN["id"]]["quantity"], pos[IN["id"]]["reserve"]), (5, 3))      # больше остатка — резерв на остаток
        self.assertEqual((pos[OUT["id"]]["quantity"], pos[OUT["id"]]["reserve"]), (2, 0))    # нет в наличии — без резерва

    def test_site_still_skips_out_of_stock(self):
        res, st = self.order(False, [{"id": IN["id"], "qty": 5}, {"id": OUT["id"], "qty": 2}])
        self.assertEqual(st, 200)
        prods = [p for p in self.posted[-1]["positions"] if "product/" in p["assortment"]["meta"]["href"]]
        self.assertEqual([(p["quantity"], p["reserve"]) for p in prods], [(3, 3)])           # сайт: только наличие, как раньше
        self.assertNotIn(OUT["id"], json.dumps(oh.view_items(oh._cache["live"][1]["items"], True)))

    def test_search_finds_out_of_stock(self):
        self.patch(oh, "panel_search", lambda q, limit=30: [])
        self.patch(admin, "who", lambda: {"role": "owner", "perms": [], "name": "В"})
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        r = json.loads(app.test_client().get("/admin/api/orders-search?q=anua").data)
        self.assertEqual({i["name"]: i["qty"] for i in r["items"]}, {"Крем": 3, "Тонер Anua": 0})

    def test_search_all_ms_goods_negative_and_order(self):
        """Поиск по ВСЕМ товарам МойСклад (минус и давно без остатка), сначала в наличии; такой товар добавляется в заказ
        из системы без резерва; сайт его не видит."""
        NEG = "c" * 8 + "-cccc-cccc-cccc-" + "c" * 12
        row = {"id": NEG, "meta": {"type": "product"}, "name": "Сыворотка Anua (минус)", "code": "003", "article": "A3",
               "quantity": -2, "stock": -2, "salePrices": [{"value": 700000, "priceType": {"name": oh.PRICE_OPT}}]}
        calls = []

        def ms(method, path, params=None, **kw):
            calls.append((method, path, params))
            assert method == "GET"
            if path == "/entity/assortment":
                self.assertIn("archived=false", params["filter"])                 # архивные — нет
                return {"rows": [row, {**row, "id": IN["id"], "name": "Крем", "quantity": 3}]}
            raise AssertionError(path)
        self.patch(oh, "ms", ms)
        self.patch(oh, "_cur_safe", lambda: {})
        oh._panel_extra.clear()
        self.addCleanup(oh._panel_extra.clear)
        self.patch(admin, "who", lambda: {"role": "owner", "perms": [], "name": "В"})
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        r = json.loads(app.test_client().get("/admin/api/orders-search?q=anua").data)
        self.assertEqual([(i["name"], i["qty"]) for i in r["items"]], [("Крем", 3), ("Тонер Anua", 0), ("Сыворотка Anua (минус)", -2)])
        self.assertEqual(r["items"][2]["price"], 7000)
        self.assertEqual(r["items"][2]["code"], "003")
        res, st = self.order(True, [{"id": NEG, "qty": 4}])
        self.assertEqual(st, 200)
        p = [p for p in self.posted[-1]["positions"] if NEG in p["assortment"]["meta"]["href"]][0]
        self.assertEqual((p["quantity"], p["reserve"]), (4, 0))                   # минус — без резерва, заказ не падает
        res, st = self.order(False, [{"id": NEG, "qty": 1}])                     # сайт такой товар не продаёт
        self.assertFalse([p for p in (self.posted[-1]["positions"] if st == 200 else []) if NEG in p["assortment"]["meta"]["href"]])

    def test_panel_item_fetched_from_ms_when_not_cached(self):
        NEW = "d" * 8 + "-dddd-dddd-dddd-" + "d" * 12

        def ms(method, path, params=None, **kw):
            if path == f"/entity/product/{NEW}":
                return {"id": NEW, "name": "Давно нет", "code": "009", "salePrices": [{"value": 300000, "priceType": {"name": oh.PRICE_OPT}}]}
            if path == "/report/stock/all/current":
                return [{"assortmentId": NEW, "freeStock": 0}]
            raise AssertionError(path)
        self.patch(oh, "ms", ms)
        self.patch(oh, "_cur_safe", lambda: {})
        oh._panel_extra.clear()
        self.addCleanup(oh._panel_extra.clear)
        res, st = self.order(True, [{"id": NEW, "qty": 1}])
        self.assertEqual(st, 200)
        p = [p for p in self.posted[-1]["positions"] if NEW in p["assortment"]["meta"]["href"]][0]
        self.assertEqual((p["quantity"], p["reserve"], p["price"]), (1, 0, 300000))

    def test_search_only_matching_like_moysklad(self):
        """Только совпавшие с запросом (все слова, части слов, код, артикул, штрихкод); МС отдаёт лишнее — отсекаем.
        Порядок: в наличии → 0 → минус."""
        def it(i, name, code, qty, art="", bc=""):
            return {"id": f"{i:08x}-0000-0000-0000-000000000000", "name": name, "brand": "", "code": code, "article": art,
                    "barcode": bc, "qty": qty, "opt": 1000, "mid": 0, "box": 0, "boxQty": 0, "rtl": 1500}
        site = [it(1, "Pom7 Smart Hybrid BB Cream 21 Mini 10ml", "01421", 4), it(2, "Pom7 Smart Hybrid Foundation 21", "01370", 9),
                it(3, "Celimax Dual Barrier Creamy Toner", "00148", 2, bc="8809690000001"),
                it(4, "Anua Heartleaf 77% Soothing Toner 250ml", "00151", 7), it(5, "Round Lab Baby Mild Lotion", "01212", 3)]
        ms_rows = [it(6, "Pom7 Smart Hybrid BB Cream 23", "01422", -1), it(7, "Fino Premium Touch Hair Mask", "00571", 0),
                   it(8, "Pom7 Cushion", "01500", 0)]
        data = {"updated": "x", "items": site, "hiddenItems": [], "outItems": []}
        self.patch(oh, "live", lambda max_age=None: data)
        old = oh._cache.get("live")
        oh._cache["live"] = (time.time() + 1e6, data)
        self.addCleanup(lambda: oh._cache.__setitem__("live", old) if old else None)
        self.patch(oh, "panel_search", lambda q, limit=30: [dict(r) for r in ms_rows])          # МС вернул и лишнее (Fino)
        self.patch(admin, "who", lambda: {"role": "owner", "perms": [], "name": "В"})
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        c = app.test_client()
        find = lambda q: [(i["code"], i["qty"]) for i in json.loads(c.get("/admin/api/orders-search?q=" + q).data)["items"]]   # noqa: E731
        self.assertEqual(find("pom7"), [("01421", 4), ("01370", 9), ("01500", 0), ("01422", -1)])
        self.assertEqual(find("pom7 bb 21"), [("01421", 4)])
        self.assertEqual(find("celimax"), [("00148", 2)])
        self.assertEqual(find("00151"), [("00151", 7)])
        self.assertEqual(find("8809690000001"), [("00148", 2)])
        self.assertEqual(find("anua toner"), [("00151", 7)])
        self.assertEqual(find("zzzz"), [])


if __name__ == "__main__":
    unittest.main()
