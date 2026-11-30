import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


HELPER = Path(__file__).with_name("deploy") / "configure-preflight-mail"


class ConfigurePreflightMailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.phone = directory / "phone.env"
        self.relay = directory / "relay.env"
        self.phone.write_bytes(
            b"# Operator settings\r\n"
            b"BOOKKER_RENEWAL_URL='https://synthetic.ts.net:8765/'\r\n"
            b"OTHER='first line\nBOOKKER_SMTP_HOST=inside-unrelated-value'\r\n"
            b"BOOKKER_SMTP_PORT = 2465"
        )
        self.phone.chmod(0o600)
        self.relay.write_text(
            "BOOKKER_SMTP_HOST=stale.example.test\n"
            'BOOKKER_SMTP_HOST="relay.example.\\\ntest"\n'
            "BOOKKER_SMTP_FROM='Synthetic Sender <sender@example.test>'\n"
            'BOOKKER_SMTP_TO=destination@example.test\n'
            "BOOKKER_SMTP_PORT=465\n"
            'BOOKKER_SMTP_USER="test user"\n'
            "BOOKKER_SMTP_PASSWORD='secret $value \\ literal\nand \"quotes\"'\n"
            "UNRELATED=should-not-be-copied\n",
            encoding="utf-8",
        )
        self.relay.chmod(0o600)

    def run_helper(self, code, error=""):
        result = subprocess.run(
            [str(HELPER), "--phone-env", str(self.phone), "--relay-file", str(self.relay)],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (code, "", error))

    def test_merge_preserves_entries_owner_mode_and_quoted_values(self):
        original = self.phone.read_bytes()
        before = self.phone.stat()
        self.run_helper(0)
        after = self.phone.stat()
        self.assertNotEqual(after.st_ino, before.st_ino)
        self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o600)
        merged = self.phone.read_bytes()
        self.assertEqual(
            merged,
            original + b'\n\nBOOKKER_SMTP_HOST="relay.example.test"\n'
            b'BOOKKER_SMTP_FROM="Synthetic Sender <sender@example.test>"\n'
            b'BOOKKER_SMTP_TO="destination@example.test"\n'
            b'BOOKKER_SMTP_USER="test user"\n'
            b'BOOKKER_SMTP_PASSWORD="secret \\$value \\\\ literal\nand \\"quotes\\""\n',
        )
        self.relay.unlink()
        self.run_helper(0)
        self.assertEqual(self.phone.read_bytes(), merged)
        self.assertEqual(self.phone.stat().st_ino, after.st_ino)

    def test_complete_relay_uses_default_port_and_repairs_mode_without_reading_source(self):
        complete = (
            b"BOOKKER_SMTP_HOST=relay.example.test\n"
            b"BOOKKER_SMTP_FROM=sender@example.test\n"
            b"BOOKKER_SMTP_TO=recipient@example.test\n"
        )
        self.phone.write_bytes(complete)
        self.phone.chmod(0o644)
        self.relay.write_bytes(b'BOOKKER_SMTP_PASSWORD="invalid')
        self.run_helper(0)
        self.assertEqual(self.phone.read_bytes(), complete)
        self.assertEqual(stat.S_IMODE(self.phone.stat().st_mode), 0o600)

    def test_missing_login_partner_leaves_existing_file_intact(self):
        original = self.phone.read_bytes()
        self.relay.write_text(
            "BOOKKER_SMTP_HOST=relay.example.test\n"
            "BOOKKER_SMTP_FROM=sender@example.test\n"
            "BOOKKER_SMTP_TO=recipient@example.test\n"
            "BOOKKER_SMTP_USER=synthetic-secret\n",
            encoding="utf-8",
        )
        self.run_helper(2, "Preflight mail relay settings are missing.\n")
        self.assertEqual(self.phone.read_bytes(), original)
        self.relay.unlink()
        self.run_helper(2, "Preflight mail relay settings are missing.\n")

    @unittest.skipIf(os.geteuid() == 0, "root can read the restricted fixture")
    def test_unreadable_source_reports_host_access(self):
        self.relay.chmod(0)
        self.run_helper(3, "Host access is needed to configure preflight mail.\n")

    def test_invalid_source_is_a_redacted_setup_error(self):
        self.relay.write_bytes(b'BOOKKER_SMTP_PASSWORD="synthetic-secret')
        self.run_helper(1, "Preflight mail configuration failed.\n")
