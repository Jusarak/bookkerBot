"""Enroll and use the optional Microsoft credential for phone-initiated sign-in."""

import asyncio
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

from parking_booking import same_origin


BOOKKER = "https://webapp.bookkercorp.com"
MICROSOFT = "https://login.microsoftonline.com"
CREDS = ["/usr/bin/systemd-creds", "--user", "--name=bookker-phone-microsoft"]
BOOKKER_EMAIL = 'app-login input[type="email"][name="email"]:visible'
MICROSOFT_EMAIL = 'input:is([name="loginfmt"], #usernameEntry, [type="email"]):visible'
PASSWORD = ('input[type="password"]:is([name="passwd"], [name="password"], [autocomplete="current-password"], '
            '#i0118, #passwordEntry):not([autocomplete="new-password"]):visible')
VERIFY = re.compile(r"^(?:Approve (?:the |a )?sign[- ]in request|Check your Authenticator app|"
                    r"Enter (?:verification |security )?code|Aprobar (?:la )?solicitud de inicio de sesión)$", re.I)


def credential_file():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "bookker" / "microsoft-login.cred"


def save_login(path, email, password):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps({"email": email, "password": password}).encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            subprocess.run([*CREDS, "encrypt", "-", "-"], input=payload, stdout=temp,
                           stderr=subprocess.DEVNULL, check=True, timeout=20)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def load_login(path):
    result = subprocess.run([*CREDS, "decrypt", str(path), "-"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=8)
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) and data[key] for key in ("email", "password")
    ):
        raise ValueError("Invalid saved sign-in")
    return data


async def enter_field(page, origin, selector, value):
    fields = page.locator(selector)
    if await fields.count() != 1:
        return False
    # Pin the input to its document across both filling and the Enter keystroke.
    field = await fields.element_handle(timeout=1200)
    try:
        trusted = """(el, origin) => {
            if (window !== top || location.origin !== origin || !el.isConnected || el.readOnly || el.disabled)
                return false;
            const f = el.form;
            if (!f) return true;
            return new URL(f.action || location.href).origin === origin &&
                Array.from(f.elements).every(e => !e.hasAttribute('formaction') || new URL(e.formAction).origin === origin);
        }"""
        if not await field.evaluate(trusted, origin):
            raise ValueError("Unexpected sign-in form or destination")
        await field.fill(value, timeout=1800)
        if not await field.evaluate(trusted, origin):
            raise RuntimeError("Sign-in field changed")
        await field.press("Enter", timeout=2500)
        return True
    finally:
        await field.dispose()


async def advance_sign_in(context, login):
    bookker_email_sent = microsoft_email_sent = False
    async with asyncio.timeout(22):
        while True:
            page = context.pages[-1]
            if same_origin(page.url, BOOKKER):
                if not bookker_email_sent:
                    bookker_email_sent = await enter_field(page, BOOKKER, BOOKKER_EMAIL, login["email"])
                elif await page.locator('app-login input[type="password"]:visible').count():
                    return "password_site"
            elif same_origin(page.url, MICROSOFT):
                if (await page.locator('input:is([autocomplete="one-time-code"], [name="otc"]):visible').count()
                        or await page.get_by_text(VERIFY).filter(visible=True).count()):
                    return "verification"
                if await enter_field(page, MICROSOFT, PASSWORD, login["password"]):
                    return "submitted"
                if not microsoft_email_sent:
                    microsoft_email_sent = await enter_field(page, MICROSOFT, MICROSOFT_EMAIL, login["email"])
            elif await page.locator('input[type="password"]:visible').count():
                return "password_site"
            await asyncio.sleep(0.2)


async def autofill(context, base_url):
    path = credential_file()
    if not same_origin(base_url, BOOKKER) or not path.is_file():
        return None
    try:
        login = await asyncio.to_thread(load_login, path)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "locked"
    try:
        return await advance_sign_in(context, login)
    except Exception:
        # Hand the browser back on a changed form, failed click or new sign-in method.
        # Playwright exceptions can contain field values and must not reach the journal.
        return "manual"


def main():
    if not sys.stdin.isatty():
        sys.exit("Run this command in your own interactive terminal on the server.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            email = getpass.getpass("Microsoft work email (hidden): ").strip()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
                sys.exit("Enter a Microsoft work email address.")
            password = getpass.getpass("Microsoft password (hidden): ")
        if not password:
            sys.exit("An empty password was not saved.")
        save_login(credential_file(), email, password)
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        sys.exit("Enrollment cancelled.")
    except (OSError, subprocess.SubprocessError):
        sys.exit("Could not save the encrypted credential. Check access to systemd-creds and your config directory.")
    print("Encrypted sign-in saved. On your phone, tap Start sign-in and complete Microsoft's verification.")


if __name__ == "__main__":
    main()
