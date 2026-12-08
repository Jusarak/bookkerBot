"""Offline cover for the direct Bookker API release."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import parking_api
import parking_desk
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
DESK_RESOURCE = "fixture-desk-cs04-13"
DESK_FLOOR = "fixture-planta-s-ed-c"
DESK_SUBCATEGORY = "fixture-workstation-subcategory"
DESK_CATALOGUE = f"/api/v1/buildings/{BUILDING}/floors/{DESK_FLOOR}/resources"
DESK_FREE = (f"/api/v1/users/me/buildings/{BUILDING}/floors/{DESK_FLOOR}"
             f"/workstations/subcategories/{DESK_SUBCATEGORY}/free")
DESK_CREATE = "/api/v1/users/me/bookings/workstations/standard"


def access_catalogue():
    return {
        "buildings": [{"id": BUILDING, "name": "NEWTON", "timezone": "Europe/Madrid",
                       "parkingRule": {"shifts": [{"startMs": a, "endMs": b} for a, b in SHIFTS]}}],
        "floors": [
            *({"id": floor, "name": name, "buildingId": BUILDING, "type": "PARKING",
               "subcategoryIds": [SUBCATEGORY]} for name, floor in FLOORS.items()),
            {"id": DESK_FLOOR, "name": "Planta S Ed-C", "buildingId": BUILDING, "type": "OFFICE",
             "subcategoryIds": [DESK_SUBCATEGORY]},
            {"id": "fixture-other-floor", "name": "Planta S Ed-C", "buildingId": "fixture-other-building",
             "type": "OFFICE", "subcategoryIds": [DESK_SUBCATEGORY]},
        ],
        "subcategories": [{"id": SUBCATEGORY, "name": "Parking", "category": "PARKING"},
                          {"id": DESK_SUBCATEGORY, "category": "WORKSTATION"},
                          {"id": "fixture-other-subcategory", "category": "WORKSTATION"}],
    }


def desk_catalogue():
    desk = {"id": DESK_RESOURCE, "name": "DESK  CS04/13", "status": "ACTIVATED", "visible": True,
            "floor": {"id": DESK_FLOOR}, "subcategory": {"id": DESK_SUBCATEGORY},
            "resourceRule": {"allDayBookings": True, "maximumAdvance": 7,
                             "startTime": 25200000, "endTime": 82800000}}
    return {"resources": [desk,
                          {**desk, "id": "fixture-wrong-code", "name": "DESK  CS4/13"},
                          {**desk, "id": "fixture-wrong-name", "name": "DESK CS04/13"},
                          {**desk, "id": "fixture-hidden", "visible": False},
                          {**desk, "id": "fixture-inactive", "status": "DEACTIVATED"},
                          {**desk, "id": "fixture-wrong-floor", "floor": {"id": "fixture-other-floor"}},
                          {**desk, "id": "fixture-wrong-subcategory",
                           "subcategory": {"id": "fixture-other-subcategory"}}]}


def desk_window(day):
    first = datetime.combine(day, time(), MADRID)
    return int(first.timestamp() * 1000), int((first + timedelta(days=1)).timestamp() * 1000)


def desk_row(day, *, resource=DESK_RESOURCE, status="PENDING", stored_end=True):
    """A desk row as Bookker lists it: a whole day ends at 23:45, its last 15-minute slot."""
    start, end = desk_window(day)
    if stored_end:
        end -= parking_desk.STORED_END_SLACK_MS
    return {"id": "fixture-desk-booking", "startDate": start, "endDate": end, "status": status,
            "resourceType": "STANDARD",
            "resource": {"id": resource, "name": "DESK  CS04/13", "floor": {"id": DESK_FLOOR},
                         "subcategory": {"id": DESK_SUBCATEGORY, "category": "WORKSTATION"}}}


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


class SignedOutWarmupTests(unittest.TestCase):
    def test_missing_headers_on_microsoft_sign_in_is_an_expired_session(self):
        # 2026-12-08: the release stopped here as a plain error, so no renewal alert went out.
        page = Mock(url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize")
        with self.assertRaises(ApiProblem) as raised:
            parking_api.ApiSession(page, {})
        self.assertTrue(raised.exception.expired)

    def test_missing_headers_on_bookker_stay_a_retryable_error(self):
        with self.assertRaises(ApiProblem) as raised:
            parking_api.ApiSession(Mock(url="https://webapp.bookkercorp.com/"), {})
        self.assertFalse(raised.exception.expired)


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
        self.fail_bookings = False
        self.desk_submissions = []
        self.desk_reads = []
        self.desk_free_calls = []
        self.desk_resources = desk_catalogue()
        self.desk_mode = "available"
        self.primes = []
        self.prime_fails = False
        self.free_ids = ["sc-08"]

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
            return {"status": 200, "json": access_catalogue()}
        if path == parking_api.VEHICLES_PATH:
            return {"status": 200, "json": {"vehicles": [{"vehicleId": VEHICLE, "vehicleBuildings": [
                {"buildingId": BUILDING, "vehicleStatus": "VALIDATED"}]}]}}
        if path == DESK_CATALOGUE:
            self.assertEqual((method, arg["body"]), ("GET", None))
            self.desk_reads.append(path)
            return {"status": 200, "json": self.desk_resources}
        if urlsplit(path).path == DESK_FREE:
            self.assertEqual((method, arg["body"]), ("GET", None))
            start, end = desk_window(self.target)
            self.assertEqual(parse_qs(urlsplit(path).query), {
                "bookingDays[0].startDate": [str(start)], "bookingDays[0].endDate": [str(end)],
                "allDayBookings": ["true"],
            })
            self.desk_free_calls.append((start, end))
            resources = [{"id": "fixture-neighbor", "name": "DESK  CS04/13"}]
            if self.desk_mode != "occupied":
                resources.append({"id": DESK_RESOURCE})
            return {"status": 200, "json": {"freeResources": resources}}
        if path == DESK_CREATE:
            return self.create_desk(method, arg["body"])
        if path == parking_api.CREATE_PATH and method == "GET":
            # The prime: Bookker has no GET there, so it answers with an error.
            self.assertIsNone(arg["body"])
            self.primes.append(path)
            if self.prime_fails:
                raise TimeoutError("simulated hung prime")
            return {"status": 405, "json": {"status": 405, "error": "Method Not Allowed"}}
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
            if self.fail_bookings:
                return {"status": 503, "json": None}
            return {"status": 200, "json": {
                "userIsOrganizer": self.existing + self.rows(self.listed & set(self.creates))}}
        if path == parking_api.FREE_PATH:
            self.free_calls.append(arg["body"]["floorId"])
            return {"status": 200, "json": {"freeResources": [{"id": slot} for slot in self.free_ids]}}
        if method == "DELETE" and path.startswith("/api/v2/bookings/"):
            booking = path.rsplit("/", 1)[1]
            if booking in self.cancel_fails:
                return {"status": 500, "json": None, "text": "boom"}
            self.cancelled.append(booking)
            self.listed.discard(booking.removeprefix("booking-"))
            return {"status": 204, "json": {}}
        raise AssertionError(f"unexpected call {method} {path}")

    def create_desk(self, method, body):
        day = self.target
        start, end = desk_window(day)
        self.assertEqual((method, body), ("POST", [{"startDate": start, "endDate": end,
                                                  "resource": {"id": DESK_RESOURCE}, "allDayBooking": True}]))
        with parking_release.session_lock(self.state / f"{day}.lock", nonblocking=True) as acquired:
            self.assertFalse(acquired, "desk submission must keep the parking date lock")
        self.desk_submissions.append((DESK_RESOURCE, day, start, end))
        if self.desk_mode == "http_conflict":
            return {"status": 409, "json": {}}
        if self.desk_mode == "refused_200":
            # Bookker refuses with HTTP 200 and its code in the message.
            return {"status": 200, "json": {"message": "4040-INVALID_BOOKING_DATE"}}
        if self.desk_mode == "refused_400":
            return {"status": 400, "json": None, "text": "bad request"}
        if self.desk_mode not in {"lost_unlisted", "accepted_unlisted"}:
            self.existing.append(desk_row(day))
        if self.desk_mode.startswith("lost"):
            raise TimeoutError("simulated lost response")
        return {"status": 200, "json": {"bookings": [desk_row(day)]}}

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

    def run_entry(self, *args, notifications=False, during_launch=None, command="run"):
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
            code = parking_release.main([command, "--state-dir", str(self.state), *args])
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
        self.assertEqual(self.desk_outcome(trace), [("booked", 1)])

    def desk_outcome(self, lines):
        return [(line["outcome"], line["submissions"])
                for line in lines if line["event"] == "desk_reconciliation"]

    def test_exact_desk_follows_new_fallback_parking_and_duplicate_cleanup(self):
        self.accepted = self.listed = {"tq-08", "tq-09"}
        code, lines = self.run_entry()
        self.assertEqual((code, lines[-1]["outcome"]), (0, "confirmed"))
        self.assertLess(self.events().index("duplicate_released"), self.events().index("desk_reconciliation"))
        self.assertEqual(self.desk_outcome(lines), [("booked", 1)])
        self.assertEqual(self.desk_submissions, [(DESK_RESOURCE, self.target, *desk_window(self.target))])
        self.assertEqual(self.cancelled, ["booking-tq-09"])
        self.assertEqual(self.listed, {"tq-08"})

        self.desk_mode = "occupied"
        code, lines = self.run_entry()
        self.assertEqual((code, lines[-1]["outcome"]), (0, "already_booked"))
        self.assertEqual(self.desk_outcome(lines), [("booked", 0)])
        self.assertEqual(len(self.desk_submissions), 1)
        self.assertEqual(self.desk_free_calls, [desk_window(self.target)])

    def test_preview_absence_unverified_parking_and_quota_make_no_desk_request(self):
        self.existing = self.rows({"tq-08"})
        _, lines = self.run_entry("--dry-run")
        self.assertEqual(lines[-1]["outcome"], "already_booked")
        self.assertEqual(self.desk_outcome(lines), [])

        self.existing = []
        _, lines = self.run_entry("--dry-run")
        self.assertEqual(lines[-1]["outcome"], "preview")
        self.assertEqual(self.desk_outcome(lines), [])
        self.accepted = self.listed = set()
        _, lines = self.run_entry()
        self.assertEqual(lines[-1]["outcome"], "unavailable")

        def quota(arg):
            burst = original_burst(arg)
            for answer in burst["results"]:
                answer["text"] = QUOTA
            return burst

        original_burst = self.burst
        with patch.object(self, "burst", side_effect=quota):
            _, lines = self.run_entry()
        self.assertEqual(lines[-1]["outcome"], "already_booked")
        self.assertEqual(self.desk_outcome(lines), [("parking_unverified", 0)])

        self.accepted = {"sc-08"}
        _, lines = self.run_entry()
        self.assertEqual(lines[-1]["outcome"], "uncertain")
        self.assertEqual(self.desk_reads, [])
        self.assertEqual(self.desk_submissions, [])

    def test_confirmed_parking_must_still_list_the_retained_bay(self):
        self.listed = {"sc-08", "sc-09"}

        def recheck():
            if self.creates:
                self.listed.clear()
                self.existing = self.rows({"tq-12"})

        _, lines = self.run_entry(during_launch=recheck)
        self.assertEqual(lines[-1]["outcome"], "confirmed")
        self.assertEqual(self.desk_outcome(lines), [("parking_unverified", 0)])
        self.assertEqual(self.desk_reads, [])
        self.assertEqual(self.cancelled, ["booking-sc-09"])

    def test_failed_parking_recheck_leaves_the_confirmed_parking_result(self):
        self.listed = {"sc-08"}

        def recheck():
            self.fail_bookings = bool(self.creates)

        code, lines = self.run_entry(during_launch=recheck)
        self.assertEqual((code, lines[-1]["outcome"]), (0, "confirmed"))
        self.assertEqual(self.desk_outcome(lines), [("uncertain", 0)])
        self.assertEqual((self.desk_reads, self.desk_submissions, self.cancelled), ([], [], []))

    def test_existing_parking_and_lost_response_reconcile_without_reposting(self):
        self.existing = self.rows({"sc-08"})
        self.desk_mode = "lost_listed"
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("booked", 1)])
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("booked", 0)])
        self.assertEqual(len(self.desk_submissions), 1)
        self.assertEqual(self.creates, [])
        self.assertEqual(self.cancelled, [])

    def test_occupied_conflicting_and_unsettled_desk_preserve_held_parking(self):
        parking = self.rows({"tq-08"})
        self.existing = parking.copy()
        self.desk_mode = "occupied"
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("unavailable", 0)])

        self.desk_mode = "available"
        overlap = desk_row(self.target - timedelta(days=1), resource="fixture-other-desk")
        self.existing.append({**overlap, "endDate": overlap["endDate"] + 3_600_000})
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("conflict", 0)])
        self.assertEqual(self.desk_free_calls, [desk_window(self.target)])
        self.existing = parking.copy()
        self.desk_mode = "lost_unlisted"
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("uncertain", 1)])
        pending = self.state / f"{self.target}.desk-cs04-13-pending.json"
        self.assertTrue(pending.exists())
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("uncertain", 0)])
        self.existing.append(desk_row(self.target))
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("booked", 0)])
        self.assertFalse(pending.exists())
        self.assertEqual(self.existing[0], parking[0])
        self.assertEqual((len(self.desk_submissions), self.creates, self.cancelled), (1, [], []))

    def test_desk_match_accepts_the_stored_and_the_sent_whole_day_end_only(self):
        self.existing = self.rows({"sc-08"})
        for row, expected in ((desk_row(self.target), "booked"),
                              (desk_row(self.target, stored_end=False), "booked"),
                              ({**desk_row(self.target), "endDate": desk_window(self.target)[1] - 30 * 60_000},
                               "conflict")):
            with self.subTest(end=row["endDate"] - desk_window(self.target)[1]):
                self.existing = self.rows({"sc-08"}) + [row]
                _, lines = self.run_entry()
                self.assertEqual(self.desk_outcome(lines), [(expected, 0)])
        self.assertEqual(self.desk_submissions, [])

    def test_refused_desk_clears_its_guard_and_a_later_run_submits_again(self):
        pending = self.state / f"{self.target}.desk-cs04-13-pending.json"
        for mode in ("refused_200", "refused_400"):
            with self.subTest(mode):
                self.existing = self.rows({"sc-08"})
                self.desk_submissions.clear()
                self.desk_mode = mode
                _, lines = self.run_entry()
                self.assertEqual(self.desk_outcome(lines), [("refused", 1)])
                self.assertFalse(pending.exists())
                code, lines = self.run_entry("--to-date", str(self.target), "--confirm",
                                             command="reconcile-desks")
                self.assertEqual((code, self.desk_outcome(lines)), (1, [("refused", 1)]))
                self.desk_mode = "available"
                code, lines = self.run_entry("--to-date", str(self.target), "--confirm",
                                             command="reconcile-desks")
                self.assertEqual((code, self.desk_outcome(lines)), (0, [("booked", 1)]))
                self.assertEqual(len(self.desk_submissions), 3)
                self.assertFalse(pending.exists())
                self.assertEqual((self.creates, self.cancelled), ([], []))

    def book(self, *args):
        return self.run_entry("--date", str(self.target), *args, command="book")

    def test_book_previews_then_takes_one_free_fallback_space_and_its_desk(self):
        # 2026-12-08: the release was missed signed out; book next Tuesday on Torres Quevedo afterwards.
        self.free_ids = ["tq-10", "tq-11", "tq-15"]
        self.accepted = self.listed = {"tq-11"}  # tq-10 goes to someone else meanwhile
        floor = ("--floor", "Parking Torres Quevedo")
        code, lines = self.book(*floor)
        self.assertEqual((code, lines[-1]["outcome"], self.creates), (0, "preview", []))
        code, lines = self.book(*floor, "--confirm")
        self.assertEqual(code, 0)
        self.assertEqual(self.creates, ["tq-10", "tq-11"])  # free slots only, one at a time
        self.assertEqual([line["outcome"] for line in lines if line["event"] in ("book", "desk_reconciliation")],
                         ["confirmed", "booked"])
        self.assertEqual(lines[-2]["booking"], "booking-tq-11")
        self.assertEqual(self.free_calls, [FLOORS["Parking Torres Quevedo"]] * 2)
        self.assertEqual(self.cancelled, [])

    def test_book_respects_parking_already_held_on_any_floor(self):
        self.existing = self.rows({"sc-08"})
        code, lines = self.book("--floor", "Parking Torres Quevedo", "--confirm")
        self.assertEqual((code, lines[-1]["outcome"], self.creates), (0, "already_booked", []))

    def test_book_reports_a_full_floor_without_posting(self):
        self.free_ids = []
        code, lines = self.book("--confirm")
        self.assertEqual((code, lines[-1]["outcome"], self.creates), (1, "unavailable", []))
        self.assertEqual(len(self.free_calls), 2)  # both production floors were asked

    def test_book_refuses_weekends_and_unreleased_dates(self):
        for date_arg, message in (("2026-12-12", "weekend"), ("2026-12-16", "seven days"), ("2026-12-07", "seven days")):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                self.run_entry("--date", date_arg, "--confirm", command="book")
            self.assertIn(message, stderr.getvalue())
        self.assertEqual(self.creates, [])

    def test_live_test_refuses_a_weekend_parking_date(self):
        # The 2026-12-05 live test released on a Saturday and parked on Saturday 12-12.
        cli = ("--at", "2026-12-05T07:00:00", "--building", "NEWTON", "--floor", "Parking Superficie C",
               "--confirm")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as refused:
            parking_release.main(["live-test", "--state-dir", str(self.state), *cli])
        self.assertEqual(refused.exception.code, 2)
        self.assertIn("Saturday 2026-12-12", stderr.getvalue())
        self.assertEqual(self.creates, [])

    def test_operator_chosen_release_and_existing_dates_use_the_parking_date(self):
        self.occurrence = Schedule(time(7), (4,), "NEWTON", "Parking Superficie C").occurrence(date(2026, 12, 4))
        self.target = self.occurrence.target
        self.existing = self.rows({"sc-08"})
        cli = ("--at", "2026-12-04T07:00:00", "--building", "NEWTON",
               "--floor", "Parking Superficie C", "--fanout", "1")
        _, lines = self.run_entry(*cli, command="live-test")
        self.assertEqual(self.desk_outcome(lines), [])
        self.assertEqual(self.desk_submissions, [])
        _, lines = self.run_entry(*cli, "--confirm", command="live-test")
        self.assertEqual(self.desk_outcome(lines), [("booked", 1)])
        self.assertEqual(self.desk_submissions[0][1], date(2026, 12, 11))

        self.existing = self.rows({"tq-08"})
        _, lines = self.run_entry("--to-date", str(self.target), command="reconcile-desks")
        self.assertEqual(self.desk_outcome(lines), [("preview", 0)])
        self.assertEqual(len(self.desk_submissions), 1)
        _, lines = self.run_entry("--to-date", str(self.target), "--confirm", command="reconcile-desks")
        self.assertEqual(self.desk_outcome(lines), [("booked", 1)])
        self.assertEqual(len(self.desk_submissions), 2)

    def test_existing_date_scan_does_not_submit_outside_the_seven_day_window(self):
        self.target += timedelta(days=1)
        self.existing = self.rows({"tq-08"})
        code, lines = self.run_entry("--to-date", str(self.target), "--confirm", command="reconcile-desks")
        self.assertEqual((code, self.desk_outcome(lines)), (0, [("unavailable", 0)]))
        self.assertEqual((self.desk_free_calls, self.desk_submissions), ([], []))

    def test_existing_date_scan_rechecks_parking_before_submitting(self):
        self.existing = self.rows({"tq-08"})
        fetch = self.fetch

        def parking_removed(arg):
            answer = fetch(arg)
            if arg["path"].startswith("/api/v2/user/bookings?"):
                self.existing.clear()
            return answer

        with patch.object(self, "fetch", side_effect=parking_removed):
            _, lines = self.run_entry("--to-date", str(self.target), "--confirm", command="reconcile-desks")
        self.assertEqual(self.desk_outcome(lines), [("parking_unverified", 0)])
        self.assertEqual((self.desk_reads, self.desk_submissions), ([], []))

    def test_whole_day_uses_both_madrid_midnight_offsets_through_the_worker(self):
        for day, hours in ((date(2026, 3, 29), 23), (date(2026, 10, 25), 25)):
            with self.subTest(day=day):
                self.occurrence = Schedule(time(7), (6,), "NEWTON", "Parking Superficie C").occurrence(
                    day - timedelta(days=7))
                self.target = day
                self.existing = self.rows({"sc-08"})
                code, lines = self.run_entry("--to-date", str(day), "--confirm", command="reconcile-desks")
                self.assertEqual((code, self.desk_outcome(lines)), (0, [("booked", 1)]))
                resource, target, start, end = self.desk_submissions[-1]
                self.assertEqual((resource, target, end - start), (DESK_RESOURCE, day, hours * 3_600_000))

    def test_ambiguous_office_catalogue_does_not_disturb_held_parking(self):
        self.existing = self.rows({"tq-08"})
        resources = self.desk_resources["resources"]
        resources.append({**resources[0], "id": "fixture-ambiguous-desk"})
        code, lines = self.run_entry()
        self.assertEqual((code, lines[-1]["outcome"]), (0, "already_booked"))
        self.assertEqual(self.desk_outcome(lines), [("uncertain", 0)])
        self.assertEqual((self.desk_free_calls, self.desk_submissions, self.cancelled), ([], [], []))

    def test_create_conflict_and_unverified_success_are_reported_separately(self):
        self.existing = self.rows({"sc-08"})
        self.desk_mode = "http_conflict"
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("conflict", 1)])
        self.desk_mode = "accepted_unlisted"
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("uncertain", 1)])
        _, lines = self.run_entry()
        self.assertEqual(self.desk_outcome(lines), [("uncertain", 0)])
        self.assertEqual(lines[-1]["outcome"], "already_booked")
        self.assertEqual((len(self.desk_submissions), self.creates, self.cancelled), (2, [], []))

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


    def test_create_url_is_primed_once_just_before_release(self):
        self.run_direct()
        events = self.events()
        primed = next(line for line in self.lines if line["event"] == "primed")
        self.assertEqual(primed["http"], 405)
        self.assertEqual(len(self.primes), 1)
        self.assertAlmostEqual(primed["offset_ms"], -parking_fanout.PRIME_LEAD_SECONDS * 1000, delta=1)
        self.assertLess(events.index("prepared"), events.index("primed"))
        self.assertLess(events.index("primed"), events.index("release_open"))
        self.assertLess(events.index("release_open"), events.index("burst_dispatch"))

    def test_failed_prime_never_delays_or_blocks_the_burst(self):
        self.prime_fails = True
        status, _, _ = self.run_direct()
        self.assertEqual(status, "confirmed")
        primed = next(line for line in self.lines if line["event"] == "primed")
        self.assertIsNone(primed["http"])
        opened = next(line for line in self.lines if line["event"] == "release_open")
        self.assertEqual(opened["offset_ms"], 0)
        self.assertTrue(self.creates)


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
