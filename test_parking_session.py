import asyncio
import json
import os
import socket
import stat
import struct
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import parking_session
from bookker_common import write_json
import parking_notify
from parking_notify import record_sign_in, renewal_due, session_generation, sign_in_needed
from parking_renewal import MobileServer
from parking_viewer import SignInIncomplete, SignInRequired


class KeepaliveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.session = self.state / "session.json"
        self.original = {"cookies": [], "origins": []}
        self.updated = {"cookies": [], "origins": [{"origin": "https://bookker.test"}]}
        self.visit = AsyncMock(return_value=self.updated)
        self.now = datetime(2026, 11, 30, 18, tzinfo=timezone.utc)
        self.wait = AsyncMock(side_effect=self.advance)
        self.runtime = self.state / "release-runtime"
        self.enterContext(patch.object(parking_session, "RELEASE_RUNTIME", self.runtime))
        self.enterContext(patch.object(parking_session, "datetime", Mock(now=lambda _: self.now)))
        self.enterContext(patch.object(parking_session.asyncio, "sleep", self.wait))

    async def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    def run_check(self, *args):
        with patch.object(parking_session, "validate_session", self.visit):
            return parking_session.main(["--state-dir", str(self.state), *args])

    def outcome(self, expected, *, code=0, alert=None, args=()):
        with patch("builtins.print") as log:
            self.assertEqual(self.run_check(*args), code)
        expected_line = {"event": "session_keepalive", "outcome": expected}
        if alert is not None:
            expected_line["alert"] = alert
        self.assertEqual(json.loads(log.call_args.args[0]), expected_line)

    def test_contact_starts_after_sign_in_and_only_changed_state_is_replaced(self):
        self.outcome("awaiting_sign_in")
        self.visit.assert_not_called()
        write_json(self.session, self.original)
        self.outcome("refreshed")
        self.assertEqual(json.loads(self.session.read_bytes()), self.updated)
        self.assertEqual(stat.S_IMODE(self.session.stat().st_mode), 0o600)
        generation = session_generation(self.session)
        self.outcome("active")
        self.assertEqual(session_generation(self.session), generation)

    def test_sign_in_redirect_latches_immediately_and_a_new_generation_is_checked(self):
        write_json(self.session, self.original)
        self.visit.side_effect = SignInRequired
        self.outcome("sign_in_required", alert="unconfigured")
        self.outcome("sign_in_required", alert="unconfigured")
        self.visit.assert_awaited_once()
        write_json(self.session, self.original)
        self.visit.side_effect = None
        self.outcome("refreshed")
        self.wait.assert_not_called()

    def test_transient_browser_and_api_failures_recover_on_third_attempt(self):
        write_json(self.session, self.original)
        start = self.now
        self.visit.side_effect = [TimeoutError, SignInIncomplete, self.updated]
        self.outcome("refreshed")
        self.assertEqual(self.visit.await_count, 3)
        self.assertEqual([call.args for call in self.wait.await_args_list], [(60,), (60,)])
        self.assertEqual(self.now - start, timedelta(seconds=120))
        self.assertEqual(json.loads(self.session.read_bytes()), self.updated)

    def test_retry_exhaustion_is_redacted_and_preserves_session_and_alert_state(self):
        write_json(self.session, self.original)
        generation = session_generation(self.session)
        self.visit.side_effect = RuntimeError("https://synthetic.ts.net/?secret=private")
        self.outcome("check_failed", code=1)
        self.assertEqual(self.visit.await_count, 3)
        self.assertEqual(self.wait.await_count, 2)
        self.assertEqual(session_generation(self.session), generation)
        self.assertFalse((self.state / "keepalive-sign-in.json").exists())

    def test_sign_in_on_retry_finishes_with_only_one_wait(self):
        write_json(self.session, self.original)
        self.visit.side_effect = [TimeoutError, SignInRequired]
        with patch.object(parking_session, "RenewalMail", return_value=Mock()):
            self.outcome("sign_in_required", alert="sent")
        self.wait.assert_awaited_once_with(60)

    def test_phone_renewal_wins_during_backoff_and_excludes_another_check(self):
        write_json(self.session, self.original)
        self.visit.side_effect = TimeoutError

        async def renew(seconds):
            with parking_session.session_lock(self.state / "keepalive.lock", nonblocking=True) as acquired:
                self.assertFalse(acquired)
            with parking_session.session_lock(self.session.with_suffix(".lock"), nonblocking=True) as acquired:
                self.assertTrue(acquired)
                write_json(self.session, self.updated)
            await self.advance(seconds)

        self.wait.side_effect = renew
        self.outcome("session_replaced")
        self.visit.assert_awaited_once()
        self.assertEqual(json.loads(self.session.read_bytes()), self.updated)

    def test_interruption_during_backoff_propagates_and_releases_keepalive_lock(self):
        write_json(self.session, self.original)
        self.visit.side_effect = TimeoutError
        self.wait.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            self.run_check()
        self.visit.assert_awaited_once()
        with parking_session.session_lock(self.state / "keepalive.lock", nonblocking=True) as acquired:
            self.assertTrue(acquired)

    def test_missed_or_reactivated_timer_stands_down_through_release(self):
        write_json(self.session, self.original)
        release = datetime(2026, 12, 1, 6, tzinfo=timezone.utc)
        for seconds in (-90, -60, 59):
            self.now = release + timedelta(seconds=seconds)
            self.outcome("release_in_progress")
        self.visit.assert_not_called()
        self.wait.assert_not_called()
        self.now = release + timedelta(seconds=60)
        self.runtime.mkdir()  # Booking cleanup can outlive the policy window.
        self.outcome("release_in_progress")
        self.runtime.rmdir()
        self.outcome("refreshed")

    def test_retry_due_during_release_yields_without_a_second_visit(self):
        write_json(self.session, self.original)
        self.now = datetime(2026, 12, 1, 5, 58, 14, tzinfo=timezone.utc)
        self.visit.side_effect = TimeoutError
        self.outcome("release_in_progress")
        self.wait.assert_awaited_once_with(60)
        self.visit.assert_awaited_once()

    def test_expiry_alerts_once_per_session_long_before_any_release(self):
        """The keepalive, not the release worker, is what reaches the phone in time."""
        write_json(self.session, self.original)
        self.visit.side_effect = SignInRequired
        mailer = Mock()
        with patch.object(parking_session, "RenewalMail", return_value=mailer):
            self.outcome("sign_in_required", alert="sent")
            mailer.send.assert_called_once_with(mailer.message.return_value)
            occurrence = mailer.message.call_args.args[0]
            self.assertEqual(mailer.message.call_args.kwargs, {"expiry": True})
            # The alert names the next scheduled release, hours ahead of it.
            self.assertIsNotNone(occurrence)
            self.outcome("sign_in_required", alert="suppressed")
            self.assertEqual(mailer.send.call_count, 1)
        # A replaced session is a new generation, so the next expiry can alert again.
        write_json(self.session, self.updated)
        with patch.object(parking_session, "RenewalMail", return_value=Mock()) as fresh:
            self.outcome("sign_in_required", alert="sent")
            fresh.assert_called_once()

    def test_no_alert_detects_expiry_without_sending_mail(self):
        write_json(self.session, self.original)
        self.visit.side_effect = SignInRequired
        with patch.object(parking_session, "RenewalMail", side_effect=AssertionError("must not mail")):
            self.outcome("sign_in_required", args=("--no-alert",))

    def test_expiry_without_an_enabled_release_alerts_and_claims_generation(self):
        write_json(self.session, self.original)
        generation = session_generation(self.session)
        self.visit.side_effect = SignInRequired
        environment = {
            "BOOKKER_RENEWAL_URL": "https://synthetic.ts.net:8765/",
            "BOOKKER_SMTP_HOST": "relay.example.test",
            "BOOKKER_SMTP_FROM": "sender@example.test",
            "BOOKKER_SMTP_TO": "recipient@example.test",
            "BOOKKER_SMTP_USER": "synthetic-user",
            "BOOKKER_SMTP_PASSWORD": "synthetic-password",
        }
        smtp_factory = MagicMock()
        smtp = smtp_factory.return_value.__enter__.return_value
        smtp.send_message.return_value = {}
        disabled = replace(parking_session.PRODUCTION, building=None)
        self.now = datetime(2026, 12, 6, 11, tzinfo=timezone.utc)  # Sunday noon in Madrid.
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(parking_session, "PRODUCTION", disabled),
              patch("parking_notify.smtplib.SMTP_SSL", smtp_factory)):
            self.outcome("sign_in_required", alert="sent")
            self.outcome("sign_in_required", alert="suppressed")
        self.visit.assert_awaited_once()
        smtp.login.assert_called_once_with("synthetic-user", "synthetic-password")
        smtp.send_message.assert_called_once()
        self.assertEqual(smtp_factory.call_args.args, ("relay.example.test", 465))
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message["Subject"], "Bookker sign-in needed")
        self.assertIn("No parking release is scheduled yet", message.get_content())
        claim = self.state / f"expiry-{generation}.json"
        self.assertEqual(json.loads(claim.read_bytes()), {"target_date": None})

    def test_a_phone_sign_in_during_a_visit_wins(self):
        write_json(self.session, self.original)
        async def sign_in(*args):
            write_json(self.session, self.updated)
            return self.original
        self.visit.side_effect = sign_in
        self.outcome("session_replaced")
        self.assertEqual(json.loads(self.session.read_bytes()), self.updated)

    def test_concurrent_check_does_not_open_a_second_browser(self):
        write_json(self.session, self.original)
        with parking_session.session_lock(self.state / "keepalive.lock"):
            self.outcome("already_running")
        self.visit.assert_not_called()


