import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

import fetchtv_upnp as cli
from tests.stream_mocks import stream_response


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.item = SimpleNamespace(
            id="1",
            title="Episode",
            url="http://test.invalid/",
            duration=60,
            description="",
            size=10,
        )
        self.target = self.root / "Show" / "Episode.mpeg"
        self.history = self.root / cli.SAVE_FILE
        self.enterContext(patch.object(cli, "discover_fetch", return_value=True))
        self.enterContext(
            patch.object(
                cli,
                "get_fetch_recordings",
                return_value=[{"title": "Show", "items": [self.item]}],
            )
        )
        self.get = self.enterContext(patch("requests.get"))
        self.enterContext(patch("time.sleep"))

    def reply(self, *chunks, length=10):
        return stream_response(*chunks, length=length)

    def save(self, *args, status=0):
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["--recordings", "--save", str(self.root), "--json", *args])
        self.assertEqual(code, status)
        return json.loads(output.getvalue())

    def test_retry_and_skip(self):
        self.get.side_effect = [
            self.reply(b"abc", requests.exceptions.ChunkedEncodingError()),
            self.reply(b"0123456789"),
        ]
        self.assertTrue(self.save()[0]["recorded"])
        self.assertEqual(self.target.read_bytes(), b"0123456789")
        self.assertEqual(self.save(), [])
        self.assertEqual(self.get.call_count, 2)

    def test_invalid_history_preserved(self):
        self.history.write_text("{")
        self.assertIn("error", self.save(status=1))
        self.assertEqual(self.history.read_text(), "{")
        self.get.assert_not_called()

    def test_missing_length(self):
        response = self.reply()
        response.headers = {}
        self.get.return_value = response
        self.assertIn("error", self.save(status=1)[0])
        self.assertFalse(self.target.exists())

    def test_existing_file_without_history(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"original")
        self.assertIn("warning", self.save()[0])
        self.assertEqual(self.target.read_bytes(), b"original")
        self.get.assert_not_called()
