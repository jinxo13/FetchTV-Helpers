"""Discovery when several Fetch boxes, or several descriptions of one box, answer."""

import contextlib
import io
import json
import unittest
from unittest.mock import Mock, patch

import requests

import fetchtv_upnp as cli

BOX_ONE = "http://192.0.2.10:49152/MediaServer.xml"
BOX_TWO = "http://192.0.2.11:49153/MediaServer.xml"
BOX_ONE_RENDERER = "http://192.0.2.10:49151/Renderer.xml"
BOX_ONE_LATE_RENDERER = "http://192.0.2.10:49152/Renderer.xml"
OTHER = "http://192.0.2.20/tv.xml"
BROKEN = "http://192.0.2.30/broken.xml"
MALFORMED = "not-a-url"


def description(manufacturer_url=cli.FETCH_MANUFACTURER_URL, kind="MediaServer"):
    return (
        '<root xmlns="urn:schemas-upnp-org:device-1-0"><device>'
        f"<deviceType>urn:schemas-upnp-org:device:{kind}:1</deviceType>"
        f"<manufacturerURL>{manufacturer_url}</manufacturerURL></device></root>"
    )


PAGES = {
    BOX_ONE: description(),
    BOX_TWO: description(),
    BOX_ONE_RENDERER: description(kind="MediaRenderer"),
    BOX_ONE_LATE_RENDERER: description(kind="MediaRenderer"),
    OTHER: description("http://other.example/"),
}


def fake_get(url, **_kwargs):
    if url == BROKEN:
        raise requests.ConnectionError("refused")
    if url == MALFORMED:
        raise requests.exceptions.MissingSchema("Invalid URL")
    return Mock(text=PAGES[url])


class TestMultipleBoxes(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(cli.sys, "platform", "linux"))
        self.enterContext(patch("requests.get", side_effect=fake_get))

    def run_cli(self, locations, *args):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(cli.upnp, "discover_pnp_locations", return_value=set(locations)),
            patch.object(cli, "get_fetch_recordings", return_value=[]) as listing,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue(), listing

    def test_two_boxes_stop_the_command_and_list_both(self):
        code, _, err, listing = self.run_cli([BOX_TWO, BOX_ONE], "--recordings")
        self.assertEqual(code, 1)
        self.assertIn("Found 2 Fetch boxes. Choose one with --ip 192.0.2.10 --port 49152 "
                      "or --ip 192.0.2.11 --port 49153", err)
        listing.assert_not_called()

    def test_json_mode_reports_the_choice_as_one_document(self):
        code, out, _, _ = self.run_cli([BOX_ONE, BOX_TWO], "--recordings", "--json")
        self.assertEqual(code, 1)
        self.assertIn("Found 2 Fetch boxes", json.loads(out)["error"])

    def test_info_lists_every_box(self):
        code, out, _, _ = self.run_cli([BOX_TWO, BOX_ONE], "--info", "--json")
        self.assertEqual(code, 0)
        self.assertEqual([box["url"] for box in json.loads(out)], [BOX_ONE, BOX_TWO])
        code, out, _, _ = self.run_cli([BOX_TWO, BOX_ONE], "--info")
        self.assertEqual(code, 0)
        self.assertIn(BOX_ONE, out)
        self.assertIn(BOX_TWO, out)

    def test_info_for_one_box_is_still_a_single_object(self):
        code, out, _, _ = self.run_cli([BOX_ONE], "--info", "--json")
        self.assertEqual((code, json.loads(out)["url"]), (0, BOX_ONE))

    def test_other_devices_do_not_get_in_the_way_of_one_box(self):
        code, _, _, listing = self.run_cli([MALFORMED, BROKEN, OTHER, BOX_ONE], "--recordings")
        self.assertEqual(code, 0)
        self.assertEqual(listing.call_args.args[0].url, BOX_ONE)

    def test_one_box_with_several_descriptions_is_one_box(self):
        # one description sorts before the media server's and one after it
        code, _, _, listing = self.run_cli([BOX_ONE_RENDERER, BOX_ONE_LATE_RENDERER, BOX_ONE], "--recordings")
        self.assertEqual(code, 0)
        self.assertEqual(listing.call_args.args[0].url, BOX_ONE)

    def test_an_explicit_ip_picks_one_of_them(self):
        code, _, _, listing = self.run_cli([BOX_ONE, BOX_TWO], "--recordings", "--ip", "192.0.2.11", "--port", "49153")
        self.assertEqual(code, 0)
        self.assertEqual(listing.call_args.args[0].url, BOX_TWO)


if __name__ == "__main__":
    unittest.main()
