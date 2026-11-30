"""Post one reservation per parking slot at the release instant, reconciled to one.

The release instant is the only moment Bookker exposes next week's inventory, so a
sequential search would hand the remaining spaces to faster accounts. One warmed
page resolves every identifier, primes the create URL just before release and posts
the slots in back-to-back batches. Bookker may accept more than one, so the worker
keeps the first confirmation and cancels the rest.
"""


from parking_api import (
    ApiProblem, ApiSession, batched, capturing, classify, listed_slots, open_signed_in, ordered_slots,
    parking_on,
)
from bookker_common import MADRID, write_json
from parking_schedule import WARMUP, ZONE

DISPATCH_CAP_MS = 5000
# Prime this long before release: past any idle-connection timeout of the warm-up
# wait, and long enough for PRIME_TIMEOUT_MS to finish before the burst.
PRIME_LEAD_SECONDS = 2.0
PRIME_TIMEOUT_MS = 1500


class ReleaseClosed(Exception):
    """A release-time action would fall outside its window."""
# Bookker answered a create in about 120 ms, so this only bounds a hung request.
BURST_CEILING_MS = 2000
# Worst-to-best is not meaningful across these, so rank them by the operator action each needs.
AGGREGATE = ("unknown", "auth_required", "already_booked", "refused", "unavailable", "missed", "blocked")
STATUS = {"blocked": "error", "unknown": "uncertain"}


class ReleaseWindow:
    def __init__(self, occurrence, clock, emit, *, attempt=None):
        self.occurrence = occurrence
        self.clock = clock
        self.emit = emit
        self.attempt = attempt

    def note(self, event, *, at=None, **fields):
        at = at if at is not None else self.clock.now()
        release = self.occurrence.release
        if self.attempt is not None:
            fields = {"attempt": self.attempt, **fields}
        self.emit({"event": event, "at": at.isoformat(timespec="microseconds"),
                   "release_at": release.astimezone(ZONE).isoformat(),
                   "target_date": self.occurrence.target.isoformat(),
                   "offset_ms": round((at - release).total_seconds() * 1000, 3), **fields})

    def wait(self, prime=None):
        """Sleep until release, running `prime` PRIME_LEAD_SECONDS before it when there is time."""
        at = self.clock.now()
        self.note("prepared", at=at)
        seconds = (self.occurrence.release - at).total_seconds()
        if seconds > WARMUP.total_seconds():
            raise ReleaseClosed
        if prime is not None and seconds > PRIME_LEAD_SECONDS:
            self.clock.sleep(seconds - PRIME_LEAD_SECONDS)
            prime()
            seconds = (self.occurrence.release - self.clock.now()).total_seconds()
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

    def dispatch(self, event, **fields):
        at = self.clock.now()
        milliseconds = min(DISPATCH_CAP_MS, int(self.remaining(at=at) * 1000))
        if milliseconds < 1:
            raise ReleaseClosed
        self.note(event, at=at, **fields)
        return milliseconds


def plan_floors(session, schedule):
    """One plan per floor, in the order they should be tried."""
    plans = []
    for name in schedule.floors:
        identity = session.identity(schedule.building, name)
        slots = ordered_slots(identity.slots, schedule.preferred_slots)[:schedule.fanout]
        plans.append((name, identity, slots, batched(slots, schedule.batch)))
    return plans


