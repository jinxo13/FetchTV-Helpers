#!/usr/bin/env python3
"""Run fetchtv_upnp.py repeatedly, forever. This is the long-running process of the Docker image.

    fetchtv_scheduler.py [scheduler options] <fetchtv_upnp.py arguments>

    FETCH_INTERVAL_MINUTES=60  minutes between the starts of two runs (default 60; may be fractional)
    FETCH_RUN_ON_START=true    run immediately at start-up instead of waiting one interval

Everything that is not a scheduler option is passed to fetchtv_upnp.py unchanged, for example

    fetchtv_scheduler.py --interval-minutes 30 --recordings --ip 192.168.1.10 --save /recordings

Runs never overlap: if a run takes longer than the interval, the next one starts when it ends.
A failed run (the box is switched off, say) is logged and tried again at the next interval; only
invalid arguments (exit code 2) stop the scheduler, because retrying cannot fix them.
SIGTERM / SIGINT (docker stop) are passed to a running download so it stops cleanly and leaves its
.err marker, then the scheduler exits.

--healthcheck exits 0 if the scheduler is healthy and 1 otherwise (see check_health).
"""

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLI = HERE / "fetchtv_upnp.py"
DEFAULT_INTERVAL_MINUTES = 60.0
STOP_GRACE_SECONDS = 25  # how long a running download gets to stop after SIGTERM (docker stop waits 30s)
HEALTH_SLACK_SECONDS = 300
DEFAULT_STATUS_FILE = Path(tempfile.gettempdir()) / "fetchtv-scheduler.json"
FALSE_WORDS = {"0", "false", "no", "off"}


def log(message):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [scheduler] {message}", flush=True)


def describe(seconds):
    return f"{seconds:.0f} seconds" if seconds < 120 else f"{seconds / 60:.0f} minutes"


def parse_interval_minutes(text):
    try:
        minutes = float(text)
    except (TypeError, ValueError):
        raise ValueError(f"interval must be a number of minutes, got {text!r}") from None
    if not math.isfinite(minutes) or minutes <= 0:
        raise ValueError(f"interval must be greater than 0 minutes, got {text!r}")
    return minutes


def write_status(path, **fields):
    """Atomically record what the scheduler is doing, for --healthcheck."""
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps({**fields, "updated": time.time()}), encoding="utf-8")
    os.replace(temporary, path)


def check_health(status_file, interval_seconds, now=None):
    """Return (healthy, reason).

    Healthy while a run is in progress (it can legitimately take hours), or while idle after a
    successful run no longer than one interval ago. Unhealthy if the last run failed, or if
    nothing has run for longer than the interval plus a little slack.
    """
    now = time.time() if now is None else now
    try:
        status = json.loads(Path(status_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "no status file: the scheduler has not started"
    if status.get("state") == "running":
        return True, "a run is in progress"
    if status.get("last_exit") not in (0, None):
        return False, f"the last run failed with exit code {status['last_exit']}"
    idle_for = now - status.get("last_finished", now)
    if idle_for > interval_seconds + HEALTH_SLACK_SECONDS:
        return False, f"no run has finished for {idle_for / 60:.0f} minutes (interval {interval_seconds / 60:g})"
    return True, "ok"


class Scheduler:
    def __init__(self, command, interval_seconds, run_on_start=True, status_file=DEFAULT_STATUS_FILE):
        self.command = command
        self.interval = interval_seconds
        self.run_on_start = run_on_start
        self.status_file = status_file
        self.stop = threading.Event()
        self._child = None
        self._kill_at = None
        self._last_exit = None
        self._last_finished = time.time()

    # -- stopping ----------------------------------------------------------------------------
    def request_stop(self, signum=None, frame=None):
        """Signal handler: stop after the current run, which is asked to stop right away."""
        if not self.stop.is_set():
            log("stop requested")
        self.stop.set()
        self._kill_at = time.monotonic() + STOP_GRACE_SECONDS
        child = self._child
        if child is not None and child.poll() is None:
            child.send_signal(signal.SIGTERM)

    # -- one run -----------------------------------------------------------------------------
    def _status(self, state):
        write_status(self.status_file, state=state, last_exit=self._last_exit,
                     last_finished=self._last_finished, interval_seconds=self.interval)

    def run_once(self):
        log(f"run started: {' '.join(self.command[2:])}")
        self._status("running")
        started = time.monotonic()
        try:
            self._child = subprocess.Popen(self.command)
            if self.stop.is_set():  # the stop signal arrived just before the process existed
                self._child.send_signal(signal.SIGTERM)
            while True:
                try:
                    code = self._child.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if self._kill_at is not None and time.monotonic() > self._kill_at:
                        log("the run did not stop in time; killing it")
                        self._child.kill()
        except OSError as exc:
            log(f"could not start the command: {exc}")
            code = 1
        finally:
            self._child = None
        self._last_exit, self._last_finished = code, time.time()
        self._status("idle")
        outcome = "finished" if code == 0 else f"failed (exit code {code})"
        log(f"run {outcome} after {time.monotonic() - started:.0f}s")
        return code

    # -- the loop ----------------------------------------------------------------------------
    def run_forever(self):
        log(f"every {self.interval / 60:g} minutes, starting {'now' if self.run_on_start else 'after one interval'}")
        next_start = time.monotonic() + (0 if self.run_on_start else self.interval)
        self._status("idle")
        while not self.stop.is_set():
            wait = next_start - time.monotonic()
            if wait > 0:
                at = time.strftime("%H:%M:%S", time.localtime(time.time() + wait))
                log(f"next run at {at} (in {describe(wait)})")
                if self.stop.wait(wait):
                    break
            started = time.monotonic()
            code = self.run_once()
            if self.stop.is_set():
                break
            if code == 2:
                log("fetchtv_upnp.py rejected its arguments; not retrying")
                return 2
            next_start = max(started + self.interval, time.monotonic())
        log("stopped")
        return 0


def parse_args(argv, environ=None):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        usage="fetchtv_scheduler.py [--interval-minutes N] [--no-run-on-start] [--healthcheck] <fetchtv_upnp.py arguments>",
        description=__doc__.split("\n\n")[0],
    )
    parser.add_argument("--interval-minutes", help="minutes between runs (default: $FETCH_INTERVAL_MINUTES or 60)")
    parser.add_argument("--no-run-on-start", action="store_true", help="wait one interval before the first run")
    parser.add_argument("--healthcheck", action="store_true", help="exit 0 if healthy, 1 if not")
    options, cli_args = parser.parse_known_args(argv)
    minutes = parse_interval_minutes(
        options.interval_minutes or environ.get("FETCH_INTERVAL_MINUTES") or DEFAULT_INTERVAL_MINUTES)
    run_on_start = not options.no_run_on_start and environ.get("FETCH_RUN_ON_START", "true").strip().lower() not in FALSE_WORDS
    return options, minutes * 60, run_on_start, cli_args


def main(argv=None):
    try:
        options, interval, run_on_start, cli_args = parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        print(f"fetchtv_scheduler.py: error: {exc}", file=sys.stderr)
        return 2
    status_file = Path(os.environ.get("FETCH_STATUS_FILE", DEFAULT_STATUS_FILE))
    if options.healthcheck:
        healthy, reason = check_health(status_file, interval)
        print(reason)
        return 0 if healthy else 1

    scheduler = Scheduler([sys.executable, str(CLI), *cli_args], interval, run_on_start, status_file)
    signal.signal(signal.SIGTERM, scheduler.request_stop)
    signal.signal(signal.SIGINT, scheduler.request_stop)
    return scheduler.run_forever()


if __name__ == "__main__":
    sys.exit(main())
