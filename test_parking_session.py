import json
import socket
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import parking_session
from parking_booking import write_json
from parking_notify import session_generation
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

    def test_sign_in_redirect_waits_for_new_state_and_temporary_failures_retry(self):
        write_json(self.session, self.original)
        self.visit.side_effect = SignInRequired
        self.outcome("sign_in_required", alert="unconfigured")
        self.outcome("sign_in_required", alert="unconfigured")
        self.visit.assert_awaited_once()
        write_json(self.session, self.original)
        self.visit.side_effect = SignInIncomplete
        self.outcome("check_failed", code=1)
        self.assertEqual(json.loads(self.session.read_bytes()), self.original)
        self.visit.side_effect = None
        self.outcome("refreshed")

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
