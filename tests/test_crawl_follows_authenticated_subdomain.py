"""A credentialed crawl must keep following links once sign-in lands on a different host.

Live 2026-12-27: confirmed against wealthvista.io, where sign-in on the marketing site
(wealthvista.io) redirects to a different host (app.wealthvista.io). The crawl reached the
post-login dashboard (fast-pathed into the queue explicitly) but then filtered out every link
found on it, because they were compared against the ORIGINAL host alone -- regardless of
max_pages or time_budget_s, nothing past the landing page of the authenticated area was ever
reached. Two local servers on different ports (different netloc, the same signal a different
subdomain gives) reproduce this deterministically.

Runs a real headless Chromium against two local servers; skipped where Chromium isn't installed.
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.tools import crawl_url as mod

DEEPER_PAGE = b"<!doctype html><html><head><title>Deeper</title></head><body><h1>Deeper page</h1></body></html>"


def _home_page(deeper_url: str) -> bytes:
    return ("<!doctype html><html><head><title>Dashboard</title></head><body>"
            f"<h1>Dashboard</h1><a href=\"{deeper_url}\">Deeper</a></body></html>").encode()


LOGIN_PAGE_TEMPLATE = """<!doctype html>
<html><head><title>Sign in</title></head><body>
<form action="{home_url}" method="get">
  <input type="email" name="email" id="email" aria-label="Email">
  <input type="password" name="password" id="password" aria-label="Password">
  <button type="submit" id="sign-in">SIGN IN</button>
</form>
</body></html>"""


class _AuthHostHandler(BaseHTTPRequestHandler):
    """The host sign-in lands on: serves the dashboard and the page one link behind it."""

    def do_GET(self):
        body = DEEPER_PAGE if self.path.startswith("/deeper") else _home_page(self.deeper_url)
        self._send(body)

    def _send(self, body: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _LoginHostHandler(BaseHTTPRequestHandler):
    """The host the crawl is given: only ever serves the sign-in form."""

    def do_GET(self):
        body = LOGIN_PAGE_TEMPLATE.format(home_url=self.home_url).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def cross_host_app():
    auth_server = ThreadingHTTPServer(("127.0.0.1", 0), _AuthHostHandler)
    auth_port = auth_server.server_address[1]
    auth_server.RequestHandlerClass.deeper_url = f"http://127.0.0.1:{auth_port}/deeper"
    threading.Thread(target=auth_server.serve_forever, daemon=True).start()

    login_server = ThreadingHTTPServer(("127.0.0.1", 0), _LoginHostHandler)
    login_server.RequestHandlerClass.home_url = f"http://127.0.0.1:{auth_port}/home"
    threading.Thread(target=login_server.serve_forever, daemon=True).start()

    yield f"http://127.0.0.1:{login_server.server_address[1]}/login"
    auth_server.shutdown()
    login_server.shutdown()


async def test_credentialed_crawl_follows_links_past_a_post_login_host_change(cross_host_app):
    try:
        result = await mod._crawl(cross_host_app, {"username": "qa@example.com", "password": "pw"},
                                  max_pages=5, hosted=False)
    except Exception as e:  # no Chromium on this machine/CI image
        pytest.skip(f"Chromium unavailable: {e}")
    if "error" in result:
        pytest.skip(f"Chromium unavailable: {result['error']}")

    urls = [p["url"] for p in result["pages"]]
    paths = [u.split("?")[0] for u in urls]
    assert any(p.endswith("/home") for p in paths), urls
    assert any(p.endswith("/deeper") for p in paths), (
        "the page one link behind the post-login dashboard was never reached -- "
        f"the crawl stopped at the authenticated host's landing page. Pages: {urls}")
