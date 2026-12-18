#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Privacy guard for a deployed site: no cookies, nothing loaded from another domain (owner 2026-12-17 14:00).

    python3 site_guard.py BASE_URL [--allow-host HOST]... [--pace S] [--max-pages N] [--browser]

Fails (exit 1) when:
  (a) any response sets a cookie: every page in the sitemap (sitemap indexes followed), the core pages (home, a search, a
      404) and every same-origin asset those pages use (CSS, scripts, pictures, fonts, manifests), redirects included;
  (b) a page or a stylesheet loads a script, frame, picture, font, stylesheet, media file or manifest from a host that is not
      the site's own (BASE_URL's host, plus each --allow-host), or opens an early connection to one (preconnect,
      dns-prefetch). Same-origin /cdn-cgi/ paths (Cloudflare's email-decode script) are the site's own origin. Links a
      visitor clicks (<a href>) and metadata (og:image, JSON-LD) are not loads and are not checked.
With --browser (needs playwright) the core pages are also loaded in Chromium and every request the page makes is checked,
which catches loads added by a script; document.cookie must be empty after load.

The crawler announces itself as a bot, so the site's cookieless page counter does not count it. Standard library only.
"""
import argparse
import gzip
import html.parser
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; site-guard-bot; +privacy check)"
CORE = ["/", "/search?q=a", "/site-guard-missing-page"]
# <tag attr> pairs that load something when the page renders.
LOADS = {"script": ("src",), "iframe": ("src",), "frame": ("src",), "img": ("src", "srcset"), "source": ("src", "srcset"),
         "video": ("src", "poster"), "audio": ("src",), "track": ("src",), "embed": ("src",), "object": ("data",),
         "input": ("src",), "image": ("href", "xlink:href"), "use": ("href", "xlink:href")}
LINK_RELS = {"stylesheet", "preload", "modulepreload", "prefetch", "preconnect", "dns-prefetch", "icon", "shortcut",
             "apple-touch-icon", "mask-icon", "manifest"}
CSS_URL = re.compile(r"""url\(\s*['"]?([^'")]+)['"]?\s*\)|@import\s+['"]([^'"]+)['"]""", re.I)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def fetch(url, pace):
    """GET url, following up to 5 redirects by hand so every hop's headers are seen. Returns (final_url, status, headers
    of every hop, body bytes). Retries a 429 with back-off."""
    hops, body, status = [], b"", 0
    for _ in range(6):
        for attempt in range(5):
            time.sleep(pace)
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
            try:
                with OPENER.open(req, timeout=30) as r:
                    status, hdrs, raw = r.status, r.headers, r.read()
            except urllib.error.HTTPError as e:
                status, hdrs, raw = e.code, e.headers, e.read()
                e.close()
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                return url, 0, hops, str(e).encode()
            if status == 429 and attempt < 4:
                time.sleep(2 ** attempt * 2)
                continue
            break
        hops.append((url, status, hdrs))
        if hdrs.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        body = raw
        if status in (301, 302, 303, 307, 308) and hdrs.get("Location"):
            url = urllib.parse.urljoin(url, hdrs["Location"])
            continue
        break
    return url, status, hops, body


class Loads(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found, self._style = [], False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "link":
            rels = set(a.get("rel", "").lower().split())
            if rels & LINK_RELS and a.get("href"):
                self.found.append((f"link rel={' '.join(sorted(rels))}", a["href"]))
            if a.get("imagesrcset"):
                self.found += [("link imagesrcset", u) for u in srcset(a["imagesrcset"])]
        for attr in LOADS.get(tag, ()):
            v = a.get(attr)
            if not v or (tag == "input" and a.get("type", "").lower() != "image"):
                continue
            self.found += [(f"{tag} {attr}", u) for u in (srcset(v) if attr == "srcset" else [v])]
        if a.get("style"):
            self.found += [(f"{tag} style", u) for u in css_urls(a["style"])]
        self._style = tag == "style"

    def handle_endtag(self, tag):
        if tag == "style":
            self._style = False

    def handle_data(self, data):
        if self._style:
            self.found += [("style", u) for u in css_urls(data)]


def srcset(v):
    return [p.strip().split()[0] for p in v.split(",") if p.strip()]


def css_urls(text):
    return [m.group(1) or m.group(2) for m in CSS_URL.finditer(text)]


def foreign(url, own):
    """True for an http(s) URL (already resolved against the page) on a host that is not the site's own."""
    p = urllib.parse.urlsplit(url)
    return p.scheme in ("http", "https") and (p.hostname or "") not in own


