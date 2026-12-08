"""Scheduled parking oneshot and systemd timer generator."""

import argparse
import json
import os
import smtplib
import socket
import ssl
import subprocess
import threading
import time
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from bookker_bot import BookkerClient
from bookker_common import MADRID
from parking_api import (
    ACCESS_PATH, CONFIRMED, ApiProblem, ApiSession, batched, capturing, classify, listed_slots, open_signed_in,
    ordered_slots, parking_floor, parking_on,
)
import parking_desk
from parking_fanout import ReleaseWindow, direct_release
from parking_notify import RenewalMail, alert_expiry, record_sign_in, session_generation
from parking_schedule import (
    DEFAULT_FANOUT, EXAMPLE, MAX_FANOUT, PRODUCTION, Schedule, ZONE, render_preflight_timer, render_timer,
)
from parking_session import RELEASE_RUNTIME, session_lock

KEEPALIVE_TIMER = "bookker-keepalive.timer"
KEEPALIVE_SERVICE = "bookker-keepalive.service"
# Warm-up takes under four seconds, so a guard lock may hold the worker until
# GUARD_MARGIN before release, and never longer than GUARD_WAIT.
GUARD_WAIT = timedelta(seconds=30)
GUARD_MARGIN = timedelta(seconds=15)


class WallClock:
    def now(self):
        return datetime.now(timezone.utc)

    def sleep(self, seconds):
        time.sleep(seconds)

    def monotonic(self):
        return time.monotonic()


def journal(record):
    print(json.dumps(record, ensure_ascii=False), flush=True)


def notification_test():
    try:
        mailer = RenewalMail()
        mail = mailer.message()
    except Exception:
        outcome = "unconfigured"
    else:
        try:
            mailer.send(mail)
        except smtplib.SMTPAuthenticationError:
            outcome = "relay_authentication_failed"
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            outcome = "relay_rejected"
        except (smtplib.SMTPConnectError, ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError):
            outcome = "relay_connection_failed"
        except Exception:
            outcome = "delivery_unverified"
        else:
            outcome = "sent"
    journal({"event": "notification_test", "outcome": outcome})
    return int(outcome != "sent")


def release_guard(phase):
    """Suspend keepalive in the service account's user manager and restore its activity."""
    runtime = f"/run/user/{os.getuid()}"
    environment = {**os.environ, "XDG_RUNTIME_DIR": runtime,
                   "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"}
    restore = RELEASE_RUNTIME / "restore-keepalive"

    def control(*arguments, timeout):
        return subprocess.run(
            ["/usr/bin/systemctl", "--user", *arguments], env=environment,
            stdout=subprocess.PIPE, text=True, timeout=timeout, check=True,
        ).stdout.strip()

    operation = "inspect_timer" if phase == "pause" else "restore_timer"
    try:
        if phase == "pause":
            activity = control("show", "-p", "ActiveState", "--value", KEEPALIVE_TIMER, timeout=1)
            if activity in {"active", "activating", "reloading"}:
                restore.touch()
            operation = "stop_keepalive"
            control("stop", KEEPALIVE_TIMER, KEEPALIVE_SERVICE, timeout=4)
        elif restore.exists():
            control("start", KEEPALIVE_TIMER, timeout=3)
    except (OSError, subprocess.SubprocessError) as error:
        journal({"event": "release_guard", "operation": operation, "outcome": "failed",
                 "error": type(error).__name__})
        return 1
    journal({"event": "release_guard", "operation": operation, "outcome": "ok"})
    return 0


