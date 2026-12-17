"""Direct tests for the pieces download_file() is built from."""

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import requests
from urllib3.exceptions import HTTPError as Urllib3Error, IncompleteRead, ProtocolError, ReadTimeoutError

import fetchtv_upnp as cli
from tests.stream_mocks import stream_response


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

def clean_short_end(written, total):
    """What the downloader raises when a stream ends cleanly but short of its Content-Length."""
    return requests.exceptions.ChunkedEncodingError(
        ProtocolError("Connection broken", IncompleteRead(written, total - written)))


class LengthQuirk(unittest.TestCase):
    """The box advertises sizes rounded up to a multiple of 1024, so a complete stream is up to 1023 bytes short."""

    TOTAL = 1_000_448  # a multiple of 1024

    def shortfall(self, missing, err=None):
        written = self.TOTAL - missing
        return cli._length_quirk_shortfall(err or clean_short_end(written, self.TOTAL), self.TOTAL, written)

    def test_a_few_missing_bytes_are_the_known_quirk(self):
        for missing in (1, 76, 108, 168, 1023):  # 76, 108 and 168 were seen on a real box
            self.assertEqual(self.shortfall(missing), missing)

    def test_boundary_is_exclusive(self):
        self.assertIsNotNone(self.shortfall(1023))
        self.assertIsNone(self.shortfall(1024))

    def test_a_big_shortfall_is_a_real_failure(self):
        self.assertIsNone(self.shortfall(500_000))

    def test_other_errors_are_not_the_quirk(self):
        for err in (OSError("x"), ValueError("x"), requests.ConnectionError("x"), requests.Timeout("x"),
                    requests.exceptions.ChunkedEncodingError(),  # no args at all
                    requests.exceptions.ChunkedEncodingError(ProtocolError("reset")),
                    requests.exceptions.ChunkedEncodingError(ProtocolError("Connection broken", ConnectionResetError()))):
            with self.subTest(repr(err)):
                self.assertIsNone(self.shortfall(100, err))

    def test_retryable_errors(self):
        for err in (requests.Timeout(), requests.ConnectionError(), requests.exceptions.ChunkedEncodingError()):
            self.assertTrue(cli._is_retryable(err), err)
        for err in (requests.HTTPError("404"), OSError("disk full"), ValueError("x"), KeyboardInterrupt()):
            self.assertFalse(cli._is_retryable(err), err)


class RealBoxSamples(unittest.TestCase):
    """Sizes seen on a real Fetch box: (Content-Length header, bytes actually sent).

    The header is the real length rounded UP to a multiple of 1024, and the real length is a
    whole number of 188-byte TS packets, so the stream ends 1 to 1023 bytes short.
    """

    SAMPLES = [
        (2556541952, 2556541876), (2649406464, 2649406356), (2599154688, 2599154520),
        (8428544, 8428416), (128809984, 128809892),
    ]

    def test_every_sample_is_accepted_as_complete(self):
        for header, actual in self.SAMPLES:
            with self.subTest(header=header):
                err = clean_short_end(actual, header)
                self.assertEqual(cli._length_quirk_shortfall(err, header, actual), header - actual)


class ReadChunks(unittest.TestCase):
    """_read_chunks() bypasses requests.iter_content(), so it must raise what iter_content() would."""

    @staticmethod
    def response(*items):
        return stream_response(*items, length=1)

    def read(self, *items):
        return list(cli._read_chunks(self.response(*items)))

    def test_yields_each_chunk_until_the_stream_ends(self):
        self.assertEqual(self.read(b"ab", b"cde"), [b"ab", b"cde"])
        self.assertEqual(self.read(), [])

    def test_a_chunk_is_delivered_before_the_stream_error_that_follows_it(self):
        delivered = []
        with self.assertRaises(requests.exceptions.ChunkedEncodingError):
            for chunk in cli._read_chunks(self.response(b"tail", ProtocolError("Connection broken", IncompleteRead(4, 100)))):
                delivered.append(chunk)
        self.assertEqual(delivered, [b"tail"])

    def test_urllib3_errors_become_the_requests_errors_that_are_retried(self):
        cases = [(ProtocolError("reset"), requests.exceptions.ChunkedEncodingError),
                 (ReadTimeoutError(None, None, "Read timed out."), requests.exceptions.ConnectionError),
                 (Urllib3Error("other"), requests.exceptions.ConnectionError)]
        for raised, expected in cases:
            with self.subTest(type(raised).__name__):
                with self.assertRaises(expected) as caught:
                    self.read(raised)
                self.assertTrue(cli._is_retryable(caught.exception))
                self.assertIs(caught.exception.__cause__, raised)

class StreamCompleteness(unittest.TestCase):
    """_copy_stream() never reports a short body as complete, even if urllib3 stayed silent."""

    def copy(self, *chunks, length):
        with tempfile.TemporaryDirectory() as d, cli.PartialDownload(str(Path(d) / "Ep.mpeg")) as out:
            try:
                with redirect_stderr(io.StringIO()):
                    cli._copy_stream(stream_response(*chunks, length=length), out, length)
            finally:
                self.written = out.bytes_written

    def test_a_silent_early_end_is_reported_as_an_incomplete_read(self):
        with self.assertRaises(requests.exceptions.ChunkedEncodingError) as caught:
            self.copy(b"abc", length=1030)
        self.assertTrue(cli._is_incomplete_read(caught.exception))
        self.assertEqual(self.written, 3)


if __name__ == "__main__":
    unittest.main()
