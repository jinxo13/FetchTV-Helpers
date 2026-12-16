"""Tests for fetchtv_scheduler.py (the long-running Docker process) and the Docker files.

Most tests drive Scheduler with tiny stub commands and sub-second intervals. The end-to-end tests
start the real scheduler as a process against the fake box and send it real signals (POSIX only).
"""

import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import fetchtv_scheduler as sched
from tests.fake_fetch_server import FakeFetchServer, FakeItem

ROOT = Path(__file__).resolve().parent.parent
POSIX_ONLY = unittest.skipIf(os.name == "nt", "needs POSIX signals")

STUB = textwrap.dedent('''
    import signal, sys, time
    log, mode = sys.argv[1], sys.argv[2]
    def note(text):
        with open(log, "a") as f:
            f.write(f"{text} {time.time()}\\n")
    note("start")
    if mode == "ok":
        pass
    elif mode == "fail":
        note("end"); sys.exit(1)
    elif mode == "usage":
        note("end"); sys.exit(2)
    elif mode.startswith("sleep:"):
        time.sleep(float(mode[6:]))
    elif mode == "polite":      # stops when asked, like fetchtv_upnp.py
        signal.signal(signal.SIGTERM, lambda *a: (note("terminated"), sys.exit(130)))
        time.sleep(60)
    elif mode == "stubborn":    # ignores SIGTERM
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(60)
    note("end")
''')


def wait_for(condition, timeout=10.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return False


class SchedulerCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stub = self.dir / "stub.py"
        self.stub.write_text(STUB)
        self.log = self.dir / "stub.log"
        self.status = self.dir / "status.json"
        self.enterContext(redirect_stdout(io.StringIO()))  # the scheduler logs to stdout

    def events(self, name):
        if not self.log.exists():
            return []
        return [float(l.split()[1]) for l in self.log.read_text().splitlines() if l.split()[0] == name]

    def start(self, mode, interval, run_on_start=True):
        scheduler = sched.Scheduler([sys.executable, str(self.stub), str(self.log), mode], interval, run_on_start, self.status)
        result = {}
        thread = threading.Thread(target=lambda: result.update(code=scheduler.run_forever()), daemon=True)
        thread.start()
        self.addCleanup(lambda: (scheduler.request_stop(), thread.join(15)))
        return scheduler, thread, result

    def stop(self, scheduler, thread, result, timeout=10):
        scheduler.request_stop()
        thread.join(timeout)
        self.assertFalse(thread.is_alive(), "scheduler did not stop")
        return result["code"]


class TestScheduling(SchedulerCase):
    def test_runs_at_once_and_then_every_interval(self):
        scheduler, thread, result = self.start("ok", 0.5)
        self.assertTrue(wait_for(lambda: len(self.events("start")) >= 3, 10))
        self.assertEqual(self.stop(scheduler, thread, result), 0)
        starts = self.events("start")
        for earlier, later in zip(starts, starts[1:]):
            self.assertGreaterEqual(later - earlier, 0.45)  # measured start to start
            self.assertLess(later - earlier, 1.5)

    def test_the_interval_is_measured_from_the_start_of_a_run(self):
        scheduler, thread, result = self.start("sleep:0.4", 0.9)  # 0.4 s run, so a start-to-start gap is 0.9, not 1.3
        self.assertTrue(wait_for(lambda: len(self.events("start")) >= 3, 15))
        self.stop(scheduler, thread, result)
        starts = self.events("start")
        for earlier, later in zip(starts, starts[1:]):
            self.assertAlmostEqual(later - earlier, 0.9, delta=0.2)

    def test_waits_one_interval_before_the_first_run_when_asked(self):
        scheduler, thread, result = self.start("ok", 0.8, run_on_start=False)
        time.sleep(0.4)
        self.assertEqual(self.events("start"), [])
        self.assertTrue(wait_for(lambda: self.events("start"), 5))
        self.stop(scheduler, thread, result)

    def test_a_failed_run_is_retried_at_the_next_interval(self):
        scheduler, thread, result = self.start("fail", 0.3)
        self.assertTrue(wait_for(lambda: len(self.events("start")) >= 3, 10))
        self.assertEqual(self.stop(scheduler, thread, result), 0)

    def test_invalid_arguments_stop_the_scheduler_with_2(self):
        scheduler, thread, result = self.start("usage", 0.3)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["code"], 2)
        self.assertEqual(len(self.events("start")), 1)

    def test_runs_never_overlap_and_a_slow_run_delays_the_next(self):
        scheduler, thread, result = self.start("sleep:0.8", 0.2)  # run takes longer than the interval
        self.assertTrue(wait_for(lambda: len(self.events("end")) >= 2, 15))
        self.stop(scheduler, thread, result)
        starts, ends = self.events("start"), self.events("end")
        for i in range(1, len(ends)):
            self.assertGreaterEqual(starts[i], ends[i - 1])

    def test_stop_while_waiting_is_prompt_and_runs_nothing(self):
        scheduler, thread, result = self.start("ok", 3600, run_on_start=False)
        time.sleep(0.2)
        started = time.monotonic()
        self.assertEqual(self.stop(scheduler, thread, result, timeout=3), 0)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.events("start"), [])

    @POSIX_ONLY
    def test_stop_during_a_run_asks_the_run_to_stop(self):
        scheduler, thread, result = self.start("polite", 3600)
        self.assertTrue(wait_for(lambda: self.events("start"), 5))
        time.sleep(0.2)
        started = time.monotonic()
        self.assertEqual(self.stop(scheduler, thread, result, timeout=8), 0)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(self.events("terminated"), "the run was not sent SIGTERM")
        self.assertEqual(len(self.events("start")), 1)  # and nothing was started afterwards

    @POSIX_ONLY
    def test_a_run_that_ignores_the_stop_request_is_killed_after_the_grace_period(self):
        with patch.object(sched, "STOP_GRACE_SECONDS", 0.8):
            scheduler, thread, result = self.start("stubborn", 3600)
            self.assertTrue(wait_for(lambda: self.events("start"), 5))
            time.sleep(0.2)
            started = time.monotonic()
            self.assertEqual(self.stop(scheduler, thread, result, timeout=10), 0)
        self.assertLess(time.monotonic() - started, 6)

    def test_a_command_that_cannot_start_counts_as_a_failed_run(self):
        scheduler = sched.Scheduler(["/no/such/program", "x"], 3600, True, self.status)
        self.assertEqual(scheduler.run_once(), 1)

    def test_status_file_follows_the_run(self):
        scheduler, thread, result = self.start("sleep:1.2", 3600)
        read = lambda: json.loads(self.status.read_text()) if self.status.exists() else {}
        self.assertTrue(wait_for(lambda: read().get("state") == "running", 5))
        self.assertTrue(wait_for(lambda: read().get("state") == "idle" and read().get("last_exit") == 0, 10))
        self.stop(scheduler, thread, result)


