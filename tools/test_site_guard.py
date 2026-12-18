# SPDX-License-Identifier: Apache-2.0
"""Tests for site_guard.py against a local HTTP server (standard library only: python3 -m unittest test_site_guard)."""
import http.server
import importlib.util
import pathlib
import threading
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("site_guard", HERE / "site_guard.py")
sg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sg)

PAGES = {}  # path -> (status, headers, body)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        status, headers, body = PAGES.get(self.path, (404, {"Content-Type": "text/html"}, b"<p>missing</p>"))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def html(body, extra=None):
    return (200, {"Content-Type": "text/html; charset=utf-8", **(extra or {})}, f"<!DOCTYPE html><html><body>{body}</body></html>".encode())


class GuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def site(self, **pages):
        PAGES.clear()
        locs = "".join(f"<url><loc>https://example.org{p}</loc></url>" for p in ["/", "/a"])
        PAGES["/sitemap.xml"] = (200, {"Content-Type": "application/xml"}, f"<urlset>{locs}</urlset>".encode())
        PAGES["/"] = html('<link rel="stylesheet" href="/s.css"><img src="/i.png" alt=""><a href="https://github.com/x">GitHub</a>'
                          '<meta property="og:image" content="https://cdn.example.net/og.png">')
        PAGES["/a"] = html('<script src="/t.js"></script>')
        PAGES["/s.css"] = (200, {"Content-Type": "text/css"}, b"@font-face{src:url(/f.woff2)}body{background:url('i.png')}")
        PAGES["/i.png"] = (200, {"Content-Type": "image/png"}, b"png")
        PAGES["/t.js"] = (200, {"Content-Type": "text/javascript"}, b"1")
        PAGES["/f.woff2"] = (200, {"Content-Type": "font/woff2"}, b"f")
        PAGES.update(pages)
        return sg.check(self.base, [], 0, 0, False)

    def test_clean_site_passes(self):
        pages, n_assets, problems = self.site()
        self.assertEqual(problems, [])
        self.assertIn(self.base + "/a", pages)  # sitemap host rewritten to the site under test
        self.assertEqual(n_assets, 4)  # s.css, i.png, t.js and the font the stylesheet loads; links and og:image are not loads

    def test_cookie_on_a_page_fails(self):
        _, _, problems = self.site(**{"/a": html("<p>a</p>", {"Set-Cookie": "sid=1; Path=/"})})
        self.assertEqual(len(problems), 1)
        self.assertIn("cookie set by", problems[0])

    def test_cookie_on_a_font_loaded_only_by_css_fails(self):
        _, _, problems = self.site(**{"/f.woff2": (200, {"Content-Type": "font/woff2", "Set-Cookie": "f=1"}, b"f")})
        self.assertEqual(len(problems), 1, problems)

    def test_cookie_on_an_asset_or_a_redirect_hop_fails(self):
        _, _, problems = self.site(**{
            "/i.png": (200, {"Content-Type": "image/png", "Set-Cookie": "__cf_bm=x"}, b"png"),
            "/a": (301, {"Location": "/b", "Set-Cookie": "hop=1"}, b""), "/b": html("<p>b</p>")})
        self.assertEqual(sorted(p.split(":")[0].split(" by ")[0] for p in problems), ["cookie set", "cookie set"])

    def test_foreign_script_frame_pixel_and_preconnect_fail(self):
        body = ('<script src="https://www.googletagmanager.com/gtag.js"></script><iframe src="https://www.youtube.com/embed/x">'
                '</iframe><img src="https://px.example.net/p.gif" alt=""><link rel="preconnect" href="https://fonts.gstatic.com">'
                '<img srcset="/i.png 1x, https://img.example.net/i2.png 2x" alt="">')
        _, _, problems = self.site(**{"/a": html(body)})
        self.assertEqual(len(problems), 5, problems)

    def test_foreign_font_in_a_stylesheet_fails(self):
        css = b"@import url('https://fonts.googleapis.com/css2?family=Inter');@font-face{src:url(https://fonts.gstatic.com/x.woff2)}"
        _, _, problems = self.site(**{"/s.css": (200, {"Content-Type": "text/css"}, css)})
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(all(p.startswith("stylesheet ") for p in problems))

    def test_allowed_host_and_same_origin_cdn_cgi_pass(self):
        body = '<script src="/cdn-cgi/scripts/5c5dd728/cloudflare-static/email-decode.min.js"></script><img src="https://example.org/i.png" alt="">'
        PAGES_EXTRA = {"/a": html(body), "/cdn-cgi/scripts/5c5dd728/cloudflare-static/email-decode.min.js": (200, {}, b"1")}
        self.site(**PAGES_EXTRA)
        _, _, problems = sg.check(self.base, ["example.org"], 0, 0, False)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
