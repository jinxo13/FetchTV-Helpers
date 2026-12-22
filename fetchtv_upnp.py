#!/usr/bin/env python3
import argparse
import ipaddress
import json
import os
import re
import signal
import socket
import sys
import tempfile
import time
from dataclasses import dataclass

from tqdm import tqdm
from pathlib import Path
from pprint import pprint
from urllib.parse import urlparse
from xml.etree.ElementTree import ParseError

import requests
from filelock import FileLock

import helpers.upnp as upnp
from urllib3.exceptions import HTTPError as Urllib3Error, IncompleteRead, ProtocolError

SAVE_FILE = "fetchtv_save_list.json"
FETCHTV_PORT = 49152
CONST_LOCK = ".lock"
CONST_ERR = ".err"
CONST_MPEG = ".mpeg"
MAX_FILENAME = 255
MAX_OCTET = 4398046510080
FETCH_MANUFACTURER_URL = "http://www.fetch.com/"  # how a Fetch box describes itself over UPnP
# Defaults for the transfer options (see Transfer): each can be changed with a command line flag.
DOWNLOAD_TIMEOUT = (10, 60)  # (connect, read) in seconds: time to connect, time to wait for the next bytes
MAX_ATTEMPTS = 3  # tries per download for transient network errors
RETRY_WAIT = 1.0  # seconds before the first retry; doubles each time (1s, 2s, 4s ...)
CHUNK_SIZE = 64 * 1024
# The box advertises sizes rounded UP to a multiple of 1024 bytes, so a complete recording can end
# up to 1023 bytes short of its Content-Length. A stream with fewer bytes than this missing counts as complete.
LENGTH_QUIRK_TOLERANCE = 1024


class SavedFiles:
    """Read legacy jsonpickle dictionaries without instantiating their objects."""

    def __init__(self, path, files):
        self.path = path
        self.files = files

    @classmethod
    def load(cls, directory):
        path = Path(directory) / SAVE_FILE
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raw = ""
        if not raw:
            return cls(path, {})
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Invalid recording history")
        files = data.get("_SavedFiles__files", data.get("files"))
        if not isinstance(files, dict) or not all(
            isinstance(v, str) for v in files.values()
        ):
            raise ValueError("Invalid recording history")
        return cls(path, files)

    def add_file(self, item):
        self.files[str(item.id)] = item.title
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete_on_close=False
        ) as tmp:
            json.dump({"files": self.files}, tmp)
            tmp.close()
            os.replace(tmp.name, self.path)

    def contains(self, item):
        return str(item.id) in self.files


def unquote(value):
    return value.strip(chr(34) + chr(39))


def split_list(value):
    return [part.strip() for part in unquote(value).split(",") if part.strip()]


def _number(kind, minimum, inclusive=False):
    """argparse type for a number that must be above (or at least, if inclusive) `minimum`."""

    def parse(text):
        try:
            value = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not a valid {kind.__name__}") from None
        if value < minimum or (value == minimum and not inclusive):
            raise argparse.ArgumentTypeError(f"must be {'at least' if inclusive else 'more than'} {minimum}")
        return value

    return parse


def _ipv4(text):
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an IPv4 address") from None


