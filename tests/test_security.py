"""Аудит безопасности 07.12.2026: служебные файлы сайты не отдают; опасные типы файлов — только скачиванием; мусорное количество
в заказе — пропуск, а не ошибка 500."""
import os
import sys
import tempfile
import unittest

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import opt_site  # noqa: E402
import order_hook as oh  # noqa: E402


class Security(unittest.TestCase):
    def test_private_paths(self):
        for p in ("app.py", "deploy/apply.sh", "CLAUDE.md", "docs/MARKETPLACE.md", "tests/test_kpi.py", ".git/config", ".env",
                  "requirements.txt", ".claude/settings.json", ".github/workflows/x.yml"):
            self.assertTrue(opt_site.private_path(p), p)
        for p in ("", "index.html", "opt/index.html", "catalog.json", "prices.bin", "img/a.webp", "robots.txt", "sitemap.xml",
                  "shop/legal/offer.html", "manifest.webmanifest", "retail/cards.js", ".well-known/assetlinks.json"):
            self.assertFalse(opt_site.private_path(p), p)

    def test_safe_mime(self):
        self.assertEqual(oh.safe_mime("image/jpeg"), ("image/jpeg", True))
        self.assertEqual(oh.safe_mime("audio/ogg; codecs=opus"), ("audio/ogg", True))
        for bad in ("image/svg+xml", "text/html", "application/xhtml+xml", "text/xml", "", None):
            self.assertEqual(oh.safe_mime(bad), ("application/octet-stream", False), bad)

    def test_qty(self):
        self.assertEqual([oh._qty(x) for x in (1, "2", 1.5, "1.5", "abc", None, -3, 0, float("nan"), "inf", 1e9)],
                         [1, 2, 1, 1, 0, 0, 0, 0, 0, 0, 0])


if __name__ == "__main__":
    unittest.main()


class AdminLinkLogin(unittest.TestCase):
    """Вход в систему AMURA по ссылке t.me/бот?start=adm_…: только после «Да, это я» в том же чате; «Нет» — отказ и сообщение владельцу."""

    def setUp(self):
        import admin
        from flask import Flask
        self.admin, self.sent = admin, []
        for name, val in {"tg": lambda method, **k: self.sent.append((method, k)) or {"result": {"username": "amura_bot"}},
                          "BOT": "x", "OWNER": "100", "too_many": lambda *a, **k: False}.items():
            old = getattr(oh, name)
            setattr(oh, name, val)
            self.addCleanup(setattr, oh, name, old)
        app = Flask(__name__)
        app.register_blueprint(admin.bp)
        self.c = app.test_client()

    def start(self):
        r = self.c.post("/admin/api/login", headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Version/17.0 Mobile Safari/604.1"})
        n = r.get_json()["nonce"]
        self.admin.handle_admin_login(n, "100")
        return n

    def test_yes_then_token(self):
        n = self.start()
        ask = [k for m, k in self.sent if m == "sendMessage" and "Это вы входите в систему AMURA" in k.get("text", "")][-1]
        self.assertIn("iPhone · Safari", ask["text"])
        self.assertIsNone(self.c.get(f"/admin/api/login/poll?nonce={n}").get_json()["token"])     # без «Да» — нет входа
        self.assertIn("устарел", self.admin.login_answer(n, "999", True))                        # чужой чат — не считается
        self.assertIsNone(self.c.get(f"/admin/api/login/poll?nonce={n}").get_json()["token"])
        self.admin.login_answer(n, "100", True)
        self.assertTrue(self.c.get(f"/admin/api/login/poll?nonce={n}").get_json()["token"])

    def test_no_denies_and_warns_owner(self):
        n = self.start()
        self.admin.login_answer(n, "100", False)
        r = self.c.get(f"/admin/api/login/poll?nonce={n}")
        self.assertEqual(r.status_code, 403)
        self.assertTrue(any(k.get("chat_id") == "100" and "вход отклонён" in k.get("text", "") for m, k in self.sent))
