"""Keep a saved Bookker session active by visiting authenticated Bookings."""

import argparse
import asyncio
import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from parking_booking import write_json
from parking_notify import RenewalMail, alert_expiry, session_generation
from parking_schedule import PRODUCTION
from parking_viewer import SignInRequired, validate_session


@contextmanager
def session_lock(path, *, nonblocking=False):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        except BlockingIOError:
            if not nonblocking:
                raise
            yield False
            return
        yield True


async def keep_active(state_dir, base_url, *, notify=None):
    session = state_dir / "session.json"
    if not session.exists():
        return "awaiting_sign_in"
    with session_lock(state_dir / "keepalive.lock", nonblocking=True) as acquired:
        if not acquired:
            return "already_running"
        return await refresh_session(session, base_url, notify=notify)


async def refresh_session(session, base_url, *, notify=None):
    generation = session_generation(session)
    expired = session.parent / "keepalive-sign-in.json"
    try:
        if json.loads(expired.read_bytes()) == {"generation": generation}:
            # Already known expired. Re-alerting is suppressed per generation.
            if notify:
                notify(generation)
            return "sign_in_required"
    except (FileNotFoundError, ValueError):
        pass

    original = json.loads(session.read_bytes())
    try:
        async with asyncio.timeout(45):
            refreshed = await validate_session(base_url, original)
    except SignInRequired:
        refreshed = None

    # A phone sign-in can complete while the browser is visiting Bookings.
    with session_lock(session.with_suffix(".lock")):
        if session_generation(session) != generation:
            return "session_replaced"
        if refreshed is None:
            # Wait for a new sign-in before contacting Bookker again. Alert now, hours
            # before any release, so the phone renewal never has to happen at dawn.
            write_json(expired, {"generation": generation})
            if notify:
                notify(generation)
            return "sign_in_required"
        if refreshed != original:
            write_json(session, refreshed)
            return "refreshed"
        return "active"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    parser.add_argument("--no-alert", action="store_true", help="Detect expiry without sending mail")
    args = parser.parse_args(argv)
    alert = {}

    def notify(generation):
        session = args.state_dir / "session.json"
        occurrence = PRODUCTION.next_occurrence(datetime.now(timezone.utc))
        try:
            alert["alert"] = alert_expiry(session, generation, occurrence, RenewalMail)
        except OSError:
            alert["alert"] = "state_error"

    try:
        outcome = asyncio.run(keep_active(
            args.state_dir, os.environ.get("BOOKKER_URL", "https://webapp.bookkercorp.com/"),
            notify=None if args.no_alert else notify,
        ))
    except Exception:
        # Browser errors may contain URLs or account data. Keep journal output private.
        outcome = "check_failed"
    print(json.dumps({"event": "session_keepalive", "outcome": outcome, **alert}), flush=True)
    return int(outcome == "check_failed")


if __name__ == "__main__":
    raise SystemExit(main())
