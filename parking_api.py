"""Direct Bookker API parking release.

The release instant is the only moment next week's inventory can be claimed, and
Bookker's own web app creates one reservation with a single POST to
``/api/v1/parkings/bookings/manual`` carrying ``slotSelected``. This module
copies that call instead of driving the results list: it resolves the building,
floor, parking subcategory, vehicle, whole-day window and slot list while warming
up, then at the release instant posts one reservation per slot from inside the
warmed page, every request in the same event-loop turn. No availability search
and no DOM, so the cost at release is one round trip rather than a UI sequence.

Nothing here trusts a pre-release availability snapshot: the warm-up reads only
date-independent inventory, and whether a slot is free is decided by the create
call itself.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

API_ORIGIN = "https://api.bookkercorp.com"
ACCESS_PATH = "/api/v1/users/me/resourceswithaccess"
VEHICLES_PATH = "/api/v1/parkings/vehicles"
FLOOR_RESOURCES = "/api/v1/buildings/{building}/floors/{floor}/resources"
CREATE_PATH = "/api/v1/parkings/bookings/manual"
FREE_PATH = "/api/v1/parkings/bookings/manual/free"
BOOKINGS_PATH = "/api/v2/user/bookings?rangeStartDate={start}&rangeEndDate={end}"
DELETE_PATH = "/api/v2/bookings/{booking}"
# The Angular interceptor adds these. Copy them so the call is indistinguishable.
FORWARDED = ("app-version", "user-access-token", "user-language", "x-csrf-token")
# Bookker shows a fresh parking reservation as PENDING until its check-in window.
CONFIRMED = {"PENDING", "CONFIRMED", "ACCEPTED", "CHECKED_IN"}
# Bookker answers a refusal with HTTP 200 and "<code>-<NAME>" in a message field,
# so a status code alone never means the reservation exists.
QUOTA = "4036"          # INVALID_USER_MAX_PARKING_BOOKING: this account's daily cap
TAKEN = "4001"          # RESOURCE_ALREADY_HAS_BOOKING: somebody else holds that slot
NO_RESOURCES = "4030"   # NO_AVAILABLE_RESOURCES
UNAVAILABLE_CODES = {TAKEN, "4032", "4033", "4034", "4035"}

FETCH_JSON = """async ({origin, path, method, headers, body, timeout_ms}) => {
    const response = await fetch(origin + path, {
        method, headers, credentials: 'include',
        signal: AbortSignal.timeout(timeout_ms),
        body: body === null ? undefined : JSON.stringify(body),
    });
    const text = await response.text();
    try { return {status: response.status, json: JSON.parse(text)}; }
    catch (error) { return {status: response.status, json: null, text: text.slice(0, 400)}; }
}"""

# Each batch leaves in one turn of the event loop. Batches follow each other with
# no delay at all: the only reason to stop early is that Bookker already took one,
# because every extra acceptance is a reservation that has to be deleted again.
BURST = r"""async ({origin, path, headers, body, batches, timeout_ms}) => {
    const start = performance.now();
    const taken = /"message"\s*:\s*"\d{4}-/;
    const results = [];
    for (let index = 0; index < batches.length; index += 1) {
        const answers = await Promise.all(batches[index].map(slot => {
            const sent = performance.now();
            return fetch(origin + path, {
                method: 'POST', headers, credentials: 'include',
                signal: AbortSignal.timeout(timeout_ms),
                body: JSON.stringify({...body, slotSelected: {id: slot.id}}),
            }).then(async response => ({
                slot, batch: index, status: response.status, sent_ms: sent - start,
                latency_ms: performance.now() - sent, text: (await response.text()).slice(0, 600),
            })).catch(error => ({
                slot, batch: index, status: 0, sent_ms: sent - start,
                latency_ms: performance.now() - sent, text: String(error).slice(0, 200),
            }));
        }));
        results.push(...answers);
        // Only a hint for whether to keep firing; Python settles what actually exists.
        if (answers.some(a => a.status >= 200 && a.status < 300 && !taken.test(a.text))) break;
    }
    return {total_ms: performance.now() - start, results};
}"""


class HeaderCapture:
    """Keep the headers Bookker's own app sends so the direct calls match it."""

    def __init__(self):
        self.headers = {}

    def watch(self, context):
        context.on("request", self.seen)

    def seen(self, request):
        # Keep the newest authenticated call's headers: the sign-in probe carries a
        # placeholder token, and Bookker can refresh the real one while the page lives.
        if not request.url.startswith(API_ORIGIN) or "/auth/" in request.url:
            return
        headers = request.headers or {}
        if all(headers.get(name) for name in FORWARDED):
            self.headers = dict(headers)


