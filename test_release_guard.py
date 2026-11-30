"""Exercise the production hooks with a disposable keepalive process."""

import contextlib
import io
import json
import os
import selectors
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import parking_release
import parking_session
from bookker_common import write_json


UNIT = Path(__file__).with_name("deploy") / "bookker-parking.service"
KEEPALIVE = """
import asyncio
import sys
from pathlib import Path
import parking_session

class FirstAttempt:
    async def visit(self, *_):
        if sys.argv[2] == "retry":
            raise TimeoutError
        print("visit", flush=True)
        await asyncio.Event().wait()

    async def backoff(self, _):
        print("retry", flush=True)
        await asyncio.Event().wait()

worker = FirstAttempt()
parking_session.validate_session = worker.visit
parking_session.asyncio.sleep = worker.backoff
parking_session.release_has_priority = lambda **_: False
raise SystemExit(parking_session.main(["--state-dir", sys.argv[1], "--no-alert"]))
"""


class ReleaseGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        self.runtime = self.state / "bookker-release"
        self.session = self.state / "session.json"
        write_json(self.session, {"cookies": [], "origins": []})
        self.unit = dict(line.split("=", 1) for line in UNIT.read_text().splitlines() if "=" in line)
        self.assertEqual(self.unit["User"], "marcos")
        self.assertEqual(self.unit["RuntimeDirectory"], self.runtime.name)
        self.enterContext(patch.object(parking_release, "RELEASE_RUNTIME", self.runtime))
        self.enterContext(patch.object(parking_session, "RELEASE_RUNTIME", self.runtime))

    def invoke_hook(self, name):
        executable, mode, script, *args = shlex.split(self.unit[name])
        self.assertTrue(executable.startswith("-") if name != "ExecStart" else executable.startswith("/"))
        self.assertEqual((mode, script), ("-B", "parking_release.py"))
        if name == "ExecStart":
            args.extend(["--state-dir", str(self.state), "--dry-run"])
        return parking_release.main(args)

    def start_keepalive(self, stage):
        worker = subprocess.Popen(
            [sys.executable, "-B", "-c", KEEPALIVE, str(self.state), stage],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def clean_up():
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=5)

        self.addCleanup(clean_up)
        with selectors.DefaultSelector() as selector:
            selector.register(worker.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout=5), "fake keepalive did not reach its visit or retry")
            self.assertEqual(worker.stdout.readline().strip(), stage)
        return worker

    def assert_user_context(self, command, options):
        self.assertEqual(command[:2], ["/usr/bin/systemctl", "--user"])
        runtime = f"/run/user/{os.getuid()}"
        self.assertEqual(options["env"]["XDG_RUNTIME_DIR"], runtime)
        self.assertEqual(options["env"]["DBUS_SESSION_BUS_ADDRESS"], f"unix:path={runtime}/bus")

    def check_worker_exit(self, stage, worker_result):
        worker = self.start_keepalive(stage)
        self.runtime.mkdir()
        commands = []
        stdout = io.StringIO()
        release = parking_release.PRODUCTION.occurrence(date(2026, 12, 1))
        runtime_start = time.monotonic()

        def user_systemctl(command, **options):
            self.assert_user_context(command, options)
            operation, *units = command[2:]
            commands.append(operation)
            if operation == "show":
                self.assertEqual(units, ["-p", "ActiveState", "--value", "bookker-keepalive.timer"])
                return subprocess.CompletedProcess(command, 0, stdout="active\n")
            if operation == "stop":
                self.assertEqual(units, ["bookker-keepalive.timer", "bookker-keepalive.service"])
                worker.terminate()
                worker.wait(timeout=2)
            elif operation == "start":
                self.assertEqual(units, ["bookker-keepalive.timer"])
            else:
                self.fail(f"unexpected systemctl command {operation}")
            return subprocess.CompletedProcess(command, 0, stdout="")

        def warm_up(*_args, **_kwargs):
            self.assertIsNotNone(worker.poll())
            self.assertLess(time.monotonic() - runtime_start, 5)
            for lock in (self.state / "keepalive.lock", self.session.with_suffix(".lock")):
                with parking_session.session_lock(lock, nonblocking=True) as acquired:
                    self.assertFalse(acquired)
            self.assertEqual(parking_session.main(["--state-dir", str(self.state), "--no-alert"]), 0)
            self.assertEqual(json.loads(stdout.getvalue().splitlines()[-1])["outcome"], "already_running")
            return worker_result, "Synthetic booking outcome.", {}

        def now():
            return release.wake + timedelta(seconds=time.monotonic() - runtime_start)

        with (patch.object(parking_release.subprocess, "run", side_effect=user_systemctl),
              patch.object(parking_release.WallClock, "now", side_effect=now),
              patch.object(parking_release, "direct_release", side_effect=warm_up) as direct,
              patch.object(parking_session, "validate_session") as visit,
              contextlib.redirect_stdout(stdout)):
            self.assertEqual(self.invoke_hook("ExecStartPre"), 0)
            self.assertEqual(parking_session.main(["--state-dir", str(self.state), "--no-alert"]), 0)
            self.assertEqual(json.loads(stdout.getvalue().splitlines()[-1])["outcome"], "release_in_progress")
            try:
                self.assertEqual(self.invoke_hook("ExecStart"), int(worker_result == "error"))
                exit_record = json.loads(stdout.getvalue().splitlines()[-1])
                self.assertEqual((exit_record["outcome"], exit_record["reason"]),
                                 (worker_result, "Synthetic booking outcome."))
            finally:
                self.assertEqual(self.invoke_hook("ExecStopPost"), 0)
            direct.assert_called_once()
            visit.assert_not_called()
        self.assertEqual(commands, ["show", "stop", "start"])
        self.assertEqual(json.loads(self.session.read_text()), {"cookies": [], "origins": []})
        for lock in (self.state / "keepalive.lock", self.session.with_suffix(".lock")):
            with parking_session.session_lock(lock, nonblocking=True) as acquired:
                self.assertTrue(acquired)

    def test_running_visit_is_stopped_and_timer_is_restored_after_success(self):
        self.check_worker_exit("visit", "confirmed")

    def test_waiting_retry_is_stopped_and_timer_is_restored_after_failure(self):
        self.check_worker_exit("retry", "error")

    def test_inactive_timer_is_left_inactive(self):
        self.runtime.mkdir()
        with (patch.object(parking_release.subprocess, "run") as systemctl,
              contextlib.redirect_stdout(io.StringIO())):
            systemctl.return_value.stdout = "inactive\n"
            self.assertEqual(self.invoke_hook("ExecStartPre"), 0)
            self.assertEqual(self.invoke_hook("ExecStopPost"), 0)
        self.assertEqual([call.args[0][2] for call in systemctl.call_args_list], ["show", "stop"])

    def test_bus_failure_is_diagnosed_and_release_does_not_start_a_competing_browser(self):
        self.runtime.mkdir()
        release = datetime(2026, 12, 1, 5, 59, tzinfo=timezone.utc)
        stdout = io.StringIO()
        with (patch.object(parking_release.subprocess, "run", side_effect=subprocess.TimeoutExpired("show", 1)),
              patch.object(parking_release.WallClock, "now", return_value=release),
              patch.object(parking_release, "GUARD_WAIT", timedelta(seconds=0.3)),
              patch.object(parking_release, "direct_release") as direct,
              parking_session.session_lock(self.state / "keepalive.lock"),
              contextlib.redirect_stdout(stdout)):
            self.assertEqual(self.invoke_hook("ExecStartPre"), 1)
            started = time.monotonic()
            self.assertEqual(self.invoke_hook("ExecStart"), 1)
            self.assertGreaterEqual(time.monotonic() - started, 0.3)
        direct.assert_not_called()
        guard, _, exit_record = map(json.loads, stdout.getvalue().splitlines())
        self.assertEqual((guard["operation"], guard["outcome"]), ("inspect_timer", "failed"))
        self.assertIn("keepalive.lock", exit_record["reason"])

    def run_with_held_lock(self, lock_name, *, hold, now):
        """Hold one guard lock from another process for `hold` seconds while the worker starts."""
        self.runtime.mkdir()
        holder = subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import sys, time, parking_session\n"
             "with parking_session.session_lock(sys.argv[1]):\n"
             "    print('held', flush=True)\n"
             "    time.sleep(float(sys.argv[2]))\n",
             str(self.state / lock_name), str(hold)],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(holder.communicate, timeout=5)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        stdout = io.StringIO()
        with (patch.object(parking_release.WallClock, "now", return_value=now),
              patch.object(parking_release, "GUARD_WAIT", timedelta(seconds=2)),
              patch.object(parking_release, "direct_release",
                           return_value=("confirmed", "Synthetic booking outcome.", {})) as direct,
              contextlib.redirect_stdout(stdout)):
            code = self.invoke_hook("ExecStart")
        exit_record = json.loads(stdout.getvalue().splitlines()[-1])
        return code, exit_record, direct

    def test_briefly_held_guard_locks_are_awaited(self):
        release = parking_release.PRODUCTION.occurrence(date(2026, 12, 1))
        for lock_name in ("keepalive.lock", "session.lock"):
            with self.subTest(lock_name):
                if self.runtime.exists():
                    self.runtime.rmdir()
                code, exit_record, direct = self.run_with_held_lock(lock_name, hold=0.4, now=release.wake)
                self.assertEqual((code, exit_record["outcome"]), (0, "confirmed"))
                direct.assert_called_once()

    def test_guard_wait_keeps_the_warm_up_margin(self):
        release = parking_release.PRODUCTION.occurrence(date(2026, 12, 1))
        # Past the margin the worker must not wait at all for a held lock.
        late = release.release - parking_release.GUARD_MARGIN + timedelta(seconds=1)
        started = time.monotonic()
        code, exit_record, direct = self.run_with_held_lock("keepalive.lock", hold=3, now=late)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual((code, exit_record["outcome"]), (1, "error"))
        self.assertIn("keepalive.lock", exit_record["reason"])
        direct.assert_not_called()
