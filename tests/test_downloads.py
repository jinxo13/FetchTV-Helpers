import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from filelock import FileLock

import fetchtv_upnp as cli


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
        response = MagicMock(status_code=200, headers={"content-length": str(length)})
        response.__enter__.return_value = response

        def stream(chunk_size):
            for chunk in chunks:
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk

        response.iter_content.side_effect = stream
        return response

    def save(self, *args, status=0):
        with redirect_stdout(io.StringIO()) as output:
            code = cli.main(["--recordings", "--save", str(self.root), "--json", *args])
        self.assertEqual(code, status)
        return json.loads(output.getvalue())

    def test_short_read_does_not_replace_or_mark_saved(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"previous")
        self.get.return_value = self.reply(b"abc")
        self.assertIn("error", self.save("--overwrite", status=1)[0])
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.target.read_bytes(), b"previous")
        self.assertFalse(self.history.exists())
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_retry_and_skip(self):
        self.get.side_effect = [
            self.reply(b"abc", requests.exceptions.ChunkedEncodingError()),
            self.reply(b"0123456789"),
        ]
        self.assertTrue(self.save()[0]["recorded"])
        self.assertEqual(self.target.read_bytes(), b"0123456789")
        self.assertEqual(self.save(), [])
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(self.get.call_args.kwargs["timeout"], (5, 60))

    def test_invalid_history_preserved(self):
        self.history.write_text("{")
        self.assertIn("error", self.save(status=1))
        self.assertEqual(self.history.read_text(), "{")
        self.get.assert_not_called()

    def test_legacy_history_and_new_filter(self):
        self.history.write_text(
            json.dumps(
                {
                    "py/object": "__main__.SavedFiles",
                    "_SavedFiles__files": {"1": "Episode"},
                }
            )
        )
        options = cli.Options(["--new", "--history-dir", str(self.root)])
        folder = SimpleNamespace(title="Show", id="5", items=[self.item])
        self.assertEqual(cli.filter_recording_items(options, [folder]), [])
        self.assertEqual(self.save(), [])
        self.item.id = "2"
        self.assertEqual(len(cli.filter_recording_items(options, [folder])), 1)
        self.get.return_value = self.reply(b"0123456789")
        self.save()
        self.assertEqual(
            json.loads(self.history.read_text()),
            {"files": {"1": "Episode", "2": "Episode"}},
        )

    def test_concurrent_writer(self):
        with FileLock(str(self.history) + ".lock"):
            self.assertIn("error", self.save(status=1))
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
        self.assertIn("error", self.save(status=1)[0])
        self.assertEqual(self.target.read_bytes(), b"original")
        self.get.assert_not_called()

    def test_active_recording(self):
        self.get.return_value = self.reply(length=cli.MAX_OCTET)
        self.assertIn("warning", self.save()[0])
        self.assertFalse(self.history.exists())
