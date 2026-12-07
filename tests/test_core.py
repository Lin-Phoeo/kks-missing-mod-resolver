import csv
from contextlib import nullcontext
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile
import zlib

import msgpack

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kks_missing_mod_resolver.containers import PNG, parse_card
from kks_missing_mod_resolver.references import UAR, read_card
from kks_missing_mod_resolver.resolver import resolve_reference
from kks_missing_mod_resolver.service import scan, collect_files
from kks_missing_mod_resolver.exporting import export_csv, export_json


def pack(obj):
    return msgpack.packb(obj, use_bin_type=True)


def text(value):
    value = value.encode()
    n, prefix = len(value), bytearray()
    while n > 127:
        prefix.append((n & 127) | 128)
        n >>= 7
    return bytes(prefix) + bytes([n]) + value


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\x00\x20\x40\x60")) + chunk(b"IEND", b"")


def extended(fields):
    return pack({UAR: [0, fields]})


def character(payload, marker="【KoiKatuCharaSun】"):
    header = pack({"lstInfo": [{"name": "KKEx", "version": "3", "pos": 0, "size": len(payload)}]})
    return struct.pack("<i", 100) + text(marker) + text("0.0.0") + struct.pack("<i", 0) + struct.pack("<i", len(header)) + header + struct.pack("<q", len(payload)) + payload


def extension(payload, version=3):
    return text("KKEx") + struct.pack("<ii", version, len(payload)) + payload


