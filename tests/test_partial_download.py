"""Direct tests for the pieces download_file() is built from."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
from urllib3.exceptions import IncompleteRead, ProtocolError

import fetchtv_upnp as cli


class PartialDownloadContract(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.final = self.dir / "Ep.mpeg"
        self.lock = self.dir / "Ep.mpeg.lock"
        self.marker = self.dir / "Ep.mpeg.err"

    def files(self):
        return sorted(p.name for p in self.dir.iterdir())

    def test_marker_and_lock_exist_from_the_start(self):
        with cli.PartialDownload(str(self.final)):
            self.assertEqual(self.files(), ["Ep.mpeg.err", "Ep.mpeg.lock"])

    def test_complete_publishes_the_data_and_removes_the_marker(self):
        with cli.PartialDownload(str(self.final)) as out:
            out.write(b"abc")
            out.write(b"def")
            out.complete()
        self.assertEqual(self.files(), ["Ep.mpeg"])
        self.assertEqual(self.final.read_bytes(), b"abcdef")

    def test_leaving_without_complete_keeps_data_and_marker(self):
        with cli.PartialDownload(str(self.final)) as out:
            out.write(b"abc")
        self.assertEqual(self.files(), ["Ep.mpeg", "Ep.mpeg.err"])
        self.assertEqual(self.final.read_bytes(), b"abc")

    def test_an_exception_does_not_stop_the_data_being_kept_and_is_not_swallowed(self):
        for exc in (OSError("boom"), KeyboardInterrupt()):
            with self.subTest(type(exc).__name__):
                with self.assertRaises(type(exc)), cli.PartialDownload(str(self.final)) as out:
                    out.write(b"abc")
                    raise exc
                self.assertEqual(self.final.read_bytes(), b"abc")
                self.assertTrue(self.marker.exists())
                self.assertFalse(self.lock.exists())
                self.final.unlink()
                self.marker.unlink()

    def test_nothing_received_leaves_nothing_behind(self):
        with cli.PartialDownload(str(self.final)):
            pass
        self.assertEqual(self.files(), [])

    def test_nothing_received_keeps_a_marker_that_was_already_there(self):
        self.marker.write_bytes(b"")
        self.final.write_bytes(b"earlier partial")
        with cli.PartialDownload(str(self.final)):
            pass
        self.assertEqual(self.files(), ["Ep.mpeg", "Ep.mpeg.err"])
        self.assertEqual(self.final.read_bytes(), b"earlier partial")

    def test_existing_lock_is_left_alone(self):
        self.lock.write_bytes(b"theirs")
        with self.assertRaises(FileExistsError), cli.PartialDownload(str(self.final)):
            self.fail("must not enter")
        self.assertEqual(self.lock.read_bytes(), b"theirs")
        self.assertFalse(self.marker.exists())

    def test_marker_survives_if_publishing_the_data_fails(self):
        # the marker is dropped only AFTER the data is in place, so a failure (or a kill)
        # between the two steps can never leave an unmarked partial file
        with patch("os.replace", side_effect=OSError("locked")), self.assertRaises(OSError):
            with cli.PartialDownload(str(self.final)) as out:
                out.write(b"abc")
                out.complete()
        self.assertTrue(self.marker.exists())

    def test_complete_replaces_an_older_file(self):
        self.final.write_bytes(b"old")
        self.marker.write_bytes(b"")
        with cli.PartialDownload(str(self.final)) as out:
            out.write(b"new")
            out.complete()
        self.assertEqual(self.files(), ["Ep.mpeg"])
        self.assertEqual(self.final.read_bytes(), b"new")


def quirk_error(received, expected=1_000_000):
    return requests.exceptions.ChunkedEncodingError(ProtocolError("Connection broken", IncompleteRead(received, expected)))


def response(received, content_length=1_000_000):
    return SimpleNamespace(raw=SimpleNamespace(tell=lambda: received), headers={"content-length": str(content_length)})


class LengthQuirk(unittest.TestCase):
    TOLERANCE = cli.LENGTH_QUIRK_TOLERANCE

    def check(self, missing):
        return cli._received_before_length_quirk(quirk_error(0), response(1_000_000 - missing))

    def test_a_few_missing_bytes_are_the_known_quirk(self):
        self.assertEqual(self.check(100), 999_900)
        self.assertEqual(self.check(0), 1_000_000)

    def test_boundary_is_exclusive(self):
        self.assertIsNotNone(self.check(self.TOLERANCE - 1))
        self.assertIsNone(self.check(self.TOLERANCE))

    def test_a_big_shortfall_is_a_real_failure(self):
        self.assertIsNone(self.check(500_000))

    def test_other_errors_are_not_the_quirk(self):
        for err in (OSError("x"), ValueError("x"), requests.ConnectionError("x"),
                    requests.exceptions.ChunkedEncodingError(),  # no args at all
                    requests.exceptions.ChunkedEncodingError(ProtocolError("reset"))):
            with self.subTest(repr(err)):
                self.assertIsNone(cli._received_before_length_quirk(err, response(999_999)))

    def test_retryable_errors(self):
        for err in (requests.Timeout(), requests.ConnectionError(), requests.exceptions.ChunkedEncodingError()):
            self.assertTrue(cli._is_retryable(err), err)
        for err in (requests.HTTPError("404"), OSError("disk full"), ValueError("x"), KeyboardInterrupt()):
            self.assertFalse(cli._is_retryable(err), err)


if __name__ == "__main__":
    unittest.main()
