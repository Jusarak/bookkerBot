"""Reconcile the one desk associated with the parking worker."""

import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from bookker_common import write_json
from parking_api import ACCESS_PATH, FLOOR_RESOURCES, ApiProblem, CONFIRMED, message_code
from parking_schedule import ZONE

BUILDING = "NEWTON"
FLOOR = "Planta S ED-C"
CODE = "CS04/13"
CATALOGUE_FLOOR = "Planta S Ed-C"
CATALOGUE_NAME = f"DESK  {CODE}"
WORKING_HOURS = (25_200_000, 82_800_000)  # 07:00–23:00 from local midnight
FREE_PATH = "/api/v1/users/me/buildings/{building}/floors/{floor}/workstations/subcategories/{subcategory}/free"
CREATE_PATH = "/api/v1/users/me/bookings/workstations/standard"
BOOKED = {"PENDING", "CONFIRMED"}
INACTIVE = {"CANCELLED", "EXPIRED", "FINISHED"}
# Bookker stores a whole-day desk booking as ending at its last 15-minute slot,
# 23:45, not at the next midnight the form sends. Seen on 2026-12-08.
STORED_END_SLACK_MS = 15 * 60 * 1000
DESK_TYPES = {"DESK", "WORKSTATION", "FIXED_WORKSTATION"}
OTHER_TYPES = {"PARKING", "SPACE", "DINNING_AREA"}


@dataclass(frozen=True)
class DeskDay:
    """The exact workstation and its whole-day interval, independent of availability."""

    building_id: str
    resource_id: str
    floor_id: str
    subcategory_id: str
    start: int
    end: int
    maximum_advance: int

    def available(self, api):
        path = FREE_PATH.format(building=self.building_id, floor=self.floor_id,
                                subcategory=self.subcategory_id)
        query = urlencode({"bookingDays[0].startDate": self.start, "bookingDays[0].endDate": self.end,
                           "allDayBookings": "true"})
        free = catalogue_rows(api.call(f"{path}?{query}"), "freeResources")
        return any(row.get("id") == self.resource_id for row in free)

    def create(self, api):
        """Post the whole-day booking and return Bookker's refusal code, or "" when it reported none.

        Bookker refuses with HTTP 200 and "<code>-<NAME>" in a message field.
        """
        answer = api.call(CREATE_PATH, method="POST", body=[{
            "startDate": self.start, "endDate": self.end,
            "resource": {"id": self.resource_id}, "allDayBooking": True,
        }])
        return message_code(json.dumps(answer)) if isinstance(answer, dict) else ""


def catalogue_rows(data, key):
    rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ApiProblem(f"Bookker did not return a {key} list.")
    return rows


def unique_match(rows, description):
    if len(rows) != 1 or not isinstance(rows[0].get("id"), str) or not rows[0]["id"]:
        raise ApiProblem(f"Bookker did not identify one {description}.")
    return rows[0]


def desk_day(api, day):
    """Resolve the verified whole-day desk through the account's scoped catalogue."""
    access = api.call(ACCESS_PATH)
    building = unique_match([row for row in catalogue_rows(access, "buildings")
                             if row.get("name") == BUILDING], "NEWTON building")
    if building.get("timezone") != ZONE.key:
        raise ApiProblem("Bookker did not list NEWTON in Europe/Madrid.")
    floor = unique_match([row for row in catalogue_rows(access, "floors")
                          if row.get("name") == CATALOGUE_FLOOR and row.get("buildingId") == building["id"]],
                         "Planta S Ed-C floor in NEWTON")
    if floor.get("type") != "OFFICE" or not isinstance(floor.get("subcategoryIds"), list):
        raise ApiProblem("Bookker did not list workstation access on the office floor.")
    subcategories = {row["id"] for row in catalogue_rows(access, "subcategories")
                     if row.get("category") == "WORKSTATION" and row.get("id") in floor["subcategoryIds"]}
    path = FLOOR_RESOURCES.format(building=building["id"], floor=floor["id"])
    resource = unique_match([row for row in catalogue_rows(api.call(path), "resources")
                             if row.get("name") == CATALOGUE_NAME and row.get("status") == "ACTIVATED"
                             and row.get("visible") is True and (row.get("floor") or {}).get("id") == floor["id"]
                             and (row.get("subcategory") or {}).get("id") in subcategories],
                            f"visible and active {CATALOGUE_NAME} workstation")
    rule = resource.get("resourceRule") or {}
    advance = rule.get("maximumAdvance")
    if (rule.get("allDayBookings") is not True or type(advance) is not int or advance < 0
            or (rule.get("startTime"), rule.get("endTime")) != WORKING_HOURS):
        raise ApiProblem("Bookker did not expose the verified whole-day workstation rule.")

    # The whole-day form sends consecutive local midnights, even across a DST change.
    start = datetime.combine(day, time(), ZONE)
    end = datetime.combine(day + timedelta(days=1), time(), ZONE)
    return DeskDay(building["id"], resource["id"], floor["id"], resource["subcategory"]["id"],
                   int(start.timestamp() * 1000), int(end.timestamp() * 1000), advance)


