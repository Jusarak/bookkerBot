"""Concurrent release attempts for every offered space, reconciled to one reservation.

The release instant is the only moment Bookker exposes next week's inventory, so a
sequential search would hand the remaining spaces to faster accounts. Every attempt
warms its own browser, waits on the same synchronized instant, claims a different
rank in the results list and submits as soon as its own form is valid. Bookker may
accept more than one, so the coordinator keeps the lowest-ranked confirmation and
cancels the rest through the existing cancellation flow.
"""

import threading
from dataclasses import dataclass, field

from parking_api import (
    ApiProblem, ApiSession, batched, capturing, classify, listed_slots, ordered_slots, parking_on,
)
from parking_booking import MADRID, BookingProblem, ReleaseClosed, book_parking, outcome, write_json
from parking_cancellation import CancelTarget, cancel_parking
from parking_schedule import ZONE

READBACK_SECONDS = 20
DISPATCH_CAP_MS = 5000
# Bookker answered a create in about 120 ms, so this only bounds a hung request.
BURST_CEILING_MS = 2000
# Worst-to-best is not meaningful across these, so rank them by the operator action each needs.
AGGREGATE = ("unknown", "auth_required", "already_booked", "refused", "unavailable", "missed", "blocked")
STATUS = {"blocked": "error", "unknown": "uncertain"}
DUPLICATE_CHECK = "Cancel the duplicate reservation in Bookker Bookings."


class ReleaseWindow:
    def __init__(self, occurrence, clock, emit, *, attempt=None):
        self.occurrence = occurrence
        self.clock = clock
        self.emit = emit
        self.attempt = attempt

    @property
    def local_today(self):
        return self.clock.now().astimezone(ZONE).date()

    def note(self, event, *, at=None, **fields):
        at = at if at is not None else self.clock.now()
        release = self.occurrence.release
        if self.attempt is not None:
            fields = {"attempt": self.attempt, **fields}
        self.emit({"event": event, "at": at.isoformat(timespec="microseconds"),
                   "release_at": release.astimezone(ZONE).isoformat(),
                   "target_date": self.occurrence.target.isoformat(),
                   "offset_ms": round((at - release).total_seconds() * 1000, 3), **fields})

    def wait(self):
        at = self.clock.now()
        self.note("prepared", at=at)
        seconds = (self.occurrence.release - at).total_seconds()
        if seconds > self.occurrence.warmup.total_seconds():
            raise ReleaseClosed
        if seconds > 0:
            self.clock.sleep(seconds)
        self.dispatch("release_open")

    def remaining(self, *, at=None):
        at = at if at is not None else self.clock.now()
        if at < self.occurrence.release:
            raise ReleaseClosed
        return self.preparation_remaining(at=at)

    def preparation_remaining(self, *, at=None):
        at = at if at is not None else self.clock.now()
        seconds = (self.occurrence.close - at).total_seconds()
        if seconds <= 0:
            raise ReleaseClosed
        return seconds

    def closed(self):
        return self.clock.now() >= self.occurrence.close

    def readback_budget(self):
        deadline = self.clock.monotonic() + READBACK_SECONDS

        def remaining():
            seconds = deadline - self.clock.monotonic()
            if seconds <= 0:
                raise BookingProblem("Reloaded Bookings could not be verified within the readback limit.")
            return seconds

        return remaining

    def dispatch(self, event):
        at = self.clock.now()
        milliseconds = min(DISPATCH_CAP_MS, int(self.remaining(at=at) * 1000))
        if milliseconds < 1:
            raise ReleaseClosed
        self.note(event, at=at)
        return milliseconds


@dataclass
class Attempt:
    slot: int
    result: dict = field(default_factory=dict)

    @property
    def status(self):
        return self.result.get("outcome", "blocked")

    @property
    def confirmed(self):
        return self.status == "confirmed"

    def target(self):
        return CancelTarget(date=self.result["date"], building=self.result["building"],
                            floor=self.result["floor"], space=self.result["space"],
                            reference=self.result.get("confirmation_reference"))


def intent_path(state, target, slot, fanout):
    # A single attempt keeps the original date-keyed path so old intents still reconcile.
    if fanout == 1:
        return state / f"{target}.intent.json"
    return state / f"{target}.attempt-{slot:02d}.intent.json"