class ApiProblem(Exception):
    """Bookker's API could not be read or did not answer as its web app expects."""

    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status

    @property
    def expired(self):
        return self.status in (401, 403)


@dataclass(frozen=True)
class Identity:
    building: str
    floor: str
    subcategory: str
    vehicle: str | None
    zone: str
    shifts: tuple[tuple[int, int], ...]  # milliseconds from local midnight
    slots: tuple[tuple[str, str], ...]   # (id, name) in Bookker's own order

    def window(self, target):
        """The whole-day interval as Bookker's epoch milliseconds, across DST."""
        if not self.shifts:
            raise ApiProblem("The building's parking rule exposes no shifts.")
        midnight = datetime.combine(target, time(0), ZoneInfo(self.zone))
        start, end = self.shifts[0][0], self.shifts[-1][1]
        for left, right in zip(self.shifts, self.shifts[1:]):
            if left[1] != right[0]:
                raise ApiProblem("The building's parking shifts are not contiguous.")
        return (int((midnight + timedelta(milliseconds=start)).timestamp() * 1000),
                int((midnight + timedelta(milliseconds=end)).timestamp() * 1000))

    def booking_body(self, target):
        start, end = self.window(target)
        body = {"buildingId": self.building, "floorId": self.floor, "subcategoryId": self.subcategory,
                "bookingDays": [{"startDate": start, "endDate": end}]}
        if self.vehicle:
            body["vehicleId"] = self.vehicle
        return body


def parking_floor(access, building, floor):
    """Resolve the named parking floor on the named building from account access."""
    buildings = [item for item in access.get("buildings", []) if item.get("name") == building]
    if len(buildings) != 1:
        raise ApiProblem("Bookker did not expose exactly one building and floor with those names.")
    site = buildings[0]
    floors = [item for item in access.get("floors", [])
              if item.get("name") == floor and item.get("buildingId") == site["id"]]
    if len(floors) != 1:
        raise ApiProblem("Bookker did not expose exactly one building and floor with those names.")
    level = floors[0]
    parking = [item for item in access.get("subcategories", [])
               if item.get("category") == "PARKING" and item["id"] in (level.get("subcategoryIds") or [])]
    if len(parking) != 1 or level.get("type") != "PARKING":
        raise ApiProblem("The named floor does not expose exactly one parking subcategory.")
    return site, level, parking[0]


