"""Часы сервера убегали вперёд (разморозка VPS 03.12.2026): метка кэша из будущего — устаревшая, данные не «застывают»."""
import os
import sys
import tempfile
import time
import unittest

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("INBOX_SQLITE", os.path.join(tempfile.mkdtemp(), "t.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import order_hook as oh  # noqa: E402


class Skew(unittest.TestCase):
    def test_future_stamp_is_stale(self):
        oh._cache["skew_t"] = (time.time() + 5 * 3600, "старое")
        self.assertEqual(oh.cached("skew_t", 600, lambda: "новое"), "новое")
        self.assertEqual(oh.cached("skew_t", 600, lambda: "ещё новее"), "новое")      # свежая метка — из кэша
        oh._cache.pop("skew_t", None)


if __name__ == "__main__":
    unittest.main()