def concurrently(work, slots):
    """Run one callable per slot at the same time, or inline for a single slot."""
    if len(slots) == 1:
        work(slots[0])
        return
    threads = [threading.Thread(target=work, args=(slot,), name=f"attempt-{slot:02d}", daemon=True)
               for slot in slots]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def run_attempts(schedule, occurrence, state, make_clock, make_client, emit, *, dry_run):
    """Launch every attempt together and return one Attempt per rank, ordered by rank."""
    target = occurrence.target.isoformat()
    attempts = [Attempt(slot) for slot in range(schedule.fanout)]

    def work(slot):
        attempt = attempts[slot]
        window = ReleaseWindow(occurrence, make_clock(), emit,
                               attempt=slot if schedule.fanout > 1 else None)
        client = None
        try:
            client = make_client()
            attempt.result = book_parking(
                client, building=schedule.building, floor=schedule.floor, from_date=None,
                on_date=occurrence.target, whole_day=True, spot_name=None, spot_id=None,
                confirm_click=not dry_run, submission_state=intent_path(state, target, slot, schedule.fanout),
                result_file=None, release=window, rank=slot,
            )
            if attempt.confirmed:
                window.note("confirmation_observed", reconciled=bool(attempt.result.get("reconciled")))
        except Exception:
            if schedule.fanout == 1:
                raise  # One attempt keeps reporting a runtime failure through the worker itself.
            # book_parking reports its own failures, so this is the browser runtime.
            attempt.result = outcome("blocked", "The attempt could not run its browser.",
                                     "Check the configured Playwright browser runtime.")
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        if schedule.fanout > 1:
            window.note("attempt_exit", outcome=STATUS.get(attempt.status, attempt.status))

    concurrently(work, [attempt.slot for attempt in attempts])
    return attempts


def release_duplicates(attempts, state, make_client, emit, *, window):
    """Cancel every confirmation after the lowest-ranked one, and report both result sets."""
    confirmed = [attempt for attempt in attempts if attempt.confirmed]
    if len(confirmed) < 2:
        return [], []
    keeper, *extras = confirmed
    window.note("duplicates_observed", kept=keeper.slot, cancelling=[attempt.slot for attempt in extras])
    released, unresolved = [], []
    lock = threading.Lock()

    def work(slot):
        attempt = next(extra for extra in extras if extra.slot == slot)
        day = attempt.result["date"]
        client = None
        try:
            client = make_client()
            # A duplicate left behind has to reach the operator, so nothing here may escape.
            result = cancel_parking(client, target=attempt.target(), confirm=True,
                                    state=state / f"{day}.attempt-{slot:02d}.cancel.json",
                                    show_preview=lambda details: None)
            status = result.get("outcome", "unknown")
        except Exception:
            status = "unknown"
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        with lock:
            window.note("duplicate_released", attempt=slot, outcome=status)
            (released if status == "cancelled" else unresolved).append(slot)

    concurrently(work, [attempt.slot for attempt in extras])
    return sorted(released), sorted(unresolved)


def summarize(attempts, *, released=(), unresolved=()):
    """Collapse the fan-out into the single outcome and reason the operator reads."""
    confirmed = [attempt for attempt in attempts if attempt.confirmed]
    counts = {}
    for attempt in attempts:
        status = STATUS.get(attempt.status, attempt.status)
        counts[status] = counts.get(status, 0) + 1
    # One attempt keeps the original single-line journal shape.
    detail = {} if len(attempts) < 2 else {"attempts": len(attempts), "outcomes": dict(sorted(counts.items()))}
    if unresolved:
        detail["duplicates_pending"] = list(unresolved)

    if confirmed:
        if len(attempts) > 1:
            detail["confirmed"] = [attempt.slot for attempt in confirmed]
        if released or unresolved:
            detail["kept"] = confirmed[0].slot
        if released:
            detail["released"] = list(released)
        reason = confirmed[0].result.get("reason", "Reloaded Bookings verified the reservation.")
        if unresolved:
            return "confirmed", f"{reason} A duplicate reservation still needs cancellation.", detail
        return "confirmed", reason, detail
    if attempts and all(attempt.result.get("dry_run") for attempt in attempts):
        return "preview", attempts[0].result.get("reason", "Dry run reached a verified selection."), detail

    by_status = {attempt.status: attempt for attempt in reversed(attempts)}
    for status in AGGREGATE:
        if status in by_status:
            attempt = by_status[status]
            return STATUS.get(status, status), attempt.result.get("reason", "The attempt did not complete."), detail
    return "error", "No attempt produced a readable outcome.", detail