class TestHealth(unittest.TestCase):
    NOW = 1_000_000.0
    INTERVAL = 3600

    def check(self, **status):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "status.json"
            path.write_text(json.dumps(status))
            return sched.check_health(path, self.INTERVAL, now=self.NOW)

    def test_missing_or_corrupt_status_file_is_unhealthy(self):
        self.assertFalse(sched.check_health(Path("/no/such/file"), 60)[0])
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "s").write_text("{not json")
            self.assertFalse(sched.check_health(Path(d) / "s", 60)[0])

    def test_a_run_in_progress_is_healthy_however_long_it_takes(self):
        self.assertTrue(self.check(state="running", last_exit=None, last_finished=self.NOW - 10 * 3600)[0])

    def test_idle_after_a_recent_success_is_healthy(self):
        self.assertEqual(self.check(state="idle", last_exit=0, last_finished=self.NOW - 600), (True, "ok"))

    def test_waiting_for_the_first_run_is_healthy(self):
        self.assertTrue(self.check(state="idle", last_exit=None, last_finished=self.NOW - 60)[0])

    def test_a_failed_last_run_is_unhealthy_and_says_why(self):
        healthy, reason = self.check(state="idle", last_exit=1, last_finished=self.NOW - 60)
        self.assertFalse(healthy)
        self.assertIn("exit code 1", reason)

    def test_nothing_has_run_for_too_long_is_unhealthy(self):
        limit = self.INTERVAL + sched.HEALTH_SLACK_SECONDS
        self.assertTrue(self.check(state="idle", last_exit=0, last_finished=self.NOW - limit)[0])
        self.assertFalse(self.check(state="idle", last_exit=0, last_finished=self.NOW - limit - 1)[0])


