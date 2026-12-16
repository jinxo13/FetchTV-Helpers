"""End-to-end tests: the real CLI, real `requests`, real files, against a fake Fetch box.

Nothing in the HTTP stack is mocked, so this exercises discovery-by-IP, SOAP browsing,
streaming downloads, retries, history and locking the way a real box would.

Tests decorated with @unittest.expectedFailure document known bugs. When a bug is fixed
the test will report an "unexpected success" - remove the decorator at that point.
"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

import fetchtv_upnp as cli
from fetchtv_upnp import CONST_MPEG
from tests.fake_fetch_server import MAX_OCTET, FakeFetchServer, FakeItem, default_library

SPECIAL_SHOW = 'Mum & Dad: The "Show"?'


class BoxTestCase(unittest.TestCase):
    library = staticmethod(default_library)
    page_limit = None

    def setUp(self):
        self.box = self.enterContext(FakeFetchServer(self.library(), page_limit=self.page_limit))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("time.sleep"))  # retries/back-off would otherwise slow the suite

    def run_cli(self, *args, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*args, "--ip", "127.0.0.1", "--port", str(self.box.port)])
        self.assertEqual(code, expect, f"stderr: {err.getvalue()}")
        return out.getvalue(), err.getvalue()

    def json_cli(self, *args, expect=0):
        out, _ = self.run_cli(*args, "--json", expect=expect)
        return json.loads(out)  # stdout must be exactly one JSON document

    def save(self, *args, expect=0):
        return self.json_cli("--recordings", "--save", str(self.root), *args, expect=expect)

    def path_for(self, show, title):
        return self.root / cli.create_valid_filename(show) / (cli.create_valid_filename(title) + CONST_MPEG)

    def item(self, show, index=0):
        return self.box.library[show][index]


class TestBrowsing(BoxTestCase):
    def test_info(self):
        info = self.json_cli("--info")
        self.assertEqual(info["manufacturerURL"], "http://www.fetch.com/")
        self.assertTrue(info["url"].endswith("/MediaServer.xml"))

    def test_info_without_json_prints_to_stdout(self):
        out, _ = self.run_cli("--info")
        self.assertIn("manufacturerURL", out)

    def test_recordings_json(self):
        shows = {s["title"]: s for s in self.json_cli("--recordings")}
        self.assertEqual(set(shows), set(default_library()))
        first = shows["Show A"]["items"][0]
        self.assertEqual(first["id"], "1001")
        self.assertEqual(first["size"], 400 * 188)
        self.assertEqual(first["duration"], 30)
        self.assertEqual(shows[SPECIAL_SHOW]["items"][0]["title"], "S2 E1 - Fish & Chips <live>")

    def test_shows_lists_titles_without_items(self):
        shows = self.json_cli("--shows")
        self.assertEqual(len(shows), 3)
        self.assertTrue(all(s["items"] == [] for s in shows))

    def test_text_mode_lists_titles_and_urls(self):
        out, _ = self.run_cli("--recordings")
        self.assertIn("Show A", out)
        self.assertIn("/web/1001", out)

    def test_filters_are_case_insensitive_substrings(self):
        self.assertEqual([s["title"] for s in self.json_cli("--recordings", "--folder", "sHoW a")], ["Show A"])
        survivors = self.json_cli("--recordings", "--exclude", "show a, SHOW B")
        self.assertEqual([s["title"] for s in survivors], [SPECIAL_SHOW])
        titles = [i["title"] for s in self.json_cli("--recordings", "--folder", "Show A", "--title", "e2") for i in s["items"]]
        self.assertEqual(titles, ["S1 E2 - Second"])

    def test_unknown_folder_gives_empty_list(self):
        self.assertEqual(self.json_cli("--recordings", "--folder", "nope"), [])

    def test_isrecording_only_lists_items_still_recording(self):
        self.item("Show A", 1).behaviour = "recording"
        result = self.json_cli("--isrecording")
        self.assertEqual([(s["title"], [i["id"] for i in s["items"]]) for s in result], [("Show A", ["1002"])])

    def test_unreachable_box_fails_cleanly(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--info", "--json", "--ip", "127.0.0.1", "--port", "9"])
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(out.getvalue()))

    def test_not_a_fetch_box_is_rejected(self):
        with patch.object(cli.upnp, "parse_locations", return_value=[SimpleNamespace(manufacturerURL="http://other/", url="u")]):
            self.assertIsNone(cli.discover_fetch("127.0.0.1", self.box.port))


class TestSaving(BoxTestCase):
    def test_downloads_exact_bytes_and_records_history(self):
        results = self.save()
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r["recorded"] for r in results), results)
        for show, items in self.box.library.items():
            for item in items:
                self.assertEqual(self.path_for(show, item.title).read_bytes(), item.body())
        history = json.loads((self.root / cli.SAVE_FILE).read_text())["files"]
        self.assertEqual(set(history), {"1001", "1002", "1101", "1201"})

    def test_media_is_mpeg_ts_aligned(self):
        self.save()
        data = self.path_for("Show A", "S1 E1 - Pilot").read_bytes()
        self.assertTrue(all(data[i] == 0x47 for i in range(0, len(data), 188)))

    def test_second_run_downloads_nothing(self):
        self.save()
        hits = {i.id: i.hits for items in self.box.library.values() for i in items}
        self.assertEqual(self.save(), [])
        self.assertEqual({i.id: i.hits for items in self.box.library.values() for i in items}, hits)

    def test_special_characters_are_sanitised_in_paths(self):
        self.save()
        names = sorted(p.name for p in self.root.iterdir())
        self.assertIn("Mum_&_Dad_The_Show", names)
        self.assertTrue(self.path_for(SPECIAL_SHOW, "S2 E1 - Fish & Chips <live>").exists())

    def test_leaves_no_lock_or_partial_files(self):
        self.save()
        # (filelock deliberately leaves its own empty fetchtv_save_list.json.lock in the root)
        leftovers = [p.name for p in self.root.rglob("*") if p.name.endswith((".mpeg.lock", ".part"))]
        self.assertEqual(leftovers, [])

    def test_overwrite_downloads_again(self):
        self.save()
        before = self.item("Show A").hits
        self.assertEqual(len(self.save("--folder", "Show A", "--overwrite")), 2)
        self.assertEqual(self.item("Show A").hits, before + 1)

    def test_new_lists_only_unsaved(self):
        self.save("--folder", "Show A")
        remaining = self.json_cli("--recordings", "--new", "--history-dir", str(self.root))
        self.assertEqual({s["title"] for s in remaining}, {"Show B", SPECIAL_SHOW})

    def test_still_recording_item_is_skipped_not_saved(self):
        self.item("Show B").behaviour = "recording"
        results = {r["item"]["id"]: r for r in self.save()}
        self.assertFalse(results["1101"]["recorded"])
        self.assertIn("recording", results["1101"]["warning"])
        self.assertFalse(self.path_for("Show B", "Some Movie").exists())
        self.assertNotIn("1101", json.loads((self.root / cli.SAVE_FILE).read_text())["files"])
        # it is retried on the next run once the recording has finished
        self.item("Show B").behaviour = "ok"
        self.assertEqual([r["recorded"] for r in self.save()], [True])

    def test_missing_content_length_is_reported_as_error(self):
        self.item("Show B").behaviour = "nolength"
        results = {r["item"]["id"]: r for r in self.save(expect=1)}
        self.assertIn("error", results["1101"])
        self.assertTrue(results["1001"]["recorded"])  # other items are unaffected

    def test_marker_size_constant_matches_fake(self):
        self.assertEqual(cli.MAX_OCTET, MAX_OCTET)

    def test_download_dir_lock_blocks_second_writer(self):
        from filelock import FileLock

        with FileLock(str(self.root / cli.SAVE_FILE) + ".lock"):
            out, _ = self.run_cli("--recordings", "--save", str(self.root), "--json", expect=1)
        self.assertIn("error", json.loads(out))
        self.assertEqual(self.item("Show A").hits, 0)

    # ---- known bugs (see module docstring) --------------------------------------------------

    def test_dropped_connection_is_retried_and_file_completed(self):
        self.item("Show B").behaviour = "flaky_once"
        self.save("--folder", "Show B")
        self.assertEqual(self.path_for("Show B", "Some Movie").read_bytes(), self.item("Show B").body())

    def test_truncated_download_is_not_recorded_as_saved(self):
        self.item("Show B").behaviour = "truncate"
        results = self.save("--folder", "Show B", expect=1)
        self.assertFalse(results[0]["recorded"])
        if os.path.exists(str(self.root / cli.SAVE_FILE)):
            self.assertNotIn("1101", json.loads((self.root / cli.SAVE_FILE).read_text())["files"])

    def test_download_requests_use_a_timeout(self):
        with patch("requests.get", wraps=requests.get) as spy:
            self.save("--folder", "Show B")
        stream_calls = [c for c in spy.call_args_list if c.kwargs.get("stream")]
        self.assertTrue(stream_calls and all(c.kwargs.get("timeout") for c in stream_calls))

    def test_successful_download_does_not_back_off(self):
        # BUG: time.sleep(2**attempt) lives in `finally`, so every successful download waits 1s.
        with patch("time.sleep") as sleep:
            self.save("--folder", "Show B")
        sleep.assert_not_called()

    def test_episode_type_is_detected(self):
        shows = {s["title"]: s for s in self.json_cli("--recordings")}
        self.assertEqual(shows["Show A"]["items"][0]["type"], "episode")
        self.assertEqual(shows["Show B"]["items"][0]["type"], "movie")


class TestBadDataDoesNotAbortRun(BoxTestCase):
    @staticmethod
    def library():
        return {"???": [FakeItem(2001, "Ep")], "Good Show": [FakeItem(2101, "S1 E1 - Fine")]}

    def test_unnameable_folder_does_not_stop_other_shows(self):
        # BUG: create_valid_filename() raises for a folder title that sanitises to "", the
        # ValueError propagates out of save_locked(), and every remaining show is skipped.
        self.save(expect=0)
        self.assertTrue(self.path_for("Good Show", "S1 E1 - Fine").exists())


class TestPagingDevice(BoxTestCase):
    page_limit = 1

    @staticmethod
    def library():
        return {"Show A": [FakeItem(3001, "S1 E1"), FakeItem(3002, "S1 E2"), FakeItem(3003, "S1 E3")]}

    def test_paging_device_is_fully_listed(self):
        shows = self.json_cli("--recordings")
        self.assertEqual(len(shows[0]["items"]), 3)


if __name__ == "__main__":
    unittest.main()
