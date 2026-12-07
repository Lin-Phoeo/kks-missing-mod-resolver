"""End-to-end management tests use only temporary synthetic installations."""
import hashlib
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import queue
import threading
from types import SimpleNamespace
from unittest.mock import patch

from test_core import png, character, extended, pack
from test_catalog_downloads import LocalHTTPTests, zip_bytes, csv_bytes
from kks_missing_mod_resolver.manager import Manager, CARD_FOLDERS
from kks_missing_mod_resolver.storage import ScanCache, Storage


class ManagerTests(LocalHTTPTests):
    def setUp(self):
        super().setUp()
        self.game = self.root / "game"
        (self.game / "mods").mkdir(parents=True)
        for path in CARD_FOLDERS.values():
            (self.game / path).mkdir(parents=True)
        self.library = self.root / "library"
        self.library.mkdir()
        self.manager = Manager(self.root / "app")
        settings = self.manager.store.settings()
        settings.update(game_root=str(self.game), library_paths=[str(self.library)])
        self.manager.store.save_settings(settings)

    def card(self, guids=("local", "backup", "remote")):
        path = self.game / "UserData/chara/test.png"
        path.write_bytes(png() + character(extended({"info": [pack({"ModID": g}) for g in guids]})))
        return path

    def archive(self, path, guid, games=("Koikatsu Sunshine",)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zip_bytes(guid, games))
        return path

    def catalog_file(self, guid="remote"):
        payload = zip_bytes(guid)
        self.server.routes["/remote.zipmod"] = {"body": payload}
        path = self.root / "directory.csv"
        path.write_bytes(csv_bytes([["1", self.base_url + "/remote.zipmod", "remote.zipmod", "", "1K", guid,
                                    hashlib.md5(payload).hexdigest()]]))
        self.manager.catalog(import_path=path)
        return path

    def test_complete_workflow_install_restore_download_backup_undo_and_history(self):
        card = self.card()
        original = card.read_bytes()
        local = self.archive(self.library / "local.zipmod", "local")
        backup = self.archive(self.game / "mods_backup/folder/backup.zipmod", "backup")
        self.catalog_file()
        with patch("kks_missing_mod_resolver.catalog._open_http", side_effect=AssertionError("scan must be offline")):
            report = self.manager.inspect()
        self.assertEqual({"local_available", "restore_available", "download_available"}, {r["status"] for r in report["results"]})
        self.assertTrue(report["scan_scope"]["full_card_library"])
        installed = self.manager.execute("install", [str(local)])
        restored = self.manager.execute("restore", [str(backup)])
        remote = next(r["remote_candidates"][0] for r in report["results"] if r["status"] == "download_available")
        downloaded = self.manager.download([remote])
        self.assertEqual("completed", installed["overall"])
        self.assertEqual("completed", restored["overall"])
        self.assertEqual("downloaded", downloaded["results"][0]["status"])
        self.assertTrue(local.exists())
        ready = self.manager.inspect()
        self.assertEqual({"installed"}, {r["status"] for r in ready["results"]})
        target = self.game / "mods/KKSResolver/local.zipmod"
        moved = self.manager.execute("backup", [str(target)])
        self.assertFalse(target.exists())
        undone = self.manager.undo(moved["receipt_path"])
        self.assertEqual("completed", undone["overall"])
        self.assertEqual(local.read_bytes(), target.read_bytes())
        self.assertEqual(original, card.read_bytes())
        self.assertEqual(2, len(self.manager.store.history()))
        for receipt in (installed, restored, downloaded, moved, undone):
            saved = json.loads(Path(receipt["receipt_path"]).read_text(encoding="utf-8"))
            self.assertEqual(receipt["overall"], saved["overall"])
        self.assertTrue(list((self.manager.store.root / "logs").glob("*.jsonl")))

    def test_cache_hits_invalidates_changes_and_force_refreshes_same_metadata(self):
        self.card(("cache-one",))
        mod = self.archive(self.game / "mods/cache.zipmod", "cache-one")
        first = self.manager.inspect()
        warm = self.manager.inspect()
        self.assertEqual(0, first["cache"]["hits"])
        self.assertEqual(2, warm["cache"]["hits"])
        stamp = mod.stat()
        mod.write_bytes(zip_bytes("cache-two"))
        os.utime(mod, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        reread = self.manager.inspect(force=True)
        self.assertEqual("cache-two", reread["installed_manifests"][0]["guid"])
        self.assertEqual(0, reread["cache"]["hits"])
        self.assertEqual("cache-two", self.manager.inspect()["installed_manifests"][0]["guid"])
        mod.write_bytes(zip_bytes("cache-three"))
        changed = self.manager.inspect()
        self.assertEqual(1, changed["cache"]["misses"])
        self.manager.clear_cache()
        self.assertEqual({}, ScanCache(self.manager.store.root / "scan-cache.json").items)

    def test_selected_and_partial_scans_never_auto_backup(self):
        selected = self.card(("unused",))
        unused = self.archive(self.game / "mods/unused.zipmod", "other")
        value = self.manager.store.settings()
        value["auto_backup_unused"] = True
        self.manager.store.save_settings(value)
        partial = self.manager.inspect(cards=[selected])
        self.assertFalse(partial["automatic_backup_eligible"])
        self.assertIn("automatic_backup_skipped", partial)
        self.assertTrue(unused.exists())
        selected.write_bytes(b"not a card")
        full = self.manager.inspect()
        self.assertFalse(full["automatic_backup_eligible"])
        self.assertTrue(unused.exists())

    def test_recycle_not_used_as_restorable_mod(self):
        self.card(("recycled",))
        self.archive(self.game / "mods_backup/.recycle/job/recycled.zipmod", "recycled")
        result = self.manager.inspect()
        self.assertEqual("missing", result["results"][0]["status"])
        self.assertFalse(result["local_manifests"])

    def test_full_library_auto_backup_is_opt_in_and_has_undo_receipt(self):
        self.card(("used",))
        self.archive(self.game / "mods/used.zipmod", "used")
        unused = self.archive(self.game / "mods/unused.zipmod", "unused")
        self.manager.inspect()
        self.assertTrue(unused.exists())
        settings = self.manager.store.settings()
        settings["auto_backup_unused"] = True
        self.manager.store.save_settings(settings)
        result = self.manager.inspect()
        self.assertTrue(result["automatic_backup_eligible"])
        self.assertFalse(unused.exists())
        self.manager.undo(result["automatic_backup_receipt"]["receipt_path"])
        self.assertTrue(unused.exists())

    def test_invalid_or_wrong_game_archive_not_installable(self):
        other = self.archive(self.library / "other.zipmod", "other", ("Emotion Creators",))
        bad = self.library / "bad.zipmod"
        bad.write_text("bad")
        plan = self.manager.plan("install", [other, bad])
        self.assertFalse(plan["tasks"])
        self.assertEqual(2, len(plan["issues"]))
        unknown = self.archive(self.library / "unknown.zipmod", "unknown", ())
        plan = self.manager.plan("install", [unknown])
        self.assertEqual(1, len(plan["tasks"]))
        self.assertTrue(plan["warnings"])

    def test_cancelled_plan_and_scan_return_without_mutation(self):
        self.card()
        archive = self.archive(self.library / "local.zipmod", "local")
        cancel = threading.Event()
        cancel.set()
        plan = self.manager.plan("install", [archive], cancel=cancel)
        self.assertTrue(plan["cancelled"])
        report = self.manager.inspect(cancel=cancel)
        self.assertTrue(report["cancelled"])
        self.assertFalse(report["automatic_backup_eligible"])
        self.assertEqual([], list((self.game / "mods").iterdir()))

    def test_settings_validation_and_previous_copy(self):
        initial = self.manager.store.settings()
        for key, value in [("workers", True), ("workers", 0), ("cache_enabled", "yes"), ("scan_types", []), ("library_paths", "x")]:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    Storage.validate_settings({**initial, key: value})
        self.manager.store.save_settings({**initial, "workers": 2})
        old = json.loads((self.manager.store.root / "settings.previous.json").read_text(encoding="utf-8"))
        self.assertEqual(initial, old)
        self.assertEqual(2, Manager(self.manager.store.root).store.settings()["workers"])

    def test_unresolved_migration_preserves_target_and_disables_automatic_backup(self):
        card = self.game / "UserData/chara/test.png"
        card.write_bytes(png() + character(extended({"info": [pack({"ModID": "old.mod", "CategoryNo": 105, "Slot": 123})]})))
        xml = ('<manifest schema-ver="1"><guid>provider</guid><game>Koikatsu Sunshine</game>'
               '<migrationInfo><info guidOld="old.mod" guidNew="new.mod" category="co_top" idOld="123" idNew="456"/></migrationInfo></manifest>')
        (self.game / "mods/provider.zipmod").write_bytes(zip_bytes(xml=xml))
        target = self.archive(self.game / "mods/target.zipmod", "new.mod")
        settings = self.manager.store.settings()
        settings["auto_backup_unused"] = True
        self.manager.store.save_settings(settings)
        report = self.manager.inspect()
        self.assertEqual("migration_review", report["results"][0]["status"])
        self.assertFalse(report["automatic_backup_eligible"])
        self.assertNotIn("new.mod", [m["guid"] for m in report["unreferenced"]])
        self.assertTrue(target.exists())

    def test_completed_action_survives_secondary_log_failure(self):
        source = self.archive(self.game / "mods/source.zipmod", "source")
        with patch.object(self.manager.store, "log", side_effect=OSError("locked log")):
            receipt = self.manager.execute("backup", [source])
            undone = self.manager.undo(receipt["receipt_path"])
        self.assertEqual("completed", receipt["overall"])
        self.assertTrue(receipt["runtime_warnings"])
        self.assertEqual("completed", undone["overall"])
        self.assertTrue(source.exists())

    def test_game_name_whitespace_consistent_with_download_validation(self):
        self.card(("alias",))
        self.archive(self.game / "mods/alias.zipmod", "alias", ("KoikatsuSunshine",))
        self.assertEqual("installed", self.manager.inspect()["results"][0]["status"])

    def test_desktop_worker_preserves_partial_receipt_when_journal_fails(self):
        from kks_missing_mod_resolver.desktop import ManagerApp
        from kks_missing_mod_resolver import actions
        source = self.archive(self.game / "mods/source.zipmod", "source")
        original = actions.os.replace

        def fail_after_publish(temporary, destination):
            data = json.loads(Path(temporary).read_text(encoding="utf-8"))
            if any(t.get("phase") == "target_committed" for t in data.get("tasks", [])):
                raise OSError("journal locked after publication")
            return original(temporary, destination)

        app = SimpleNamespace(busy=False, cancel=threading.Event(), events=queue.Queue(), active_page="dependencies",
                              mode_box=SimpleNamespace(configure=lambda **kw: None),
                              status=SimpleNamespace(set=lambda value: None), set_busy=lambda value: None)
        with patch.object(actions.os, "replace", side_effect=fail_after_publish):
            ManagerApp.run_job(app, lambda c, p: self.manager.execute("backup", [source], c, p), lambda value: None, "test")
            while True:
                kind, value = app.events.get(timeout=5)
                if kind != "progress":
                    break
        self.assertEqual("receipt_error", kind)
        self.assertTrue(value["receipt"]["tasks"][0]["target_created"])
        self.assertTrue(value["receipt"]["receipt_path"])
        self.assertTrue(source.exists())
        self.assertTrue((self.game / "mods_backup/source.zipmod").exists())

    def test_management_cli_configure_plan_apply_undo_and_check(self):
        from kks_missing_mod_resolver.manage_cli import main
        self.card(("cli",))
        source = self.archive(self.library / "cli.zipmod", "cli")

        def run(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["--state-dir", str(self.manager.store.root), *args])
            self.assertEqual(0, code)
            return json.loads(output.getvalue())

        run("configure", "--game-root", str(self.game), "--library", str(self.library))
        plan = self.root / "plan.json"
        run("plan", "install", str(source), "--out", str(plan))
        self.assertFalse((self.game / "mods/KKSResolver/cli.zipmod").exists())
        receipt = run("apply", str(plan), "--yes")
        checked = run("check")
        self.assertEqual({"installed": 1}, checked["summary"]["statuses"])
        run("undo", receipt["receipt_path"], "--yes")
        self.assertFalse((self.game / "mods/KKSResolver/cli.zipmod").exists())

    def test_rollback_receipt_error_describes_restored_source_and_remaining_target(self):
        from kks_missing_mod_resolver.desktop import ManagerApp
        text = ManagerApp.receipt_text({
            "operation": "rollback", "overall": "receipt_error", "journal_error": "read-only journal",
            "receipt_path": "rollback.json", "tasks": [{"source": "source.zipmod", "state": "running",
                "restored_source": True, "target_removed": False}],
        })
        self.assertIn("原位置已恢复：是", text)
        self.assertIn("目标副本已移除：否", text)
        self.assertNotIn("目标已生成：False", text)
        self.assertIn("磁盘回执可能滞后", text)

    def test_startup_configuration_failure_shows_error_and_preserves_source(self):
        from kks_missing_mod_resolver import gui
        path = self.manager.store.root / "settings.json"
        invalid = b'{"workers": false}'
        path.write_bytes(invalid)
        with patch("sys.argv", ["app", "--state-dir", str(self.manager.store.root)]), patch.object(gui.messagebox, "showerror") as notify:
            self.assertEqual(2, gui.main())
        self.assertEqual(invalid, path.read_bytes())
        self.assertIn("--state-dir", notify.call_args.args[1])