class Options:
    INSTANCE = None

    def __init__(self, argv):
        parser = argparse.ArgumentParser(
            add_help=False,
            allow_abbrev=False,
            description="Browse and save Fetch TV recordings",
        )
        commands = ("help", "info", "shows", "recordings", "isrecording")
        for name in commands:
            parser.add_argument("--" + name, action="store_true")
        parser.add_argument("-h", dest="help", action="store_true")
        for name in ("ip", "port", "save"):
            parser.add_argument("--" + name, type=unquote)
        for name in ("folder", "exclude", "title"):
            parser.add_argument(
                "--" + name, type=split_list, help="Comma-separated substrings"
            )
        parser.add_argument(
            "--history-dir", default=".", help="Saved history directory for --new"
        )
        parser.add_argument(
            "--new", action="store_true", help="List only unsaved recordings"
        )
        parser.add_argument(
            "--overwrite", action="store_true", help="Replace existing downloads"
        )
        parser.add_argument(
            "--json", action="store_true", help="Output one JSON document"
        )
        # Advanced: each can also be set with the environment variable shown, e.g. in docker compose.
        tuning = parser.add_argument_group("advanced options")
        def env(name):  # an empty variable, such as an unset ${VAR:-} in docker compose, counts as not set
            return os.environ.get(name, "").strip() or None

        tuning.add_argument(
            "--connect-timeout", type=_number(float, 0), metavar="SECONDS",
            default=env("FETCHTV_CONNECT_TIMEOUT"),
            help=f"seconds to open a connection (default {DOWNLOAD_TIMEOUT[0]}; $FETCHTV_CONNECT_TIMEOUT)",
        )
        tuning.add_argument(
            "--read-timeout", type=_number(float, 0), metavar="SECONDS",
            default=env("FETCHTV_READ_TIMEOUT"),
            help=f"seconds to wait for more data before giving up on a stalled download "
            f"(default {DOWNLOAD_TIMEOUT[1]}; $FETCHTV_READ_TIMEOUT)",
        )
        tuning.add_argument(
            "--max-attempts", type=_number(int, 1, inclusive=True), metavar="N",
            default=env("FETCHTV_MAX_ATTEMPTS"),
            help=f"tries per download for network errors "
            f"(default {MAX_ATTEMPTS}; $FETCHTV_MAX_ATTEMPTS)",
        )
        tuning.add_argument(
            "--retry-wait", type=_number(float, 0, inclusive=True), metavar="SECONDS",
            default=env("FETCHTV_RETRY_WAIT"),
            help=f"wait before the first retry, doubling each time (default {RETRY_WAIT:g}; $FETCHTV_RETRY_WAIT)",
        )
        tuning.add_argument(
            "--discovery-timeout", type=_number(float, 0), metavar="SECONDS",
            default=env("FETCHTV_DISCOVERY_TIMEOUT"),
            help=f"seconds to listen for SSDP replies (default {upnp.DISCOVERY_TIMEOUT}; "
            "$FETCHTV_DISCOVERY_TIMEOUT). Not used with --ip",
        )
        tuning.add_argument(
            "--bind", type=_ipv4, metavar="LOCAL_IP", default=env("FETCHTV_BIND"),
            help="local IPv4 address (network adapter) to send the SSDP discovery from. "
            "Auto-detected on Windows. Not used with --ip ($FETCHTV_BIND)",
        )
        # Legacy command flags accepted an ignored value and had fixed precedence.
        args = [
            a.partition("=")[0]
            if a.partition("=")[0] in {"--" + c for c in commands}
            else a
            for a in argv
        ]
        parser.parse_args(args, namespace=self)
        selected = next((c for c in commands if getattr(self, c)), None)
        for name in commands:
            setattr(self, name, name == selected)
        self.is_recording = self.isrecording
        if self.save == "":
            parser.error("--save requires a directory")
        if self.new and self.overwrite:
            parser.error("--new and --overwrite cannot be combined")
        if self.save:
            self.save = os.path.normpath(self.save)
        self.parser = parser
        Options.INSTANCE = self


def create_valid_filename(filename):
    result = filename.strip()
    # Remove special characters
    for c in '<>:"/\\|?*':
        result = result.replace(c, "")
    # Remove whitespace
    for c in "\t ":
        result = result.replace(c, "_")
    result = result.rstrip(". ")
    if not result:
        raise ValueError("Empty or invalid recording name")
    return result.encode()[:MAX_FILENAME].decode(errors="ignore")


