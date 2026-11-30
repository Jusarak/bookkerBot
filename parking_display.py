"""Refresh and serve today's read-only parking display."""

import argparse
import base64
import hashlib
import json
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import parking_desk
from bookker_common import MADRID, write_json
from parking_schedule import ZONE

BUILDING = "NEWTON"
LOTS = {"Parking Torres Quevedo": "torres-quevedo", "Parking Superficie C": "superficie-c"}
DISPLAY_DIR = Path("/var/lib/bookker-parking-display")
SNAPSHOT = "today.json"
MAX_PLAN_BYTES = 5 * 1024 * 1024
PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"


def madrid_now():
    return datetime.now(ZONE)


def read_record(path):
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def receipt_answers(state_dir, day):
    """Return the retained booking ID and the IDs of successfully released extras."""
    date = day.isoformat()
    receipt = read_record(state_dir / f"{date}.burst-result.json")
    if (receipt.get("date") != date or receipt.get("building") != BUILDING
            or receipt.get("dry_run") or receipt.get("outcome") == "preview"):
        return None, set()
    answers = receipt.get("answers")
    if not isinstance(answers, list) or not all(isinstance(answer, dict) for answer in answers):
        return None, set()

    released = receipt.get("released")
    released = released if isinstance(released, list) else []
    confirmed, discarded = {}, set()
    for index, answer in enumerate(answers):
        booking_id = answer.get("booking")
        if answer.get("outcome") == "confirmed" and isinstance(booking_id, str) and booking_id:
            if answer.get("cancelled") is True or index in released:
                discarded.add(booking_id)
            else:
                confirmed[index] = booking_id

    if "kept" in receipt:
        kept = receipt["kept"]
        return (confirmed.get(kept) if type(kept) is int else None), discarded
    return (next(iter(confirmed.values())) if len(confirmed) == 1 else None), discarded


def active_booking(api, state_dir, day, rows):
    from parking_api import ACCESS_PATH, CONFIRMED, ApiProblem, parking_floor, parking_on

    if not rows:
        return None

    access = api.call(ACCESS_PATH)
    floors = {}
    for lot in LOTS:
        site, level, _ = parking_floor(access, BUILDING, lot)
        floor_id = level.get("id")
        if not isinstance(floor_id, str) or not floor_id or floor_id in floors:
            raise ApiProblem("Bookker did not return distinct parking floor IDs.")
        floors[floor_id] = (lot, SimpleNamespace(floor=floor_id, zone=site.get("timezone") or MADRID))

    retained_booking, discarded = receipt_answers(state_dir, day)
    candidates = []
    for row in rows:
        resource = row.get("resource") or {}
        floor_id = (resource.get("floor") or {}).get("id")
        if floor_id not in floors:
            continue
        lot, identity = floors[floor_id]
        booking_id = row.get("id")
        if booking_id in discarded:
            continue
        if str(row.get("status", "")).upper() in CONFIRMED and not row.get("startDate"):
            raise ApiProblem("An active parking row is missing its start date.")
        if not parking_on(row, identity, day):
            continue
        space = resource.get("name")
        if not isinstance(booking_id, str) or not booking_id or not isinstance(space, str) or not space.strip():
            raise ApiProblem("An active parking row is missing its booking ID or space code.")
        # A booking can move while retaining its ID. Display the current row's location.
        is_keeper = booking_id == retained_booking
        candidates.append(((not is_keeper, row["startDate"], booking_id),
                           (lot, space, floor_id, resource.get("id"))))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def verified_plan(directory, lot, space, floor_id, resource_id):
    """Read an operator-verified floor plan and point for this exact resource."""
    stem = LOTS[lot]
    manifest = read_record(directory / f"{stem}.json")
    bays = manifest.get("bays")
    if (manifest.get("floor_id") != floor_id or not isinstance(bays, dict)
            or not isinstance(resource_id, str)):
        return None
    bay = bays.get(resource_id)
    if not isinstance(bay, dict) or bay.get("space") != space:
        return None
    x, y = bay.get("x"), bay.get("y")
    if any(type(point) not in (int, float) or not 0 < point < 100 for point in (x, y)):
        return None
    try:
        with (directory / f"{stem}.png").open("rb") as image:
            png = image.read(MAX_PLAN_BYTES + 1)
    except OSError:
        return None
    if len(png) > MAX_PLAN_BYTES or not png.startswith(PNG_HEADER):
        return None
    digest = hashlib.sha256(png).hexdigest()
    if digest != manifest.get("image_sha256"):
        return None
    return {"png": base64.b64encode(png).decode("ascii"), "sha256": digest, "x": x, "y": y}


def todays_snapshot(display_dir, now):
    snapshot = read_record(display_dir / SNAPSHOT)
    if snapshot.get("date") != now.date().isoformat() or "booking" not in snapshot:
        return {}
    try:
        verified = datetime.fromisoformat(snapshot["verified_at"])
    except (KeyError, TypeError, ValueError):
        return {}
    if verified.tzinfo is None or verified.astimezone(ZONE).date() != now.date() or verified > now:
        return {}
    return snapshot


