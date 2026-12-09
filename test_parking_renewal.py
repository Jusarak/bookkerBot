"""Offline HTTP requests, browser sessions and SMTP through the service entry points."""

import asyncio
import contextlib
import io
import json
import os
import selectors
import smtplib
import socket
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import parking_api
import parking_notify
import parking_renewal
import parking_release
import parking_viewer
import test_parking_api

IDENTITY = "operator@example.test"
ORIGIN = "https://fixture.tailnet.ts.net:8765"
BOOKKER = "https://bookker.example.test/"
GOOD = {"cookies": [], "origins": [{"origin": BOOKKER, "localStorage": [{"name": "fixture", "value": "valid"}]}]}
BAD = {"cookies": [], "origins": []}
# The headers Bookker's app adds to every API call; a session that can still
# make one is authenticated, which is what validate_session checks.
API_HEADERS = {"app-version": "1.0", "user-access-token": "fixture-token",
               "user-language": "en-GB", "x-csrf-token": "fixture-csrf"}
ENV = {
    "BOOKKER_TAILSCALE_LOGIN": IDENTITY,
    "BOOKKER_RENEWAL_URL": ORIGIN + "/",
    "BOOKKER_URL": BOOKKER,
    "BOOKKER_SMTP_HOST": "smtp.example.test",
    "BOOKKER_SMTP_FROM": "parking@example.test",
    "BOOKKER_SMTP_TO": "operator@gmail.com",
    "BOOKKER_SMTP_USER": "",
    "BOOKKER_SMTP_PASSWORD": "",
}


class OfflineConnection:
    def __init__(self, request):
        self.reader = io.BytesIO(request)
        self.response = bytearray()

    def settimeout(self, value):
        pass

    def makefile(self, *args, **kwargs):
        return self.reader

    def sendall(self, data):
        self.response.extend(data)


class ReplacementViewer:
    instances = []

    def __init__(self, base_url):
        assert base_url == BOOKKER
        self.closed = False
        self.instances.append(self)

    async def start(self):
        pass

    async def frame(self):
        return b"replacement frame"

    async def input(self, action):
        self.action = action

    async def candidate(self):
        return GOOD

    async def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self):
        self.sessions = []
        self.drivers = []
        self.login = Mock(url=BOOKKER, screenshot=AsyncMock(return_value=b"IdP frame"),
                          goto=AsyncMock(side_effect=self.redirect_login))
        self.login.frames = [self.login.main_frame]
        self.login.main_frame.get_by_text.return_value.evaluate_all = AsyncMock()
        self.login.touchscreen.tap = AsyncMock()
        self.login.keyboard.insert_text = AsyncMock(side_effect=self.complete_login)
        self.login_context = Mock(pages=[self.login], new_page=AsyncMock(return_value=self.login),
                                  storage_state=AsyncMock(side_effect=lambda **_: GOOD if self.signed_in else BAD),
                                  close=AsyncMock())
        self.signed_in = False
        self.valid = False
        self.verified_page = Mock(url=BOOKKER, goto=AsyncMock(), wait_for_timeout=AsyncMock(),
                                  evaluate=AsyncMock(side_effect=self.api_call))
        self.fresh = Mock(new_page=AsyncMock(return_value=self.verified_page), close=AsyncMock(),
                          on=self.watch_requests,
                          storage_state=AsyncMock(side_effect=lambda **_: self.sessions[-1]))
        self.login_browser = Mock(new_context=AsyncMock(return_value=self.login_context), close=AsyncMock())
        self.validation_browser = Mock(new_context=AsyncMock(side_effect=self.fresh_context), close=AsyncMock())

    async def redirect_login(self, *args, **kwargs):
        self.login.url = "https://idp.example.test/sign-in"

    async def complete_login(self, text):
        if text == "synthetic-mfa":
            self.signed_in = True
            self.login.url = BOOKKER

    async def fresh_context(self, *, storage_state, **kwargs):
        self.sessions.append(storage_state)
        self.valid = storage_state == GOOD
        return self.fresh

    def watch_requests(self, event, handler):
        assert event == "request"
        if self.valid:
            handler(SimpleNamespace(url=parking_api.API_ORIGIN + "/api/v1/users/me",
                                    headers=dict(API_HEADERS)))

    async def api_call(self, script, arg):
        assert arg["headers"]["user-access-token"] == "fixture-token"
        assert arg["path"].startswith("/api/v2/user/bookings")
        return {"status": 200, "json": {"userIsOrganizer": []}}

    def driver(self):
        manager = AsyncMock()
        playwright = Mock()
        playwright.chromium.launch = AsyncMock(side_effect=lambda **kwargs: self.next_browser(kwargs))
        manager.start.return_value = playwright
        manager.__aenter__.return_value = playwright
        self.drivers.append(manager)
        return manager

    def next_browser(self, options):
        assert options["chromium_sandbox"]
        return self.login_browser if len(self.drivers) == 1 else self.validation_browser

    @property
    def modules(self):
        return {"playwright.async_api": SimpleNamespace(async_playwright=self.driver)}


class MobileEntryPointTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(work.cleanup)
        self.state = Path(work.name)
        self.session = self.state / "session.json"
        self.session.write_text(json.dumps(BAD))
        self.original = (self.session.stat().st_ino, self.session.read_bytes())
        ReplacementViewer.instances.clear()

    def request(self, method, path, data=None, *, identity=IDENTITY, origin=ORIGIN,
                host=ORIGIN.removeprefix("https://"), forwarded=()):
        request = f"{method} {path} HTTP/1.0\r\nHost: {host}\r\n"
        for name, value in forwarded:
            request += f"{name}: {value}\r\n"
        if identity:
            request += f"Tailscale-User-Login: {identity}\r\n"
        if method == "POST":
            body = json.dumps(data or {}).encode()
            if origin:
                request += f"Origin: {origin}\r\n"
            request += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
        else:
            body = b""
        connection = OfflineConnection(request.encode() + b"\r\n" + body)
        self.server.finish_request(connection, ("127.0.0.1", 43210))
        headers, raw = bytes(connection.response).split(b"\r\n\r\n", 1)
        self.assertIn(b"Cache-Control: no-store", headers)
        status = int(headers.split(b" ")[1])
        if raw and b"Content-Type: application/json" in headers:
            return status, json.loads(raw)
        return status, raw

    def wait_phase(self, phase):
        for _ in range(100):
            code, result = self.request("GET", "/status")
            self.assertEqual(code, 200)
            if result["phase"] == phase:
                return result
            time.sleep(0.01)
        self.fail(f"Expected {phase}, last phase: {result['phase']}")

    def run_mobile(self, scenario, *, viewer=None, fake=None, window=4):
        env = {**ENV, "BOOKKER_RENEWAL_VIEWER": viewer or "parking_viewer:BrowserViewer"}
        listener = Mock()
        listener.getsockname.return_value = ("127.0.0.1", 8765)
        listener.__enter__ = Mock(return_value=listener)
        listener.__exit__ = Mock()
        failures = []
        serve = parking_renewal.serve
        renewal = parking_renewal.Renewal
        asyncio_run = asyncio.run

        def handle(server):
            self.server = server
            try:
                scenario()
            except BaseException as exc:
                failures.append(exc)
                server.renewal.exit_required = True
            finally:
                server.last_request = float("-inf")

        def make_renewal(state, base, factory, validate):
            return renewal(state, base, factory, validate, window=window)

        async def serve_fixture(*args):
            await serve(*args, idle=0)

        class OfflineSelector(selectors.DefaultSelector):
            def select(self, timeout=None):
                # The sandbox blocks thread wakeups on asyncio's socketpair.
                return super().select(0.005 if timeout is None else min(timeout, 0.005))

        def run_fixture(coro):
            return asyncio_run(coro, loop_factory=lambda: asyncio.SelectorEventLoop(OfflineSelector()))

        journal = io.StringIO()
        with (
            patch.dict(os.environ, env),
            patch.dict(sys.modules, fake.modules if fake else {}),
            patch.object(parking_renewal, "activated_socket", return_value=listener),
            patch.object(parking_renewal, "Renewal", side_effect=make_renewal),
            patch.object(parking_renewal.MobileServer, "handle_request", handle),
            patch.object(parking_renewal, "serve", side_effect=serve_fixture),
            patch.object(asyncio, "run", side_effect=run_fixture),
            contextlib.redirect_stdout(journal),
        ):
            code = parking_renewal.main(["--state-dir", str(self.state)])
        if failures:
            raise failures[0]
        self.assertEqual(code, 0)
        listener.close.assert_called_once()
        if os.environ.get("BOOKKER_OFFLINE_TRACE") == "1":
            print(journal.getvalue(), end="")
        return [json.loads(line) for line in journal.getvalue().splitlines()]

    def assert_original(self):
        self.assertEqual((self.session.stat().st_ino, self.session.read_bytes()), self.original)

    def test_phone_over_serve_unix_socket_checks_external_origin_and_login(self):
        authority = ORIGIN.removeprefix("https://")
        forwarded = [("X-Forwarded-Host", authority), ("X-Forwarded-Proto", "https")]
        def scenario():
            self.server.socket.family = socket.AF_INET
            self.assertEqual(self.request("GET", "/", host="localhost", forwarded=forwarded)[0], 403)
            self.server.socket.family = socket.AF_UNIX
            proxy = {"host": "localhost", "forwarded": forwarded}
            self.assertEqual(self.request("GET", "/", **proxy)[0], 200)
            self.assertEqual(self.request("GET", "/", identity=None, **proxy)[0], 403)
            self.assertEqual(self.request("GET", "/", identity="other@example.test", **proxy)[0], 403)
            self.assertEqual(self.request("GET", "/", host=authority, forwarded=forwarded)[0], 403)
            for invalid in ([], forwarded[:1], [("X-Forwarded-Host", "wrong.test"), forwarded[1]],
                            [forwarded[0], ("X-Forwarded-Proto", "http")], [*forwarded, forwarded[0]]):
                self.assertEqual(self.request("GET", "/", host="localhost", forwarded=invalid)[0], 403)
            self.assertEqual(self.request("POST", "/start", origin="https://elsewhere.test", **proxy)[0], 403)
            self.assertEqual(self.request("POST", "/start", **proxy)[0], 200)
            attempt = self.request("GET", "/status", **proxy)[1]["attempt"]
            self.assertEqual(self.request("POST", "/cancel", {"attempt": attempt}, **proxy)[0], 200)

        self.run_mobile(scenario, viewer="test_parking_renewal:ReplacementViewer")

    def test_read_only_preview_other_identity_and_replacement_viewer_cancellation(self):
        def scenario():
            self.assertEqual(self.request("HEAD", "/", identity=None)[0], 403)
            self.assertEqual(self.request("HEAD", "/"), (200, b""))
            self.assertIn(b"Start sign-in", self.request("GET", "/")[1])
            idle = self.request("GET", "/status")[1]
            self.assertEqual(idle["phase"], "idle")
            # A healthy session says so instead of looking like it needs renewal.
            self.assertIn("needed", idle)
            self.assertIsNone(idle["needed"])
            self.assertEqual(self.request("POST", "/start", identity="other@example.test")[0], 403)
            self.assertEqual(self.request("POST", "/start", origin="https://elsewhere.test")[0], 403)
            self.assertEqual(self.request("GET", "/ui.js", identity=None)[0], 403)
            self.assertEqual(ReplacementViewer.instances, [])
            self.assertEqual(self.request("POST", "/start")[0], 200)
            attempt = self.wait_phase("sign_in")["attempt"]
            data = {"attempt": attempt}
            self.assertEqual(self.request("POST", "/frame", data, identity="other@example.test")[0], 403)
            self.assertEqual(self.request("POST", "/input", data, identity="other@example.test")[0], 403)
            self.assertEqual(self.request("POST", "/finish", data, identity="other@example.test")[0], 403)
            self.assertEqual(self.request("POST", "/frame", {"attempt": "old"})[0], 409)
            self.assertEqual(self.request("POST", "/frame", data), (200, b"replacement frame"))
            self.assertEqual(self.request("POST", "/input", {**data, "key": "Control+O"})[0], 400)
            self.assertEqual(self.request("POST", "/input", {**data, "tap": [10, 20]})[0], 200)
            self.assertEqual(ReplacementViewer.instances[0].action, {"tap": [10, 20]})
            self.assertEqual(self.request("POST", "/cancel", data)[1]["phase"], "cancelled")
            self.assertTrue(ReplacementViewer.instances[0].closed)
            self.assert_original()

        records = self.run_mobile(scenario, viewer="test_parking_renewal:ReplacementViewer")
        self.assertEqual(records[-1], {"event": "renewal_exit", "outcome": "cancelled", "cleanup": "closed"})

    def test_timeout_closes_browser_without_installing_state(self):
        fake = FakePlaywright()

        def scenario():
            self.request("POST", "/start")
            attempt = self.wait_phase("sign_in")["attempt"]
            self.assertEqual(self.request("POST", "/frame", {"attempt": attempt}), (200, b"IdP frame"))
            self.wait_phase("timed_out")
            self.assertEqual(self.request("POST", "/frame", {"attempt": attempt})[0], 409)
            self.assert_original()

        records = self.run_mobile(scenario, fake=fake, window=0.25)
        self.assertEqual(records[-1]["outcome"], "timed_out")
        fake.login.main_frame.get_by_text.return_value.evaluate_all.assert_awaited_once()
        self.assertEqual(fake.login.screenshot.await_args.kwargs["mask"], [fake.login.main_frame.locator.return_value])
        fake.login_context.close.assert_awaited_once()
        fake.login_browser.close.assert_awaited_once()
        fake.drivers[0].__aexit__.assert_awaited_once()

    def test_failed_fresh_context_preserves_session(self):
        fake = FakePlaywright()

        def scenario():
            self.request("POST", "/start")
            attempt = self.wait_phase("sign_in")["attempt"]
            self.assertEqual(self.request("POST", "/finish", {"attempt": attempt})[1]["phase"], "verifying")
            self.wait_phase("sign_in_incomplete")
            self.assert_original()

        self.run_mobile(scenario, fake=fake)
        self.assertEqual(fake.sessions, [BAD])
        fake.fresh.close.assert_awaited_once()
        fake.login_context.close.assert_awaited_once()

    def test_phone_waits_for_release_to_finish_before_installing_session(self):
        fake = FakePlaywright()
        fake.signed_in = True

        def scenario():
            self.request("POST", "/start")
            attempt = self.wait_phase("sign_in")["attempt"]
            with parking_renewal.session_lock(self.session.with_suffix(".lock")):
                self.request("POST", "/finish", {"attempt": attempt})
                for _ in range(100):
                    if fake.fresh.close.await_count:
                        break
                    time.sleep(0.01)
                fake.fresh.close.assert_awaited_once()
                self.wait_phase("verifying")
                self.assert_original()
            self.wait_phase("verified")
            self.assertEqual(json.loads(self.session.read_bytes()), GOOD)
            # The sign-in age clock restarts only when a person signs in again.
            self.assertIsNotNone(parking_notify.sign_in_lapse(self.session.parent))

        self.run_mobile(scenario, fake=fake)

    def test_missing_bookker_headers_are_retryable_and_entra_prompt_is_immediate(self):
        microsoft = parking_viewer.MICROSOFT + "/fixture"
        transit = parking_viewer.MICROSOFT_TRANSIT_MS // parking_viewer.PROBE_INTERVAL_MS
        for location, prompts, expected, waits in (
                (BOOKKER, 0, parking_viewer.SignInIncomplete, None),
                (microsoft, 1, parking_viewer.SignInRequired, 0),
                (microsoft, 0, parking_viewer.SignInRequired, transit)):
            with self.subTest(location=location, prompts=prompts):
                fake = FakePlaywright()
                fake.verified_page.url = location
                fake.verified_page.locator = Mock(return_value=Mock(count=AsyncMock(return_value=prompts)))
                with (patch.dict(sys.modules, fake.modules),
                      patch.object(fake, "next_browser", return_value=fake.validation_browser),
                      self.assertRaises(expected) as caught):
                    asyncio.run(parking_viewer.validate_session(BOOKKER, BAD))
                self.assertIs(type(caught.exception), expected)
                if waits is not None:
                    self.assertEqual(fake.verified_page.wait_for_timeout.await_count, waits)
                fake.validation_browser.close.assert_awaited_once()

    def test_silent_microsoft_redirect_is_followed_back_to_bookker(self):
        fake = FakePlaywright()
        fake.verified_page.url = parking_viewer.MICROSOFT + "/common/oauth2/v2.0/authorize"
        fake.verified_page.locator = Mock(return_value=Mock(count=AsyncMock(return_value=0)))
        handlers = []
        fake.fresh.on = lambda event, handler: handlers.append(handler)

        async def redirect_back(_ms):
            # Microsoft hands back to Bookker, whose app then makes an authenticated call.
            fake.verified_page.url = BOOKKER
            for handler in handlers:
                handler(SimpleNamespace(url=parking_api.API_ORIGIN + "/api/v1/users/me", headers=dict(API_HEADERS)))

        fake.verified_page.wait_for_timeout.side_effect = redirect_back
        with (patch.dict(sys.modules, fake.modules),
              patch.object(fake, "next_browser", return_value=fake.validation_browser)):
            asyncio.run(parking_viewer.validate_session(BOOKKER, BAD))
        fake.verified_page.evaluate.assert_awaited_once()

    def test_cancel_during_validation_closes_both_contexts_without_installing(self):
        fake = FakePlaywright()
        fake.signed_in = True

        async def slow_probe(*args, **kwargs):
            await asyncio.sleep(30)

        fake.verified_page.evaluate.side_effect = slow_probe

        def scenario():
            self.request("POST", "/start")
            attempt = self.wait_phase("sign_in")["attempt"]
            self.request("POST", "/finish", {"attempt": attempt})
            self.wait_phase("verifying")
            self.assertEqual(self.request("POST", "/cancel", {"attempt": attempt})[1]["phase"], "cancelled")
            self.assert_original()

        self.run_mobile(scenario, fake=fake)
        self.assertEqual(fake.sessions, [GOOD])
        fake.fresh.close.assert_awaited_once()
        fake.login_context.close.assert_awaited_once()

    def test_expiry_alert_then_phone_sign_in_and_next_scheduled_run(self):
        scheduled = test_parking_api.DirectReleaseTests()
        scheduled.setUp()
        self.addCleanup(scheduled.doCleanups)
        self.state, self.session = scheduled.state, scheduled.session
        self.session.chmod(0o644)
        original_inode = self.session.stat().st_ino
        scheduled.expired = True
        smtp_factory = MagicMock()
        smtp = smtp_factory.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        with patch.dict(os.environ, ENV), patch("parking_notify.smtplib.SMTP_SSL", smtp_factory):
            for status in ("sent", "suppressed"):
                _, trace = scheduled.run_entry(notifications=True)
                self.assertEqual(trace[-2]["event"], "expiry_alert")
                self.assertEqual(trace[-2]["outcome"], status)
                self.assertEqual(trace[-1]["outcome"], "auth_required")
                if os.environ.get("BOOKKER_OFFLINE_TRACE") == "1":
                    print(json.dumps(trace[-2]))
            smtp.send_message.assert_called_once()
            mail = smtp.send_message.call_args.args[0]
            self.assertEqual(mail["To"], "operator@gmail.com")
            self.assertIn(str(scheduled.target), mail["Subject"])
            self.assertIn("2026-12-08 07:00:00 CET", mail.get_content())
            self.assertIn(ORIGIN + "/", mail.get_content())
        self.assertFalse(scheduled.intent().exists())

        fake = FakePlaywright()

        def scenario():
            self.request("POST", "/start")
            attempt = self.wait_phase("sign_in")["attempt"]
            self.assertEqual(self.request("POST", "/frame", {"attempt": attempt}), (200, b"IdP frame"))
            self.assertEqual(self.request("POST", "/input", {"attempt": attempt, "tap": [12, 34]})[0], 200)
            self.assertEqual(self.request("POST", "/input", {"attempt": attempt, "text": "synthetic-mfa"})[0], 200)
            self.request("POST", "/finish", {"attempt": attempt})
            self.wait_phase("verified")

        self.run_mobile(scenario, fake=fake)
        fake.login.touchscreen.tap.assert_awaited_once_with(12, 34)
        fake.login_context.storage_state.assert_awaited_once_with(indexed_db=True)
        fake.fresh.close.assert_awaited_once()
        fake.verified_page.evaluate.assert_awaited_once()
        fake.validation_browser.close.assert_awaited_once()
        fake.login_browser.close.assert_awaited_once()
        self.assertEqual(fake.sessions, [GOOD])
        self.assertEqual(stat.S_IMODE(self.session.stat().st_mode), 0o600)
        self.assertNotEqual(self.session.stat().st_ino, original_inode)

        def read_installed_state():
            scheduled.expired = json.loads(self.session.read_bytes()) != GOOD

        code, trace = scheduled.run_entry(during_launch=read_installed_state)
        self.assertEqual(code, 0)
        self.assertEqual(trace[-1]["outcome"], "confirmed")
        self.assertTrue(scheduled.creates, "the renewed session must reach Bookker")
        if os.environ.get("BOOKKER_OFFLINE_TRACE") == "1":
            print(json.dumps(trace[-1]))

    def test_notification_command_uses_only_the_mail_transport(self):
        smtp_factory = MagicMock()
        smtp = smtp_factory.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        stdout = io.StringIO()
        with (patch.dict(os.environ, ENV), patch("parking_notify.smtplib.SMTP_SSL", smtp_factory),
              patch("parking_release.BookkerClient") as browser, contextlib.redirect_stdout(stdout)):
            self.assertEqual(parking_release.main(["notification-test"]), 0)
        browser.assert_not_called()
        self.assertIn(ORIGIN + "/", smtp.send_message.call_args.args[0].get_content())
        self.assertEqual(json.loads(stdout.getvalue())["outcome"], "sent")

    def test_notification_command_reports_only_redacted_relay_failures(self):
        secret = b"synthetic-relay-detail"
        cases = (
            ({}, {}, None, "unconfigured"),
            (ENV, {}, smtplib.SMTPAuthenticationError(535, secret), "relay_authentication_failed"),
            (ENV, {"recipient@example.test": (550, secret)}, None, "relay_rejected"),
            (ENV, {}, ConnectionRefusedError(secret), "relay_connection_failed"),
            (ENV, {}, smtplib.SMTPServerDisconnected(secret), "delivery_unverified"),
        )
        for environment, refused, error, outcome in cases:
            with self.subTest(outcome=outcome):
                smtp_factory = MagicMock()
                smtp = smtp_factory.return_value.__enter__.return_value
                smtp.send_message.return_value = refused
                smtp.send_message.side_effect = error
                stdout = io.StringIO()
                with (patch.dict(os.environ, environment, clear=True),
                      patch("parking_notify.smtplib.SMTP_SSL", smtp_factory),
                      contextlib.redirect_stdout(stdout)):
                    self.assertEqual(parking_release.main(["notification-test"]), 1)
                self.assertEqual(json.loads(stdout.getvalue()),
                                 {"event": "notification_test", "outcome": outcome})