def sitemap_pages(base, pace, problems):
    pages, todo, seen = set(), [base + "/sitemap.xml"], set()
    while todo:
        u = todo.pop()
        if u in seen:
            continue
        seen.add(u)
        _, status, hops, body = fetch(u, pace)
        cookies(hops, problems)
        if status != 200:
            problems.append(f"sitemap {u}: HTTP {status}")
            continue
        text = body.decode("utf-8", "replace")
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text)
        for loc in locs:
            if "<sitemapindex" in text:
                todo.append(rebase(loc, base))
            else:
                pages.add(rebase(loc, base))
    return pages


def rebase(url, base):
    """A sitemap lists the canonical host; check the same path on the site under test."""
    p = urllib.parse.urlsplit(url)
    return base + (p.path or "/") + (f"?{p.query}" if p.query else "")


def cookies(hops, problems):
    for url, _, hdrs in hops:
        for c in hdrs.get_all("Set-Cookie") or []:
            problems.append(f"cookie set by {url}: {c.split(';')[0][:80]}")


def check(base, allow, pace, max_pages, browser):
    base = base.rstrip("/")
    own = {urllib.parse.urlsplit(base).hostname} | set(allow)
    problems = []
    pages = sorted(sitemap_pages(base, pace, problems) | {base + p for p in CORE})
    if max_pages:
        pages = pages[:max_pages]
    assets, checked = {}, set()
    for page in pages:
        final, status, hops, body = fetch(page, pace)
        cookies(hops, problems)
        if status == 0:
            problems.append(f"page {page}: {body.decode(errors='replace')}")
            continue
        if "html" not in (hops[-1][2].get("Content-Type") or ""):
            continue
        parser = Loads()
        parser.feed(body.decode("utf-8", "replace"))
        for what, ref in parser.found:
            url = urllib.parse.urljoin(final, ref.strip())
            if foreign(url, own):
                problems.append(f"page {page}: {what} loads {url}")
            elif urllib.parse.urlsplit(url).scheme in ("http", "https"):
                assets.setdefault(url.split("#")[0], page)
    todo = sorted(assets.items())
    while todo:  # same-origin assets, and what their stylesheets load in turn (fonts, pictures, @import)
        url, page = todo.pop(0)
        if url in checked:
            continue
        checked.add(url)
        final, status, hops, body = fetch(url, pace)
        cookies(hops, problems)
        ctype = (hops[-1][2].get("Content-Type") or "") if hops else ""
        if "css" in ctype or url.split("?")[0].endswith(".css"):
            for ref in css_urls(body.decode("utf-8", "replace")):
                u = urllib.parse.urljoin(final, ref.strip())
                if foreign(u, own):
                    problems.append(f"stylesheet {url} (used by {page}): loads {u}")
                elif urllib.parse.urlsplit(u).scheme in ("http", "https"):
                    todo.append((u.split("#")[0], page))
    if browser:
        problems += browser_pass(base, own)
    return pages, len(checked), problems


def browser_pass(base, own):
    from playwright.sync_api import sync_playwright
    found = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(user_agent=UA)
        for path in CORE:
            page = ctx.new_page()
            page.on("request", lambda r, path=path: found.append(f"browser {path}: {r.resource_type} {r.url}")
                    if foreign(r.url, own) else None)
            page.on("response", lambda r, path=path: [found.append(f"browser {path}: cookie set by {r.url}")
                                                      for v in [r.headers.get("set-cookie")] if v])
            page.goto(base + path, wait_until="networkidle")
            if page.evaluate("document.cookie"):
                found.append(f"browser {path}: document.cookie is not empty")
            page.close()
        if ctx.cookies():
            found.append(f"browser: cookies stored: {[c['name'] for c in ctx.cookies()]}")
        b.close()
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("base")
    ap.add_argument("--allow-host", action="append", default=[], help="another host that is the site's own")
    ap.add_argument("--pace", type=float, default=0.2, help="seconds between requests (the origin rate-limits)")
    ap.add_argument("--max-pages", type=int, default=0)
    ap.add_argument("--browser", action="store_true")
    a = ap.parse_args()
    pages, n_assets, problems = check(a.base, a.allow_host, a.pace, a.max_pages, a.browser)
    for line in problems:
        print(f"FAIL {line}")
    print(f"site-guard {a.base}: {len(pages)} pages, {n_assets} assets, {len(problems)} finding(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
