"""Live tests against a real Fetch box. Opt-in; read-only unless FETCHTV_LIVE_DOWNLOAD=1.

    FETCHTV_LIVE_TESTS=1        enable this module (required)
    FETCHTV_IP=192.168.1.83     the box (required)
    FETCHTV_PORT=49152          default 49152
    FETCHTV_LIVE_DISCOVERY=1    also test SSDP multicast auto-discovery
    FETCHTV_LIVE_DOWNLOAD=1     also download ONE small recording into a temp dir and verify it
    FETCHTV_LIVE_MAX_MB=300     largest recording the download test may pick (default 300)

Easiest way to run it:  python tests/run_live.py --ip 192.168.1.83

Nothing here modifies the box. The read-only tier only browses and reads the first few KB of
a few streams. Every assertion is on real behaviour: unlike the older integration module,
a failing CLI call fails the test.
"""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse

import requests

import fetchtv_upnp as cli
import helpers.upnp as upnp

IP = os.getenv("FETCHTV_IP")
PORT = int(os.getenv("FETCHTV_PORT", "49152"))
ENABLED = os.getenv("FETCHTV_LIVE_TESTS") == "1" and bool(IP)
SKIP_MSG = "Set FETCHTV_LIVE_TESTS=1 and FETCHTV_IP to run live tests"
DIDL_NS = "{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}"


def info(message):
    print(f"  INFO: {message}", file=sys.__stderr__)


def run_cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main([*args, "--ip", IP, "--port", str(PORT)])
    return code, out.getvalue(), err.getvalue()


def json_cli(*args):
    code, out, err = run_cli(*args, "--json")
    assert code == 0, f"exit code {code}; stderr: {err.strip()[:500]}"
    return json.loads(out)  # also proves stdout is exactly one JSON document


def detect_ts(data):
    """Return (stride, offset) if `data` looks like an MPEG transport stream, else None.

    DLNA "mpeg-tts" may be 188-byte packets or 192-byte packets with a 4-byte timestamp
    prefix (BDAV), so accept either: the sync byte 0x47 must recur on a fixed stride.
    """
    for stride in (188, 192, 204):
        for offset in range(stride):
            positions = range(offset, len(data), stride)
            if len(positions) >= 20 and all(data[p] == 0x47 for p in list(positions)[:20]):
                return stride, offset
    return None


class LiveBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = cli.discover_fetch(IP, PORT)
        if not cls.server:
            raise AssertionError(f"No Fetch box found at {IP}:{PORT} (see stderr output above)")
        cls.api = upnp.get_services(cls.server)
        cls.shows = cli.get_fetch_recordings(cls.server, cli.Options([]))  # list of dicts
        cls.items = [(s["title"], i) for s in cls.shows for i in s["items"]]


