"""Offline cover for the direct Bookker API release."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import parking_api
import parking_fanout
import parking_release
from parking_api import ApiProblem, Identity, classify, listed_slots, message_code, parking_on
from parking_schedule import Schedule
from test_parking_release import FixtureClock

MADRID = ZoneInfo("Europe/Madrid")
SHIFTS = ((25200000, 50400000), (50400000, 82800000))  # 07:00-14:00 and 14:00-23:00
BUILDING = "3c11d1d8-1638-4d98-8bb9-840e8025d478"
FLOORS = {"Parking Superficie C": "a5a56c54-a0fa-4316-a8ed-bddd759f9019",
          "Parking Torres Quevedo": "ebc7e169-69cf-4080-b2e6-5222209f69b5"}
PREFIX = {"Parking Superficie C": "sc", "Parking Torres Quevedo": "tq"}
SUBCATEGORY = "a339a4ea-07f3-41ea-87a0-3d97143dc345"
VEHICLE = "e4d24d7e-a65b-47d5-a17e-52f1501bf090"
NUMBERS = tuple(range(8, 18))  # the floor's numbering starts at 08
CLEAN = '{"bookings":[{"id":"x"}]}'
QUOTA = json.dumps({"status": 200, "error": "OK", "message": "4036-INVALID_USER_MAX_PARKING_BOOKING"})
TAKEN = json.dumps({"status": 200, "error": "OK", "message": "4001-RESOURCE_ALREADY_HAS_BOOKING"})


def identity(floor="Parking Superficie C"):
    return Identity(building=BUILDING, floor=FLOORS[floor], subcategory=SUBCATEGORY, vehicle=VEHICLE,
                    zone="Europe/Madrid", shifts=SHIFTS,
                    slots=tuple((f"{PREFIX[floor]}-{n:02d}", f"PK  PKC/{n:02d}") for n in NUMBERS))


class ContractTests(unittest.TestCase):
    """The request shape and the answers Bookker actually sends."""

    def test_whole_day_window_matches_the_captured_web_app_request(self):
        # The exact values Bookker's own web app sent for 2026-12-07 on this floor.
        self.assertEqual(identity().window(date(2026, 12, 7)), (1796623200000, 1796680800000))
        for day in (date(2026, 3, 29), date(2026, 10, 25)):  # both Madrid transitions
            start, end = identity().window(day)
            opened = datetime.fromtimestamp(start / 1000, MADRID)
            closed = datetime.fromtimestamp(end / 1000, MADRID)
            self.assertEqual((opened.date(), opened.time(), closed.time()), (day, time(7), time(23)))

    def test_the_body_is_the_shape_the_web_app_posts(self):
        body = identity().booking_body(date(2026, 12, 12))
        self.assertEqual(set(body), {"buildingId", "floorId", "subcategoryId", "bookingDays", "vehicleId"})
        self.assertEqual(body["bookingDays"], [{"startDate": 1797055200000, "endDate": 1797112800000}])
        without = Identity(BUILDING, FLOORS["Parking Superficie C"], SUBCATEGORY, None,
                           "Europe/Madrid", SHIFTS, (("a", "b"),))
        self.assertNotIn("vehicleId", without.booking_body(date(2026, 12, 12)))
        # A gap between shifts is not a whole day, so the worker must not invent one.
        for shifts in ((), ((25200000, 50400000), (54000000, 82800000))):
            broken = Identity(BUILDING, "f", SUBCATEGORY, VEHICLE, "Europe/Madrid", shifts, (("a", "b"),))
            with self.assertRaises(ApiProblem):
                broken.window(date(2026, 12, 7))

    def test_refusals_arrive_as_http_200_and_a_clean_answer_is_only_provisional(self):
        for answer, expected in ((QUOTA, "already_booked"), (TAKEN, "unavailable"),
                                 ('{"message": "4030-NO_AVAILABLE_RESOURCES"}', "unavailable"),
                                 ('{"message": "4035-X"}', "unavailable"),
                                 ('{"message": "4099-OTHER"}', "refused"),
                                 (CLEAN, "accepted"), ("", "accepted")):
            with self.subTest(answer=answer[:30]):
                self.assertEqual(classify({"status": 200, "text": answer}), expected)
        for status, expected in ((0, "unknown"), (403, "auth_required"), (401, "auth_required"),
                                 (409, "unavailable"), (404, "refused"), (500, "unknown")):
            with self.subTest(status=status):
                self.assertEqual(classify({"status": status, "text": "{}"}), expected)
        for text, code in (('{"message": "no code here"}', ""), ("not json", ""), ('{"message": "4036-X"}', "4036")):
            self.assertEqual(message_code(text), code)

    def test_the_booking_list_settles_only_the_target_date_and_floor(self):
        ident = identity()
        start = ident.window(date(2026, 12, 7))[0]
        rows = [
            {"id": "keep", "startDate": start, "status": "PENDING",
             "resource": {"id": "sc-08", "floor": {"id": ident.floor}}},
            {"id": "other-floor", "startDate": start, "status": "PENDING",
             "resource": {"id": "tq-09", "floor": {"id": FLOORS["Parking Torres Quevedo"]}}},
            {"id": "other-day", "startDate": ident.window(date(2026, 12, 8))[0], "status": "PENDING",
             "resource": {"id": "sc-10", "floor": {"id": ident.floor}}},
            {"id": "cancelled", "startDate": start, "status": "CANCELLED",
             "resource": {"id": "sc-11", "floor": {"id": ident.floor}}},
        ]
        self.assertEqual(listed_slots(rows, ident, date(2026, 12, 7)), {"sc-08": "keep"})
        self.assertTrue(parking_on(rows[0], ident, date(2026, 12, 7)))
        self.assertFalse(parking_on(rows[3], ident, date(2026, 12, 7)))


class OrderingTests(unittest.TestCase):
    """Preferred slot numbers go out first, then the rest ascending."""

    SHUFFLED = tuple((f"slot-{n:02d}", f"PK  PKC/{n:02d}")
                     for n in (29, 30, 34, 16, 21, 19, 9, 31, 28, 23, 8, 35, 12, 10, 11, 13))

    def numbers(self, slots):
        return [parking_api.slot_number(name) for _, name in slots]

    def test_preferred_numbers_lead_then_the_rest_ascend(self):
        self.assertEqual(self.numbers(parking_api.ordered_slots(self.SHUFFLED, (8, 9, 10, 11, 12))),
                         [8, 9, 10, 11, 12, 13, 16, 19, 21, 23, 28, 29, 30, 31, 34, 35])
        # The preferred order itself is honoured, and a missing number is skipped.
        self.assertEqual(self.numbers(parking_api.ordered_slots(self.SHUFFLED, (12, 8)))[:3], [12, 8, 9])
        self.assertEqual(self.numbers(parking_api.ordered_slots(self.SHUFFLED, (1, 2, 8)))[:2], [8, 9])
        unreadable = (("a", "PK  PKC/09"), ("b", "no number"), ("c", "PK  PKC/08"))
        self.assertEqual([slot for slot, _ in parking_api.ordered_slots(unreadable, (8,))], ["c", "a", "b"])

    def test_batches_cover_every_slot_in_order(self):
        order = parking_api.ordered_slots(self.SHUFFLED, (8, 9, 10, 11, 12))
        batches = parking_api.batched(order, 7)
        self.assertEqual([len(batch) for batch in batches], [7, 7, 2])
        self.assertEqual([slot for batch in batches for slot in batch], list(order))
        self.assertEqual(parking_api.batched(order, 1)[0], (order[0],))
        self.assertEqual(len(parking_api.batched(order, 99)), 1)

    def test_slot_number_reads_the_trailing_number_only(self):
        for name, expected in (("PK  PKC/08", 8), ("NTN-PKC-PK-35", 35), ("no digits", None), (None, None)):
            self.assertEqual(parking_api.slot_number(name), expected)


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


class FakeClient:
    """A Bookker that answers the two scripts ApiSession evaluates."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.base_url = "https://webapp.bookkercorp.com/"
        self.page = self
        self.context = None
        self.closed = False

    def _launch(self, **kwargs):
        self.context = FakeContext(self.fixture.headers)

    def open_with_session(self, *, timezone_id=None, **kwargs):
        assert timezone_id == "Europe/Madrid"
        self._launch()

    def evaluate(self, script, arg):
        if script == parking_api.FETCH_JSON:
            return self.fixture.fetch(arg)
        if script == parking_api.BURST:
            return self.fixture.burst(arg)
        raise AssertionError("unexpected script")

    def close(self):
        self.closed = True