class PhoneSocketTests(unittest.TestCase):
    def test_unix_transport_only_accepts_root_proxy(self):
        server = MobileServer.__new__(MobileServer)
        peer = Mock(family=socket.AF_UNIX)
        for uid in (1000, 0):
            with self.subTest(uid=uid):
                peer.getsockopt.return_value = struct.pack("3i", 123, uid, uid)
                self.assertEqual(server.verify_request(peer, ""), uid == 0)
                peer.getsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))

class SignInAgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        write_json(self.state / "session.json", {"cookies": [], "origins": []})
        self.signed_in = datetime(2026, 12, 8, 20, 25, tzinfo=timezone.utc)

    def test_unrecorded_sign_in_never_warns(self):
        self.assertIsNone(renewal_due(self.state, self.signed_in + timedelta(days=30)))
        self.assertIsNone(sign_in_needed(self.state, self.signed_in + timedelta(days=30)))

    def test_warns_a_day_before_the_seven_day_lapse(self):
        record_sign_in(self.state, self.signed_in)
        lapse = self.signed_in + timedelta(days=7)
        self.assertIsNone(renewal_due(self.state, lapse - timedelta(days=1, seconds=1)))
        self.assertIsNone(sign_in_needed(self.state, lapse - timedelta(days=1, seconds=1)))
        self.assertEqual(renewal_due(self.state, lapse - timedelta(days=1)), lapse)
        self.assertIn("Tue 15 Dec 21:25", sign_in_needed(self.state, lapse - timedelta(hours=2)))
        self.assertEqual(renewal_due(self.state, lapse + timedelta(days=2)), lapse)

    def test_keepalive_mails_renewal_due_once_per_sign_in(self):
        record_sign_in(self.state, datetime.now(timezone.utc) - timedelta(days=6, hours=1))
        mailer = Mock()
        mailer.return_value.message.return_value = "mail"
        visit = AsyncMock(return_value={"cookies": [], "origins": []})
        lines = []
        with patch.object(parking_session, "validate_session", visit), \
                patch.object(parking_session, "RenewalMail", mailer), \
                patch.object(parking_session, "release_has_priority", return_value=False), \
                patch("builtins.print", side_effect=lambda line, **_: lines.append(json.loads(line))):
            for _ in range(2):
                self.assertEqual(parking_session.main(["--state-dir", str(self.state)]), 0)
        self.assertEqual([line["outcome"] for line in lines], ["active", "active"])
        self.assertEqual([line["renewal_alert"] for line in lines], ["sent", "suppressed"])
        self.assertTrue(all("renewal_due" in line for line in lines))
        mailer.return_value.send.assert_called_once_with("mail")

