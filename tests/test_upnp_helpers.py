"""Offline tests for helpers/upnp.py: parsing, SSDP discovery and SOAP browsing."""

import re
import socket
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

import helpers.upnp as upnp

RESPONSES = Path(__file__).parent / "responses"
DIDL = (
    'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"'
)


def item_xml(res_attrs='size="10" duration="0:00:05" parentTaskName="Show"', description="<description>d</description>"):
    return ET.fromstring(
        f'<item {DIDL} id="7" parentID="3"><upnp:class>object.item.videoItem</upnp:class>'
        f"<dc:title>T</dc:title>{description}<res {res_attrs}>http://h/web/7</res></item>"
    )


def soap(result_didl, status=200):
    from xml.sax.saxutils import escape

    resp = Mock(status_code=status)
    resp.text = (
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
        f"<u:BrowseResponse xmlns:u=\"urn:x\"><Result>{escape(result_didl)}</Result></u:BrowseResponse>"
        "</s:Body></s:Envelope>"
    )
    return resp


class TestParsing(unittest.TestCase):
    def test_ts_to_seconds(self):
        self.assertEqual(upnp.ts_to_seconds("0:29:48"), 1788)
        self.assertEqual(upnp.ts_to_seconds("00:00:01.5"), 1.5)
        self.assertEqual(upnp.ts_to_seconds("90"), 90)
        with self.assertRaises(ValueError):
            upnp.ts_to_seconds("")

    def test_xml_helpers_defaults(self):
        root = ET.fromstring('<a x="1"><b>hi</b></a>')
        self.assertEqual(upnp.get_xml_attr(root, "x"), "1")
        self.assertEqual(upnp.get_xml_attr(root, "missing", "dflt"), "dflt")
        self.assertEqual(upnp.get_xml_text(root, "./b"), "hi")
        self.assertEqual(upnp.get_xml_text(root, "./nope", "dflt"), "dflt")

    def test_location_from_fixture(self):
        loc = upnp.Location("http://h/MediaServer.xml", ET.fromstring((RESPONSES / "fetch_info.xml").read_text()))
        self.assertEqual(loc.manufacturer_url, "http://www.fetch.com/")
        self.assertEqual(loc.device_type, "urn:schemas-upnp-org:device:MediaServer:1")
        info = loc.info()  # the --info output keeps the UPnP element names
        self.assertEqual(list(info), ["url", "deviceType", "friendlyName", "manufacturer", "manufacturerURL",
                                      "modelDescription", "modelName", "modelNumber"])
        self.assertEqual((info["url"], info["manufacturerURL"]), ("http://h/MediaServer.xml", "http://www.fetch.com/"))

    def test_location_header(self):
        reply = "HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nLOCATION:   http://box:49152/MediaServer.xml \r\n\r\n"
        self.assertEqual(upnp.location_header(reply), "http://box:49152/MediaServer.xml")
        self.assertEqual(upnp.location_header("HTTP/1.1 200 OK\r\nlocation: http://a/\r\n"), "http://a/")
        for reply in ("HTTP/1.1 200 OK\r\nST: x\r\n", "LOCATION:\r\n", "X-LOCATION-INFO: http://no/\r\n", ""):
            self.assertIsNone(upnp.location_header(reply), reply)

    def test_item_fields(self):
        item = upnp.Item(item_xml())
        self.assertEqual((item.id, item.parent_id, item.size, item.duration), ("7", "3", 10, 5))
        self.assertEqual((item.title, item.description, item.url, item.parent_name), ("T", "d", "http://h/web/7", "Show"))

    def test_folder_fields(self):
        c = ET.fromstring(f'<container {DIDL} id="61" parentID="1"><dc:title>Show One</dc:title></container>')
        folder = upnp.Folder(c)
        self.assertEqual((folder.title, folder.id, folder.parent_id, folder.items), ("Show One", "61", "1", []))

    def test_item_without_size_attribute_is_tolerated(self):
        # BUG: int("") raises ValueError, which aborts the whole listing for one odd item.
        upnp.Item(item_xml('duration="0:00:05"'))

