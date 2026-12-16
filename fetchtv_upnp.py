#!/usr/bin/env python3
import argparse
import json
import os
import re
import signal
import sys
import tempfile
import time

from tqdm import tqdm
from pathlib import Path
from pprint import pprint
from xml.etree.ElementTree import ParseError

import requests
from filelock import FileLock

import helpers.upnp as upnp
from urllib3.exceptions import IncompleteRead

SAVE_FILE = "fetchtv_save_list.json"
FETCHTV_PORT = 49152
CONST_LOCK = ".lock"
CONST_ERR = ".err"
CONST_MPEG = ".mpeg"
MAX_FILENAME = 255
MAX_OCTET = 4398046510080
DOWNLOAD_TIMEOUT = (10, 60)  # (connect, read) in seconds: time to connect, time to wait for the next bytes
MAX_ATTEMPTS = 3  # tries per download for transient network errors
CHUNK_SIZE = 8192
LENGTH_QUIRK_TOLERANCE = 4 * 1024  # a stream this many bytes (or fewer) short of Content-Length counts as complete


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
        if self._completed:
            return False
        self._file.close()
        if self.bytes_written == 0:
            os.remove(self.lock)  # nothing received: no partial file worth keeping
            if self._marker_is_ours:
                os.remove(self.marker)
        else:
            os.replace(self.lock, self.filename)  # keep what we have; the marker flags it
        return False  # never swallow the exception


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


def _received_before_length_quirk(err, response):
    """Bytes received if `err` is the known Fetch quirk, otherwise None.

    The box sometimes advertises a Content-Length slightly larger than the stream it sends,
    which surfaces as an IncompleteRead. That is not a failure when only a few KB are missing.
    """
    try:
        if not isinstance(err.args[0].args[1], IncompleteRead):
            return None
    except (IndexError, AttributeError):
        return None  # some other error
    received = int(response.raw.tell())
    missing = int(response.headers.get("content-length")) - received
    return received if missing < LENGTH_QUIRK_TOLERANCE else None


def _copy_stream(response, out, total_length):
    with tqdm(total=total_length, unit="B", unit_scale=True) as bar:
        for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
            if chunk:  # filter out keep-alive new chunks
                out.write(chunk)
                bar.update(len(chunk))


def _download_once(item, filename, json_result):
    """Make one attempt. Returns True when the file is complete and False when the item was
    deliberately skipped (a warning is recorded). Any failure is raised; PartialDownload has
    then already kept the data received so far."""
    with requests.get(item.url, stream=True, timeout=DOWNLOAD_TIMEOUT) as response:
        response.raise_for_status()
        total_length = int(response.headers.get("content-length"))
        if total_length == MAX_OCTET:
            _warn(json_result, "Skipping item it's currently recording")
            return False

        with PartialDownload(filename) as out:
            try:
                _copy_stream(response, out, total_length)
            except (OSError, ValueError) as err:
                received = _received_before_length_quirk(err, response)
                if received is None:
                    raise
                _warn(
                    json_result,
                    f"Handling known issue where content header size {total_length}, "
                    f"doesn't match actual size {received}, continuing...",
                )
            out.complete()
    return True


def download_file(item, filename, json_result):
    """Download item.url to `filename`, retrying transient network errors.

    Returns True if the file was written completely. On False, json_result holds a
    "warning" (skipped on purpose) or an "error". See PartialDownload for the marker files
    left behind by an interrupted or failed download.
    """
    print_item("Writing: [%s] to [%s]" % (item.title, filename))
    if os.path.exists(filename + CONST_LOCK):
        _warn(json_result, "Already writing (lock file exists)")
        return False

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _download_once(item, filename, json_result)
        except FileExistsError:
            _warn(json_result, "Already writing (lock file exists) skipping")
            return False
        except Exception as err:
            if attempt < MAX_ATTEMPTS and _is_retryable(err):
                time.sleep(2 ** (attempt - 1))  # 1s, then 2s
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


def is_recording(item):
    with requests.get(item.url, stream=True, timeout=DOWNLOAD_TIMEOUT) as r:
        r.raise_for_status()
        total_length = int(r.headers.get("content-length", "0"))
        return total_length == MAX_OCTET


