"""Offline cover for the release policy and its generated timer."""

import contextlib
import io
import os
import shutil
import subprocess
import unittest
from datetime import date, datetime, time, timedelta

import parking_release
from parking_schedule import EXAMPLE, MAX_FANOUT, Schedule, ZONE


class FixtureClock:
    def __init__(self, now):
        self.start = now
        self.at = now
        self.sleeps = []

    def now(self):
        return self.at

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.advance(seconds)

    def monotonic(self):
        return (self.at - self.start).total_seconds()

    def advance(self, seconds):
        self.at += timedelta(seconds=seconds)


class ScheduleTests(unittest.TestCase):
    def test_midnight_wake_uses_next_day_and_filters_parking_weekdays(self):
        now = datetime(2026, 11, 22, 23, 59, 30, tzinfo=ZONE)
        occurrence = EXAMPLE.active(now)
        self.assertEqual(occurrence.target, date(2026, 11, 30))
        self.assertEqual(occurrence.release.astimezone(ZONE).isoformat(), "2026-11-23T00:00:30+01:00")
        self.assertIsNone(EXAMPLE.active(now + timedelta(days=1)))
        self.assertIsNone(EXAMPLE.active(occurrence.close))
        self.assertEqual(EXAMPLE.active(occurrence.release + timedelta(seconds=59)), occurrence)
        self.assertEqual(EXAMPLE.calendars(), ["Wed,Sun *-*-* 23:59:30 Europe/Madrid"])

    def test_the_next_occurrence_is_the_one_an_expiry_alert_names(self):
        policy = Schedule(time(7), (1, 3), "NEWTON", "Parking Superficie C")
        monday = datetime(2026, 11, 30, 12, tzinfo=ZONE)
        self.assertEqual(policy.next_occurrence(monday).target, date(2026, 12, 8))
        after = policy.next_occurrence(monday).release + timedelta(seconds=1)
        self.assertEqual(policy.next_occurrence(after).target, date(2026, 12, 10))
        self.assertIsNone(Schedule(None, (), None, None).next_occurrence(monday))

    def test_wall_clock_and_calendar_week_across_dst(self):
        policy = Schedule(time(7), (6,), "NEWTON", "Parking Superficie C", fanout=1)
        spring = policy.occurrence(date(2026, 3, 22))
        autumn = policy.occurrence(date(2026, 10, 18))
        self.assertEqual(spring.target, date(2026, 3, 29))
        self.assertEqual(autumn.target, date(2026, 10, 25))
        self.assertEqual(policy.occurrence(spring.target).release - spring.release, timedelta(days=7, hours=-1))
        self.assertEqual(policy.occurrence(autumn.target).release - autumn.release, timedelta(days=7, hours=1))

        repeated = Schedule(time(2, 15), (6,), "NEWTON", "Parking Superficie C", fanout=1)
        self.assertIsNone(repeated.occurrence(spring.target))
        self.assertEqual(repeated.occurrence(autumn.target).release.hour, 0)

        crossing = Schedule(time(3), (6,), "NEWTON", "Parking Superficie C", fanout=1)
        self.assertEqual(crossing.occurrence(spring.target).wake.isoformat(), "2026-03-29T00:59:00+00:00")
        self.assertEqual(crossing.occurrence(autumn.target).wake.isoformat(), "2026-10-25T01:59:00+00:00")
        self.assertIn("Sun *-03~01..07 00:59:00 UTC", crossing.calendars())
        self.assertIn("Sun *-10~01..07 01:59:00 UTC", crossing.calendars())

        # Every request leaves one warmed page, so the fan-out never moves the wake.
        for fanout in (1, MAX_FANOUT):
            policy = Schedule(time(3), (6,), "NEWTON", "Parking Superficie C", fanout=fanout)
            self.assertEqual(policy.occurrence(spring.target).wake.isoformat(), "2026-03-29T00:59:00+00:00")
        for invalid in (0, MAX_FANOUT + 1):
            with self.assertRaises(ValueError):
                Schedule(time(7), (6,), "NEWTON", "Parking Superficie C", fanout=invalid)
        with self.assertRaises(ValueError):
            Schedule(time(7), (6,), "NEWTON", "Parking Superficie C",
                     fallback_floors=("Parking Superficie C",))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is unavailable")
    def test_example_timer_next_wake(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(parking_release.main(["timer", "--example"]), 0)
        timer = stdout.getvalue()
        calendar = next(line.partition("=")[2] for line in timer.splitlines() if line.startswith("OnCalendar="))
        result = subprocess.run(["systemd-analyze", "calendar", "--base-time=2026-11-22 22:00:00 UTC", calendar],
                                check=True, capture_output=True, text=True, env={**os.environ, "TZ": "UTC"})
        self.assertIn("Sun 2026-11-22 22:59:30 UTC", result.stdout)
        self.assertIn("AccuracySec=1us\nRandomizedDelaySec=0\nPersistent=false", timer)
