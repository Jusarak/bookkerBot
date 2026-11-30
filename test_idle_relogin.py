"""Recovery from Bookker's client-side idle logout through its own login page."""

import asyncio
import json
import unittest
from types import SimpleNamespace

import parking_api
import parking_viewer
from bookker_common import saved_account_email
from parking_api import HeaderCapture, open_signed_in, resume_bookker_login

EMAIL = "person@example.test"
WEBAPP = "https://webapp.bookkercorp.com/"


def msal_state(*emails, idle_stamp="1796068061449"):
    storage = [{"name": "bkwa-auth", "value": idle_stamp}]
    for index, email in enumerate(emails):
        storage.append({"name": f"account-{index}", "value": json.dumps(
            {"authorityType": "MSSTS", "username": email, "homeAccountId": f"home-{index}"})})
    storage.append({"name": "token", "value": json.dumps({"credentialType": "AccessToken", "secret": "x"})})
    return {"cookies": [], "origins": [{"origin": WEBAPP.rstrip("/"), "localStorage": storage}]}


class FakeLocator:
    def __init__(self, page):
        self.page = page
        self.first = self

    def wait_for(self, state, timeout):
        if not self.page.login_form:
            raise TimeoutError("no login form")

    def count(self):
        return 1 if self.page.login_form else 0

    def fill(self, value):
        self.page.filled.append(value)

    def press(self, key):
        self.page.pressed.append(key)
        if self.page.signs_in:
            self.page.capture.seen(SimpleNamespace(url=parking_api.API_ORIGIN + "/api/v1/users/me", headers={
                "app-version": "1", "user-access-token": "t", "user-language": "en", "x-csrf-token": "c"}))


class FakePage:
    def __init__(self, capture, *, url=WEBAPP, login_form=True, signs_in=True):
        self.capture, self.url, self.login_form, self.signs_in = capture, url, login_form, signs_in
        self.filled, self.pressed, self.waited = [], [], 0

    def locator(self, selector):
        assert selector == parking_api.LOGIN_EMAIL
        return FakeLocator(self)

    def wait_for_timeout(self, ms):
        self.waited += ms


class AsyncFakeLocator(FakeLocator):
    async def wait_for(self, state, timeout):
        FakeLocator.wait_for(self, state, timeout)

    async def count(self):
        return FakeLocator.count(self)

    async def fill(self, value):
        FakeLocator.fill(self, value)

    async def press(self, key):
        FakeLocator.press(self, key)


class AsyncFakePage(FakePage):
    def locator(self, selector):
        assert selector == parking_api.LOGIN_EMAIL
        return AsyncFakeLocator(self)


class SavedAccountTests(unittest.TestCase):
    def test_reads_the_one_signed_in_account(self):
        self.assertEqual(saved_account_email(msal_state(EMAIL)), EMAIL)

    def test_refuses_missing_or_ambiguous_accounts(self):
        self.assertIsNone(saved_account_email(msal_state()))
        self.assertIsNone(saved_account_email(msal_state(EMAIL, "other@example.test")))
        self.assertIsNone(saved_account_email(None))


class SyncReloginTests(unittest.TestCase):
    def test_idle_logout_is_recovered_with_the_email_only(self):
        capture = HeaderCapture()
        page = FakePage(capture)
        self.assertTrue(resume_bookker_login(page, EMAIL, capture))
        self.assertEqual((page.filled, page.pressed), ([EMAIL], ["Enter"]))
        self.assertTrue(capture.headers)

    def test_never_acts_off_bookker_or_without_a_form_or_email(self):
        for page_options, email in (({"url": "https://login.microsoftonline.com/x"}, EMAIL),
                                    ({"login_form": False}, EMAIL), ({}, None)):
            with self.subTest(page_options=page_options, email=email):
                capture = HeaderCapture()
                page = FakePage(capture, **page_options)
                self.assertFalse(resume_bookker_login(page, email, capture))
                self.assertEqual(page.filled, [])

    def test_a_sign_in_that_needs_a_person_times_out_without_headers(self):
        capture = HeaderCapture()
        page = FakePage(capture, signs_in=False)
        self.assertFalse(resume_bookker_login(page, EMAIL, capture, timeout_ms=1_000))
        self.assertEqual(page.filled, [EMAIL])
        self.assertEqual(page.waited, 1_000)

    def test_open_signed_in_only_recovers_when_no_authenticated_call_was_seen(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as work:
            session = Path(work) / "session.json"
            session.write_text(json.dumps(msal_state(EMAIL)))
            for already_signed_in in (True, False):
                with self.subTest(already_signed_in=already_signed_in):
                    capture = HeaderCapture()
                    page = FakePage(capture)
                    if already_signed_in:
                        capture.headers = {"user-access-token": "t"}
                    client = SimpleNamespace(page=page, auth_state_path=session,
                                             open_with_session=lambda **kwargs: None)
                    open_signed_in(client, capture, timezone_id="Europe/Madrid")
                    self.assertEqual(page.filled, [] if already_signed_in else [EMAIL])
                    self.assertTrue(capture.headers)


class AsyncReloginTests(unittest.TestCase):
    def test_session_check_submits_the_email_on_bookker_only(self):
        capture = HeaderCapture()
        page = AsyncFakePage(capture)
        self.assertTrue(asyncio.run(parking_viewer.resume_login(page, EMAIL)))
        self.assertEqual(page.filled, [EMAIL])
        microsoft = AsyncFakePage(HeaderCapture(), url="https://login.microsoftonline.com/x")
        self.assertFalse(asyncio.run(parking_viewer.resume_login(microsoft, EMAIL)))
        self.assertEqual(microsoft.filled, [])


if __name__ == "__main__":
    unittest.main()
