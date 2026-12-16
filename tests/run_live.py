#!/usr/bin/env python3
"""Run the offline suite, then the live suite against a real Fetch box.

    py tests\\run_live.py --ip 192.168.1.83                # offline + read-only live tests
    py tests\\run_live.py --ip 192.168.1.83 --download     # ...plus ONE real (small) download
    py tests\\run_live.py --ip 192.168.1.83 --no-discovery # skip SSDP multicast tests
    py tests\\run_live.py --offline-only

Run it from the repository root. A full log is written to fetchtv_test_report.txt
(override with --report) - paste that file back if anything fails.

Nothing here changes anything on the box. Only --download writes files, and only into a
temporary folder that is deleted afterwards.
Exit codes: 0 all good, 1 test failures, 3 box unreachable.
"""

import argparse
import importlib
import os
import socket
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LIVE = ["tests.test_fetchtv_live"]
LEGACY_LIVE = ["tests.test_fetchtv_integration"]
# Every other test module is offline. They are discovered rather than listed, so a new test
# file can never be silently left out of this runner.
OFFLINE = sorted(
    f"tests.{p.stem}"
    for p in (ROOT / "tests").glob("test_*.py")
    if f"tests.{p.stem}" not in LIVE + LEGACY_LIVE
)


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for s in self.streams:
            s.write(text)
        return len(text)

    def flush(self):
        for s in self.streams:
            s.flush()


def run_stage(name, modules, stream, verbosity):
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(m) for m in modules)
    stream.write(f"\n{'=' * 78}\n{name}\n{'=' * 78}\n")
    started = time.monotonic()
    result = unittest.TextTestRunner(stream=stream, verbosity=verbosity).run(suite)
    bad = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
    return {
        "stage": name,
        "ran": result.testsRun,
        "passed": result.testsRun - bad - len(result.skipped) - len(result.expectedFailures),
        "failed": len(result.failures) + len(result.errors),
        "skipped": len(result.skipped),
        "known_bugs": len(result.expectedFailures),
        "fixed_bugs": len(result.unexpectedSuccesses),
        "seconds": time.monotonic() - started,
        "ok": bad == 0,
        "skip_reasons": sorted({reason for _, reason in result.skipped}),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ip", default=os.getenv("FETCHTV_IP", "192.168.1.83"))
    ap.add_argument("--port", type=int, default=int(os.getenv("FETCHTV_PORT", "49152")))
    ap.add_argument("--download", action="store_true", help="also download one small recording to a temp dir")
    ap.add_argument("--max-mb", type=float, default=300, help="largest recording the download test may pick")
    ap.add_argument("--no-discovery", action="store_true", help="skip SSDP multicast discovery tests")
    ap.add_argument("--skip-legacy", action="store_true", help="skip the older tests/test_fetchtv_integration.py")
    ap.add_argument("--offline-only", action="store_true")
    ap.add_argument("--skip-offline", action="store_true")
    ap.add_argument("--report", default="fetchtv_test_report.txt")
    ap.add_argument("-q", "--quiet", action="store_true", help="dots instead of one line per test")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):  # tqdm progress bars use non-ASCII characters
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    os.environ.pop("FETCHTV_LIVE_TESTS", None)  # offline stage must never touch a real box

    with open(args.report, "w", encoding="utf-8") as log:
        out = Tee(sys.stdout, log)
        out.write(f"FetchTV test run {time.strftime('%Y-%m-%d %H:%M:%S')}  python {sys.version.split()[0]}\n")
        verbosity = 1 if args.quiet else 2
        summary = []

        if not args.skip_offline:
            summary.append(run_stage("OFFLINE (mocked + fake box)", OFFLINE, out, verbosity))
        if not args.offline_only:
            try:
                with socket.create_connection((args.ip, args.port), timeout=3):
                    out.write(f"\nPre-flight: {args.ip}:{args.port} is reachable\n")
            except OSError as exc:
                out.write(
                    f"\nPre-flight FAILED: cannot connect to {args.ip}:{args.port} ({exc}).\n"
                    "Check the box is on and awake, the IP/port are right, and this PC is on the same LAN/VLAN.\n"
                )
                _print_summary(summary, out)
                return 3

            os.environ.update(
                FETCHTV_LIVE_TESTS="1",
                FETCHTV_IP=args.ip,
                FETCHTV_PORT=str(args.port),
                FETCHTV_LIVE_MAX_MB=str(args.max_mb),
            )
            os.environ["FETCHTV_LIVE_DISCOVERY"] = "0" if args.no_discovery else "1"
            os.environ["FETCHTV_LIVE_DOWNLOAD"] = "1" if args.download else "0"
            for module in LIVE + ([] if args.skip_legacy else LEGACY_LIVE):
                sys.modules.pop(module, None)  # these read the environment at import time
                importlib.import_module(module)
            summary.append(run_stage("LIVE (new suite)", LIVE, out, verbosity))
            if not args.skip_legacy:
                summary.append(run_stage("LIVE (legacy integration tests)", LEGACY_LIVE, out, verbosity))

        _print_summary(summary, out)
        out.write(f"Full log: {Path(args.report).resolve()}\n")
    return 0 if all(s["ok"] for s in summary) else 1


def _print_summary(summary, out):
    out.write(f"\n{'=' * 78}\nSUMMARY\n{'=' * 78}\n")
    out.write(f"{'stage':36} {'ran':>4} {'pass':>5} {'FAIL':>5} {'skip':>5} {'known':>6} {'fixed':>6} {'secs':>6}\n")
    for s in summary:
        out.write(
            f"{s['stage']:36} {s['ran']:>4} {s['passed']:>5} {s['failed']:>5} {s['skipped']:>5} "
            f"{s['known_bugs']:>6} {s['fixed_bugs']:>6} {s['seconds']:>6.1f}  {'OK' if s['ok'] else 'PROBLEMS'}\n"
        )
        for reason in s["skip_reasons"]:
            out.write(f"    skipped: {reason}\n")
    out.write("known = documented bugs (expected failures); fixed = a known-bug test now passes: remove its decorator\n")


if __name__ == "__main__":
    sys.exit(main())
