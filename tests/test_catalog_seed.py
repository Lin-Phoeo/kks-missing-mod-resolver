"""Synthetic CSV and PyInstaller containers only; never read a real installation."""

import base64
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kks_missing_mod_resolver import catalog


HEADER = ["index", "url", "name", "time", "size", "guid", "md5"]
SOURCE_FIELDS = ["source_index", "source_url", "source_name", "source_time",
                 "source_size", "source_guid", "source_md5"]


def csv_bytes(rows, *, header=True, bom=True):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    if header:
        writer.writerow(HEADER)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig" if bom else "utf-8")


def row(index="1", name="[SampleAuthor] 外套.zipmod", guid="sample.mod", folder="Studio"):
    return [index, "https://example.invalid/download/KKEC/" +
            quote("Sideloader Modpack - " + folder) + "/FolderAuthor/item.zipmod",
            name, "2020-01-02 03:04", "2.3M", guid, "A" * 32]


def container_bytes(members, *, trailer=b"", python_version=312):
    """Build the documented CArchive layout, with an inert MZ prefix (no code)."""
    data, table = bytearray(), bytearray()
    for name, payload, compressed, kind in members:
        packed = zlib.compress(payload) if compressed else payload
        name_bytes = name.encode("utf-8") + b"\0"
        length = (18 + len(name_bytes) + 15) // 16 * 16
        table.extend(struct.pack("!IIIIBc", length, len(data), len(packed),
                                 len(payload), int(compressed), kind))
        table.extend(name_bytes.ljust(length - 18, b"\0"))
        data.extend(packed)
    cookie = struct.pack("!8sIIII64s", b"MEI\x0c\x0b\x0a\x0b\x0e",
                         len(data) + len(table) + 88, len(data), len(table),
                         python_version, b"python312.dll")
    return b"MZ" + b"synthetic inert stub\0" * 4 + data + table + cookie + trailer


class CatalogSeedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="catalog-seed-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "中文 空格"
        self.root.mkdir()
        self.client = catalog.CatalogClient(self.root / "cache", "https://example.invalid/catalog.csv")
        self.network = patch.object(catalog, "_open_http", side_effect=AssertionError("offline request"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def csv_file(self, rows, **options):
        path = self.root / "输入.csv"
        path.write_bytes(csv_bytes(rows, **options))
        return path

    def original_file(self, members=None, **options):
        members = members if members is not None else [
            ("step3_kk/d_download.csv", csv_bytes([row(), row(index="2")]), True, b"x"),
            ("step3_kk/d_url.csv", b"1,https://example.invalid/a,Sample,2020,2M\n", True, b"x"),
            ("step3/d_download.csv", csv_bytes([row(guid="wrong.game")]), True, b"x"),
            ("module.pyc", b"not Python bytecode; do not load", False, b"m"),
        ]
        path = self.root / "原程序.exe"
        path.write_bytes(container_bytes(members, **options))
        return path

    def test_metadata_is_searchable_and_seven_original_values_are_retained(self):
        source_row = row(index=" 001 ", name='  [SampleAuthor] 中文, "衣服"\n.zipmod  ', guid=" sample.mod ")
        path = self.csv_file([source_row])
        result = self.client.import_file(path)
        entry = result["entries"][0]
        self.assertTrue(set(SOURCE_FIELDS).issubset(entry), entry)
        self.assertEqual([entry[k] for k in SOURCE_FIELDS], source_row)
        self.assertEqual(entry["guid"], "sample.mod")
        self.assertEqual(entry["md5"], "a" * 32)
        self.assertEqual(entry["author"], "SampleAuthor")
        self.assertEqual(entry["author_source"], "filename")
        self.assertEqual(entry["category"], "Studio")
        self.assertEqual(entry["game_scope"], "shared")
        self.assertNotEqual(result["fetched_at"], entry["source_time"])
        self.assertEqual(result["metadata"]["csv_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(result["metadata"]["source_sha256"], result["metadata"]["csv_sha256"])
        self.assertEqual(result["metadata"]["source_type"], "csv")
        self.assertEqual(self.client.cached()["metadata"], result["metadata"])

    def test_author_hints_use_filename_then_known_url_folder_never_guid(self):
        rows = [row(name="[[SampleAuthor]] item.zipmod"), row(name="item.zipmod"),
                ["3", "https://example.invalid/[UrlAuthor]item.zipmod", "item.zipmod", "", "", "not.the.author", ""],
                ["4", "https://example.invalid/arbitrary/folder/item.zipmod", "item.zipmod", "", "", "not.the.author", ""]]
        entries = self.client.import_file(self.csv_file(rows))["entries"]
        self.assertEqual([(e.get("author"), e.get("author_source")) for e in entries],
                         [("SampleAuthor", "filename"), ("FolderAuthor", "url"),
                          ("UrlAuthor", "url"), ("", "")])
        self.assertEqual(entries[-1]["category"], "")
        self.assertEqual(entries[-1]["game_scope"], "unknown")

    def test_known_games_are_filtered_case_insensitively_and_unknown_is_honest(self):
        rows = [row(index=str(i), guid=scope, folder=folder) for i, (scope, folder) in enumerate([
            ("kk", "Exclusive KK"), ("kk", "KK_MaterialEditor"),
            ("kks", "Exclusive KKS"), ("kks", "KKS_Maps"),
            ("ec", "Exclusive EC"), ("ec", "EC_Fixes"),
            ("shared", "Exclusive KK KKS"), ("shared", "Studio"),
        ])]
        rows[4][1] = rows[4][1].lower()
        for game in ("EC", "AISHS2", "HS2"):
            rows.append([game, f"https://example.invalid/download/{game}/item.zipmod", "item", "", "", game, ""])
        rows.append(["x", "https://example.invalid/unknown/item.zipmod", "item", "", "", "unknown", ""])
        self.client.import_file(self.csv_file(rows))
        self.assertEqual([e["guid"] for e in self.client.cached("KKS")["entries"]],
                         ["kks", "kks", "shared", "shared", "unknown"])
        self.assertEqual([e["guid"] for e in self.client.cached("KK")["entries"]],
                         ["kk", "kk", "shared", "shared", "unknown"])
        for game in ("kk", "kks"):
            self.assertEqual([e["game_scope"] for e in self.client.cached(game)["entries"]],
                             [game, game, "shared", "shared", "unknown"])

    def test_future_category_remains_searchable_without_claiming_game_scope(self):
        result = self.client.import_file(self.csv_file([row(folder="Unknown future folder")]))
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(result["entries"][0]["category"], "Unknown future folder")
        self.assertEqual(result["entries"][0]["game_scope"], "unknown")

    def test_known_other_game_root_cannot_be_overridden_by_nested_kkec_name(self):
        source_row = row()
        source_row[1] = source_row[1].replace("/download/KKEC/", "/download/EC/KKEC/")
        result = self.client.import_file(self.csv_file([source_row]))
        self.assertEqual(result["entries"], [])

    def test_export_roundtrips_seven_cells_order_duplicates_and_invalid_md5(self):
        rows = [row(index=" 001 ", name=' [SampleAuthor] 中文, "衣服"\n.zipmod ', guid=" same.mod "),
                row(index="002", guid="same.mod"), row(index="003", folder="Exclusive KK")]
        rows[1][-1] = "not-a-hash"
        self.client.import_file(self.csv_file(rows))
        self.assertTrue(callable(getattr(self.client, "export_file", None)), "missing export_file")
        target = self.root / "导出.csv"
        saved = self.client.export_file(target)
        self.assertEqual(saved["path"], str(target))
        self.assertEqual(saved["count"], 2)
        self.assertEqual(saved["sha256"], hashlib.sha256(target.read_bytes()).hexdigest())
        self.assertTrue(target.read_bytes().startswith(b"\xef\xbb\xbf"))
        with target.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.reader(stream)), [HEADER, *rows[:2]])
        reloaded = catalog.import_file(target)
        self.assertEqual(reloaded["entries"], self.client.cached()["entries"])
        self.assertEqual(len(catalog.lookup(reloaded, "same.mod")), 2)
        self.assertEqual(reloaded["entries"][1]["md5"], "")

    def test_export_refuses_existing_file_and_does_not_change_cache(self):
        self.client.import_file(self.csv_file([row()]))
        self.assertTrue(callable(getattr(self.client, "export_file", None)), "missing export_file")
        cache = next((self.root / "cache").glob("catalog-*.json"))
        before = cache.read_bytes()
        target = self.root / "existing.csv"
        target.write_bytes(b"do not replace")
        with self.assertRaises(FileExistsError):
            self.client.export_file(target)
        self.assertEqual(target.read_bytes(), b"do not replace")
        self.assertEqual(cache.read_bytes(), before)

    def test_missing_or_corrupt_cache_does_not_create_empty_export(self):
        self.assertTrue(callable(getattr(self.client, "export_file", None)), "missing export_file")
        target = self.root / "out.csv"
        with self.assertRaises(ValueError):
            self.client.export_file(target)
        self.assertFalse(target.exists())
        self.client.import_file(self.csv_file([row()]))
        next((self.root / "cache").glob("catalog-*.json")).write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.client.export_file(target)
        self.assertFalse(target.exists())

    def test_header_only_catalog_and_expired_cache_are_exportable(self):
        self.client.import_file(self.csv_file([]))
        self.assertTrue(callable(getattr(self.client, "export_file", None)), "missing export_file")
        cache = next((self.root / "cache").glob("catalog-*.json"))
        data = json.loads(cache.read_text(encoding="utf-8"))
        data["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        cache.write_text(json.dumps(data), encoding="utf-8")
        before = cache.read_bytes()
        target = self.root / "empty.csv"
        result = self.client.export_file(target)
        self.assertEqual(result["count"], 0)
        self.assertTrue(result["stale"])
        self.assertEqual(list(csv.reader(io.StringIO(target.read_text(encoding="utf-8-sig")))), [HEADER])
        self.assertEqual(cache.read_bytes(), before)

    def test_original_extracts_only_kk_data_and_retains_both_source_hashes(self):
        path = self.original_file(trailer=b"synthetic signature trailer")
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        before = path.read_bytes()
        events = []
        result = self.client.import_original(path, progress=lambda *event: events.append(event))
        self.assertFalse(result["stale"], result)
        self.assertEqual([e["guid"] for e in result["entries"]], ["sample.mod", "sample.mod"])
        meta = result["metadata"]
        self.assertEqual(meta["source_type"], "original-exe")
        self.assertEqual(meta["source_sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(meta["csv_sha256"], hashlib.sha256(csv_bytes([row(), row(index="2")])).hexdigest())
        self.assertEqual(meta["archive_member"], "step3_kk/d_download.csv")
        self.assertEqual(meta["python_version"], "3.12")
        self.assertEqual(meta["companion_csv"]["member"], "step3_kk/d_url.csv")
        self.assertEqual(meta["companion_csv"]["sha256"], hashlib.sha256(b"1,https://example.invalid/a,Sample,2020,2M\n").hexdigest())
        self.assertTrue(events)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.client.cached()["metadata"], meta)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"原程序.exe", "cache"})

    def test_uncompressed_backslash_members_and_optional_url_csv(self):
        path = self.original_file([(r"step3_kk\d_download.csv", csv_bytes([row()]), False, b"x")])
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        result = self.client.import_original(path)
        self.assertFalse(result["stale"], result)
        self.assertEqual(len(result["entries"]), 1)
        self.assertNotIn("companion_csv", result["metadata"])

    def test_csv_packed_as_binary_resource_is_read_as_csv_without_loading_code(self):
        path = self.original_file([
            (r"step3_kk\d_download.csv", csv_bytes([row()]), True, b"b"),
            (r"step3_kk\d_url.csv", b"1,https://example.invalid/a,Sample,2020,2M\n", True, b"b"),
        ])
        result = self.client.import_original(path)
        self.assertFalse(result["stale"], result)
        self.assertEqual([e["guid"] for e in result["entries"]], ["sample.mod"])
        self.assertEqual(result["metadata"]["archive_member"], "step3_kk/d_download.csv")
        self.assertEqual(result["metadata"]["companion_csv"]["member"], "step3_kk/d_url.csv")

    def test_wrong_catalog_module_and_traversal_names_cannot_be_imported(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        for members in ([('step3/d_download.csv', csv_bytes([row()]), True, b"x")],
                        [('step3_kk/d_download.csv', csv_bytes([row()]), True, b"s")],
                        [('../step3_kk/d_download.csv', csv_bytes([row()]), True, b"x")],
                        [('step3_kk/d_url.csv', b"1,https://example.invalid/a,Sample,2020,2M", False, b"x")]):
            with self.subTest(name=members[0][0], kind=members[0][3]):
                result = self.client.import_original(self.original_file(members))
                self.assertTrue(result["stale"], result)
                self.assertEqual(result["entries"], [])
                self.assertFalse((self.root / "cache").exists())

    def test_duplicate_archive_targets_are_rejected_instead_of_last_one_wins(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        path = self.original_file([("step3_kk/d_download.csv", csv_bytes([row()]), True, b"x"),
                                   (r"step3_kk\d_download.csv", csv_bytes([row(guid="other")]), True, b"x")])
        result = self.client.import_original(path)
        self.assertTrue(result["stale"], result)
        self.assertEqual(result["entries"], [])
        self.assertIn("重复", " ".join(result["issues"]))

    def test_malformed_archives_leave_previous_cache_untouched(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        self.client.import_file(self.csv_file([row(guid="old.mod")]))
        cache = next((self.root / "cache").glob("catalog-*.json"))
        before = cache.read_bytes()
        good = container_bytes([("step3_kk/d_download.csv", csv_bytes([row()]), True, b"x")])
        cookie_at = len(good) - 88
        _, pkg, offset, _, _, _ = struct.unpack("!8sIIII64s", good[cookie_at:])
        toc_at = len(good) - pkg + offset
        bad_length = bytearray(good)
        struct.pack_into("!I", bad_length, toc_at, 0)
        bad_bounds = bytearray(good)
        struct.pack_into("!I", bad_bounds, toc_at + 4, len(good) + 1)
        bad_zlib = bytearray(good)
        bad_zlib[len(good) - pkg] ^= 255
        wrong_size = bytearray(good)
        struct.pack_into("!I", wrong_size, toc_at + 12, 1)
        for payload in (b"not a container", good[:-10], bytes(bad_length), bytes(bad_bounds),
                        bytes(bad_zlib), bytes(wrong_size)):
            with self.subTest(digest=hashlib.sha256(payload).hexdigest()[:8]):
                path = self.root / "bad.exe"
                path.write_bytes(payload)
                result = self.client.import_original(path)
                self.assertTrue(result["stale"], result)
                self.assertEqual(result["entries"][0]["guid"], "old.mod")
                self.assertEqual(cache.read_bytes(), before)

    def test_declared_and_decompressed_csv_limits_prevent_bombs(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        payload = csv_bytes([row(name="x" * 10000)])
        good = container_bytes([("step3_kk/d_download.csv", payload, True, b"x")])
        _, pkg, offset, _, _, _ = struct.unpack("!8sIIII64s", good[-88:])
        lied = bytearray(good)
        struct.pack_into("!I", lied, len(good) - pkg + offset + 12, 100)
        with patch.object(catalog, "MAX_CATALOG_BYTES", 1024):
            for data in (good, bytes(lied)):
                path = self.root / "large.exe"
                path.write_bytes(data)
                result = self.client.import_original(path)
                self.assertTrue(result["stale"], result)
                self.assertEqual(result["entries"], [])
        self.assertFalse((self.root / "cache").exists())

    def test_cancel_during_hash_extraction_and_save_keeps_original_cache(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        self.client.import_file(self.csv_file([row(guid="old.mod")]))
        cache = next((self.root / "cache").glob("catalog-*.json"))
        before = cache.read_bytes()
        source = self.original_file()
        for stage in ("摘要", "提取", "保存"):
            stop = threading.Event()

            def progress(text, done, total):
                if stage in text:
                    stop.set()

            with self.subTest(stage=stage):
                result = self.client.import_original(source, cancel=stop, progress=progress)
                self.assertTrue(result["stale"])
                self.assertIn("取消", " ".join(result["issues"]))
                self.assertEqual(cache.read_bytes(), before)

    def test_pre_cancel_does_not_open_source_or_create_cache(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        result = self.client.import_original(self.root / "absent.exe", cancel=lambda: True)
        self.assertIn("取消", " ".join(result["issues"]))
        self.assertFalse((self.root / "cache").exists())

    def test_original_change_during_extraction_is_detected(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        path = self.original_file()
        changed = []

        def progress(text, done, total):
            if "提取" in text and not changed:
                with path.open("ab") as stream:
                    stream.write(b"changed")
                changed.append(True)

        result = self.client.import_original(path, progress=progress)
        self.assertTrue(changed)
        self.assertTrue(result["stale"], result)
        self.assertEqual(result["entries"], [])
        self.assertFalse((self.root / "cache").exists())

    def test_legacy_cache_without_metadata_reads_offline_without_rewrite(self):
        source = self.csv_file([row()])
        self.client.import_file(source)
        cache = next((self.root / "cache").glob("catalog-*.json"))
        data = json.loads(cache.read_text(encoding="utf-8"))
        data.pop("metadata", None)
        data["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        cache.write_text(json.dumps(data), encoding="utf-8")
        before = cache.read_bytes()
        result = self.client.load(cache_only=True, force=True)
        self.assertIn("metadata", result)
        self.assertEqual(result["metadata"]["csv_sha256"], data["sha256"])
        self.assertEqual(result["fetched_at"], data["fetched_at"])
        self.assertTrue(result["stale"])
        self.assertEqual(cache.read_bytes(), before)

    def test_cached_provenance_hash_mismatch_is_not_displayed_as_verified(self):
        self.client.import_file(self.csv_file([row()]))
        cache = next((self.root / "cache").glob("catalog-*.json"))
        data = json.loads(cache.read_text(encoding="utf-8"))
        data["metadata"] = {"csv_sha256": "0" * 64, "source_sha256": "0" * 64, "source_type": "csv"}
        cache.write_text(json.dumps(data), encoding="utf-8")
        result = self.client.cached()
        self.assertEqual(result["entries"], [])
        self.assertTrue(result["stale"])

    def test_original_import_remains_isolated_by_configured_source_url(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        self.client.import_original(self.original_file())
        other = catalog.CatalogClient(self.root / "cache", "https://example.invalid/other.csv")
        result = other.cached()
        self.assertEqual(result["entries"], [])
        self.assertTrue(result["stale"])
        self.assertEqual(len(self.client.cached()["entries"]), 2)

    def test_original_and_csv_import_failure_preserve_provenance(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        original = self.client.import_original(self.original_file())
        bad = self.root / "bad.csv"
        bad.write_text("not,catalog", encoding="utf-8")
        for result in (self.client.import_file(bad), self.client.import_original(self.root / "missing.exe")):
            self.assertEqual(result["metadata"], original["metadata"])
            self.assertEqual(result["fetched_at"], original["fetched_at"])
            self.assertTrue(result["stale"])

    def test_cache_keeps_raw_csv_not_the_executable_or_companion_contents(self):
        self.assertTrue(callable(getattr(self.client, "import_original", None)), "missing import_original")
        self.client.import_original(self.original_file())
        cache = next((self.root / "cache").glob("catalog-*.json"))
        data = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(base64.b64decode(data["csv"]), csv_bytes([row(), row(index="2")]))
        self.assertNotIn("not Python bytecode", cache.read_text(encoding="utf-8"))
        self.assertEqual(len(list((self.root / "cache").iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
