"""Деньги: оплаты, выплаты и корректировки из системы — двойная запись в МойСклад без дублей (SQLite, подменённый oh.ms)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mirror as tm  # noqa: E402,F401
import admin  # noqa: E402
import app  # noqa: E402
import mirror  # noqa: E402
import order_hook as oh  # noqa: E402
import payments  # noqa: E402
import requests  # noqa: E402

KINDS = ("paymentin", "paymentout", "cashin", "cashout", "counterpartyadjustment")


class FakePayMS:
    def __init__(self):
        self.docs, self.calls, self.fail = {k: [] for k in KINDS}, [], []
        self.balance = {"k1": -100000.0, "s1": 500000.0}      # ₸; плюс — мы должны

    def __call__(self, method, path, params=None, json=None, **kw):
        self.calls.append((method, path, params, json))
        ent = path.rsplit("/", 1)[-1]
        if path == "/entity/organization":
            return {"rows": [{"id": "org1"}]}
        if path == "/entity/organization/org1/accounts":
            return {"rows": [{"id": "acc1", "bankName": "Kaspi Bank", "accountNumber": "KZ00123456789", "isDefault": True}]}
        if path == "/entity/expenseitem":
            return {"rows": [{"id": "e1", "name": "Закупка товаров"}, {"id": "e2", "name": "Перемещение"}]}
        if path.startswith("/report/counterparty/"):
            return {"balance": self.balance[ent] * 100, "counterparty": {"name": ent}}
        if path == "/report/money/byaccount":
            return {"rows": [{"account": {"meta": {"href": "https://x/accounts/acc1"}, "name": "Kaspi"}, "balance": 100000}]}
        if method == "GET" and ent in self.docs:
            code = (params or {}).get("filter", "").split("externalCode=")[-1]
            return {"rows": [d for d in self.docs[ent] if d["externalCode"] == code]}
        if method == "POST" and ent in self.docs:
            doc = {"id": f"{ent}{len(self.docs[ent]) + 1}", "name": f"{len(self.docs[ent]) + 1:05d}", **json}
            if self.fail:
                e = self.fail.pop(0)
                if e == "lost":
                    self._apply(ent, json)
                    self.docs[ent].append(doc)
                    raise requests.ConnectionError("timeout")
                raise e
            self._apply(ent, json)
            self.docs[ent].append(doc)
            return doc
        raise AssertionError(f"неожиданный запрос {method} {path}")

    def _apply(self, ent, j):
        aid = j["agent"]["meta"]["href"].rsplit("/", 1)[-1]
        if aid not in self.balance:                  # своя организация (перемещение денег) — взаиморасчётов нет
            return
        s = j["sum"] / 100
        self.balance[aid] += s if ent in ("paymentin", "cashin", "counterpartyadjustment") else -s


class PaymentsTest(unittest.TestCase):
    def setUp(self):
        oh.ORDER_SECRET = b"x"
        oh.organization = lambda: "org1"
        self.ms = oh.ms = FakePayMS()
        payments._meta.clear()
        payments._bg = lambda fn, *a: fn(*a)      # обновление баланса — синхронно, чтобы тест видел результат
        self.c = app.app.test_client()
        self.h = {"Authorization": "Bearer " + admin.make_admin_token()}
        with mirror.db() as d:
            for t in ("ms_agent", "ms_agent_balance", "ms_doc", "ms_money"):
                d.run(f"DELETE FROM {t}")
            d.run("DELETE FROM setting WHERE key IN ('mod_finance', 'feat_pay_ops')")
            d.run("INSERT INTO ms_agent (id, name, phone, archived, deleted) VALUES ('k1', 'Ertos', '+77010000001', 0, 0)")
            d.run("INSERT INTO ms_agent (id, name, phone, archived, deleted) VALUES ('s1', 'Ludmila', '', 0, 0)")
            d.run("INSERT INTO ms_agent_balance (agent_id, name, balance, synced) VALUES ('k1', 'Ertos', -100000, 0)")
            d.run("INSERT INTO ms_agent_balance (agent_id, name, balance, synced) VALUES ('s1', 'Ludmila', 500000, 0)")
            d.run("INSERT INTO ms_doc (id, type, number, moment, agent_id, sum, applicable, deleted) VALUES ('dm1', 'demand', '7', '2026-10-10 10:00:00', 'k1', 100000, 1, 0)")
        with payments.db() as d:
            d.run("DELETE FROM pay_op")

    def post(self, **b):
        return self.c.post("/admin/api/money/ops", headers=self.h, json=b)

    def bal(self, aid):
        with mirror.db() as d:
            return d.run("SELECT balance FROM ms_agent_balance WHERE agent_id=%s", (aid,), one=True)[0]

    def test_payment_in_bank_and_balance_refresh(self):
        r = self.post(dir="in", agent="k1", sum=60000, account="acc1", descr="за отгрузку 7").get_json()
        self.assertEqual((r["op"]["kind"], r["op"]["status"]), ("paymentin", "sent"))
        doc = self.ms.docs["paymentin"][0]
        self.assertEqual(doc["sum"], 6000000)
        self.assertEqual(doc["externalCode"], r["op"]["id"])
        self.assertTrue(doc["organizationAccount"]["meta"]["href"].endswith("/entity/organization/org1/accounts/acc1"))
        self.assertEqual(doc["paymentPurpose"], "за отгрузку 7")
        self.assertNotIn("expenseItem", doc)
        self.assertEqual(self.bal("k1"), -40000)                 # баланс перечитан из МойСклад сразу

    def test_payout_cash_needs_expense(self):
        self.assertEqual(self.post(dir="out", agent="s1", sum=600000, account="cash").status_code, 400)
        r = self.post(dir="out", agent="s1", sum=600000, account="cash", expense="e2", day="2026-10-01").get_json()["op"]
        self.assertEqual(r["kind"], "cashout")
        doc = self.ms.docs["cashout"][0]
        self.assertTrue(doc["expenseItem"]["meta"]["href"].endswith("/entity/expenseitem/e2"))
        self.assertNotIn("organizationAccount", doc)
        self.assertEqual(doc["moment"], "2026-10-01 10:00:00")    # полдень Алматы = 10:00 Москвы
        self.assertEqual(self.bal("s1"), -100000)

    def test_adjustment_signed(self):
        r = self.post(dir="adj", agent="s1", sum=-25645.7, descr="курс").get_json()["op"]
        self.assertEqual(r["kind"], "counterpartyadjustment")
        doc = self.ms.docs["counterpartyadjustment"][0]
        self.assertEqual(doc["sum"], -2564570)
        self.assertNotIn("paymentPurpose", doc)
        self.assertEqual(self.bal("s1"), 500000 - 25645.7)       # минус уменьшает «мы должны»
        self.assertEqual(self.post(dir="adj", agent="s1", sum=0).status_code, 400)

    def test_lost_response_no_duplicate(self):
        self.ms.fail = ["lost"]
        r = self.post(dir="in", agent="k1", sum=1000, account="acc1").get_json()["op"]
        self.assertEqual(r["status"], "queued")
        payments.retry(r["id"])
        self.assertEqual(len(self.ms.docs["paymentin"]), 1)
        self.assertEqual(payments.get(r["id"])["status"], "sent")

    def test_rejected_then_retry(self):
        self.ms.fail = [RuntimeError("МойСклад 412: неверная статья")]
        r = self.post(dir="in", agent="k1", sum=1000, account="acc1").get_json()["op"]
        self.assertEqual(r["status"], "error")
        self.assertEqual(payments.retry_pending(), 0)            # отказ сам не повторяется
        r = self.c.post(f"/admin/api/money/ops/{r['id']}/retry", headers=self.h).get_json()["op"]
        self.assertEqual(r["status"], "sent")

    def test_linked_to_demand(self):
        with mirror.db() as d:
            d.run("DELETE FROM ms_payment_link")
            d.run("INSERT INTO ms_doc (id, type, number, moment, agent_id, sum, applicable, deleted, paid) VALUES ('sp1', 'supply', '42', '2026-10-10 10:00:00', 's1', 50000, 1, 0, 0)")
        self.assertEqual(payments.doc_due("dm1")["due"], 100000)
        self.assertEqual(self.post(dir="in", agent="k1", sum=100001, account="acc1", doc="dm1").status_code, 400)   # больше долга
        self.assertEqual(self.post(dir="in", agent="s1", sum=100, account="acc1", doc="dm1").status_code, 400)      # чужой документ
        self.assertEqual(self.post(dir="out", agent="k1", sum=100, account="acc1", expense="e1", doc="dm1").status_code, 400)  # выплата не по отгрузке
        r = self.post(dir="in", agent="k1", sum=60000, account="acc1", doc="dm1").get_json()["op"]
        self.assertEqual(r["docId"], "dm1")
        doc = self.ms.docs["paymentin"][0]
        self.assertEqual(doc["operations"][0]["linkedSum"], 6000000)
        self.assertTrue(doc["operations"][0]["meta"]["href"].endswith("/entity/demand/dm1"))
        self.assertEqual(payments.doc_due("dm1")["due"], 40000)                      # документ сразу виден частично оплаченным
        u = mirror.finance_view()["unpaid"]["demand"]["rows"][0]
        self.assertEqual((u["due"], u["agentId"], u["balance"]), (40000, "k1", -40000))
        self.post(dir="out", agent="s1", sum=50000, account="cash", expense="e1", doc="sp1")
        self.assertEqual(self.ms.docs["cashout"][0]["operations"][0]["meta"]["type"], "supply")
        self.assertEqual(payments.doc_due("sp1")["due"], 0)
        with mirror.db() as d:                     # отгрузка уже частично оплачена в МойСклад (payedSum), без связей у нас
            d.run("INSERT INTO ms_doc (id, type, number, moment, agent_id, sum, applicable, deleted, paid) VALUES ('dm2', 'demand', '8', '2026-10-10 11:00:00', 'k1', 6234, 1, 0, 5000)")
        self.post(dir="in", agent="k1", sum=1234, account="acc1", doc="dm2")
        self.assertEqual(payments.doc_due("dm2")["due"], 0)
        self.assertEqual(self.post(dir="in", agent="k1", sum=1, account="acc1", doc="dm2").status_code, 400)        # второй раз не оплатить

    def test_transfer_account_to_cash(self):
        r = self.c.post("/admin/api/money/transfer", headers=self.h, json={"from": "acc1", "to": "cash", "sum": 200000, "descr": "в кассу"}).get_json()
        self.assertEqual([(o["kind"], o["status"]) for o in r["ops"]], [("paymentout", "sent"), ("cashin", "sent")])
        out, inn = self.ms.docs["paymentout"][0], self.ms.docs["cashin"][0]
        for doc in (out, inn):
            self.assertTrue(doc["agent"]["meta"]["href"].endswith("/entity/organization/org1"))    # контрагент — своя организация
            self.assertEqual(doc["sum"], 20000000)
        self.assertTrue(out["expenseItem"]["meta"]["href"].endswith("/entity/expenseitem/e2"))     # статья «Перемещение»
        self.assertTrue(out["organizationAccount"]["meta"]["href"].endswith("/accounts/acc1"))
        self.assertNotIn("expenseItem", inn)
        self.assertNotEqual(out["externalCode"], inn["externalCode"])
        self.assertEqual(payments.recent()[0]["agentName"], "Перемещение денег")
        for b in ({"from": "acc1", "to": "acc1", "sum": 5}, {"from": "acc1", "to": "zzz", "sum": 5}, {"from": "cash", "to": "acc1", "sum": 0}):
            self.assertEqual(self.c.post("/admin/api/money/transfer", headers=self.h, json=b).status_code, 400, b)
        self.assertEqual(self.c.post("/admin/api/money/transfer", json={"from": "acc1", "to": "cash", "sum": 5}).status_code, 401)

    def test_expense_without_agent(self):
        """«− Расход» (05.12.2026): без контрагента — служебный «Прочие расходы» (найти или создать один раз), касса → расходный ордер,
        счёт → исходящий платёж; статья обязательна; в списке — «Расход · статья · на что»; недавние статьи и счёт — первыми."""
        base, made = self.ms, []

        def ms(method, path, params=None, json=None, **kw):
            if path == "/entity/counterparty" and method == "GET":
                return {"rows": []}
            if path == "/entity/counterparty" and method == "POST":
                made.append(json)
                return {"id": "other1"}
            return base(method, path, params=params, json=json, **kw)
        oh.ms = ms
        self.addCleanup(lambda: setattr(oh, "ms", base))
        with payments.db() as d:
            d.run("DELETE FROM setting WHERE key='pay_other_agent'")
        post = lambda **b: self.c.post("/admin/api/money/expense", headers=self.h, json=b)
        self.assertEqual(post(sum=7500, account="cash").status_code, 400)                 # без статьи — нельзя
        self.assertEqual(post(sum=0, account="cash", expense="e1").status_code, 400)
        r = post(sum=7500, account="cash", expense="e1", descr="чайник, личные расходы").get_json()["op"]
        self.assertEqual((r["kind"], r["status"], r["tag"]), ("cashout", "sent", "expense"))
        doc = base.docs["cashout"][-1]
        self.assertEqual((doc["sum"], doc["agent"]["meta"]["href"].rsplit("/", 1)[1], doc["paymentPurpose"]), (750000, "other1", "чайник, личные расходы"))
        self.assertTrue(doc["expenseItem"]["meta"]["href"].endswith("/entity/expenseitem/e1"))
        self.assertEqual([m["name"] for m in made], ["Прочие расходы"])
        r2 = post(sum=5000, account="acc1", expense="e2", descr="пожертвование от имени бизнеса").get_json()["op"]
        self.assertEqual(r2["kind"], "paymentout")
        self.assertEqual(len(made), 1)                                                     # служебный контрагент — один раз
        r3 = post(sum=100, account="cash", expense="e1", agent="s1").get_json()["op"]
        self.assertEqual(base.docs["cashout"][-1]["agent"]["meta"]["href"].rsplit("/", 1)[1], "s1")   # можно и с контрагентом
        ops = self.c.get("/admin/api/money/ops", headers=self.h).get_json()["ops"]
        x = next(o for o in ops if o["id"] == r["id"])
        self.assertEqual((x["agentName"], x["expenseName"], x["descr"]), ("Прочие расходы", "Закупка товаров", "чайник, личные расходы"))
        m = self.c.get("/admin/api/money/meta", headers=self.h).get_json()
        self.assertEqual((m["recentExpenses"][0], m["lastAccount"]), ("e1", "cash"))
        self.assertEqual(self.c.post("/admin/api/money/expense", json={"sum": 1, "account": "cash", "expense": "e1"}).status_code, 401)   # только владелец

    def test_order_card_pay_in(self):
        """Карточка заказа (05.12.2026): «Принять оплату» — контрагент и баланс из зеркала, долг по отгрузке; без «Платежей» — нет кнопки."""
        o = {"agent": {"id": "k1", "name": "Ertos"}, "demands": [{"meta": {"href": "https://x/entity/demand/dm1"}}]}
        with app.app.test_request_context(headers=self.h):
            p = admin._pay_in(o)
        self.assertEqual((p["agent"]["id"], p["agent"]["balance"], p["doc"]["id"], p["doc"]["due"]), ("k1", -100000, "dm1", payments.doc_due("dm1")["due"]))
        self.assertGreater(p["doc"]["due"], 0)
        with payments.db() as d:
            d.run("DELETE FROM setting WHERE key='feat_pay_ops'")
            d.run("INSERT INTO setting (key, value) VALUES ('feat_pay_ops', '0')")
        with app.app.test_request_context(headers=self.h):
            self.assertIsNone(admin._pay_in(o))

    def test_validation(self):
        for b in ({"dir": "in", "agent": "nope", "sum": 1, "account": "acc1"}, {"dir": "in", "agent": "k1", "sum": -5, "account": "acc1"},
                  {"dir": "in", "agent": "k1", "sum": 5, "account": "zzz"}, {"dir": "in", "agent": "k1", "sum": 5, "account": "acc1", "day": "2099-01-01"},
                  {"dir": "in", "agent": "k1", "sum": 1e12, "account": "acc1"}, {"dir": "x", "agent": "k1", "sum": 5}):
            self.assertEqual(self.post(**b).status_code, 400, b)
        self.assertEqual(sum(len(v) for v in self.ms.docs.values()), 0)

    def test_owner_only_and_switches(self):
        self.assertEqual(self.c.post("/admin/api/money/ops", json={"dir": "in"}).status_code, 401)
        self.assertEqual(self.c.get("/admin/api/money/debts").status_code, 401)
        self.c.post("/admin/api/money/ops/flag", headers=self.h, json={"on": False})
        self.assertEqual(self.post(dir="in", agent="k1", sum=5, account="acc1").status_code, 403)
        self.assertFalse(self.c.get("/admin/api/money/ops", headers=self.h).get_json()["enabled"])
        self.c.post("/admin/api/money/ops/flag", headers=self.h, json={"on": True})
        self.c.put("/admin/api/modules", headers=self.h, json={"id": "finance", "on": False})
        self.assertEqual(self.c.get("/admin/api/money/ops", headers=self.h).status_code, 404)

    def test_card_search(self):
        with mirror.db() as d:
            d.run("INSERT INTO ms_doc (id, type, number, moment, agent_id, sum, applicable, deleted) VALUES ('pi9', 'paymentin', '00123', '2026-10-11 10:00:00', 'k1', 500, 1, 0)")
        c = lambda q: self.c.get("/admin/api/money/agents/k1" + q, headers=self.h).get_json()["agent"]
        self.assertEqual((c("")["docsTotal"], len(c("")["docs"])), (2, 2))
        self.assertEqual([x["id"] for x in c("?q=12")["docs"]], ["pi9"])                 # по части номера
        self.assertEqual([x["id"] for x in c("?group=money")["docs"]], ["pi9"])
        self.assertEqual([x["id"] for x in c("?group=sale")["docs"]], ["dm1"])
        self.assertEqual(c("?q=99999")["docsTotal"], 0)

    def test_card_debts_meta(self):
        self.post(dir="in", agent="k1", sum=1000, account="acc1")
        c = self.c.get("/admin/api/money/agents/k1", headers=self.h).get_json()["agent"]
        self.assertEqual((c["name"], c["balance"]), ("Ertos", -99000))
        self.assertEqual([x["title"] for x in c["docs"]], ["Отгрузка"])
        self.assertEqual(c["ops"][0]["kind"], "paymentin")
        d = self.c.get("/admin/api/money/debts?side=us", headers=self.h).get_json()
        self.assertEqual((d["count"], d["total"], d["rows"][0]["name"]), (1, 99000, "Ertos"))
        d = self.c.get("/admin/api/money/debts?side=we&q=Lud", headers=self.h).get_json()
        self.assertEqual((d["count"], d["total"]), (1, 500000))
        m = self.c.get("/admin/api/money/meta", headers=self.h).get_json()
        self.assertEqual([a["id"] for a in m["accounts"]], ["acc1", "cash"])
        self.assertEqual(self.c.get("/admin/api/money/agents?q=Ert", headers=self.h).get_json()["agents"][0]["balance"], -99000)
        self.assertEqual(self.c.get("/admin/api/money/agents/zzz", headers=self.h).status_code, 404)


if __name__ == "__main__":
    unittest.main()