class TestConfiguration(unittest.TestCase):
    def parse(self, argv, **env):
        return sched.parse_args(argv, environ=env)

    def test_defaults_are_every_hour_starting_immediately(self):
        _, interval, run_on_start, cli_args = self.parse(["--recordings"])
        self.assertEqual((interval, run_on_start, cli_args), (3600, True, ["--recordings"]))

    def test_interval_from_the_environment_or_the_flag(self):
        self.assertEqual(self.parse([], FETCH_INTERVAL_MINUTES="15")[1], 900)
        self.assertEqual(self.parse([], FETCH_INTERVAL_MINUTES="0.5")[1], 30)
        self.assertEqual(self.parse(["--interval-minutes", "5"], FETCH_INTERVAL_MINUTES="15")[1], 300)

    def test_blank_environment_value_means_the_default(self):
        self.assertEqual(self.parse([], FETCH_INTERVAL_MINUTES="")[1], 3600)

    def test_invalid_intervals_are_rejected(self):
        for bad in ("0", "-5", "abc", "nan", "inf"):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.parse([], FETCH_INTERVAL_MINUTES=bad)

    def test_run_on_start_switches(self):
        self.assertFalse(self.parse(["--no-run-on-start"])[2])
        for word in ("false", "FALSE", "0", "no", "off", " False "):
            self.assertFalse(self.parse([], FETCH_RUN_ON_START=word)[2], word)
        for word in ("true", "1", "yes", ""):
            self.assertTrue(self.parse([], FETCH_RUN_ON_START=word)[2], word)

    def test_everything_else_goes_to_the_cli_unchanged(self):
        argv = ["--recordings", "--ip", "192.168.1.10", "--port", "49152", "--exclude", "News,Sport", "--new", "--save", "/recordings"]
        self.assertEqual(self.parse(["--interval-minutes", "30", *argv])[3], argv)

    def test_scheduler_options_are_not_abbreviated(self):
        # `--no` must not be taken for --no-run-on-start; it is the CLI's business
        self.assertEqual(self.parse(["--no"])[3], ["--no"])

    def test_main_reports_a_bad_interval_with_exit_2(self):
        err = io.StringIO()
        with redirect_stderr(err), patch.dict(os.environ, {"FETCH_INTERVAL_MINUTES": "soon"}):
            self.assertEqual(sched.main(["--recordings"]), 2)
        self.assertIn("minutes", err.getvalue())

    def test_main_healthcheck_exit_codes(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"FETCH_STATUS_FILE": f"{d}/s.json"}), redirect_stdout(io.StringIO()):
            self.assertEqual(sched.main(["--healthcheck"]), 1)
            sched.write_status(f"{d}/s.json", state="idle", last_exit=0, last_finished=time.time(), interval_seconds=3600)
            self.assertEqual(sched.main(["--healthcheck"]), 0)