@dataclass(frozen=True)
class Transfer:
    """How hard to try when downloading. Built from the command line by from_options()."""

    connect_timeout: float = DOWNLOAD_TIMEOUT[0]  # seconds to open a connection
    read_timeout: float = DOWNLOAD_TIMEOUT[1]  # seconds to wait for the next bytes before giving up
    max_attempts: int = MAX_ATTEMPTS  # tries per download
    retry_wait: float = RETRY_WAIT  # seconds before the first retry; doubles each time

    @property
    def timeout(self):
        return (self.connect_timeout, self.read_timeout)

    @classmethod
    def from_options(cls, options):
        values = {}
        for name in ("connect_timeout", "read_timeout", "max_attempts", "retry_wait"):
            if getattr(options, name, None) is not None:
                values[name] = getattr(options, name)
        return cls(**values)


class PartialDownload:
    """The files behind one download attempt, all beside the final file `filename`:

        <name>.lock  receives the data while the attempt runs
        <name>.err   marker created before the first byte and removed only by complete().
                     While it exists, <name> is incomplete - whatever the cause (an error,
                     Ctrl+C / Ctrl+Break, or the process being killed).

    Use as a context manager. If the block ends without complete() - for any reason,
    including KeyboardInterrupt - whatever was received is kept as <name> and the marker stays.
    FileExistsError from `with` means another writer holds the lock; nothing is touched.
    """

    def __init__(self, filename):
        self.filename = filename
        self.lock = filename + CONST_LOCK
        self.marker = filename + CONST_ERR
        self.bytes_written = 0
        self._file = None
        self._marker_is_ours = False
        self._completed = False

    def __enter__(self):
        self._file = open(self.lock, "xb")
        self._marker_is_ours = not os.path.exists(self.marker)
        open(self.marker, "a").close()  # from here on the file counts as incomplete
        return self

    def write(self, chunk):
        self._file.write(chunk)
        self.bytes_written += len(chunk)

    def complete(self):
        """The download finished: publish the data, then drop the marker (in that order)."""
        self._file.close()
        os.replace(self.lock, self.filename)
        if os.path.exists(self.marker):
            os.remove(self.marker)
        self._completed = True

    def __exit__(self, *exc_info):
        """Keeps or removes the partial file. Returns None: the exception, if any, is never swallowed."""
        if self._completed:
            return
        self._file.close()
        if self.bytes_written == 0:
            os.remove(self.lock)  # nothing received: no partial file worth keeping
            if self._marker_is_ours:
                os.remove(self.marker)
        else:
            os.replace(self.lock, self.filename)  # keep what we have; the marker flags it


def _warn(json_result, msg):
    json_result["warning"] = msg
    print_warning(msg)


def _fail(json_result, err):
    msg = f"Error writing file: {err}"
    print_error(msg, level=2)
    json_result["error"] = msg
    return False


def _is_retryable(err):
    return isinstance(
        err,
        (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError),
    )


def _read_chunks(response):
    """Yield the response body as it arrives.

    This uses read1() instead of iter_content(): when a stream ends short of its Content-Length,
    urllib3 raises IncompleteRead from the read that hits the end, and the bytes of that read
    (up to a whole chunk) are lost with it. read1() hands over whatever has arrived, so every
    byte reaches the file before the error. urllib3 errors become the requests exceptions that
    iter_content() would have raised, so retry handling is unchanged.
    """
    while True:
        try:
            chunk = response.raw.read1(CHUNK_SIZE)
        except ProtocolError as err:  # connection reset, or the stream ended early (IncompleteRead)
            raise requests.exceptions.ChunkedEncodingError(err) from err
        except Urllib3Error as err:  # read timeout and the like
            raise requests.exceptions.ConnectionError(err) from err
        if not chunk:
            return
        yield chunk


def _is_incomplete_read(err):
    """True if the stream ended cleanly but short of its Content-Length, as opposed to a
    connection reset, a timeout or a local write error."""
    cause = err.args[0] if err.args else None
    return isinstance(err, requests.exceptions.ChunkedEncodingError) and any(
        isinstance(arg, IncompleteRead) for arg in getattr(cause, "args", ())
    )