def filter_recording_items(options, recordings):
    """
    Process the returned FetchTV recordings and filter the results as per the provided options.
    """
    history = (
        SavedFiles.load(options.save or options.history_dir) if options.new else None
    )
    results = []
    for recording in recordings:
        result = {"title": recording.title, "id": recording.id, "items": []}
        # Skip not matching folders
        if not has_include_folder(recording, options) or has_exclude_folder(
            recording, options
        ):
            continue

        # Process recorded items
        if not options.shows or history:  # Include items
            for item in recording.items:
                # Skip not matching titles
                if (history and history.contains(item)) or not has_title_match(
                    item, options
                ):
                    continue

                # Only include recording item if requested
                if not options.is_recording or is_recording(item):
                    result["items"].append(item)

        if (options.is_recording or history) and not result["items"]:
            continue
        if options.shows:
            result["items"] = []
        results.append(result)
    return results


def discover_fetch(ip=False, port=False):
    print_heading("Starting Discovery")
    try:
        location_urls = (
            upnp.discover_pnp_locations()
            if not ip
            else ["http://%s:%i/MediaServer.xml" % (ip, port)]
        )
        for location in location_urls:
            try:
                locations = upnp.parse_locations([location])
                if locations[0].manufacturerURL == "http://www.fetch.com/":
                    print_heading("Discovery successful", locations[0].url)
                    return locations[0]
            except upnp.UpnpError:
                # Bad location
                pass
    except upnp.UpnpError as err:
        print_error(err)

    print_heading("Discovery failed", "ERROR: Unable to locate Fetch UPNP service")
    return None


def save_recordings(recordings, options):
    root = Path(options.save)
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(root / (SAVE_FILE + CONST_LOCK), timeout=0):
        return save_locked(recordings, root, options.overwrite)


def save_locked(recordings, root, overwrite):
    history = SavedFiles.load(root)
    results = []
    targets = set()
    for show in recordings:
        for item in show["items"]:
            if not overwrite and history.contains(item):
                continue
            result = {"item": create_item(item), "recorded": False}
            results.append(result)
            try:
                show_filename = create_valid_filename(show["title"])
            except ValueError:
                result["warning"] = "Unable to save recording, determined show filename was invalid"
                continue
            directory = root / show_filename
            if directory.is_symlink():
                raise ValueError("Recording directory cannot be a symbolic link")
            directory.mkdir(exist_ok=True)
            try:
                recording_filename = create_valid_filename(item.title)
            except ValueError:
                result["warning"] = "Unable to save recording, determined recording filename was invalid"
                continue
            title = (
                recording_filename.encode()[:245].decode(errors="ignore")
            )
            target = directory / (title + CONST_MPEG)
            if target in targets:
                msg = f"The same filename will already be saved, skipping this recording: {target}"
                result["warning"] = msg
                print_warning(msg)
                continue

            partial_file = directory / (title + CONST_MPEG + CONST_ERR)
            if target.exists() and not overwrite:
                if partial_file.exists():
                    msg = f"Partial file exists, it will be overwritten: {target}"
                    result["warning"] = msg
                    print_warning(msg)
                else:
                    msg = f"File already exists, skipping: {target}"
                    result["warning"] = msg
                    print_warning(msg)
                    continue

            targets.add(target)
            if download_file(item, str(target), result):
                history.add_file(item)
                result["recorded"] = True
    if not results:
        print_item("There is nothing new to record")
    return results


def print_item(param, level=1):
    stream = sys.stderr if Options.INSTANCE and Options.INSTANCE.json else sys.stdout
    print("  " * level + str(param), file=stream)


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


def print_recordings(recordings):
    if Options.INSTANCE and not Options.INSTANCE.json:
        print_heading("List Recordings")
        if not recordings:
            print_warning("No recordings found!", level=1)
        for recording in recordings:
            print_item(recording["title"])
            for item in recording["items"]:
                print_item(f"{item.title} ({item.url})", level=2)
    else:
        output = []
        for recording in recordings:
            items = []
            output.append(
                {"id": recording["id"], "title": recording["title"], "items": items}
            )
            for item in recording["items"]:
                items.append(create_item(item))
        output = json.dumps(output, indent=2, sort_keys=False)
        print(output)
        return output


def print_heading(param, value=""):
    if Options.INSTANCE and Options.INSTANCE.json:
        return
    print(f"[+] {param}: {value}")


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
        port = int(options.port or FETCHTV_PORT)
        if not 1 <= port <= 65535:
            raise ValueError("Invalid port")
        server = discover_fetch(options.ip, port)
        if not server:
            raise upnp.UpnpError("Unable to locate Fetch UPnP service")
        if options.info:
            if options.json:
                print(json.dumps(vars(server)))
            else:
                pprint(vars(server))
        else:
            recordings = get_fetch_recordings(server, options)
            if not options.save:
                print_recordings(recordings)
            else:
                results = save_recordings(recordings, options)
                if options.json:
                    print(json.dumps(results, indent=2))
                if any("error" in result for result in results):
                    return 1
        return 0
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
