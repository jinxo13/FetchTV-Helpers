"""Offline tests for helpers/upnp.py: parsing, SSDP discovery and SOAP browsing."""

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
        self.assertEqual(loc.manufacturerURL, "http://www.fetch.com/")
        self.assertEqual(loc.deviceType, "urn:schemas-upnp-org:device:MediaServer:1")

    def test_location_with_missing_fields_uses_blank_strings(self):
        loc = upnp.Location("u", ET.fromstring('<root xmlns="urn:schemas-upnp-org:device-1-0"><device/></root>'))
        self.assertEqual((loc.friendlyName, loc.manufacturerURL), ("", ""))

    def test_item_fields(self):
        item = upnp.Item(item_xml())
        self.assertEqual((item.id, item.parent_id, item.size, item.duration), ("7", "3", 10, 5))
        self.assertEqual((item.title, item.description, item.url, item.parent_name), ("T", "d", "http://h/web/7", "Show"))

    def test_item_without_description_is_blank(self):
        self.assertEqual(upnp.Item(item_xml(description="")).description, "")

    def test_item_without_duration_is_zero(self):
        self.assertEqual(upnp.Item(item_xml('size="10"')).duration, 0)

    def test_folder_fields(self):
        c = ET.fromstring(f'<container {DIDL} id="61" parentID="1"><dc:title>2 Broke Girls</dc:title></container>')
        folder = upnp.Folder(c)
        self.assertEqual((folder.title, folder.id, folder.parent_id, folder.items), ("2 Broke Girls", "61", "1", []))

    def test_item_without_size_attribute_is_tolerated(self):
        # BUG: int("") raises ValueError, which aborts the whole listing for one odd item.
        upnp.Item(item_xml('duration="0:00:05"'))

    def test_folder_without_title_text_is_tolerated(self):
        # BUG: an empty <dc:title/> gives title=None and crashes later (.lower()/.strip()).
        c = ET.fromstring(f'<container {DIDL} id="1" parentID="0"><dc:title/></container>')
        self.assertIsInstance(upnp.Folder(c).title, str)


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
        self.assertEqual(result[0].friendlyName, "STB 192.168.1.147")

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
        return Mock(url="http://192.168.1.83:49152/MediaServer.xml")

    def test_finds_browse_service(self):
        responses = {
            "/MediaServer.xml": (RESPONSES / "fetch_info.xml").read_text(),
            "/web/cds.xml": (RESPONSES / "fetch_cds.xml").read_text(),
            "/web/cms.xml": '<scpd xmlns="urn:schemas-upnp-org:service-1-0"><actionList/></scpd>',
        }
        with patch("requests.get", side_effect=lambda url, timeout: Mock(text=responses[url.split("49152")[1]])):
            result = upnp.get_services(self.location())
        self.assertEqual(result["cd_ctr"], "http://192.168.1.83:49152/web/cds_control")
        self.assertEqual(result["cd_service"], "urn:schemas-upnp-org:service:ContentDirectory:1")
        self.assertTrue(result["service_url"].endswith("/web/cds.xml"))

    def test_no_browse_action_gives_empty_result(self):
        device = (RESPONSES / "fetch_info.xml").read_text()
        scpd = '<scpd xmlns="urn:schemas-upnp-org:service-1-0"><actionList><action><name>Other</name></action></actionList></scpd>'
        with patch("requests.get", side_effect=[Mock(text=device), Mock(text=scpd), Mock(text=scpd)]):
            self.assertEqual(upnp.get_services(self.location()), {})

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


if __name__ == "__main__":
    unittest.main()