def date_at(milliseconds):
    if type(milliseconds) is not int:
        raise ApiProblem("A Bookker interval is missing its timestamp.")
    return datetime.fromtimestamp(milliseconds / 1000, ZONE).date()


def exact_booking(rows, offer):
    unverified = False
    for row in rows:
        status = str(row.get("status", "")).upper()
        if status in INACTIVE:
            continue
        resource = row.get("resource") or {}
        if not resource.get("id"):
            unverified = True
            continue
        if resource["id"] != offer.resource_id:
            continue
        floor = (resource.get("floor") or {}).get("id")
        if floor and floor != offer.floor_id:
            continue
        start, end = row.get("startDate"), row.get("endDate")
        if (not floor or status not in BOOKED or not row.get("id")
                or type(start) is not int or type(end) is not int or end <= start):
            unverified = True
        elif start == offer.start and end in (offer.end, offer.end - STORED_END_SLACK_MS):
            return True
    if unverified:
        raise ApiProblem("Bookker returned a row that could not be verified against the target desk.")
    return False


def overlapping_desk(rows, offer, parking_floors):
    for row in rows:
        status = str(row.get("status", "")).upper()
        if status in INACTIVE:
            continue
        resource = row.get("resource") or {}
        floor = (resource.get("floor") or {}).get("id")
        kind = (resource.get("subcategory") or {}).get("category") or row.get("resourceType")
        is_target = resource.get("id") == offer.resource_id
        if not is_target and (floor in parking_floors or kind in OTHER_TYPES):
            continue
        start, end = row.get("startDate"), row.get("endDate")
        if type(start) is not int or type(end) is not int or end <= start:
            raise ApiProblem("Bookker returned an incomplete desk interval.")
        if start < offer.end and offer.start < end:
            if status in CONFIRMED and (is_target or kind in DESK_TYPES):
                return True
            raise ApiProblem("Bookker did not identify the type or status of an overlapping booking.")
    return False


def display_status(api, rows, day):
    if all(str(row.get("status", "")).upper() in INACTIVE for row in rows):
        return "empty"
    return "booked" if exact_booking(rows, desk_day(api, day)) else "empty"


def reconcile(api, rows, day, state, parking_floors, *, today, submit):
    """Check Bookings first, then make at most one desk request under the date lock."""
    pending = state / f"{day}.desk-cs04-13-pending.json"
    offer = desk_day(api, day)
    if exact_booking(rows, offer):
        if submit:
            pending.unlink(missing_ok=True)
        return "booked", 0
    if pending.exists():
        return "uncertain", 0
    if overlapping_desk(rows, offer, parking_floors):
        return "conflict", 0
    if not 0 <= (day - today).days <= offer.maximum_advance or not offer.available(api):
        return "unavailable", 0
    if not submit:
        return "preview", 0

    # A timeout, crash or delayed Bookings update must not cause another create.
    write_json(pending, {"date": day.isoformat()}, exclusive=True)
    conflict = refused = False
    try:
        refused = bool(offer.create(api))
    except ApiProblem as error:
        conflict = error.status == 409
        # Any other 4xx answer except a timeout or rate limit means Bookker did not take it.
        refused = error.status is not None and 400 <= error.status < 500 and error.status not in (408, 409, 429)
    except Exception:
        pass  # The request may have reached Bookker.
    try:
        booked = exact_booking(api.bookings(day, day), offer)
        if booked or conflict or refused:
            # A definite answer settles the guard, so a later run may try again.
            pending.unlink(missing_ok=True)
            return ("booked" if booked else "conflict" if conflict else "refused"), 1
    except Exception:
        pass  # Keep the pending record when readback or local settlement fails.
    return "uncertain", 1
