import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import bookker_signin as signin


class StoredLoginTests(unittest.TestCase):
    def test_terminal_hides_both_login_fields(self):
        with (patch.object(signin.sys.stdin, "isatty", return_value=True),
              patch("builtins.input", side_effect=AssertionError("login input must be hidden")),
              patch.object(signin.getpass, "getpass", side_effect=["account@example.test", "fixture"]) as hidden,
              patch.object(signin, "save_login") as save, patch("builtins.print") as output):
            signin.main()
        self.assertEqual(hidden.call_count, 2)
        save.assert_called_once_with(signin.credential_file(), "account@example.test", "fixture")
        self.assertNotIn("account@example.test", str(output.call_args_list))
        self.assertNotIn("fixture", str(output.call_args_list))

    def test_enrollment_writes_only_ciphertext_and_a_failed_update_preserves_it(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "private" / "login.cred"

            def encrypt(command, *, input, stdout, **kwargs):
                self.assertEqual(command, [*signin.CREDS, "encrypt", "-", "-"])
                self.assertEqual(json.loads(input), {"email": "test@example.test", "password": "fixture"})
                stdout.write(b"encrypted fixture")

            with patch.object(subprocess, "run", side_effect=encrypt):
                signin.save_login(path, "test@example.test", "fixture")
            with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("encrypt", 20)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    signin.save_login(path, "test@example.test", "replacement")
            self.assertEqual(path.read_bytes(), b"encrypted fixture")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(list(path.parent.iterdir()), [path])


class AutofillTests(unittest.IsolatedAsyncioTestCase):
    login = {"email": "test@example.test", "password": "only-for-fixtures"}

    async def test_press_enter_on_the_filled_input_even_without_a_submit_button(self):
        page = Mock()
        fields = page.locator.return_value
        fields.count = AsyncMock(return_value=1)
        field = AsyncMock()
        fields.element_handle = AsyncMock(return_value=field)
        field.evaluate.return_value = True
        actions = []
        field.fill.side_effect = lambda value, **_: actions.append(("fill", value))
        field.press.side_effect = lambda key, **_: actions.append(("press", key))
        self.assertTrue(await signin.enter_field(page, signin.MICROSOFT, signin.PASSWORD, "fixture"))
        self.assertEqual(actions, [("fill", "fixture"), ("press", "Enter")])
        page.get_by_role.assert_not_called()
        field.evaluate.return_value = False
        with self.assertRaises(ValueError):
            await signin.enter_field(page, signin.MICROSOFT, signin.PASSWORD, "fixture")
        self.assertEqual(len(actions), 2)

    async def test_credentials_are_optional_and_bound_to_the_bookker_app(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "login.cred"
            with patch.object(signin, "credential_file", return_value=path), patch.object(signin, "load_login") as read:
                self.assertIsNone(await signin.autofill(None, signin.BOOKKER))
                path.touch()
                self.assertIsNone(await signin.autofill(None, signin.BOOKKER + ".example.test"))
                read.assert_not_called()
                read.side_effect = ValueError("damaged credential")
                # Execute the stub inline so the offline sandbox needs no cross-thread wakeup.
                with patch.object(signin.asyncio, "to_thread", new=AsyncMock(side_effect=lambda fn, path: fn(path))):
                    self.assertEqual(await signin.autofill(None, signin.BOOKKER), "locked")

    async def test_only_the_email_reaches_bookker_and_the_password_is_submitted_once(self):
        page = Mock(url=signin.BOOKKER + "/#/login")
        page.locator.return_value.count = AsyncMock(return_value=0)
        page.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=0)
        ms_email_sent = False
        submitted = []

        async def step(page, origin, selector, value):
            nonlocal ms_email_sent
            if origin == signin.BOOKKER:
                submitted.append((origin, value))
                page.url = signin.MICROSOFT + "/authorize"
                return True
            if selector == signin.MICROSOFT_EMAIL:
                ms_email_sent = True
            elif not ms_email_sent:
                return False
            submitted.append((origin, value))
            return True

        with patch.object(signin, "enter_field", side_effect=step):
            outcome = await signin.advance_sign_in(SimpleNamespace(pages=[page]), self.login)
        self.assertEqual(outcome, "submitted")
        self.assertEqual(submitted, [(signin.BOOKKER, self.login["email"]), (signin.MICROSOFT, self.login["email"]),
                                     (signin.MICROSOFT, self.login["password"])])

    async def test_hands_off_at_another_provider_or_at_an_existing_mfa_prompt(self):
        for origin in ("https://company.example.test", signin.MICROSOFT + ".example.test"):
            with self.subTest(origin=origin), patch.object(signin, "enter_field", new_callable=AsyncMock) as submit:
                page = Mock(url=origin)
                page.locator.return_value.count = AsyncMock(return_value=1)
                result = await signin.advance_sign_in(SimpleNamespace(pages=[page]), self.login)
                self.assertEqual(result, "password_site")
                submit.assert_not_awaited()
        page = Mock(url=signin.MICROSOFT + "/verify")
        page.locator.return_value.count = AsyncMock(return_value=1)
        with patch.object(signin, "enter_field", new_callable=AsyncMock) as submit:
            self.assertEqual(await signin.advance_sign_in(SimpleNamespace(pages=[page]), self.login), "verification")
            submit.assert_not_awaited()
