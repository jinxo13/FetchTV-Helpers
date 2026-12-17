"""Download integrity over real HTTP: no byte is lost, a short file is never reported complete.

A real Fetch box advertises each recording's size rounded UP to a multiple of 1024 bytes, then sends
the real stream, which is a whole number of 188-byte TS packets and so ends a little short of its
Content-Length (76, 108 and 168 bytes were seen on a real box). The fake box reproduces that.
"""

import contextlib
import io
import json
import unittest
from unittest.mock import patch

import fetchtv_upnp as cli
from tests import test_fake_box_e2e as e2e
from tests.fake_fetch_server import TS_PACKET, FakeFetchServer, FakeItem


class IntegrityCase(e2e.BoxTestCase):
    """One show with a single recording; `item` is rebuilt by each test."""

    @staticmethod
    def library():
        return {"Show": []}

    def serve(self, **kwargs):
        item = FakeItem(1, "Ep", **kwargs)
        self.box.library["Show"] = [item]
        return item

    def saved(self):
        return self.root / "Show" / "Ep.mpeg"

    def files(self):
        return sorted(p.name for p in (self.root / "Show").iterdir())

    def run_save(self, *args, expect=0):
        return self.save(*args, expect=expect)[0]


class TestRealBoxSizeQuirk(IntegrityCase):
    def test_every_byte_is_kept_at_any_size(self):
        # 40 packets is 7,520 bytes, smaller than one chunk: the old code kept none of them
        for packets in (40, 250, 400, 437, 1000, 2000, 3001):
            with self.subTest(packets=packets):
                item = self.serve(packets=packets, behaviour="kib_rounded")
                self.assertGreater(item.advertised_size, item.size, "the fake box must be short of its header")
                result = self.run_save()
                self.assertTrue(result["recorded"], result)
                self.assertEqual(self.saved().read_bytes(), item.body())
                self.assertEqual(self.saved().stat().st_size % TS_PACKET, 0)  # whole TS packets only
                self.assertEqual(self.files(), ["Ep.mpeg"])  # no .lock, no .err
                self.saved().unlink()
                (self.root / cli.SAVE_FILE).unlink()

    def test_the_warning_reports_the_real_numbers(self):
        item = self.serve(packets=1000, behaviour="kib_rounded")
        warning = self.run_save()["warning"]
        self.assertIn(f"content header size {item.advertised_size}", warning)
        self.assertIn(f"actual size {item.size}", warning)  # bytes written, not merely received

class TestShortfallBoundary(IntegrityCase):
    def test_up_to_1023_missing_bytes_is_the_quirk(self):
        for extra in (1, 100, 1023):
            with self.subTest(extra=extra):
                item = self.serve(packets=400, behaviour="short_header", header_extra=extra)
                result = self.run_save()
                self.assertTrue(result["recorded"])
                self.assertEqual(self.saved().read_bytes(), item.body())
                self.saved().unlink()
                (self.root / cli.SAVE_FILE).unlink()

    def test_1024_missing_bytes_is_a_failure_after_three_attempts(self):
        item = self.serve(packets=400, behaviour="short_header", header_extra=1024)
        result = self.run_save(expect=1)
        self.assertFalse(result["recorded"])
        self.assertIn("error", result)
        self.assertEqual(item.hits, cli.MAX_ATTEMPTS)  # an incomplete stream is a retryable error
        self.assertEqual(self.files(), ["Ep.mpeg", "Ep.mpeg.err"])  # flagged as partial
        self.assertNotIn("1", json.loads((self.root / cli.SAVE_FILE).read_text())["files"] if (self.root / cli.SAVE_FILE).exists() else {})


class TestNetworkFailures(IntegrityCase):
    def test_a_stream_cut_half_way_fails_after_three_attempts_and_is_flagged(self):
        item = self.serve(packets=400, behaviour="truncate")
        result = self.run_save(expect=1)
        self.assertFalse(result["recorded"])
        self.assertEqual(item.hits, cli.MAX_ATTEMPTS)
        self.assertEqual(self.files(), ["Ep.mpeg", "Ep.mpeg.err"])
        self.assertLess(self.saved().stat().st_size, item.size)

    def test_a_connection_reset_is_retried_and_the_file_completes(self):
        item = self.serve(packets=2000, behaviour="reset_once")
        result = self.run_save()
        self.assertTrue(result["recorded"], result)
        self.assertEqual(item.hits, 2)
        self.assertEqual(self.saved().read_bytes(), item.body())
        self.assertEqual(self.files(), ["Ep.mpeg"])

    def test_a_stalled_stream_times_out_is_retried_and_completes(self):
        item = self.serve(packets=2000, behaviour="stall_once")
        result = self.run_save("--read-timeout", "0.5")  # the read timeout is the knob under test
        self.assertTrue(result["recorded"], result)
        self.assertEqual(item.hits, 2)
        self.assertEqual(self.saved().read_bytes(), item.body())
        self.assertEqual(self.files(), ["Ep.mpeg"])

class TestDiscoveryAtExplicitIp(unittest.TestCase):
    """--ip must behave the same with and without --json, and say why it failed."""

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_a_refused_connection_names_the_cause_in_both_modes(self):
        for extra in ([], ["--json"]):
            with self.subTest(json=bool(extra)):
                code, out, err = self.run_cli("--info", "--ip", "127.0.0.1", "--port", "1", *extra)
                self.assertEqual(code, 1)
                self.assertIn("Connection Error", err)
                if extra:
                    self.assertEqual(list(json.loads(out)), ["error"])


class TestOutputRouting(unittest.TestCase):
    """In --json mode stdout is exactly one JSON document; all human text goes to stderr."""

    run_cli = TestDiscoveryAtExplicitIp.run_cli

    def test_direct_connection_is_not_called_discovery(self):
        with FakeFetchServer() as box:
            _, out, _ = self.run_cli("--info", "--ip", "127.0.0.1", "--port", str(box.port))
        self.assertIn("Connecting directly (no discovery)", out)
        self.assertNotIn("Discovery", out)

    def test_failed_direct_connection_says_connect_not_locate(self):
        _, out, err = self.run_cli("--info", "--ip", "127.0.0.1", "--port", "1")
        self.assertIn("Connection failed", out)
        self.assertNotIn("locate", out + err)

    def test_multicast_discovery_keeps_discovery_wording(self):
        with patch.object(cli.upnp, "discover_pnp_locations", return_value=[]):
            _, out, _ = self.run_cli("--info")
        self.assertIn("Discovering Fetch box (SSDP multicast)", out)
        self.assertIn("Discovery failed", out)

    def test_json_mode_keeps_stdout_clean_and_headings_on_stderr(self):
        with FakeFetchServer() as box:
            ip = ["--ip", "127.0.0.1", "--port", str(box.port)]
            for args in (["--info"], ["--recordings"], ["--shows"]):
                with self.subTest(args=args):
                    code, out, err = self.run_cli(*args, "--json", *ip)
                    self.assertEqual(code, 0)
                    json.loads(out)  # stdout is one parseable document
                    self.assertIn("[+] Connected", err)
                    self.assertNotIn("[+]", out)


if __name__ == "__main__":
    unittest.main()