class TestDiscovery(unittest.TestCase):
    def fake_socket(self, *datagrams, error=None):
        sock = MagicMock()
        replies = [(d, ("1.2.3.4", 1900)) for d in datagrams]
        sock.recvfrom.side_effect = replies + [error or socket.timeout()]
        return sock

    def test_collects_unique_locations_case_insensitively(self):
        sock = self.fake_socket(
            b"HTTP/1.1 200 OK\r\nLOCATION: http://a/x.xml\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nlocation:http://a/x.xml\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nLocation: http://b/y.xml\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nServer: nothing useful\r\n\r\n",
            b"\xff\xfe garbage \r\n",
        )
        with patch("socket.socket", return_value=sock):
            self.assertEqual(upnp.discover_pnp_locations(), {"http://a/x.xml", "http://b/y.xml"})
        sock.close.assert_called_once()
        sent = sock.sendto.call_args.args
        self.assertIn(b"M-SEARCH", sent[0])
        self.assertEqual(sent[1], ("239.255.255.250", 1900))

    def test_no_responses_returns_empty_set(self):
        with patch("socket.socket", return_value=self.fake_socket()):
            self.assertEqual(upnp.discover_pnp_locations(), set())

    def test_socket_error_becomes_upnp_error_and_closes_socket(self):
        sock = MagicMock()
        sock.sendto.side_effect = OSError("Network is unreachable")
        with patch("socket.socket", return_value=sock):
            with self.assertRaises(upnp.UpnpError):
                upnp.discover_pnp_locations()
        sock.close.assert_called_once()


class TestParseLocations(unittest.TestCase):
    def test_empty_input(self):
        self.assertEqual(upnp.parse_locations([]), [])

    def test_parses_fixture(self):
        resp = Mock(text=(RESPONSES / "fetch_info.xml").read_text())
        with patch("requests.get", return_value=resp):
            result = upnp.parse_locations(["http://h/MediaServer.xml"])
        self.assertEqual(result[0].friendly_name, "STB 192.168.1.50")

    def test_error_translation(self):
        cases = {
            "bad xml": Mock(text="<not-xml"),
            "connection": requests.exceptions.ConnectionError("refused"),
            "timeout": requests.exceptions.ReadTimeout("slow"),
        }
        for name, effect in cases.items():
            with self.subTest(name):
                kwargs = {"side_effect": effect} if isinstance(effect, Exception) else {"return_value": effect}
                with patch("requests.get", **kwargs), self.assertRaises(upnp.UpnpError):
                    upnp.parse_locations(["http://h/x.xml"])


class TestGetServices(unittest.TestCase):
    def location(self):
        return Mock(url="http://192.168.1.20:49152/MediaServer.xml")

    def test_finds_browse_service(self):
        responses = {
            "/MediaServer.xml": (RESPONSES / "fetch_info.xml").read_text(),
            "/web/cds.xml": (RESPONSES / "fetch_cds.xml").read_text(),
            "/web/cms.xml": '<scpd xmlns="urn:schemas-upnp-org:service-1-0"><actionList/></scpd>',
        }
        with patch("requests.get", side_effect=lambda url, timeout: Mock(text=responses[url.split("49152")[1]])):
            result = upnp.get_services(self.location())
        self.assertEqual(result["cd_ctr"], "http://192.168.1.20:49152/web/cds_control")
        self.assertEqual(result["cd_service"], "urn:schemas-upnp-org:service:ContentDirectory:1")
        self.assertTrue(result["service_url"].endswith("/web/cds.xml"))

    def test_malformed_device_xml_is_upnp_error(self):
        with patch("requests.get", return_value=Mock(text="nope")), self.assertRaises(upnp.UpnpError):
            upnp.get_services(self.location())


class TestBrowse(unittest.TestCase):
    SERVICE = {"cd_ctr": "http://h/ctl", "cd_service": "urn:schemas-upnp-org:service:ContentDirectory:1"}

    def test_soap_request_shape(self):
        with patch("requests.post", return_value=soap(f"<DIDL-Lite {DIDL}/>")) as post:
            upnp.find_items("http://h/ctl", self.SERVICE["cd_service"], "61")
        args, kwargs = post.call_args
        self.assertEqual(args[0], "http://h/ctl")
        self.assertIn("<ObjectID>61</ObjectID>", kwargs["data"])
        self.assertIn("BrowseDirectChildren", kwargs["data"])
        self.assertEqual(kwargs["headers"]["Soapaction"], f'"{self.SERVICE["cd_service"]}#Browse"')
        self.assertIsNotNone(kwargs["timeout"])

    def test_http_error_status(self):
        with patch("requests.post", return_value=Mock(status_code=500)):
            with self.assertRaises(upnp.UpnpError):
                upnp.find_items("http://h/ctl", "svc", "1")
            with self.assertRaises(upnp.UpnpError):
                upnp.find_directories(self.SERVICE)

    def test_empty_result_means_no_children(self):
        with patch("requests.post", return_value=soap("")):
            self.assertEqual(upnp.find_items("http://h/ctl", "svc", "1"), [])
            self.assertEqual(upnp.find_directories(self.SERVICE), [])

    def test_malformed_didl_raises_parse_error(self):
        with patch("requests.post", return_value=soap("<DIDL-Lite")):
            with self.assertRaises(ET.ParseError):
                upnp.find_items("http://h/ctl", "svc", "1")

    def test_directories_include_their_items(self):
        folder = f'<DIDL-Lite {DIDL}><container id="5" parentID="1"><upnp:class>object.container.storageFolder</upnp:class><dc:title>Show</dc:title></container></DIDL-Lite>'
        items = f'<DIDL-Lite {DIDL}><item id="9" parentID="5"><upnp:class>object.item.videoItem</upnp:class><dc:title>Ep</dc:title><res size="1">http://h/9</res></item></DIDL-Lite>'
        with patch("requests.post", side_effect=[soap(folder), soap(items)]):
            folders = upnp.find_directories(self.SERVICE)
        self.assertEqual([f.title for f in folders], ["Show"])
        self.assertEqual([i.id for i in folders[0].items], ["9"])

    def test_non_container_classes_are_ignored(self):
        folder = f'<DIDL-Lite {DIDL}><container id="5" parentID="1"><upnp:class>object.item.other</upnp:class><dc:title>X</dc:title></container></DIDL-Lite>'
        with patch("requests.post", return_value=soap(folder)):
            self.assertEqual(upnp.find_directories(self.SERVICE), [])


