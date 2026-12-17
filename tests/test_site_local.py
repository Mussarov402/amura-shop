"""Сайты из копии репозитория на сервере (репозиторий закрывается, GitHub Pages выключают — 07.12.2026)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import opt_site  # noqa: E402


def _w(root, rel, data):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


class SiteLocal(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        self.tmp = tempfile.TemporaryDirectory()
        r = self.tmp.name
        for rel, data in (("index.html", b"<h1>rtl</h1>"), ("opt/index.html", b"<h1>opt</h1>"),
                          ("opt/manifest.webmanifest", b"{}"), ("shop/index.html", b"shop"),
                          ("shop/legal/offer.html", b"offer"), ("img/a.webp", b"RIFF"), ("catalog.json", b'{"items": []}'),
                          ("vendor/zxing.min.js", b"ZX"), ("app.py", b"SECRET = 1"), ("deploy/pull.sh", b"x"), (".mcp.json", b"{}")):
            _w(r, rel, data)
        self.p = mock.patch.object(opt_site, "ROOT", r)
        self.p.start()
        self.net = mock.patch.object(opt_site.requests, "get", side_effect=AssertionError("сеть не нужна"))
        self.net.start()
        app = Flask(__name__)
        app.register_blueprint(opt_site.bp)
        self.c = app.test_client()

    def tearDown(self):
        self.p.stop()
        self.net.stop()
        self.tmp.cleanup()

    def get(self, path, host="amura.kz", **kw):
        return self.c.get(path, base_url=f"https://{host}", **kw)

    def test_retail(self):
        r = self.get("/")
        self.assertEqual((r.status_code, r.data), (200, b"<h1>rtl</h1>"))
        self.assertEqual(r.headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        self.assertIn("Strict-Transport-Security", r.headers)
        r = self.get("/shop")
        self.assertEqual((r.status_code, r.headers["Location"]), (301, "/shop/"))
        self.assertEqual(self.get("/shop/").data, b"shop")
        self.assertEqual(self.get("/shop/legal/offer").data, b"offer")
        self.assertEqual(self.get("/shop/legal/offer.html").data, b"offer")
        r = self.get("/img/a.webp")
        self.assertEqual((r.status_code, r.headers["Content-Type"]), (200, "image/webp"))
        self.assertEqual(r.headers["Cache-Control"], "public, max-age=86400")
        self.assertEqual(self.get("/catalog.json").headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(self.get("/nope").status_code, 404)

    def test_private_files_hidden(self):
        for p in ("/app.py", "/deploy/pull.sh", "/.mcp.json", "/deploy/", "/../app.py"):
            self.assertIn(self.get(p).status_code, (302, 404), p)
            self.assertNotIn(b"SECRET", self.get(p).data)

    def test_opt(self):
        r = self.get("/", host="opt.amura.kz")
        self.assertEqual((r.status_code, r.data), (200, b"<h1>opt</h1>"))
        self.assertEqual(self.get("/manifest.webmanifest", host="opt.amura.kz").data, b"{}")
        self.assertEqual(self.get("/catalog.json", host="opt.amura.kz").data, b'{"items": []}')
        self.assertNotIn("Strict-Transport-Security", r.headers)
        self.assertEqual(self.get("/app.py", host="opt.amura.kz").status_code, 404)

    def test_scanner_lib(self):
        """Своя копия ZXing для сканера штрихкода (iPhone/Safari) — с обоих сайтов, кэшируется на час."""
        for host in ("amura.kz", "opt.amura.kz"):
            r = self.get("/vendor/zxing.min.js", host=host)
            self.assertEqual((r.status_code, r.data), (200, b"ZX"), host)
            self.assertEqual(r.headers["Content-Type"], "application/javascript; charset=utf-8")
            self.assertEqual(r.headers["Cache-Control"], "public, max-age=3600")

    def test_not_modified(self):
        r = self.get("/catalog.json")
        r2 = self.get("/catalog.json", headers={"If-None-Match": r.headers["ETag"]})
        self.assertEqual(r2.status_code, 304)

    def test_site_get_local(self):
        for url in ("https://amura.kz/catalog.json", "https://mussarov402.github.io/amura-shop/catalog.json",
                    "https://pages.amura.kz/catalog.json?x=1"):
            r = opt_site.site_get(url, timeout=5)
            self.assertEqual(r.json(), {"items": []}, url)
        r = opt_site.site_get("https://amura.kz/app.py")
        self.assertEqual(r.status_code, 404)
        with self.assertRaises(AssertionError):            # чужой адрес — по сети, как раньше
            opt_site.site_get("https://example.com/x")

    def test_no_checkout_uses_network(self):
        with mock.patch.dict(os.environ, {"SITE_LOCAL": "0"}):
            self.assertIsNone(opt_site._local_url("https://amura.kz/catalog.json"))


class DeployKey(unittest.TestCase):
    def test_public_key_only(self):
        from flask import Flask
        import ops
        app = Flask(__name__)
        app.register_blueprint(ops.bp)
        c = app.test_client()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ops, "DEPLOY_DIR", d):
            self.assertEqual(c.get("/ops/deploy-key").get_json()["ok"], False)
            _w(d, "deploy_key.pub", b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAbc+/= amura-server-deploy\n")
            _w(d, "fetch.txt", b"ssh git@github.com 2026-12-07T20:00:00Z\n")
            j = c.get("/ops/deploy-key").get_json()
            self.assertEqual(j["pub"], "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAbc+/= amura-server-deploy")
            self.assertTrue(j["fetch"].startswith("ssh"))
            _w(d, "deploy_key.pub", b"-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")
            self.assertEqual(c.get("/ops/deploy-key").get_json()["pub"], "")


if __name__ == "__main__":
    unittest.main()