class ApiSession:
    """Issues Bookker API calls from the warmed page with the app's own headers."""

    def __init__(self, page, headers):
        self.page = page
        self.headers = {"content-type": "application/json", "accept": "application/json, text/plain, */*",
                        **{name: value for name, value in headers.items() if name in FORWARDED}}
        missing = [name for name in FORWARDED if name not in self.headers]
        if missing:
            from bookker_common import same_origin
            from bookker_signin import MICROSOFT
            # Left on Microsoft's sign-in, the session is signed out: report it as
            # such so the release raises the renewal alert (missed on 2026-12-08).
            if same_origin(page.url, MICROSOFT):
                raise ApiProblem("The saved session is signed out: Microsoft asked for sign-in.", 401)
            raise ApiProblem("The warmed page did not expose Bookker's API headers.")

    def call(self, path, *, method="GET", body=None, timeout=15_000):
        answer = self.page.evaluate(FETCH_JSON, {
            "origin": API_ORIGIN, "path": path, "method": method, "timeout_ms": timeout,
            "headers": self.headers, "body": body,
        })
        if answer["status"] != 200 or answer.get("json") is None:
            raise ApiProblem(f"Bookker answered {answer['status']} for a {method} the web app makes.",
                             answer["status"])
        return answer["json"]

    def identity(self, building, floor, *, timeout=15_000):
        access = self.call(ACCESS_PATH, timeout=timeout)
        site, level, parking = parking_floor(access, building, floor)
        rule = site.get("parkingRule") or {}
        shifts = tuple(sorted((shift["startMs"], shift["endMs"]) for shift in rule.get("shifts") or ()))
        vehicles = [vehicle for vehicle in self.call(VEHICLES_PATH, timeout=timeout).get("vehicles", [])
                    if any(link.get("buildingId") == site["id"] and link.get("vehicleStatus") == "VALIDATED"
                           for link in vehicle.get("vehicleBuildings") or ())]
        resources = self.call(FLOOR_RESOURCES.format(building=site["id"], floor=level["id"]), timeout=timeout)
        slots = tuple((item["id"], item.get("name") or item.get("posterCode") or item["id"])
                      for item in (resources.get("resources") or resources.get("freeResources") or resources)
                      if isinstance(item, dict) and item.get("id") and item.get("status") == "ACTIVATED"
                      and item.get("visible") is not False)
        if not slots:
            raise ApiProblem("Bookker listed no active parking slots on the named floor.")
        return Identity(building=site["id"], floor=level["id"], subcategory=parking["id"],
                        vehicle=vehicles[0]["vehicleId"] if vehicles else None,
                        zone=site.get("timezone") or "Europe/Madrid", shifts=shifts, slots=slots)

    def reserve(self, identity, target, batches, *, timeout=3_000):
        """Post one reservation per slot, one batch per turn, back to back.

        ``timeout`` is an abort ceiling for a single request, never a delay: the
        next batch follows as soon as the previous batch's answers arrive.
        """
        return self.page.evaluate(BURST, {
            "origin": API_ORIGIN, "path": CREATE_PATH, "headers": self.headers,
            "body": identity.booking_body(target), "timeout_ms": timeout,
            "batches": [[{"id": slot, "name": name} for slot, name in batch] for batch in batches],
        })

    def prime(self, *, timeout=1_500):
        """Warm the create URL's CORS preflight and connection without creating anything.

        Each create carries the app's custom headers, so the browser must first ask
        Bookker with an OPTIONS round trip. Bookker allows every method and caches
        the answer for 30 minutes, but echoes only the headers asked for. A GET to the
        same URL with the same headers caches that answer for the burst's POSTs and
        leaves the HTTP/2 connection open. Bookker answers the GET itself with an
        error, so its status only shows that the round trip completed.
        """
        answer = self.page.evaluate(FETCH_JSON, {
            "origin": API_ORIGIN, "path": CREATE_PATH, "method": "GET", "headers": self.headers,
            "body": None, "timeout_ms": timeout,
        })
        return answer["status"]

    def free(self, identity, target, *, timeout=15_000):
        """Availability, for the record only. Never gates a reservation."""
        start, end = identity.window(target)
        body = {"buildingId": identity.building, "floorId": identity.floor,
                "subcategoryId": identity.subcategory, "features": [],
                "bookingDays": [{"startDate": start, "endDate": end}]}
        if identity.vehicle:
            body["vehicleId"] = identity.vehicle
        return self.call(FREE_PATH, method="POST", body=body, timeout=timeout)

    def bookings(self, first, last, *, timeout=15_000):
        """Reservations Bookker lists for the inclusive local date range.

        Bookker treats rangeEndDate as exclusive, so a same-day range returns
        nothing. Ask for the day after the last date the caller wants.
        """
        path = BOOKINGS_PATH.format(start=first.isoformat(), end=(last + timedelta(days=1)).isoformat())
        data = self.call(path, timeout=timeout)
        rows = data.get("userIsOrganizer") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ApiProblem("Bookker did not return a bookings list.")
        return rows

    def cancel(self, booking, *, timeout=15_000):
        """Delete one reservation by the id its create returned."""
        answer = self.page.evaluate(FETCH_JSON, {
            "origin": API_ORIGIN, "path": DELETE_PATH.format(booking=booking),
            "method": "DELETE", "headers": self.headers, "body": None, "timeout_ms": timeout,
        })
        return answer["status"] in (200, 204)


