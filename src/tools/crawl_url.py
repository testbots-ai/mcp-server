import asyncio
import re
import sys
import time

from urllib.parse import urlparse
from playwright.async_api import async_playwright, Page

from src.config.ahq_services import settings
from src.tools.open_by_clicking import open_by_clicking as _open_by_clicking
from src.tools.browser_setup import ensure_chromium, is_missing_browser_error
from src.tools.url_guard import validate_public_http_url

# The container's memory as the kernel counts it for the OOM killer: cgroup v2, then v1.
_CGROUP_MEMORY = (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"),
                  ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes"))


def _memory_note() -> str:
    """'memory 812 MiB of 1024 MiB (79%)' in a container; '' where there is no cgroup (local runs)."""
    for used_file, limit_file in _CGROUP_MEMORY:
        try:
            with open(used_file) as f:
                used = int(f.read().strip())
        except (OSError, ValueError):
            continue
        try:
            with open(limit_file) as f:
                raw = f.read().strip()
            limit = None if raw == "max" else int(raw)
        except (OSError, ValueError):
            limit = None
        mib = used // (1024 * 1024)
        if limit and limit < 1 << 60:
            return f"memory {mib} MiB of {limit // (1024 * 1024)} MiB ({used * 100 // limit}%)"
        return f"memory {mib} MiB"
    return ""


def _crawl_log(message: str) -> None:
    """One line per crawl event, flushed at once: when the container is killed mid-crawl (out of
    memory), the last lines before the restart are what say which page it was on and how full it was."""
    note = _memory_note()
    print(f"[crawl] {message}{' | ' + note if note else ''}", file=sys.stderr, flush=True)

MAX_PAGES = 20

# A crawl for a responsive test sees the screen it will run on: a phone or tablet layout often shows a
# different navigation (a bottom bar, a drawer) than the desktop one, and its locators must be the ones shown.
DEVICES = {
    "phone": {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True,
              "device_scale_factor": 3,
              "user_agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
                            "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"},
    "tablet": {"viewport": {"width": 820, "height": 1180}, "is_mobile": True, "has_touch": True,
               "device_scale_factor": 2,
               "user_agent": "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
                             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"},
}
# Ceiling on what a caller may ask for. A hosted crawl holds a headless Chromium for its whole run,
# so the page count is bounded even when the caller wants a whole app.
MAX_PAGES_LIMIT = 50
# Collapsed menu groups and flyouts opened per page before capture. An app's whole navigation is
# rarely more than a few dozen groups; the bound stops a page full of accordions running forever.
MAX_MENU_EXPANSIONS = 40
# Visible text longer than this is content, not a label - not a usable locator.
MAX_LOCATOR_TEXT = 60
# Collapsed navigation that hides its items until opened: antd/rc-menu submenus, ARIA menus and
# disclosure buttons, inside the page's navigation only - never a form's dropdown.
COLLAPSED_MENU_SELECTOR = ", ".join(
    f"{scope} [aria-expanded=\"false\"]:not([data-crawl-expanded])"
    for scope in ("nav", "aside", "[role=\"navigation\"]", "[role=\"menu\"]", "[role=\"menubar\"]", ".ant-menu")
)
# Navigation buttons with no href, clicked to learn the page each one opens. Navigation only - a
# button in the page's content can create, run or delete something.
NAV_ITEM_SELECTOR = ", ".join(
    f"{scope} {item}"
    for scope in ("nav", "aside", "[role=\"navigation\"]")
    for item in ("button", "[role=\"button\"]", "[role=\"link\"]", "[role=\"menuitem\"]", "[role=\"tab\"]")
)
# Sign-out and destructive labels, and layout toggles - collapsing the sidebar hides the labels the
# rest of its buttons are found by, and the app may remember it.
NAV_SKIP = re.compile(r"(?i)\b(log\s?out|sign\s?out|delete|remove|archive|reset|clear|disconnect|deactivate|uninstall"
                      r"|collapse|expand|toggle|theme|dark mode|light mode|language"
                      r"|submit|send|save|confirm|pay|purchase|buy|checkout|close|cancel|dismiss)\b")
# Page-script helpers that also see inside open shadow roots (web components). document.querySelectorAll,
# closest, elementFromPoint and body.innerText stop at a shadow boundary; Playwright's CSS locators don't.
# The same text is ShadowDom.PRELUDE in testbotsai-backend: change both together.
_DEEP_DOM_JS = r"""
const MAX_ROOTS = 200;
// Open shadow roots under start (start's own first), in page order.
const deepRoots = (start = document) => {
  const roots = [];
  const walk = (root) => {
    if (roots.length >= MAX_ROOTS) return;
    roots.push(root);
    for (const e of root.querySelectorAll('*')) if (e.shadowRoot) walk(e.shadowRoot);
  };
  if (start.shadowRoot) walk(start.shadowRoot);
  walk(start);
  return roots;
};
// Elements matching sel in page order, each host's shadow content right after the host.
// Without any shadow root this is the plain querySelectorAll, so ordinary pages behave as before.
const deepAll = (sel, start = document) => {
  const roots = deepRoots(start);
  if (roots.length === 1) return [...start.querySelectorAll(sel)];
  const out = [];
  let count = 0;
  const walk = (root) => {
    if (++count > MAX_ROOTS) return;
    for (const e of root.querySelectorAll('*')) {
      if (e.matches(sel)) out.push(e);
      if (e.shadowRoot) walk(e.shadowRoot);
    }
  };
  if (start.shadowRoot) walk(start.shadowRoot);
  walk(start);
  return out;
};
const deepOne = (sel, start = document) => {
  const roots = deepRoots(start);
  if (roots.length === 1) return start.querySelector(sel);
  return deepAll(sel, start)[0] || null;
};
// In the order Playwright's CSS engine returns them -- each root's own matches, then its shadow
// roots' -- so an index from here is the right page.locator(sel).nth(index).
const locatorOrder = (sel) => {
  const out = [];
  let count = 0;
  const query = (root) => {
    if (++count > MAX_ROOTS) return;
    out.push(...root.querySelectorAll(sel));
    for (const e of root.querySelectorAll('*')) if (e.shadowRoot) query(e.shadowRoot);
  };
  query(document);
  return out;
};
// Light-DOM parent, or the host when leaving a shadow root.
const deepParent = (e) => e.parentElement
  || (e.parentNode instanceof ShadowRoot ? e.parentNode.host : null);
// As rendered: a slotted element sits in its slot. For section titles, not form membership.
const flatParent = (e) => e.assignedSlot || deepParent(e);
const deepClosest = (e, sel) => {
  for (let n = e; n; n = deepParent(n)) if (n.matches && n.matches(sel)) return n;
  return null;
};
const deepFromPoint = (x, y) => {
  let e = document.elementFromPoint(x, y);
  while (e && e.shadowRoot) {
    const inner = e.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === e) break;
    e = inner;
  }
  return e;
};
// Text a component's control shows through its slots (<x-button>Publish</x-button> renders
// <button><slot></slot></button>, whose own text is empty).
const slottedText = (e) => [...e.querySelectorAll('slot')]
  .map((s) => s.assignedNodes({flatten: true}).map((n) => n.textContent || '').join(' ')).join(' ')
  .replace(/\s+/g, ' ').trim();
// The page's visible text, shadow content included.
const deepText = () => {
  const parts = [(document.body && document.body.innerText) || ''];
  for (const root of deepRoots().slice(1)) {
    for (const c of root.children) if (c.innerText) parts.push(c.innerText);
  }
  return parts.join('\n');
};
// Visible components whose content no script can read (most likely a closed shadow root).
const closedHosts = () => deepAll('*').filter((e) => e.localName.includes('-') && !e.shadowRoot
  && customElements.get(e.localName) && e.getBoundingClientRect().height > 0
  && !(e.innerText || '').trim()).map((e) => e.localName);
"""


def _deep(script: str) -> str:
    """`script` with _DEEP_DOM_JS in scope; evaluates to the same function or value as before."""
    body = script.strip().rstrip(";")
    return "(() => {\n" + _DEEP_DOM_JS + "return (\n" + body + "\n);\n})()"


# A control drawn as a plain element with a pointer cursor - React Native Web renders every button,
# menu item and card that way, with no <a>, <button> or role. Marked by _MARK_PRESSABLES_JS: the
# outermost such element carrying readable text, outside any real control.
PRESSABLE_SELECTOR = "[data-crawl-pressable]"
# Clicked only to find pages: a pressable named like an action could create, buy or send something.
PRESSABLE_ACTION_SKIP = re.compile(r"(?i)\b(add|create|new|save|submit|buy|pay|checkout|send|invite|book|confirm"
                                   r"|approve|reject|cancel|apply|sign\s?up|upgrade|subscribe|edit|update|upload)\b")
_MARK_PRESSABLES_JS = _deep(r"""(MAX) => {
  deepAll('[data-crawl-pressable]').forEach(e => e.removeAttribute('data-crawl-pressable'));
  const CONTROL = 'a, button, input, select, textarea, label, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [onclick]';
  const all = deepAll('div, span, li, p');
  if (all.length > 6000) return 0;
  let marked = 0;
  for (const el of all) {
    if (getComputedStyle(el).cursor !== 'pointer') continue;
    const parent = deepParent(el);
    if (parent && getComputedStyle(parent).cursor === 'pointer') continue;
    if (deepClosest(el, CONTROL)) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
    if (!text || text.length > MAX) continue;
    el.setAttribute('data-crawl-pressable', '');
    marked++;
  }
  return marked;
}""")
# The items of a menu a navigation button opened - often rendered outside the navigation itself.
# What a navigation button opens in place: a menu, or a sheet or drawer drawn as a dialog (a phone's "More"
# sheet holds plain buttons, not menu items).
MENU_ITEM_SELECTOR = ('[role="menuitem"], [role="dialog"] button, [role="dialog"] [role="button"], '
                      '[role="dialog"] [role="link"]')
MAX_NAV_CLICKS = 25  # per crawl
NAV_STEP_TIMEOUT = 3_000  # ms: how long a navigation click is given to change the address, and Back to return
NAV_RENDER_WAIT = 700  # ms: for a menu drawn in place, or the start page redrawn after Back
NETWORK_IDLE_TIMEOUT = 10_000  # ms
PAGE_LOAD_TIMEOUT = 30_000  # ms per try: domcontentloaded, the one load a page must reach
# A crawled page is captured once its controls stop changing and it is waiting on no API call, not
# once the network goes idle: analytics, video and long-polls keep some sites from ever going idle,
# which spent the whole idle timeout on every page while the controls had long been drawn.
SETTLE_CAP = 10_000  # ms: the most a page is given to draw its controls
SETTLE_QUIET_MS = 1_500  # controls unchanged and no API call in flight for this long = drawn
SETTLE_POLL_MS = 250
LONG_LIVED_REQUEST_MS = 5_000  # an API call open longer than this is a long-poll, not a page load
MIN_PAGE_TIME_S = 10  # a page is not started with less of the time budget left than this
# A page load that fails the way a busy or flaky site fails - a timeout, a reset connection, a
# crashed tab, a gateway error - is tried again, with a growing pause, before it counts as failed.
GOTO_ATTEMPTS = 3
GOTO_RETRY_PAUSE_MS = 2_000
RETRY_STATUSES = {429, 502, 503, 504}
_TRANSIENT_ERROR = re.compile(
    r"Timeout|net::ERR_(?!NAME_NOT_RESOLVED|CERT_|INVALID_|ABORTED|BLOCKED)|ECONNRESET|socket hang up|Target (page, context or browser )?(has been )?closed"
    r"|Navigation .*interrupted|frame was detached|Page crashed", re.IGNORECASE)
OVERLAY_WAIT_STEPS = 6  # x 500 ms: how long a page is watched for a panel that opens after load
OVERLAY_WATCH_FROM_LOAD_MS = 4_000  # a crawled page: watched until this long after it loaded
LOGIN_FORM_RENDER_TIMEOUT = 10_000  # ms: how long a credentialed crawl waits for the sign-in form to render

# Marks the sign-in form for the locators below. A password field counts only when an email or
# username field sits with it - in its <form>, or within a few enclosing elements when there is no
# form. A lone password-type box is something else: an API page's "Bearer token" field was taken
# for the login password, so the crawl typed the credentials into it and never signed in.
_MARK_LOGIN_FORM_JS = _deep("""() => {
  const visible = el => !!el && el.offsetParent !== null;
  const userish = el => visible(el) && el.type !== 'password' && (el.type === 'email' ||
    /user|email|e-mail|login|account|mobile|phone/i.test([el.name, el.id, el.placeholder,
      el.autocomplete, el.getAttribute('aria-label')].join(' ')));
  deepAll('[data-crawl-login]').forEach(el => el.removeAttribute('data-crawl-login'));
  for (const pw of deepAll('input[type=password]')) {
    if (!visible(pw)) continue;
    let scope = deepClosest(pw, 'form');
    if (!scope || !deepAll('input', scope).some(userish)) {
      scope = null;
      let node = deepParent(pw);
      for (let depth = 0; node && depth < 6; depth++, node = deepParent(node)) {
        if (deepAll('input', node).some(userish)) { scope = node; break; }
      }
    }
    if (!scope) continue;
    pw.setAttribute('data-crawl-login', 'password');
    scope.setAttribute('data-crawl-login', 'form');
    const user = deepAll('input', scope).find(userish);
    if (user) user.setAttribute('data-crawl-login', 'username');
    return true;
  }
  return false;
}""")

# The control that opens a sign-in form kept behind it - a button that opens a dialog, or a link to
# a sign-in page, often in a new tab. Exact wording only, so "Sign up" or "Log in with Google" is
# never followed.
_LOGIN_TRIGGER = r"^\s*(log\s?in|sign\s?in)\s*$"


class _NoLoginForm(Exception):
    """The page has no sign-in form, so there is nothing to submit the credentials to."""


class _OtpSignInDone(Exception):
    """The mobile-number sign-in ran; `auth` already says how it went."""


# A mobile-number sign-in: a phone field, a "send code" step, then a one-time code. The crawl can
# sign in only where the code is known - written in the login's password (a test number whose code
# never changes), or shown on the page itself, as apps without an SMS gateway yet do in testing
# ("Testing only - Code: 995471").
_PHONE_FIELD = ", ".join(f"{sel}:visible" for sel in (
    'input[type="tel"]', 'input[autocomplete="tel"]', 'input[name*="phone" i]', 'input[name*="mobile" i]',
    'input[id*="phone" i]', 'input[id*="mobile" i]', 'input[placeholder*="phone" i]',
    'input[placeholder*="mobile" i]'))
_CODE_FIELD = ", ".join(f"{sel}:visible" for sel in (
    'input[autocomplete="one-time-code"]', 'input[name*="otp" i]', 'input[name*="code" i]',
    'input[id*="otp" i]', 'input[id*="code" i]', 'input[placeholder*="otp" i]',
    'input[placeholder*="code" i]', 'input[inputmode="numeric"]', 'input[type="number"]'))
_OTP_SUBMIT = re.compile(r"(send|get|request)\s*(otp|code)|continue|next|submit|verify|log\s?in|sign\s?in", re.I)
# The whole label of a control that is not a <button> - React Native Web and similar apps render a
# clickable <div> ("Send code", "Verify and sign in") - so "New here? Sign up" never matches.
_OTP_ACTION_LABEL = re.compile(
    r"^\s*((send|get|request|text)( me)?( a| the| my)?\s*(otp|code|one[- ]time code|verification code)"
    r"|continue|next|submit|verify( and sign in| and log in)?|log\s?in|sign\s?in)\s*$", re.I)
_CODE_ON_PAGE = re.compile(r"\b(?:code|otp)\b[^0-9\n]{0,24}(\d{4,8})\b", re.I)
_FIXED_CODE = re.compile(r"^\d{4,8}$")
OTP_STEP_TIMEOUT = 15_000  # ms: how long each step of a mobile-number sign-in waits for the next screen


# A line the app shows when it refuses a step ("Too many OTP requests for this number...",
# "No account found for this number.").
_REFUSAL = re.compile(r"(?i)(too many|try again|wait|invalid|incorrect|not found|no account|expired|error|failed|blocked)")


async def _app_message(page) -> str | None:
    """The app's own explanation on screen after a refused step, or None when it shows none."""
    try:
        for line in (await page.inner_text("body")).splitlines():
            line = line.strip()
            if 8 <= len(line) <= 160 and _REFUSAL.search(line):
                return line
    except Exception:
        pass
    return None


async def _submit_near(page, field) -> None:
    """Clicks the submit control of the field's own form (or the page's, without one), else presses Enter."""
    form = field.locator("xpath=ancestor::form[1]")
    scope = form if await form.count() else page
    button = scope.locator('button[type="submit"]:visible, input[type="submit"]:visible')
    if not await button.count():
        button = scope.locator("button:visible").filter(has_text=_OTP_SUBMIT)
    if not await button.count():
        # The innermost clickable element carrying the whole label: its wrappers carry the label too,
        # and a heading ("SIGN IN") carries it without being a control.
        labelled = page.get_by_text(_OTP_ACTION_LABEL).filter(visible=True)
        for i in reversed(range(await labelled.count())):
            candidate = labelled.nth(i)
            if await candidate.evaluate(
                    "e => getComputedStyle(e).cursor === 'pointer' || e.getAttribute('role') === 'button'"):
                await candidate.click()
                return
    if await button.count():
        await button.first.click()
    else:
        await field.press("Enter")


# True when something else (a cookie banner, a chat bubble) is on top of the element's centre once it is scrolled
# into view: a click there lands on that instead.
_COVERED_JS = _deep("""el => {
  el.scrollIntoView({block: 'center'});
  const r = el.getBoundingClientRect();
  const top = deepFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return !!top && top !== el && !el.contains(top);
}""")


async def _otp_sign_in(page, credentials: dict) -> str | None:
    """Signs in with a mobile number and a one-time code. None when it worked, else what went wrong.

    Raises _NoLoginForm when the page has no phone field, so the caller reports a missing form.
    """
    phone = page.locator(_PHONE_FIELD)
    if not await phone.count():
        raise _NoLoginForm()
    await phone.first.fill(credentials.get("username", ""))
    await _submit_near(page, phone.first)
    code_field = page.locator(_CODE_FIELD)
    try:
        await code_field.first.wait_for(state="visible", timeout=OTP_STEP_TIMEOUT)
    except Exception:
        said = await _app_message(page)
        return ("the mobile number was entered and sent, but no field for the one-time code appeared "
                f"within {OTP_STEP_TIMEOUT // 1000}s" + (f' - the app says: "{said}"' if said else " - check the number"))
    written = (credentials.get("password") or "").strip()
    code = written if _FIXED_CODE.match(written) else None
    if code is None:
        shown = _CODE_ON_PAGE.search(await page.inner_text("body"))
        code = shown.group(1) if shown else None
    if code is None:
        return ("this app signs in with a one-time code sent to the phone, and the code is neither shown "
                "on the page nor given as the login's password - use a test number whose code is fixed "
                "and put that code in the password")
    boxes = await code_field.count()
    single_digit = boxes >= len(code) and (await code_field.first.get_attribute("maxlength")) == "1"
    if single_digit:
        await code_field.first.click()
        await page.keyboard.type(code, delay=60)
    else:
        await code_field.first.fill(code)
    start_url = page.url
    await _submit_near(page, code_field.first)
    try:
        await page.wait_for_url(lambda u: u != start_url, timeout=OTP_STEP_TIMEOUT)
    except Exception:
        pass
    try:
        await page.locator(_CODE_FIELD).first.wait_for(state="detached", timeout=OTP_STEP_TIMEOUT)
    except Exception:
        pass
    if await page.locator(_CODE_FIELD).count() or page.url == start_url:
        said = await _app_message(page)
        return ("the one-time code was entered but the app stayed on the code screen"
                + (f' - the app says: "{said}"' if said else " - the code was most likely rejected"))
    return None


class _GotoFailed(Exception):
    """A page that kept failing to load, after every attempt."""


def _is_transient(error: Exception) -> bool:
    return isinstance(error, _GotoFailed) or bool(_TRANSIENT_ERROR.search(f"{type(error).__name__} {error}"))


async def _goto(page, url: str, timeout: int = PAGE_LOAD_TIMEOUT, deadline: float = None):
    """page.goto, tried again on a failure a retry can fix. Any other failure is raised at once.
    With a deadline (event-loop time), no retry is started past it."""
    last = None
    for attempt in range(GOTO_ATTEMPTS):
        if attempt:
            if deadline is not None and asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(GOTO_RETRY_PAUSE_MS * attempt / 1000)
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except Exception as error:
            if not _is_transient(error):
                raise
            last = f"{type(error).__name__}: {str(error).splitlines()[0] if str(error) else ''}"
            continue
        if response is None or response.status not in RETRY_STATUSES:
            return response
        last = f"HTTP {response.status}"
    raise _GotoFailed(f"{url} did not load after {GOTO_ATTEMPTS} tries (last: {last})")


async def _settle(page) -> None:
    """Best-effort wait for a page to finish loading; never fails."""
    try:
        await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT)
    except Exception:
        pass


class _PendingRequests:
    """The fetch/XHR calls a page has in flight - what an app is waiting on before it draws its
    controls. Attach before the page loads so its first calls are seen."""

    def __init__(self, page):
        self._started = {}
        page.on("request", self._on_start)
        page.on("requestfinished", self._on_end)
        page.on("requestfailed", self._on_end)

    def _on_start(self, request) -> None:
        if request.resource_type in ("fetch", "xhr"):
            self._started[request] = time.monotonic()

    def _on_end(self, request) -> None:
        self._started.pop(request, None)

    def busy(self) -> bool:
        now = time.monotonic()
        return any(now - started < LONG_LIVED_REQUEST_MS / 1000 for started in self._started.values())


_VISIBLE_CONTROLS_JS = _deep("""() => [...deepAll(
    'a[href], button, input, select, textarea, [role=button], [role=link], [role=menuitem], [role=tab]')]
  .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).length""")


async def _wait_for_content(page, pending: _PendingRequests, cap_ms: int = SETTLE_CAP) -> None:
    """Until the page's visible controls have stopped changing and no API call is in flight, or
    cap_ms has passed; never fails. A page that has drawn no control yet is still loading."""
    loop = asyncio.get_running_loop()
    end = loop.time() + cap_ms / 1000
    last, quiet_since = None, loop.time()
    while loop.time() < end:
        try:
            count = await page.evaluate(_VISIBLE_CONTROLS_JS)
        except Exception:
            count = None  # navigated mid-read; the next poll reads the new document
        now = loop.time()
        if count != last or pending.busy():
            last, quiet_since = count, now
        elif count and now - quiet_since >= SETTLE_QUIET_MS / 1000:
            return
        await asyncio.sleep(SETTLE_POLL_MS / 1000)


async def _find_login_form(page) -> bool:
    """Marks the page's sign-in form; waits for one to render first. False when there is none."""
    try:
        await page.locator('input[type="password"]').first.wait_for(
            state="visible", timeout=LOGIN_FORM_RENDER_TIMEOUT)
    except Exception:
        pass
    try:
        return bool(await page.evaluate(_MARK_LOGIN_FORM_JS))
    except Exception:
        return False


async def _reveal_login_form(page, hosted: bool) -> bool:
    """
    Opens a sign-in form that the page keeps behind a "Log in" / "Sign in" control.

    A site's front page is often a landing page or a usable signed-out app rather than a login
    screen: a marketing page whose "Sign In" opens the app's sign-in page in a new tab, or an app
    whose "Log in" opens a dialog while a help panel that opens on first visit covers the button.
    A link is followed in this same page so a new-tab target is not lost; a button is clicked once
    any open panel is closed.

    On a phone or tablet screen the control itself is commonly built only once a hamburger menu is
    opened, so it does not exist in the DOM at all until then -- confirmed live against
    wealthvista.io: sign-in succeeded on a desktop viewport but failed on a phone one with "no
    sign-in form was found", solely because the menu covering "Log In" was never opened first.
    """
    trigger = page.locator("a:visible, button:visible").filter(
        has_text=re.compile(_LOGIN_TRIGGER, re.IGNORECASE)).first
    opened_menu = None
    try:
        if not await trigger.count():
            opened_menu = await _open_phone_menu(page, set(), {"all": [], "valid": []})
            if not opened_menu or not await trigger.count():
                return False
        href = await trigger.evaluate("el => el.tagName === 'A' ? el.href : null")
        if href and not href.startswith("javascript:"):
            # The hosted server opens only public addresses, the same check every crawled page gets.
            if hosted and await validate_public_http_url(href):
                return False
            await _goto(page, href, timeout=30_000)
            await _settle(page)
        else:
            # Escape would close the phone menu just opened above, hiding the trigger again.
            if not opened_menu:
                await page.keyboard.press("Escape")
            try:
                await trigger.click(timeout=5_000)
            except Exception:
                await trigger.click(timeout=5_000, force=True)
    except Exception:
        return False
    return await _find_login_form(page)


def _dedup_key(url: str) -> str:
    """Key for the visited set. A bare origin and its rooted form are one page, and a fragment
    never identifies a distinct server-rendered page, so both must collapse — otherwise a
    redirect target or a self-link burns a second slot out of max_pages on the same page."""
    parsed = urlparse(url)
    return parsed._replace(path=parsed.path or "/", fragment="").geturl()

# Hosted pods serve many tenants: cap simultaneous headless-Chromium instances so N users
# crawling at once can't OOM the pod (memory is sized for ~this many browsers, see the Helm
# values). Waiting callers just queue on the semaphore; the MCP client's own request timeout
# is the backstop.
_CRAWL_SEMAPHORE = asyncio.Semaphore(max(1, settings.ahq_mcp_crawl_concurrency))


async def _extract_locators(page: Page) -> list[dict]:
    """
    Every visible interactive element, with its locator candidates ranked from most to least
    stable. Validation (below) keeps the first that matches exactly one element.

    Ranked because the first answer was often the wrong one to keep. A crawl of a signed-in app
    returned a generated id for the account menu (radix-:r11:, different on every load), a
    position for every row action (.../tbody[1]/tr[2]) and a chain of styling classes for icon
    buttons - each passed validation at capture time and failed at run time, until healing put a
    stable selector in their place. The candidates now prefer what does not change between loads.

    Clickable plain elements (React Native Web's controls) are captured too, as buttons, once
    _MARK_PRESSABLES_JS has marked them.
    """
    try:
        await page.evaluate(_MARK_PRESSABLES_JS, MAX_LOCATOR_TEXT)
    except Exception:
        pass
    return await page.evaluate(_deep(r"""(MAX_TEXT) => {
        // Generated by UI libraries per render: Radix (radix-:r11:), React useId (:r5:), MUI, Headless
        // UI, Ember, ExtJS, and ids carrying a counter or hash.
        const GENERATED_ID = /(:|^radix-|^mui-|^react-|^headlessui-|^rc[-_]|^ember\d|^ext-gen|^__|\d{3,}|[0-9a-f]{8,})/i;
        const stableId = id => !!id && !GENERATED_ID.test(id);
        // Styling-only classes: utility frameworks (Tailwind and the like), state, and hashed CSS modules.
        const UTILITY = /^(-?(m|p)[trblxy]?-|w-|h-|min-|max-|flex|grid|gap-|space-|items-|justify-|self-|place-|content-|order-|col-|row-|text-|font-|leading-|tracking-|truncate|whitespace|break-|bg-|from-|to-|via-|border|rounded|ring|shadow|outline|opacity|transition|duration|ease|delay|animate|cursor|select-|pointer-|overflow|z-|top-|left-|right-|bottom-|inset|relative|absolute|fixed|sticky|static|block|inline|hidden|visible|sr-only|underline|no-underline|uppercase|lowercase|capitalize|italic|antialiased|shrink|grow|basis-|object-|aspect-|fill-|stroke-|size-|line-clamp|is-|has-|active|disabled|selected|open|focus|hover|ng-|css-|sc-|jsx-)/i;
        const semanticClasses = el => (typeof el.className === 'string' ? el.className.trim().split(/\s+/) : [])
            .filter(c => c && !c.includes(':') && !c.includes('[') && !UTILITY.test(c) && !/\d{3,}|[0-9a-f]{6,}/i.test(c));

        const lit = s => s.indexOf("'") === -1 ? "'" + s + "'" : s.indexOf('"') === -1 ? '"' + s + '"'
            : "concat('" + s.split("'").join(`', "'", '`) + "')";
        const attr = (name, value) => '[' + name + '="' + value.replace(/\\/g, '\\\\').replace(/"/g, '\\"') + '"]';
        const clean = s => (s || '').replace(/\s+/g, ' ').trim();
        const tag = el => el.tagName.toLowerCase();

        // Positional path from the nearest ancestor with a stable id - never from the document root,
        // where one added wrapper shifts every index below it.
        const anchoredXPath = el => {
            if (stableId(el.id)) return `//*[@id="${el.id}"]`;
            // Inside a shadow root: the host's path, then the element's place among the root's children.
            // Not a working XPath (none reaches in), only a key that tells copies of a component apart.
            if (el.parentNode instanceof ShadowRoot) {
                let at = 0;
                for (const sib of el.parentNode.children) { if (sib === el) break; if (sib.tagName === el.tagName) at++; }
                return `${anchoredXPath(el.parentNode.host)}/#shadow-root/${tag(el)}[${at + 1}]`;
            }
            if (el === document.body || !el.parentNode || el.parentNode.nodeType !== 1) return '/html/body';
            let pos = 0;
            for (const sib of el.parentNode.children) {
                if (sib === el) break;
                if (sib.tagName === el.tagName) pos++;
            }
            return `${anchoredXPath(el.parentNode)}/${tag(el)}[${pos + 1}]`;
        };

        // A region an element is unique within when it is not unique on the page: its table row or
        // list item named by that row's leading text, or a dialog, navigation or labelled section.
        const scopes = el => {
            const out = [];
            const row = deepClosest(el, 'tr, li, [role="row"], [role="listitem"], article');
            if (row) {
                // The row's name is the first cell no other row shares - a type column such as
                // "Functional" is the same on every row, the bot's name is not.
                const cellsOf = r => [...r.querySelectorAll('td, th, [role="cell"], [role="gridcell"], a, span, p, h1, h2, h3, h4')]
                    .map(n => clean(n.textContent)).filter(t => t && t.length <= MAX_TEXT);
                const siblings = row.parentElement ? [...row.parentElement.children] : [row];
                const key = cellsOf(row).find(t => siblings.filter(r => cellsOf(r).includes(t)).length === 1) || '';
                if (key) {
                    const rowTag = row.getAttribute('role') ? `*[@role='${row.getAttribute('role')}']` : tag(row);
                    out.push(`//${rowTag}[.//*[normalize-space(.)=${lit(key)}]]`);
                }
            }
            const region = deepClosest(el, '[role="dialog"], [role="alertdialog"], dialog, nav, header, aside, form, [role="navigation"], [role="menu"], [role="tablist"], [role="toolbar"], section[aria-label]');
            if (region) {
                if (stableId(region.id)) out.push(`//*[@id="${region.id}"]`);
                else if (region.getAttribute('aria-label')) out.push(`//*[@aria-label=${lit(region.getAttribute('aria-label'))}]`);
                else if (region.getAttribute('role')) out.push(`//*[@role='${region.getAttribute('role')}']`);
                else out.push('//' + tag(region));
            }
            return out;
        };

        // What a form asks of a field, read from the page - never by submitting it: required by its
        // attribute or by the "*" by its label, the format it accepts, and a dropdown's choices.
        const FIELD_BOX = '.ant-form-item, .MuiFormControl-root, .form-group, .field, [class*="form-item"], [class*="FormItem"], [class*="form-field"]';
        const fieldRules = (el, t, label) => {
            if (!/^(input|select|textarea)$/.test(t) && !/^(combobox|textbox)$/.test(el.getAttribute('role') || '')) return null;
            const box = (deepClosest(el, FIELD_BOX) || (() => { let n = deepParent(el); for (let i = 0; n && i < 4; i++, n = deepParent(n)) { if (n.querySelector('label')) return n; } return null; })() || ownFieldBox(el));
            const boxLabel = box ? box.querySelector('label') : null;
            const marked = /\*\s*$|^\s*\*/.test(label || '') || /\*/.test(boxLabel ? boxLabel.textContent : '')
                || !!(box && box.querySelector('.ant-form-item-required, .required, [class*="field-required" i], label[class*="required" i], abbr[title="required" i], [aria-label="required" i]'));
            const rules = {};
            if (el.required || el.getAttribute('aria-required') === 'true' || marked) rules.required = true;
            if (el.getAttribute('pattern')) rules.pattern = el.getAttribute('pattern').slice(0, 100);
            if (el.maxLength > 0 && el.maxLength < 100000) rules.maxLength = el.maxLength;
            if (el.minLength > 0) rules.minLength = el.minLength;
            if (el.getAttribute('min')) rules.min = el.getAttribute('min');
            if (el.getAttribute('max')) rules.max = el.getAttribute('max');
            if (t === 'select') {
                const options = [...el.options].map(o => clean(o.textContent)).filter(o => o && o.length <= MAX_TEXT);
                if (options.length) rules.options = options.slice(0, 20);
            } else if (el.getAttribute('data-crawl-options')) {
                try { rules.options = JSON.parse(el.getAttribute('data-crawl-options')); } catch (e) {}
            }
            if (el.getAttribute('data-crawl-error')) rules.errorWhenEmpty = el.getAttribute('data-crawl-error');
            return Object.keys(rules).length ? rules : null;
        };
        // A control inside one row of a list (its Edit pencil, its Delete bin), as a locator for that
        // control in ANY row: the row is named by a "{row}" placeholder, filled with a record's name
        // when a test acts on the record it added. A menu's own items are not rows.
        const rowTemplate = (el, t) => {
            if (/^(input|select|textarea)$/.test(t)) return null;
            const row = deepClosest(el, 'tr, [role="row"], li, [role="listitem"]');
            if (!row || deepClosest(row, 'nav, header, [role="navigation"], [role="menu"], [role="menubar"], [role="tablist"]')) return null;
            const siblings = row.parentElement ? [...row.parentElement.children].filter(r => r.tagName === row.tagName) : [];
            if (siblings.length < 2) return null;
            // A row holds a record and its controls; an item that is only this control is a menu entry.
            if (clean(row.textContent) === clean(el.textContent)) return null;
            const own = el.getAttribute('aria-label') ? `//${t}[@aria-label=${lit(el.getAttribute('aria-label'))}]`
                : el.getAttribute('title') ? `//${t}[@title=${lit(el.getAttribute('title'))}]`
                : el.getAttribute('data-testid') ? `//${t}[@data-testid=${lit(el.getAttribute('data-testid'))}]`
                : (clean(el.textContent) && clean(el.textContent).length <= 40) ? `//${t}[normalize-space(.)=${lit(clean(el.textContent))}]`
                : null;
            if (!own) return null;
            const rowTag = row.getAttribute('role') ? `*[@role='${row.getAttribute('role')}']` : tag(row);
            return `//${rowTag}[.//*[normalize-space(.)={row}]]${own}`;
        };

        // A field's label the browser does not link to it: a component library that renders its own
        // input (an Ant Design select) drops the id the label's "for" points at. Read from the field's
        // own box only - the nearest one holding a label and no other field.
        const FIELD = 'input:not([type="hidden"]), select, textarea';
        const ownFieldBox = (el) => {
            for (let n = deepParent(el), i = 0; n && i < 6; n = deepParent(n), i++) {
                if (n.querySelectorAll(FIELD).length > 1) return null;
                if (n.querySelector('label')) return n;
            }
            return null;
        };
        const unlinkedLabel = (el, t) => {
            if (!/^(input|select|textarea)$/.test(t) || /^(checkbox|radio|hidden|submit|button|reset|file)$/i.test(el.type || '')) return '';
            const box = ownFieldBox(el);
            const text = box ? clean(box.querySelector('label').textContent) : '';
            return text && text.length <= MAX_TEXT ? text : '';
        };

        const elements = [];
        deepAll(
            'a, button, input, select, textarea, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [role="checkbox"], [role="combobox"], [onclick], [data-crawl-pressable]'
        ).forEach((el) => {
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) return;
            const t = tag(el);
            const text = clean(el.textContent);
            const firstLine = clean((el.innerText || '').split('\n').find(s => s.trim()) || '');
            const label = (el.labels && el.labels[0] ? clean(el.labels[0].textContent) : '') || unlinkedLabel(el, t);
            const candidates = [];
            const add = (locateBy, locatorValue, basis) => { if (locatorValue) candidates.push({ locateBy, locatorValue, basis }); };

            // 1. What the element declares about itself.
            if (stableId(el.id)) add('css', '#' + CSS.escape(el.id), 'id');
            for (const name of ['data-testid', 'data-test', 'data-cy', 'data-qa', 'name', 'aria-label', 'placeholder', 'title']) {
                const v = el.getAttribute(name);
                if (v && v.length <= 100 && !(name === 'name' && GENERATED_ID.test(v))) {
                    add('css', (name.startsWith('data-') || name === 'aria-label' || name === 'title' ? '' : t) + attr(name, v), name);
                }
            }
            // 2. A form field by the label the user reads next to it.
            if (label && label.length <= MAX_TEXT && /^(input|select|textarea)$/.test(t)) {
                if (el.labels && el.labels[0] && el.labels[0].htmlFor) add('xpath', `//*[@id=//label[normalize-space(.)=${lit(label)}]/@for]`, 'label');
                add('xpath', `//label[normalize-space(.)=${lit(label)}]//${t}`, 'label');
                add('xpath', `//label[normalize-space(.)=${lit(label)}]/following::${t}[1]`, 'label');
            }
            // 3. Its visible text - or the first line of it, for a control that shows several.
            const textKey = text && text.length <= MAX_TEXT ? text : (firstLine && firstLine.length <= MAX_TEXT ? firstLine : '');
            const textPath = textKey === text ? `//${t}[normalize-space(.)=${lit(text)}]`
                : textKey ? `//${t}[contains(normalize-space(.),${lit(textKey)})]` : null;
            if (textPath) add('xpath', textPath, 'text');
            // 4. The same, scoped to the row or region that makes it unique.
            const own = el.getAttribute('aria-label') ? `//${t}[@aria-label=${lit(el.getAttribute('aria-label'))}]`
                : textPath;
            if (own) for (const scope of scopes(el)) add('xpath', scope + own, 'scoped');
            // 5. Last resorts, both fragile: the meaningful classes, then a position.
            const classes = semanticClasses(el);
            if (classes.length) add('css', t + '.' + classes.map(c => CSS.escape(c)).join('.'), 'class');
            const positional = anchoredXPath(el);
            add('xpath', positional, 'position');
            // Inside a shadow root XPath finds nothing: Playwright selectors instead -- the element's own
            // CSS, scoped under its nearest named ancestor, by role and name, and last by position among
            // the CSS's matches (fragile, like a positional XPath).
            const inShadow = el.getRootNode() instanceof ShadowRoot;
            if (inShadow) {
                const own = candidates.filter(c => c.locateBy === 'css');
                candidates.length = 0;
                candidates.push(...own);
                const base = own.length ? own[0].locatorValue : t;
                for (let a = deepParent(el); a && a !== document.body; a = deepParent(a)) {
                    const anchor = stableId(a.id) ? '#' + CSS.escape(a.id)
                        : a.getAttribute('data-testid') ? attr('data-testid', a.getAttribute('data-testid'))
                        : a.getAttribute('aria-label') ? attr('aria-label', a.getAttribute('aria-label')) : null;
                    if (anchor) { add('css', anchor + ' >> ' + base, 'scoped'); break; }
                }
                const role = el.getAttribute('role') || (t === 'a' && el.hasAttribute('href') ? 'link'
                    : t === 'button' || /^(submit|button|reset)$/i.test(el.getAttribute('type') || '') ? 'button' : null);
                const name = clean(el.getAttribute('aria-label') || el.innerText || slottedText(el));
                if (role && name && name.length <= MAX_TEXT) add('css', `role=${role}[name=${JSON.stringify(name)}]`, 'role');
                const matches = locatorOrder(base);
                if (matches.length > 1 && matches.includes(el)) add('css', base + ' >> nth=' + matches.indexOf(el), 'position');
            }

            elements.push({
                // A pressable <div> is a button to whoever reads this; its locators still name the real tag.
                tag: el.hasAttribute('data-crawl-pressable') ? 'button' : t,
                type: el.getAttribute('type') || null,
                // innerText is what the user SEES, after CSS. textContent is what a text-based
                // locator has to match. They differ whenever text-transform is in play — an
                // antd/Tailwind sidebar reading "Test Management" in the DOM renders as
                // "TEST MANAGEMENT", and a locator written against the rendered string matches
                // nothing. Both are returned so the caller can pick, and textTransform names
                // the reason when they disagree.
                // A checkbox's or radio's value is "on" unless set: never what it is called.
                text: (el.innerText || (/^(checkbox|radio)$/i.test(el.type || '') ? '' : el.value) || slottedText(el) || '').trim().slice(0, 100),
                textContent: (el.textContent || '').trim().slice(0, 100),
                textTransform: (function () {
                    var tt = getComputedStyle(el).textTransform;
                    return (tt && tt !== 'none') ? tt : null;
                })(),
                ariaLabel: el.getAttribute('aria-label') || null,
                title: el.getAttribute('title') || null,
                // Where a link really goes (absolute; "mailto:"/"tel:" kept as written), so a test can
                // check the page it opens instead of guessing from the link's text. A button wrapped in a
                // link goes where the link goes.
                href: (function () {
                    var a = deepClosest(el, 'a[href]');
                    return a && a.getAttribute('href') ? a.href : null;
                })(),
                placeholder: el.getAttribute('placeholder') || null,
                label: label || null,
                inDialog: !!deepClosest(el, '[role="dialog"],[role="alertdialog"],[aria-modal="true"],dialog[open]'),
                id: el.id || null,
                name: el.getAttribute('name') || null,
                // Kept as the raw position for de-duplication across menu expansions.
                xpath: positional,
                ...(inShadow ? { inShadow: true } : {}),
                candidates: candidates,
                ...(function () { const r = fieldRules(el, t, label); return r ? { rules: r } : {}; })(),
                ...(function () { const r = rowTemplate(el, t); return r ? { rowTemplate: r } : {}; })(),
            });
        });
        return elements;
    }"""), MAX_LOCATOR_TEXT)


async def _count_matches(page: Page, selector: str, *, is_xpath: bool = False) -> int:
    try:
        return await page.locator(f"xpath={selector}" if is_xpath else selector).count()
    except Exception:
        return 0


# Counts every candidate selector in one round trip. Playwright's own count() is one browser call per
# selector: a large storefront home page (~360 elements, several candidates each) spent ~100 s on
# them and the crawl's whole budget on its first page, so the listing pages behind it were never
# reached. CSS is counted in the document and every open shadow root, as Playwright's CSS reaches
# into them (XPath does not, in either). Null for a selector the browser's own engines can't run (a
# Playwright-only form), which falls back to count().
_BATCH_COUNT_JS = """
(selectors) => {
  const roots = [document];
  for (let i = 0; i < roots.length; i++) {
    roots[i].querySelectorAll('*').forEach(e => { if (e.shadowRoot) roots.push(e.shadowRoot); });
  }
  return selectors.map(([value, isXpath]) => {
    try {
      if (isXpath) {
        return document.evaluate(value, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null).snapshotLength;
      }
      let n = 0;
      for (const root of roots) { n += root.querySelectorAll(value).length; }
      return n;
    } catch (e) {
      return null;
    }
  });
}
"""


async def _batch_counts(page: Page, locators: list[dict]) -> dict:
    """(selector, is_xpath) -> match count for every candidate, from one browser call; {} if it can't."""
    keys = list(dict.fromkeys((c["locatorValue"], c["locateBy"] == "xpath")
                              for loc in locators for c in (loc.get("candidates") or [])))
    if not keys:
        return {}
    try:
        counts = await page.evaluate(_BATCH_COUNT_JS, [list(k) for k in keys])
    except Exception:
        return {}
    if counts is None:
        return {}
    return {k: c for k, c in zip(keys, counts) if c is not None}


# Validated per chunk when a page has a deadline, so the check stops when the page's time is spent.
VALIDATION_CHUNK = 10


CHOICE_TYPES = ("radio", "checkbox")
# More radios and checkboxes than this on one page are a product grid's swatches, not a form.
MANY_CHOICES = 20


def _validation_priority(loc: dict, label_counts: dict, many_choices: bool = False) -> tuple:
    """Fields, then buttons, then navigation, then radios and checkboxes, then other links; a label
    repeated across the page (a product grid's "+7 Shades" on every card) last, since one of its
    copies serves a test. A storefront's colour swatches are radios with labels of their own
    ("01 Bare Affair"): ranked as fields they took the whole budget and left the page no menu."""
    tag = (loc.get("tag") or "").lower()
    choice = tag == "input" and (loc.get("type") or "").lower() in CHOICE_TYPES
    in_nav = any(region in (loc.get("xpath") or "").lower() for region in ("/nav", "/header", "/aside"))
    if choice:
        kind = 4 if many_choices else 3
    else:
        kind = 0 if tag in ("input", "select", "textarea") else 1 if tag == "button" or loc.get("role") == "button" else \
            2 if in_nav else 3
    label = (loc.get("text") or loc.get("ariaLabel") or "").strip().lower()
    return (1 if label and label_counts.get(label, 0) > 3 else 0, kind)


# What a locator rests on, from most to least likely to survive a release.
_FRAGILE_BASES = {"class", "position"}
MAX_STRATEGIES = 4


async def _validate_locators(page: Page, locators: list[dict], deadline: float = None) -> list[dict]:
    """Keep locators that resolve to EXACTLY ONE element, with every candidate that does, ranked.

    Matching at all is not the bar. The extractor falls back to a bare tag selector whenever an
    element has no id and no usable class — every footer link on saucedemo.com comes back as
    css "a" — and a `count() > 0` check accepts that happily. A step built from it acts on the
    first link on the page rather than the intended element, while the crawl reports a 100%
    resolution rate, so the failure is silent in both directions.

    The first unique candidate becomes `preferred`, and the next unique ones are kept in
    `strategies` as fallbacks. A locator resting only on styling classes or a position is marked
    `fragile`, so whoever saves it knows it is the one most likely to need healing.
    """
    valid = []
    if deadline is None:
        counts = await _batch_counts(page, locators)
    else:
        # A large page (a storefront home: ~400 elements, most behind text XPaths that each scan the
        # whole DOM) took ~100 s here, longer than the crawl's budget, so no page after it was ever
        # reached. Most useful elements first, in chunks, until this page's share of the budget is spent.
        label_counts = {}
        for loc in locators:
            label = (loc.get("text") or loc.get("ariaLabel") or "").strip().lower()
            if label:
                label_counts[label] = label_counts.get(label, 0) + 1
        page_order = {id(loc): i for i, loc in enumerate(locators)}
        many_choices = sum(1 for loc in locators if (loc.get("tag") or "").lower() == "input"
                           and (loc.get("type") or "").lower() in CHOICE_TYPES) > MANY_CHOICES
        locators = sorted(locators, key=lambda loc: _validation_priority(loc, label_counts, many_choices))
        loop = asyncio.get_running_loop()
        counts, checked = {}, 0
        while checked < len(locators) and loop.time() < deadline:
            counts.update(await _batch_counts(page, locators[checked:checked + VALIDATION_CHUNK]))
            checked += VALIDATION_CHUNK
        locators = sorted(locators[:checked], key=lambda loc: page_order[id(loc)])
    for loc in locators:
        unique = []
        for candidate in loc.pop("candidates", None) or []:
            is_xpath = candidate["locateBy"] == "xpath"
            if any(c["locatorValue"] == candidate["locatorValue"] for c in unique):
                continue
            count = counts.get((candidate["locatorValue"], is_xpath))
            if count is None:
                count = await _count_matches(page, candidate["locatorValue"], is_xpath=is_xpath)
            if count == 1:
                unique.append(candidate)
                if len(unique) >= MAX_STRATEGIES:
                    break
        if not unique:
            # No candidate identifies one element; reporting it as a captured locator would hand
            # the caller a selector that silently acts on the wrong thing.
            continue
        best = unique[0]
        positional = loc.get("xpath")
        loc["preferred"] = best["locateBy"]
        loc["strategies"] = [{"locateBy": c["locateBy"], "locatorValue": c["locatorValue"], "basis": c["basis"]}
                             for c in unique]
        loc["css"] = next((c["locatorValue"] for c in unique if c["locateBy"] == "css"), None)
        loc["xpath"] = next((c["locatorValue"] for c in unique if c["locateBy"] == "xpath"), None)
        if positional and positional != loc["xpath"] and not loc.get("inShadow"):
            loc["positionalXpath"] = positional
        if loc["css"] is None:
            # Explicit so a caller assembling locationStrategies never promotes it to primary.
            loc["cssAmbiguous"] = True
        if best["basis"] in _FRAGILE_BASES:
            loc["fragile"] = True
        valid.append(loc)
    return valid


async def crawl_url(url: str, credentials: dict = None, max_pages: int = MAX_PAGES,
                    hosted: bool = False, follow_links: bool = True, open_by_clicking: list = None,
                    login_url: str = None, open_each: list = None, time_budget_s: int = None,
                    prefer_paths: list = None, device: str = None, open_create_forms: int = 0) -> dict:
    """time_budget_s: how long the caller waits for this crawl, counted from now - time spent
    waiting for a free browser included. The crawl returns what it captured inside it rather than
    run past it, so a caller that gives up at its own deadline never loses every page. Capped at the
    server's own crawl budget.
    device: "phone" or "tablet" crawls with that screen (size, touch, mobile browser); anything else, the desktop."""
    # A caller's budget starts now, before the semaphore: time queued behind other crawls is time it
    # is waiting too. Without one, the server's budget starts once a browser is free, as it always has.
    caller_deadline = (asyncio.get_running_loop().time() + _budget_seconds(time_budget_s)
                       if time_budget_s else None)
    max_pages = max(1, min(int(max_pages or MAX_PAGES), MAX_PAGES_LIMIT))
    if hosted:
        # SSRF guard (Slice 9j): a hosted crawl runs INSIDE the cluster, so a crafted URL
        # (or a same-domain link found while crawling) must never reach private/metadata
        # addresses. Checked here for the entry URL and again on every dequeued URL below —
        # per-navigation DNS re-resolution is the guard; the rebinding TOCTOU window between
        # check and goto is a documented accepted residual risk (Playwright can't pin IPs).
        blocked = await validate_public_http_url(url) or (login_url and await validate_public_http_url(login_url))
        if blocked:
            return {"error": blocked}

    site = _log_url(url)
    asked_at = time.monotonic()
    _crawl_log(f"{site}: asked for, up to {max_pages} pages, sign-in {'yes' if credentials else 'no'}"
               + (f", {device} screen" if device in DEVICES else ""))
    async with _CRAWL_SEMAPHORE:
        _crawl_log(f"{site}: started after {time.monotonic() - asked_at:.0f}s waiting for a browser")
        deadline = caller_deadline or asyncio.get_running_loop().time() + settings.ahq_mcp_crawl_time_budget_s
        if asyncio.get_running_loop().time() > deadline - MIN_PAGE_TIME_S:
            _crawl_log(f"{site}: no time left after waiting for a browser")
            return {"error": "Every crawl browser was busy for the whole time this crawl was given, so no page "
                             "was opened.",
                    "transient": True, "retry_note": "Try the same crawl again in a minute."}
        progress: dict = {}
        crawl = _crawl(url, credentials, max_pages, hosted, follow_links, open_by_clicking, login_url,
                       open_each, deadline, prefer_paths, share_time=bool(time_budget_s or prefer_paths),
                       progress=progress, device=device, open_create_forms=open_create_forms)
        try:
            if caller_deadline is None:
                result = await crawl
            else:
                # A caller with a budget gets the pages finished in it even when one page hangs: the
                # crawl only starts a page with time left, but that page can run far past the budget,
                # and the caller then gave up on the whole crawl - every finished page lost with it.
                left = max(1.0, deadline - asyncio.get_running_loop().time() - RETURN_MARGIN_S)
                try:
                    result = await asyncio.wait_for(crawl, timeout=left)
                except asyncio.TimeoutError:
                    result = _partial_result(progress, round(left))
                    _crawl_log(f"{site}: out of time after {time.monotonic() - asked_at:.0f}s, "
                               f"returning {len(progress.get('pages', []))} page(s) captured so far")
                    return result
            pages = result.get("pages", []) if isinstance(result, dict) else []
            _crawl_log(f"{site}: finished in {time.monotonic() - asked_at:.0f}s, "
                       f"{len([p for p in pages if 'error' not in p])} page(s) captured, "
                       f"{len([p for p in pages if 'error' in p])} failed"
                       + (f", error: {result['error']}" if isinstance(result, dict) and result.get("error") else ""))
            return result
        except _GotoFailed as failed:
            # The sign-in page itself never loaded, so nothing behind it could be reached.
            _crawl_log(f"{site}: sign-in page never loaded: {failed}")
            return {"error": str(failed), "transient": True,
                    "retry_note": "The site did not respond, which is usually brief - try the same crawl again."}
        except BaseException as e:
            _crawl_log(f"{site}: failed after {time.monotonic() - asked_at:.0f}s: {type(e).__name__}: {e}")
            raise


def _log_url(url: str) -> str:
    """Host and path only: a query string can carry a token, and logs are read by more people."""
    parsed = urlparse(url or "")
    return f"{parsed.netloc}{parsed.path}" or str(url)


# Dialogs and panels open over the page on arrival - a welcome tour, a help panel, a cookie banner.
# Each is reported with its close control's label, if it has one.
_OPEN_OVERLAYS_JS = _deep(r"""() => {
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const closer = /^(\u00d7|x|close|dismiss|got it|skip|skip tour|no thanks|maybe later|ok|accept|accept all)$/i;
  return [...deepAll('[role=dialog],[role=alertdialog],[aria-modal="true"],dialog[open]')]
    .filter(shown).map(e => {
      const label = e.getAttribute('aria-labelledby');
      const title = ((label && e.getRootNode().getElementById(label)?.innerText) ||
                     e.querySelector('h1,h2,h3,h4')?.innerText || '').trim().split('\n')[0].slice(0, 80);
      const close = [...e.querySelectorAll('button,[role=button],a')].filter(shown).find(b =>
        /close|dismiss/i.test(b.getAttribute('aria-label') || '') || closer.test((b.innerText || '').trim()));
      return { title, close: close ? ((close.innerText || '').trim() || close.getAttribute('aria-label')) : null };
    });
}""")


def _overlay_watch_left(loaded_at: float) -> int:
    """What is left of the overlay watch, counted from the page load: an overlay opens a moment
    after the load (one measured at 2.3 s), and the wait for the controls already covered part of it.
    The window ends no earlier after the load than the fixed one-second pause plus the full watch did."""
    elapsed_ms = int((asyncio.get_running_loop().time() - loaded_at) * 1000)
    return max(0, OVERLAY_WATCH_FROM_LOAD_MS - elapsed_ms)


# s before the caller's budget ends that a crawl still running is stopped and its finished pages returned: the
# caller stops waiting at its budget, so pages handed back after it are never read.
RETURN_MARGIN_S = 5


def _partial_result(progress: dict, waited_s: int) -> dict:
    """The pages a crawl finished before it was stopped past its budget, as a normal result."""
    pages = progress.get("pages", [])
    result = {
        "pages_crawled": len([p for p in pages if "error" not in p]),
        "total_locators": sum(p.get("total_valid", 0) for p in pages),
        "pages": pages,
        "not_crawled_note": (f"The crawl was stopped {waited_s}s in, at its time limit, while a page was "
                             "still loading; these are the pages it had finished."),
    }
    auth = progress.get("auth")
    if auth is not None:
        if auth["succeeded"] and auth["detail"] is None:
            auth["detail"] = "signed in and reached the authenticated area"
        result["auth"] = auth
    return result


def _budget_seconds(time_budget_s) -> int:
    """The caller's budget, within [MIN_PAGE_TIME_S, the server's crawl budget]; the server's own
    budget when none (or nonsense) is given."""
    ceiling = settings.ahq_mcp_crawl_time_budget_s
    try:
        asked = int(time_budget_s)
    except (TypeError, ValueError):
        return ceiling
    return max(MIN_PAGE_TIME_S, min(asked, ceiling)) if asked > 0 else ceiling


async def _dismiss_overlays(page, watch_ms: int = OVERLAY_WAIT_STEPS * 500) -> list:
    """
    Closes whatever is open over the page on arrival and reports how, so a test of the page can do
    the same first. A help panel that opens on a first visit covered the sidebar of a signed-in
    app: every click a generated script made landed on the panel, and the run failed on a step that
    looked correct. Escape is tried first, then the overlay's own close control.
    """
    # These typically open a moment after the page has loaded (one measured at 2.3 s), later than
    # the capture would otherwise start, so watch for one briefly before concluding there is none.
    # A caller that has already waited out part of that window since the load passes what is left;
    # the page is always checked at least once.
    overlays = []
    try:
        for step in range(max(1, -(-watch_ms // 500))):
            overlays = await page.evaluate(_OPEN_OVERLAYS_JS)
            if overlays or (step + 1) * 500 >= watch_ms:
                break
            await page.wait_for_timeout(500)
    except Exception:
        return []
    found = []
    for overlay in overlays[:3]:
        closed_with = None
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(500)
            if len(await page.evaluate(_OPEN_OVERLAYS_JS)) < len(overlays):
                closed_with = "Press key ESCAPE"
            elif overlay.get("close"):
                await page.get_by_role("button", name=overlay["close"]).first.click(timeout=3_000)
                await page.wait_for_timeout(500)
                if len(await page.evaluate(_OPEN_OVERLAYS_JS)) < len(overlays):
                    closed_with = f'Click "{overlay["close"]}"'
        except Exception:
            pass
        found.append({"title": overlay.get("title") or "untitled dialog",
                      "closes_with": closed_with or "could not be closed automatically"})
        overlays = await page.evaluate(_OPEN_OVERLAYS_JS)
        if not overlays:
            break
    return found


FORM_PROBE_MAX_DROPDOWNS = 6
FORM_PROBE_WAIT_MS = 400
FORM_PROBE_BUDGET_S = 5  # per page: a crawl's pages share one time budget
# A form that makes a record: one with a required field. A list's search and filter bar has none, and
# opening each of its dropdowns only spent the crawl's time (27 s -> 45 s on an HR app's employee list).
_HAS_DATA_FORM_JS = _deep(r"""() => [...deepAll('form, [role="dialog"]')].some(f =>
  f.querySelector('[required], [aria-required="true"], .ant-form-item-required, .required')
  || [...f.querySelectorAll('label')].some(l => /\*/.test(l.textContent || '')))""")
# The dropdowns of a form or dialog that draw their own list (antd, MUI, react-select): the choices
# exist only while it is open.
_FORM_DROPDOWNS = ('form [role="combobox"], [role="dialog"] [role="combobox"], '
                   'form [aria-haspopup="listbox"], [role="dialog"] [aria-haspopup="listbox"]')
_OPEN_OPTIONS_JS = _deep(r"""(MAX) => [...deepAll('[role="option"]')]
    .filter(o => { const r = o.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
    .map(o => (o.innerText || o.textContent || '').replace(/\s+/g, ' ').trim())
    .filter(t => t && t.length <= MAX).slice(0, 20)""")
# Each empty required field of a form is focused and left, typing nothing, so a form that checks a
# field when it is left shows its own message ("Name is required"). The message is put on the field
# for the capture to read.
_TOUCH_REQUIRED_JS = _deep(r"""() => {
  const BOX = '.ant-form-item, .MuiFormControl-root, .form-group, .field, [class*="form-item"], [class*="FormItem"], [class*="form-field"]';
  const ERRORS = '[role="alert"], .ant-form-item-explain-error, .MuiFormHelperText-root.Mui-error, .invalid-feedback, .error-message, .field-error, [class*="error"]:not(input):not(textarea):not(select)';
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const fields = [...deepAll('form input, form textarea, [role="dialog"] input, [role="dialog"] textarea')].filter(el => {
    if (/^(hidden|checkbox|radio|file|submit|button|image|reset|password)$/i.test(el.type) || el.value) return false;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return false;
    const box = (deepClosest(el, BOX) || (() => { let n = deepParent(el); for (let i = 0; n && i < 4; i++, n = deepParent(n)) { if (n.querySelector('label')) return n; } return null; })());
    const label = (el.labels && el.labels[0] ? el.labels[0].textContent : '') + (box && box.querySelector('label') ? box.querySelector('label').textContent : '');
    return el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(label)
      || !!(box && box.querySelector('.ant-form-item-required, .required, [class*="field-required" i], label[class*="required" i]'));
  }).slice(0, 15);
  const messageOf = el => {
    const ids = (el.getAttribute('aria-describedby') || '') + ' ' + (el.getAttribute('aria-errormessage') || '');
    const described = ids.split(/\s+/).filter(Boolean).map(id => el.getRootNode().getElementById(id)).filter(Boolean)
      .map(n => clean(n.textContent)).filter(Boolean).join(' ');
    const box = (deepClosest(el, BOX) || (() => { let n = deepParent(el); for (let i = 0; n && i < 4; i++, n = deepParent(n)) { if (n.querySelector('label')) return n; } return null; })());
    const shown = box ? [...box.querySelectorAll(ERRORS)].map(n => clean(n.textContent)).filter(t => t && t.length <= 120).join(' ') : '';
    return clean(described + ' ' + shown);
  };
  const before = fields.map(messageOf);
  for (const el of fields) { try { el.focus(); el.blur(); } catch (e) {} }
  return { count: fields.length, before };
}""")
_READ_REQUIRED_MESSAGES_JS = _deep(r"""(before) => {
  const BOX = '.ant-form-item, .MuiFormControl-root, .form-group, .field, [class*="form-item"], [class*="FormItem"], [class*="form-field"]';
  const ERRORS = '[role="alert"], .ant-form-item-explain-error, .MuiFormHelperText-root.Mui-error, .invalid-feedback, .error-message, .field-error, [class*="error"]:not(input):not(textarea):not(select)';
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const fields = [...deepAll('form input, form textarea, [role="dialog"] input, [role="dialog"] textarea')].filter(el => {
    if (/^(hidden|checkbox|radio|file|submit|button|image|reset|password)$/i.test(el.type) || el.value) return false;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return false;
    const box = (deepClosest(el, BOX) || (() => { let n = deepParent(el); for (let i = 0; n && i < 4; i++, n = deepParent(n)) { if (n.querySelector('label')) return n; } return null; })());
    const label = (el.labels && el.labels[0] ? el.labels[0].textContent : '') + (box && box.querySelector('label') ? box.querySelector('label').textContent : '');
    return el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(label)
      || !!(box && box.querySelector('.ant-form-item-required, .required, [class*="field-required" i], label[class*="required" i]'));
  }).slice(0, 15);
  let found = 0;
  fields.forEach((el, i) => {
    const ids = (el.getAttribute('aria-describedby') || '') + ' ' + (el.getAttribute('aria-errormessage') || '');
    const described = ids.split(/\s+/).filter(Boolean).map(id => el.getRootNode().getElementById(id)).filter(Boolean)
      .map(n => clean(n.textContent)).filter(Boolean).join(' ');
    const box = (deepClosest(el, BOX) || (() => { let n = deepParent(el); for (let i = 0; n && i < 4; i++, n = deepParent(n)) { if (n.querySelector('label')) return n; } return null; })());
    const shown = box ? [...box.querySelectorAll(ERRORS)].map(n => clean(n.textContent)).filter(t => t && t.length <= 120).join(' ') : '';
    const now = clean(described + ' ' + shown);
    // Only a message the leaving brought up: helper text that was always there is not an error.
    if (now && now !== (before[i] || '') && now.length <= 160) { el.setAttribute('data-crawl-error', now); found++; }
  });
  return found;
}""")


async def _probe_form(page, opened: bool = False) -> dict:
    """What a form on the page asks for, read without submitting it: each self-drawn dropdown's
    choices (opened, read and closed) and the message each empty required
    field shows once it is left. Nothing is typed, chosen, saved or submitted, so the app's data is
    never changed. Best-effort: whatever fails here only leaves that detail out of the capture."""
    found = {"dropdowns_read": 0, "required_messages": 0}
    try:
        # A page opened to show a form (an Add dialog) is read; any other page only when it holds a form
        # with a required field - never a list's search and filter bar.
        if not await page.evaluate(_HAS_DATA_FORM_JS) and not (opened and await page.locator("form, [role=dialog]").count()):
            return found
    except Exception:
        return found
    loop = asyncio.get_running_loop()
    stop_at = loop.time() + FORM_PROBE_BUDGET_S
    try:
        dropdowns = page.locator(_FORM_DROPDOWNS)
        for index in range(min(await dropdowns.count(), FORM_PROBE_MAX_DROPDOWNS)):
            if loop.time() > stop_at:
                break
            dropdown = dropdowns.nth(index)
            try:
                if not await dropdown.is_visible() or await dropdown.get_attribute("data-crawl-options"):
                    continue
                await dropdown.click(timeout=1_000)
                await page.wait_for_timeout(FORM_PROBE_WAIT_MS)
                options = await page.evaluate(_OPEN_OPTIONS_JS, MAX_LOCATOR_TEXT)
                # Escape closes the list without choosing. Inside a dialog it can close the dialog too, so
                # there Tab leaves the list instead (some lists take the highlighted choice on Tab - a
                # value in the open form only, never saved).
                in_dialog = await dropdown.evaluate(_deep(
                    "el => !!deepClosest(el, '[role=dialog], [role=alertdialog], [aria-modal=true], dialog')"))
                await page.keyboard.press("Tab" if in_dialog else "Escape")
                await page.wait_for_timeout(150)
                if options:
                    await dropdown.evaluate("(el, o) => el.setAttribute('data-crawl-options', JSON.stringify(o))", options)
                    found["dropdowns_read"] += 1
            except Exception:
                continue
    except Exception:
        pass
    try:
        touched = await page.evaluate(_TOUCH_REQUIRED_JS)
        if touched.get("count"):
            await page.wait_for_timeout(FORM_PROBE_WAIT_MS)
            found["required_messages"] = await page.evaluate(_READ_REQUIRED_MESSAGES_JS, touched.get("before") or [])
    except Exception:
        pass
    return found


async def _capture_page(page, final_url: str = None, opened: bool = False,
                        overlay_watch_ms: int = OVERLAY_WAIT_STEPS * 500, deadline: float = None) -> dict:
    """One page's locator harvest, in the shape the tool returns per page.

    `final_url` reports where we actually landed rather than where we asked to go: add_locators
    upserts by page URL, so a redirect (http->https, "/" -> "/home", auth bounce) would otherwise
    file the captured locators under a URL that no longer serves them.
    """
    # A page opened by clicking holds the dialog or menu that was asked for: closing overlays would
    # close it, and expanding navigation would click away from it.
    overlays = [] if opened else await _dismiss_overlays(page, overlay_watch_ms)
    # Before the harvest, so each field's choices and required message are read along with it.
    probed = await _probe_form(page, opened)
    locators = await _extract_locators(page)
    # Taken before validation, which replaces each raw position with the chosen locator.
    seen = {(loc.get("xpath"), loc.get("text")) for loc in locators}
    # The deadline only when there is one: a page without one is checked exactly as before.
    bounded = {} if deadline is None else {"deadline": deadline}
    valid_locators = await _validate_locators(page, locators, **bounded)
    revealed, opened_menus = ({"all": [], "valid": []}, 0) if opened else await _expand_navigation(page, seen, **bounded)
    locators += revealed["all"]
    valid_locators += revealed["valid"]
    total, valid = len(locators), len(valid_locators)
    resolution_rate = round(valid / total, 2) if total > 0 else 0.0
    not_found = await _looks_not_found(page, valid)
    return {
        **({"not_found": True,
            "not_found_note": ("This URL shows a not-found page, so nothing on it belongs to the app. Do not save "
                               "this page or its elements. Reach the real page by clicking through from where the user "
                               "starts - crawl the home page with open_by_clicking set to the link's text, e.g. "
                               "[\"Test Bots\"] - and use the URL that crawl reports.")} if not_found else {}),
        "url": final_url or page.url,
        "title": await page.title(),
        "locators": valid_locators,
        "total_found": total,
        "total_valid": valid,
        "resolution_rate": resolution_rate,
        "passes_threshold": resolution_rate >= 0.80,
        "menus_expanded": opened_menus,
        **({"form_probe": probed} if any(probed.values()) else {}),
        **({"overlays_on_arrival": overlays,
            "overlay_note": ("These were open over the page when it loaded and would block every click "
                             "behind them. A test of this page must close them first with the "
                             "closes_with step, right after the page loads.")} if overlays else {}),
    }


_NOT_FOUND_JS = _deep(r"""() => {
    const text = (deepText() || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const title = (document.title || '').toLowerCase();
    return { text: text.slice(0, 400), title, length: text.length };
}""")


async def _looks_not_found(page, valid_count: int) -> bool:
    """
    A page that is the app's not-found screen. A made-up URL (/test-bots for /bots) loads one that
    says only "Return to Home"; crawled as if it were the page, every element the test needed was
    missing and the script was saved without them.
    """
    try:
        info = await page.evaluate(_NOT_FOUND_JS)
    except Exception:
        return False
    text, title = info.get("text", ""), info.get("title", "")
    signals = ("404", "not found", "page not found", "doesn't exist", "does not exist", "return to home", "go back home")
    if any(s in title for s in ("404", "not found")):
        return True
    return info.get("length", 0) < 400 and any(s in text for s in signals)


async def _expand_navigation(page, seen: set, deadline: float = None) -> tuple[dict, int]:
    """
    Open every collapsed menu group and flyout in the page's navigation, one at a time,
    capturing what each reveals.

    A collapsed antd submenu renders its items at zero size and a flyout mounts its items only
    once opened, so a capture of the page as loaded misses most of a sidebar - every module under
    a closed group. Each batch is validated straight after its click: a flyout closes when the
    next one opens, so validating at the end would find its items gone. A click that navigates
    instead of expanding is undone, so the capture stays on the page it describes.
    """
    revealed = {"all": [], "valid": []}
    opened = 0
    start_url = page.url
    loop = asyncio.get_running_loop()
    phone_menu = await _open_phone_menu(page, seen, revealed, deadline)
    opened += 1 if phone_menu else 0
    for _ in range(MAX_MENU_EXPANSIONS):
        if deadline is not None and loop.time() >= deadline:
            break
        # A handle, not a locator: a locator re-resolves on every use, so once this element is
        # marked it would quietly point at the NEXT collapsed menu and click that one instead.
        try:
            trigger = await page.query_selector(COLLAPSED_MENU_SELECTOR)
        except Exception:
            # A page that cannot be queried still gets the capture it already has.
            break
        if trigger is None:
            break
        try:
            await trigger.evaluate("el => el.setAttribute('data-crawl-expanded', 'true')")
            if not await trigger.is_visible():
                continue
            # What a test must click to see what this reveals: an account menu's items are not on
            # the page until it is opened, and a check of one without that click fails every run.
            opener = await trigger.evaluate(
                "el => (el.getAttribute('aria-label') || el.innerText || '').trim().split(/\\s*\\n/)[0].slice(0, 60)")
            await trigger.click(timeout=3_000)
            await page.wait_for_timeout(400)
        except Exception:
            continue
        if page.url != start_url:
            try:
                await page.go_back(wait_until="domcontentloaded")
                await page.wait_for_timeout(500)
            except Exception:
                break
            continue
        opened += 1
        fresh = [loc for loc in await _extract_locators(page)
                 if (loc.get("xpath"), loc.get("text")) not in seen]
        for loc in fresh:
            seen.add((loc.get("xpath"), loc.get("text")))
            if opener:
                loc["openedBy"] = opener
        revealed["all"] += fresh
        revealed["valid"] += await _validate_locators(page, fresh, **({} if deadline is None else {"deadline": deadline}))
    if phone_menu:
        await _close_phone_menu(page, phone_menu)
    return revealed, opened


# A phone or tablet layout hides the app's navigation behind a menu button, and often builds the menu only once
# it is opened: until then the page holds no link to any other page, and the crawl stopped at the first one.
PHONE_MENU_MAX_WIDTH = 1024  # px: wider than this is a desktop layout, its navigation already shown
PHONE_MENU_TOP = 160  # px: the menu button sits in the top bar
_PHONE_MENU_BUTTON_JS = _deep(r"""(TOP) => {
  const NAMED = /\b(menu|navigation|nav|sidebar|drawer|hamburger)\b|☰|≡/i;
  const seen = new Set();
  const pick = [];
  for (const el of deepAll('button, [role="button"], a:not([href]), [aria-controls], [aria-haspopup]')) {
    if (seen.has(el) || deepClosest(el, 'form, [role="dialog"]')) continue;
    seen.add(el);
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || r.top > TOP || r.width > 96) continue;
    const name = [el.getAttribute('aria-label'), el.getAttribute('title'), el.innerText,
                  el.getAttribute('data-testid'), el.id, typeof el.className === 'string' ? el.className : '']
      .filter(Boolean).join(' ').replace(/\s+/g, ' ').trim();
    const named = NAMED.test(name);
    const iconOnly = !(el.innerText || '').trim() && !!el.querySelector('svg, img, i, span');
    const opens = el.getAttribute('aria-expanded') === 'false' || el.hasAttribute('aria-haspopup');
    if (!named && !(iconOnly && opens)) continue;
    pick.push({ el, score: (named ? 2 : 0) + (opens ? 1 : 0) });
  }
  pick.sort((a, b) => b.score - a.score);
  if (!pick.length) return null;
  const el = pick[0].el;
  el.setAttribute('data-crawl-phone-menu', 'true');
  return (el.getAttribute('aria-label') || el.getAttribute('title') || (el.innerText || '').trim() || 'Menu').slice(0, 60);
}""")


async def _open_phone_menu(page, seen: set, revealed: dict, deadline: float = None):
    """On a phone or tablet screen, opens the menu button in the top bar and captures what its menu holds, each item
    marked as opened by it (a test taps it first). Its label when opened, else None; closed by _close_phone_menu."""
    # Unknown screen size (a page with no viewport): a desktop's, as before.
    size = getattr(page, "viewport_size", None) or {}
    if not size or size.get("width", PHONE_MENU_MAX_WIDTH + 1) > PHONE_MENU_MAX_WIDTH:
        return None
    try:
        label = await page.evaluate(_PHONE_MENU_BUTTON_JS, PHONE_MENU_TOP)
        if not label:
            return None
        start_url = page.url
        await page.locator('[data-crawl-phone-menu="true"]').first.click(timeout=3_000)
        await page.wait_for_timeout(NAV_RENDER_WAIT)
        if page.url != start_url:
            # A link, not a menu: back to the page being captured.
            await page.go_back(wait_until="domcontentloaded")
            return None
    except Exception:
        return None
    fresh = [loc for loc in await _extract_locators(page) if (loc.get("xpath"), loc.get("text")) not in seen]
    for loc in fresh:
        seen.add((loc.get("xpath"), loc.get("text")))
        loc["openedBy"] = label
    revealed["all"] += fresh
    revealed["valid"] += await _validate_locators(page, fresh, **({} if deadline is None else {"deadline": deadline}))
    _crawl_log(f"{urlparse(page.url).netloc}{urlparse(page.url).path}: opened the phone menu {label!r}, {len(fresh)} control(s) inside")
    return label


async def _close_phone_menu(page, label: str) -> None:
    """Closes the phone menu again, so what is clicked next on the page is not behind it."""
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(300)
        button = page.locator('[data-crawl-phone-menu="true"]').first
        if await button.count() and await button.get_attribute("aria-expanded") == "true":
            await button.click(timeout=2_000)
            await page.wait_for_timeout(300)
    except Exception:
        pass


# Forms opened by one crawl, and the time a crawl keeps for its pages: a form is only opened with more than this left.
MAX_CREATE_FORMS = 3
CREATE_FORM_MIN_LEFT_MS = 45_000
FORM_CAPTURE_S = 15  # s one opened form's fields are checked in; its fields are checked first
# A control that opens a form to add a record: "Add Prospect", "+ New Doc", "Create Application". Never one whose
# words after the verb name no record ("Add to cart", "New tab", "Add filter").
_CREATE_CONTROLS_JS = _deep(r"""() => {
  const CREATE = /^\s*\+?\s*(?:create|add|new)\b\s*(.*)$/i;
  // A store's "New Arrivals" / "New In" / "New Collection" is a page of products, not a form.
  const NOT_A_FORM = /^(?:to\b|tab\b|window\b|filter|comment\b|row\b|column\b|widget\b|arrivals?\b|in\b|releases?\b|collections?\b|launch(?:es)?\b|drops?\b|season\b|this\b)/i;
  const found = [];
  for (const el of deepAll('button, [role="button"], a')) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height || deepClosest(el, 'form') && (el.type === 'submit' || el.type === 'image')) continue;
    const text = (el.innerText || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    const m = text.length <= 40 ? CREATE.exec(text) : null;
    if (!m || NOT_A_FORM.test(m[1]) || found.includes(text)) continue;
    found.push(text);
  }
  return found;
}""")


async def _open_create_forms(page, page_url: str, pending, limit: int, tried: set, pages_data: list, hosted: bool,
                             time_left_ms, deadline: float) -> int:
    """Opens this page's Add / Create / New forms one at a time, each captured as its own page entry marked with the
    control that opened it ("opened_for_form"), and leaves the page as it loaded. Never clicks a submit: opening
    forms changes no data. Returns how many were opened."""
    try:
        labels = [t for t in await page.evaluate(_CREATE_CONTROLS_JS) if t not in tried]
    except Exception:
        return 0
    opened = 0
    for label in labels:
        if opened >= limit or time_left_ms() < CREATE_FORM_MIN_LEFT_MS:
            break
        tried.add(label)
        try:
            if opened:
                # The form before is open over the page: the next one is opened from the page as it loads.
                await _goto(page, page_url, timeout=max(5_000, min(PAGE_LOAD_TIMEOUT, time_left_ms())), deadline=deadline)
                await _wait_for_content(page, pending, max(1_000, min(SETTLE_CAP, time_left_ms())))
            opening = await _open_by_clicking(page, [label], hosted)
            if not opening.get("opened_by_clicking"):
                continue
            # Bounded like every page of a budgeted crawl: a "form" that is really a storefront page left open
            # took minutes to check, and the whole crawl ran past the time its caller waits.
            form_deadline = min(deadline, asyncio.get_running_loop().time() + FORM_CAPTURE_S)
            captured = await _capture_page(page, page.url, opened=True, deadline=form_deadline)
            captured.update(opening)
            captured["opened_for_form"] = label
            pages_data.append(captured)
            opened += 1
            _crawl_log(f"{urlparse(page_url).netloc}{urlparse(page_url).path}: opened the form {label!r}")
        except Exception:
            continue
    if opened:
        try:
            # The navigation buttons are clicked next, from the page as it loads, not from behind an open form.
            await _goto(page, page_url, timeout=max(5_000, min(PAGE_LOAD_TIMEOUT, time_left_ms())), deadline=deadline)
            await _wait_for_content(page, pending, max(1_000, min(SETTLE_CAP, time_left_ms())))
        except Exception:
            pass
    return opened


async def _nav_selector(page) -> str:
    """The navigation's buttons; in an app with none (every control a clickable <div>), its pressables."""
    try:
        if await page.locator(NAV_ITEM_SELECTOR).count():
            return NAV_ITEM_SELECTOR
        if await page.evaluate(_MARK_PRESSABLES_JS, MAX_LOCATOR_TEXT):
            return PRESSABLE_SELECTOR
    except Exception:
        pass
    return NAV_ITEM_SELECTOR


async def _nav_item_labels(page, selector: str = None) -> list:
    labels = []
    items = page.locator(selector or NAV_ITEM_SELECTOR)
    for index in range(min(await items.count(), MAX_NAV_CLICKS * 3)):
        item = items.nth(index)
        try:
            if not await item.is_visible() or await item.get_attribute("href"):
                continue
            label = ((await item.get_attribute("aria-label")) or (await item.inner_text())).strip()
        except Exception:
            continue
        if (not label or len(label) > MAX_LOCATOR_TEXT or NAV_SKIP.search(label) or label in labels
                or not re.search(r"\w", label, re.ASCII)):
            continue
        if selector == PRESSABLE_SELECTOR and PRESSABLE_ACTION_SKIP.search(label):
            continue
        labels.append(label)
    return labels


async def _nav_item(page, label: str, selector: str = None):
    items = page.locator(selector or NAV_ITEM_SELECTOR)
    for index in range(await items.count()):
        item = items.nth(index)
        try:
            text = ((await item.get_attribute("aria-label")) or (await item.inner_text())).strip()
            if text == label and await item.is_visible():
                return item
        except Exception:
            continue
    return None


async def _pages_behind_nav_buttons(page, tried: set, deadline: float = None) -> list:
    """
    The pages a navigation's buttons lead to. A sidebar of buttons, not <a href> links, leaves the
    link list empty - a React Native Web app's whole navigation is like that - so each one is clicked
    and kept only when the address changes. A button that opens a menu in place (an account menu
    holding Settings) has that menu's items tried the same way. Only the navigation and the menus it
    opens are clicked, never page content, and a label naming sign-out or a delete is skipped.
    """
    start = page.url
    found = []

    # Fast on purpose: every item is clicked and returned from, and a full reload plus a wait for the
    # network to go quiet (which an app that polls never does) cost ~25 s an item - a ten-item
    # sidebar spent the crawl's whole budget and none of the pages it found were visited.
    async def back() -> None:
        try:
            await page.go_back(timeout=NAV_STEP_TIMEOUT)
        except Exception:
            pass
        if page.url != start:
            await _goto(page, start)
            await _settle(page)
        else:
            await page.wait_for_timeout(NAV_RENDER_WAIT)
        await _dismiss_overlays(page, watch_ms=0)

    async def click(item) -> bool:
        try:
            await item.click(timeout=5_000)
        except Exception:
            return False
        try:
            # A navigation item changes the address; a menu opener draws its menu in place.
            await page.wait_for_url(lambda u: u != start, timeout=NAV_STEP_TIMEOUT)
        except Exception:
            await page.wait_for_timeout(NAV_RENDER_WAIT)
        return True

    async def landed() -> bool:
        if page.url == start:
            return False
        if urlparse(page.url).netloc == urlparse(start).netloc:
            found.append(page.url)
        await back()
        return True

    # The capture opened collapsed menus, and an open dropdown takes every click on the page for
    # itself until it is closed.
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(300)
    # The page was captured already, so anything that opens on arrival is open by now.
    await _dismiss_overlays(page, watch_ms=0)

    def out_of_time() -> bool:
        return deadline is not None and asyncio.get_running_loop().time() > deadline

    # Re-read after every return to the start page: the reload drops the pressable marks.
    for label in await _nav_item_labels(page, await _nav_selector(page)):
        if out_of_time():
            break
        if label in tried or len(tried) >= MAX_NAV_CLICKS:
            continue
        tried.add(label)
        item = await _nav_item(page, label, await _nav_selector(page))
        if item is None:
            # The start page may still be redrawing after Back.
            await page.wait_for_timeout(NAV_RENDER_WAIT)
            item = await _nav_item(page, label, await _nav_selector(page))
        if item is None or not await click(item) or await landed():
            continue
        for entry in await _nav_item_labels(page, MENU_ITEM_SELECTOR):
            if out_of_time():
                break
            if entry in tried or len(tried) >= MAX_NAV_CLICKS:
                continue
            tried.add(entry)
            menu_item = await _nav_item(page, entry, MENU_ITEM_SELECTOR)
            if menu_item is not None and await click(menu_item) and await landed():
                # Back on the start page with the menu closed: reopened for its next item.
                opener = await _nav_item(page, label, await _nav_selector(page))
                if opener is None or not await click(opener):
                    break
        # A panel or menu opened in place: closed so it cannot cover the next button.
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(300)
    return found


MAX_OPEN_EACH = 12


def _clean_texts(texts) -> list:
    if isinstance(texts, str):
        texts = [texts]
    return [t.strip() for t in (texts or []) if isinstance(t, str) and t.strip()]


def _click_path(entry) -> list:
    """An open_each entry as the texts to click: "A > B" (or a list) is A, then B."""
    if isinstance(entry, str):
        entry = entry.split(" > ")
    return _clean_texts(entry)


def _preferred(url: str, prefer_paths: list) -> bool:
    path = (urlparse(url).path or "/").lower()
    return any(str(p).lower() in path for p in prefer_paths if p)


# A path segment that names one record rather than a section: an id, a uuid, a long hex/number.
_ID_SEGMENT = re.compile(r"^(?:\d+|[0-9a-f]{8,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$", re.I)


def _page_kind(url: str) -> tuple:
    """What kind of page a URL is: its first section word and its depth, ids skipped.

    "/collections/matte-lipstick" and "/collections/crayon-lipsticks" are one kind (a listing),
    "/products/x" another; "/contacts" and "/clients" are two. An app whose sections sit behind
    ids ("/<uuid>/<uuid>/dashboard") still counts each section as its own kind."""
    segments = [s for s in (urlparse(url).path or "/").lower().split("/") if s and not _ID_SEGMENT.match(s)]
    if not segments:
        return ("", 0)
    return (segments[0], len(segments)) if len(segments) > 1 else (segments[0], 1)


def _diverse_order(queue: list, kinds_seen: dict, prefer_paths: list = None) -> list:
    """The queue with kinds of page not visited yet first, so a crawl of a store sees its listing,
    a product, the cart and search instead of five listings in a row. Only the order changes:
    within a kind, and among pages of kinds equally often seen, the order found is kept, and pages
    the caller asked for first stay first."""
    def key(u):
        if prefer_paths and _preferred(u, prefer_paths):
            return (0, 0)
        return (1, kinds_seen.get(_page_kind(u), 0))
    return sorted(queue, key=key)


def _openers(open_by_clicking, open_each) -> list:
    """
    The click paths to capture, one page entry each. open_by_clicking alone is one path, as it has
    always been. Each open_each entry - a control's text, or "A > B" for texts clicked in order - is
    its own path, prefixed by open_by_clicking when both are given.
    """
    prefix = _clean_texts(open_by_clicking)
    if isinstance(open_each, str):
        open_each = [open_each]
    each = [_click_path(entry) for entry in (open_each or [])][:MAX_OPEN_EACH]
    each = [entry for entry in each if entry]
    if not each:
        return [prefix] if prefix else []
    return [prefix + entry for entry in each]


async def _settled_url(page, cap_s: float = 8.0, still_s: float = 1.5) -> str:
    """The page's address once it stops moving: polled until unchanged for still_s, at most cap_s."""
    loop = asyncio.get_running_loop()
    end = loop.time() + cap_s
    last, since = page.url, loop.time()
    while loop.time() < end:
        await asyncio.sleep(0.25)
        now = page.url
        if now != last:
            last, since = now, loop.time()
        elif loop.time() - since >= still_s:
            break
    return last


def _opener_label(clicks: list) -> str:
    return " > ".join(clicks)


async def _crawl(url: str, credentials: dict, max_pages: int, hosted: bool, follow_links: bool = True,
                 open_by_clicking: list = None, login_url: str = None, open_each: list = None,
                 deadline: float = None, prefer_paths: list = None, share_time: bool = False,
                 progress: dict = None, device: str = None, open_create_forms: int = 0) -> dict:
    """progress: filled as the crawl goes - "pages" captured so far and the sign-in's "auth" - so a
    caller that has to stop the crawl still has every page it finished."""
    openers = _openers(open_by_clicking, open_each)
    opener_pending = bool(openers)
    unopened: list = []
    nav_tried: set = set()
    retried: set = set()
    not_crawled: list = []
    loop = asyncio.get_running_loop()
    if deadline is None:
        deadline = loop.time() + settings.ahq_mcp_crawl_time_budget_s
    budget_s = round(deadline - loop.time())

    def time_left_ms() -> int:
        return int((deadline - loop.time()) * 1000)

    # Add / Create / New forms opened on the pages as they are crawled, while signed in: each one opened in a crawl of
    # its own afterwards signed in again (40 s for two forms on a slow app).
    forms_left = max(0, min(int(open_create_forms or 0), MAX_CREATE_FORMS))
    forms_tried: set[str] = set()

    # A login commonly lands on a different host than the one crawled (a marketing site's
    # app.* subdomain) -- confirmed live against wealthvista.io: sign-in succeeded and reached
    # app.wealthvista.io/dashboard, but every link found there was filtered out against
    # wealthvista.io alone and the crawl never went a page further into the authenticated app,
    # no matter how large max_pages or time_budget_s was. post_login_url's own host is added to
    # this set once sign-in settles, below.
    allowed_hosts = {urlparse(url).netloc}
    visited: set[str] = set()
    pages_data = progress.setdefault("pages", []) if progress is not None else []

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except Exception as e:
            # The classic playwright pip-vs-browser mismatch: the installed playwright package
            # expects a specific chromium build (e.g. chromium-1228) that `playwright install`
            # hasn't downloaded yet — true on any fresh install, and again after every playwright
            # version bump. Fetch it and retry rather than making the caller run a command and
            # start the whole request over.
            if not is_missing_browser_error(e):
                raise
            failure = await ensure_chromium(hosted)
            if failure:
                return {"error": failure}
            browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(**DEVICES.get(device or "", {}))

        post_login_url = None
        pre_auth_page = None
        auth = None
        if credentials:
            # Every failure below is caught and ignored so the crawl still returns the pre-auth
            # pages, which are worth having. That silence is the problem: bad credentials came
            # back as pages_crawled: 1 with no error, which is indistinguishable from an app that
            # genuinely has one page — and sends the caller off debugging timing and headless
            # theories instead of the password. Record what happened as we go and report it.
            auth = {"attempted": True, "succeeded": False, "detail": None, "final_url": None}
            if progress is not None:
                progress["auth"] = auth
            login_page = await context.new_page()
            # domcontentloaded, then a best-effort settle: a page that keeps a connection open
            # never goes network-idle, and requiring it timed out a sign-in page that a browser
            # renders in three seconds.
            # A page behind the login - a list or a settings screen - often shows no sign-in form when
            # signed out; login_url names the page that does, and the crawl still captures `url`.
            await _goto(login_page, login_url or url, timeout=30_000)
            await _settle(login_page)
            # networkidle is not "the form has rendered": a client-rendered sign-in page (Next.js,
            # React) mounts its form a beat after the network goes quiet, and on the slower hosted
            # pod the capture below used to run in that gap — pages_crawled: 1, 0 locators, ok:true
            # (live 2026-10-02 against dev.automationhq.ai/login, while a local run of the same
            # call found all 9). _find_login_form waits for the password field, and the form then
            # gets the settle time the normal crawl loop already gives a page.
            login_form = await _find_login_form(login_page) or await _reveal_login_form(login_page, hosted)
            await login_page.wait_for_timeout(1_000)
            # Capture the sign-in form BEFORE submitting it. This is the only moment it exists in
            # this crawl: once the context holds a session, every later visit to the same URL
            # renders the authenticated app instead, so a credentialed crawl used to come back
            # with the whole product and none of the email/password/submit locators a login test
            # actually needs — costing a second, credential-less crawl to get them.
            try:
                pre_auth_page = await _capture_page(login_page)
            except Exception:
                pre_auth_page = None
            try:
                # Scope username/submit lookups to the <form> containing the password field,
                # not the whole page. A login page commonly also has a nearby "Sign Up" button
                # (confirmed live against app.automationhq.ai: both "SIGN IN" and "Sign Up" are
                # button[type="submit"]) — an unscoped selector matches both, Playwright's
                # strict-mode click throws on the ambiguity, and the bare except below swallowed
                # it silently, so the form was never actually submitted despite no visible error.
                if not login_form:
                    # No password form: a mobile-number sign-in, when the page has a phone field.
                    problem = await _otp_sign_in(login_page, credentials)
                    auth["succeeded"] = problem is None
                    auth["detail"] = problem
                    raise _OtpSignInDone()
                form = login_page.locator('[data-crawl-login="form"]')
                password_field = login_page.locator('[data-crawl-login="password"]')
                await login_page.locator('[data-crawl-login="username"]').first.fill(
                    credentials.get("username", ""))
                await password_field.fill(credentials.get("password", ""))
                start_url = login_page.url
                submit = form.locator('button[type="submit"], input[type="submit"]')
                if not await submit.count():
                    # A form without a real submit button signs in from a plain button.
                    submit = form.locator("button").filter(has_text=re.compile(
                        r"^\s*(log\s?in|sign\s?in|continue|submit|next)\s*$", re.IGNORECASE))
                # A phone's cookie banner spans the screen's bottom and can sit over the button (live on
                # app.realtyvista.ai at 390 px): the click waited out its 30 s and the crawl stayed signed out.
                # Enter in the password field submits the same form without touching what covers it.
                covered = await submit.count() and await submit.first.evaluate(_COVERED_JS)
                if await submit.count() and not covered:
                    try:
                        await submit.first.click(timeout=10_000)
                    except Exception:
                        await password_field.press("Enter")
                else:
                    await password_field.press("Enter")
                # networkidle alone races the SPA's post-login redirect: there's commonly a brief
                # network lull right after the login API call resolves and before the client-side
                # navigation to the authenticated area actually starts, so wait_for_load_state can
                # return while still sitting on the login URL (confirmed live against
                # app.automationhq.ai: login → /checking → /{org}/{project}/dashboard). Wait for the
                # URL to actually change first, then let it settle. A prior version of this fix
                # checked `"login" not in u.lower()` instead of comparing against `start_url` — that
                # is trivially true from the very first instant whenever the caller's own crawl
                # target (the page we log in FROM) doesn't itself contain the substring "login" (e.g.
                # this app's bare root "/" also renders the login form), making the wait a same-tick
                # no-op and leaving the exact race it was meant to close (confirmed live: crawl_url
                # against "https://app.automationhq.ai/" still only ever discovered the 4 pre-auth
                # pages). Comparing against the URL actually seen before the click, whatever it was,
                # correctly catches the first real navigation (to the transitional "/checking" page)
                # regardless of what the starting URL happens to be.
                try:
                    await login_page.wait_for_url(lambda u: u != start_url, timeout=15_000)
                except Exception:
                    # Sounds the same for bad credentials and for a submit that never fired,
                    # so report what was observed rather than guessing which.
                    auth["detail"] = ("still on the sign-in URL 15s after submitting - the "
                                      "credentials were most likely rejected")
                await login_page.wait_for_load_state("networkidle", timeout=15_000)
                # A changed URL alone is not proof: a form that submits as GET, or posts back to
                # itself, moves the URL while leaving you on the sign-in screen. A completed
                # sign-in stops rendering a password field; a rejected one re-renders it with an
                # error. That is the signal that distinguishes them - but only once the app has
                # finished moving: right after an accepted sign-in on app.automationhq.ai the URL
                # is already the transitional /checking while the sign-in form is still mounted,
                # and counting the field at that instant reported a correct password as rejected.
                try:
                    await login_page.locator('input[type="password"]').first.wait_for(
                        state="detached", timeout=10_000)
                except Exception:
                    pass
                if await login_page.locator('input[type="password"]').count():
                    auth["succeeded"] = False
                    auth["detail"] = auth["detail"] or (
                        "a password field is still on the page after submitting — the "
                        "credentials were most likely rejected")
                elif auth["detail"] is None:
                    auth["succeeded"] = True
            except _OtpSignInDone:
                pass
            except _NoLoginForm:
                auth["detail"] = (
                    "no sign-in form was found - not on this page and not behind a 'Log in' / "
                    "'Sign in' button. Crawl the sign-in page's own URL (e.g. .../login or .../auth) "
                    "with the credentials. The pages below are what a signed-out visitor sees.")
            except Exception as exc:
                # Keep the type: str() on a Playwright timeout can be empty, which would render
                # as "could not complete the sign-in form: " and say nothing at all.
                auth["detail"] = (f"could not complete the sign-in form: "
                                  f"{type(exc).__name__}: {exc}".rstrip(": "))
            # Where the login landed is the authenticated entry point, and it has to be crawled
            # explicitly. Starting the crawl from the caller's original url instead never leaves
            # the login screen on any app that keeps serving the login form at its pre-auth URL
            # for an already-signed-in session — confirmed live against saucedemo.com, where
            # login redirects to /inventory.html but "/" still renders the form, so a
            # credentialed crawl returned nothing but the three login-page fields.
            # Where the sign-in settles, not a page it passes through: an app that lands on a
            # transitional /checking page and moves on to its dashboard a moment later gave that
            # page a place of the crawl's few, so a short crawl ended before the page asked for.
            post_login_url = await _settled_url(login_page)
            auth["final_url"] = post_login_url
            if post_login_url:
                allowed_hosts.add(urlparse(post_login_url).netloc)
            await login_page.close()

        queue = [url]
        kinds_seen: dict = {}
        if post_login_url and _dedup_key(post_login_url) != _dedup_key(url):
            queue.insert(0, post_login_url)
        if pre_auth_page:
            # Already captured, and re-visiting it now would overwrite the sign-in form with
            # whatever the authenticated session renders at that URL — mark it done.
            pages_data.append(pre_auth_page)
            visited.add(_dedup_key(pre_auth_page["url"]))

        # The page asked for, with forms or menus still to open on it, is opened whatever a redirect
        # has already counted: the sign-in can land on that same page, or pass through others first.
        while queue and (len(visited) < max_pages or opener_pending):
            if time_left_ms() <= 0 or (pages_data and time_left_ms() < MIN_PAGE_TIME_S * 1000):
                # Stopped rather than overrun the caller's own timeout, which would lose every page
                # already captured. What is left is reported, for a second call to pick up. A page
                # is not started with too little time left to finish it - unless none is captured
                # yet, since one page is worth more than none.
                not_crawled = [u for u in queue if _dedup_key(u) not in visited]
                break
            current_url = queue.pop(0)
            page_deadline = deadline
            asked_with_openers = opener_pending and _dedup_key(current_url) == _dedup_key(url)
            if _dedup_key(current_url) in visited and not asked_with_openers:
                continue
            kinds_seen[_page_kind(current_url)] = kinds_seen.get(_page_kind(current_url), 0) + 1
            visited.add(_dedup_key(current_url))

            if hosted:
                blocked = await validate_public_http_url(current_url)
                if blocked:
                    pages_data.append({"url": current_url, "error": blocked})
                    continue

            _crawl_log(f"{_log_url(url)}: page {len(pages_data) + 1} opening {_log_url(current_url)}")
            try:
                page = await context.new_page()
                pending = _PendingRequests(page)
                # domcontentloaded is the hard requirement; the wait for the controls is best-effort
                # and never fails the page. Both are held inside what is left of the time budget.
                await _goto(page, current_url, timeout=max(5_000, min(PAGE_LOAD_TIMEOUT, time_left_ms())),
                            deadline=deadline)
                loaded_at = loop.time()
                await _wait_for_content(page, pending, max(1_000, min(SETTLE_CAP, time_left_ms())))

                # Report where we actually landed, not where we asked to go: add_locators upserts
                # by page URL, so a redirect (http->https, "/" -> "/home", auth bounce) would
                # otherwise file the captured locators under a URL that no longer serves them.
                final_url = page.url
                visited.add(_dedup_key(final_url))

                if opener_pending and _dedup_key(current_url) == _dedup_key(url):
                    # The page asked for - not where a sign-in landed - with what it hides opened: overlays closed first so
                    # the clicks land, then the dialog or menu captured as it stands.
                    opener_pending = False
                    for index, clicks in enumerate(openers):
                        if index:
                            # Each menu or dialog is opened from the page as it loads, not from the
                            # one before: opening one menu closes the last, so clicking them in a row
                            # would capture only the final one. One signed-in browser serves them all.
                            if asyncio.get_running_loop().time() > deadline:
                                unopened += [_opener_label(c) for c in openers[index:]]
                                break
                            try:
                                await _goto(page, current_url,
                                            timeout=max(5_000, min(PAGE_LOAD_TIMEOUT, time_left_ms())),
                                            deadline=deadline)
                            except Exception:
                                # Only this entry is lost: re-raising would retry the whole page and
                                # report the menus already captured twice.
                                unopened.append(_opener_label(clicks))
                                continue
                            loaded_at = loop.time()
                            await _wait_for_content(page, pending, max(1_000, min(SETTLE_CAP, time_left_ms())))
                        overlays = await _dismiss_overlays(page, _overlay_watch_left(loaded_at))
                        opening = await _open_by_clicking(page, clicks, hosted)
                        # A click can move to another page - "Test Bots" in a sidebar does. The elements
                        # belong to where the clicks ended, so that is the page they are reported under.
                        captured = await _capture_page(page, page.url, opened=True,
                                                       deadline=deadline if share_time else None)
                        captured.update(opening)
                        if overlays:
                            captured["overlays_on_arrival"] = overlays
                            captured["overlay_note"] = ("These were open over the page when it loaded and would block "
                                                        "every click behind them. A test of this page must close them "
                                                        "first with the closes_with step, right after the page loads.")
                        pages_data.append(captured)
                else:
                    # Each page gets its share of the time left, so one huge page can't spend the whole
                    # budget and leave the pages behind it uncrawled.
                    # Only for a caller that set a budget or a page order (the TestBots backend); every
                    # other crawl captures each page in full, as it always has.
                    page_deadline = deadline
                    if share_time:
                        pages_left = max(1, max_pages - len(pages_data))
                        page_deadline = min(deadline, loop.time() + max(MIN_PAGE_TIME_S, (deadline - loop.time()) / pages_left))
                    pages_data.append(await _capture_page(page, final_url,
                                                          overlay_watch_ms=_overlay_watch_left(loaded_at),
                                                          deadline=page_deadline if share_time else None))

                # follow_links=False captures the landing page only - enough for a test of its own
                # menus, without spending a browser on every page they lead to.
                links = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)") if follow_links else []
                if follow_links and pages_data:
                    # Links found inside menus opened for the capture (a phone's menu, built only once opened, is
                    # closed again by now): the page's own links no longer hold them.
                    links += [loc["href"] for loc in pages_data[-1].get("locators", [])
                              if loc.get("openedBy") and loc.get("href")]
                if forms_left and not openers and time_left_ms() > CREATE_FORM_MIN_LEFT_MS:
                    forms_left -= await _open_create_forms(page, current_url, pending, forms_left, forms_tried,
                                                           pages_data, hosted, time_left_ms, deadline)
                if (follow_links and len(visited) + len(queue) < max_pages
                        and asyncio.get_running_loop().time() < deadline):
                    try:
                        links += await _pages_behind_nav_buttons(page, nav_tried, page_deadline)
                    except Exception:
                        # The page is already captured; a reload that failed only ends the search.
                        pass
                for link in links:
                    parsed = urlparse(link)
                    if (
                        parsed.scheme in ("http", "https")
                        and parsed.netloc in allowed_hosts
                        and _dedup_key(link) not in visited
                        and link not in queue
                    ):
                        queue.append(link)
                # Pages the caller asked for first (a store's /collections/ listings for a search and
                # filter test) jump the queue, in the order found; behind them, kinds of page not
                # visited yet come before more of a kind already seen.
                queue[:] = _diverse_order(queue, kinds_seen, prefer_paths)

                await page.close()

            except Exception as e:
                try:
                    await page.close()
                except Exception:
                    pass
                if _is_transient(e) and not isinstance(e, _GotoFailed) and current_url not in retried:
                    # Failed part-way through the capture - a tab that crashed or a page that
                    # navigated away mid-read. Once more, in a fresh tab.
                    retried.add(current_url)
                    visited.discard(_dedup_key(current_url))
                    queue.insert(0, current_url)
                    continue
                _crawl_log(f"{_log_url(url)}: page {_log_url(current_url)} failed: {type(e).__name__}: "
                           f"{str(e).splitlines()[0][:200] if str(e) else ''}")
                pages_data.append({"url": current_url, "error": str(e),
                                   "transient": _is_transient(e)})

        await browser.close()

    total_locators = sum(p.get("total_valid", 0) for p in pages_data)
    result = {
        "pages_crawled": len([p for p in pages_data if "error" not in p]),
        "total_locators": total_locators,
        "pages": pages_data,
    }
    if not_crawled:
        result["not_crawled"] = not_crawled
        result["not_crawled_note"] = (f"The crawl stopped at its {budget_s}s time limit "
                                      "with these pages still to visit. Crawl the ones a test needs directly, "
                                      "with follow_links false.")
    if unopened:
        result["could_not_open"] = unopened
        result["open_note"] = ("These were not opened - the page did not reload for them, or the crawl reached "
                               f"its {budget_s}s time limit. Crawl them in a second "
                               "call with open_each set to just these.")
    if opener_pending:
        # url never got its clicks - usually because it is the sign-in page, captured signed out and
        # not revisited. Saying so stops a caller reading the result as the dialog it asked for.
        result["could_not_open"] = ([_opener_label(c) for c in openers] if open_each
                                    else list(open_by_clicking))
        result["open_note"] = (f"Nothing was clicked: {url} was not opened for the clicks (a sign-in page is "
                               "captured signed out and not revisited), so no element here is from what "
                               "open_by_clicking names. Crawl the page that shows those controls (often the "
                               "home page) and pass the sign-in page as login_url.")
    if auth is not None:
        if auth["succeeded"] and auth["detail"] is None:
            auth["detail"] = "signed in and reached the authenticated area"
        result["auth"] = auth
    return result
