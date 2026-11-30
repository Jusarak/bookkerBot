"""Offline cover for the direct Bookker API release."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import parking_api
import parking_fanout
from parking_api import ApiProblem, Identity, classify, listed_slots, message_code, parking_on
from parking_schedule import Schedule
from test_parking_release import FixtureClock

MADRID = ZoneInfo("Europe/Madrid")
SHIFTS = ((25200000, 50400000), (50400000, 82800000))  # 07:00-14:00 and 14:00-23:00
BUILDING = "3c11d1d8-1638-4d98-8bb9-840e8025d478"
FLOOR = "a5a56c54-a0fa-4316-a8ed-bddd759f9019"
SUBCATEGORY = "a339a4ea-07f3-41ea-87a0-3d97143dc345"
VEHICLE = "e4d24d7e-a65b-47d5-a17e-52f1501bf090"
QUOTA_ANSWER = json.dumps({"timestamp": "2026-11-30T16:52:06", "status": 200, "error": "OK",
                           "message": "4036-INVALID_USER_MAX_PARKING_BOOKING"})
NO_RESOURCES = json.dumps({"status": 200, "error": "OK", "message": "4030-NO_AVAILABLE_RESOURCES"})
TAKEN_ANSWER = json.dumps({"status": 200, "error": "OK", "message": "4001-RESOURCE_ALREADY_HAS_BOOKING"})


def identity(slots=10):
    return Identity(building=BUILDING, floor=FLOOR, subcategory=SUBCATEGORY, vehicle=VEHICLE,
                    zone="Europe/Madrid", shifts=SHIFTS,
                    slots=tuple((f"slot-{index:02d}", f"PK  PKC/{index:02d}") for index in range(slots)))


class WindowTests(unittest.TestCase):
    def test_whole_day_window_matches_the_captured_web_app_request(self):
        # The values Bookker's own web app sent for 2026-12-07 on this floor.
        self.assertEqual(identity().window(date(2026, 12, 7)), (1796623200000, 1796680800000))

    def test_window_follows_madrid_across_both_transitions(self):
        for day in (date(2026, 3, 29), date(2026, 10, 25)):
            start, end = identity().window(day)
            opened = datetime.fromtimestamp(start / 1000, MADRID)
            closed = datetime.fromtimestamp(end / 1000, MADRID)
            self.assertEqual((opened.time(), closed.time()), (time(7), time(23)), day)
            self.assertEqual(opened.date(), day)

    def test_non_contiguous_or_absent_shifts_are_refused(self):
        # A gap between shifts is not a whole day, so the worker must not invent one.
        for shifts in ((), ((25200000, 50400000), (54000000, 82800000))):
            broken = Identity(BUILDING, FLOOR, SUBCATEGORY, VEHICLE, "Europe/Madrid", shifts, (("a", "b"),))
            with self.assertRaises(ApiProblem):
                broken.window(date(2026, 12, 7))

    def test_booking_body_is_the_shape_the_web_app_posts(self):
        body = identity().booking_body(date(2026, 12, 12))
        self.assertEqual(set(body), {"buildingId", "floorId", "subcategoryId", "bookingDays", "vehicleId"})
        self.assertEqual(body["bookingDays"], [{"startDate": 1797055200000, "endDate": 1797112800000}])
        without = Identity(BUILDING, FLOOR, SUBCATEGORY, None, "Europe/Madrid", SHIFTS, (("a", "b"),))
        self.assertNotIn("vehicleId", without.booking_body(date(2026, 12, 12)))


class AnswerTests(unittest.TestCase):
    def test_refusals_arrive_as_http_200_with_a_message_code(self):
        self.assertEqual(classify({"status": 200, "text": QUOTA_ANSWER}), "already_booked")
        # A slot somebody else holds is unavailable, not a refusal of the request.
        self.assertEqual(classify({"status": 200, "text": TAKEN_ANSWER}), "unavailable")
        self.assertEqual(classify({"status": 200, "text": NO_RESOURCES}), "unavailable")
        self.assertEqual(classify({"status": 200, "text": '{"message": "4035-SOMETHING"}'}), "unavailable")
        self.assertEqual(classify({"status": 200, "text": '{"message": "4099-OTHER"}'}), "refused")

    def test_a_clean_answer_is_only_provisional(self):
        self.assertEqual(classify({"status": 200, "text": '{"bookings": [{"id": "x"}]}'}), "accepted")
        self.assertEqual(classify({"status": 201, "text": ""}), "accepted")

    def test_transport_and_auth_failures(self):
        self.assertEqual(classify({"status": 0, "text": "TypeError: Failed to fetch"}), "unknown")
        self.assertEqual(classify({"status": 403, "text": "{}"}), "auth_required")
        self.assertEqual(classify({"status": 500, "text": "{}"}), "unknown")
        self.assertEqual(classify({"status": 409, "text": "{}"}), "unavailable")

    def test_message_code_ignores_prose_and_broken_bodies(self):
        self.assertEqual(message_code('{"message": "no code here"}'), "")
        self.assertEqual(message_code("not json"), "")
        self.assertEqual(message_code('{"message": "4036-X"}'), "4036")

    def test_listed_slots_matches_only_the_target_date_and_floor(self):
        ident = identity()
        start = ident.window(date(2026, 12, 7))[0]
        rows = [
            {"id": "keep", "startDate": start, "status": "PENDING",
             "resource": {"id": "slot-00", "floor": {"id": FLOOR}}},
            {"id": "other-floor", "startDate": start, "status": "PENDING",
             "resource": {"id": "slot-01", "floor": {"id": "elsewhere"}}},
            {"id": "other-day", "startDate": ident.window(date(2026, 12, 8))[0], "status": "PENDING",
             "resource": {"id": "slot-02", "floor": {"id": FLOOR}}},
            {"id": "cancelled", "startDate": start, "status": "CANCELLED",
             "resource": {"id": "slot-03", "floor": {"id": FLOOR}}},
        ]
        self.assertEqual(listed_slots(rows, ident, date(2026, 12, 7)), {"slot-00": "keep"})
        self.assertTrue(parking_on(rows[0], ident, date(2026, 12, 7)))
        self.assertFalse(parking_on(rows[3], ident, date(2026, 12, 7)))


class FakeContext:
    def __init__(self, headers):
        self.headers = headers

    def on(self, event, handler):
        assert event == "request"
        handler(FakeRequest(parking_api.API_ORIGIN + "/api/v1/users/me", self.headers))


class FakeRequest:
    def __init__(self, url, headers):
        self.url = url
        self.headers = headers


class FakePage:
    """Answers the two scripts ApiSession evaluates, and records what it was asked."""

    def __init__(self, fixture):
        self.fixture = fixture

    def evaluate(self, script, arg):
        if script == parking_api.FETCH_JSON:
            return self.fixture.fetch(arg)
        if script == parking_api.BURST:
            return self.fixture.burst(arg)
        raise AssertionError("unexpected script")


class FakeClient:
    def __init__(self, fixture):
        self.fixture = fixture
        self.base_url = "https://webapp.bookkercorp.com/"
        self.page = None
        self.context = None
        self.closed = False

    def _launch(self, **kwargs):
        self.context = FakeContext(self.fixture.headers)
        self.page = FakePage(self.fixture)

    def open_with_session(self, *, timezone_id=None, **kwargs):
        assert timezone_id == "Europe/Madrid"
        self._launch()

    def close(self):
        self.closed = True


class OrderingTests(unittest.TestCase):
    """Preferred slot numbers go out first, then the rest ascending."""

    def shuffled(self):
        return tuple((f"slot-{n:02d}", f"PK  PKC/{n:02d}")
                     for n in (29, 30, 34, 16, 21, 19, 9, 31, 28, 23, 8, 35, 12, 10, 11, 13))

    def numbers(self, slots):
        return [parking_api.slot_number(name) for _, name in slots]

    def test_preferred_numbers_lead_then_the_rest_ascend(self):
        order = parking_api.ordered_slots(self.shuffled(), (8, 9, 10, 11, 12))
        self.assertEqual(self.numbers(order), [8, 9, 10, 11, 12, 13, 16, 19, 21, 23, 28, 29, 30, 31, 34, 35])

    def test_the_preferred_order_itself_is_honoured(self):
        order = parking_api.ordered_slots(self.shuffled(), (12, 8))
        self.assertEqual(self.numbers(order)[:3], [12, 8, 9])

    def test_a_missing_preferred_number_is_skipped(self):
        order = parking_api.ordered_slots(self.shuffled(), (1, 2, 8))
        self.assertEqual(self.numbers(order)[:2], [8, 9])

    def test_unreadable_names_keep_bookker_order_at_the_end(self):
        slots = (("a", "PK  PKC/09"), ("b", "no number"), ("c", "PK  PKC/08"))
        self.assertEqual([slot for slot, _ in parking_api.ordered_slots(slots, (8,))], ["c", "a", "b"])

    def test_batches_cover_every_slot_in_order(self):
        order = parking_api.ordered_slots(self.shuffled(), (8, 9, 10, 11, 12))
        batches = parking_api.batched(order, 7)
        self.assertEqual([len(batch) for batch in batches], [7, 7, 2])
        self.assertEqual([slot for batch in batches for slot in batch], list(order))
        self.assertEqual(parking_api.batched(order, 1)[0], (order[0],))
        self.assertEqual(len(parking_api.batched(order, 99)), 1)

    def test_slot_number_reads_the_trailing_number_only(self):
        self.assertEqual(parking_api.slot_number("PK  PKC/08"), 8)
        self.assertEqual(parking_api.slot_number("NTN-PKC-PK-35"), 35)
        self.assertIsNone(parking_api.slot_number("no digits"))
        self.assertIsNone(parking_api.slot_number(None))


class DirectReleaseTests(unittest.TestCase):
    """Batches fire back to back and stop as soon as Bookker takes one."""

    SLOTS = tuple(range(8, 18))  # the floor's numbering starts at 08

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(work.cleanup)
        self.state = Path(work.name)
        self.schedule = Schedule(time(7), (1, 3), "NEWTON", "Parking Superficie C",
                                 fanout=10, batch=5, preferred_slots=(8, 9, 10, 11, 12))
        self.occurrence = self.schedule.occurrence(date(2026, 12, 8))
        self.target = self.occurrence.target
        self.headers = {"app-version": "1.2.3", "user-access-token": "secret-token",
                        "user-language": "en-GB", "x-csrf-token": "secret-csrf"}
        self.accepted = set(self.SLOTS)   # slot numbers Bookker answers cleanly
        self.listed = set(self.SLOTS)     # slot numbers its booking list then shows
        self.existing = []
        self.cancelled = []
        self.cancel_fails = set()
        self.creates = []
        self.free_calls = 0

    # --- fake Bookker -------------------------------------------------------
    def rows(self, numbers):
        start = identity().window(self.target)[0]
        return [{"id": f"booking-{n:02d}", "startDate": start, "status": "PENDING",
                 "resource": {"id": f"slot-{n:02d}", "name": f"PK  PKC/{n:02d}",
                              "floor": {"id": FLOOR}}} for n in sorted(numbers)]

    def fetch(self, arg):
        self.assertEqual(arg["headers"]["user-access-token"], "secret-token")
        self.assertEqual(arg["headers"]["x-csrf-token"], "secret-csrf")
        path, method = arg["path"], arg["method"]
        if path == parking_api.ACCESS_PATH:
            return {"status": 200, "json": {
                "buildings": [{"id": BUILDING, "name": "NEWTON", "timezone": "Europe/Madrid",
                               "parkingRule": {"shifts": [{"startMs": a, "endMs": b} for a, b in SHIFTS]}}],
                "floors": [{"id": FLOOR, "name": "Parking Superficie C", "buildingId": BUILDING,
                            "type": "PARKING", "subcategoryIds": [SUBCATEGORY]}],
                "subcategories": [{"id": SUBCATEGORY, "name": "Parking", "category": "PARKING"}]}}
        if path == parking_api.VEHICLES_PATH:
            return {"status": 200, "json": {"vehicles": [{"vehicleId": VEHICLE, "vehicleBuildings": [
                {"buildingId": BUILDING, "vehicleStatus": "VALIDATED"}]}]}}
        if path.startswith("/api/v1/buildings/"):
            # Bookker returns its own arbitrary order; the worker must sort it.
            shuffled = sorted(self.SLOTS, key=lambda n: (n * 7) % 11)
            return {"status": 200, "json": {"resources": [
                {"id": f"slot-{n:02d}", "name": f"PK  PKC/{n:02d}", "status": "ACTIVATED",
                 "visible": True} for n in shuffled]}}
        if path.startswith("/api/v2/user/bookings"):
            # Bookker treats rangeEndDate as exclusive, so the worker must ask past the target.
            self.assertIn(f"rangeEndDate={self.target + timedelta(days=1)}", path)
            fired = {parking_api.slot_number(name) for name in self.creates}
            return {"status": 200, "json": {
                "userIsOrganizer": self.existing + self.rows(self.listed & fired)}}
        if path == parking_api.FREE_PATH:
            self.free_calls += 1
            return {"status": 200, "json": {"freeResources": [{"id": f"slot-{n:02d}"} for n in (8, 9, 10)]}}
        if method == "DELETE" and path.startswith("/api/v2/bookings/"):
            booking = path.rsplit("/", 1)[1]
            if booking in self.cancel_fails:
                return {"status": 500, "json": None, "text": "boom"}
            self.cancelled.append(booking)
            self.listed.discard(int(booking.rsplit("-", 1)[1]))
            return {"status": 204, "json": {}}
        raise AssertionError(f"unexpected call {method} {path}")

    def burst(self, arg):
        """Mirror the in-page script: one batch per turn, stopping on a clean answer."""
        self.assertEqual(arg["path"], parking_api.CREATE_PATH)
        self.assertLessEqual(arg["timeout_ms"], 5000)
        body = arg["body"]
        self.assertEqual(body["buildingId"], BUILDING)
        self.assertEqual(body["floorId"], FLOOR)
        self.assertEqual(body["subcategoryId"], SUBCATEGORY)
        self.assertEqual(body["vehicleId"], VEHICLE)
        self.assertEqual(body["bookingDays"], [{"startDate": identity().window(self.target)[0],
                                                "endDate": identity().window(self.target)[1]}])
        self.assertNotIn("slotSelected", body)  # the script adds one id per request
        results = []
        for index, batch in enumerate(arg["batches"]):
            answers = []
            for offset, slot in enumerate(batch):
                number = parking_api.slot_number(slot["name"])
                self.creates.append(slot["name"])
                clean = number in self.accepted
                answers.append({"slot": slot, "batch": index, "status": 200,
                                "sent_ms": index * 130.0 + offset * 0.1, "latency_ms": 120.0,
                                "text": '{"bookings":[{"id":"x"}]}' if clean else QUOTA_ANSWER})
            results.extend(answers)
            if any(answer["text"].startswith('{"bookings"') for answer in answers):
                break
        return {"total_ms": 130.0 * len(arg["batches"]), "results": results}

    # --- harness ------------------------------------------------------------
    def run_direct(self, *, dry_run=False, keep_duplicates=False, at=None):
        clock = FixtureClock(at or self.occurrence.wake)
        lines = []
        client = FakeClient(self)
        status, message, detail = parking_fanout.direct_release(
            self.schedule, self.occurrence, self.state, clock, lambda: client, lines.append,
            dry_run=dry_run, keep_duplicates=keep_duplicates,
        )
        self.assertTrue(client.closed, "the direct release must close its browser")
        for secret in ("secret-token", "secret-csrf"):
            self.assertNotIn(secret, json.dumps(lines))
        for line in lines:  # the journal stays free of space names
            self.assertNotIn("PKC/", json.dumps(line))
        return status, message, detail, lines

    def events(self, lines):
        return [line["event"] for line in lines]

    def receipt(self):
        return json.loads((self.state / f"{self.target}.burst-result.json").read_text())

    def fired(self):
        return [parking_api.slot_number(name) for name in self.creates]

    # --- cases --------------------------------------------------------------
    def test_the_first_batch_goes_out_in_preferred_order(self):
        _, _, detail, lines = self.run_direct()
        self.assertEqual(self.fired(), [8, 9, 10, 11, 12])
        resolved = next(line for line in lines if line["event"] == "resolved")
        self.assertEqual((resolved["requests"], resolved["batches"], resolved["batch"]), (10, 2, 5))
        self.assertEqual(detail["batches_used"], 1)

    def test_a_clean_answer_stops_the_remaining_batches(self):
        self.listed = {8, 9, 10, 11}
        status, _, detail, lines = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(len(self.creates), 5, "the second batch must not fire")
        self.assertEqual(detail["confirmed"], [0, 1, 2, 3])
        self.assertEqual((detail["kept"], detail["released"]), (0, [1, 2, 3]))
        self.assertEqual(self.cancelled, ["booking-09", "booking-10", "booking-11"])
        self.assertEqual(detail["outcomes"], {"confirmed": 4, "unknown": 1})
        self.assertEqual(self.events(lines).count("duplicate_released"), 3)
        intent = json.loads((self.state / f"{self.target}.burst.json").read_text())
        self.assertEqual(intent["action"], "post-one-reservation-per-slot")
        self.assertEqual((len(intent["slots"]), intent["batch"]), (10, 5))
        self.assertEqual(self.receipt()["answers"][0]["space"], "PK  PKC/08")

    def test_a_refused_batch_is_followed_by_the_next_with_no_delay(self):
        self.accepted = self.listed = {15}
        status, _, detail, lines = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(self.fired(), [8, 9, 10, 11, 12, 13, 14, 15, 16, 17])
        self.assertEqual(detail["batches_used"], 2)
        self.assertEqual(detail["outcomes"], {"already_booked": 9, "confirmed": 1})
        self.assertEqual(self.cancelled, [])
        burst = next(line for line in lines if line["event"] == "burst_returned")
        # Each batch left in one turn; the gap between batches is answer time, not a wait.
        self.assertEqual(burst["batch_spread_ms"], [0.4, 0.4])

    def test_an_existing_reservation_stops_the_run_before_posting(self):
        self.existing = self.rows({12})
        status, _, detail, lines = self.run_direct()
        self.assertEqual(status, "already_booked")
        self.assertEqual(self.creates, [])
        self.assertEqual(detail["requests"], 0)
        self.assertNotIn("burst_dispatch", self.events(lines))

    def test_quota_refusing_every_request_reports_already_booked(self):
        self.accepted, self.listed = set(), set()
        status, _, detail, _ = self.run_direct()
        self.assertEqual(status, "already_booked")
        self.assertEqual(len(self.creates), 10, "every batch is tried when none is accepted")
        self.assertEqual(detail["outcomes"], {"already_booked": 10})
        self.assertEqual(self.cancelled, [])

    def test_a_clean_answer_absent_from_bookings_stays_uncertain(self):
        self.listed = set()
        status, _, detail, _ = self.run_direct()
        self.assertEqual(status, "uncertain")
        self.assertEqual(detail["outcomes"], {"unknown": 5})
        self.assertIsNone(self.receipt()["answers"][0]["booking"])

    def test_a_failed_duplicate_cancellation_is_reported(self):
        self.listed = {8, 9}
        self.cancel_fails = {"booking-09"}
        status, message, detail, lines = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(detail["duplicates_pending"], [1])
        self.assertEqual(detail["kept"], 0)
        self.assertIn("still needs cancellation", message)
        self.assertEqual([line["outcome"] for line in lines
                          if line["event"] == "duplicate_released"], ["unknown"])

    def test_keeping_duplicates_cancels_nothing(self):
        self.listed = {8, 9, 10}
        status, _, detail, lines = self.run_direct(keep_duplicates=True)
        self.assertEqual(status, "confirmed")
        self.assertEqual(self.cancelled, [])
        self.assertNotIn("kept", detail)
        self.assertNotIn("duplicates_observed", self.events(lines))

    def test_a_dry_run_reads_availability_and_posts_nothing(self):
        status, _, detail, lines = self.run_direct(dry_run=True)
        self.assertEqual(status, "preview")
        self.assertEqual((self.creates, self.free_calls), ([], 1))
        self.assertEqual(detail["free"], 3)
        self.assertIn("availability_dispatch", self.events(lines))

    def test_a_wake_outside_the_window_posts_nothing(self):
        status, _, _, lines = self.run_direct(at=self.occurrence.release - timedelta(minutes=5))
        self.assertEqual(status, "missed")
        self.assertEqual(self.creates, [])

    def test_release_open_precedes_every_create(self):
        _, _, _, lines = self.run_direct()
        opened = next(line for line in lines if line["event"] == "release_open")
        burst = next(line for line in lines if line["event"] == "burst_dispatch")
        self.assertGreaterEqual(opened["offset_ms"], 0)
        self.assertGreaterEqual(burst["offset_ms"], opened["offset_ms"])