def direct_release(schedule, occurrence, state, clock, make_client, emit, *, dry_run, keep_duplicates):
    """Resolve every identifier while warming up, then post one reservation per slot at release.

    Returns the same (status, message, detail) triple the browser fan-out produces.
    """
    window = ReleaseWindow(occurrence, clock, emit)
    target = occurrence.target
    client, capture = capturing(make_client)
    receipt = state / f"{target.isoformat()}.burst-result.json"
    try:
        client.open_with_session(timezone_id=MADRID)
        session = ApiSession(client.page, capture.headers)
        identity = session.identity(schedule.building, schedule.floor)
        if any(parking_on(booking, identity, target)
               for booking in session.bookings(target, target)):
            return ("already_booked", "Bookker already lists a parking reservation for the target date.",
                    {"requests": 0})
        slots = ordered_slots(identity.slots, schedule.preferred_slots)[:schedule.fanout]
        batches = batched(slots, schedule.batch)
        start, end = identity.window(target)
        window.note("resolved", requests=len(slots), batches=len(batches), batch=schedule.batch,
                    floor_slots=len(identity.slots), vehicle=bool(identity.vehicle),
                    whole_day_ms=end - start)
        # The intent is durable before release, so the burst itself costs no disk.
        write_json(state / f"{target.isoformat()}.burst.json", {
            "version": 1, "action": "post-one-reservation-per-slot", "date": target.isoformat(),
            "building": schedule.building, "floor": schedule.floor, "start_ms": start, "end_ms": end,
            "slots": [slot for slot, _ in slots], "batch": schedule.batch,
        })
        window.preparation_remaining()
        window.wait()
        if dry_run:
            free = session.free(identity, target, timeout=window.dispatch("availability_dispatch"))
            offered = len(free.get("freeResources") or [])
            window.note("availability_observed", free=offered)
            return ("preview", "Release-time availability was read without posting a reservation.",
                    {"requests": 0, "free": offered, "floor_slots": len(identity.slots)})

        # The ceiling only aborts a request that never answers; it is never a delay,
        # and the next batch follows as soon as the previous one's answers arrive.
        burst = session.reserve(identity, target, batches,
                                timeout=min(BURST_CEILING_MS, window.dispatch("burst_dispatch")))
        used = sorted({result["batch"] for result in burst["results"]})
        # How tightly each batch left the host, in batch order. JSON keys would be
        # strings, so report a list the operator can read straight across.
        spreads = [round(max(result["sent_ms"] for result in burst["results"]
                             if result["batch"] == index)
                         - min(result["sent_ms"] for result in burst["results"]
                               if result["batch"] == index), 3) for index in used]
        window.note("burst_returned", requests=len(burst["results"]), batches_used=len(used),
                    batch_spread_ms=spreads, burst_ms=round(burst["total_ms"], 3))

        # Bookker answers a refusal with HTTP 200, so its own list decides what exists.
        listed = listed_slots(session.bookings(target, target), identity, target)
        window.note("readback", listed=len(listed))
        records = []
        for index, result in enumerate(burst["results"]):
            slot = result["slot"]["id"]
            status = classify(result)
            booking = listed.get(slot)
            if booking:
                status = "confirmed"
            elif status == "accepted":
                status = "unknown"  # Accepted by HTTP but absent from Bookings.
            records.append({"slot": index, "batch": result["batch"], "outcome": status,
                            "http": result["status"], "space": result["slot"]["name"],
                            "booking": booking, "latency_ms": round(result["latency_ms"], 3),
                            "sent_ms": round(result["sent_ms"], 3),
                            "answer": None if booking else (result.get("text") or "")[:300]})

        confirmed = [record for record in records if record["outcome"] == "confirmed"]
        released, unresolved = [], []
        if confirmed and not keep_duplicates and len(confirmed) > 1:
            keeper, *extras = confirmed
            window.note("duplicates_observed", kept=keeper["slot"],
                        cancelling=[record["slot"] for record in extras])
            for record in extras:
                try:
                    gone = session.cancel(record["booking"])
                except Exception:
                    gone = False
                window.note("duplicate_released", attempt=record["slot"],
                            outcome="cancelled" if gone else "unknown")
                (released if gone else unresolved).append(record["slot"])
                record["cancelled"] = gone

        counts = {}
        for record in records:
            counts[record["outcome"]] = counts.get(record["outcome"], 0) + 1
        detail = {"requests": len(records), "outcomes": dict(sorted(counts.items())),
                  "floor_slots": len(identity.slots), "batches_used": len(used),
                  "batch_spread_ms": spreads, "burst_ms": round(burst["total_ms"], 3),
                  "listed": len(listed)}
        if confirmed:
            detail["confirmed"] = [record["slot"] for record in confirmed]
        if released:
            detail["kept"], detail["released"] = confirmed[0]["slot"], released
        if unresolved:
            detail["kept"], detail["duplicates_pending"] = confirmed[0]["slot"], unresolved
        # detail carries a request count, so the per-request rows need their own key.
        write_json(receipt, {"date": target.isoformat(), "building": schedule.building,
                             "floor": schedule.floor, **detail, "answers": records})
        detail["receipt"] = receipt.name

        if confirmed:
            message = "Bookker listed the reservation this run created."
            if unresolved:
                message += " A duplicate reservation still needs cancellation."
            return "confirmed", message, detail
        for status in AGGREGATE:
            if status in counts:
                return (STATUS.get(status, status),
                        f"Bookker refused every request; the first answer was {status}.", detail)
        return "error", "No request produced a readable answer.", detail
    except ReleaseClosed:
        return "missed", "The release window closed before the reservations were posted.", {}
    except ApiProblem as problem:
        if problem.expired:
            return "auth_required", problem.reason, {"session_expired": True}
        return "error", problem.reason, {}
    except FileNotFoundError:
        return "auth_required", "The saved Bookker session is missing.", {"session_expired": True}
    except Exception:
        return "error", "The direct release could not complete against Bookker's API.", {}
    finally:
        try:
            client.close()
        except Exception:
            pass
