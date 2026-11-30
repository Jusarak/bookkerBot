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

    def run_check(self):
        with patch.object(parking_session, "validate_session", self.visit):
            return parking_session.main(["--state-dir", str(self.state)])

    def outcome(self, expected, *, code=0):
        with patch("builtins.print") as log:
            self.assertEqual(self.run_check(), code)
        self.assertEqual(json.loads(log.call_args.args[0]), {"event": "session_keepalive", "outcome": expected})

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
        self.outcome("sign_in_required")
        self.outcome("sign_in_required")
        self.visit.assert_awaited_once()
        write_json(self.session, self.original)
        self.visit.side_effect = SignInIncomplete
        self.outcome("check_failed", code=1)
        self.assertEqual(json.loads(self.session.read_bytes()), self.original)
        self.visit.side_effect = None
        self.outcome("refreshed")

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
