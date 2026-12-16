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
    def __init__(self, item_id, title, packets=400, behaviour="ok", duration="0:00:30"):
        self.id = str(item_id)
        self.title = title
        self.size = packets * TS_PACKET
        self.behaviour = behaviour  # ok | recording | truncate | flaky_once | nolength | slow | short_header
        self.duration = duration
        self.hits = 0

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
                    self._send(xml.replace("192.168.1.147", host))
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
            f'size="{item.size}" duration="{item.duration}" parentTaskName="{escape(show, {chr(34): '&quot;'})}">'
            f"http://{host}/web/{item.id}</res></item>"
        )

    def _stream(self, handler, item_id):
        item = self._item(item_id)
        if item is None:
            return handler._send("not found", "text/plain", 404)
        item.hits += 1
        body = item.body()
        handler.send_response(200)
        handler.send_header("Content-Type", "video/vnd.dlna.mpeg-tts")
        if item.behaviour == "recording":
            handler.send_header("Content-Length", str(MAX_OCTET))
            handler.end_headers()
            return  # no body; the client should not read it
        if item.behaviour == "short_header":  # advertises 100 bytes more than it sends (a Fetch quirk)
            handler.send_header("Content-Length", str(len(body) + 100))
        elif item.behaviour != "nolength":
            handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if item.behaviour == "short_header":
            handler.wfile.write(body)
            handler.close_connection = True
            return
        if item.behaviour == "truncate" or (item.behaviour == "flaky_once" and item.hits == 1):
            handler.wfile.write(body[: len(body) // 2])
            handler.wfile.flush()
            handler.close_connection = True
            return  # drop the connection mid-stream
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
