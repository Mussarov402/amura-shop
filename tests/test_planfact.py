"""План / факт на главной (владелец 24.12.2026): дневной план, месяц с 1-го числа, сколько нужно в день, премии, настройки."""
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mirror as tm  # noqa: E402,F401  (общая настройка: SQLite, шрифты)
import admin  # noqa: E402
import app  # noqa: E402
import inbox  # noqa: E402
import order_hook as oh  # noqa: E402
import planfact  # noqa: E402


def at(y, m, d, h=15):
    return datetime(y, m, d, h, 0, tzinfo=oh.ALMATY)


class PlanFact(unittest.TestCase):
    def setUp(self):
        with inbox.db() as d:
            inbox.set_setting(d, planfact.KEY, "")

    def test_defaults_match_owner_plan(self):
        c = planfact.conf()
        self.assertEqual(round(planfact.plan_day(c, at(2027, 1, 10))[0]["revenue"]), 1858065)
        self.assertEqual(round(planfact.plan_day(c, at(2027, 1, 10))[0]["profit"]), 254516)
        self.assertEqual(round(planfact.plan_day(c, at(2027, 2, 3))[0]["revenue"]), 2250000)
        self.assertEqual(round(planfact.plan_day(c, at(2027, 3, 3))[0]["revenue"]), 2329032)
        self.assertEqual(round(planfact.plan_day(c, at(2027, 4, 3))[0]["revenue"]), 2406667)
        self.assertEqual(round(planfact.plan_day(c, at(2027, 5, 3))[0]["revenue"]), 2500000)
        self.assertEqual(round(planfact.plan_day(c, at(2027, 5, 3))[0]["profit"]), 374668)
        self.assertIsNone(planfact.plan_day(c, at(2027, 5, 20))[0])               # после 15 мая плана нет
        self.assertIsNone(planfact.plan_day(c, at(2026, 12, 24))[0])

    def test_calc_today_month_bonus(self):
        def fact(a, b):
            return {"sales": 2000000, "profit": 700000}            # каждый день одинаково; месяц — сумма дней
        r = planfact.calc(at(2027, 1, 10), fact)
        self.assertEqual((r["today"]["planRevenue"], r["today"]["pctRevenue"]), (1858065, 108))
        m = r["month"]
        self.assertEqual(len(m["daily"]), 10)
        self.assertEqual((m["daily"][0], m["planDailyRevenue"], m["daysInMonth"]), ({"day": 1, "revenue": 2000000, "profit": 700000}, 1858065, 31))
        self.assertEqual(m["planRevenueToDate"], round(57600000 / 31 * 10))
        self.assertEqual(m["daysLeft"], 21)
        self.assertEqual(m["needRevenuePerDay"], round((57600000 - 20000000) / 21))
        self.assertEqual((r["bonus"]["over"], r["bonus"]["seller"], r["bonus"]["picker"]), (600000, 24000, 12000))   # 4 % и 2 %
        self.assertEqual((r["bonus"]["sellerPct"], r["bonus"]["pickerPct"]), (4, 2))

    def test_old_rates_replaced(self):
        with inbox.db() as d:                                     # план сохраняли со старыми ставками 10 % и 5 %
            inbox.set_setting(d, planfact.KEY, '{"months": {}, "bonus": {"threshold": 6400000, "seller": 10, "picker": 5}}')
        self.assertEqual((planfact.conf()["bonus"]["seller"], planfact.conf()["bonus"]["picker"]), (4, 2))

    def test_last_day_and_no_plan(self):
        fact = lambda a, b: {"sales": 0, "profit": 1000}
        r = planfact.calc(at(2027, 1, 31), fact)
        self.assertEqual(r["month"]["daysLeft"], 0)
        self.assertEqual(r["month"]["needRevenuePerDay"], 57600000)
        r = planfact.calc(at(2026, 12, 24), fact)
        self.assertFalse(r["hasPlan"])
        self.assertEqual(r["nextPlan"], "2027-01")
        self.assertIsNone(r["today"]["planRevenue"])
        self.assertEqual((r["bonus"]["seller"], r["bonus"]["toThreshold"]), (0, 6400000 - 24 * 1000))          # месяц — сумма 24 дней

    def test_save_validation(self):
        c = planfact.save({"months": {"2027-06": {"revenue": "70000000", "profit": 10000000, "days": 0}},
                           "bonus": {"threshold": 5000000, "seller": 12, "picker": 6}, "goal": "Цель"})
        self.assertEqual(c["months"], {"2027-06": {"revenue": 70000000, "profit": 10000000, "days": 0}})
        self.assertEqual((c["bonus"]["threshold"], c["bonus"]["seller"], c["goal"]), (5000000, 12.0, "Цель"))
        for bad in ({"months": {"июнь": {}}}, {"months": {"2027-13": {}}}, {"months": {"2027-06": {"revenue": -1}}},
                    {"months": {}, "bonus": {"seller": 150}}):
            with self.assertRaises(ValueError):
                planfact.save(bad)


