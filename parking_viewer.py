"""Disposable Bookker browser and browser-only input for the renewal page."""

import asyncio
import os
import re
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from bookker_common import MADRID, same_origin, saved_account_email
from bookker_signin import MICROSOFT, autofill
from parking_api import (
    API_ORIGIN, BOOKINGS_PATH, BOOKKER_WEBAPP, FETCH_JSON, FORWARDED, LOGIN_EMAIL, RELOGIN_TIMEOUT_MS,
    HeaderCapture,
)

WIDTH, HEIGHT = 420, 690
PROBE_ATTEMPTS, PROBE_INTERVAL_MS = 25, 200
# Once the SPA's 24-hour Microsoft refresh token lapses, the app bounces through
# Microsoft's authorize endpoint and back without a prompt (seen 2026-12-01).
MICROSOFT_TRANSIT_MS = 15_000
MICROSOFT_PROMPT = ('input:not([type="hidden"]):visible, #tilesHolder:visible, '
                    '[data-test-id="accountList"]:visible')
KEYS = {"Backspace", "Enter", "Tab"}
PRIVATE_FIELDS = ('input:not([type]), input:is([type=email], [type=password], [type=text], '
                  '[autocomplete=username], [autocomplete=current-password]), textarea, [contenteditable=true]')
EMAIL = re.compile(r"""[^\s@<>"'(),;:]+@[^\s@<>"'(),;:/]+""")
# Mark just the address rectangles so the same line can still display an MFA number.
MARK_EMAILS = """(elements, pattern) => {
    document.querySelector('[data-bookker-preview-marks]')?.remove();
    const marks = document.createElement('span');
    marks.setAttribute('data-bookker-preview-marks', '');
    marks.setAttribute('aria-hidden', 'true');
    marks.inert = true;
    for (const el of elements) {
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        const nodes = [];
        while (walker.nextNode()) nodes.push(walker.currentNode);
        const text = nodes.map(node => node.data).join('');
        for (const match of text.matchAll(new RegExp(pattern, 'gu'))) {
            let offset = 0;
            for (const node of nodes) {
                const start = Math.max(0, match.index - offset);
                const end = Math.min(node.length, match.index + match[0].length - offset);
                if (end > start) {
                    const range = document.createRange();
                    range.setStart(node, start);
                    range.setEnd(node, end);
                    for (const rect of range.getClientRects()) {
                        const mark = document.createElement('span');
                        mark.setAttribute('data-bookker-preview-redaction', '');
                        const x = Math.floor(rect.left) - 1, y = Math.floor(rect.top) - 1;
                        Object.assign(mark.style, {position: 'fixed', display: 'block', left: x+'px', top: y+'px',
                            width: (Math.ceil(rect.right)+1-x)+'px', height: (Math.ceil(rect.bottom)+1-y)+'px',
                            pointerEvents: 'none', opacity: '0'});
                        marks.append(mark);
                    }
                }
                offset += node.length;
            }
        }
    }
    if (marks.childElementCount) document.documentElement.append(marks);
}"""


class SignInIncomplete(Exception):
    pass


class SignInRequired(SignInIncomplete):
    """The browser reached Entra sign-in or Bookker rejected authentication."""


async def launch_browser(stack):
    from playwright.async_api import async_playwright

    driver = async_playwright()
    stack.push_async_exit(driver)
    playwright = await driver.start()
    browser = await playwright.chromium.launch(
        channel=os.environ.get("PLAYWRIGHT_CHANNEL") or None,
        chromium_sandbox=True, timeout=15_000,
    )
    stack.push_async_callback(browser.close)
    return browser


