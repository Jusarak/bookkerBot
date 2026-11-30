"""Fixture smoke through the daily refresh and the read-only HTTP handler."""

import contextlib
import hashlib
import io
import re
import struct
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import parking_api
import parking_display as display
import parking_release
from bookker_common import write_json
from test_parking_api import BUILDING, FLOORS, SUBCATEGORY, FakeClient, identity
from test_parking_renewal import OfflineConnection

SC = "Parking Superficie C"
TQ = "Parking Torres Quevedo"
SATURDAY = datetime(2026, 12, 5, 0, 5, tzinfo=display.ZONE)


def fixture_png(bay_color):
    """Draw six synthetic bays centered at x=20/50/80% and y=25/75%."""
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    pixels = bytearray()
    for y in range(120):
        pixels.append(0)
        for x in range(240):
            in_bay = min(abs(x - center) for center in (48, 120, 192)) < 22
            in_bay &= min(abs(y - center) for center in (30, 90)) < 20
            pixels.extend(bay_color if in_bay else (235, 239, 238))
    return (display.PNG_HEADER[:8] + chunk(b"IHDR", struct.pack(">IIBBBBB", 240, 120, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


class DailyDisplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.display = self.state / "display"
        self.maps = self.display / "maps"
        self.maps.mkdir(parents=True)
        self.now = SATURDAY
        self.rows = []
        self.bookings_error = None
        self.headers = dict.fromkeys(parking_api.FORWARDED, "fixture")
        self.requests = []
        clock = patch.object(display, "madrid_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def row(self, booking, lot, resource, space, *, days=0, status="PENDING"):
        start, _ = identity(lot).window(self.now.date() + timedelta(days=days))
        return {"id": booking, "status": status, "startDate": start,
                "resource": {"id": resource, "name": space, "floor": {"id": FLOORS[lot]}}}

    def receipt(self, *answers, days=0, **extra):
        day = self.now.date() + timedelta(days=days)
        write_json(self.state / f"{day}.burst-result.json", {
            "date": day.isoformat(), "building": display.BUILDING, "answers": answers, **extra,
        })

    def install_plan(self, lot, resource, space, x, y, color):
        plan = fixture_png(color)
        stem = display.LOTS[lot]
        (self.maps / f"{stem}.png").write_bytes(plan)
        write_json(self.maps / f"{stem}.json", {
            "floor_id": FLOORS[lot], "image_sha256": hashlib.sha256(plan).hexdigest(),
            "bays": {resource: {"space": space, "x": x, "y": y}},
        })
        return plan

    def fetch(self, args):
        self.assertEqual(args["method"], "GET")
        target = self.now.date()
        bookings = parking_api.BOOKINGS_PATH.format(start=target, end=target + timedelta(days=1))
        if args["path"] == bookings:
            data = self.bookings_error if self.bookings_error is not None else {"userIsOrganizer": self.rows}
        elif args["path"] == parking_api.ACCESS_PATH:
            data = {"buildings": [{"name": "NEWTON", "id": BUILDING, "timezone": "Europe/Madrid"}],
                    "floors": [{"name": name, "id": code, "buildingId": BUILDING, "type": "PARKING",
                                "subcategoryIds": [SUBCATEGORY]} for name, code in FLOORS.items()],
                    "subcategories": [{"id": SUBCATEGORY, "category": "PARKING"}]}
        else:
            self.fail(f"Unexpected API path {args['path']}")
        return {"status": 200, "json": data}

    def refresh(self):
        client = FakeClient(self)
        with (patch.object(parking_release, "make_bookker_client", return_value=client) as open_client,
              contextlib.redirect_stdout(io.StringIO())):
            result = display.main(["refresh", "--state-dir", str(self.state), "--display-dir", str(self.display)])
        open_client.assert_called_once_with(self.state / "session.json")
        self.assertTrue(client.closed)
        return result

    def request(self, path, method="GET"):
        self.requests.append(path)
        conn = OfflineConnection(f"{method} {path} HTTP/1.0\r\n\r\n".encode())
        display.DisplayHandler(conn, ("127.0.0.1", 50000), SimpleNamespace(display_dir=self.display))
        headers, body = bytes(conn.response).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), headers, body

    def visit(self):
        code, headers, body = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Cache-Control: no-store", headers)
        page = body.decode()
        return page, [self.request(src) for src in re.findall(r'<img src="([^"]+)"', page)]

    def assert_map(self, lot, space, plan, x, y):
        page, images = self.visit()
        self.assertIn(lot, page)
        self.assertIn(f'class="space">{space}</p>', page)
        self.assertIn(f"bay {space} marked", page)
        self.assertIn(f"left:{x}%;top:{y}%", page)
        self.assertIn("Last verified", page)
        self.assertEqual(len(images), 1)
        status, headers, image = images[0]
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: image/png", headers)
        self.assertEqual(image, plan)

    def test_both_lots_and_empty_through_refresh_and_page(self):
        sc_code, tq_code = "PK  PKC/08", "PK  PTQ/08"
        sc = self.install_plan(SC, "sc-08", sc_code, 20, 75, (177, 198, 214))
        tq = self.install_plan(TQ, "tq-08", tq_code, 80, 25, (182, 203, 164))
        keeper = {"outcome": "confirmed", "booking": "keep", "space": sc_code, "floor_name": SC}
        extra = {"outcome": "confirmed", "booking": "ab-released", "space": "PKC/09", "floor_name": SC}
        self.receipt(extra, {"outcome": "unknown", "booking": None, "space": "PKC/10"},
                     keeper, kept=2, released=[0])
        self.receipt({"outcome": "confirmed", "booking": "aa-other"}, days=7)
        self.rows = [self.row("aa-other", TQ, "tq-08", tq_code),
                     self.row("ab-released", SC, "sc-09", "PKC/09"),
                     self.row("keep", SC, "sc-08", sc_code)]
        self.assertEqual(self.refresh(), 0)
        self.assert_map(SC, sc_code, sc, 20, 75)
        sc_url = self.requests[-1]

        # A manual reservation supersedes the cancelled keeper. The released
        # duplicate still in this fixture's readback must stay ignored.
        self.rows = [self.rows[1], self.row("manual", TQ, "tq-08", tq_code),
                     self.row("keep", SC, "sc-08", sc_code, status="CANCELLED")]
        self.assertEqual(self.refresh(), 0)
        self.assert_map(TQ, tq_code, tq, 80, 25)
        tq_url = self.requests[-1]
        self.assertEqual(self.request(sc_url)[0], 404)

        self.now += timedelta(days=1)
        page, images = self.visit()
        self.assertIn("Booking status unavailable", page)
        self.assertEqual(images, [])
        self.assertEqual(self.request(tq_url)[0], 404)
        self.rows = [self.row("upcoming", SC, "sc-08", sc_code, days=6),
                     self.row("cancelled", TQ, "tq-08", tq_code, status="CANCELLED")]
        self.receipt({"outcome": "confirmed", "booking": "cancelled", "floor_name": TQ, "space": tq_code})
        self.assertEqual(self.refresh(), 0)
        self.requests.clear()
        page, images = self.visit()
        self.assertIn("Sunday, 6 December 2026", page)
        self.assertIn("No parking booking today", page)
        self.assertEqual(images, [])
        self.assertEqual(self.requests, ["/"])
        for private_path in ("/today.json", "/session.json", "/2026-12-05.burst-result.json",
                             "/maps/superficie-c.png", "/favicon.ico"):
            self.assertEqual(self.request(private_path)[0], 404)

    def test_single_keeper_missing_map_and_failed_verification(self):
        code = "PTQ/003"
        self.receipt({"outcome": "confirmed", "booking": "z-keeper", "floor_name": TQ, "space": code})
        self.install_plan(TQ, "unrelated-resource", code, 50, 25, (182, 203, 164))
        self.rows = [self.row("a-manual", SC, "sc-08", "PKC/08"),
                     self.row("z-keeper", TQ, "tq-03", code)]
        self.assertEqual(self.refresh(), 0)
        page, images = self.visit()
        self.assertIn(code, page)
        self.assertIn("Map unavailable", page)
        self.assertEqual(images, [])

        code = "PK  PKC/04"
        self.install_plan(SC, "sc-04", code, 50, 25, (177, 198, 214))
        (self.maps / "superficie-c.png").write_bytes(fixture_png((182, 203, 164)))
        self.rows[1] = self.row("z-keeper", SC, "sc-04", code)
        self.assertEqual(self.refresh(), 0)
        page, images = self.visit()
        self.assertIn(SC, page)
        self.assertIn(code, page)
        self.assertNotIn("PTQ/003", page)
        self.assertIn("Map unavailable", page)
        self.assertEqual(images, [])

        self.now += timedelta(hours=3, minutes=10)
        for error in ({"message": "failed"}, {"userIsOrganizer": None}):
            with self.subTest(error=error):
                self.bookings_error = error
                self.assertEqual(self.refresh(), 1)
                page, images = self.visit()
                self.assertIn(code, page)
                self.assertIn("3h 10m ago", page)
                self.assertEqual(images, [])
        self.now += timedelta(days=1)
        self.assertEqual(self.refresh(), 1)
        page, images = self.visit()
        self.assertIn("Booking status unavailable", page)
        self.assertNotIn(code, page)
        self.assertEqual(images, [])


if __name__ == "__main__":
    unittest.main()
