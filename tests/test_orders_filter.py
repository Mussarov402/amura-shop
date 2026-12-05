"""Заказы: фильтр и сортировка как в приложении МойСклад — статусы (несколько, «или»), организация, покупатель, номер, период;
сортировка по дате, номеру, сумме, плановой отгрузке. Фильтр — фильтром МС (по всем заказам), а не по загруженной странице."""
import os
import sys
import tempfile
import unittest

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask  # noqa: E402
import admin  # noqa: E402
import order_hook as oh  # noqa: E402

ORG = "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12
AG = "b" * 8 + "-bbbb-bbbb-bbbb-" + "b" * 12
ROW = {"id": "c" * 8 + "-cccc-cccc-cccc-" + "c" * 12, "name": "01542", "moment": "2026-11-30 12:05:00.000", "sum": 1438000,
       "deliveryPlannedMoment": "2026-12-01 10:00:00.000", "state": {"name": "Собран", "color": 0x2E7D32},
       "agent": {"name": "Айгерим", "actualAddress": "г. Алматы, Абая 1"}, "description": ""}
MP = dict(ROW, name="02512", payedSum=0, description="Заказ с Ozon (FBS) — Cosmo Market")


class Filter(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def ms(m, p, **kw):
            self.calls.append((m, p, dict(kw.get("params") or {})))
            if p == "/entity/customerorder/metadata":
                return {"states": [{"name": n, "color": 1, "meta": {"href": "st/" + n}} for n in ("Новый", "Собран", "Отменен")]}
            if p == "/entity/organization":
                return {"rows": [{"id": ORG, "name": "ИП AMURA"}, {"id": "x", "name": "Старая", "archived": True}]}
            if p == "/entity/customerorder":
                return {"rows": [ROW], "meta": {"size": 1}}
            raise AssertionError((m, p))
        self.patch(oh, "ms", ms)
        self.patch(oh, "pdf_prepare", lambda *a: None)
        self.patch(admin, "who", lambda: {"role": "staff", "perms": ["orders"], "name": "Т"})
        for k in ("adm_order_states", "adm_orders", "adm_orgs"):
            oh._cache.pop(k, None)
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        self.c = app.test_client()

    def patch(self, obj, name, val):
        old = getattr(obj, name)
        setattr(obj, name, val)
        self.addCleanup(lambda: setattr(obj, name, old))

    def last(self):
        return [c for c in self.calls if c[1] == "/entity/customerorder"][-1][2]

    def test_filter_goes_to_ms(self):
        r = self.c.get(f"/admin/api/orders?states=Новый|Собран&org={ORG}&agent={AG}&num=154&from=2026-11-01&to=2026-11-30").get_json()
        self.assertTrue(r["ok"])
        f = self.last()["filter"]
        self.assertIn("state=st/Новый;state=st/Собран", f)
        self.assertIn(f"organization={oh.API}/entity/organization/{ORG}", f)
        self.assertIn(f"agent={oh.API}/entity/counterparty/{AG}", f)
        self.assertIn("name~154", f)
        self.assertIn("moment>=2026-11-01 00:00:00;moment<=2026-11-30 23:59:59", f)
        self.assertEqual(self.last()["order"], "moment,desc")
        o = r["orders"][0]
        self.assertEqual((o["client"], o["city"], o["sum"], o["plan"], o["color"]), ("Айгерим", "Алматы", 14380, "2026-12-01 10:00", "#2e7d32"))
        self.assertEqual((o["paid"], o["shippedSum"], o["mp"]), (0, 0, False))           # оплата — из заказа МС, без лишних запросов

    def test_sort_and_retail(self):
        self.c.get("/admin/api/orders?sort=sum&dir=asc")
        self.assertEqual(self.last()["order"], "sum,asc,moment,desc")
        self.c.get("/admin/api/orders?sort=ship&kind=retail&states=Отменен")
        p = self.last()
        self.assertEqual(p["order"], "deliveryPlannedMoment,desc,moment,desc")
        self.assertEqual(p["filter"], "description~" + oh.RETAIL_MARK + ";state=st/Отменен")
        self.c.get("/admin/api/orders?sort=num")
        self.assertEqual(self.last()["order"], "name,desc,moment,desc")

    def test_bad_input(self):
        self.assertEqual(self.c.get("/admin/api/orders?states=Нет такого").status_code, 400)
        self.assertEqual(self.c.get("/admin/api/orders?org=1;state=x").status_code, 400)
        self.assertEqual(self.c.get("/admin/api/orders?from=30.11.2026").status_code, 400)
        self.c.get("/admin/api/orders?num=1;state=x")
        self.assertEqual(self.last()["filter"], "name~1statex")                       # знаки фильтра МС из номера убираем

    def test_filters_list(self):
        r = self.c.get("/admin/api/orders/filters").get_json()
        self.assertEqual([s["name"] for s in r["states"]], ["Новый", "Собран", "Отменен"])
        self.assertEqual(r["orgs"], [{"id": ORG, "name": "ИП AMURA"}])


if __name__ == "__main__":
    unittest.main()