def _length_quirk_shortfall(err, total_length, written):
    """The number of missing bytes if `err` is the known Fetch quirk, otherwise None.

    The box advertises a Content-Length rounded up to a multiple of 1024, so a complete
    stream ends a little short (fewer than 1024 bytes). That is not a failure.
    """
    missing = total_length - written
    if _is_incomplete_read(err) and 0 < missing < LENGTH_QUIRK_TOLERANCE:
        return missing
    return None


def _copy_stream(response, out, total_length):
    with tqdm(total=total_length, unit="B", unit_scale=True) as bar:
        for chunk in _read_chunks(response):
            out.write(chunk)
            bar.update(len(chunk))
    if out.bytes_written < total_length:  # ended early without urllib3 raising: never call that complete
        raise requests.exceptions.ChunkedEncodingError(ProtocolError(
            "Connection broken", IncompleteRead(out.bytes_written, total_length - out.bytes_written)))


def _download_once(item, filename, json_result, transfer):
    """Make one attempt. Returns True when the file is complete and False when the item was
    deliberately skipped (a warning is recorded). Any failure is raised; PartialDownload has
    then already kept the data received so far."""
    with requests.get(item.url, stream=True, timeout=transfer.timeout) as response:
        response.raise_for_status()
        if _active_stream(item, response.headers):
            _warn(json_result, "Skipping item it's currently recording")
            return False

        total_length = int(response.headers.get("content-length"))
        with PartialDownload(filename) as out:
            try:
                _copy_stream(response, out, total_length)
            except (OSError, ValueError) as err:
                if _length_quirk_shortfall(err, total_length, out.bytes_written) is None:
                    raise
                _warn(
                    json_result,
                    f"Handling known issue where content header size {total_length}, "
                    f"doesn't match actual size {out.bytes_written}, continuing...",
                )
            out.complete()
    return True


def download_file(item, filename, json_result, transfer=None):
    """Download item.url to `filename`, retrying transient network errors.

    Returns True if the file was written completely. On False, json_result holds a
    "warning" (skipped on purpose) or an "error". See PartialDownload for the marker files
    left behind by an interrupted or failed download. A retry starts the file again: the
    box's Range answers are not a usable continuation of its normal stream.
    """
    transfer = transfer or Transfer()
    print_item("Writing: [%s] to [%s]" % (item.title, filename))
    if os.path.exists(filename + CONST_LOCK):
        _warn(json_result, "Already writing (lock file exists)")
        return False

    for attempt in range(1, transfer.max_attempts + 1):
        try:
            return _download_once(item, filename, json_result, transfer)
        except FileExistsError:
            _warn(json_result, "Already writing (lock file exists) skipping")
            return False
        except Exception as err:
            if attempt < transfer.max_attempts and _is_retryable(err):
                time.sleep(transfer.retry_wait * 2 ** (attempt - 1))  # e.g. 1s, then 2s
                continue
            return _fail(json_result, err)


def get_fetch_recordings(location, options):
    """
    Return all FetchTV recordings, or only for a particular folder if specified
    """
    api_service = upnp.get_services(location)
    if not api_service:
        raise upnp.UpnpError("No Browse service available")
    base_folders = upnp.find_directories(api_service)
    recording = [folder for folder in base_folders if folder.title == "Recordings"]
    if len(recording) == 0:
        return []
    recordings = upnp.find_directories(api_service, recording[0].id)
    return filter_recording_items(options, recordings)


def has_include_folder(recording, options):
    return not (
        options.folder
        and not next(
            (
                include_folder
                for include_folder in options.folder
                if recording.title.lower().find(include_folder.strip().lower()) != -1
            ),
            False,
        )
    )


def has_exclude_folder(recording, options):
    return options.exclude and next(
        (
            exclude_folder
            for exclude_folder in options.exclude
            if recording.title.lower().find(exclude_folder.strip().lower()) != -1
        ),
        False,
    )


def has_title_match(item, options):
    return not (
        options.title
        and not next(
            (
                include_title
                for include_title in options.title
                if item.title.lower().find(include_title.strip().lower()) != -1
            ),
            False,
        )
    )


