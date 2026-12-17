import socket
import time
import xml.etree.ElementTree as ElementTree
from urllib.parse import urlparse

import requests

DISCOVERY_TIMEOUT = 3
REQUEST_TIMEOUT = 5
NO_NUMBER_DEFAULT = ""
BROWSE_PAGE_SIZE = 200   # items requested per Browse call
MAX_BROWSE_PAGES = 1000  # safety stop against a device that never ends the listing

class UpnpError(Exception):
    def __init__(self, msg):
        super().__init__(msg)


class Location:
    BASE_PATH = (
        "./{urn:schemas-upnp-org:device-1-0}device/{urn:schemas-upnp-org:device-1-0}"
    )

    def __init__(self, url, xml):
        self.url = url
        self.device_type = get_xml_text(xml, Location.BASE_PATH + "deviceType")
        self.friendly_name = get_xml_text(xml, Location.BASE_PATH + "friendlyName")
        self.manufacturer = get_xml_text(xml, Location.BASE_PATH + "manufacturer")
        self.manufacturer_url = get_xml_text(xml, Location.BASE_PATH + "manufacturerURL")
        self.model_description = get_xml_text(xml, Location.BASE_PATH + "modelDescription")
        self.model_name = get_xml_text(xml, Location.BASE_PATH + "modelName")
        self.model_number = get_xml_text(xml, Location.BASE_PATH + "modelNumber")

    def info(self):
        """The device description under its UPnP element names (the --info output)"""
        return {
            "url": self.url,
            "deviceType": self.device_type,
            "friendlyName": self.friendly_name,
            "manufacturer": self.manufacturer,
            "manufacturerURL": self.manufacturer_url,
            "modelDescription": self.model_description,
            "modelName": self.model_name,
            "modelNumber": self.model_number,
        }


class Folder:
    def __init__(self, xml):
        self.title = xml.find("./{http://purl.org/dc/elements/1.1/}title").text or ""
        self.id = get_xml_attr(xml, "id", NO_NUMBER_DEFAULT)
        self.parent_id = get_xml_attr(xml, "parentID", NO_NUMBER_DEFAULT)
        self.items = []

    def add_items(self, items):
        self.items = list(items)


class Item:
    def __init__(self, xml):
        self.type = xml.find("./{urn:schemas-upnp-org:metadata-1-0/upnp/}class").text
        self.title = xml.find("./{http://purl.org/dc/elements/1.1/}title").text
        self.id = get_xml_attr(xml, "id", NO_NUMBER_DEFAULT)
        self.parent_id = get_xml_attr(xml, "parentID", NO_NUMBER_DEFAULT)
        self.description = xml.find(
            "./{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}description"
        )
        self.description = self.description.text if self.description is not None else ""
        res = xml.find("./{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}res")
        self.url = res.text
        self.size = int(get_xml_attr(res, "size", "0"))
        self.duration = ts_to_seconds(get_xml_attr(res, "duration", "0"))
        self.parent_name = get_xml_attr(res, "parentTaskName")


def ts_to_seconds(ts):
    """
    Convert timestamp in the form 00:00:00 to seconds.
    e.g. 00:31:27 = 1887 seconds
    """
    seconds = 0
    for val in ts.split(":"):
        seconds = seconds * 60 + float(val)
    return seconds


def get_xml_attr(xml, name, default=""):
    """
    Return an attribute value if it exists, if not return the default value
    """
    return xml.attrib[name] if name in xml.attrib.keys() else default


def location_header(response):
    """The Location header of an SSDP response, or None"""
    for line in response.split("\r\n"):
        name, separator, value = line.partition(":")
        if separator and name.strip().lower() == "location" and value.strip():
            return value.strip()
    return None


def discover_pnp_locations(timeout=None, bind=None):
    """
    Send a multicast message tell all the pnp services that we are looking
    For them. Keep listening for responses for up to three seconds. Parse the URL out of the
    'location' field in the HTTP header and store for later analysis.

    @param timeout seconds to listen (default DISCOVERY_TIMEOUT)
    @param bind local IPv4 address of the network adapter to use (default: the system's choice)
    @return the set of advertised upnp locations
    """
    locations = set()
    ssdp_discover = (
        "M-SEARCH * HTTP/1.1\r\n"
        + "HOST: 239.255.255.250:1900\r\n"
        + 'MAN: "ssdp:discover"\r\n'
        + "MX: 1\r\n"
        + "ST: ssdp:all\r\n"
        + "\r\n"
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if bind:
            sock.bind((bind, 0))  # replies come back to this adapter
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(bind))
        sock.sendto(ssdp_discover.encode("ASCII"), ("239.255.255.250", 1900))
        deadline = time.monotonic() + (DISCOVERY_TIMEOUT if timeout is None else timeout)
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            data = sock.recvfrom(1024)[0]  # buffer size is 1024 bytes
            location = location_header(data.decode("ASCII", errors="replace"))
            if location:
                locations.add(location)
        return locations
    except socket.timeout:
        return locations
    except socket.error as err:
        raise UpnpError(msg=f"A socket error occurred, Error: {err}")
    finally:
        sock.close()


def get_xml_text(xml, xml_name, default=""):
    """
    Return the text value if it exists, if not return the default value
    """
    try:
        return xml.find(xml_name).text
    except AttributeError:
        return default


