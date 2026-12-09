"""Send a single renewal notification for each installed session generation."""

import json
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from hashlib import sha256
from urllib.parse import urlsplit

from bookker_common import write_json
from parking_schedule import ZONE

SIGNED_IN = "signed-in.json"
# Microsoft asked for a new interactive sign-in seven days after the last one
# (2026-11-30 17:00 to 2026-12-07), even though the session had been used in
# between, so keeping it busy does not extend it. Warn a day before that.
SIGN_IN_LIFETIME = timedelta(days=7)
RENEW_AHEAD = timedelta(days=1)


def renewal_origin():
    url = urlsplit(os.environ.get("BOOKKER_RENEWAL_URL", ""))
    if (url.scheme != "https" or not url.hostname or not url.hostname.endswith(".ts.net")
            or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment):
        raise ValueError("Set BOOKKER_RENEWAL_URL to the private Tailscale HTTPS origin")
    port = url.port
    authority = f"{url.hostname}:{port}" if port not in (None, 443) else url.hostname
    return f"https://{authority}"


class RenewalMail:
    def __init__(self):
        self.host = os.environ["BOOKKER_SMTP_HOST"]
        self.port = int(os.environ.get("BOOKKER_SMTP_PORT") or "465")
        self.sender = os.environ["BOOKKER_SMTP_FROM"]
        self.recipient = os.environ["BOOKKER_SMTP_TO"]
        self.login = os.environ.get("BOOKKER_SMTP_USER")
        self.password = os.environ.get("BOOKKER_SMTP_PASSWORD")
        if (not all((self.host, self.sender, self.recipient)) or not 1 <= self.port <= 65535
                or bool(self.login) != bool(self.password)):
            raise ValueError("Incomplete SMTP settings")
        self.link = renewal_origin() + "/"

    def message(self, occurrence=None, *, expiry=False, due=None):
        mail = EmailMessage()
        mail["From"] = self.sender
        mail["To"] = self.recipient
        if due:
            lapse = due.astimezone(ZONE)
            mail["Subject"] = f"Renew Bookker sign-in before {lapse:%a %d %b %H:%M}"
            window = (f"The Bookker sign-in still works, but Microsoft is expected to ask for it again "
                      f"around {lapse:%Y-%m-%d %H:%M %Z}.\nRenew it now so no parking release meets it signed out.")
        elif occurrence:
            release = occurrence.release.astimezone(ZONE)
            close = occurrence.close.astimezone(ZONE)
            mail["Subject"] = f"Bookker sign-in needed for parking on {occurrence.target}"
            window = (f"Bookker parking for {occurrence.target} needs sign-in.\n"
                      f"Release window: {release:%Y-%m-%d %H:%M:%S %Z} through {close:%Y-%m-%d %H:%M:%S %Z}.")
        elif expiry:
            mail["Subject"] = "Bookker sign-in needed"
            window = ("The saved Bookker session needs sign-in.\n"
                      "No parking release is scheduled yet, so renew before enabling one.")
        else:
            mail["Subject"] = "Bookker renewal notification test"
            window = "This tests delivery of the Bookker parking renewal link."
        mail.set_content(f"{window}\n\nConnect your phone to Tailscale, open the private page and tap Start sign-in:\n"
                         f"{self.link}\n\nAfter completing Bookker sign-in and MFA, tap Verify and save.")
        return mail

    def send(self, mail):
        with smtplib.SMTP_SSL(self.host, self.port, timeout=8, context=ssl.create_default_context()) as smtp:
            if self.login:
                smtp.login(self.login, self.password)
            refused = smtp.send_message(mail)
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)


def session_generation(session):
    try:
        stat = session.stat()
    except FileNotFoundError:
        return "missing"
    identity = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
    return sha256(repr(identity).encode()).hexdigest()


def record_sign_in(state_dir, at):
    """Remember when a person last completed an interactive sign-in."""
    write_json(state_dir / SIGNED_IN, {"at": at.astimezone(timezone.utc).isoformat()})


def sign_in_lapse(state_dir):
    """When the last interactive sign-in is expected to lapse, or None if unrecorded."""
    try:
        at = datetime.fromisoformat(json.loads((state_dir / SIGNED_IN).read_bytes())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return at + SIGN_IN_LIFETIME if at.tzinfo else None


def renew_by_label(state_dir):
    """The expected lapse as a short Madrid label, or None if unrecorded."""
    lapse = sign_in_lapse(state_dir)
    return f"{lapse.astimezone(ZONE):%a %d %b %H:%M}" if lapse else None


def renewal_due(state_dir, now=None):
    """The expected lapse once it is within RENEW_AHEAD of now (or past), else None."""
    lapse = sign_in_lapse(state_dir)
    now = now or datetime.now(timezone.utc)
    return lapse if lapse is not None and now >= lapse - RENEW_AHEAD else None


def alert_renewal_due(state_dir, lapse, make_mail):
    """Mail once per sign-in that it is about to lapse."""
    try:
        mailer = make_mail()
        message = mailer.message(due=lapse)
    except (KeyError, ValueError):
        return "unconfigured"
    try:
        write_json(state_dir / f"renewal-due-{lapse:%Y%m%dT%H%M%S}.json", {"lapse": lapse.isoformat()},
                   exclusive=True)
    except FileExistsError:
        return "suppressed"
    try:
        mailer.send(message)
    except Exception:
        return "delivery_unverified"
    return "sent"


def sign_in_needed(state_dir, now=None):
    """Why the saved session needs a phone sign-in, or None when nothing says so.

    Reads only the markers the session check and the release leave for the current
    session file, and that file's metadata. A new sign-in replaces the session
    file, which changes its generation and retires every marker at once.
    """
    session = state_dir / "session.json"
    try:
        generation = session_generation(session)
        if generation == "missing":
            return "No saved Bookker session"
        try:
            marker = json.loads((state_dir / "keepalive-sign-in.json").read_bytes())
        except (FileNotFoundError, ValueError):
            marker = None
        if marker == {"generation": generation}:
            return "The last session check needs a new sign-in"
        if (state_dir / f"expiry-{generation}.json").exists():
            return "A parking release found the session signed out"
    except OSError:
        return None
    lapse = renewal_due(state_dir, now)
    if lapse is not None:
        return f"Microsoft is expected to ask again around {lapse.astimezone(ZONE):%a %d %b %H:%M}"
    return None


def alert_expiry(session, generation, occurrence, make_mail):
    if generation != session_generation(session):
        return "session_replaced"
    try:
        mailer = make_mail()
        message = mailer.message(occurrence, expiry=True)
    except (KeyError, ValueError):
        return "unconfigured"
    # One alert per installed session, whichever worker notices the expiry first.
    claim = session.parent / f"expiry-{generation}.json"
    try:
        # Claim before SMTP so concurrent workers and interrupted sends cannot duplicate an alert.
        target = occurrence.target.isoformat() if occurrence else None
        write_json(claim, {"target_date": target}, exclusive=True)
    except FileExistsError:
        return "suppressed"
    try:
        mailer.send(message)
    except Exception:
        return "delivery_unverified"
    return "sent"