class TestBrowsePaging(unittest.TestCase):
    """browse_children() must follow StartingIndex/NumberReturned across pages."""

    SVC = "urn:schemas-upnp-org:service:ContentDirectory:1"

    @staticmethod
    def nodes(n):
        return [
            f'<item id="{i}" parentID="1"><upnp:class>object.item.videoItem</upnp:class>'
            f'<dc:title>T{i}</dc:title><res size="1">http://h/{i}</res></item>'
            for i in range(n)
        ]

    def device(self, count, cap=None, total="exact", counters=True):
        """A fake POST handler over `count` items. cap = most items it returns per reply;
        total = 'exact' | 'unknown' (TotalMatches 0)."""
        from xml.sax.saxutils import escape

        all_nodes, calls = self.nodes(count), []

        def post(url, data, headers, timeout):
            start = int(re.search(r"<StartingIndex>(\d+)", data).group(1))
            asked = int(re.search(r"<RequestedCount>(\d+)", data).group(1))
            calls.append((start, asked))
            limit = min(x for x in (asked or None, cap) if x) if (asked or cap) else None
            page = all_nodes[start:][:limit]
            extra = ""
            if counters:
                extra = f"<NumberReturned>{len(page)}</NumberReturned><TotalMatches>{count if total == 'exact' else 0}</TotalMatches>"
            didl = f"<DIDL-Lite {DIDL}>{''.join(page)}</DIDL-Lite>"
            resp = Mock(status_code=200)
            resp.text = f"<e><body><Result>{escape(didl)}</Result>{extra}</body></e>"
            return resp

        return post, calls

    def browse(self, post, **kw):
        with patch("requests.post", post):
            return [n.get("id") for n in upnp.browse_children("http://h/ctl", self.SVC, "1", **kw)]

    def test_single_page(self):
        post, calls = self.device(3)
        self.assertEqual(self.browse(post, page_size=10), ["0", "1", "2"])
        self.assertEqual(calls, [(0, 10)])

    def test_multiple_pages_in_order_without_duplicates(self):
        post, calls = self.device(7)
        self.assertEqual(self.browse(post, page_size=3), [str(i) for i in range(7)])
        self.assertEqual(calls, [(0, 3), (3, 3), (6, 3)])

    def test_device_that_caps_replies_below_requested_count(self):
        post, calls = self.device(5, cap=2)
        self.assertEqual(self.browse(post, page_size=100), [str(i) for i in range(5)])
        self.assertEqual([c[0] for c in calls], [0, 2, 4])  # advances by NumberReturned, not by page_size

    def test_unknown_total_stops_on_a_short_page(self):
        post, calls = self.device(5, total="unknown")
        self.assertEqual(len(self.browse(post, page_size=3)), 5)
        self.assertEqual(calls, [(0, 3), (3, 3)])

    def test_missing_counters_fall_back_to_counting_nodes(self):
        post, _ = self.device(5, counters=False)
        self.assertEqual(len(self.browse(post, page_size=3)), 5)

    def test_empty_folder(self):
        post, calls = self.device(0)
        self.assertEqual(self.browse(post), [])
        self.assertEqual(len(calls), 1)

    def test_empty_page_ends_listing_even_if_total_is_larger(self):
        post, calls = self.device(0)

        def lying(url, data, headers, timeout):
            resp = post(url, data, headers, timeout)
            resp.text = resp.text.replace("<TotalMatches>0<", "<TotalMatches>50<")
            return resp

        self.assertEqual(self.browse(lying), [])
        self.assertEqual(len(calls), 1)

    def test_runaway_device_is_stopped(self):
        post, _ = self.device(10_000, cap=1)
        with patch.object(upnp, "MAX_BROWSE_PAGES", 5), self.assertRaises(upnp.UpnpError):
            self.browse(post, page_size=1)

if __name__ == "__main__":
    unittest.main()
