"""Свои наклейки (владелец 17.12.2026): текст → наклейки, PDF 58×40 / 75×120, копии, штрихкод/QR, шаблоны, доступ."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mirror as tm  # noqa: E402,F401  (общая настройка: SQLite, шрифты)
import admin  # noqa: E402
import app  # noqa: E402
import inbox  # noqa: E402
import order_hook as oh  # noqa: E402
import stickers  # noqa: E402


def pages(data):
    return len(re.findall(rb"/Type\s*/Page[^s]", data))


class Stickers(unittest.TestCase):
    def setUp(self):
        oh.ORDER_SECRET = b"x"
        self.c = app.app.test_client()
        self.h = {"Authorization": "Bearer " + admin.make_admin_token()}
        with inbox.db() as d:
            d.run("DELETE FROM setting WHERE key LIKE %s", ("mod_%",))
        with stickers.db() as d:
            d.run("DELETE FROM sticker_tpl")

    def test_blocks(self):
        self.assertEqual(stickers.blocks("  AMURA \n+7 700\n\n\n ХРУПКОЕ\r\nНе бросать\n"), [["AMURA", "+7 700"], ["ХРУПКОЕ", "Не бросать"]])
        self.assertEqual(stickers.blocks("\n \n"), [])

    def test_pdf_pages_and_sizes(self):
        data, n = stickers.pdf("A\nB\n\nC", stickers.opts({"copies": 3}))
        self.assertEqual((n, pages(data)), (6, 6))
        self.assertIn(b"/MediaBox [ 0 0 164.4", data)                     # 58 мм
        data, n = stickers.pdf("Очень длинная строка " * 40, stickers.opts({"size": "75x120", "align": "center"}))
        self.assertEqual(pages(data), 1)
        self.assertIn(b"212.5", data)                                     # 75 мм

    def test_codes(self):
        for code in ("bar", "qr"):
            data, n = stickers.pdf("Заказ\nAMURA-123\nтекст", stickers.opts({"codeLine": 2, "code": code}))
            self.assertEqual(n, 1)
        data, _ = stickers.pdf("Только кириллица", stickers.opts({"codeLine": 1, "code": "bar"}))   # Code128 не берёт — QR
        self.assertTrue(data.startswith(b"%PDF"))

    def test_limits(self):
        with self.assertRaises(ValueError):
            stickers.pdf("  \n", stickers.opts({}))
        with self.assertRaises(ValueError):
            stickers.pdf("\n\n".join(str(i) for i in range(60)), stickers.opts({"copies": 10}))

    def test_api_and_templates(self):
        r = self.c.post("/admin/api/stickers", headers=self.h, json={"text": "AMURA\n+7 700", "copies": 2})
        j = r.get_json()
        self.assertEqual((r.status_code, j["count"]), (200, 2))
        pdf = self.c.get(j["url"])
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertEqual(self.c.post("/admin/api/stickers", headers=self.h, json={"text": ""}).status_code, 400)
        self.assertEqual(self.c.post("/admin/api/stickers", json={"text": "x"}).status_code, 401)
        items = self.c.post("/admin/api/stickers/templates", headers=self.h,
                            json={"name": "Хрупкое", "text": "ХРУПКОЕ", "size": "75x120", "align": "center"}).get_json()["items"]
        self.assertEqual([(x["name"], x["opts"]["size"], x["opts"]["align"]) for x in items], [("Хрупкое", "75x120", "center")])
        items = self.c.post("/admin/api/stickers/templates", headers=self.h, json={"name": "Хрупкое", "text": "ОСТОРОЖНО"}).get_json()["items"]
        self.assertEqual([x["text"] for x in items], ["ОСТОРОЖНО"])                 # то же имя — обновляем, не дублируем
        items = self.c.delete(f"/admin/api/stickers/templates/{items[0]['id']}", headers=self.h).get_json()["items"]
        self.assertEqual(items, [])

    def test_module_off(self):
        import modules
        modules.update("stickers", on=False)
        self.assertEqual(self.c.post("/admin/api/stickers", headers=self.h, json={"text": "x"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
