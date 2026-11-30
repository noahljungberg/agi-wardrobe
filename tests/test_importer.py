import asyncio
import json
import os
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from PIL import Image

from wardrobe import importer
from wardrobe.catalog import Catalog

MANGO_LIKE = """<html><head><title>Manchesterbyxa regular fit - Herr | Mango Sverige</title>
<meta property="og:title" content="Manchesterbyxa regular fit - Herr | Mango Sverige">
<script type="application/ld+json">%s</script></head><body></body></html>""" % json.dumps({
    "@context": "https://schema.org", "@type": "ProductGroup", "name": "Manchesterbyxa regular fit",
    "brand": {"@type": "Brand", "name": "Mango"}, "material": "100% bomull",
    "hasVariant": [
        {"@type": "Product", "name": "Manchesterbyxa regular fit", "color": "Svart",
         "image": ["https://shop.mango.com/assets/rcs/pics/static/T1/fotos/S20/17007889_99.jpg"],
         "offers": {"@type": "Offer", "price": "419.00", "priceCurrency": "SEK"}},
        {"@type": "Product", "name": "Manchesterbyxa regular fit", "color": "Beige",
         "image": ["https://shop.mango.com/assets/rcs/pics/static/T1/fotos/S20/17007889_08.jpg",
                   "https://shop.mango.com/assets/rcs/pics/static/T1/fotos/outfit/S20/17007889_08-99999999_01.jpg"],
         "offers": {"@type": "Offer", "price": "419.00", "priceCurrency": "SEK"}},
    ],
})

ZALANDO_LIKE = """<html><head>
<meta property="og:title" content="Mango Piké - beige - Zalando.se">
<meta property="og:image" content="https://img01.ztat.net/article/spp-media-p1/abc/def.jpg?imwidth=300">
<meta property="product:brand" content="Mango"></head></html>"""


def test_parse_mango_variant_by_colour_code():
    info = importer.parse_product(MANGO_LIKE, "https://shop.mango.com/se/sv/p/herr/byxor/manchesterbyxa_17007889?c=08&utm_source=x")
    assert info.name == "Manchesterbyxa regular fit"
    assert info.brand == "Mango"
    assert info.colour == "Beige"
    assert info.price == 419.0 and info.currency == "SEK"
    assert all("_08" in u for u in info.images)


def test_parse_zalando_og():
    info = importer.parse_product(ZALANDO_LIKE, "https://www.zalando.se/mango-pike-beige-m9122q11z-b11.html")
    assert info.brand == "Mango"
    assert info.name.startswith("Piké")
    assert info.colour == "beige"
    assert info.images == ["https://img01.ztat.net/article/spp-media-p1/abc/def.jpg?imwidth=1200&filter=packshot"]


def test_normalise_url_keeps_variant():
    assert importer.normalise_url("https://x.se/p/1?c=08&utm_source=mail#top") == "https://x.se/p/1?c=08"


async def test_import_url_with_share_sheet_payload(demo_dir, monkeypatch, tmp_path):
    async def fake_download(urls, referer, dest: Path, limit=3):
        path = dest / "1.jpg"
        Image.new("RGB", (400, 500), (200, 180, 150)).save(path)
        return [path]

    monkeypatch.setattr(importer, "download_images", fake_download)
    cat = Catalog(demo_dir)
    url = "https://shop.mango.com/se/sv/p/herr/byxor/manchesterbyxa_17007889?c=08"
    payload = {"title": "Manchesterbyxa", "jsonld": [MANGO_LIKE.split("ld+json\">")[1].split("</script>")[0]], "meta": {}, "images": []}
    result = await importer.import_url(cat, url, payload=payload)
    assert result.error is None
    item = result.item
    assert item.colour == "beige" and item.category == "bottoms" and item.get("material") == "corduroy"
    assert item.get("needs_review") is True and item.photos
    again = await importer.import_url(cat, url + "&utm_campaign=y", payload=payload)
    assert again.existing and again.item.id == item.id


async def test_import_reports_fetch_errors(demo_dir, monkeypatch):
    async def blocked(url, chromium=None):
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(importer, "fetch_html", blocked)
    result = await importer.import_url(Catalog(demo_dir), "https://www.zalando.se/x.html")
    assert result.item is None and "403" in result.error


# ---------------------------------------------------------------- network guard (SSRF)


def test_is_public_ip():
    for blocked in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "172.16.0.1", "169.254.169.254", "100.100.100.100",
                    "0.0.0.0", "224.0.0.1", "::1", "fe80::1%en0", "fd7a:115c:a1e0::1", "::ffff:127.0.0.1", "nonsense"):
        assert not importer.is_public_ip(blocked), blocked
    for public in ("93.184.216.34", "2606:4700:4700::1111"):
        assert importer.is_public_ip(public), public


