"""Refresh and serve today's read-only parking display."""

import argparse
import base64
import hashlib
import json
import os
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import parking_desk
from parking_notify import renew_by_label, renewal_origin, sign_in_needed
from bookker_common import MADRID, write_json
from parking_schedule import ZONE

BUILDING = "NEWTON"
LOTS = {"Parking Torres Quevedo": "torres-quevedo", "Parking Superficie C": "superficie-c"}
# The user units pass %S/bookker-parking-display, which is this same folder.
DISPLAY_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "bookker-parking-display"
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


# Inline icons: no requests, and the CSP allows inline SVG markup.
CAR_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 11l1.6-4.2A2 2 0 0 1 8.5 5.5h7a2 2 0 0 1 '
            '1.9 1.3L19 11m-14 0h14m-14 0a2 2 0 0 0-2 2v3h18v-3a2 2 0 0 0-2-2M6 16v2m12-2v2"/>'
            '<circle cx="7.5" cy="13.5" r=".6"/><circle cx="16.5" cy="13.5" r=".6"/></svg>')
KEY_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="8" cy="15" r="4"/>'
            '<path d="M11 12l8-8m-3 3l2 2m-4 0l1.5 1.5"/></svg>')
DESK_ICON = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9h18M5 9v10m14-10v10M5 14h5M9 4h6v5H9z"/>'
             '</svg>')

STYLE = """
  :root { color-scheme: light dark;
    --bg: #f4f5f7; --card: #ffffff; --text: #15191f; --muted: #5f6774; --line: #e2e5ea;
    --ok: #16794a; --ok-bg: #e3f4ea; --warn: #94570a; --warn-bg: #fbefd9;
    --none: #59606c; --none-bg: #eceef2; --accent: #2563eb; --ring: #ffffff; }
  @media (prefers-color-scheme: dark) { :root {
    --bg: #0e1115; --card: #171b21; --text: #e9ecf1; --muted: #9ba3b0; --line: #262c35;
    --ok: #63d69b; --ok-bg: #13301f; --warn: #f0b75a; --warn-bg: #36280f;
    --none: #a4acb8; --none-bg: #232831; --accent: #5b8cff; --ring: #171b21; } }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 16px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         -webkit-font-smoothing: antialiased; }
  main { max-width: 34rem; margin: 0 auto; padding: 1.5rem 1rem 2.5rem; display: grid; gap: .9rem; }
  header { padding: 0 .25rem .25rem; }
  .eyebrow { margin: 0; font-size: .78rem; font-weight: 600; letter-spacing: .08em;
             text-transform: uppercase; color: var(--muted); }
  h1 { margin: .15rem 0 0; font-size: 1.45rem; font-weight: 700; letter-spacing: -.01em; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 18px; padding: 1.1rem 1.1rem 1.2rem;
          box-shadow: 0 1px 2px rgb(16 24 40 / .04), 0 4px 16px rgb(16 24 40 / .04); }
  .head { display: flex; align-items: center; gap: .6rem; }
  .head svg { width: 1.35rem; height: 1.35rem; fill: none; stroke: currentColor; stroke-width: 1.7;
              stroke-linecap: round; stroke-linejoin: round; color: var(--muted); flex: none; }
  .head svg circle { fill: currentColor; }
  .kind { font-weight: 600; flex: 1; }
  .pill { font-size: .78rem; font-weight: 650; padding: .2rem .6rem; border-radius: 999px;
          color: var(--none); background: var(--none-bg); white-space: nowrap; }
  .ok .pill { color: var(--ok); background: var(--ok-bg); }
  .warn .pill { color: var(--warn); background: var(--warn-bg); }
  .lot { margin: .9rem 0 0; color: var(--muted); font-size: .92rem; }
  .space { margin: .1rem 0 0; font-size: clamp(2.2rem, 11vw, 3.4rem); font-weight: 800; line-height: 1.1;
           letter-spacing: -.02em; font-variant-numeric: tabular-nums; white-space: pre-wrap; overflow-wrap: anywhere; }
  .detail { margin: .7rem 0 0; color: var(--muted); }
  figure { position: relative; margin: 1rem 0 0; border-radius: 12px; overflow: hidden;
           border: 1px solid var(--line); background: #fff; }
  img { display: block; width: 100%; height: auto; }
  .marker { position: absolute; width: 1.25rem; height: 1.25rem; transform: translate(-50%, -50%);
            border-radius: 50%; background: var(--accent); border: 3px solid var(--ring);
            box-shadow: 0 1px 4px rgb(0 0 0 / .35); pointer-events: none; }
  .marker::after { content: ""; position: absolute; inset: -3px; border-radius: 50%;
                   border: 2px solid var(--accent); animation: pulse 1.8s ease-out infinite; }
  @keyframes pulse { from { transform: scale(1); opacity: .9; } to { transform: scale(2.6); opacity: 0; } }
  @media (prefers-reduced-motion: reduce) { .marker::after { animation: none; opacity: 0; } }
  footer { padding: 0 .25rem; font-size: .85rem; color: var(--muted); }
  footer a { color: var(--muted); }
  .renew { display: inline-block; margin-top: .9rem; padding: .6rem 1rem; border-radius: 10px;
           background: var(--warn); color: var(--card); font-weight: 650; text-decoration: none; }
  .renew:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
  footer p { margin: 0; }
  .alert { color: var(--warn); font-weight: 600; margin-top: .2rem; }
"""