def parse_locations(locations):
    """
    Loads the XML at each location and prints out the API along with some other
    interesting data.

    @param locations a collection of URLs
    @return igd_ctr (the control address) and igd_service (the service type)
    """
    result = []
    if len(locations) > 0:
        for location in locations:
            try:
                resp = requests.get(location, timeout=REQUEST_TIMEOUT)
                try:
                    xml_root = ElementTree.fromstring(resp.text)
                except ElementTree.ParseError as err:
                    raise UpnpError(
                        msg=f"XML Parsing failed for location {location}, Error: {err.msg}"
                    )

                loc = Location(location, xml_root)
                result.append(loc)

            except requests.exceptions.ConnectionError as err:
                raise UpnpError(
                    msg=f"Connection Error, could not load {location}, Error: {err}"
                )
            except requests.exceptions.ReadTimeout:
                raise UpnpError(msg=f"Timeout reading from {location}")
    return result


def get_services(location):
    parsed = urlparse(location.url)
    resp = requests.get(location.url, timeout=REQUEST_TIMEOUT)
    try:
        xml_root = ElementTree.fromstring(resp.text)
    except ElementTree.ParseError as err:
        raise UpnpError(
            msg=f"XML parsing failed for location: {location}, Error: {err.msg}"
        )

    result = {}

    services = xml_root.findall(".//*{urn:schemas-upnp-org:device-1-0}serviceList/")
    for service in services:
        # Add a lead in '/' if it doesn't exist
        scp = service.find("./{urn:schemas-upnp-org:device-1-0}SCPDURL").text
        if scp[0] != "/":
            scp = "/" + scp
        service_url = parsed.scheme + "://" + parsed.netloc + scp

        # read in the SCP XML
        resp = requests.get(service_url, timeout=REQUEST_TIMEOUT)
        service_xml = ElementTree.fromstring(resp.text)

        actions = service_xml.findall(".//*{urn:schemas-upnp-org:service-1-0}action")
        for action in actions:
            if action.find("./{urn:schemas-upnp-org:service-1-0}name").text == "Browse":
                result["service_url"] = service_url
                result["cd_ctr"] = (
                    parsed.scheme
                    + "://"
                    + parsed.netloc
                    + service.find("./{urn:schemas-upnp-org:device-1-0}controlURL").text
                )
                result["cd_service"] = service.find(
                    "./{urn:schemas-upnp-org:device-1-0}serviceType"
                ).text
                break
    return result


def _browse_page(p_url, p_service, object_id, start, count):
    """Send one Browse request; return (child elements, NumberReturned, TotalMatches)."""
    payload = f'''
            <?xml version="1.0" encoding="utf-8" standalone="yes"?>
            <s:Envelope s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">
            <s:Body>
            <u:Browse xmlns:u="{p_service}">
            <ObjectID>{object_id}</ObjectID>
            <BrowseFlag>BrowseDirectChildren</BrowseFlag>
            <Filter>*</Filter>
            <StartingIndex>{start}</StartingIndex>
            <RequestedCount>{count}</RequestedCount>
            <SortCriteria></SortCriteria>
            </u:Browse>
            </s:Body>
            </s:Envelope>
            '''
    soap_action_header = {
        "Soapaction": f'"{p_service}#Browse"',
        "Content-type": 'text/xml;charset="utf-8"',
    }
    resp = requests.post(p_url, data=payload, headers=soap_action_header, timeout=(5, 30))
    if resp.status_code != 200:
        raise UpnpError(msg=f"Request failed with status: {resp.status_code}")

    envelope = ElementTree.fromstring(resp.text)
    returned = _int_or_none(envelope.find(".//NumberReturned"))
    total = _int_or_none(envelope.find(".//TotalMatches"))
    didl = envelope.find(".//*Result").text
    if not didl:
        return [], returned, total
    return list(ElementTree.fromstring(didl)), returned, total


def _int_or_none(element):
    try:
        return int(element.text)
    except (AttributeError, TypeError, ValueError):
        return None


def browse_children(p_url, p_service, object_id, page_size=BROWSE_PAGE_SIZE):
    """Return every direct child of a container, requesting further pages as needed."""
    children = []
    start = 0
    for _ in range(MAX_BROWSE_PAGES):
        page, returned, total = _browse_page(p_url, p_service, object_id, start, page_size)
        if returned is None:            # device didn't report it: count what we got
            returned = len(page)
        children.extend(page)
        start += returned               # advance by what was returned, not what was asked
        if returned == 0:
            break
        if total:                       # known total (0 means "unknown" in UPnP)
            if start >= total:
                break
        elif returned < page_size:      # unknown total: a short page is the last one
            break
    else:
        raise UpnpError(msg=f"Browse of {object_id} did not finish after {MAX_BROWSE_PAGES} pages")
    return children


def find_directories(api_service, object_id="0"):
    p_url, p_service = api_service["cd_ctr"], api_service["cd_service"]
    result = []
    for container in browse_children(p_url, p_service, object_id):
        if container.tag != "{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}container":
            continue
        if container.find("./{urn:schemas-upnp-org:metadata-1-0/upnp/}class").text.find("object.container") > -1:
            folder = Folder(container)
            result.append(folder)
            folder.add_items(find_items(p_url, p_service, container.attrib["id"]))
    return result


def find_items(p_url, p_service, object_id):
    return [
        Item(node)
        for node in browse_children(p_url, p_service, object_id)
        if node.tag == "{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}item"
    ]