def run_release(schedule, clock, state, make_client, emit, *, dry_run, keep_duplicates=False, guard_keepalive=False):
    if not schedule.enabled:
        emit({"event": "exit", "outcome": "disabled", "reason": "Production release settings are incomplete."})
        return "disabled", {}
    at = clock.now()
    occurrence = schedule.active(at)
    if occurrence is None:
        emit({"event": "exit", "at": at.isoformat(), "outcome": "missed",
              "reason": "No selected Madrid release is in its warm-up or late-start window."})
        return "missed", {}

    lock_emit = threading.Lock()

    def record(line):
        # Concurrent attempts share one journal stream.
        with lock_emit:
            emit(line)

    window = ReleaseWindow(occurrence, clock, record)
    window.note("wake", at=at, dry_run=dry_run, requests=schedule.fanout)
    target = occurrence.target.isoformat()
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as locks:
            if not locks.enter_context(session_lock(state / f"{target}.lock", nonblocking=True)):
                window.note("exit", outcome="competing", reason="A worker already owns this target date.")
                return "competing", {}
            session = state / "session.json"
            if guard_keepalive:
                # The start hook normally stops keepalive first. If it could not, a
                # surviving check yields at its next checkpoint, and a phone renewal
                # holds the write lock only to save. Wait for either, but keep the
                # warm-up margin, then refuse to open a competing browser.
                latest = occurrence.release - GUARD_MARGIN
                for lock_path in (state / "keepalive.lock", session.with_suffix(".lock")):
                    wait = max(0.0, min(GUARD_WAIT.total_seconds(), (latest - clock.now()).total_seconds()))
                    if not locks.enter_context(session_lock(lock_path, nonblocking=True, timeout=wait)):
                        window.note("exit", outcome="error", reason=f"Release guard could not take {lock_path.name}.")
                        return "error", {}
            generation = session_generation(session)
            status, message, detail = direct_release(
                schedule, occurrence, state, clock, lambda: make_client(session), record,
                dry_run=dry_run, keep_duplicates=keep_duplicates,
            )
            keeper = detail.pop("retained_booking", None)
            if not dry_run and (status == "already_booked" or (status == "confirmed" and keeper)):
                def follow_up(api):
                    floors = parking_floor_ids(api, schedule)
                    return reconcile_desk_date(api, floors, occurrence.target, state, clock, keeper=keeper)

                outcome, submissions = desk_result(
                    lambda: with_session(session, follow_up, make_client=make_client))
                window.note("desk_reconciliation", outcome=outcome, submissions=submissions)
            expired = bool(detail.pop("session_expired", False))
            if (status == "auth_required" or expired) and not dry_run:
                try:
                    notice = alert_expiry(session, generation, occurrence, RenewalMail)
                except OSError:
                    notice = "state_error"
                window.note("expiry_alert", outcome=notice)
    except Exception:
        status, message, detail = "error", "The worker could not access its local state or browser runtime.", {}
    window.note("exit", outcome=status, reason=message, **detail)
    return status, detail


def make_bookker_client(session):
    return BookkerClient(base_url=os.environ.get("BOOKKER_URL", "https://webapp.bookkercorp.com/"),
                         auth_state_path=session, channel=os.environ.get("PLAYWRIGHT_CHANNEL") or None)


def with_session(session, work, *, make_client=None):
    """Open the saved session, hand an ApiSession to `work`, and always close up."""
    client, capture = capturing(lambda: (make_client or make_bookker_client)(session))
    try:
        open_signed_in(client, capture, timezone_id=MADRID)
        return work(ApiSession(client.page, capture.headers))
    finally:
        client.close()


def parking_floor_ids(api, schedule):
    access = api.call(ACCESS_PATH)
    floors = [parking_floor(access, schedule.building, floor)[1].get("id") for floor in schedule.floors]
    if not all(isinstance(floor, str) and floor for floor in floors) or len(set(floors)) != len(floors):
        raise ApiProblem("Bookker did not return distinct parking floor IDs.")
    return set(floors)


def parking_dates(rows, floors, *, keeper=None):
    days = set()
    for row in rows:
        if str(row.get("status", "")).upper() not in CONFIRMED:
            continue
        resource = row.get("resource") or {}
        if (resource.get("floor") or {}).get("id") not in floors:
            continue
        booking = row.get("id")
        if not booking or not resource.get("id"):
            raise ApiProblem("Incomplete active parking row.")
        if keeper is None or booking == keeper:
            days.add(parking_desk.date_at(row.get("startDate")))
    return days


def reconcile_desk_date(api, floors, day, state, clock, *, submit=True, keeper=None):
    rows = api.bookings(day, day)
    if day not in parking_dates(rows, floors, keeper=keeper):
        return "parking_unverified", 0
    return parking_desk.reconcile(api, rows, day, state, floors,
                                  today=clock.now().astimezone(ZONE).date(), submit=submit)


def desk_result(work):
    try:
        return work()
    except Exception:
        # Bookker exceptions can contain session or account material.
        return "uncertain", 0