def mod(guid, **kw):
    return {"guid": guid, "status": "ok", "path": guid + ".zipmod", "games": [], "migrations": [], **kw}


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, data, name="角色.png"):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_real_png_iend_and_prefix(self):
        raw = b"prefix" + png() + character(extended({"info": [pack({"ModID": "foo"})]}))
        result = read_card(self.file(raw))
        self.assertEqual("parsed", result["status"])
        self.assertEqual(["foo"], [x["guid"] for x in result["references"]])

    def test_kk_card(self):
        r = parse_card(png() + character(extended({}), "【KoiKatuChara】"))
        self.assertEqual(r["kind"], "character")
        self.assertEqual(r["status"], "parsed")

    def test_raw_character_export_with_embedded_face_png(self):
        payload = extended({"info": [pack({"ModID": "raw-export"})]})
        normal = character(payload)
        prefix = struct.pack("<i", 100) + text("【KoiKatuCharaSun】") + text("0.0.0")
        raw = prefix + struct.pack("<i", len(png())) + png() + normal[len(prefix) + 4:]
        result = read_card(self.file(raw))
        self.assertEqual("parsed", result["status"])
        self.assertEqual("character_export", result["layout"])
        self.assertEqual(["raw-export"], [r["guid"] for r in result["references"]])

    def test_truncated_raw_export_not_accepted(self):
        raw = character(extended({}))[:-1]
        self.assertEqual("invalid", parse_card(raw)["status"])

    def test_scene_includes_embedded_characters_and_scalar_pattern(self):
        c = character(extended({"info": [pack({"ModID": "hair", "Slot": 5})]}))
        fields = {"itemInfo": [pack({"ModID": "room"})], "filterInfoGUID": "lut",
                  "patternInfo": [pack({"ObjectPatternInfo": {0: {"GUID": "pattern"}}})]}
        raw = png() + text("1.1.2.1") + c + text("【KStudio】") + extension(extended(fields))
        result = read_card(self.file(raw))
        self.assertEqual("scene", result["kind"])
        self.assertEqual({"hair", "room", "lut", "pattern"}, {x["guid"] for x in result["references"]})
        self.assertEqual("partial", result["status"])

    def test_coordinate(self):
        raw = png() + struct.pack("<i", 100) + text("【KoiKatuClothes】") + text("0.0.0") + text("衣服") + struct.pack("<i", 3) + b"abc" + extension(extended({"info": [pack({"ModID": "cloth"})]}))
        r = read_card(self.file(raw))
        self.assertEqual("coordinate", r["kind"])
        self.assertEqual("cloth", r["references"][0]["guid"])

    def test_bad_optional_coordinate_extension_is_partial(self):
        raw = png() + struct.pack("<i", 100) + text("【KoiKatuClothes】") + text("0.0.0") + text("衣服") + struct.pack("<i", 0)
        for tail in (extension(extended({}))[:-1], extension(extended({}), 42)):
            with self.subTest(tail=tail):
                r = parse_card(raw + tail)
                self.assertEqual("partial", r["status"])
                self.assertTrue(r["diagnostics"])
        self.assertEqual("parsed", parse_card(raw)["status"])

    def test_future_character_extension_is_not_decoded(self):
        raw = png() + character(extended({"info": [pack({"ModID": "future"})]}))
        raw = raw.replace(pack("version") + pack("3"), pack("version") + pack("9"))
        r = read_card(self.file(raw))
        self.assertEqual("partial", r["status"])
        self.assertEqual([], r["references"])

    def test_unknown_extension_version_does_not_claim_no_dependencies(self):
        raw = png() + text("1.1.2.1") + text("【KStudio】") + extension(extended({}), 42)
        r = read_card(self.file(raw))
        self.assertEqual("partial", r["status"])
        self.assertTrue(any("42" in x for x in r["diagnostics"]))

    def test_ordinary_image_unsupported(self):
        r = parse_card(png())
        self.assertEqual("unsupported", r["status"])

    def test_truncated_png(self):
        self.assertEqual("invalid", parse_card(png()[:-3])["status"])

    def test_duplicate_occurrences_not_lost(self):
        payload = extended({"info": [pack({"ModID": "x", "Slot": i}) for i in [1, 2]]})
        r = read_card(self.file(png() + character(payload)))
        self.assertEqual([1, 2], [r["slot"] for r in r["references"]])

    def test_invalid_entry_preserves_valid_references(self):
        payload = extended({"info": [b"\xc1", pack({"ModID": "x"})]})
        r = read_card(self.file(png() + character(payload)))
        self.assertEqual("partial", r["status"])
        self.assertEqual("x", r["references"][0]["guid"])

    def test_byte_search_decoys_are_not_dependencies(self):
        payload = pack({"another.plugin": [0, {"raw": pack({"ModID": "decoy"})}]})
        r = read_card(self.file(png() + character(payload)))
        self.assertEqual([], r["references"])
        self.assertIn("another.plugin", r["unhandled_plugins"])

    def test_duplicate_installed_guid(self):
        r = resolve_reference({"guid": "x"}, [mod("x"), mod("x", path="v2.zipmod")])
        self.assertEqual("duplicate", r["status"])

    def test_guid_matching_case_sensitive(self):
        self.assertEqual("missing", resolve_reference({"guid": "X"}, [mod("x")])["status"])

    def test_game_mismatch(self):
        self.assertEqual("incompatible", resolve_reference({"guid": "x"}, [mod("x", games=["Koikatsu"])])["status"])

    def test_local_library_is_not_installed(self):
        self.assertEqual("local_available", resolve_reference({"guid": "x"}, [], [mod("x")])["status"])

    def test_specific_migration_requires_matching_slot(self):
        rule = {"type": "Migrate", "old_guid": "old", "new_guid": "new", "category": "100", "id_old": 1, "id_new": 2}
        installed = [mod("new", migrations=[rule])]
        self.assertEqual("migrated", resolve_reference({"guid": "old", "category": 100, "slot": 1}, installed)["status"])
        self.assertEqual("missing", resolve_reference({"guid": "old", "category": 100, "slot": 3}, installed)["status"])
        self.assertEqual("migration_review", resolve_reference({"guid": "old"}, installed)["status"])

    def test_migration_target_must_be_present(self):
        rule = {"type": "MigrateAll", "old_guid": "old", "new_guid": "absent"}
        self.assertEqual("migration_review", resolve_reference({"guid": "old"}, [mod("new", migrations=[rule])])["status"])

    def test_migration_decimal_forms_and_unknown_symbol(self):
        for category, expected in [("+100", "migrated"), ("0100", "migrated"), ("co_top", "migration_review"), ("101", "missing")]:
            with self.subTest(category=category):
                rule = {"type": "Migrate", "old_guid": "old", "new_guid": "new", "category": category, "id_old": 1, "id_new": 2}
                r = resolve_reference({"guid": "old", "category": 100, "slot": 1}, [mod("new", migrations=[rule])])
                self.assertEqual(expected, r["status"])

    def test_stripall_not_proven_installed(self):
        rule = {"type": "StripAll", "old_guid": "old", "new_guid": "new"}
        self.assertEqual("migration_review", resolve_reference({"guid": "old"}, [mod("new", migrations=[rule])])["status"])

    def test_full_scan_export_does_not_mutate_inputs(self):
        card = self.file(png() + character(extended({"info": [pack({"ModID": "=evil", "Name": "图案"})]})))
        mods = self.root / "mods"
        mods.mkdir()
        archive = mods / "模组.zipmod"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("manifest.xml", '<manifest schema-ver="1"><guid>=evil</guid><game>Koikatsu Sunshine</game></manifest>')
        before = {p: p.read_bytes() for p in [card, archive]}
        report = scan([card], [mods])
        self.assertEqual(1, report["summary"]["references"])
        self.assertEqual("installed", report["results"][0]["status"])
        csv_path, json_path = self.root / "结果.csv", self.root / "结果.json"
        export_csv(report, csv_path)
        export_json(report, json_path)
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        self.assertEqual("'=evil", rows[1][1])
        self.assertEqual("=evil", json.loads(json_path.read_text(encoding="utf-8"))["results"][0]["guid"])
        with self.assertRaises(FileExistsError):
            export_json(report, json_path)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_cancellation(self):
        event = threading.Event()
        event.set()
        result = scan([self.root], [self.root], cancel=event)
        self.assertTrue(result["cancelled"])

    def test_cancel_during_final_card_is_reported(self):
        event = threading.Event()
        fake_card = {"path": "test.png", "status": "parsed", "references": [], "diagnostics": []}
        def finish_card(path):
            event.set()
            return fake_card
        with patch("kks_missing_mod_resolver.service.collect_files", side_effect=[([], []), ([], []), ([self.root / "test.png"], [])]), patch("kks_missing_mod_resolver.service.read_card", side_effect=finish_card):
            report = scan([self.root], [self.root], cancel=event)
        self.assertTrue(report["cancelled"])
        self.assertEqual(1, report["summary"]["cards"])

    def test_bad_directory_entry_does_not_skip_siblings(self):
        good = self.root / "good.zipmod"
        good.write_bytes(b"not-opened-here")
        class Entry:
            def __init__(self, path, bad=False):
                self.path, self.name, self.bad = str(path), path.name, bad
            def is_dir(self, follow_symlinks=True):
                if self.bad:
                    raise PermissionError("synthetic failure")
                return False
        entries = [Entry(self.root / "bad-link", True), Entry(good)]
        with patch("kks_missing_mod_resolver.service.os.scandir", return_value=nullcontext(iter(entries))):
            files, errors = collect_files([self.root], {".zipmod"}, threading.Event())
        self.assertEqual([good.resolve()], files)
        self.assertEqual(1, len(errors))
        self.assertIn("bad-link", errors[0])


if __name__ == "__main__":
    unittest.main()