class Background(unittest.TestCase):
    """Считается заранее: прошедшие дни хранятся, повторно спрашиваем МойСклад только за сегодня и 2 последних дня."""
    def setUp(self):
        with inbox.db() as d:
            for k in (planfact.KEY, planfact.DAYS_KEY, planfact.LAST_KEY):
                inbox.set_setting(d, k, "")

    def test_days_kept_and_last_saved(self):
        calls = []

        def raw(a, b):
            calls.append(a.day)
            return {"sales": 1000, "profit": 100}
        planfact.refresh(at(2027, 1, 10), raw=raw)
        self.assertEqual(sorted(calls), list(range(1, 11)))
        calls.clear()
        out = planfact.refresh(at(2027, 1, 10, 16), raw=raw)
        self.assertEqual(sorted(calls), [8, 9, 10])                          # 1–7 из базы, 8–9 перепроверка, 10 — сегодня
        self.assertEqual(out["data"]["month"]["factRevenue"], 10000)
        self.assertEqual(planfact.last()["data"]["date"], "2027-01-10")
        calls.clear()
        planfact.refresh(at(2027, 1, 10, 17), raw=raw, full=True)
        self.assertEqual(len(calls), 10)                                     # раз в сутки — весь месяц заново


class PlanFactApi(unittest.TestCase):
    def setUp(self):
        oh.ORDER_SECRET = b"x"
        oh._cache.clear()
        self.c = app.app.test_client()
        self.h = {"Authorization": "Bearer " + admin.make_admin_token()}
        with inbox.db() as d:
            for k in (planfact.KEY, planfact.DAYS_KEY, planfact.LAST_KEY):
                inbox.set_setting(d, k, "")

    def test_get_and_put(self):
        rows = [{"sellSum": 300000000, "returnSum": 0, "sellCostSum": 250000000, "returnCostSum": 0}]   # 3 000 000 ₸, прибыль 500 000
        with mock.patch.object(admin, "_profit_rows", return_value=rows):
            j = self.c.get("/admin/api/planfact", headers=self.h).get_json()
            self.assertTrue(j["ok"])
            self.assertEqual((j["today"]["factRevenue"], j["today"]["factProfit"]), (3000000, 500000))
            self.assertIn("2027-01", j["plan"]["months"])
            self.assertTrue(j["updatedAt"])
        with mock.patch.object(admin, "_profit_rows", side_effect=RuntimeError("МС лежит")):
            j2 = self.c.get("/admin/api/planfact", headers=self.h).get_json()   # сохранённое — сразу, без МойСклад
            self.assertEqual((j2["ok"], j2["today"]["factRevenue"]), (True, 3000000))
        with mock.patch.object(admin, "_profit_rows", return_value=rows):
            r = self.c.put("/admin/api/planfact", headers=self.h, json={"months": {"2027-01": {"revenue": "x"}}})
            self.assertEqual(r.status_code, 400)
        self.assertEqual(self.c.get("/admin/api/planfact").status_code, 401)


if __name__ == "__main__":
    unittest.main()