class DirectReleaseTests(unittest.TestCase):
    """Batches fire back to back, fall through to the next floor, and keep one reservation."""

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(work.cleanup)
        self.state = Path(work.name)
        self.schedule = Schedule(time(7), (1, 3), "NEWTON", "Parking Superficie C", fanout=10, batch=5,
                                 preferred_slots=(8, 9, 10, 11, 12),
                                 fallback_floors=("Parking Torres Quevedo",))
        self.occurrence = self.schedule.occurrence(date(2026, 12, 8))
        self.target = self.occurrence.target
        self.headers = {"app-version": "1.2.3", "user-access-token": "secret-token",
                        "user-language": "en-GB", "x-csrf-token": "secret-csrf"}
        self.accepted = {f"sc-{n:02d}" for n in NUMBERS}   # slot ids answered cleanly
        self.listed = set(self.accepted)                   # slot ids the booking list then shows
        self.session = self.state / "session.json"
        self.session.write_text('{"synthetic": true}')
        self.expired = False
        self.existing = []
        self.cancelled = []
        self.cancel_fails = set()
        self.creates = []
        self.free_calls = []

    # --- fake Bookker -------------------------------------------------------
    def rows(self, slots):
        start = identity().window(self.target)[0]
        floor = {prefix: FLOORS[name] for name, prefix in PREFIX.items()}
        return [{"id": f"booking-{slot}", "startDate": start, "status": "PENDING",
                 "resource": {"id": slot, "name": f"PK  PKC/{slot[-2:]}",
                              "floor": {"id": floor[slot[:2]]}}} for slot in sorted(slots)]

    def fetch(self, arg):
        self.assertEqual(arg["headers"]["user-access-token"], "secret-token")
        self.assertEqual(arg["headers"]["x-csrf-token"], "secret-csrf")
        path, method = arg["path"], arg["method"]
        if self.expired:
            return {"status": 403, "json": None, "text": "sign in"}
        if path == parking_api.ACCESS_PATH:
            return {"status": 200, "json": {
                "buildings": [{"id": BUILDING, "name": "NEWTON", "timezone": "Europe/Madrid",
                               "parkingRule": {"shifts": [{"startMs": a, "endMs": b} for a, b in SHIFTS]}}],
                "floors": [{"id": floor, "name": name, "buildingId": BUILDING, "type": "PARKING",
                            "subcategoryIds": [SUBCATEGORY]} for name, floor in FLOORS.items()],
                "subcategories": [{"id": SUBCATEGORY, "name": "Parking", "category": "PARKING"}]}}
        if path == parking_api.VEHICLES_PATH:
            return {"status": 200, "json": {"vehicles": [{"vehicleId": VEHICLE, "vehicleBuildings": [
                {"buildingId": BUILDING, "vehicleStatus": "VALIDATED"}]}]}}
        if path.startswith("/api/v1/buildings/"):
            prefix = PREFIX[next(name for name, floor in FLOORS.items() if floor in path)]
            # Bookker returns its own arbitrary order; the worker must sort it.
            order = sorted(NUMBERS, key=lambda n: (n * 7) % 11)
            return {"status": 200, "json": {"resources": [
                {"id": f"{prefix}-{n:02d}", "name": f"PK  PKC/{n:02d}", "status": "ACTIVATED",
                 "visible": True} for n in order]}}
        if path.startswith("/api/v2/user/bookings"):
            # Bookker treats rangeEndDate as exclusive, so the worker must ask past the target.
            self.assertIn(f"rangeEndDate={self.target + timedelta(days=1)}", path)
            return {"status": 200, "json": {
                "userIsOrganizer": self.existing + self.rows(self.listed & set(self.creates))}}
        if path == parking_api.FREE_PATH:
            self.free_calls.append(arg["body"]["floorId"])
            return {"status": 200, "json": {"freeResources": [{"id": "sc-08"}]}}
        if method == "DELETE" and path.startswith("/api/v2/bookings/"):
            booking = path.rsplit("/", 1)[1]
            if booking in self.cancel_fails:
                return {"status": 500, "json": None, "text": "boom"}
            self.cancelled.append(booking)
            self.listed.discard(booking.removeprefix("booking-"))
            return {"status": 204, "json": {}}
        raise AssertionError(f"unexpected call {method} {path}")

    def burst(self, arg):
        """Mirror the in-page script: one batch per turn, stopping on a clean answer."""
        self.assertEqual(arg["path"], parking_api.CREATE_PATH)
        self.assertLessEqual(arg["timeout_ms"], 2000)
        body = arg["body"]
        self.assertEqual(body["buildingId"], BUILDING)
        self.assertIn(body["floorId"], FLOORS.values())
        self.assertEqual(body["subcategoryId"], SUBCATEGORY)
        self.assertEqual(body["vehicleId"], VEHICLE)
        self.assertEqual(body["bookingDays"], [{"startDate": identity().window(self.target)[0],
                                                "endDate": identity().window(self.target)[1]}])
        self.assertNotIn("slotSelected", body)  # the script adds one id per request
        results = []
        for index, batch in enumerate(arg["batches"]):
            answers = []
            for offset, slot in enumerate(batch):
                self.creates.append(slot["id"])
                answers.append({"slot": slot, "batch": index, "status": 200,
                                "sent_ms": index * 130.0 + offset * 0.1, "latency_ms": 120.0,
                                "text": CLEAN if slot["id"] in self.accepted else TAKEN})
            results.extend(answers)
            if any(answer["text"] == CLEAN for answer in answers):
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
        rendered = json.dumps(lines)
        for private in ("secret-token", "secret-csrf", "PKC/"):
            self.assertNotIn(private, rendered)  # no tokens and no space names in the journal
        self.lines = lines
        return status, message, detail

    def run_entry(self, *args, notifications=False, during_launch=None):
        """Drive the real `run` entry point against the fake Bookker."""
        stdout = io.StringIO()
        clock = FixtureClock(self.occurrence.wake)

        def make(session):
            self.assertEqual(Path(session), self.session)
            if during_launch:
                during_launch()
            return FakeClient(self)

        mail = contextlib.nullcontext() if notifications else patch.object(
            parking_release, "RenewalMail", side_effect=KeyError)
        with (
            mail,
            patch.object(parking_release, "PRODUCTION", self.schedule),
            patch.object(parking_release, "WallClock", return_value=clock),
            patch.object(parking_release, "make_bookker_client", side_effect=make),
            contextlib.redirect_stdout(stdout),
        ):
            code = parking_release.main(["run", "--state-dir", str(self.state), *args])
        self.lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        return code, self.lines

    def intent(self):
        return self.state / f"{self.target}.burst.json"

    def events(self):
        return [line["event"] for line in self.lines]

    def receipt(self):
        return json.loads((self.state / f"{self.target}.burst-result.json").read_text())

    # --- cases --------------------------------------------------------------
    def test_the_first_batch_leads_in_preferred_order_and_stops_on_a_clean_answer(self):
        self.listed = {"sc-08", "sc-09", "sc-10", "sc-11"}
        status, _, detail = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(self.creates, [f"sc-{n:02d}" for n in (8, 9, 10, 11, 12)])
        self.assertEqual(detail["batches_used"], [1], "the second batch must not fire")
        self.assertEqual(detail["floors_tried"], ["Parking Superficie C"])
        self.assertEqual(detail["confirmed"], [0, 1, 2, 3])
        self.assertEqual((detail["kept"], detail["released"]), (0, [1, 2, 3]))
        self.assertEqual(self.cancelled, ["booking-sc-09", "booking-sc-10", "booking-sc-11"])
        self.assertEqual(detail["outcomes"], {"confirmed": 4, "unknown": 1})
        self.assertEqual(self.events().count("duplicate_released"), 3)
        # The durable intent exists before release, so the burst itself costs no disk.
        intent = json.loads((self.state / f"{self.target}.burst.json").read_text())
        self.assertEqual(intent["action"], "post-one-reservation-per-slot")
        self.assertEqual([floor["floor"] for floor in intent["floors"]], list(FLOORS))
        self.assertEqual(self.receipt()["answers"][0]["space"], "PK  PKC/08")
        if os.environ.get("BOOKKER_OFFLINE_TRACE") == "1":
            for line in self.lines:
                print(json.dumps(line))

    def test_a_refused_batch_is_followed_by_the_next_with_no_delay(self):
        self.accepted = self.listed = {"sc-15"}
        status, _, detail = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(self.creates, [f"sc-{n:02d}" for n in NUMBERS])
        self.assertEqual(detail["batches_used"], [2])
        self.assertEqual(detail["outcomes"], {"confirmed": 1, "unavailable": 9})
        self.assertEqual(self.cancelled, [])
        # Each batch left in one turn; the gap between batches is answer time, not a wait.
        burst = next(line for line in self.lines if line["event"] == "burst_returned")
        self.assertEqual(burst["batch_spread_ms"], [0.4, 0.4])

    def test_a_full_floor_falls_back_to_the_next_floor(self):
        self.accepted = self.listed = {"tq-08"}  # every Superficie slot is taken
        status, message, detail = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(self.creates, [f"sc-{n:02d}" for n in NUMBERS] + ["tq-08"] + [
            f"tq-{n:02d}" for n in NUMBERS[1:5]])
        self.assertEqual(detail["floors_tried"], ["Parking Superficie C", "Parking Torres Quevedo"])
        self.assertEqual(detail["floor"], 1)
        self.assertIn("fallback floor Parking Torres Quevedo", message)
        self.assertEqual(self.events().count("floor_exhausted"), 1)
        self.assertEqual(self.receipt()["answers"][-1]["floor_name"], "Parking Torres Quevedo")

    def test_a_won_slot_never_reaches_the_fallback_floor(self):
        status, _, detail = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual(detail["floors_tried"], ["Parking Superficie C"])
        self.assertEqual(detail["floor"], 0)
        self.assertNotIn("tq-08", self.creates)
        self.assertNotIn("floor_exhausted", self.events())

    def test_an_existing_reservation_on_any_floor_stops_the_run_before_posting(self):
        for slot in ("sc-12", "tq-12"):
            with self.subTest(slot=slot):
                self.existing = self.rows({slot})
                self.creates.clear()
                status, _, detail = self.run_direct()
                self.assertEqual(status, "already_booked")
                self.assertEqual((self.creates, detail["requests"]), ([], 0))
                self.assertNotIn("burst_dispatch", self.events())

    def test_every_floor_refusing_reports_the_reason_bookker_gave(self):
        self.accepted = self.listed = set()
        status, message, detail = self.run_direct()
        self.assertEqual(status, "unavailable")
        self.assertEqual(len(self.creates), 20, "every batch on every floor is tried")
        self.assertEqual(detail["outcomes"], {"unavailable": 20})
        self.assertEqual(detail["floors_tried"], list(FLOORS))
        self.assertIn("Every floor refused", message)
        self.assertEqual(self.cancelled, [])

    def test_a_clean_answer_absent_from_bookings_stays_uncertain(self):
        self.listed = set()
        status, _, detail = self.run_direct()
        self.assertEqual(status, "uncertain")
        self.assertEqual(detail["outcomes"], {"unknown": 5})
        self.assertIsNone(self.receipt()["answers"][0]["booking"])

    def test_a_failed_duplicate_cancellation_is_reported(self):
        self.listed = {"sc-08", "sc-09"}
        self.cancel_fails = {"booking-sc-09"}
        status, message, detail = self.run_direct()
        self.assertEqual(status, "confirmed")
        self.assertEqual((detail["kept"], detail["duplicates_pending"]), (0, [1]))
        self.assertNotIn("released", detail)
        self.assertIn("still needs cancellation", message)
        self.assertEqual([line["outcome"] for line in self.lines
                          if line["event"] == "duplicate_released"], ["unknown"])

    def test_keeping_duplicates_cancels_nothing(self):
        self.listed = {"sc-08", "sc-09", "sc-10"}
        status, _, detail = self.run_direct(keep_duplicates=True)
        self.assertEqual(status, "confirmed")
        self.assertEqual(self.cancelled, [])
        self.assertNotIn("kept", detail)
        self.assertNotIn("duplicates_observed", self.events())

    def test_a_dry_run_reads_availability_on_every_floor_and_posts_nothing(self):
        status, _, detail = self.run_direct(dry_run=True)
        self.assertEqual(status, "preview")
        self.assertEqual(self.creates, [])
        self.assertEqual(self.free_calls, list(FLOORS.values()))
        self.assertEqual(detail["free"], {name: 1 for name in FLOORS})

    def test_a_wake_outside_the_window_posts_nothing(self):
        status, _, _ = self.run_direct(at=self.occurrence.release - timedelta(minutes=5))
        self.assertEqual(status, "missed")
        self.assertEqual(self.creates, [])

    def test_the_entry_point_reports_an_expired_session_without_posting(self):
        self.expired = True
        code, trace = self.run_entry()
        self.assertEqual(code, 0)
        self.assertEqual(trace[-1]["outcome"], "auth_required")
        self.assertEqual(trace[-2]["event"], "expiry_alert")
        self.assertEqual(self.creates, [])
        self.assertFalse(self.intent().exists())

    def test_the_entry_point_books_and_keeps_one_through_run(self):
        self.listed = {"sc-08", "sc-09"}
        code, trace = self.run_entry()
        self.assertEqual(code, 0)
        self.assertEqual(trace[-1]["outcome"], "confirmed")
        self.assertEqual(trace[-1]["kept"], 0)
        self.assertEqual(self.cancelled, ["booking-sc-09"])
        self.assertTrue(self.intent().exists())

    def test_a_second_worker_on_the_same_target_date_stands_down(self):
        import fcntl
        self.state.mkdir(exist_ok=True)
        lock = (self.state / f"{self.target}.lock").open("w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, trace = self.run_entry()
        self.assertEqual((code, trace[-1]["outcome"]), (0, "competing"))
        self.assertEqual(self.creates, [])

    def test_release_open_precedes_every_create(self):
        self.run_direct()
        opened = next(line for line in self.lines if line["event"] == "release_open")
        burst = next(line for line in self.lines if line["event"] == "burst_dispatch")
        self.assertGreaterEqual(opened["offset_ms"], 0)
        self.assertGreaterEqual(burst["offset_ms"], opened["offset_ms"])


class OperatorCommandTests(unittest.TestCase):
    """The by-hand commands that replaced the results-list CLI."""

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(work.cleanup)
        self.state = Path(work.name)
        self.session = self.state / "session.json"
        self.session.write_text('{"synthetic": true}')
        self.headers = {"app-version": "1.2.3", "user-access-token": "secret-token",
                        "user-language": "en-GB", "x-csrf-token": "secret-csrf"}
        self.deleted = []
        self.delete_fails = False
        self.target = date(2026, 12, 15)
        self.listed = {"sc-08"}
        self.existing = []
        self.creates = []
        self.expired = False

    def rows(self, slots):
        start = identity().window(self.target)[0]
        return [{"id": f"booking-{slot}", "startDate": start,
                 "endDate": identity().window(self.target)[1], "status": "PENDING",
                 "resource": {"id": slot, "name": f"PK  PKC/{slot[-2:]}",
                              "floor": {"id": FLOORS["Parking Superficie C"]}}} for slot in sorted(slots)]

    def fetch(self, arg):
        self.assertEqual(arg["headers"]["user-access-token"], "secret-token")
        if arg["path"].startswith("/api/v2/user/bookings"):
            return {"status": 200, "json": {"userIsOrganizer": self.rows(self.listed)}}
        if arg["method"] == "DELETE" and arg["path"].startswith("/api/v2/bookings/"):
            if self.delete_fails:
                return {"status": 500, "json": None, "text": "boom"}
            self.deleted.append(arg["path"].rsplit("/", 1)[1])
            return {"status": 204, "json": {}}
        raise AssertionError(f"unexpected call {arg['method']} {arg['path']}")

    def run_cli(self, *args):
        stdout = io.StringIO()
        client = FakeClient(self)
        with (patch.object(parking_release, "make_bookker_client", return_value=client),
              contextlib.redirect_stdout(stdout)):
            code = parking_release.main([*args, "--state-dir", str(self.state)])
        if client.context is not None:
            self.assertTrue(client.closed, "a command that opens a browser must close it")
        self.opened = client.context is not None
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        return code, lines

    def test_bookings_lists_each_reservation_with_its_id(self):
        self.listed = {"sc-08", "sc-09"}
        code, lines = self.run_cli("bookings", "--from-date", "2026-12-15", "--to-date", "2026-12-15")
        self.assertEqual(code, 0)
        self.assertEqual([line["booking"] for line in lines], ["booking-sc-08", "booking-sc-09"])
        self.assertEqual(lines[0]["space"], "PK  PKC/08")
        self.assertEqual((lines[0]["date"], lines[0]["from"], lines[0]["to"]), ("2026-12-15", "07:00", "23:00"))

    def test_cancel_previews_before_it_deletes(self):
        code, lines = self.run_cli("cancel", "--booking", "booking-sc-08")
        self.assertEqual((code, lines[-1]["outcome"]), (0, "preview"))
        self.assertEqual(self.deleted, [])
        self.assertFalse(self.opened, "a preview must not even open Bookker")
        code, lines = self.run_cli("cancel", "--booking", "booking-sc-08", "--confirm")
        self.assertEqual((code, lines[-1]["outcome"]), (0, "cancelled"))
        self.assertEqual(self.deleted, ["booking-sc-08"])

    def test_a_refused_delete_fails_the_command(self):
        self.delete_fails = True
        code, lines = self.run_cli("cancel", "--booking", "booking-sc-08", "--confirm")
        self.assertEqual((code, lines[-1]["outcome"]), (1, "unknown"))
        self.assertEqual(self.deleted, [])