@unittest.skipUnless(ENABLED, SKIP_MSG)
class TestLiveReadOnly(LiveBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        gb = sum(i.size for _, i in cls.items) / 1e9
        info(f"{len(cls.shows)} shows, {len(cls.items)} recordings, {gb:.1f} GB advertised")

    # -- device and protocol -------------------------------------------------------------------
    def test_device_description(self):
        resp = requests.get(f"http://{IP}:{PORT}/MediaServer.xml", timeout=5)
        self.assertEqual(resp.status_code, 200)
        root = ET.fromstring(resp.text)
        ns = "{urn:schemas-upnp-org:device-1-0}"
        self.assertEqual(root.findtext(f"./{ns}device/{ns}manufacturerURL"), "http://www.fetch.com/")
        self.assertIn("MediaServer", root.findtext(f"./{ns}device/{ns}deviceType"))
        services = [s.text for s in root.iter(f"{ns}serviceType")]
        self.assertTrue(any("ContentDirectory" in s for s in services), services)

    def test_content_directory_service_is_resolved(self):
        self.assertTrue(self.api["cd_ctr"].startswith(f"http://{IP}:{PORT}/"), self.api)
        self.assertIn("ContentDirectory", self.api["cd_service"])

    def test_wrong_port_is_not_a_fetch_box(self):
        self.assertIsNone(cli.discover_fetch(IP, 9))

    def browse_raw(self, object_id):
        """Browse one container. Asks for everything (RequestedCount=0); if the box rejects
        that, retries the way the tool does (no RequestedCount)."""
        headers = {"Soapaction": f'"{self.api["cd_service"]}#Browse"', "Content-type": 'text/xml;charset="utf-8"'}
        for count in ("<RequestedCount>0</RequestedCount>", ""):
            payload = (
                '<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                f'<u:Browse xmlns:u="{self.api["cd_service"]}"><ObjectID>{object_id}</ObjectID>'
                "<BrowseFlag>BrowseDirectChildren</BrowseFlag><Filter>*</Filter><StartingIndex>0</StartingIndex>"
                f"{count}<SortCriteria></SortCriteria></u:Browse></s:Body></s:Envelope>"
            )
            resp = requests.post(self.api["cd_ctr"], data=payload, headers=headers, timeout=(5, 30))
            if resp.status_code == 200:
                break
            info(f"Browse {object_id} with {count or 'no RequestedCount'} -> HTTP {resp.status_code}")
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        envelope = ET.fromstring(resp.text)
        returned = int(envelope.find(".//NumberReturned").text)
        total = int(envelope.find(".//TotalMatches").text)
        didl = ET.fromstring(envelope.find(".//Result").text or f"<DIDL-Lite xmlns='{DIDL_NS[1:-1]}'/>")
        return didl, returned, total

    def test_root_contains_recordings_folder(self):
        didl, returned, total = self.browse_raw("0")
        titles = [c.findtext("{http://purl.org/dc/elements/1.1/}title") for c in didl.findall(f"{DIDL_NS}container")]
        self.assertIn("Recordings", titles)
        self.assertEqual(returned, total)

    def test_tool_lists_everything_the_box_reports(self):
        # Invariant: the number of shows/items the tool lists equals TotalMatches and childCount.
        # A box that pages its replies (NumberReturned < TotalMatches) is fine as long as the
        # tool follows the pages; that is reported as INFO.
        didl, returned, total = self.browse_raw("0")
        recordings_id = next(
            c.get("id") for c in didl.findall(f"{DIDL_NS}container")
            if c.findtext("{http://purl.org/dc/elements/1.1/}title") == "Recordings"
        )
        shows, returned, total = self.browse_raw(recordings_id)
        problems = []
        if returned != total:
            info(f"box pages its replies: Recordings folder returned {returned} of {total} in one reply")
        if len(self.shows) != total:
            problems.append(f"Recordings folder: box reports {total} shows, tool listed {len(self.shows)}")
        tool_counts = {s["title"]: len(s["items"]) for s in self.shows}
        paged = 0
        for container in shows.findall(f"{DIDL_NS}container"):
            title = container.findtext("{http://purl.org/dc/elements/1.1/}title")
            _, n_ret, n_tot = self.browse_raw(container.get("id"))
            paged += n_ret != n_tot
            child_count = int(container.get("childCount", n_tot))
            if not (n_tot == child_count == tool_counts.get(title)):
                problems.append(f"{title!r}: total={n_tot} childCount={child_count} tool_listed={tool_counts.get(title)}")
        if paged:
            info(f"{paged} show folders were paged by the box in a single reply")
        self.assertEqual(problems, [], "Tool listing differs from what the box reports")

    def test_items_are_well_formed(self):
        problems, seen = [], {}
        for show, item in self.items:
            label = f"{show} / {item.title!r}"
            if not item.title or not str(item.title).strip():
                problems.append(f"{label}: empty title")
            if item.id in seen:
                problems.append(f"{label}: duplicate id {item.id} (also {seen[item.id]})")
            seen[item.id] = label
            host = urlparse(item.url).hostname
            if host != IP:
                problems.append(f"{label}: URL host {host!r} is not {IP}")
            if item.size < 0 or item.duration < 0:
                problems.append(f"{label}: negative size/duration")
        self.assertEqual(problems, [])
        zero = [i.title for _, i in self.items if i.size == 0]
        if zero:
            info(f"{len(zero)} items advertise size 0 (in progress?)")

    # -- media streams (reads only a few KB) ---------------------------------------------------
    def test_streams_look_like_mpeg_ts(self):
        candidates = sorted((i for _, i in self.items if i.size > 0), key=lambda i: i.size)[:3]
        if not candidates:
            self.skipTest("no recordings on the box")
        for item in candidates:
            with self.subTest(item.title), requests.get(item.url, stream=True, timeout=(5, 30)) as resp:
                self.assertEqual(resp.status_code, 200)
                length = int(resp.headers["content-length"])
                if length == cli.MAX_OCTET:
                    info(f"{item.title!r} is currently recording; skipped")
                    continue
                head = b""
                for chunk in resp.iter_content(chunk_size=16 * 1024):  # chunks may be tiny on a real socket
                    head += chunk
                    if len(head) >= 64 * 1024:
                        break
                self.assertIsNotNone(detect_ts(head), f"no MPEG-TS sync pattern in first {len(head)} bytes")
                delta = length - item.size
                info(f"{item.title!r}: content-length={length} advertised={item.size} delta={delta}")

    # -- the command line, end to end ----------------------------------------------------------
    def test_cli_info(self):
        data = json_cli("--info")
        self.assertEqual(data["manufacturerURL"], "http://www.fetch.com/")
        self.assertIn(f"{IP}:{PORT}", data["url"])

    def test_cli_shows_matches_api(self):
        self.assertEqual([s["title"] for s in json_cli("--shows")], [s["title"] for s in self.shows])

    def test_cli_recordings_matches_api(self):
        data = json_cli("--recordings")
        self.assertEqual(sum(len(s["items"]) for s in data), len(self.items))
        for show in data:
            for entry in show["items"]:
                self.assertEqual(set(entry), {"id", "title", "type", "duration", "size", "description"})
                self.assertIn(entry["type"], {"episode", "movie"})

    def test_cli_text_mode_succeeds(self):
        code, out, _ = run_cli("--recordings")
        self.assertEqual(code, 0)
        self.assertIn("List Recordings", out)

    def test_cli_unknown_folder_is_empty_success(self):
        self.assertEqual(json_cli("--recordings", "--folder", "zz-no-such-show-zz"), [])

    def test_cli_folder_exclude_and_title_filters(self):
        if not self.shows:
            self.skipTest("no recordings on the box")
        show = max(self.shows, key=lambda s: len(s["items"]))
        needle = show["title"].lower()
        included = {s["title"] for s in json_cli("--recordings", "--folder", show["title"])}
        excluded = {s["title"] for s in json_cli("--recordings", "--exclude", show["title"])}
        self.assertIn(show["title"], included)
        self.assertTrue(all(needle in t.lower() for t in included))
        self.assertTrue(all(needle not in t.lower() for t in excluded))
        self.assertEqual(len(included) + len(excluded), len(self.shows))
        if show["items"]:
            title = show["items"][0].title
            got = [i["title"] for s in json_cli("--recordings", "--folder", show["title"], "--title", title) for i in s["items"]]
            self.assertIn(title, got)
            self.assertTrue(all(title.lower() in t.lower() for t in got))

    def test_cli_isrecording_runs_and_returns_known_items(self):
        shows = [s for s in self.shows if s["items"]]
        if not shows:
            self.skipTest("no recordings on the box")
        smallest = min(shows, key=lambda s: len(s["items"]))  # keeps the number of probe requests small
        known = {i.id for i in smallest["items"]}
        for show in json_cli("--isrecording", "--folder", smallest["title"]):
            for entry in show["items"]:
                self.assertIn(entry["id"], known)

    def test_cli_new_respects_history(self):
        if len(self.shows) < 2:
            self.skipTest("need at least two shows")
        saved = self.shows[0]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / cli.SAVE_FILE).write_text(json.dumps({"files": {i.id: i.title for i in saved["items"]}}))
            titles = {s["title"] for s in json_cli("--recordings", "--new", "--history-dir", tmp)}
        self.assertNotIn(saved["title"], titles)
        self.assertEqual(titles, {s["title"] for s in self.shows[1:] if s["items"]})

    def test_cli_save_refuses_to_overlap_a_running_save(self):
        from filelock import FileLock

        with tempfile.TemporaryDirectory() as tmp, FileLock(str(Path(tmp) / cli.SAVE_FILE) + ".lock"):
            code, out, _ = run_cli("--recordings", "--folder", "zz-no-such-show-zz", "--save", tmp, "--json")
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(out))