def parking_on(booking, identity, target):
    """True when Bookker lists this reservation on the target date and floor."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    start = booking.get("startDate")
    resource = booking.get("resource") or {}
    if not start or (resource.get("floor") or {}).get("id") != identity.floor:
        return False
    local = datetime.fromtimestamp(start / 1000, ZoneInfo(identity.zone)).date()
    return local == target and str(booking.get("status", "")).upper() in CONFIRMED


def slot_number(name):
    """The trailing number Bookker shows in a slot name, or None."""
    import re
    match = re.search(r"(\d+)\s*$", name or "")
    return int(match.group(1)) if match else None


def ordered_slots(slots, preferred):
    """Preferred slot numbers first in the order given, then the rest ascending."""
    by_number = {}
    for slot, name in slots:
        by_number.setdefault(slot_number(name), []).append((slot, name))
    order = []
    for number in preferred:
        order.extend(by_number.pop(number, ()))
    for number in sorted(key for key in by_number if key is not None):
        order.extend(by_number.pop(number))
    for leftover in by_number.values():  # unreadable names keep Bookker's own order
        order.extend(leftover)
    return tuple(order)


def batched(slots, size):
    """Split the ordered slots into fixed-size batches."""
    size = max(1, size)
    return tuple(tuple(slots[start:start + size]) for start in range(0, len(slots), size))


def listed_slots(bookings, identity, target):
    """Map resource id to reservation id for what Bookker lists on the target date."""
    found = {}
    for booking in bookings:
        if parking_on(booking, identity, target) and booking.get("id"):
            found[(booking.get("resource") or {}).get("id")] = booking["id"]
    return found


# Bookker logs a saved session out on load once it has been idle for its
# sessionTimeout (3 hours in production), before any API call. Its own login
# page re-establishes the session from the same Microsoft sign-in when only the
# account email is entered. Microsoft still decides whether to ask for more.
BOOKKER_WEBAPP = "https://webapp.bookkercorp.com"
LOGIN_EMAIL = 'app-login input[type="email"][name="email"]:visible'
RELOGIN_TIMEOUT_MS = 20_000


def resume_bookker_login(page, email, capture, *, timeout_ms=RELOGIN_TIMEOUT_MS):
    """Enter the saved account's email on Bookker's login page and wait for an authenticated call.

    Never types a password or acts on a Microsoft page. Returns True once the app
    issues an authenticated request.
    """
    from bookker_common import same_origin

    if capture.headers or not email or not same_origin(page.url, BOOKKER_WEBAPP):
        return bool(capture.headers)
    field = page.locator(LOGIN_EMAIL)
    try:
        field.first.wait_for(state="visible", timeout=5_000)
    except Exception:
        return False
    if field.count() != 1:
        return False
    field.fill(email)
    field.press("Enter")
    waited = 0
    while not capture.headers and waited < timeout_ms:
        page.wait_for_timeout(200)
        waited += 200
    return bool(capture.headers)


def open_signed_in(client, capture, *, timezone_id):
    """Open the saved session and recover from Bookker's idle logout when it happens."""
    from bookker_common import saved_account_email

    client.open_with_session(timezone_id=timezone_id)
    if not capture.headers:
        import json
        try:
            state = json.loads(client.auth_state_path.read_bytes())
        except (AttributeError, OSError, ValueError):
            return
        resume_bookker_login(client.page, saved_account_email(state), capture)


def capturing(make_client):
    """Wrap a client so Bookker's own API headers are captured as the page loads."""
    capture = HeaderCapture()
    client = make_client()
    launch = client._launch

    def hooked(*args, **kwargs):
        launch(*args, **kwargs)
        capture.watch(client.context)

    client._launch = hooked
    return client, capture


def message_code(text):
    """The leading numeric code of a Bookker message, or "" when it reports none."""
    import json
    try:
        message = str((json.loads(text) or {}).get("message") or "")
    except Exception:
        return ""
    head = message.split("-", 1)[0]
    return head if head.isdigit() else ""


def classify(result):
    """Map one create answer onto the worker's vocabulary.

    A clean answer is only ``accepted``: whether the reservation exists is
    settled by reading Bookker's own list afterwards, never by this body.
    """
    status, text = result["status"], result.get("text") or ""
    if status == 0:
        return "unknown"
    code = message_code(text)
    if code == QUOTA:
        return "already_booked"
    if code == NO_RESOURCES or code in UNAVAILABLE_CODES or status in (409, 410):
        return "unavailable"
    if status in (401, 403):
        return "auth_required"
    if code:
        return "refused"
    if status in (200, 201):
        return "accepted"
    if 400 <= status < 500:
        return "refused"
    return "unknown"


def created(result):
    """The reservation ids and slot names Bookker reports for an accepted create."""
    import json
    try:
        bookings = (json.loads(result.get("text") or "") or {}).get("bookings") or []
    except Exception:
        return []
    return [{"booking": item.get("id"), "space": (item.get("resource") or {}).get("name"),
             "start": item.get("startDate"), "end": item.get("endDate"),
             "status": item.get("status")} for item in bookings if item.get("id")]
