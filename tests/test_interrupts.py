"""Tests for the .err marker and for interrupting a download (Ctrl+C, Ctrl+Break, SIGTERM).

Marker files next to <name>.mpeg:
  .lock  data of an in-progress attempt
  .err   created before the first byte is written, removed only when the download completes.
         If it exists, the .mpeg beside it is partial.

The subprocess tests send a real signal to a real CLI run while it is streaming from the fake
box. The POSIX ones run on Linux/macOS; the Ctrl+Break one runs on Windows only.
"""

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

import fetchtv_upnp as cli
from tests.fake_fetch_server import FakeFetchServer, FakeItem

ROOT = Path(__file__).resolve().parent.parent
PACKETS = 3000  # 564 KB, streamed slowly so a signal can land mid-download
SIZE = PACKETS * 188


def stream_reply(*chunks, length=10):
    """A mocked streaming response; an Exception in `chunks` is raised at that point."""
    response = MagicMock(status_code=200, headers={"content-length": str(length)})
    response.__enter__.return_value = response

    def stream(chunk_size):
        for chunk in chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    response.iter_content.side_effect = stream
    return response


class MarkerLifecycle(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = self.dir / "Ep.mpeg"
        self.lock = Path(str(self.target) + cli.CONST_LOCK)
        self.err = Path(str(self.target) + cli.CONST_ERR)
        self.item = SimpleNamespace(title="Ep", url="http://x.invalid/")
        self.enterContext(patch("time.sleep"))
        self.enterContext(redirect_stderr(io.StringIO()))

    def download(self, *replies):
        result = {}
        with patch("requests.get", side_effect=list(replies)):
            ok = cli.download_file(self.item, str(self.target), result)
        return ok, result

    def test_marker_exists_while_writing_and_is_gone_after_success(self):
        seen = {}

        def chunks(chunk_size):
            seen["err_during"] = self.err.exists()
            seen["lock_during"] = self.lock.exists()
            yield b"0123456789"

        reply = stream_reply()
        reply.iter_content.side_effect = chunks
        ok, _ = self.download(reply)
        self.assertTrue(ok)
        self.assertEqual(seen, {"err_during": True, "lock_during": True})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["Ep.mpeg"])
        self.assertEqual(self.target.read_bytes(), b"0123456789")

    def test_ctrl_c_keeps_partial_data_and_marker(self):
        with self.assertRaises(KeyboardInterrupt):
            self.download(stream_reply(b"abc", KeyboardInterrupt()))
        self.assertEqual(self.target.read_bytes(), b"abc")
        self.assertTrue(self.err.exists())
        self.assertFalse(self.lock.exists())

    def test_hard_error_keeps_partial_data_and_marker(self):
        ok, result = self.download(stream_reply(b"abc", OSError("disk full")))
        self.assertFalse(ok)
        self.assertIn("disk full", result["error"])
        self.assertEqual(self.target.read_bytes(), b"abc")
        self.assertTrue(self.err.exists())
        self.assertFalse(self.lock.exists())

    def test_retry_then_success_removes_marker(self):
        failing = stream_reply(b"abc", requests.exceptions.ChunkedEncodingError())
        ok, _ = self.download(failing, stream_reply(b"0123456789"))
        self.assertTrue(ok)
        self.assertEqual(self.target.read_bytes(), b"0123456789")
        self.assertFalse(self.err.exists())

    def test_three_failed_attempts_leave_marker(self):
        replies = [stream_reply(b"ab", requests.exceptions.ConnectionError("down")) for _ in range(3)]
        ok, result = self.download(*replies)
        self.assertFalse(ok)
        self.assertIn("error", result)
        self.assertTrue(self.err.exists())

    def test_failure_before_any_byte_leaves_no_files(self):
        ok, _ = self.download(stream_reply(OSError("reset")))
        self.assertFalse(ok)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_empty_later_attempt_does_not_clobber_earlier_partial_data(self):
        # attempt 1 wrote "abc"; attempt 2 fails before any byte arrives. The empty file of
        # attempt 2 must be discarded rather than replace the data from attempt 1.
        first = stream_reply(b"abc", requests.exceptions.ConnectionError("x"))
        second = stream_reply(OSError("reset"))
        ok, _ = self.download(first, second)
        self.assertFalse(ok)
        self.assertEqual(self.target.read_bytes(), b"abc")
        self.assertTrue(self.err.exists())
        self.assertFalse(self.lock.exists())

    def test_previous_marker_is_removed_by_a_later_success(self):
        self.err.write_text("")
        self.target.write_bytes(b"old partial")
        ok, _ = self.download(stream_reply(b"0123456789"))
        self.assertTrue(ok)
        self.assertEqual(self.target.read_bytes(), b"0123456789")
        self.assertFalse(self.err.exists())

    def test_currently_recording_item_creates_nothing(self):
        ok, result = self.download(stream_reply(length=cli.MAX_OCTET))
        self.assertFalse(ok)
        self.assertIn("warning", result)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_another_writers_lock_file_is_never_deleted(self):
        def race(*args, **kwargs):  # a second writer creates the lock after our early check
            self.lock.write_bytes(b"theirs")
            return stream_reply(b"abc")

        with patch("requests.get", side_effect=race):
            ok = cli.download_file(self.item, str(self.target), {})
        self.assertFalse(ok)
        self.assertEqual(self.lock.read_bytes(), b"theirs")
        self.assertFalse(self.err.exists())
        self.assertFalse(self.target.exists())


