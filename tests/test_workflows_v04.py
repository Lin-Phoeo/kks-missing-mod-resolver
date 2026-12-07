import json
import csv
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kks_missing_mod_resolver.file_drop import card_inputs
from kks_missing_mod_resolver.legacy_config import read_legacy_config
from kks_missing_mod_resolver.manager import Manager
from kks_missing_mod_resolver.storage import Storage
from kks_missing_mod_resolver.manage_cli import main as manage_main


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = Manager(self.root / "state")
        self.game = self.root / "KKS 中文目录"
        (self.game / "mods").mkdir(parents=True)
        self.manager.store.save_settings({**self.manager.store.settings(), "game_root": str(self.game)})

    def queue(self):
        cancel = threading.Event()
        cancel.set()
        return self.manager.download([{"guid": "example", "url": "http://127.0.0.1/example.zipmod"}], cancel)

    def test_game_profiles_survive_restart_and_keep_distinct_libraries(self):
        store = self.manager.store
        store.save_settings({**store.settings(), "library_paths": ["KKS resources"]})
        kk = store.switch_game("kk")
        self.assertEqual("", kk["game_root"])
        self.assertEqual([], kk["library_paths"])
        kk.update(game_root=str(self.root / "KK"), library_paths=["KK resources"])
        store.save_settings(kk)
        reopened = Storage(store.root)
        kks = reopened.switch_game("kks")
        self.assertEqual(str(self.game), kks["game_root"])
        self.assertEqual(["KKS resources"], kks["library_paths"])
        self.assertEqual(["KK resources"], reopened.switch_game("kk")["library_paths"])

    def test_new_state_does_not_inherit_other_profile(self):
        self.manager.store.switch_game("kk")
        fresh = Storage(self.root / "fresh").settings()
        self.assertEqual({}, fresh["game_profiles"])
        self.assertEqual("", fresh["game_root"])

    def test_invalid_profiles_rejected(self):
        for value in ([], {"hs2": {}}, {"kk": {"game_root": None, "library_paths": []}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.manager.store.save_settings({**self.manager.store.settings(), "game_profiles": value})

    def test_drop_keeps_unicode_space_and_deduplicates(self):
        card = self.root / "中文 角色.PNG"
        card.write_bytes(b"not parsed yet")
        wrong = self.root / "image.exe"
        wrong.write_bytes(b"x")
        accepted, rejected = card_inputs([card, card, self.game, wrong, self.root / "gone.png"])
        self.assertEqual([str(card), str(self.game)], accepted)
        self.assertEqual(2, len(rejected))

    def test_cancelled_queue_resumes_in_new_manager(self):
        receipt = self.queue()
        other = Manager(self.manager.store.root)
        with patch("kks_missing_mod_resolver.downloads.download_entry", return_value={"status": "downloaded", "bytes": 12}) as operation:
            result = other.resume_download(receipt["receipt_path"])
        self.assertEqual(1, operation.call_count)
        self.assertEqual("completed", result["overall"])
        self.assertEqual(Path(receipt["receipt_path"]).resolve(), Path(result["resumed_from"]))

    def test_completed_items_are_not_repeated(self):
        receipt = self.queue()
        receipt["results"].insert(0, {"status": "downloaded", "entry": {"guid": "already", "url": "http://127.0.0.1/already"}})
        path = Path(receipt["receipt_path"])
        path.write_text(json.dumps(receipt), encoding="utf-8")
        entries, allow = self.manager.pending_download(path)
        self.assertEqual(["example"], [e["guid"] for e in entries])
        self.assertFalse(allow)

    def test_resume_refuses_changed_game_and_root(self):
        receipt = self.queue()
        self.manager.store.switch_game("kk")
        with self.assertRaises(ValueError):
            self.manager.pending_download(receipt["receipt_path"])
        self.manager.store.switch_game("kks")
        self.manager.store.save_settings({**self.manager.store.settings(), "game_root": str(self.root / "elsewhere")})
        with self.assertRaises(ValueError):
            self.manager.pending_download(receipt["receipt_path"])

    def test_legacy_config_import_maps_and_keeps_original(self):
        (self.game / "KoikatsuSunshine_Data").mkdir()
        text = "[DEFAULT]\ngame_path=KKS 中文目录\npng_workers=8\n[ACTIVE]\nchara=true\ncoordinate=false\nscene=true\nauto_unload_unused=false\n[MOD_CACHE]\nenable_cache=false\n"
        path = self.root / "config.ini"
        path.write_text(text, encoding="utf-8-sig")
        data = path.read_bytes()
        candidate = read_legacy_config(path, self.manager.store.settings())
        self.assertEqual("kks", candidate["game"])
        self.assertEqual(self.game.resolve(), Path(candidate["game_root"]))
        self.assertEqual(["character", "scene"], candidate["scan_types"])
        self.assertEqual(8, candidate["workers"])
        self.assertFalse(candidate["cache_enabled"])
        self.assertEqual(data, path.read_bytes())

    def test_legacy_config_rejects_missing_game_and_invalid_booleans(self):
        path = self.root / "config.ini"
        for text in ("[DEFAULT]\ngame_path=missing", "[DEFAULT]\ngame_path=KKS 中文目录\n[ACTIVE]\nchara=unknown"):
            path.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(ValueError):
                read_legacy_config(path, self.manager.store.settings())

    def test_legacy_switch_does_not_copy_other_game_library(self):
        (self.game / "Koikatu_Data").mkdir()
        current = self.manager.store.settings()
        current["library_paths"] = ["KKS resources"]
        current["game_profiles"]["kk"] = {"game_root": "", "library_paths": ["KK resources"]}
        path = self.root / "config.ini"
        path.write_text(f"[DEFAULT]\ngame_path={self.game}\n", encoding="utf-8")
        candidate = read_legacy_config(path, current)
        self.assertEqual("kk", candidate["game"])
        self.assertEqual(["KK resources"], candidate["library_paths"])

    def test_cli_catalog_export_keeps_duplicate_candidates_without_network(self):
        source = self.root / "source.csv"
        with source.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows([
                ["1", "http://127.0.0.1/v1.zipmod", "v1.zipmod", "", "1K", "same.guid", ""],
                ["2", "http://127.0.0.1/v2.zipmod", "v2.zipmod", "", "2K", "same.guid", ""]])
        target = self.root / "export.csv"
        base = ["--state-dir", str(self.manager.store.root), "catalog"]
        with patch("kks_missing_mod_resolver.catalog._open_http", side_effect=AssertionError("must be offline")):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, manage_main([*base, "--import-file", str(source)]))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(0, manage_main([*base, "--export-file", str(target)]))
        self.assertEqual(2, json.loads(output.getvalue())["count"])
        with target.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        self.assertEqual(2, sum(row[5] == "same.guid" for row in rows))
        before = target.read_bytes()
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            manage_main([*base, "--export-file", str(target)])
        self.assertEqual(before, target.read_bytes())


if __name__ == "__main__":
    unittest.main()