async def test_public_address_needs_every_answer_public(monkeypatch):
    answers = {"shop.example": ["93.184.216.34"], "rebind.example": ["93.184.216.34", "192.168.1.1"]}

    async def fake_getaddrinfo(host, port, type=0):
        return [(2, 1, 6, "", (ip, port)) for ip in answers.get(host, [host])]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)
    assert await importer.public_address("shop.example", 443) == "93.184.216.34"
    with pytest.raises(importer.BlockedAddress):
        await importer.public_address("rebind.example", 443)
    with pytest.raises(importer.BlockedAddress):
        await importer.public_address("[::1]", 80)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8766/health", "http://localhost:8765/", "http://[::1]/",
                                 "http://169.254.169.254/latest/meta-data/"])
async def test_fetch_refuses_local_addresses_without_browser_fallback(url, monkeypatch):
    # Refused before any connection is made, so this touches no network; the browser must not be tried.
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    with pytest.raises(ValueError, match="not a public internet address"):
        await importer.fetch_html(url)


async def test_public_client_refuses_local_addresses():
    async with importer.public_client(timeout=5) as client:
        with pytest.raises(httpx.ConnectError) as info:
            await client.get("http://127.0.0.1:9/")
    assert isinstance(info.value.__cause__, importer.BlockedAddress)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://shop.example/x", "javascript:alert(1)", "http://"])
async def test_import_refuses_non_http_links(demo_dir, url):
    cat = Catalog(demo_dir)
    before = len(cat.items(include_inactive=True))
    result = await importer.import_url(cat, url)
    assert result.item is None and "http" in result.error
    assert len(cat.items(include_inactive=True)) == before


class FakeRequest:
    def __init__(self, url: str):
        self.url, self.method, self.post_data_buffer = url, "GET", None

    async def all_headers(self):
        return {"host": "x", "accept-encoding": "br", "user-agent": "test"}


class FakeRoute:
    def __init__(self, url: str):
        self.request = FakeRequest(url)
        self.aborted: str | None = None
        self.fulfilled: dict | None = None

    async def abort(self, reason):
        self.aborted = reason

    async def fulfill(self, **kwargs):
        self.fulfilled = kwargs


@pytest.mark.parametrize("url", ["http://127.0.0.1:8766/ui", "http://192.168.1.1/", "file:///etc/passwd"])
async def test_browser_requests_to_local_addresses_are_aborted(url):
    route = FakeRoute(url)
    async with importer.public_client(timeout=5) as client:
        await importer.browser_request(route, client)
    assert route.aborted == "blockedbyclient" and route.fulfilled is None


async def test_browser_request_follows_redirects_itself():
    """Chromium follows a redirect it is handed without asking the route handler, so it never gets one."""
    def shop(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("accept-encoding") != "br"  # httpx asks only for encodings it can decode
        if request.url.path == "/p":
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(200, headers=[("content-type", "text/html"), ("set-cookie", "a=1"), ("set-cookie", "b=2")],
                              content=b"<title>final</title>")

    route = FakeRoute("https://shop.example/p")
    async with httpx.AsyncClient(transport=httpx.MockTransport(shop)) as client:
        await importer.browser_request(route, client)
    assert route.fulfilled["status"] == 200 and route.fulfilled["body"] == b"<title>final</title>"
    assert "location" not in route.fulfilled["headers"]
    assert route.fulfilled["headers"]["set-cookie"] == "a=1\nb=2"


def _serve(handler_body) -> tuple[ThreadingHTTPServer, list[str]]:
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, headers, body = handler_body(self.path)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, hits


async def test_headless_browser_cannot_reach_the_home_network(monkeypatch):
    """A 'shop' page (loopback, treated as public here) tries to reach a 'LAN' server by image, fetch, and a
    redirect in an iframe and in a top-level navigation: nothing may arrive."""
    pytest.importorskip("playwright.async_api")
    chromium = os.environ.get("WARDROBE_CHROMIUM") or next(
        (p for p in ("/opt/pw-browsers/chromium", shutil.which("chromium") or "") if p and Path(p).exists()), None)
    if chromium is None:
        pytest.skip("no chromium binary")

    lan, lan_hits = _serve(lambda path: (200, {"Content-Type": "text/plain"}, b"router admin"))
    lan_url = f"http://127.0.0.1:{lan.server_port}"
    # No product data in the HTML (an <img> would count as one), so the plain fetch hands over to the browser.
    page = (f'<html><head><title>No product</title></head><body><iframe src="/redirect"></iframe><script>'
            f'new Image().src = "{lan_url}/img.jpg"; fetch("{lan_url}/api").catch(() => {{}});'
            f'setTimeout(() => {{ location.href = "/redirect"; }}, 300);</script></body></html>')
    shop, shop_hits = _serve(lambda path: (302, {"Location": f"{lan_url}/redirected"}, b"") if path == "/redirect"
                             else (200, {"Content-Type": "text/html"}, page.encode()))
    real = importer.public_address

    async def shop_is_public(host, port, timeout=None):
        return "127.0.0.1" if port == shop.server_port else await real(host, port, timeout)

    monkeypatch.setattr(importer, "public_address", shop_is_public)
    try:
        html = await importer.fetch_html(f"http://127.0.0.1:{shop.server_port}/", chromium=chromium)
    finally:
        shop.shutdown()
        lan.shutdown()
    assert html
    assert shop_hits.count("/redirect") >= 2 and shop_hits.count("/") >= 2  # iframe + top-level; plain fetch + browser
    assert lan_hits == []
