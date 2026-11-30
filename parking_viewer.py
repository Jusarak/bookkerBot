"""Disposable Bookker browser and browser-only input for the renewal page."""

import asyncio
import os
import re
from contextlib import AsyncExitStack
from urllib.parse import urlsplit

from bookker_signin import autofill
from parking_booking import (
    BOOKING_LIST_ROWS, MADRID, NO_BOOKINGS, is_sign_in_route, navigation_links,
    same_origin, sign_in_controls, visible,
)

WIDTH, HEIGHT = 420, 690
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
    """The browser reached a sign-in screen or left the Bookker origin."""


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


async def validate_session(base_url, state):
    """Open authenticated Bookings and return the state issued during that visit."""
    async with AsyncExitStack() as stack:
        browser = await launch_browser(stack)
        context = await browser.new_context(storage_state=state, timezone_id=MADRID, accept_downloads=False)
        stack.push_async_callback(context.close)
        page = await context.new_page()
        await page.goto(base_url, wait_until="domcontentloaded", timeout=15_000)
        if not await authenticated(page, base_url):
            raise SignInRequired
        link, route = navigation_links(page, "Bookings")
        view = visible(page.locator("app-bookings").or_(page.get_by_role("main")))
        records = visible(view.locator(BOOKING_LIST_ROWS).or_(view.get_by_text(NO_BOOKINGS)))
        try:
            await visible(link.or_(route)).first.click(timeout=5000)
            await records.first.wait_for(timeout=5000)
        except Exception:
            if not await authenticated(page, base_url):
                raise SignInRequired from None
            raise SignInIncomplete from None
        if not await authenticated(page, base_url):
            raise SignInRequired
        return await context.storage_state(indexed_db=True)


async def authenticated(page, base_url):
    return (same_origin(page.url, base_url) and not is_sign_in_route(page.url)
            and not await sign_in_controls(page).count())
