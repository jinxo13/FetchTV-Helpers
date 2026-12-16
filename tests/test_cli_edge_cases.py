"""Offline edge-case tests: argument parsing, history file handling, filtering, filenames.

@unittest.expectedFailure marks a known bug - remove the decorator once it is fixed.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fetchtv_upnp as cli


def parse(*argv):
    """Parse argv; return (options, None) or (None, exit_code) when argparse exits."""
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            return cli.Options(list(argv)), None
        except SystemExit as exc:
            return None, exc.code


def run_main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def item(item_id="1", title="Ep"):
    return SimpleNamespace(id=item_id, title=title, url=f"http://h/{item_id}", duration=1, size=1, description="")


class TestArguments(unittest.TestCase):
    def test_exit_codes_match_the_readme(self):
        self.assertEqual(run_main("--help")[0], 0)
        self.assertEqual(run_main()[0], 2)  # no command
        self.assertEqual(run_main("--bogus")[0], 2)
        self.assertEqual(run_main("--info", "--port", "70000", "--ip", "127.0.0.1")[0], 1)
        self.assertEqual(run_main("--info", "--port", "abc", "--ip", "127.0.0.1")[0], 1)

    def test_invalid_combinations_are_rejected(self):
        self.assertEqual(parse("--save", "", "--recordings")[1], 2)
        self.assertEqual(parse("--new", "--overwrite", "--recordings")[1], 2)

    def test_abbreviations_are_not_accepted(self):
        self.assertEqual(parse("--rec")[1], 2)

    def test_short_help_flag(self):
        self.assertTrue(parse("-h")[0].help)

    def test_only_the_first_command_by_precedence_is_active(self):
        # precedence in code: help > info > shows > recordings > isrecording
        options, _ = parse("--isrecording", "--shows", "--recordings")
        self.assertEqual([c for c in ("help", "info", "shows", "recordings", "isrecording") if getattr(options, c)], ["shows"])

    def test_list_options_trim_and_drop_empty_parts(self):
        options, _ = parse("--folder", " a , ,b,, ")
        self.assertEqual(options.folder, ["a", "b"])

    def test_empty_list_option_means_no_filter(self):
        options, _ = parse("--recordings", '--folder=""')
        self.assertEqual(options.folder, [])

    def test_save_path_is_normalised(self):
        options, _ = parse("--recordings", "--save", "a//b/../c/")
        self.assertEqual(options.save, os.path.normpath("a/c"))

    def test_json_mode_keeps_stdout_clean_on_failure(self):
        code, out, err = run_main("--info", "--json", "--ip", "127.0.0.1", "--port", "9")
        self.assertEqual(code, 1)
        self.assertIn("error", json.loads(out))  # stdout is exactly one JSON document
        self.assertTrue(err)


class TestSavedFiles(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.dir / cli.SAVE_FILE

    def load(self, text):
        self.path.write_text(text, encoding="utf-8")
        return cli.SavedFiles.load(self.dir)

    def test_missing_and_empty_files_mean_no_history(self):
        self.assertEqual(cli.SavedFiles.load(self.dir).files, {})
        self.assertEqual(self.load("").files, {})

    def test_reads_current_and_legacy_formats(self):
        self.assertEqual(self.load('{"files": {"1": "a"}}').files, {"1": "a"})
        self.assertEqual(self.load('{"py/object": "x", "_SavedFiles__files": {"2": "b"}}').files, {"2": "b"})

    def test_rejects_corrupt_or_unexpected_content(self):
        for text in ("{", "[]", '"x"', '{"files": []}', '{"files": {"1": 5}}', '{"other": {}}'):
            with self.subTest(text), self.assertRaises((ValueError, json.JSONDecodeError)):
                self.load(text)

    def test_add_file_persists_atomically_and_stringifies_ids(self):
        history = cli.SavedFiles.load(self.dir)
        history.add_file(item(123, "T"))
        self.assertTrue(history.contains(item("123")))
        self.assertEqual(json.loads(self.path.read_text()), {"files": {"123": "T"}})
        self.assertEqual([p.name for p in self.dir.iterdir()], [cli.SAVE_FILE])  # no temp files left behind

    def test_unicode_titles_round_trip(self):
        history = cli.SavedFiles.load(self.dir)
        history.add_file(item("1", "Café – 日本語 ✓"))
        self.assertEqual(cli.SavedFiles.load(self.dir).files["1"], "Café – 日本語 ✓")


class TestFiltering(unittest.TestCase):
    def folders(self):
        return [
            SimpleNamespace(title="News Hour", id="1", items=[item("10", "Mon"), item("11", "Tue")]),
            SimpleNamespace(title="Sport Extra", id="2", items=[item("20", "Final")]),
            SimpleNamespace(title="Drama", id="3", items=[item("30", "S1 E1"), item("31", "S1 E2")]),
        ]

    def filtered(self, *argv):
        options, _ = parse("--recordings", *argv)
        return [(r["title"], [i.id for i in r["items"]]) for r in cli.filter_recording_items(options, self.folders())]

    def test_no_filters_returns_everything(self):
        self.assertEqual(len(self.filtered()), 3)

    def test_exclude_wins_over_folder(self):
        self.assertEqual(self.filtered("--folder", "news,drama", "--exclude", "news"), [("Drama", ["30", "31"])])

    def test_title_filter_keeps_folders_with_no_matching_items(self):
        # documents current behaviour: the folder is listed, with an empty item list
        self.assertEqual(self.filtered("--folder", "drama", "--title", "zzz"), [("Drama", [])])

    def test_shows_mode_hides_items(self):
        options, _ = parse("--shows")
        self.assertTrue(all(r["items"] == [] for r in cli.filter_recording_items(options, self.folders())))

    def test_new_hides_saved_items_and_empty_folders(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / cli.SAVE_FILE).write_text(json.dumps({"files": {"10": "x", "11": "x", "20": "x"}}))
            options, _ = parse("--recordings", "--new", "--history-dir", d)
            self.assertEqual([r["title"] for r in cli.filter_recording_items(options, self.folders())], ["Drama"])

    def test_new_prefers_the_save_directory_for_history(self):
        with tempfile.TemporaryDirectory() as hist, tempfile.TemporaryDirectory() as save:
            (Path(save) / cli.SAVE_FILE).write_text(json.dumps({"files": {"30": "x", "31": "x"}}))
            options, _ = parse("--recordings", "--new", "--history-dir", hist, "--save", save)
            self.assertEqual(len(cli.filter_recording_items(options, self.folders())), 2)


class TestFilenames(unittest.TestCase):
    def test_never_exceeds_255_bytes_or_splits_characters(self):
        for text in ("x" * 400, "é" * 300, "日" * 200, "😀" * 100):
            with self.subTest(text[:3]):
                name = cli.create_valid_filename(text)
                self.assertLessEqual(len(name.encode()), 255)
                self.assertTrue(name)

    def test_target_and_lock_names_fit_in_255_bytes(self):
        title = cli.create_valid_filename("é" * 300).encode()[:245].decode(errors="ignore")
        self.assertLessEqual(len((title + ".mpeg.lock").encode()), 255)

    def test_path_traversal_cannot_escape(self):
        for text in ("../../etc/passwd", "..\\..\\windows", "a/../../b", "/abs/path", "C:\\x"):
            with self.subTest(text):
                name = cli.create_valid_filename(text)
                self.assertNotIn("/", name)
                self.assertNotIn("\\", name)
                self.assertNotIn(":", name)

    def test_unusable_names_raise(self):
        for text in ("", "   ", "...", "???", "<>:"):
            with self.subTest(text), self.assertRaises(ValueError):
                cli.create_valid_filename(text)

    @unittest.expectedFailure
    def test_windows_reserved_device_names_are_avoided(self):
        # BUG (matters on Windows): a recording called CON / NUL / AUX / COM1 ... can't be a
        # file or folder name there. The name passes through unchanged.
        for text in ("CON", "nul", "COM1", "LPT1", "aux"):
            self.assertNotEqual(cli.create_valid_filename(text).upper(), text.upper())


class TestSaveLocked(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("time.sleep"))

    def test_only_successful_downloads_enter_history(self):
        shows = [{"title": "S", "items": [item("1", "ok"), item("2", "bad")]}]
        with patch.object(cli, "download_file", side_effect=lambda it, fn, res: it.id == "1"):
            results = cli.save_locked(shows, self.root, False)
        self.assertEqual([r["recorded"] for r in results], [True, False])
        self.assertEqual(cli.SavedFiles.load(self.root).files, {"1": "ok"})

    def test_nothing_new_returns_empty_list(self):
        (self.root / cli.SAVE_FILE).write_text(json.dumps({"files": {"1": "x"}}))
        with patch.object(cli, "download_file") as dl:
            self.assertEqual(cli.save_locked([{"title": "S", "items": [item("1")]}], self.root, False), [])
        dl.assert_not_called()

    def test_symlinked_show_folder_is_refused(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        try:
            (self.root / "S").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with patch.object(cli, "download_file") as dl, self.assertRaises(ValueError):
            cli.save_locked([{"title": "S", "items": [item()]}], self.root, False)
        dl.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

    def test_hostile_show_title_stays_inside_destination(self):
        seen = []
        with patch.object(cli, "download_file", side_effect=lambda it, fn, res: seen.append(fn) or True):
            cli.save_locked([{"title": "../../escape", "items": [item()]}], self.root, False)
        self.assertTrue(all(Path(p).resolve().is_relative_to(self.root.resolve()) for p in seen))

    def test_overwrite_ignores_history(self):
        (self.root / cli.SAVE_FILE).write_text(json.dumps({"files": {"1": "x"}}))
        with patch.object(cli, "download_file", return_value=True) as dl:
            results = cli.save_locked([{"title": "S", "items": [item("1")]}], self.root, True)
        self.assertEqual(len(results), 1)
        dl.assert_called_once()

    def test_colliding_target_names_are_reported(self):
        # BUG: two items that sanitise to the same file name - the second is dropped with
        # recorded=False and no warning, then shows up as "new" on every later run.
        shows = [{"title": "S", "items": [item("1", "Same?"), item("2", "Same*")]}]
        with patch.object(cli, "download_file", return_value=True):
            results = cli.save_locked(shows, self.root, False)
        self.assertTrue(results[1]["recorded"] or "warning" in results[1])


class TestDownloadFileFailures(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("time.sleep"))

    def test_http_error_status_is_reported(self):
        import requests

        resp = MagicMock()
        resp.__enter__.return_value = resp
        resp.raise_for_status.side_effect = requests.HTTPError("404 Not Found")
        result = {}
        with patch("requests.get", return_value=resp):
            self.assertFalse(cli.download_file(SimpleNamespace(title="t", url="http://h/"), str(self.dir / "a.mpeg"), result))
        self.assertIn("404", result["error"])

    def test_persistent_connection_errors_stop_after_three_attempts(self):
        import requests

        with patch("requests.get", side_effect=requests.ConnectionError("down")) as get:
            result = {}
            self.assertFalse(cli.download_file(SimpleNamespace(title="t", url="http://h/"), str(self.dir / "a.mpeg"), result))
        self.assertEqual(get.call_count, 3)
        self.assertIn("error", result)


if __name__ == "__main__":
    unittest.main()
