"""A tiny fake Fetch box for end-to-end tests that need real HTTP.

It serves the device description, the ContentDirectory SCPD (taken from the
repo's own fixtures), SOAP Browse replies for a small generated library, and
MPEG-TS-like media streams with optional fault injection.

Run standalone to point the CLI at it:

    python tests/fake_fetch_server.py --port 49199
    python fetchtv_upnp.py --recordings --ip 127.0.0.1 --port 49199
"""

import argparse
import re
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.sax.saxutils import escape

RESPONSES = Path(__file__).parent / "responses"
MAX_OCTET = 4398046510080  # Fetch's "still recording" content-length marker
TS_PACKET = 188

DIDL_NS = (
    'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"'
)


CMS_SCPD = (
    '<scpd xmlns="urn:schemas-upnp-org:service-1-0"><actionList><action>'
    "<name>GetProtocolInfo</name></action></actionList></scpd>"
)


class FakeItem:
    """One recording. `behaviour` selects how its stream is served:

    ok            a normal stream
    kib_rounded   like a real Fetch box: Content-Length (and the listed size) is the real length
                  rounded UP to a multiple of 1024, and the stream ends short of it
    short_header  Content-Length is `header_extra` bytes more than the stream really holds
    recording     the "still recording" Content-Length marker
    live_chunked  unknown Browse size and chunked transfer while recording
    truncate      the connection is closed half way, every time
    flaky_once    ... only on the first request          reset_once   a TCP reset half way, first request only
    stall_once    the stream stalls half way, first request only
    nolength      no Content-Length header               slow         the body trickles out (to be interrupted)
    """

    def __init__(self, item_id, title, packets=400, behaviour="ok", duration="0:00:30", header_extra=100):
        self.id = str(item_id)
        self.title = title
        self.size = packets * TS_PACKET  # the real length of the stream
        self.behaviour = behaviour
        self.header_extra = header_extra
        self.duration = duration
        self.hits = 0

    @property
    def advertised_size(self):
        """The Content-Length header, which is also the size listed by Browse."""
        if self.behaviour == "live_chunked":
            return -1
        if self.behaviour == "kib_rounded":
            return -(-self.size // 1024) * 1024
        if self.behaviour == "short_header":
            return self.size + self.header_extra
        return self.size

    def body(self):
        out = bytearray()
        for n in range(self.size // TS_PACKET):
            out += b"\x47" + bytes((n + i + int(self.id)) % 251 for i in range(TS_PACKET - 1))
        return bytes(out)


def default_library():
    return {
        "Show A": [FakeItem(1001, "S1 E1 - Pilot"), FakeItem(1002, "S1 E2 - Second", packets=800)],
        "Show B": [FakeItem(1101, "Some Movie")],
        'Mum & Dad: The "Show"?': [FakeItem(1201, "S2 E1 - Fish & Chips <live>")],
    }


class FakeFetchServer:
    """Context-manager wrapper: `with FakeFetchServer() as box: box.port`."""

    def __init__(self, library=None, host="127.0.0.1", port=0, page_limit=None):
        self.library = library if library is not None else default_library()
        self.page_limit = page_limit  # cap items per Browse reply (simulates a paging device)
        self.requests = []  # (method, path, ObjectID or None)
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output clean
                pass

            def _send(self, body, ctype="text/xml; charset=utf-8", status=200):
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer._log("GET", self.path, None)
                host = self.headers.get("Host", f"{outer.host}:{outer.port}")
                if self.path == "/MediaServer.xml":
                    xml = (RESPONSES / "fetch_info.xml").read_text()
                    self._send(xml.replace("192.168.1.50", host))
                elif self.path == "/web/cds.xml":
                    self._send((RESPONSES / "fetch_cds.xml").read_text())
                elif self.path == "/web/cms.xml":
                    self._send(CMS_SCPD)
                elif re.fullmatch(r"/web/\d+", self.path):
                    outer._stream(self, self.path.rsplit("/", 1)[1])
                else:
                    self._send("not found", "text/plain", 404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                m = re.search(r"<ObjectID>(.*?)</ObjectID>", body)
                start = re.search(r"<StartingIndex>(\d+)</StartingIndex>", body)
                count = re.search(r"<RequestedCount>(\d+)</RequestedCount>", body)
                object_id = m.group(1) if m else None
                outer._log("POST", self.path, object_id)
                if self.path != "/web/cds_control" or object_id is None:
                    return self._send("bad request", "text/plain", 400)
                host = self.headers.get("Host", f"{outer.host}:{outer.port}")
                self._send(
                    outer._browse(
                        object_id,
                        host,
                        int(start.group(1)) if start else 0,
                        int(count.group(1)) if count else 0,
                    )
                )

        self.host = host
        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()

    def _log(self, method, path, object_id):
        with self._lock:
            self.requests.append((method, path, object_id))

    # -- content -----------------------------------------------------------
    def _folders(self):
        return {name: 10 + i for i, name in enumerate(self.library)}

    def _item(self, item_id):
        for items in self.library.values():
            for item in items:
                if item.id == item_id:
                    return item
        return None

    def _browse(self, object_id, host, start, count):
        folders = self._folders()
        if object_id == "0":
            nodes = [
                self._container(1, 0, "Recordings", len(folders)),
                self._container(2, 0, "Movies", 0),
            ]
        elif object_id == "1":
            nodes = [self._container(fid, 1, name, len(self.library[name])) for name, fid in folders.items()]
        else:
            name = next((n for n, fid in folders.items() if str(fid) == object_id), None)
            nodes = [self._item_xml(i, folders[name], name, host) for i in self.library.get(name, [])]
        total = len(nodes)
        nodes = nodes[start:]
        limits = [x for x in (count, self.page_limit) if x]
        if limits:
            nodes = nodes[: min(limits)]
        didl = f"<DIDL-Lite {DIDL_NS}>{''.join(nodes)}</DIDL-Lite>"
        return (
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            '<u:BrowseResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
            f"<Result>{escape(didl)}</Result><NumberReturned>{len(nodes)}</NumberReturned>"
            f"<TotalMatches>{total}</TotalMatches><UpdateID>1</UpdateID>"
            "</u:BrowseResponse></s:Body></s:Envelope>"
        )

    @staticmethod
    def _container(cid, parent, title, children):
        return (
            f'<container id="{cid}" parentID="{parent}" childCount="{children}" restricted="true" searchable="true">'
            f"<upnp:class>object.container.storageFolder</upnp:class><dc:title>{escape(title)}</dc:title></container>"
        )

    @staticmethod
    def _item_xml(item, parent, show, host):
        return (
            f'<item id="{item.id}" parentID="{parent}" restricted="true">'
            "<upnp:class>object.item.videoItem.movie</upnp:class>"
            f"<dc:title>{escape(item.title)}</dc:title><description>Fake {escape(item.title)}</description>"
            '<res protocolInfo="http-get:*:video/vnd.dlna.mpeg-tts:DLNA.ORG_PN=AVC_TS_MP_HD_AAC;DLNA.ORG_OP=01" '
            f'size="{item.advertised_size}" duration="{item.duration}" parentTaskName="{escape(show, {chr(34): '&quot;'})}">'
            f"http://{host}/web/{item.id}</res></item>"
        )

    def _stream(self, handler, item_id):
        try:
            self._serve_stream(handler, item_id)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client hung up, for example after reading only the headers

    def _serve_stream(self, handler, item_id):
        item = self._item(item_id)
        if item is None:
            return handler._send("not found", "text/plain", 404)
        item.hits += 1
        body = item.body()
        handler.send_response(200)
        handler.send_header("Content-Type", "video/vnd.dlna.mpeg-tts")
        if item.behaviour == "live_chunked":
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"0\r\n\r\n")
            return
        if item.behaviour == "recording":
            handler.send_header("Content-Length", str(MAX_OCTET))
            handler.end_headers()
            return  # no body; the client should not read it
        if item.behaviour != "nolength":
            handler.send_header("Content-Length", str(item.advertised_size))
        handler.end_headers()
        first_hit = item.hits == 1
        if item.behaviour in ("short_header", "kib_rounded"):
            handler.wfile.write(body)  # the whole real stream, then the connection closes short of the header
            handler.close_connection = True
            return
        if item.behaviour == "truncate" or (item.behaviour == "flaky_once" and first_hit):
            handler.wfile.write(body[: len(body) // 2])
            handler.wfile.flush()
            handler.close_connection = True
            return  # drop the connection mid-stream
        if item.behaviour == "reset_once" and first_hit:
            handler.wfile.write(body[: len(body) // 2])
            handler.wfile.flush()
            handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            handler.connection.close()  # closing with linger 0 sends a TCP RST
            handler.close_connection = True
            return
        if item.behaviour == "stall_once" and first_hit:
            handler.wfile.write(body[: len(body) // 2])
            handler.wfile.flush()
            threading.Event().wait(5)  # not time.sleep: tests patch that to skip retry delays
            handler.close_connection = True
            return
        if item.behaviour == "slow":  # trickle the body so a test can interrupt mid-download
            try:
                for i in range(0, len(body), 8192):
                    handler.wfile.write(body[i : i + 8192])
                    handler.wfile.flush()
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client was interrupted - that is the point of this mode
            return
        handler.wfile.write(body)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Run a fake Fetch box")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=49199)
    args = ap.parse_args()
    with FakeFetchServer(host=args.host, port=args.port) as box:
        print(f"Fake Fetch box on http://{args.host}:{box.port}/MediaServer.xml (Ctrl+C to stop)")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
