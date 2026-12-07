"""Health API checks using only temporary synthetic archives."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import warnings
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kks_missing_mod_resolver.health import inspect_health
from kks_missing_mod_resolver import health


class HealthTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="resolver-health-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def archive(self, name="sample.zipmod", guid="sample.mod", game="Koikatsu Sunshine",
                payload=b"synthetic payload", manifest=True, compression=zipfile.ZIP_STORED):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w", compression=compression) as archive:
            if manifest:
                game_xml = f"<game>{game}</game>" if game else ""
                archive.writestr("manifest.xml", (
                    f'<manifest schema-ver="1"><guid>{guid}</guid>'
                    f"<name>Sample</name><version>1.2</version>{game_xml}</manifest>"
                ))
            archive.writestr("abdata/payload.bin", payload)
        return path

    def corrupt_payload(self, path, byte=None, occurrence=-1):
        with zipfile.ZipFile(path) as archive:
            offset = [entry for entry in archive.infolist()
                      if entry.filename == "abdata/payload.bin"][occurrence].header_offset
        data = bytearray(path.read_bytes())
        name_size, extra_size = struct.unpack_from("<HH", data, offset + 26)
        start = offset + 30 + name_size + extra_size
        data[start] = data[start] ^ 1 if byte is None else byte
        path.write_bytes(data)

    def directory_link(self, path, target):
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)],
                           check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            path.symlink_to(target, target_is_directory=True)

    def test_shallow_report_is_json_and_only_checks_manifests_without_writes(self):
        path = self.archive("nested/sample.ZIPMOD")
        (self.root / "ignore.txt").write_text("not a mod", encoding="utf-8")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        progress = []

        report = inspect_health([self.root, path], progress=lambda *args: progress.append(args))

        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["kind"], "health")
        self.assertEqual(report["game"], "kks")
        self.assertFalse(report["deep"])
        self.assertFalse(report["cancelled"])
        self.assertTrue(report["created_at"])
        self.assertEqual(len(report["files"]), 1)
        record = report["files"][0]
        self.assertEqual(record["path"], str(path))
        self.assertEqual(record["guid"], "sample.mod", record)
        self.assertEqual(record["name"], "Sample")
        self.assertEqual(record["version"], "1.2")
        self.assertEqual(record["games"], ["Koikatsu Sunshine"])
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["issues"], [])
        self.assertIsNone(record["sha256"])
        self.assertFalse(record["crc_checked"])
        self.assertEqual(record["size"], len(before[path]))
        self.assertEqual(report["duplicates"], [])
        self.assertEqual(report["summary"]["files"], 1)
        self.assertEqual(report["summary"]["statuses"]["ok"], 1)
        self.assertTrue(all(isinstance(text, str) and 0 <= done <= total
                            for text, done, total in progress))
        self.assertEqual(progress[-1][1:], (1, 1))
        json.dumps(report, allow_nan=False)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_deep_reads_all_members_and_hashes_whole_archive_without_extraction(self):
        path = self.archive(payload=b"payload" * 100_000, compression=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("../must-not-extract.bin", b"no extraction")
            archive.writestr("directory/", b"")
        before = path.read_bytes()
        files_before = set(self.root.rglob("*"))

        report = inspect_health([path], deep=True)

        record = report["files"][0]
        self.assertEqual(record["status"], "ok", record)
        self.assertTrue(record["crc_checked"])
        self.assertEqual(record["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(record["checks"], {"manifest": "passed", "crc": "passed", "sha256": "passed"})
        self.assertEqual(report["summary"]["hashed_bytes"], 2 * len(before))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(set(self.root.rglob("*")), files_before)

    def test_recycle_subtrees_and_explicit_recycled_paths_are_excluded(self):
        live = self.archive("mods/current.zipmod")
        recycled = self.archive("mods_backup/.recycle/old-task/old.zipmod")
        self.archive("mods_backup/.ReCyClE/another.zipmod")
        report = inspect_health([self.root, recycled])
        self.assertEqual([r["path"] for r in report["files"]], [str(live)])
        self.assertEqual(report["duplicates"], [])
        self.assertTrue(report["excluded"])
        self.assertTrue(any(".recycle" in issue.casefold() for issue in report["issues"]))
        self.assertTrue(report["enumeration_complete"])

    def test_actual_bad_payload_crc_is_detected_only_in_deep_mode(self):
        path = self.archive()
        self.corrupt_payload(path)
        with zipfile.ZipFile(path) as archive:
            self.assertIsNotNone(archive.read("manifest.xml"))
            with self.assertRaises(zipfile.BadZipFile):
                archive.read("abdata/payload.bin")
        with patch.object(hashlib, "sha256", side_effect=AssertionError("shallow must not hash")):
            shallow = inspect_health([path])
        self.assertEqual(shallow["files"][0]["status"], "ok")
        deep = inspect_health([path], deep=True)
        record = deep["files"][0]
        self.assertEqual(record["status"], "invalid")
        self.assertFalse(record["crc_checked"])
        self.assertIsNone(record["sha256"])
        self.assertEqual(record["checks"]["crc"], "failed")
        self.assertTrue(any("CRC" in issue for issue in record["issues"]))

    def test_actual_corrupt_deflate_payload_does_not_escape(self):
        path = self.archive(compression=zipfile.ZIP_DEFLATED)
        self.corrupt_payload(path, byte=7)
        record = inspect_health([path], deep=True)["files"][0]
        self.assertEqual(record["status"], "invalid", record)
        self.assertFalse(record["crc_checked"])

    def test_crc_includes_earlier_occurrences_of_repeated_member_names(self):
        path = self.archive()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("abdata/payload.bin", b"later valid occurrence")
        self.corrupt_payload(path, occurrence=0)
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(archive.read("abdata/payload.bin"), b"later valid occurrence")
        record = inspect_health([path], deep=True)["files"][0]
        self.assertEqual(record["status"], "invalid")
        self.assertFalse(record["crc_checked"])

    def test_bzip2_members_are_supported(self):
        path = self.archive(compression=zipfile.ZIP_BZIP2)
        record = inspect_health([path], deep=True)["files"][0]
        self.assertEqual(record["status"], "ok", record)
        self.assertTrue(record["crc_checked"])

    def test_identical_duplicates_require_explicit_full_verification(self):
        first = self.archive("first.zipmod")
        second = self.root / "second.zip"
        shutil.copyfile(first, second)
        shallow = inspect_health([self.root])
        self.assertEqual(shallow["duplicates"], [{
            "guid": "sample.mod", "paths": [str(first), str(second)], "classification": "unchecked",
        }])
        self.assertEqual([r["status"] for r in shallow["files"]], ["warning", "warning"])
        deep = inspect_health([self.root], deep=True)
        self.assertEqual(deep["duplicates"][0]["classification"], "identical")
        self.assertEqual(deep["summary"]["duplicates"], 1)
        self.assertTrue(all(r["crc_checked"] and r["sha256"] for r in deep["files"]))

    def test_same_guid_with_different_payload_is_different(self):
        self.archive("first.zipmod", payload=b"aaaa")
        self.archive("second.zipmod", payload=b"bbbb")
        report = inspect_health([self.root], deep=True)
        self.assertEqual(report["duplicates"][0]["classification"], "different")
        self.assertEqual({r["status"] for r in report["files"]}, {"warning"})

    def test_corrupt_duplicate_is_unchecked_instead_of_identical(self):
        first = self.archive("first.zipmod")
        second = self.root / "second.zipmod"
        shutil.copyfile(first, second)
        self.corrupt_payload(second)
        report = inspect_health([self.root], deep=True)
        self.assertEqual(report["duplicates"][0]["classification"], "unchecked")
        self.assertEqual(report["files"][1]["status"], "invalid")

    def test_missing_root_manifest_and_nested_manifest_are_invalid(self):
        path = self.archive(manifest=False)
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("nested/manifest.xml", '<manifest schema-ver="1"><guid>x</guid></manifest>')
        record = inspect_health([path])["files"][0]
        self.assertEqual(record["status"], "invalid")
        self.assertEqual(record["guid"], "")
        self.assertTrue(any("manifest.xml" in issue for issue in record["issues"]))

    def test_missing_unknown_and_other_game_are_warnings(self):
        for game in (None, "FutureGame", "Koikatsu"):
            with self.subTest(game=game):
                path = self.archive(game=game)
                record = inspect_health([path])["files"][0]
                self.assertEqual(record["status"], "warning", record)
                self.assertTrue(any("game" in issue for issue in record["issues"]))
        record = inspect_health([self.archive(game="Koikatsu")], game="kk")["files"][0]
        self.assertEqual(record["status"], "ok")

    def test_pre_cancelled_event_returns_partial_report(self):
        path = self.archive()
        cancel = threading.Event()
        cancel.set()
        report = inspect_health([path], deep=True, cancel=cancel)
        self.assertTrue(report["cancelled"])
        self.assertFalse(report["enumeration_complete"])
        self.assertEqual(report["files"], [])
        self.assertTrue(report["issues"])

    def test_cancellation_during_crc_keeps_remaining_files_cancelled(self):
        self.archive("a.zipmod", payload=b"x" * (3 * health.CHUNK_BYTES))
        self.archive("b.zipmod")
        cancel = threading.Event()

        def progress(text, done, total):
            if text.startswith("CRC：") and "payload.bin（" in text:
                cancel.set()

        report = inspect_health([self.root], deep=True, cancel=cancel, progress=progress)
        self.assertTrue(report["cancelled"])
        self.assertEqual([r["status"] for r in report["files"]], ["cancelled", "cancelled"])
        self.assertTrue(all(not r["crc_checked"] and r["sha256"] is None for r in report["files"]))
        self.assertLess(report["summary"]["crc_bytes_read"], 3 * health.CHUNK_BYTES)

    def test_cancellation_during_sha_does_not_publish_partial_hash(self):
        path = self.archive(payload=b"x" * (3 * health.CHUNK_BYTES))
        cancel = threading.Event()

        def progress(text, done, total):
            if text.startswith("SHA-256：") and f"（{health.CHUNK_BYTES} 字节）" in text:
                cancel.set()

        report = inspect_health([path], deep=True, cancel=cancel, progress=progress)
        record = report["files"][0]
        self.assertTrue(report["cancelled"])
        self.assertEqual(record["status"], "cancelled")
        self.assertIsNone(record["sha256"])
        self.assertFalse(record["crc_checked"])
        self.assertEqual(report["summary"]["hashed_bytes"], path.stat().st_size + health.CHUNK_BYTES)

    def test_callable_cancellation_during_enumeration_is_supported(self):
        for index in range(10):
            self.archive(f"nested/{index}.zipmod")
        calls = 0

        def cancel():
            nonlocal calls
            calls += 1
            return calls >= 8

        report = inspect_health([self.root], cancel=cancel)
        self.assertTrue(report["cancelled"])
        self.assertFalse(report["enumeration_complete"])
        self.assertTrue(all(r["status"] == "cancelled" for r in report["files"]))

    def test_resource_limits_are_not_checked_not_invalid(self):
        path = self.archive(payload=b"x" * 2048)
        limits = {
            "MAX_MEMBER_BYTES": 1024,
            "MAX_ARCHIVE_UNCOMPRESSED": 1024,
            "MAX_ARCHIVE_BYTES": 1024,
            "MAX_TOTAL_HASH_BYTES": 1024,
            "MAX_TOTAL_UNCOMPRESSED": 1024,
            "MAX_MEMBERS": 1,
            "MAX_DIRECTORY_BYTES": 100,
            "MAX_FILE_SECONDS": -1,
        }
        for setting, value in limits.items():
            with self.subTest(setting=setting), patch.object(health, setting, value):
                record = inspect_health([path], deep=True)["files"][0]
                self.assertEqual(record["status"], "unsupported", record)
                self.assertFalse(record["crc_checked"])
                self.assertIsNone(record["sha256"])
                self.assertEqual(record["checks"]["crc"], "not_checked")
                self.assertTrue(any("not checked" in reason for reason in record["skipped"]))

    def test_scan_wide_decompression_budget_is_shared_between_archives(self):
        self.archive("a.zipmod", guid="a", payload=b"a" * 512)
        self.archive("b.zipmod", guid="b", payload=b"b" * 512)
        with patch.object(health, "MAX_TOTAL_UNCOMPRESSED", 1200):
            report = inspect_health([self.root], deep=True)
        self.assertEqual(report["files"][0]["status"], "ok")
        self.assertEqual(report["files"][1]["status"], "unsupported")
        self.assertTrue(any("整轮总解压量" in issue for issue in report["files"][1]["issues"]))
        self.assertLessEqual(report["summary"]["uncompressed_bytes"], 1200)

    def test_bad_crc_reads_still_consume_total_decompression_budget(self):
        first = self.archive("a.zipmod", guid="a", payload=b"a" * 2048)
        second = self.archive("b.zipmod", guid="b", payload=b"b" * 2048)
        self.corrupt_payload(first)
        self.corrupt_payload(second)
        with patch.object(health, "MAX_TOTAL_UNCOMPRESSED", 3000):
            report = inspect_health([self.root], deep=True)
        self.assertEqual(report["files"][0]["status"], "invalid")
        self.assertEqual(report["files"][1]["status"], "unsupported")
        self.assertLessEqual(report["summary"]["uncompressed_bytes"], 3000)

    def test_scan_wide_hash_budget_is_shared_between_archives(self):
        first = self.archive("a.zipmod", guid="a")
        self.archive("b.zipmod", guid="b")
        with patch.object(health, "MAX_TOTAL_HASH_BYTES", 2 * first.stat().st_size):
            report = inspect_health([self.root], deep=True)
        self.assertEqual(report["files"][0]["status"], "ok")
        self.assertEqual(report["files"][1]["status"], "unsupported")
        self.assertEqual(report["summary"]["hashed_bytes"], 2 * first.stat().st_size)

    def test_compression_ratio_limit_is_explicitly_skipped(self):
        path = self.archive(payload=b"x" * 20_000, compression=zipfile.ZIP_DEFLATED)
        with patch.object(health, "MAX_COMPRESSION_RATIO", 10):
            record = inspect_health([path], deep=True)["files"][0]
        self.assertEqual(record["status"], "unsupported")
        self.assertTrue(any("压缩比" in reason for reason in record["skipped"]))

    def test_lzma_is_not_claimed_safe_by_bounded_streaming(self):
        path = self.archive(compression=zipfile.ZIP_LZMA)
        for deep in (False, True):
            with self.subTest(deep=deep):
                record = inspect_health([path], deep=deep)["files"][0]
                self.assertEqual(record["status"], "unsupported")
                self.assertFalse(record["manifest_checked"])
                self.assertTrue(any("LZMA" in reason for reason in record["skipped"]))

    def test_unknown_compression_and_encryption_in_payload_are_not_checked(self):
        for local_field, central_field, value in ((8, 10, 99), (6, 8, 1)):
            with self.subTest(local_field=local_field):
                path = self.archive()
                with zipfile.ZipFile(path) as archive:
                    offset = archive.getinfo("abdata/payload.bin").header_offset
                data = bytearray(path.read_bytes())
                struct.pack_into("<H", data, offset + local_field, value)
                central = data.index(b"PK\x01\x02")
                name, extra, comment = struct.unpack_from("<HHH", data, central + 28)
                central += 46 + name + extra + comment
                self.assertEqual(data[central:central + 4], b"PK\x01\x02")
                struct.pack_into("<H", data, central + central_field, value)
                path.write_bytes(data)
                self.assertEqual(inspect_health([path])["files"][0]["status"], "ok")
                record = inspect_health([path], deep=True)["files"][0]
                self.assertEqual(record["status"], "unsupported")
                self.assertEqual(record["checks"]["crc"], "not_checked")
                self.assertFalse(record["crc_checked"])
                self.assertIsNone(record["sha256"])

    def test_shallow_manifest_budget_and_scan_deadline_are_bounded(self):
        self.archive("a.zipmod", guid="a")
        self.archive("b.zipmod", guid="b")
        with patch.object(health, "MAX_TOTAL_UNCOMPRESSED", 200):
            report = inspect_health([self.root])
        self.assertEqual(report["files"][0]["status"], "ok")
        self.assertEqual(report["files"][1]["status"], "unsupported")
        self.assertLessEqual(report["summary"]["uncompressed_bytes"], 200)
        with patch.object(health, "MAX_SCAN_SECONDS", -1):
            report = inspect_health([self.root])
        self.assertFalse(report["enumeration_complete"])
        self.assertEqual(report["files"], [])
        self.assertTrue(report["issues"])

    def test_large_manifest_metadata_is_not_retained_in_report(self):
        path = self.archive(guid="x" * 20_000)
        record = inspect_health([path], deep=True)["files"][0]
        self.assertEqual(record["status"], "unsupported", record)
        self.assertEqual(record["guid"], "")
        self.assertIsNone(record["sha256"])
        self.assertTrue(any("元数据" in reason for reason in record["skipped"]))

    def test_oversized_manifest_is_not_checked_rather_than_corrupt(self):
        path = self.archive(manifest=False)
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("manifest.xml", b" " * (2 * 1024 * 1024 + 1))
        for deep in (False, True):
            with self.subTest(deep=deep):
                record = inspect_health([path], deep=deep)["files"][0]
                self.assertEqual(record["status"], "unsupported")
                self.assertEqual(record["checks"]["manifest"], "not_checked")
                self.assertTrue(any("2 MiB" in reason for reason in record["skipped"]))

    def test_metadata_budget_is_shared_between_files(self):
        self.archive("a.zipmod", guid="a")
        self.archive("b.zipmod", guid="b")
        with patch.object(health, "MAX_TOTAL_METADATA_CHARS", 30):
            report = inspect_health([self.root])
        self.assertEqual(report["files"][0]["status"], "ok")
        self.assertEqual(report["files"][1]["status"], "unsupported")

    def test_cancel_during_initial_snapshot_does_not_parse_or_certify_file(self):
        path = self.archive(payload=b"x" * (3 * health.CHUNK_BYTES))
        cancel = threading.Event()

        def progress(text, done, total):
            if text.startswith("SHA-256 快照：") and f"（{health.CHUNK_BYTES} 字节）" in text:
                cancel.set()

        report = inspect_health([path], deep=True, cancel=cancel, progress=progress)
        record = report["files"][0]
        self.assertTrue(report["cancelled"])
        self.assertEqual(record["status"], "cancelled")
        self.assertFalse(record["manifest_checked"])
        self.assertFalse(record["crc_checked"])
        self.assertIsNone(record["sha256"])
        self.assertEqual(report["summary"]["hashed_bytes"], health.CHUNK_BYTES)

    def test_cancellation_from_final_callback_marks_report_cancelled(self):
        path = self.archive()
        cancel = threading.Event()

        def progress(text, done, total):
            if text == "检查完成":
                cancel.set()

        report = inspect_health([path], deep=True, cancel=cancel, progress=progress)
        self.assertTrue(report["cancelled"])
        self.assertEqual(report["files"][0]["status"], "ok")
        self.assertTrue(report["files"][0]["crc_checked"])

    def test_unreadable_missing_and_non_zip_inputs_are_reported(self):
        bad = self.root / "bad.zip"
        bad.write_bytes(b"not a zip")
        report = inspect_health([bad, self.root / "missing"])
        self.assertEqual(report["files"][0]["status"], "invalid")
        self.assertFalse(report["enumeration_complete"])
        self.assertTrue(report["skipped"])

    def test_changed_file_during_sha_invalidates_entire_deep_result(self):
        path = self.archive(payload=b"x" * 2048)
        changed = False

        def progress(text, done, total):
            nonlocal changed
            if not changed and text.startswith("SHA-256："):
                with path.open("ab") as stream:
                    stream.write(b"changed during scan")
                changed = True

        record = inspect_health([path], deep=True, progress=progress)["files"][0]
        self.assertTrue(changed)
        self.assertNotEqual(record["status"], "ok")
        self.assertFalse(record["crc_checked"])
        self.assertIsNone(record["sha256"])
        self.assertTrue(any("变化" in issue for issue in record["issues"]))

    def test_same_size_rewrite_with_restored_mtime_is_detected(self):
        path = self.archive()
        before = path.stat()
        changed = False

        def progress(text, done, total):
            nonlocal changed
            if not changed and text.startswith("SHA-256："):
                self.corrupt_payload(path)
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                changed = True

        record = inspect_health([path], deep=True, progress=progress)["files"][0]
        self.assertTrue(changed)
        self.assertNotEqual(record["status"], "ok")
        self.assertFalse(record["crc_checked"])
        self.assertIsNone(record["sha256"])
        self.assertTrue(any("变化" in issue for issue in record["issues"]))

    def test_completed_file_changed_before_report_is_not_identical(self):
        first = self.archive("a.zipmod")
        second = self.root / "b.zipmod"
        shutil.copyfile(first, second)
        changed = False

        def progress(text, done, total):
            nonlocal changed
            if text == "正在检查：b.zipmod":
                with first.open("ab") as stream:
                    stream.write(b"changed after checking a")
                changed = True

        report = inspect_health([self.root], deep=True, progress=progress)
        self.assertTrue(changed)
        self.assertIsNone(report["files"][0]["sha256"])
        self.assertFalse(report["files"][0]["crc_checked"])
        self.assertEqual(report["duplicates"][0]["classification"], "unchecked")

    def test_real_junction_or_symlink_does_not_escape_selected_root(self):
        inside = self.archive("selected/inside.zipmod", guid="inside")
        outside = self.archive("outside/outside.zipmod", guid="outside")
        link = self.root / "selected" / "escape"
        self.directory_link(link, outside.parent)
        report = inspect_health([inside.parent, link / outside.name])
        self.assertEqual([r["guid"] for r in report["files"]], ["inside"])
        self.assertTrue(any("junction" in issue for issue in report["issues"]))
        self.assertFalse(report["enumeration_complete"])

    def test_directory_replaced_by_junction_before_read_is_refused(self):
        selected = self.archive("selected/sub/inside.zipmod", guid="inside")
        outside = self.archive("outside/inside.zipmod", guid="outside")
        changed = False

        def progress(text, done, total):
            nonlocal changed
            if text == "正在检查：inside.zipmod":
                selected.parent.rename(selected.parent.with_name("old-sub"))
                self.directory_link(selected.parent, outside.parent)
                changed = True

        record = inspect_health([selected.parent.parent], deep=True, progress=progress)["files"][0]
        self.assertTrue(changed)
        self.assertEqual(record["status"], "unsupported")
        self.assertEqual(record["guid"], "")
        self.assertIsNone(record["sha256"])

    def test_enumeration_limits_report_incomplete_scope(self):
        self.archive("a.zipmod")
        self.archive("sub/b.zipmod")
        for setting, value in (("MAX_FILES", 1), ("MAX_DEPTH", 0), ("MAX_SCAN_ENTRIES", 1)):
            with self.subTest(setting=setting), patch.object(health, setting, value):
                report = inspect_health([self.root])
                self.assertFalse(report["enumeration_complete"])
                self.assertTrue(report["skipped"])

    def test_argument_validation_does_not_treat_deep_string_as_true(self):
        for kwargs in ({"deep": "False"}, {"game": "future"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                inspect_health([self.root], **kwargs)
        with self.assertRaises(ValueError):
            inspect_health(str(self.root))

    def test_manager_integration_excludes_recycle_and_preserves_synthetic_inputs(self):
        from kks_missing_mod_resolver.manager import Manager

        live = self.archive("game/mods/live.zipmod")
        backup = self.archive("game/mods_backup/backup.zipmod")
        library = self.archive("library/library.zipmod")
        shutil.copyfile(live, backup)
        shutil.copyfile(live, library)
        self.archive("game/mods_backup/.recycle/job/recycled.zipmod")
        before = {p: p.read_bytes() for p in self.root.rglob("*.zipmod")}
        manager = Manager(self.root / "isolated-state")
        settings = manager.store.settings()
        settings.update(game_root=str(self.root / "game"), library_paths=[str(library.parent)])
        manager.store.save_settings(settings)

        report = manager.health(deep=True, include_library=True)

        self.assertEqual(report["kind"], "health")
        self.assertEqual(report["summary"]["files"], 3)
        self.assertEqual({r["location"] for r in report["files"]}, {"installed", "backup", "library"})
        self.assertEqual(report["duplicates"][0]["classification"], "identical")
        self.assertEqual(set(report["duplicates"][0]["paths"]), {str(live), str(backup), str(library)})
        self.assertTrue(all(r["crc_checked"] and r["sha256"] for r in report["files"]))
        saved = json.loads(Path(report["history_path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["files"], report["files"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*.zipmod")})


if __name__ == "__main__":
    unittest.main()