def direct_release(schedule, occurrence, state, clock, make_client, emit, *, dry_run, keep_duplicates):
    """Resolve every identifier while warming up, then post one reservation per slot at release.

    Floors are tried in order: the fallback floor is only asked once every slot on
    the floor before it has refused. Returns (status, message, detail).
    """
    window = ReleaseWindow(occurrence, clock, emit)
    target = occurrence.target
    client, capture = capturing(make_client)
    receipt = state / f"{target.isoformat()}.burst-result.json"
    try:
        open_signed_in(client, capture, timezone_id=MADRID)
        session = ApiSession(client.page, capture.headers)
        plans = plan_floors(session, schedule)
        # The daily cap counts any parking reservation, so check every floor.
        reserved = session.bookings(target, target)
        if any(parking_on(booking, identity, target)
               for _, identity, _, _ in plans for booking in reserved):
            return ("already_booked", "Bookker already lists a parking reservation for the target date.",
                    {"requests": 0})
        start, end = plans[0][1].window(target)
        for index, (name, identity, slots, batches) in enumerate(plans):
            window.note("resolved", floor=index, requests=len(slots), batches=len(batches),
                        batch=schedule.batch, floor_slots=len(identity.slots),
                        vehicle=bool(identity.vehicle), whole_day_ms=end - start)
        # The intent is durable before release, so the burst itself costs no disk.
        write_json(state / f"{target.isoformat()}.burst.json", {
            "version": 1, "action": "post-one-reservation-per-slot", "date": target.isoformat(),
            "building": schedule.building, "start_ms": start, "end_ms": end, "batch": schedule.batch,
            "floors": [{"floor": name, "slots": [slot for slot, _ in slots]}
                       for name, _, slots, _ in plans],
        })
        window.preparation_remaining()

        def prime():
            # Priming only saves time. A failure must never cost the release.
            started = clock.monotonic()
            try:
                status = session.prime(timeout=PRIME_TIMEOUT_MS)
            except Exception:
                status = None
            window.note("primed", http=status, latency_ms=round((clock.monotonic() - started) * 1000, 3))

        window.wait(prime)
        if dry_run:
            free = {}
            for index, (name, identity, _, _) in enumerate(plans):
                answer = session.free(identity, target,
                                      timeout=window.dispatch("availability_dispatch", floor=index))
                free[name] = len(answer.get("freeResources") or [])
                window.note("availability_observed", floor=index, free=free[name])
            return ("preview", "Release-time availability was read without posting a reservation.",
                    {"requests": 0, "free": free})

        bursts = []
        for index, (name, identity, _, batches) in enumerate(plans):
            # The ceiling only aborts a request that never answers; it is never a delay,
            # and the next batch follows as soon as the previous one's answers arrive.
            burst = session.reserve(identity, target, batches, timeout=min(
                BURST_CEILING_MS, window.dispatch("burst_dispatch", floor=index)))
            used = sorted({result["batch"] for result in burst["results"]})
            spreads = [round(max(result["sent_ms"] for result in burst["results"]
                                 if result["batch"] == batch)
                             - min(result["sent_ms"] for result in burst["results"]
                                   if result["batch"] == batch), 3) for batch in used]
            window.note("burst_returned", floor=index, requests=len(burst["results"]),
                        batches_used=len(used), batch_spread_ms=spreads,
                        burst_ms=round(burst["total_ms"], 3))
            bursts.append((index, name, identity, burst, spreads, used))
            if any(classify(result) == "accepted" for result in burst["results"]):
                break
            if index + 1 < len(plans):
                window.note("floor_exhausted", floor=index)

        # Bookker answers a refusal with HTTP 200, so its own list decides what exists.
        rows = session.bookings(target, target)
        listed = {}
        for _, _, identity, _, _, _ in bursts:
            listed.update(listed_slots(rows, identity, target))
        window.note("readback", listed=len(listed))

        records = []
        for floor_index, name, _, burst, _, _ in bursts:
            for result in burst["results"]:
                status = classify(result)
                booking = listed.get(result["slot"]["id"])
                if booking:
                    status = "confirmed"
                elif status == "accepted":
                    status = "unknown"  # Accepted by HTTP but absent from Bookings.
                records.append({"slot": len(records), "floor": floor_index, "floor_name": name,
                                "batch": result["batch"], "outcome": status, "http": result["status"],
                                "space": result["slot"]["name"], "booking": booking,
                                "latency_ms": round(result["latency_ms"], 3),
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
                  "floors_tried": [name for _, name, _, _, _, _ in bursts],
                  "batches_used": [len(used) for *_, used in bursts],
                  "batch_spread_ms": [spreads for *_, spreads, _ in bursts],
                  "listed": len(listed)}
        if confirmed:
            detail["confirmed"] = [record["slot"] for record in confirmed]
            detail["floor"] = confirmed[0]["floor"]
        if released:
            detail["kept"], detail["released"] = confirmed[0]["slot"], released
        if unresolved:
            detail["kept"], detail["duplicates_pending"] = confirmed[0]["slot"], unresolved
        # detail carries a request count, so the per-request rows need their own key.
        write_json(receipt, {"date": target.isoformat(), "building": schedule.building,
                             **detail, "answers": records})
        detail["receipt"] = receipt.name

        if confirmed:
            detail["retained_booking"] = confirmed[0]["booking"]
            message = "Bookker listed the reservation this run created."
            if confirmed[0]["floor"]:
                message += f" It is on the fallback floor {confirmed[0]['floor_name']}."
            if unresolved:
                message += " A duplicate reservation still needs cancellation."
            return "confirmed", message, detail
        for status in AGGREGATE:
            if status in counts:
                return (STATUS.get(status, status),
                        f"Every floor refused every request; the first answer was {status}.", detail)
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