class BrowserViewer:
    def __init__(self, base_url):
        self.base_url = base_url
        self.stack = AsyncExitStack()
        self.autofill_status = None

    async def start(self):
        browser = await launch_browser(self.stack)
        self.context = await browser.new_context(
            viewport={"width": WIDTH, "height": HEIGHT}, is_mobile=True, has_touch=True,
            timezone_id=MADRID, accept_downloads=False,
        )
        self.stack.push_async_callback(self.context.close)
        self.context.set_default_timeout(3000)
        page = await self.context.new_page()
        await page.goto(self.base_url, wait_until="domcontentloaded", timeout=15_000)
        self.autofill_status = await autofill(self.context, self.base_url)

    @property
    def page(self):
        return self.context.pages[-1]

    @property
    def sign_in_host(self):
        location = urlsplit(self.page.url)
        return location.hostname if location.scheme == "https" else None

    async def frame(self):
        page = self.page
        frames = page.frames
        await asyncio.gather(*(frame.get_by_text(EMAIL).evaluate_all(MARK_EMAILS, EMAIL.pattern) for frame in frames))
        masks = [frame.locator(f"{PRIVATE_FIELDS}, [data-bookker-preview-redaction]") for frame in frames]
        return await page.screenshot(type="jpeg", quality=65, timeout=2000, mask=masks, mask_color="#626972")

    async def input(self, action):
        page = self.page
        if "tap" in action:
            await page.touchscreen.tap(*action["tap"])
        elif "text" in action:
            await page.keyboard.insert_text(action["text"])
        elif "key" in action:
            await page.keyboard.press(action["key"])
        elif "scroll" in action:
            await page.mouse.move(WIDTH // 2, HEIGHT // 2)
            await page.mouse.wheel(0, action["scroll"])

    async def candidate(self):
        return await self.context.storage_state(indexed_db=True)

    async def close(self):
        await self.stack.aclose()


async def microsoft_prompt(page):
    """Whether Microsoft is asking a person for something, not just redirecting.

    A silent single sign-on passes through authorize pages that only carry hidden
    form fields. An email, password, code or account choice shows a visible one.
    """
    try:
        return await page.locator(MICROSOFT_PROMPT).count() > 0
    except Exception:
        return False


async def await_headers(page, capture, bookker_ms):
    """Wait for an authenticated call while on Bookker, following Microsoft redirects.

    Raises SignInRequired as soon as Microsoft shows a prompt, or when a Microsoft
    page has not handed back within MICROSOFT_TRANSIT_MS.
    """
    on_bookker = on_microsoft = 0
    while not capture.headers:
        if same_origin(page.url, MICROSOFT):
            if await microsoft_prompt(page) or on_microsoft >= MICROSOFT_TRANSIT_MS:
                raise SignInRequired
            on_microsoft += PROBE_INTERVAL_MS
        elif on_bookker >= bookker_ms:
            return
        else:
            on_bookker += PROBE_INTERVAL_MS
        await page.wait_for_timeout(PROBE_INTERVAL_MS)


async def resume_login(page, email):
    """Enter the saved account's email on Bookker's login page after its idle logout.

    Never types a password or acts on a Microsoft page. Returns True when submitted.
    """
    if not email or not same_origin(page.url, BOOKKER_WEBAPP):
        return False
    field = page.locator(LOGIN_EMAIL)
    try:
        await field.first.wait_for(state="visible", timeout=5_000)
    except Exception:
        return False
    if await field.count() != 1:
        return False
    await field.fill(email)
    await field.press("Enter")
    return True


async def validate_session(base_url, state):
    """Confirm the candidate session reaches Bookker's API and return the state it issues.

    The app adds its own access and CSRF headers to every API call, so a session
    that can still make one is authenticated. That is a stronger check than any
    rendered view, and it is the same call the booking worker depends on.
    """
    async with AsyncExitStack() as stack:
        browser = await launch_browser(stack)
        context = await browser.new_context(storage_state=state, timezone_id=MADRID, accept_downloads=False)
        stack.push_async_callback(context.close)
        capture = HeaderCapture()
        context.on("request", capture.seen)
        page = await context.new_page()
        await page.goto(base_url, wait_until="domcontentloaded", timeout=15_000)
        await await_headers(page, capture, PROBE_ATTEMPTS * PROBE_INTERVAL_MS)
        if not capture.headers and await resume_login(page, saved_account_email(state)):
            # Bookker's idle logout: its login page re-establishes the session.
            await await_headers(page, capture, RELOGIN_TIMEOUT_MS)
        if not capture.headers:
            if same_origin(page.url, MICROSOFT):
                raise SignInRequired
            # The app can fail to load or make a request even with a valid session.
            raise SignInIncomplete
        today = datetime.now(ZoneInfo(MADRID)).date()
        answer = await page.evaluate(FETCH_JSON, {
            "origin": API_ORIGIN, "method": "GET", "timeout_ms": 10_000, "body": None,
            "path": BOOKINGS_PATH.format(start=today, end=today + timedelta(days=1)),
            "headers": {name: value for name, value in capture.headers.items()
                        if name in FORWARDED or name == "accept"},
        })
        if answer["status"] in (401, 403):
            raise SignInRequired
        if answer["status"] != 200 or answer.get("json") is None:
            raise SignInIncomplete
        return await context.storage_state(indexed_db=True)