def card(kind, icon, tone, pill, body):
    return (f'<section class="card {tone}" aria-label="{kind}"><div class="head">{icon}'
            f'<span class="kind">{kind}</span><span class="pill">{pill}</span></div>{body}</section>')


def sign_in_card(reason, renewal):
    if not reason:
        return ""
    body = f'<p class="detail">{escape(reason)}. Approve a new sign-in before the next release.</p>'
    if renewal:
        body += f'<a class="renew" href="{escape(renewal)}/">Renew sign-in</a>'
    else:
        body += '<p class="detail">Open the Bookker renewal page on the tailnet.</p>'
    return card("Bookker sign-in", KEY_ICON, "warn", "Needed", body)


def render_page(snapshot, now, *, sign_in=None, renewal=None, renew_by=None):
    day = now.date()
    date_label = f"{day:%A}, {day.day} {day:%B %Y}"
    failed = bool(snapshot.get("failed"))
    if not snapshot:
        parking = card("Parking", CAR_ICON, "warn", "Unavailable", '<p class="detail">Booking status unavailable</p>')
        verification = ""
    else:
        verified = datetime.fromisoformat(snapshot["verified_at"]).astimezone(ZONE)
        age_label = ""
        if failed:
            minutes = int((now.timestamp() - verified.timestamp()) // 60)
            hours, minutes = divmod(minutes, 60)
            age = f"{hours}h {minutes}m" if hours else f"{minutes}m"
            age_label = f" · {age} ago"
        verification = (f'<p class="verification">Last verified '
                        f'<time datetime="{verified.isoformat()}">{verified:%H:%M %Z}</time>{age_label}</p>')
        if failed:
            verification += '<p class="alert">Bookker verification failed</p>'
        booking = snapshot["booking"]
        if booking:
            lot, space = escape(booking["lot"]), escape(booking["space"])
            body = f'<p class="lot">{BUILDING} · {lot}</p><p class="space">{space}</p>'
            plan = booking["map"]
            if plan:
                body += (f'<figure><img src="{map_url(snapshot, plan)}" alt="{lot}, bay {space} marked">'
                         f'<span class="marker" aria-hidden="true" '
                         f'style="left:{plan["x"]}%;top:{plan["y"]}%"></span></figure>')
            else:
                body += '<p class="detail">Map unavailable</p>'
            parking = card("Parking", CAR_ICON, "warn" if failed else "ok", "Stale" if failed else "Booked", body)
        elif failed:
            parking = card("Parking", CAR_ICON, "warn", "Unavailable",
                           '<p class="detail">Booking status unavailable</p>')
        else:
            parking = card("Parking", CAR_ICON, "none", "None", '<p class="detail">No parking booking today</p>')

    desk = snapshot.get("desk")
    if desk not in ("booked", "empty"):
        tone, pill, desk_text = "warn", "Unknown", f"Desk {parking_desk.CODE} booking status unknown"
    elif failed:
        tone, pill, desk_text = "warn", "Stale", f"Desk {parking_desk.CODE} booking status stale"
    elif desk == "booked":
        tone, pill = "ok", "Booked"
        desk_text = f"Desk {parking_desk.CODE} booked · {parking_desk.BUILDING}, {parking_desk.FLOOR}"
    else:
        tone, pill, desk_text = "none", "None", f"No booking for desk {parking_desk.CODE} today"
    desk_card = card("Desk", DESK_ICON, tone, pill, f'<p class="detail">{desk_text}</p>')
    due = f" · renew by {escape(renew_by)}" if renew_by and not sign_in else ""
    renew_link = f'<p><a href="{escape(renewal)}/">Bookker sign-in</a>{due}</p>' if renewal else ""

    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#f4f5f7" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0e1115" media="(prefers-color-scheme: dark)">
<title>Today's parking</title>
<style>{STYLE}</style>
<main>
  <header>
    <p class="eyebrow">Today's parking</p>
    <h1><time datetime="{day.isoformat()}">{date_label}</time></h1>
  </header>
  {sign_in_card(sign_in, renewal)}
  {parking}
  {desk_card}
  <footer>{verification}{renew_link}</footer>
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
            state_dir = getattr(self.server, "state_dir", None)
            reason = sign_in_needed(state_dir) if state_dir else None
            body = render_page(snapshot, now, sign_in=reason, renewal=getattr(self.server, "renewal", None),
                               renew_by=renew_by_label(state_dir) if state_dir else None).encode("utf-8")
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
    serve_parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/bookker-parking"),
                              help="Worker state, read only for sign-in markers and the session file's metadata")
    for command in (refresh_parser, serve_parser):
        command.add_argument("--display-dir", type=Path, default=DISPLAY_DIR)
    args = parser.parse_args(argv)
    if args.command == "refresh":
        return refresh(args.state_dir, args.display_dir)
    with ThreadingHTTPServer(("127.0.0.1", 8504), DisplayHandler) as server:
        server.display_dir = args.display_dir
        server.state_dir = args.state_dir
        try:
            server.renewal = renewal_origin()
        except ValueError:
            server.renewal = None
        server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