def refresh(state_dir, display_dir):
    from parking_release import journal, with_session
    from parking_session import session_lock

    display_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with session_lock(display_dir / "refresh.lock"):
        day = madrid_now().date()

        def read_day(api):
            rows = api.bookings(day, day)
            parking = active_booking(api, state_dir, day, rows)
            try:
                desk = parking_desk.display_status(api, rows, day)
            except Exception:
                desk = "unknown"
            return parking, desk

        try:
            booking, desk = with_session(state_dir / "session.json", read_day)
        except Exception:
            # Bookker errors may contain account or session material.
            now = madrid_now()
            if now.date() == day:
                previous = todays_snapshot(display_dir, now)
                write_json(display_dir / SNAPSHOT, {**previous, "date": day.isoformat(), "failed": True})
            journal({"event": "parking_display_refresh", "outcome": "read_failed"})
            return 1

        verified = madrid_now()
        if verified.date() != day:
            journal({"event": "parking_display_refresh", "outcome": "date_changed"})
            return 1
        summary = None
        outcome = "empty"
        if booking:
            lot, space, floor_id, resource_id = booking
            plan = verified_plan(display_dir / "maps", lot, space, floor_id, resource_id)
            summary = {"lot": lot, "space": space, "map": plan}
            outcome = "booked" if plan else "map_unavailable"
        write_json(display_dir / SNAPSHOT, {
            "date": day.isoformat(), "verified_at": verified.isoformat(timespec="seconds"), "booking": summary,
            "desk": desk,
        })
        journal({"event": "parking_display_refresh", "outcome": outcome, "desk": desk})
        return 0


def map_url(snapshot, plan):
    return f"/map/{snapshot['date']}/{plan['sha256']}.png"


def render_page(snapshot, now):
    day = now.date()
    date_label = f"{day:%A}, {day.day} {day:%B %Y}"
    if not snapshot:
        result = "<p>Booking status unavailable</p>"
        verification = ""
    else:
        verified = datetime.fromisoformat(snapshot["verified_at"]).astimezone(ZONE)
        age_label = ""
        if snapshot.get("failed"):
            minutes = int((now.timestamp() - verified.timestamp()) // 60)
            hours, minutes = divmod(minutes, 60)
            age = f"{hours}h {minutes}m" if hours else f"{minutes}m"
            age_label = f" · {age} ago"
        verification = (f'<p class="verification">Last verified '
                        f'<time datetime="{verified.isoformat()}">{verified:%H:%M %Z}</time>{age_label}</p>')
        if snapshot.get("failed"):
            verification += "<p>Bookker verification failed</p>"
        booking = snapshot["booking"]
        if booking:
            lot, space = escape(booking["lot"]), escape(booking["space"])
            result = f'<p class="lot">{BUILDING} / {lot}</p><p class="space">{space}</p>'
            plan = booking["map"]
            if plan:
                result += (f'<figure><img src="{map_url(snapshot, plan)}" alt="{lot}, bay {space} marked">'
                           f'<span class="marker" aria-hidden="true" '
                           f'style="left:{plan["x"]}%;top:{plan["y"]}%"></span></figure>')
            else:
                result += "<p>Map unavailable</p>"
        elif snapshot.get("failed"):
            result = "<p>Booking status unavailable</p>"
        else:
            result = "<p>No parking booking today</p>"

    desk = snapshot.get("desk")
    if desk not in ("booked", "empty"):
        desk_text = f"Desk {parking_desk.CODE} booking status unknown"
    elif snapshot.get("failed"):
        desk_text = f"Desk {parking_desk.CODE} booking status stale"
    elif desk == "booked":
        desk_text = f"Desk {parking_desk.CODE} booked · {parking_desk.BUILDING}, {parking_desk.FLOOR}"
    else:
        desk_text = f"No booking for desk {parking_desk.CODE} today"

    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Today's parking</title>
<style>
  :root {{ color-scheme: light; font-family: system-ui, sans-serif; color: #172528; background: #f3f6f5; }}
  body {{ margin: 0; }}
  main {{ max-width: 42rem; margin: 0 auto; padding: 1.25rem 1rem 2rem; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 .25rem; }}
  time, .verification {{ color: #45605e; }}
  .lot {{ font-weight: 600; margin: 1.25rem 0 0; }}
  .space {{ font: 800 clamp(1.7rem, 8vw, 3rem)/1.2 system-ui, sans-serif; margin: .25rem 0 1rem;
            white-space: pre-wrap; overflow-wrap: anywhere; }}
  figure {{ position: relative; margin: 0; }}
  img {{ display: block; width: 100%; height: auto; }}
  .marker {{ position: absolute; transform: translate(-50%, -50%); box-sizing: border-box;
             width: 1.3rem; height: 1.3rem; border: 3px solid white; border-radius: 50%;
             background: #d60c39; box-shadow: 0 0 0 2px #4c0011; pointer-events: none; }}
</style>
<main>
  <h1>Today's parking</h1>
  <time datetime="{day.isoformat()}">{date_label}</time>
  {result}
  <p>{desk_text}</p>
  {verification}
</main>
</html>"""


class DisplayHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.show(send_body=True)

    def do_HEAD(self):
        self.show(send_body=False)

    def show(self, *, send_body):
        now = madrid_now()
        snapshot = todays_snapshot(self.server.display_dir, now)
        if self.path == "/":
            status, content_type = 200, "text/html; charset=utf-8"
            body = render_page(snapshot, now).encode("utf-8")
        else:
            booking = snapshot.get("booking") or {}
            plan = booking.get("map")
            status, content_type, body = 404, "text/plain; charset=utf-8", b"Not found\n"
            if plan and self.path == map_url(snapshot, plan):
                try:
                    body = base64.b64decode(plan["png"], validate=True)
                except (KeyError, ValueError):
                    pass
                else:
                    status, content_type = 200, "image/png"

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        if send_body:
            self.wfile.write(body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    refresh_parser = commands.add_parser("refresh")
    refresh_parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"))
    serve_parser = commands.add_parser("serve")
    for command in (refresh_parser, serve_parser):
        command.add_argument("--display-dir", type=Path, default=DISPLAY_DIR)
    args = parser.parse_args(argv)
    if args.command == "refresh":
        return refresh(args.state_dir, args.display_dir)
    with ThreadingHTTPServer(("127.0.0.1", 8504), DisplayHandler) as server:
        server.display_dir = args.display_dir
        server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