def _active_stream(item, headers):
    """Fetch uses either a sentinel length or an unknown-size, chunked stream."""
    length = headers.get("content-length")
    if length is not None:
        return int(length) == MAX_OCTET
    # Finished recordings can also have size -1 in Browse. Check the transport too.
    return headers.get("transfer-encoding", "").strip().lower() == "chunked" and item.size == -1


def is_recording(item, transfer=None):
    with requests.get(item.url, stream=True, timeout=(transfer or Transfer()).timeout) as r:
        r.raise_for_status()
        return _active_stream(item, r.headers)


def filter_recording_items(options, recordings):
    """
    Process the returned FetchTV recordings and filter the results as per the provided options.
    """
    history = (
        SavedFiles.load(options.save or options.history_dir) if options.new else None
    )
    results = []
    for recording in recordings:
        if not has_include_folder(recording, options) or has_exclude_folder(recording, options):
            continue
        items = _wanted_items(recording, options, history)
        if (options.is_recording or history) and not items:
            continue
        results.append({"title": recording.title, "id": recording.id, "items": [] if options.shows else items})
    return results


def _wanted_items(recording, options, history):
    """The folder's items that pass the title, history (--new) and --isrecording filters"""
    if options.shows and not history:
        return []
    items = []
    for item in recording.items:
        if (history and history.contains(item)) or not has_title_match(item, options):
            continue
        if not options.is_recording or is_recording(item, Transfer.from_options(options)):
            items.append(item)
    return items


def _windows_bind_address():
    """Ask the routing table for a likely LAN source without sending a packet."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # documentation address, no DNS or UDP send
            address = ipaddress.IPv4Address(probe.getsockname()[0])
    except (OSError, ValueError):
        return None
    if address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast:
        return None
    return str(address)


class MultipleBoxesError(upnp.UpnpError):
    """Discovery found more than one Fetch box, so the user has to choose; `boxes` holds them all"""

    def __init__(self, boxes):
        self.boxes = boxes
        choices = " or ".join(_address_options(box) for box in boxes)
        super().__init__(f"Found {len(boxes)} Fetch boxes. Choose one with {choices}")


def _address_options(box):
    url = urlparse(box.url)
    return f"--ip {url.hostname} --port {url.port or 80}"


def discover_fetch(ip=False, port=False, discovery_timeout=None, bind=None):
    """Find the Fetch box: by SSDP multicast discovery, or by connecting straight to an IP.

    With an explicit IP no discovery happens: the box's description is fetched from that
    address and checked to be a Fetch box. Returns the server, or None. When a direct
    connection fails, the reason (refused, timeout, not a Fetch box) is printed.
    Raises MultipleBoxesError when discovery finds several boxes, rather than picking one.
    """
    direct = bool(ip)
    target = "%s:%i" % (ip, port)
    reasons = []
    automatic = not direct and not bind and sys.platform == "win32"
    if automatic:
        bind = _windows_bind_address()
        if bind:
            print_heading("Automatic discovery adapter (--bind)", bind)
    boxes = _fetch_boxes(_location_urls(direct, target, discovery_timeout, bind), reasons)
    if not boxes and automatic and bind:
        print_heading("Retrying discovery with the default adapter")
        boxes = _fetch_boxes(_location_urls(False, target, discovery_timeout, None), reasons)
    if len(boxes) > 1:
        raise MultipleBoxesError(boxes)
    if boxes:
        server = boxes[0]
        print_heading("Connected" if direct else "Discovery successful", server.url)
        return server
    if direct:
        for reason in reasons:
            print_error(reason)
        print_heading("Connection failed", f"Unable to connect to a Fetch box at {target}")
    else:
        print_heading("Discovery failed", "Unable to locate Fetch UPnP service")
    return None


def _location_urls(direct, target, discovery_timeout, bind):
    """Where to look for the box's description: the given address, or what SSDP discovery finds"""
    if direct:
        print_heading("Connecting directly (no discovery)", target)
        return ["http://%s/MediaServer.xml" % target]  # UPnP devices only serve plain HTTP
    print_heading("Discovering Fetch box (SSDP multicast)")
    try:
        return upnp.discover_pnp_locations(discovery_timeout, bind)
    except upnp.UpnpError as err:
        print_error(err)
        return []


