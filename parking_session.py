"""Keep a saved Bookker session active by visiting authenticated Bookings."""

import argparse
import asyncio
import fcntl
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bookker_common import write_json
from parking_notify import RenewalMail, alert_expiry, alert_renewal_due, renewal_due, session_generation
from parking_schedule import PRODUCTION
from parking_viewer import SignInRequired, validate_session

VISIT_TIMEOUT = 45
RETRY_DELAY = 60
MAX_ATTEMPTS = 3
RELEASE_RUNTIME = Path("/run/bookker-release")
LOCK_POLL = 0.1


@contextmanager
def session_lock(path, *, nonblocking=False, timeout=0.0):
    """Take an exclusive lock. With nonblocking, retry for up to timeout seconds, then yield False."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            except BlockingIOError:
                if not nonblocking:
                    raise
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(LOCK_POLL, remaining))
                    continue
                yield False
                return
            break
        yield True


async def keep_active(state_dir, base_url, *, notify=None):
    session = state_dir / "session.json"
    if not session.exists():
        return "awaiting_sign_in"
    with session_lock(state_dir / "keepalive.lock", nonblocking=True) as acquired:
        if not acquired:
            return "already_running"
        return await refresh_session(session, base_url, notify=notify)


def release_has_priority(*, starting_visit=False):
    if RELEASE_RUNTIME.is_dir():
        return True
    if not PRODUCTION.enabled:
        return False
    now = datetime.now(timezone.utc)
    return bool(PRODUCTION.active(now) or (
        starting_visit and PRODUCTION.active(now + timedelta(seconds=VISIT_TIMEOUT))
    ))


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

    if generation == "missing":
        return "awaiting_sign_in"
    try:
        original = json.loads(session.read_bytes())
    except FileNotFoundError:
        return "session_replaced"
    for attempt in range(MAX_ATTEMPTS):
        if session_generation(session) != generation:
            return "session_replaced"
        if release_has_priority(starting_visit=True):
            return "release_in_progress"
        try:
            async with asyncio.timeout(VISIT_TIMEOUT):
                refreshed = await validate_session(base_url, original)
        except SignInRequired:
            refreshed = None
        except Exception:
            # Keep the check lock during backoff, leaving the write lock free
            # for a phone renewal. Never log the exception or its browser URLs.
            if session_generation(session) != generation:
                return "session_replaced"
            if release_has_priority():
                return "release_in_progress"
            if attempt == MAX_ATTEMPTS - 1:
                return "check_failed"
            await asyncio.sleep(RETRY_DELAY)
            continue
        break

    # A phone sign-in can complete while the browser is visiting Bookings.
    with session_lock(session.with_suffix(".lock")):
        if session_generation(session) != generation:
            return "session_replaced"
        if release_has_priority():
            return "release_in_progress"
        if refreshed is None:
            write_json(expired, {"generation": generation})
        elif refreshed != original:
            write_json(session, refreshed)
            return "refreshed"
        else:
            return "active"
    if notify:
        notify(generation)
    return "sign_in_required"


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
    lapse = renewal_due(args.state_dir) if outcome in ("refreshed", "active") else None
    if lapse is not None:
        alert["renewal_due"] = lapse.isoformat()
        if not args.no_alert:
            try:
                alert["renewal_alert"] = alert_renewal_due(args.state_dir, lapse, RenewalMail)
            except OSError:
                alert["renewal_alert"] = "state_error"
    print(json.dumps({"event": "session_keepalive", "outcome": outcome, **alert}), flush=True)
    return int(outcome == "check_failed")


if __name__ == "__main__":
    raise SystemExit(main())