def reconcile_parked_desks(schedule, state, first, last, clock, *, submit, emit=journal):
    """Find dates from Bookings, then recheck each under the release date lock."""
    def work(api):
        floors = parking_floor_ids(api, schedule)
        days = parking_dates(api.bookings(first, last), floors)
        failed = False
        for day in sorted(day for day in days if first <= day <= last):
            with session_lock(state / f"{day}.lock", nonblocking=True) as acquired:
                if acquired:
                    outcome, submissions = desk_result(
                        lambda: reconcile_desk_date(api, floors, day, state, clock, submit=submit))
                else:
                    outcome, submissions = "competing", 0
                emit({"event": "desk_reconciliation", "target_date": day.isoformat(),
                      "outcome": outcome, "submissions": submissions})
                failed |= outcome in {"uncertain", "competing", "refused"}
        return int(failed)

    try:
        return with_session(state / "session.json", work)
    except Exception:
        emit({"event": "desk_scan", "outcome": "uncertain", "submissions": 0})
        return 1


def book_parking(schedule, state, target, floors, clock, *, confirm, emit=journal):
    """Book one whole-day space now, for a date whose release has already opened.

    Tries the named floors in order, and on each only the slots Bookker lists as
    free, one request at a time, so at most one reservation is created. The
    result is settled by Bookker's own list, then the desk follows as after a
    release. Without confirm it only reports what it would ask for.
    """
    def work(api):
        identities = {name: api.identity(schedule.building, name)
                      for name in dict.fromkeys((*floors, *schedule.floors))}
        reserved = api.bookings(target, target)
        # The daily cap counts parking on any floor.
        if any(parking_on(row, identity, target) for identity in identities.values() for row in reserved):
            emit({"event": "book", "target_date": target.isoformat(), "outcome": "already_booked"})
            return "already_booked"
        for index, name in enumerate(floors):
            identity = identities[name]
            free = {row.get("id") for row in api.free(identity, target).get("freeResources") or ()}
            slots = [slot for slot in ordered_slots(identity.slots, schedule.preferred_slots) if slot[0] in free]
            emit({"event": "availability_observed", "target_date": target.isoformat(), "floor": index,
                  "free": len(slots)})
            if not slots:
                continue
            if not confirm:
                emit({"event": "book", "target_date": target.isoformat(), "outcome": "preview", "floor": index,
                      "reason": "Rerun with --confirm to reserve the first free space."})
                return "preview"
            answer = api.reserve(identity, target, batched(slots, 1), timeout=2_000)
            outcomes = [classify(result) for result in answer["results"]]
            listed = listed_slots(api.bookings(target, target), identity, target)
            if listed:
                booking = next(iter(listed.values()))
                emit({"event": "book", "target_date": target.isoformat(), "outcome": "confirmed", "floor": index,
                      "requests": len(outcomes), "listed": len(listed), "booking": booking})
                floor_ids = {identity.floor for identity in identities.values()}
                outcome, submissions = desk_result(
                    lambda: reconcile_desk_date(api, floor_ids, target, state, clock, keeper=booking))
                emit({"event": "desk_reconciliation", "target_date": target.isoformat(),
                      "outcome": outcome, "submissions": submissions})
                return "confirmed"
            for status in ("auth_required", "already_booked", "unknown"):
                if status in outcomes:
                    emit({"event": "book", "target_date": target.isoformat(), "outcome": status, "floor": index,
                          "requests": len(outcomes)})
                    return status
        emit({"event": "book", "target_date": target.isoformat(), "outcome": "unavailable"})
        return "unavailable"

    with session_lock(state / f"{target}.lock", nonblocking=True) as acquired:
        if not acquired:
            emit({"event": "book", "target_date": target.isoformat(), "outcome": "competing"})
            return 1
        try:
            outcome = with_session(state / "session.json", work)
        except ApiProblem as problem:
            outcome = "auth_required" if problem.expired else "error"
            emit({"event": "book", "target_date": target.isoformat(), "outcome": outcome, "reason": problem.reason})
        except Exception:
            # Browser errors may contain session or account material.
            outcome = "error"
            emit({"event": "book", "target_date": target.isoformat(), "outcome": outcome})
    return int(outcome not in {"confirmed", "preview", "already_booked"})


def show_bookings(session, first, last):
    def work(api):
        for booking in api.bookings(first, last):
            start = datetime.fromtimestamp(booking["startDate"] / 1000, ZONE)
            end = datetime.fromtimestamp(booking["endDate"] / 1000, ZONE)
            resource = booking.get("resource") or {}
            journal({"event": "booking", "booking": booking.get("id"), "status": booking.get("status"),
                     "date": start.date().isoformat(), "from": f"{start:%H:%M}", "to": f"{end:%H:%M}",
                     "space": resource.get("name"), "floor": (resource.get("floor") or {}).get("id")})
    return with_session(session, work)