def _fetch_boxes(location_urls, reasons):
    """The Fetch boxes among the locations; why each other location is not one goes into reasons.

    A box that advertises several descriptions counts once, by its address, and its media
    server description is the one used.
    """
    boxes = {}
    for location in sorted(location_urls):
        try:
            locations = upnp.parse_locations([location])
        except (upnp.UpnpError, requests.RequestException) as err:
            reasons.append(str(err))  # a bad location; keep looking
            continue
        if locations and locations[0].manufacturer_url == FETCH_MANUFACTURER_URL:
            host = urlparse(location).hostname
            if host not in boxes or ":MediaServer:" in (locations[0].device_type or ""):
                boxes[host] = locations[0]
        elif locations:
            reasons.append(f"{location} is not a Fetch TV box")
    return list(boxes.values())


def save_recordings(recordings, options):
    root = Path(options.save)
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(root / (SAVE_FILE + CONST_LOCK), timeout=0):
        return save_locked(recordings, root, options.overwrite, Transfer.from_options(options))


def save_locked(recordings, root, overwrite, transfer=None):
    transfer = transfer or Transfer()
    history = SavedFiles.load(root)
    results = []
    targets = set()
    for show in recordings:
        for item in show["items"]:
            if not overwrite and history.contains(item):
                continue
            result = {"item": create_item(item), "recorded": False}
            results.append(result)
            target = _target_for(show, item, root, overwrite, targets, result)
            if target is None:
                continue
            targets.add(target)
            if download_file(item, str(target), result, transfer):
                history.add_file(item)
                result["recorded"] = True
    if not results:
        print_item("There is nothing new to record")
    return results


def _target_for(show, item, root, overwrite, targets, result):
    """The file to save an item to, or None (with a warning in result) when it is not to be saved"""
    try:
        show_filename = create_valid_filename(show["title"])
    except ValueError:
        result["warning"] = "Unable to save recording, determined show filename was invalid"
        return None
    directory = root / show_filename
    if directory.is_symlink():
        raise ValueError("Recording directory cannot be a symbolic link")
    directory.mkdir(exist_ok=True)
    try:
        recording_filename = create_valid_filename(item.title)
    except ValueError:
        result["warning"] = "Unable to save recording, determined recording filename was invalid"
        return None
    title = recording_filename.encode()[:245].decode(errors="ignore")
    target = directory / (title + CONST_MPEG)
    if target in targets:
        _warn(result, f"The same filename will already be saved, skipping this recording: {target}")
        return None
    if target.exists() and not overwrite:
        if not (directory / (title + CONST_MPEG + CONST_ERR)).exists():
            _warn(result, f"File already exists, skipping: {target}")
            return None
        _warn(result, f"Partial file exists, it will be overwritten: {target}")
    return target


def _text_stream():
    """Human-readable text goes to stdout, or to stderr in --json mode so stdout stays one JSON document."""
    return sys.stderr if Options.INSTANCE and Options.INSTANCE.json else sys.stdout


def print_item(param, level=1):
    print("  " * level + str(param), file=_text_stream())


def print_warning(param, level=2):
    print_item(f"Warning: {param}", level)


def print_error(param, level=2):
    print("  " * level + f"Error: {param}", file=sys.stderr)


def create_item(item):
    item_type = "episode" if re.match(r"^S\d+ E\d+", item.title) else "movie"
    return {
        "id": item.id,
        "title": item.title,
        "type": item_type,
        "duration": item.duration,
        "size": item.size,
        "description": item.description,
    }


def _format_size(total):
    if total < 1000:
        return f"{total} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        total /= 1000
        if total < 1000 or unit == "PB":
            return f"{total:,.2f} {unit}"