@POSIX_ONLY
class TestRealSchedulerProcess(unittest.TestCase):
    """The real scheduler process, running the real CLI against the fake box."""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.dir / "recordings"
        self.out = (self.dir / "out.log").open("w+")
        self.addCleanup(self.out.close)

    def spawn(self, box, *extra, interval="0.03", **env):
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "fetchtv_scheduler.py"), "--recordings", "--ip", "127.0.0.1",
             "--port", str(box.port), "--save", str(self.root), *extra],
            cwd=ROOT, stdout=self.out, stderr=subprocess.STDOUT,
            env={**os.environ, "FETCH_INTERVAL_MINUTES": interval, "FETCH_STATUS_FILE": str(self.dir / "status.json"), **env})
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def output(self):
        self.out.flush()
        return Path(self.out.name).read_text(errors="replace")

    def test_new_recordings_are_picked_up_on_a_later_run_and_sigterm_stops_it(self):
        library = {"Show": [FakeItem(1, "First")]}
        with FakeFetchServer(library) as box:
            process = self.spawn(box)  # 0.03 minutes = 1.8 s between runs
            first = self.root / "Show" / "First.mpeg"
            self.assertTrue(wait_for(first.exists, 15), self.output())
            library["Show"].append(FakeItem(2, "Second"))  # appears on the box between two runs
            second = self.root / "Show" / "Second.mpeg"
            self.assertTrue(wait_for(second.exists, 20), self.output())
            self.assertEqual(second.read_bytes(), library["Show"][1].body())
            self.assertEqual(sorted(cli_history(self.root)), ["1", "2"])

            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(15), 0)
        text = self.output()
        self.assertGreaterEqual(text.count("run started"), 2)
        self.assertIn("stopped", text)
        self.assertNotIn("Traceback", text)

    def test_sigterm_in_the_middle_of_a_download_keeps_the_partial_file_and_marker(self):
        library = {"Show": [FakeItem(1, "Ep", packets=3000, behaviour="slow")]}
        with FakeFetchServer(library) as box:
            process = self.spawn(box, interval="60")
            lock = self.root / "Show" / "Ep.mpeg.lock"
            self.assertTrue(wait_for(lambda: lock.exists() and lock.stat().st_size > 50_000, 15), self.output())
            started = time.monotonic()
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(20), 0)
            self.assertLess(time.monotonic() - started, 15)
        names = sorted(p.name for p in (self.root / "Show").iterdir())
        self.assertEqual(names, ["Ep.mpeg", "Ep.mpeg.err"])
        self.assertLess((self.root / "Show" / "Ep.mpeg").stat().st_size, 3000 * 188)
        self.assertIn("stop requested", self.output())

    def test_invalid_cli_arguments_make_the_scheduler_exit_2(self):
        with FakeFetchServer({"Show": []}) as box:
            process = self.spawn(box, "--bogus-option")
            self.assertEqual(process.wait(20), 2, self.output())
        self.assertIn("not retrying", self.output())

    def test_health_follows_a_real_run(self):
        library = {"Show": [FakeItem(1, "First")]}
        status = self.dir / "status.json"
        with FakeFetchServer(library) as box:
            process = self.spawn(box, interval="30")
            self.assertTrue(wait_for(lambda: status.exists() and json.loads(status.read_text()).get("last_exit") == 0, 15), self.output())
            check = subprocess.run([sys.executable, str(ROOT / "fetchtv_scheduler.py"), "--healthcheck"], capture_output=True,
                                   text=True, env={**os.environ, "FETCH_INTERVAL_MINUTES": "30", "FETCH_STATUS_FILE": str(status)})
            process.send_signal(signal.SIGTERM)
            process.wait(15)
        self.assertEqual((check.returncode, check.stdout.strip()), (0, "ok"))


def cli_history(root):
    return json.loads((root / "fetchtv_save_list.json").read_text())["files"]


class TestDeploymentFiles(unittest.TestCase):
    def test_every_file_the_dockerfile_copies_is_allowed_by_dockerignore(self):
        allowed = {l[1:] for l in (ROOT / ".dockerignore").read_text().split() if l.startswith("!")}
        copied = []
        for line in (ROOT / "Dockerfile").read_text().splitlines():
            if line.startswith("COPY "):
                copied += line.split()[1:-1]
        self.assertIn("fetchtv_scheduler.py", copied)
        self.assertEqual([c for c in copied if c not in allowed], [])

    def test_compose_runs_the_scheduler_forever_and_keeps_a_one_off_service(self):
        yaml = self.import_yaml()
        compose = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())
        fetch, once = compose["services"]["fetch"], compose["services"]["fetch-once"]
        self.assertEqual(fetch["restart"], "unless-stopped")
        self.assertTrue(fetch["entrypoint"][-1].endswith("fetchtv_scheduler.py"))
        self.assertRegex(fetch["environment"]["FETCH_INTERVAL_MINUTES"], r":-60\}")  # default: every hour
        self.assertIn("--healthcheck", fetch["healthcheck"]["test"])
        self.assertGreater(int(re.match(r"\d+", fetch["stop_grace_period"]).group()), sched.STOP_GRACE_SECONDS)
        self.assertEqual(once["profiles"], ["manual"])
        self.assertNotIn("restart", once)
        self.assertNotIn("entrypoint", once)  # the image's own entrypoint: one run of the CLI
        self.assertEqual(once["command"], fetch["command"])
        self.assertEqual((once["image"], once["volumes"], once["user"]), (fetch["image"], fetch["volumes"], fetch["user"]))
        self.assertIn("/recordings", fetch["command"])

    @staticmethod
    def import_yaml():
        if importlib.util.find_spec("yaml") is None:
            raise unittest.SkipTest("PyYAML is not installed")
        import yaml
        return yaml


if __name__ == "__main__":
    unittest.main()
