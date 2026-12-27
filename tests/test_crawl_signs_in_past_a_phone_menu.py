"""A credentialed crawl must sign in even when "Log In" lives behind a phone/tablet hamburger menu.

Live 2026-12-27: confirmed against wealthvista.io, where sign-in succeeded on a desktop viewport
but failed on a phone one ("no sign-in form was found - not on this page and not behind a 'Log
in' / 'Sign in' button") -- the "Log In" link only exists in the DOM once the hamburger menu is
opened, and _reveal_login_form never tried opening one before giving up. _open_phone_menu already
existed for general element capture but was never used for login detection.

Runs a real headless Chromium against a local server; skipped where Chromium isn't installed.
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.tools import crawl_url as mod

# The "Log In" link does not exist in the DOM at all until the hamburger button is clicked (not
# merely hidden by CSS): the same shape a real menu, built lazily on open, takes.
HOME_PAGE = b"""<!doctype html>
<html><head><title>Home</title></head><body>
<button aria-label="Menu" aria-expanded="false" style="width:32px;height:32px" onclick="
  this.setAttribute('aria-expanded', 'true');
  var a = document.createElement('a');
  a.href = '/login';
  a.textContent = 'Log In';
  document.getElementById('nav').appendChild(a);
">&#9776;</button>
<nav id="nav"></nav>
</body></html>"""

LOGIN_PAGE = b"""<!doctype html>
<html><head><title>Sign in</title></head><body>
<form method="get" action="/home">
  <input type="email" name="email" id="email" aria-label="Email">
  <input type="password" name="password" id="password" aria-label="Password">
  <button type="submit" id="sign-in">SIGN IN</button>
</form>
</body></html>"""

LOGGED_IN_PAGE = b"<!doctype html><html><head><title>Dashboard</title></head><body><h1>Dashboard</h1></body></html>"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/login"):
            body = LOGIN_PAGE
        elif self.path.startswith("/home"):
            body = LOGGED_IN_PAGE
        else:
            body = HOME_PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def phone_menu_app():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


async def test_credentialed_crawl_signs_in_past_a_phone_menu(phone_menu_app):
    try:
        result = await mod._crawl(phone_menu_app, {"username": "qa@example.com", "password": "pw"},
                                  max_pages=2, hosted=False, device="phone")
    except Exception as e:  # no Chromium on this machine/CI image
        pytest.skip(f"Chromium unavailable: {e}")
    if "error" in result:
        pytest.skip(f"Chromium unavailable: {result['error']}")

    auth = result.get("auth") or {}
    assert auth.get("succeeded") is True, (
        f"sign-in failed on a phone viewport even though 'Log In' exists behind its menu: {auth}")
