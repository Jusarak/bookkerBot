"""Offline cover for the release policy and its generated timer."""

import contextlib
import io
import os
import re
import shutil
import subprocess
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import parking_release
from parking_schedule import EXAMPLE, MAX_FANOUT, PREFLIGHT_OFFSETS, PRODUCTION, Schedule, ZONE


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


@unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is unavailable")
class PreflightTimerTests(unittest.TestCase):
    def timer(self, policy):
        stdout = io.StringIO()
        with patch.object(parking_release, "PRODUCTION", policy), contextlib.redirect_stdout(stdout):
            self.assertEqual(parking_release.main(["timer", "--preflight"]), 0)
        return stdout.getvalue()

    def next_fires(self, timer, start, end):
        calendars = [line.partition("=")[2] for line in timer.splitlines() if line.startswith("OnCalendar=")]
        result = subprocess.run(
            ["systemd-analyze", "calendar", f"--base-time={start:%Y-%m-%d %H:%M:%S} UTC", "--iterations=8",
             *calendars],
            check=True, capture_output=True, text=True, env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
        stamps = re.findall(r"(?:Next elapse:|Iteration #\d+:)\s+\w{3} ([-:\d ]+) UTC", result.stdout)
        self.assertTrue(stamps, result.stdout)
        fires = {datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc) for stamp in stamps}
        return sorted(fire for fire in fires if fire < end)

    def test_installed_timer_checks_daily_and_before_each_release(self):
        timer = self.timer(PRODUCTION)
        deployed = Path(__file__).with_name("deploy") / "user" / "bookker-keepalive.timer"
        self.assertEqual(timer, deployed.read_text())
        self.assertIn("Persistent=false\nDeferReactivation=yes\n", timer)
        start = datetime(2026, 11, 30, tzinfo=timezone.utc)
        fires = self.next_fires(timer, start, start + timedelta(days=7))
        self.assertEqual([fire.astimezone(ZONE).strftime("%a %H:%M") for fire in fires],
                         ["Mon 12:00", "Mon 19:00", "Tue 06:00", "Tue 12:00", "Tue 19:00", "Wed 06:00",
                          "Wed 12:00", "Wed 19:00", "Thu 06:00", "Thu 12:00", "Fri 12:00", "Sat 12:00",
                          "Sun 12:00"])
        # No day goes unchecked, so a lapsed sign-in surfaces within a day.
        self.assertLessEqual(max(b - a for a, b in zip(fires, fires[1:])), timedelta(days=1))

    def test_changed_monday_policy_uses_previous_week_and_coalesces_maintenance(self):
        policy = replace(PRODUCTION, release_time=time(0), parking_weekdays=(0,))
        timer = self.timer(policy)
        occurrence = policy.occurrence(date(2026, 12, 7))
        first, second = sorted(occurrence.release - offset for offset in PREFLIGHT_OFFSETS)
        self.assertEqual(timer.count("OnCalendar="), 2)
        fires = self.next_fires(timer, first - timedelta(hours=2), occurrence.release)
        self.assertEqual(fires, [first, second])
        self.assertIn("OnCalendar=*-*-* 12:00:00 Europe/Madrid", timer)
        self.assertEqual([fire.astimezone(ZONE).strftime("%a %H:%M") for fire in fires],
                         ["Sun 12:00", "Sun 23:00"])

    def test_dst_transition_fires_use_elapsed_time_and_skip_nonexistent_releases(self):
        for day in (date(2026, 3, 29), date(2026, 10, 25), date(2027, 3, 28), date(2027, 10, 31)):
            for release_time in (time(2, 15), time(3, 30), time(7)):
                with self.subTest(day=day, release_time=release_time):
                    policy = replace(PRODUCTION, release_time=release_time, parking_weekdays=(6,))
                    start = datetime.combine(day - timedelta(days=1), time(9), timezone.utc)
                    end = start + timedelta(days=2)
                    expected = {datetime.combine(start.date() + timedelta(days=offset), time(12), ZONE)
                                .astimezone(timezone.utc) for offset in range(3)}
                    expected = {noon for noon in expected if start <= noon < end}
                    occurrence = policy.occurrence(day)
                    if occurrence:
                        expected.update(occurrence.release - offset for offset in PREFLIGHT_OFFSETS)
                    self.assertEqual(self.next_fires(self.timer(policy), start, end), sorted(expected))

    def test_disabled_release_still_fires_daily_at_madrid_noon(self):
        policy = replace(PRODUCTION, building=None)
        start = datetime(2026, 3, 27, tzinfo=timezone.utc)
        # Noon is 11:00 UTC before Madrid's 03-29 change and 10:00 UTC from that day on.
        self.assertEqual(self.next_fires(self.timer(policy), start, start + timedelta(days=4)),
                         [datetime(2026, 3, 27, 11, tzinfo=timezone.utc), datetime(2026, 3, 28, 11, tzinfo=timezone.utc),
                          datetime(2026, 3, 29, 10, tzinfo=timezone.utc), datetime(2026, 3, 30, 10, tzinfo=timezone.utc)])
