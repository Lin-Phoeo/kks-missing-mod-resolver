"""Release regressions use disposable game folders and loopback downloads."""
import hashlib
import json
from pathlib import Path
import threading
from unittest.mock import patch

from test_catalog_downloads import LocalHTTPTests, csv_bytes, zip_bytes
from test_core import character, extended, pack, png
from kks_missing_mod_resolver.gui import matches_search, report_kind
from kks_missing_mod_resolver.manager import CARD_FOLDERS, DownloadReceiptError, Manager
from kks_missing_mod_resolver import manager as workflow


class UpgradeTests(LocalHTTPTests):
    def setUp(self):
        super().setUp()
        self.game = self.root / "game"
        for folder in ("mods", *CARD_FOLDERS.values()):
            (self.game / folder).mkdir(parents=True)
        self.manager = Manager(self.root / "state")
        self.manager.store.save_settings({**self.manager.store.settings(), "game_root": str(self.game)})

    def card(self, guid):
        target = self.game / "UserData/chara/fixture.png"
        target.write_bytes(png() + character(extended({"info": [pack({"ModID": guid})]})))
        return target

    def archive(self, path, guid, games=("Koikatsu Sunshine",)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zip_bytes(guid, games))
        return path

    def entries(self):
        rows = []
        for name in ("first", "second"):
            data = zip_bytes(name)
            self.server.routes[f"/{name}.zipmod"] = {"body": data}
            rows.append({"url": self.base_url + f"/{name}.zipmod", "name": name + ".zipmod",
                         "guid": name, "md5": hashlib.md5(data).hexdigest()})
        return rows

    def test_precancelled_download_retains_entire_queue(self):
        cancel = threading.Event()
        cancel.set()
        entries = self.entries()
        result = self.manager.download(entries, cancel=cancel)
        self.assertEqual(["pending", "pending"], [r["status"] for r in result["results"]])
        self.assertEqual("cancelled", result["overall"])
        self.assertFalse(self.server.hits)
        self.assertEqual(2, len(json.loads(Path(result["receipt_path"]).read_text(encoding="utf-8"))["results"]))

    def test_cancel_after_first_package_keeps_pending_and_actual_file(self):
        from kks_missing_mod_resolver.downloads import download_entry
        cancel = threading.Event()

        def first(*args, **kwargs):
            result = download_entry(*args, **kwargs)
            cancel.set()
            return result

        with patch("kks_missing_mod_resolver.downloads.download_entry", side_effect=first):
            result = self.manager.download(self.entries(), cancel=cancel)
        self.assertEqual(["downloaded", "pending"], [r["status"] for r in result["results"]])
        self.assertTrue(Path(result["results"][0]["path"]).is_file())
        self.assertEqual(["/first.zipmod"], self.server.hits)

    def test_batch_journal_failure_keeps_success_and_stops_next_package(self):
        original = workflow.atomic_json

        def fail(path, value):
            if any(r["status"] == "downloaded" for r in value.get("results", [])):
                raise OSError("journal locked")
            return original(path, value)

        with patch.object(workflow, "atomic_json", side_effect=fail):
            with self.assertRaises(DownloadReceiptError) as raised:
                self.manager.download(self.entries())
        result = raised.exception.receipt
        self.assertEqual("receipt_error", result["overall"])
        self.assertEqual(["downloaded", "pending"], [r["status"] for r in result["results"]])
        self.assertTrue(Path(result["results"][0]["path"]).is_file())
        self.assertEqual(["/first.zipmod"], self.server.hits)

    def test_final_journal_failure_keeps_all_completed(self):
        original = workflow.atomic_json

        def fail(path, value):
            if value.get("overall") == "completed":
                raise OSError("final journal locked")
            return original(path, value)

        with patch.object(workflow, "atomic_json", side_effect=fail):
            with self.assertRaises(DownloadReceiptError) as raised:
                self.manager.download(self.entries())
        self.assertEqual({"downloaded": 2}, raised.exception.receipt["summary"])

    def test_incompatible_row_keeps_warning_and_gets_download_candidate(self):
        self.card("wrong.game")
        self.archive(self.game / "mods/wrong.zipmod", "wrong.game", ("Koikatsu",))
        catalog = self.root / "index.csv"
        catalog.write_bytes(csv_bytes([["1", self.base_url + "/right.zipmod", "right.zipmod", "", "1K", "wrong.game", ""]]))
        self.manager.catalog(import_path=catalog)
        result = self.manager.inspect()
        self.assertEqual("incompatible", result["results"][0]["status"])
        self.assertEqual(1, len(result["results"][0]["remote_candidates"]))

    def test_unreferenced_backup_excludes_used_and_recycle(self):
        self.card("used")
        self.archive(self.game / "mods_backup/used.zipmod", "used")
        unused = self.archive(self.game / "mods_backup/unused.zipmod", "unused")
        self.archive(self.game / "mods_backup/.recycle/job/old.zipmod", "old")
        result = self.manager.inspect()
        self.assertEqual([str(unused.resolve())], [r["path"] for r in result["unreferenced_backups"]])
        self.assertTrue(unused.is_file())

    def test_automatic_backup_cancellation_is_propagated(self):
        self.card("used")
        self.archive(self.game / "mods/used.zipmod", "used")
        self.archive(self.game / "mods/unused.zipmod", "unused")
        self.manager.store.save_settings({**self.manager.store.settings(), "auto_backup_unused": True})
        receipt = {"overall": "cancelled", "cancelled": True, "tasks": [{"state": "pending"}], "summary": {"pending": 1}}
        with patch.object(self.manager, "execute", return_value=receipt):
            result = self.manager.inspect()
        self.assertTrue(result["cancelled"])
        self.assertEqual("cancelled", result["automatic_backup_status"])
        self.assertFalse(result["inventory_stale"])

    def test_automatic_backup_partial_reports_changed_inventory(self):
        self.card("used")
        self.archive(self.game / "mods/used.zipmod", "used")
        self.archive(self.game / "mods/unused.zipmod", "unused")
        self.manager.store.save_settings({**self.manager.store.settings(), "auto_backup_unused": True})
        receipt = {"overall": "partial", "cancelled": False,
                   "tasks": [{"state": "completed"}, {"state": "failed"}], "summary": {"completed": 1, "failed": 1}}
        with patch.object(self.manager, "execute", return_value=receipt):
            result = self.manager.inspect()
        self.assertEqual("partial", result["automatic_backup_status"])
        self.assertTrue(result["inventory_stale"])

    def test_search_covers_candidate_names_paths_and_wildcards(self):
        row = {"guid": "fixture", "name": "", "source_path": "card.png",
               "candidates": [{"name": "Hair sample version", "path": "archive/HairPack.zipmod"}]}
        self.assertTrue(matches_search(row, "hair*version"))
        self.assertTrue(matches_search(row, "hairpack.zipmod"))
        self.assertTrue(matches_search(row, "card.png"))
        self.assertFalse(matches_search(row, "missing*"))

    def test_health_saved_separately_and_default_scope_is_installed(self):
        payload = zip_bytes("a")
        for relative in ("mods/a.zipmod", "mods_backup/a.zipmod", "mods_backup/.recycle/job/a.zipmod"):
            target = self.game / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        result = self.manager.health()
        self.assertEqual(1, len(result["files"]))
        self.assertEqual("installed", result["files"][0]["location"])
        self.assertTrue(Path(result["history_path"]).is_file())
        expanded = self.manager.health(deep=True, include_library=True)
        self.assertEqual(2, len(expanded["files"]))
        self.assertEqual("identical", expanded["duplicates"][0]["classification"])

    def test_import_health_report_dispatch_and_invalid_shape(self):
        self.archive(self.game / "mods/a.zipmod", "a")
        report = self.manager.health()
        self.assertEqual("health", report_kind(report))
        with self.assertRaises(ValueError):
            report_kind({**report, "files": ["not a record"]})
        with self.assertRaises(ValueError):
            report_kind({**report, "duplicates": [{"paths": [], "classification": "unknown"}]})
