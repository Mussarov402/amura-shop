"""KPI сотрудников (модуль, 26.11.2026; уточнение владельца — «считать от сотрудника в нашей системе»):
заказы закрепляются за тем, кто создал/провёл их в системе AMURA; переходный период — доп. логин МойСклад без двойного
счёта; ВП = выручка отгрузок − себестоимость; бонус только с оплаченного; схемы; черновик не начисляет; сотрудник
с правом «kpi» видит только свою карточку; ничего не пишет в МойСклад."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from flask import Flask  # noqa: E402

import admin  # noqa: E402
import inbox  # noqa: E402
import kpi  # noqa: E402
import modules  # noqa: E402
import order_hook as oh  # noqa: E402
import retail_econ  # noqa: E402
import team  # noqa: E402

ADM2 = "f001c3c0-c9f6-11f0-0a80-0270000f3f89"
OWN = "64d45a72-168d-11f0-0a80-0db0000b9153"
EMP = "https://api.moysklad.ru/api/remap/1.2/entity/employee/"
RUF = "77"


def doc(did, order, owner, total, paid):
    return {"id": did, "customerOrder": {"name": order} if order else None, "owner": {"meta": {"href": EMP + owner}},
            "sum": total * 100, "payedSum": paid * 100, "moment": "2026-11-10 23:30:00.000"}   # Москва → 11.11 по Алматы


def pos(pid, qty, service=False):
    return {"assortment": {"meta": {"href": "https://x/entity/product/" + pid, "type": "service" if service else "product"}},
            "quantity": qty}


class Kpi(unittest.TestCase):
    def setUp(self):
        self.calls = []
        # d1 — заказ 3001 создан Руфиной в системе (под API-пользователем); d2 — её продажа прямо в МС под admin2;
        # d3 — заказ 3002 оформлен в МС под admin2, но «Собран» в системе поставил другой сотрудник (88) — у него, не у неё;
        # d4 — заказ владельца, не её; d5 — заказ 3001 ещё одна отгрузка в долг
        self.demands = [doc("d1", "3001", OWN, 100_000, 100_000), doc("d2", "", ADM2, 50_000, 50_000),
                        doc("d3", "3002", ADM2, 40_000, 40_000), doc("d4", "3003", OWN, 70_000, 70_000),
                        doc("d5", "3001", OWN, 30_000, 0)]
        self.positions = {"d1": [pos("p1", 2), pos("srv", 1, True)], "d2": [pos("p2", 1)], "d3": [pos("p1", 1)],
                          "d4": [pos("p1", 1)], "d5": [pos("p1", 1)], "r1": [pos("p2", 2)]}

        def ms(method, path, params=None, **kw):
            self.calls.append((method, path, params))
            assert method == "GET", "KPI не пишет в МойСклад"
            if path == "/report/profit/byemployee":
                return {"rows": [{"employee": {"meta": {"href": EMP + OWN}}, "sellSum": 290_000_00, "returnSum": 0, "profit": 15_000_00},
                                 {"employee": {"meta": {"href": EMP + ADM2}}, "sellSum": 110_000_00, "sellCostSum": self.ms_cost * 100,
                                  "profit": (110_000 - self.ms_cost) * 100}], "meta": {"size": 2}}
            if path == "/report/stock/byoperation":
                if self.byop_fail:
                    raise RuntimeError("МС 500")
                did = params["filter"].rsplit("/", 1)[-1]
                pids = {pid for pid, _ in [(p["assortment"]["meta"]["href"].rsplit("/", 1)[-1], 0) for p in self.positions[did]]}
                return {"rows": [{"positions": [{"meta": {"href": "https://x/entity/product/" + pid}, "name": "Товар " + pid,
                                                 "cost": self.unit_cost.get(pid, 0) * 100} for pid in sorted(pids) if pid != "srv"]}]}
            if path == "/entity/demand":
                return {"rows": self.demands, "meta": {"size": len(self.demands)}}
            if path == "/entity/retaildemand":
                return {"rows": [{"id": "r1", "owner": {"meta": {"href": EMP + ADM2}}, "sum": 20_000 * 100, "moment": "2026-11-12 09:00:00"}], "meta": {"size": 1}}
            if path.endswith("/positions"):
                rows = self.positions[path.split("/")[3]]
                return {"rows": rows, "meta": {"size": len(rows)}}
            if path == "/entity/employee":
                return {"rows": [{"id": ADM2, "name": "Mussarov 2-й"}], "meta": {"size": 1}}
            raise AssertionError(path)
        self.patch(oh, "ms", ms)
        self.unit_cost, self.ms_cost, self.byop_fail = {"p1": 30_000, "p2": 20_000}, 90_000, False   # себестоимость партий МС
        self.patch(retail_econ, "_cost", lambda pid: ({"p1": 25_000, "p2": 15_000}.get(pid), ""))     # закупка — только запасной путь
        self.me = {"role": "owner", "perms": list(team.PERMS), "name": "В", "chat": "1"}
        self.patch(admin, "who", lambda: self.me)
        self.patch(team, "staff", lambda force=False: [{"chat": RUF, "name": "Руфина", "active": True, "perms": ["orders", "kpi"]},
                                                       {"chat": "88", "name": "Ержан", "active": True, "perms": ["orders"]}])
        self.patch(kpi, "_now", lambda: datetime(2026, 11, 15, 12, 0, tzinfo=oh.ALMATY))
        self.spawned = []
        self.patch(kpi, "_spawn", lambda fn, *a: (self.spawned.append(a), fn(*a)))   # фон — сразу, в тестах
        kpi._cache.clear()
        kpi._running.clear()
        kpi._errors.clear()
        with inbox.db() as d:
            kpi._table(d)
            d.run("DELETE FROM kpi_order")
            inbox.set_setting(d, kpi.KEY, "")
            inbox.set_setting(d, "mod_kpi", "1")
            d.run("DELETE FROM setting WHERE key LIKE %s", (kpi.SNAP + "%",))
        self.addCleanup(self.off)
        kpi.attribute("3001", RUF, "Руфина", "создал заказ")
        kpi.attribute("3001", "88", "Ержан", "статус «Собран»")              # второй не перебивает первого
        kpi.attribute("3002", "88", "Ержан", "статус «Собран»")
        kpi.attribute("3003", "1", "Владелец", "статус «Подтвержден»")
        app = Flask(__name__)
        app.register_blueprint(kpi.bp)
        self.c = app.test_client()

    @staticmethod
    def off():
        with inbox.db() as d:
            inbox.set_setting(d, "mod_kpi", "0")
            inbox.set_setting(d, kpi.KEY, "")
            d.run("DELETE FROM kpi_order")
            d.run("DELETE FROM setting WHERE key LIKE %s", (kpi.SNAP + "%",))

    def patch(self, obj, name, val):
        old = getattr(obj, name)
        setattr(obj, name, val)
        self.addCleanup(lambda: setattr(obj, name, old))

    def get(self, url):
        r = self.c.get(url)
        return r.status_code, json.loads(r.data)

    def put(self, b):
        r = self.c.put("/admin/api/kpi/settings", data=json.dumps(b), content_type="application/json")
        return r.status_code, json.loads(r.data)

    def ruf(self):
        kpi._cache.clear()
        return next(c for c in self.get("/admin/api/kpi?refresh=1")[1]["cards"] if c["id"] == "ruf")

    def link(self, **kw):
        self.assertEqual(self.put({"id": "ruf", "chat": RUF, **kw})[0], 200)

    def test_module_off_and_perm(self):
        self.assertFalse(modules.REGISTRY["kpi"].get("default"))
        self.assertIn("kpi", team.PERMS)
        self.off()
        self.assertEqual(self.c.get("/admin/api/kpi").status_code, 404)

    def test_attribution_no_double_count(self):
        self.link()
        r = self.ruf()
        # d1 + d5 (заказ 3001 закреплён за ней) + d2 и r1 (admin2, без заказа в системе); d3 — у Ержана, d4 — у владельца
        self.assertEqual((r["count"], r["revenue"], r["fromSystem"]), (4, 200_000, 2))
        self.assertEqual(r["cost"], 60_000 + 30_000 + 20_000 + 40_000)          # услуга без себестоимости не считается
        self.assertEqual((r["vp"], r["paid"], r["debt"], r["nPaid"]), (50_000, 170_000, 30_000, 3))
        self.assertEqual(r["vpPaid"], 42_500)                                   # 50 000 × 170/200
        self.assertEqual(r["margin"], 25.0)
        self.assertTrue(all(c[0] == "GET" for c in self.calls))

    def test_without_ms_login_only_system_orders(self):
        self.link(msExtra="")
        r = self.ruf()
        self.assertEqual((r["count"], r["revenue"]), (2, 130_000))

    def test_draft_and_schemes(self):
        self.link()
        r = self.ruf()
        self.assertTrue(r["draft"])
        self.assertEqual((r["bonus"], r["bonusCalc"], r["salary"], r["total"]), (0, 0, 250000, 250000))   # 42 500 < базы 1,1 млн
        self.link(draft=False, base=0, month="2026-11", plan="50000")
        r = self.ruf()
        self.assertEqual((r["bonus"], r["total"], r["pct"]), (6375, 256375, 100.0))   # 42 500 × 15 %
        self.link(scheme="steps", steps=[{"at": 80, "sum": 10000}, {"at": "100", "sum": "20000"}, {"at": "", "sum": ""}])
        self.assertEqual(self.ruf()["bonus"], 10000)                             # оплаченная ВП 42 500 = 85 % плана
        self.link(scheme="none")
        self.assertEqual(self.ruf()["bonus"], 0)
        self.assertEqual(self.put({"id": "ruf", "pct": "150"})[0], 400)
        self.assertEqual(self.put({"chat": RUF, "name": "Дубль"})[0], 400)       # один сотрудник — одна карточка
        self.assertEqual(self.put({"name": "Никто"})[0], 400)                   # без сотрудника системы и логина МС
        code, o = self.put({"chat": "88", "name": "Ержан", "scheme": "none"})
        self.assertEqual(code, 200)
        e = next(c for c in self.get("/admin/api/kpi")[1]["cards"] if c["id"] == o["id"])   # новый сотрудник — пересчёт сам
        self.assertEqual((e["count"], e["revenue"]), (1, 40_000))                # заказ 3002 из МС, проведённый им в системе

    def test_staff_sees_only_own(self):
        self.link()
        self.me = {"role": "staff", "perms": ["orders", "kpi"], "name": "Руфина", "chat": RUF}
        code, o = self.get("/admin/api/kpi")
        self.assertEqual((code, len(o["cards"]), o["cards"][0]["id"]), (200, 1, "ruf"))
        self.assertEqual((o["cards"][0]["salary"], o["cards"][0]["total"]), (250000, 250000))   # свой оклад видит (29.11)
        for k in ("revenue", "margin", "debt", "count", "cost"):
            self.assertNotIn(k, o["cards"][0])
        self.assertNotIn("company", o)
        self.assertEqual(self.put({"id": "ruf", "salary": 1})[0], 403)
        self.assertEqual(self.c.get("/admin/api/kpi/history?id=ruf").status_code, 403)
        self.me = {"role": "staff", "perms": ["orders"], "name": "Ержан", "chat": "88"}
        self.assertEqual(self.c.get("/admin/api/kpi").status_code, 403)         # нет права «KPI»

    def test_mark_from_panel_and_history(self):
        kpi.mark("3009", "создал заказ", {"chat": RUF, "name": "Руфина"})
        kpi.mark("3010", "статус", {})                                          # без входа — ничего
        a = kpi.attributed()
        self.assertEqual((a.get("3009"), a.get("3001"), "3010" in a), (RUF, RUF, False))
        self.link()
        code, h = self.get("/admin/api/kpi/history?id=ruf")
        self.assertEqual((code, len(h["items"]), h["items"][0]["month"]), (200, 6, "2026-11"))
        self.assertEqual(kpi._month_bounds("2026-12"), ("2026-11-30 22:00:00", "2026-12-31 21:59:59", 31))

    def test_panel_state_marks_order(self):
        """«Собран» из системы AMURA закрепляет заказ за тем, кто вошёл (если его ещё никто не создал/не провёл)."""
        puts = []
        st = {"meta": {"href": "https://x/state/s1"}}

        def ms(method, path, params=None, json=None, **kw):
            if path == "/entity/customerorder/metadata":
                return {"states": [{"name": "Собран", **st}, {"name": "Новый", "meta": {"href": "https://x/state/s0"}}]}
            if method == "PUT":
                puts.append(path)
                return {}
            raise AssertionError(path)
        self.patch(oh, "ms", ms)
        self.patch(admin, "fresh", lambda key, ttl, fn: fn())
        self.me = {"role": "staff", "perms": ["orders"], "name": "Руфина", "chat": RUF}
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        c = app.test_client()
        oid = "11111111-2222-3333-4444-555555555555"
        for num, state in (("4001", "Собран"), ("4002", "Новый"), ("3002", "Собран")):
            r = c.post("/admin/api/orders/state", json={"number": num, "state": state, "id": oid})
            self.assertEqual(r.status_code, 200)
        a = kpi.attributed()
        self.assertEqual((a.get("4001"), "4002" in a, a.get("3002")), (RUF, False, "88"))   # 3002 уже у Ержана
        self.assertEqual(len(puts), 3)

    def test_background_snapshot_fast_answer(self):
        """Экран отвечает сразу: без снимка — «Считаю» (ready=False), пересчёт в фоне; дальше — из снимка без МойСклад."""
        self.link()
        later = []
        self.patch(kpi, "_spawn", lambda fn, *a: later.append((fn, a)))
        code, o = self.get("/admin/api/kpi")
        self.assertEqual((code, o["ready"], o["computing"], o["cards"]), (200, False, True, []))
        self.assertFalse([c for c in self.calls if c[1] != "/report/profit/byemployee"])      # запрос экрана МС не ждёт
        self.get("/admin/api/kpi")
        self.assertEqual(len(later), 1)                                                         # второй расчёт не запускается
        fn, a = later.pop()
        fn(*a)
        n = len(self.calls)
        code, o = self.get("/admin/api/kpi")
        self.assertEqual((o["ready"], o["computing"], len(o["cards"])), (True, False, 1))
        self.assertEqual(len(self.calls), n)                                                    # из снимка, без МойСклад
        self.assertTrue(o["at"])
        self.put({"id": "ruf", "month": "2026-11", "plan": "10"})                               # план — без пересчёта
        self.assertFalse(self.get("/admin/api/kpi")[1]["computing"])
        self.assertEqual(self.get("/admin/api/kpi")[1]["cards"][0]["plan"], 10)
        self.put({"id": "ruf", "msExtra": ""})                                                  # кто чьи продажи — пересчёт
        self.assertTrue(self.get("/admin/api/kpi")[1]["computing"])
        later.clear()
        kpi._running.clear()
        self.assertTrue(self.get("/admin/api/kpi?refresh=1")[1]["computing"])                   # «Обновить»
        self.assertEqual(len(later), 1)

    def test_failed_compute_shows_error_not_crash(self):
        def bad(*a, **k):
            raise RuntimeError("МойСклад 503")
        self.patch(kpi, "_docs", bad)
        code, o = self.get("/admin/api/kpi")
        self.assertEqual((code, o["ready"]), (200, False))
        self.assertIn("503", o["error"])
        n = len(self.spawned)
        self.assertFalse(self.get("/admin/api/kpi")[1]["computing"])                            # не долбим МС каждый запрос
        self.assertEqual(len(self.spawned), n)

    def test_cost_from_ms_check_and_missing(self):
        """Себестоимость — из МС (партии, как в «Прибыльности»); сверка с отчётом по доп. логину; товар без себестоимости — по имени."""
        self.link()
        r = self.ruf()
        self.assertEqual(r["check"], {"login": "Mussarov 2-й", "msVp": 20_000, "msSell": 110_000, "ourVp": 20_000, "ourSell": 110_000})
        self.assertEqual((r["est"], r["noCost"]), (0, 0))
        self.unit_cost = {"p1": 30_000}                                                          # у p2 нет себестоимости в МС
        r = self.ruf()
        self.assertEqual((r["noCost"], r["missNames"]), (2, ["Товар p2"]))
        self.unit_cost, self.ms_cost = {"p1": 30_000, "p2": 20_000}, 70_000                      # «cost» — за всю строку
        r = self.ruf()
        self.assertEqual(r["check"]["ourVp"], r["check"]["msVp"])

    def test_ms_cost_unavailable_falls_back_to_purchase(self):
        self.link()
        self.byop_fail = True
        r = self.ruf()
        self.assertEqual(r["est"], 4)                                                            # все 4 документа — оценка
        self.assertEqual(r["cost"], 50_000 + 25_000 + 15_000 + 30_000)

    def test_week_target(self):
        """Неделя пн–вс по Алматы внутри месяца; нужно = (план − ВП до недели) × дней недели / дней до конца месяца."""
        now = datetime(2026, 11, 18, 12, 0, tzinfo=oh.ALMATY)                     # среда; неделя 16–22.11, ноябрь 30 дней
        w = kpi.week(300_000, {"3": 50_000, "16": 20_000, "18": 10_000}, "2026-11", now)
        self.assertEqual((w["from"], w["to"]), (16, 22))
        self.assertEqual(w["need"], round((300_000 - 50_000) * 7 / 15))             # 116 667
        self.assertEqual((w["done"], w["ahead"]), (30_000, 80_000 - 180_000))       # равномерно к 18-му — 180 000
        w = kpi.week(300_000, {}, "2026-11", datetime(2026, 11, 30, 9, 0, tzinfo=oh.ALMATY))   # пн 30.11 — неделя из 1 дня
        self.assertEqual((w["from"], w["to"], w["need"]), (30, 30, 300_000))
        w = kpi.week(100, {}, "2026-11", datetime(2026, 11, 1, 9, 0, tzinfo=oh.ALMATY))         # вс 1.11 — неделя 1–1
        self.assertEqual((w["from"], w["to"]), (1, 1))
        self.assertIsNone(kpi.week(0, {}, "2026-11", now))                                 # нет плана — блока нет
        self.assertIsNone(kpi.week(100, {}, "2026-10", now))                               # прошлый месяц — нет

    def test_week_in_card_and_staff(self):
        self.link(month="2026-11", plan="100000")
        r = self.ruf()
        self.assertEqual(r["week"]["from"], 9)                                     # 15.11.2026 — воскресенье, неделя 9–15
        self.assertEqual(r["week"]["done"], r["vp"])                               # все документы 11.11 — на этой неделе
        self.me = {"role": "staff", "perms": ["orders", "kpi"], "name": "Руфина", "chat": RUF}
        self.assertIn("week", self.get("/admin/api/kpi")[1]["cards"][0])

    def test_today_target_workdays(self):
        """Сегодня нужно = (план − факт на начало дня) / оставшиеся рабочие дни (пн–сб по умолчанию), включая сегодня."""
        now = datetime(2026, 11, 26, 12, 0, tzinfo=oh.ALMATY)             # четверг; осталось 26,27,28,30 (29 — вс)
        t = kpi.today(100_000, {"3": 20_000, "26": 5_000}, "2026-11", now)
        self.assertEqual((t["off"], t["left"], t["need"], t["done"]), (False, 4, 20_000, 5_000))
        t = kpi.today(100_000, {}, "2026-11", now, workdays=[0, 1, 2, 3, 4])   # пн–пт: 26,27,30
        self.assertEqual((t["left"], t["need"]), (3, round(100_000 / 3)))
        t = kpi.today(100_000, {}, "2026-11", datetime(2026, 11, 29, 12, 0, tzinfo=oh.ALMATY))   # воскресенье
        self.assertTrue(t["off"])
        self.assertIsNone(kpi.today(0, {}, "2026-11", now))

    def test_levels(self):
        e = {"scheme": "levels", "levels": [{"from": 70_000_000, "pct": 2}, {"from": 50_000_000, "pct": 1}]}
        lv = kpi.level_info(e, 66_800_000, 5_000_000)
        self.assertEqual((lv["cur"]["from"], lv["bonus"], lv["next"]["from"], lv["left"]), (50_000_000, 50_000, 70_000_000, 3_200_000))
        # оценка на пороге: план по ВП — порог × % × оплаченная доля (по умолчанию 1)
        self.assertEqual(lv["nextBonus"], 70_000_000 * 2 // 100)
        lv = kpi.level_info(e, 66_800_000, 5_000_000, margin=0.12, share=0.9, by="rev")
        self.assertEqual([r["est"] for r in lv["table"]], [round(50_000_000 * 0.12 * 0.01 * 0.9), round(70_000_000 * 0.12 * 0.02 * 0.9)])
        self.assertEqual([r["cur"] for r in lv["table"]], [True, False])
        st = kpi.staff_levels(lv)
        self.assertNotIn("pct", json.dumps(st))                                       # сотруднику — без процентов
        self.assertEqual(st["table"][1]["est"], lv["table"][1]["est"])
        self.assertEqual(kpi.bonus(e, 5_000_000, 0, 40_000_000)[0], 0)                       # ниже первого уровня — 0
        self.assertEqual(kpi.bonus(e, 5_000_000, 0, 80_000_000)[0], 100_000)                 # 2 % ко всей оплаченной ВП

    def test_plan_by_revenue_and_company_scope(self):
        self.link(month="2026-11", plan="400000", planBy="rev", scheme="levels",
                  levels=[{"from": "150000", "pct": "10"}, {"from": "", "pct": ""}], draft=False)
        r = self.ruf()
        self.assertEqual((r["planBy"], r["fact"], r["pct"]), ("rev", 200_000, 50.0))         # выручка Руфины 200 000
        self.assertEqual(r["bonus"], round(42_500 * 0.10))                                    # 10 % от её оплаченной ВП
        self.assertEqual(r["levels"]["cur"]["from"], 150_000)
        self.link(scope="company", planBy="rev", plan="1000000", month="2026-11")
        r = self.ruf()
        self.assertEqual((r["scope"], r["fact"]), ("company", 400_000))                       # выручка компании из МС
        # база бонуса — ВП компании (МС) × оплаченная доля всех документов
        paid_share = (100_000 + 50_000 + 40_000 + 70_000 + 0 + 20_000) / (100_000 + 50_000 + 40_000 + 70_000 + 30_000 + 20_000)
        self.assertEqual(r["baseVp"], round((15_000 + 110_000 - self.ms_cost) * paid_share))
        self.assertEqual(self.put({"id": "ruf", "planBy": "x"})[0], 400)
        self.assertEqual(self.put({"id": "ruf", "scope": "x"})[0], 400)
        self.assertEqual(self.put({"id": "ruf", "workdays": []})[0], 400)
        self.assertEqual(self.put({"id": "ruf", "levels": [{"from": "1", "pct": "200"}]})[0], 400)
        code, o = self.put({"id": "ruf", "levels": [{"from": "150 000", "pct": "2,5"}]})                 # десятичные с запятой
        self.assertEqual((code, o["conf"]["emps"]["ruf"]["levels"]), (200, [{"from": 150000, "pct": 2.5}]))
        self.me = {"role": "staff", "perms": ["orders", "kpi"], "name": "Руфина", "chat": RUF}
        c = self.get("/admin/api/kpi")[1]["cards"][0]
        self.assertIn("today", c)
        self.assertNotIn("pct", json.dumps(c["levels"]))                             # проценты уровней сотруднику не видны
        self.assertEqual(c["bonusHow"], "по уровням")
        self.assertEqual(len(c["levels"]["table"]), 1)
        self.assertEqual(self.put({"id": "ruf", "levels": [{"from": "1", "pct": "2,5"}]})[0], 403)  # (сотрудник не меняет)

    def test_levels_estimate_uses_prev_margin_when_no_sales(self):
        e = {"scheme": "levels", "planBy": "rev", "levels": [{"from": 1_000_000, "pct": 10}], "plans": {"2026-11": 2_000_000}}
        c = kpi.card("x", e, "2026-11", None, prev_margin=0.2)                     # продаж ещё нет — маржа прошлого месяца
        self.assertEqual(c["levels"]["table"][0]["est"], round(1_000_000 * 0.2 * 0.10))
        self.assertEqual(c["levels"]["nextBonus"], 20_000)


if __name__ == "__main__":
    unittest.main()
