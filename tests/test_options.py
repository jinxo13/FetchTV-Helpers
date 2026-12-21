"""The tuning options (timeouts, attempts, retry wait, discovery timeout and adapter)."""

import contextlib
import io
import os
import socket
import unittest
from unittest.mock import MagicMock, call, patch

import fetchtv_upnp as cli
import helpers.upnp as upnp
from tests.test_stream_integrity import IntegrityCase


class TestTuningOptions(IntegrityCase):
    def test_max_attempts_limits_the_tries(self):
        item = self.serve(packets=400, behaviour="truncate")
        self.run_save("--max-attempts", "2", expect=1)
        self.assertEqual(item.hits, 2)

    def test_retry_wait_sets_the_first_delay_and_doubles_it(self):
        self.serve(packets=400, behaviour="truncate")
        with patch("time.sleep") as sleep:
            self.run_save("--retry-wait", "5", expect=1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 10])

    def test_connect_and_read_timeouts_reach_the_request(self):
        self.serve(packets=400)
        real_get = cli.requests.get
        with patch.object(cli.requests, "get", side_effect=real_get) as get:
            self.run_save("--connect-timeout", "7", "--read-timeout", "9")
        self.assertEqual(get.call_args.kwargs["timeout"], (7.0, 9.0))

    def test_defaults_are_unchanged(self):
        t = cli.Transfer.from_options(cli.Options(["--recordings"]))
        self.assertEqual((t.timeout, t.max_attempts, t.retry_wait), ((10, 60), 3, 1.0))

    def test_environment_variables_set_the_defaults_and_flags_win(self):
        env = {"FETCHTV_READ_TIMEOUT": "7", "FETCHTV_MAX_ATTEMPTS": "5", "FETCHTV_RETRY_WAIT": "0.5",
               "FETCHTV_CONNECT_TIMEOUT": "3", "FETCHTV_DISCOVERY_TIMEOUT": "9", "FETCHTV_BIND": "10.0.0.5"}
        with patch.dict(os.environ, env):
            opts = cli.Options(["--recordings"])
            t = cli.Transfer.from_options(opts)
            self.assertEqual((t.timeout, t.max_attempts, t.retry_wait), ((3.0, 7.0), 5, 0.5))
            self.assertEqual((opts.discovery_timeout, opts.bind), (9.0, "10.0.0.5"))
            flagged = cli.Options(["--recordings", "--read-timeout", "20"])
            self.assertEqual(cli.Transfer.from_options(flagged).read_timeout, 20.0)

    def test_empty_environment_variables_count_as_not_set(self):
        # docker compose passes "" for a setting left blank in .env
        blank = {n: "" for n in ("FETCHTV_CONNECT_TIMEOUT", "FETCHTV_READ_TIMEOUT", "FETCHTV_MAX_ATTEMPTS",
                                 "FETCHTV_RETRY_WAIT", "FETCHTV_DISCOVERY_TIMEOUT", "FETCHTV_BIND")}
        with patch.dict(os.environ, blank):
            t = cli.Transfer.from_options(cli.Options(["--recordings"]))
        self.assertEqual((t.timeout, t.max_attempts, t.retry_wait), ((10, 60), 3, 1.0))

    def test_bad_values_are_usage_errors(self):
        for bad in (["--max-attempts", "0"], ["--max-attempts", "1.5"], ["--read-timeout", "0"],
                    ["--connect-timeout", "-1"], ["--retry-wait", "-1"], ["--discovery-timeout", "0"],
                    ["--read-timeout", "soon"], ["--bind", "not-an-ip"], ["--bind", "::1"]):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    cli.Options(["--recordings", *bad])
                self.assertEqual(raised.exception.code, 2)

class TestDiscoveryOptions(unittest.TestCase):
    def test_windows_route_probe(self):
        with patch.object(socket, "socket") as factory:
            probe = factory.return_value.__enter__.return_value
            probe.getsockname.return_value = ("192.168.1.45", 1234)
            self.assertEqual(cli._windows_bind_address(), "192.168.1.45")
            probe.send.assert_not_called()
            probe.sendto.assert_not_called()
            probe.getsockname.return_value = ("127.0.0.1", 1234)
            self.assertIsNone(cli._windows_bind_address())
            probe.connect.side_effect = OSError("No route")
            self.assertIsNone(cli._windows_bind_address())

    @patch.object(cli.sys, "platform", "win32")
    @patch.object(cli, "_windows_bind_address", return_value="192.168.1.45")
    @patch.object(upnp, "discover_pnp_locations", return_value=[])
    def test_windows_auto_bind_and_fallback(self, find, probe):
        cli.discover_fetch(discovery_timeout=1)
        self.assertEqual(find.call_args_list, [call(1, "192.168.1.45"), call(1, None)])
        find.reset_mock()
        probe.return_value = None
        cli.discover_fetch()
        find.assert_called_once_with(None, None)

    @patch.object(cli.sys, "platform", "win32")
    @patch.object(cli, "_windows_bind_address")
    @patch.object(upnp, "discover_pnp_locations", return_value=[])
    def test_explicit_windows_settings_skip_probe(self, find, probe):
        cli.discover_fetch(bind="10.0.0.5")
        with patch.object(cli, "_first_fetch_box", return_value=None):
            cli.discover_fetch(ip="10.0.0.7", port=49152)
        probe.assert_not_called()
        find.assert_called_once_with(None, "10.0.0.5")

    def test_the_options_reach_discovery(self):
        out = contextlib.redirect_stdout(io.StringIO())
        with out, patch.object(cli.upnp, "discover_pnp_locations", return_value=[]) as find:
            cli.main(["--info", "--discovery-timeout", "1.5", "--bind", "192.168.1.20"])
        find.assert_called_once_with(1.5, "192.168.1.20")

    def test_an_explicit_ip_does_no_discovery_whatever_the_options(self):
        out = contextlib.redirect_stdout(io.StringIO())
        with out, contextlib.redirect_stderr(io.StringIO()), patch.object(cli.upnp, "discover_pnp_locations") as find:
            cli.main(["--info", "--ip", "127.0.0.1", "--port", "1", "--bind", "127.0.0.1", "--discovery-timeout", "9"])
        find.assert_not_called()

    def test_bind_selects_the_network_adapter_for_the_multicast(self):
        sock = MagicMock()
        sock.recvfrom.side_effect = socket.timeout
        with patch.object(upnp.socket, "socket", return_value=sock):
            upnp.discover_pnp_locations(timeout=0.2, bind="192.168.1.20")
        sock.bind.assert_called_once_with(("192.168.1.20", 0))
        sock.setsockopt.assert_called_once_with(
            socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("192.168.1.20"))

    def test_the_timeout_sets_how_long_to_listen(self):
        sock = MagicMock()
        sock.recvfrom.side_effect = socket.timeout
        with patch.object(upnp.socket, "socket", return_value=sock):
            upnp.discover_pnp_locations(timeout=0.25)
        listened = sock.settimeout.call_args.args[0]
        self.assertLessEqual(listened, 0.25)
        self.assertGreater(listened, 0.1)


if __name__ == "__main__":
    unittest.main()