@unittest.skipUnless(ENABLED and os.getenv("FETCHTV_LIVE_DISCOVERY") == "1", "Set FETCHTV_LIVE_DISCOVERY=1 to test SSDP")
class TestLiveDiscovery(unittest.TestCase):
    def test_ssdp_finds_the_box(self):
        locations = upnp.discover_pnp_locations()
        hosts = {urlparse(loc).hostname for loc in locations}
        info(f"SSDP answered by {len(hosts)} devices: {sorted(h for h in hosts if h)}")
        self.assertIn(IP, hosts, "Box did not answer multicast discovery (VPN/Wi-Fi isolation/firewall?)")

    def test_cli_autodiscovery(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--info", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn(IP, json.loads(out.getvalue())["url"])


@unittest.skipUnless(ENABLED and os.getenv("FETCHTV_LIVE_DOWNLOAD") == "1", "Set FETCHTV_LIVE_DOWNLOAD=1 to test a real download")
class TestLiveDownload(LiveBase):
    """Downloads exactly one small recording into a temp dir and verifies it thoroughly."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        max_bytes = int(float(os.getenv("FETCHTV_LIVE_MAX_MB", "300")) * 1e6)
        cls.pick = None
        for show, item in sorted(cls.items, key=lambda x: x[1].size):
            if not 0 < item.size <= max_bytes:
                continue
            # the selection must match exactly one recording, or the CLI would download several
            matches = [i for s, i in cls.items if show.lower() in s.lower() and item.title.lower() in i.title.lower()]
            if len(matches) != 1:
                continue
            with requests.get(item.url, stream=True, timeout=(5, 30)) as resp:
                length = int(resp.headers.get("content-length", 0))
            if length and length != cli.MAX_OCTET:
                cls.pick, cls.length = (show, item), length
                break

    def setUp(self):
        if not self.pick:
            self.skipTest("no completed recording small enough with a unique name")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def save(self):
        show, item = self.pick
        return json_cli("--recordings", "--folder", show, "--title", item.title, "--save", str(self.tmp))

    def test_download_is_complete_valid_and_not_repeated(self):
        show, item = self.pick
        info(f"downloading {show!r} / {item.title!r} ({self.length / 1e6:.1f} MB)")
        started = time.monotonic()
        results = self.save()
        elapsed = time.monotonic() - started

        self.assertEqual(len(results), 1, results)
        self.assertTrue(results[0]["recorded"], results[0])
        target = self.tmp / cli.create_valid_filename(show) / (cli.create_valid_filename(item.title) + ".mpeg")
        self.assertTrue(target.is_file(), f"{target} missing")
        size = target.stat().st_size
        info(f"{size} bytes in {elapsed:.1f}s ({size / 1e6 / max(elapsed, 1e-3):.1f} MB/s); "
             f"content-length={self.length} advertised={item.size} warning={results[0].get('warning')}")

        # integrity: exactly what the box promised, not a silently truncated file
        self.assertEqual(size, self.length, "downloaded size differs from Content-Length")
        self.assertNotIn("warning", results[0], "download needed the 'known issue' fallback")

        # the content is a transport stream with sync bytes all the way through
        with target.open("rb") as f:
            sync = detect_ts(f.read(256 * 1024))
            self.assertIsNotNone(sync, "no MPEG-TS sync pattern at start of file")
            stride, offset = sync
            f.seek(offset)
            good = total = 0
            while block := f.read(stride * 65536):
                packets = block[::stride]
                total += len(packets)
                good += packets.count(0x47)
        self.assertGreater(total, 0)
        self.assertGreaterEqual(good / total, 0.999, f"only {good}/{total} packets in sync")

        # history, hygiene and idempotence
        history = json.loads((self.tmp / cli.SAVE_FILE).read_text())["files"]
        self.assertEqual(history, {item.id: item.title})
        self.assertEqual([p.name for p in self.tmp.rglob("*") if p.name.endswith((".mpeg.lock", ".part"))], [])
        mtime = target.stat().st_mtime_ns
        self.assertEqual(self.save(), [], "second run should find nothing new")
        self.assertEqual(target.stat().st_mtime_ns, mtime)
        listed = {s["title"] for s in json_cli("--recordings", "--new", "--history-dir", str(self.tmp), "--folder", show, "--title", item.title)}
        self.assertEqual(listed, set())


if __name__ == "__main__":
    unittest.main()