class MainHandlesInterrupt(unittest.TestCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(cli, "discover_fetch", side_effect=KeyboardInterrupt):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_exit_code_130_and_no_traceback(self):
        code, _, err = self.run_main("--recordings")
        self.assertEqual(code, 130)
        self.assertIn("Interrupted", err)
        self.assertNotIn("Traceback", err)

    def test_json_mode_reports_interruption(self):
        _, out, _ = self.run_main("--recordings", "--json")
        self.assertEqual(json.loads(out), {"error": "interrupted"})

    def test_handlers_turn_break_and_terminate_into_keyboard_interrupt(self):
        names = [n for n in ("SIGBREAK", "SIGTERM") if hasattr(signal, n)]
        saved = {n: signal.getsignal(getattr(signal, n)) for n in names}
        try:
            cli.install_interrupt_handlers()
            for n in names:
                self.assertIs(signal.getsignal(getattr(signal, n)), signal.default_int_handler, n)
        finally:
            for n, handler in saved.items():
                signal.signal(getattr(signal, n), handler)

    def test_handlers_are_not_installed_when_main_gets_explicit_argv(self):
        with patch.object(cli, "install_interrupt_handlers") as install, redirect_stdout(io.StringIO()):
            cli.main(["--help"])
        install.assert_not_called()


class SavedRunRecovers(unittest.TestCase):
    """save_locked(): an interrupted run is picked up again by the next run."""

    def test_interrupted_item_is_redownloaded_and_marker_cleared(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("time.sleep"))
        self.enterContext(redirect_stderr(io.StringIO()))
        items = [SimpleNamespace(id=str(i), title=f"Ep{i}", url=f"http://x.invalid/{i}", duration=1, size=10, description="")
                 for i in (1, 2)]
        shows = [{"title": "Show", "items": items}]

        replies = [stream_reply(b"0123456789"), stream_reply(b"abc", KeyboardInterrupt())]
        with patch("requests.get", side_effect=replies), self.assertRaises(KeyboardInterrupt):
            cli.save_locked(shows, root, False)
        self.assertEqual(list(cli.SavedFiles.load(root).files), ["1"])  # only the finished item
        self.assertTrue((root / "Show" / "Ep2.mpeg.err").exists())

        with patch("requests.get", return_value=stream_reply(b"0123456789")):
            results = cli.save_locked(shows, root, False)
        self.assertEqual([(r["item"]["id"], r["recorded"]) for r in results], [("2", True)])
        self.assertIn("Partial file exists", results[0]["warning"])
        self.assertEqual((root / "Show" / "Ep2.mpeg").read_bytes(), b"0123456789")
        self.assertFalse((root / "Show" / "Ep2.mpeg.err").exists())
        self.assertEqual(sorted(cli.SavedFiles.load(root).files), ["1", "2"])

    def test_complete_file_missing_from_history_is_kept_not_redownloaded(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(redirect_stderr(io.StringIO()))
        (root / "Show").mkdir()
        (root / "Show" / "Ep1.mpeg").write_bytes(b"a good file")
        item = SimpleNamespace(id="1", title="Ep1", url="http://x.invalid/1", duration=1, size=10, description="")
        with patch("requests.get") as get:
            results = cli.save_locked([{"title": "Show", "items": [item]}], root, False)
        get.assert_not_called()
        self.assertFalse(results[0]["recorded"])
        self.assertEqual((root / "Show" / "Ep1.mpeg").read_bytes(), b"a good file")


class KnownContentLengthQuirk(unittest.TestCase):
    """The box sometimes advertises a few bytes more than it sends: that counts as complete."""

    def test_short_header_is_accepted_and_leaves_no_marker(self):
        library = {"Show": [FakeItem(1, "Ep", behaviour="short_header")]}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("time.sleep"))
        with FakeFetchServer(library) as box, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(["--recordings", "--save", str(root), "--json", "--ip", "127.0.0.1", "--port", str(box.port)])
        results = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(results[0]["recorded"])
        self.assertIn("known issue", results[0]["warning"])
        self.assertEqual(sorted(p.name for p in (root / "Show").iterdir()), ["Ep.mpeg"])


class SignalledCliProcess(unittest.TestCase):
    """Send a real signal to a real CLI process in the middle of a download."""

    def start(self, box, root, **popen):
        self.stderr = tempfile.TemporaryFile()
        self.addCleanup(self.stderr.close)
        return subprocess.Popen(
            [sys.executable, str(ROOT / "fetchtv_upnp.py"), "--recordings", "--save", str(root),
             "--ip", "127.0.0.1", "--port", str(box.port), "--json"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=self.stderr, **popen)

    @staticmethod
    def wait_until_streaming(root, proc, minimum=50_000):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError("CLI exited before it started streaming")
            lock = list(root.rglob("*.mpeg.lock"))
            if lock and lock[0].stat().st_size >= minimum:
                return
            time.sleep(0.02)
        raise AssertionError("download never started")

    def interrupt_and_recover(self, send, **popen):
        library = {"Show": [FakeItem(1, "Ep", packets=PACKETS, behaviour="slow")]}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with FakeFetchServer(library) as box:
            proc = self.start(box, root, **popen)
            self.wait_until_streaming(root, proc)
            send(proc)
            stdout, _ = proc.communicate(timeout=30)
            self.stderr.seek(0)
            stderr = self.stderr.read().decode(errors="replace")

            names = sorted(p.name for p in (root / "Show").iterdir())
            self.assertEqual(names, ["Ep.mpeg", "Ep.mpeg.err"], "partial file and .err marker expected")
            self.assertLess((root / "Show" / "Ep.mpeg").stat().st_size, SIZE)
            self.assertNotIn("Traceback", stderr)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(stdout), {"error": "interrupted"})
            self.assertFalse((root / cli.SAVE_FILE).exists() and cli.SavedFiles.load(root).files)

            # the next run recognises the partial file and completes it
            library["Show"][0].behaviour = "ok"
            again = self.start(box, root)
            out, _ = again.communicate(timeout=60)
            self.assertEqual(again.returncode, 0)
            self.assertTrue(json.loads(out)[0]["recorded"])
            self.assertEqual(sorted(p.name for p in (root / "Show").iterdir()), ["Ep.mpeg"])
            self.assertEqual((root / "Show" / "Ep.mpeg").stat().st_size, SIZE)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_sigint_ctrl_c(self):
        self.interrupt_and_recover(lambda p: p.send_signal(signal.SIGINT))

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_sigterm(self):
        self.interrupt_and_recover(lambda p: p.send_signal(signal.SIGTERM))

    @unittest.skipUnless(os.name == "nt", "Ctrl+Break is a Windows console event")
    def test_ctrl_break(self):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP  # required to deliver CTRL_BREAK_EVENT to the child
        self.interrupt_and_recover(lambda p: p.send_signal(signal.CTRL_BREAK_EVENT), creationflags=flags)


if __name__ == "__main__":
    unittest.main()
