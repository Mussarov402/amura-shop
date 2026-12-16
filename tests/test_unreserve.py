"""Автоснятие резерва (задача Склада, 11.12.2026): кого трогаем, кого нет, проверка без записи, боевой режим, журнал."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import inbox  # noqa: E402
import order_hook as oh  # noqa: E402
import sup_orders  # noqa: E402
import unreserve  # noqa: E402

ST = "https://api.moysklad.ru/api/remap/1.2/entity/customerorder/metadata/states/"


def order(i, **kw):
    o = {"id": f"o{i}", "name": str(1000 + i), "moment": "2026-12-01 10:00:00.000", "sum": 500000, "payedSum": 0, "shippedSum": 0,
         "reservedSum": 500000, "applicable": True, "externalCode": f"x{i}", "state": {"name": "Новый"}}
    o.update(kw)
    return o


def pos(pid, reserve, kind="product"):
    return {"id": pid, "quantity": 2, "price": 100, "reserve": reserve, "assortment": {"meta": {"type": kind}}}


class Unreserve(unittest.TestCase):
    def setUp(self):
        with inbox.db() as d:
            for k in (unreserve.HOURS_KEY, unreserve.LIVE_KEY, unreserve.LAST_KEY):
                inbox.set_setting(d, k, "")
        self.assertFalse(unreserve.live())                       # по умолчанию — проверка, до сверки Склада
        with sup_orders.db() as d:
            d.run("DELETE FROM sup_order")
        self.orders = {
            "new": [order(1), order(2, payedSum=100), order(3, shippedSum=100), order(4, externalCode="wb-123"),
                    order(5, externalCode="ozon2-77"), order(6, reservedSum=0), order(7), order(8, applicable=False)],
            "conf": [order(9, state={"name": "Подтвержден"})],
        }
        self.positions = {"o1": [pos("p1", 2), pos("p2", 0), pos("s1", 1, "service")], "o7": [pos("p7", 1)],
                          "o9": [pos("p9", 3)]}
        self.puts, self.filters = [], []
        self.p = mock.patch.object(oh, "ms", side_effect=self.ms)
        self.p.start()
        self.addCleanup(self.p.stop)
        self.s = mock.patch.object(unreserve.time, "sleep", lambda s: None)
        self.s.start()
        self.addCleanup(self.s.stop)

    def ms(self, method, path, **kw):
        if path == "/entity/customerorder/metadata":
            return {"states": [{"name": n, "meta": {"href": ST + k}} for n, k in
                               (("Новый", "new"), ("Подтвержден", "conf"), ("Собран", "built"), ("Отменен", "x"))]}
        if path == "/entity/customerorder" and method == "GET":
            f = kw["params"]["filter"]
            self.filters.append(f)
            key = f.split(";")[0].rsplit("/", 1)[-1]
            return {"rows": self.orders.get(key, [])}
        if path.endswith("/positions") and method == "GET":
            return {"rows": self.positions.get(path.split("/")[3], [])}
        if method == "GET" and path.startswith("/entity/customerorder/o"):
            oid = path.rsplit("/", 1)[-1]
            return next(o for os_ in self.orders.values() for o in os_ if o["id"] == oid)
        if method == "PUT":
            self.puts.append((path, kw["json"]))
            return {}
        raise AssertionError(path)

    def test_candidates(self):
        with sup_orders.db() as d:
            d.run("INSERT INTO sup_order (number, sup_id, lines, status, at) VALUES ('1007', 1, '[]', 'ready', 0)")
        got = unreserve.candidates()
        self.assertEqual([(x["number"], [p["id"] for p in x["positions"]]) for x in got], [("1001", ["p1"]), ("1009", ["p9"])])
        self.assertEqual(len(self.filters), 2)                       # только «Новый» и «Подтвержден»
        self.assertTrue(all("applicable=true" in f and "moment<" in f for f in self.filters))

    def test_cutoff_hours_moscow(self):
        unreserve.settings(h=48)
        now = time.mktime((2026, 12, 11, 12, 0, 0, 0, 0, 0)) - time.timezone      # 12:00 UTC
        unreserve.candidates(now=now)
        self.assertIn("moment<2026-12-09 15:00:00", self.filters[0])           # −48 ч, московское (UTC+3)

    def test_dry_mode(self):
        unreserve.settings(on_live=False)
        r = unreserve.run()
        self.assertFalse(r["live"])
        self.assertEqual([x["number"] for x in r["orders"]], ["1001", "1007", "1009"])
        self.assertEqual(self.puts, [])
        self.assertEqual(unreserve.last()["orders"][0]["units"], 2)

    def test_live_releases_and_logs(self):
        unreserve.settings(on_live=True)
        oh._cache["ostk:x:1"] = (time.time(), {})
        oh._cache["live"] = (time.time(), [])
        with mock.patch("admin._olog") as log:
            r = unreserve.run()
        self.assertTrue(r["live"])
        self.assertEqual(sorted(self.puts), sorted([("/entity/customerorder/o1/positions/p1", {"reserve": 0}),
                                                    ("/entity/customerorder/o7/positions/p7", {"reserve": 0}),
                                                    ("/entity/customerorder/o9/positions/p9", {"reserve": 0})]))
        log.assert_any_call("1001", "Резерв снят автоматически: 24 ч без оплаты и отгрузки", who_name="Система")
        self.assertNotIn("ostk:x:1", oh._cache)
        self.assertNotIn("live", oh._cache)

    def test_paid_meanwhile_not_released(self):
        unreserve.settings(on_live=True)
        found = unreserve.candidates()
        self.orders["new"][0]["payedSum"] = 1000                 # оплатили между списком и записью
        self.assertEqual(unreserve.release(found[0], 24), 0)
        self.assertEqual(self.puts, [])

    def test_force_dry(self):
        unreserve.settings(on_live=True)
        self.assertFalse(unreserve.run(force_dry=True)["live"])
        self.assertEqual(self.puts, [])


if __name__ == "__main__":
    unittest.main()