def _recording_summary(recordings):
    count = total = unknown = 0
    for recording in recordings:
        for item in recording["items"]:
            count += 1
            if 0 < item.size < MAX_OCTET:
                total += item.size
            else:
                unknown += 1
    return {
        "recordings": count,
        "shows": sum(bool(group["items"]) for group in recordings),
        "total_bytes": total,
        "total_size": _format_size(total),
        "unknown_sizes": unknown,
    }


def _summary_text(summary):
    count = summary["recordings"]
    unknown = summary["unknown_sizes"]
    size = summary["total_size"]
    label = "recording" if count == 1 else "recordings"
    if unknown:
        return f"{count:,} {label}, known size {size} ({unknown:,} with unknown size)"
    return f"{count:,} {label}, estimated total {size}"


def print_recordings(recordings):
    if Options.INSTANCE and not Options.INSTANCE.json:
        print_heading("List Recordings")
        if not recordings:
            print_warning("No recordings found!", level=1)
        for recording in recordings:
            print_item(recording["title"])
            for item in recording["items"]:
                print_item(f"{item.title} ({item.url})", level=2)
        if not Options.INSTANCE.shows:
            print_heading("Summary", _summary_text(_recording_summary(recordings)))
    else:
        output = []
        for recording in recordings:
            items = []
            output.append(
                {"id": recording["id"], "title": recording["title"], "items": items}
            )
            for item in recording["items"]:
                items.append(create_item(item))
        if Options.INSTANCE and Options.INSTANCE.recordings and not Options.INSTANCE.shows:
            output = {"summary": _recording_summary(recordings), "recordings": output}
        output = json.dumps(output, indent=2, sort_keys=False)
        print(output)
        return output


def print_heading(param, value=""):
    print(f"[+] {param}: {value}", file=_text_stream())


def install_interrupt_handlers():
    """Make Ctrl+Break (Windows) and SIGTERM (docker stop, kill) behave like Ctrl+C.

    Python only turns Ctrl+C into KeyboardInterrupt. Ctrl+Break (SIGBREAK) and SIGTERM
    otherwise end the process immediately, without running any finally/cleanup code, which
    would leave a half-written download and a stale .lock file behind.
    """
    for name in ("SIGBREAK", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, signal.default_int_handler)
        except (ValueError, OSError):  # not the main thread, or unsupported here
            pass


def _print_info(info, options):
    if options.json:
        print(json.dumps(info))
    else:
        pprint(info)


def _run(options):
    """Carry out the chosen command; returns the exit status"""
    port = int(options.port or FETCHTV_PORT)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    try:
        server = discover_fetch(options.ip, port, options.discovery_timeout, options.bind)
    except MultipleBoxesError as err:
        if not options.info:
            raise
        print_heading("Fetch boxes found", len(err.boxes))
        _print_info([box.info() for box in err.boxes], options)
        return 0
    if not server:
        raise upnp.UpnpError(
            f"Unable to connect to a Fetch box at {options.ip}:{port}"
            if options.ip
            else "Unable to locate Fetch UPnP service"
        )
    if options.info:
        _print_info(server.info(), options)
        return 0
    recordings = get_fetch_recordings(server, options)
    if not options.save:
        print_recordings(recordings)
        return 0
    results = save_recordings(recordings, options)
    if options.json:
        print(json.dumps(results, indent=2))
    return 1 if any("error" in result for result in results) else 0


def main(argv=None):
    if argv is None:  # a real command line run, not a test or an embedding program
        install_interrupt_handlers()
    options = Options(sys.argv[1:] if argv is None else argv)
    if options.help:
        options.parser.print_help()
        return 0
    if not (
        options.info or options.recordings or options.shows or options.is_recording
    ):
        options.parser.error("Choose --info, --recordings, --shows or --isrecording")
    try:
        return _run(options)
    except KeyboardInterrupt:
        print_error("Interrupted")
        if options.json:
            print(json.dumps({"error": "interrupted"}))
        return 130
    except (OSError, ValueError, ParseError, upnp.UpnpError) as exc:
        print_error(exc)
        if options.json:
            print(json.dumps({"error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
