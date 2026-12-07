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