def cancel_booking(session, booking, *, confirm):
    if not confirm:
        journal({"event": "cancel", "booking": booking, "outcome": "preview",
                 "reason": "Rerun with --confirm to delete this reservation."})
        return 0
    gone = with_session(session, lambda api: api.cancel(booking))
    journal({"event": "cancel", "booking": booking, "outcome": "cancelled" if gone else "unknown"})
    return int(not gone)


def exit_code(status, detail):
    # A reservation the operator still has to cancel also fails the oneshot.
    return int(status in {"error", "uncertain"} or bool(detail.get("duplicates_pending")))


def iso_date(value):
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")
    return parsed


def madrid_moment(value):
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DDTHH:MM:SS in Europe/Madrid local time")
    if moment.tzinfo or moment.microsecond:
        raise argparse.ArgumentTypeError("use a Madrid wall time without an offset, at whole-second precision")
    return moment


def one_off(args, parser):
    """Build a single-occurrence policy for an operator-run live test."""
    schedule = Schedule(args.at.time(), (args.at.date().weekday(),), args.building, args.floor,
                        fanout=args.fanout, fallback_floors=tuple(args.fallback_floor or ()))
    occurrence = schedule.occurrence(args.at.date())
    if occurrence is None:
        parser.error("That Madrid wall time does not exist on that date. Choose another instant.")
    # The 2026-12-05 test released on a Saturday and so parked on Saturday 12-12.
    if occurrence.target.weekday() >= 5 and not args.allow_weekend:
        parser.error(f"That instant parks on {occurrence.target:%A %Y-%m-%d}. "
                     "Choose a weekday release, or pass --allow-weekend.")
    return schedule, occurrence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run once within the current production release window")
    run.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    run.add_argument("--dry-run", action="store_true", help="Verify the final selection without submitting")
    run.add_argument("--keep-duplicates", action="store_true",
                     help="Leave every accepted reservation in place instead of keeping one")
    run.add_argument("--guard-keepalive", action="store_true",
                     help="Exclude keepalive and session writes while the production release is running")
    live = commands.add_parser("live-test", help="Run one operator-chosen release instant against real Bookker")
    live.add_argument("--at", type=madrid_moment, required=True, metavar="YYYY-MM-DDTHH:MM:SS",
                      help="The Madrid release instant to target. The parking date is seven days later.")
    live.add_argument("--building", required=True)
    live.add_argument("--floor", required=True)
    live.add_argument("--fanout", type=int, default=DEFAULT_FANOUT, choices=range(1, MAX_FANOUT + 1),
                      metavar=f"1-{MAX_FANOUT}", help="Concurrent reservation requests, one per slot")
    live.add_argument("--fallback-floor", action="append", metavar="FLOOR",
                      help="Floor to try once the one above is full; repeatable, in order")
    live.add_argument("--state-dir", type=Path, required=True,
                      help="State directory holding session.json, normally /var/lib/bookker-parking")
    live.add_argument("--confirm", action="store_true",
                      help="Submit for real. Without it the attempts stop at the reviewed form.")
    live.add_argument("--keep-duplicates", action="store_true",
                      help="Leave every accepted reservation in place for inspection")
    live.add_argument("--plan", action="store_true", help="Print the wake, release and target instants and exit")
    live.add_argument("--allow-weekend", action="store_true",
                      help="Allow a release whose parking date falls on a Saturday or Sunday")
    bookings = commands.add_parser("bookings", help="List the account's reservations")
    bookings.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    bookings.add_argument("--from-date", type=iso_date, metavar="YYYY-MM-DD",
                          help="First local date to list. Defaults to today.")
    bookings.add_argument("--to-date", type=iso_date, metavar="YYYY-MM-DD",
                          help="Last local date to list, inclusive. Defaults to four weeks out.")
    desks = commands.add_parser("reconcile-desks", help="Reconcile desks for dates already holding parking")
    desks.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    desks.add_argument("--to-date", type=iso_date, metavar="YYYY-MM-DD",
                       help="Last Madrid date to scan, inclusive. Defaults to four weeks out.")
    desks.add_argument("--confirm", action="store_true", help="Submit for real. Without this, only preview.")
    book = commands.add_parser("book", help="Book one parking space now for a date already released")
    book.add_argument("--date", type=iso_date, required=True, metavar="YYYY-MM-DD", help="Madrid parking date")
    book.add_argument("--floor", action="append", metavar="FLOOR",
                      help="Floor to try, repeatable, in order. Defaults to the production floors.")
    book.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    book.add_argument("--allow-weekend", action="store_true", help="Allow a Saturday or Sunday date")
    book.add_argument("--confirm", action="store_true", help="Reserve for real. Without this, only preview.")
    cancel = commands.add_parser("cancel", help="Delete one reservation by its id")
    cancel.add_argument("--booking", required=True, help="Reservation id, as `bookings` prints it")
    cancel.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    cancel.add_argument("--confirm", action="store_true", help="Delete it. Without this the command only previews.")
    save = commands.add_parser("save-session", help="Sign in with a visible browser and save the session")
    save.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    timer = commands.add_parser("timer", help="Render a systemd calendar timer")
    timer.add_argument("--example", action="store_true", help="Render a sample timer for offline inspection")
    timer.add_argument("--preflight", action="store_true", help="Render the user keepalive calendar")
    guard = commands.add_parser("release-guard", help="Suspend or restore keepalive for the production system unit")
    guard.add_argument("phase", choices=("pause", "resume"))
    commands.add_parser("notification-test", help="Send a test email without opening Bookker")
    args = parser.parse_args(argv)

    if args.command == "timer":
        try:
            render = render_preflight_timer if args.preflight else render_timer
            print(render(EXAMPLE if args.example else PRODUCTION), end="")
        except ValueError as error:
            parser.error(str(error))
        return 0
    if args.command == "release-guard":
        return release_guard(args.phase)
    if args.command == "bookings":
        first = args.from_date or datetime.now(ZONE).date()
        show_bookings(args.state_dir / "session.json", first, args.to_date or first + timedelta(days=28))
        return 0
    if args.command == "reconcile-desks":
        clock = WallClock()
        today = clock.now().astimezone(ZONE).date()
        if args.to_date and args.to_date < today:
            desks.error("--to-date must be today or later in Madrid")
        return reconcile_parked_desks(PRODUCTION, args.state_dir, today, args.to_date or today + timedelta(days=28),
                                      clock, submit=args.confirm)
    if args.command == "book":
        clock = WallClock()
        today = clock.now().astimezone(ZONE).date()
        if not today <= args.date <= today + timedelta(days=7):
            book.error("--date must be from today through seven days ahead, once its release has opened")
        if args.date.weekday() >= 5 and not args.allow_weekend:
            book.error(f"{args.date:%A %Y-%m-%d} is a weekend day. Pass --allow-weekend to book it anyway.")
        floors = tuple(dict.fromkeys(args.floor or PRODUCTION.floors))
        return book_parking(PRODUCTION, args.state_dir, args.date, floors, clock, confirm=args.confirm)
    if args.command == "cancel":
        return cancel_booking(args.state_dir / "session.json", args.booking, confirm=args.confirm)
    if args.command == "save-session":
        client = make_bookker_client(args.state_dir / "session.json")
        client.headless = False
        client.save_session()
        record_sign_in(args.state_dir, datetime.now(timezone.utc))
        return 0
    if args.command == "notification-test":
        return notification_test()
    if args.command == "live-test":
        schedule, occurrence = one_off(args, parser)
        if args.plan:
            journal({"event": "live_test_plan", "requests": schedule.fanout,
                     "floors": list(schedule.floors),
                     "wake_at": occurrence.wake.astimezone(ZONE).isoformat(),
                     "release_at": occurrence.release.astimezone(ZONE).isoformat(),
                     "close_at": occurrence.close.astimezone(ZONE).isoformat(),
                     "target_date": occurrence.target.isoformat(),
                     "target_weekday": f"{occurrence.target:%A}",
                     "submits": bool(args.confirm), "keep_duplicates": bool(args.keep_duplicates)})
            return 0
        return exit_code(*run_release(schedule, WallClock(), args.state_dir, make_bookker_client, journal,
                                     dry_run=not args.confirm, keep_duplicates=args.keep_duplicates))
    return exit_code(*run_release(PRODUCTION, WallClock(), args.state_dir, make_bookker_client, journal,
                                  dry_run=args.dry_run, keep_duplicates=args.keep_duplicates,
                                  guard_keepalive=args.guard_keepalive))


if __name__ == "__main__":
    raise SystemExit(main())
