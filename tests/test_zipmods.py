"""只用临时合成 ZIP 验证 manifest 读取边界。"""

import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest
import warnings
import zipfile


MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "kks_missing_mod_resolver"
    / "zipmods.py"
)


class ReadManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not MODULE_PATH.is_file():
            cls.read_manifest = None
            return
        spec = importlib.util.spec_from_file_location("zipmods_under_test", MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.read_manifest = staticmethod(module.read_manifest)

    def setUp(self):
        self.assertIsNotNone(self.read_manifest, "尚未实现 read_manifest")
        temporary = tempfile.TemporaryDirectory(prefix="zipmods-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def archive(self, entries, name="sample.zipmod", compression=zipfile.ZIP_STORED):
        path = self.directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
            with zipfile.ZipFile(path, "w", compression=compression) as archive:
                for member, content in entries:
                    archive.writestr(member, content)
        return path

    def manifest(self, body="", guid="current.mod", schema="1", game=True):
        game_xml = "<game>KoikatsuSunshine</game>" if game else ""
        return (
            f'<manifest schema-ver="{schema}"><guid>{guid}</guid>'
            f"{game_xml}{body}</manifest>"
        )

    def parse(self, xml, **kwargs):
        return self.read_manifest(self.archive([("manifest.xml", xml)], **kwargs))

    def assert_issue(self, result, fragment):
        self.assertTrue(result["issues"], result)
        self.assertTrue(any(fragment in issue for issue in result["issues"]), result)
        for issue in result["issues"]:
            self.assertIsInstance(issue, str)
            self.assertRegex(issue, r"[\u4e00-\u9fff]")

    def test_chinese_path_metadata_and_declared_game_order(self):
        xml = self.manifest(
            "<name> 春日服装 </name><version> 1.2 </version><author> 作者甲 </author>"
            "<game> Koikatsu </game><game> </game><game>KoikatsuSunshine</game>",
            guid="  example.春日 \n",
        )
        path = self.archive([("manifest.xml", xml)], name="中文目录/春日衣服.zipmod")
        for source in (path, str(path)):
            with self.subTest(source=type(source).__name__):
                self.assertEqual(
                    self.read_manifest(source),
                    {
                        "path": str(path),
                        "guid": "example.春日",
                        "name": "春日服装",
                        "version": "1.2",
                        "author": "作者甲",
                        "games": ["KoikatsuSunshine", "Koikatsu", "KoikatsuSunshine"],
                        "migrations": [],
                        "issues": [],
                        "status": "ok",
                    },
                )

    def test_optional_metadata_is_empty_without_filename_guesses(self):
        result = self.parse(self.manifest(), name="猜测作者-猜测名称-v999.zip")
        self.assertEqual(result["status"], "ok")
        self.assertEqual((result["name"], result["version"], result["author"]), ("", "", ""))

    def test_missing_or_blank_game_does_not_claim_compatibility(self):
        for body in ("", "<game> \n </game>", "<other><game>KoikatsuSunshine</game></other>"):
            with self.subTest(body=body):
                result = self.parse(self.manifest(body, game=False))
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["games"], [])
                self.assert_issue(result, "兼容性")
                self.assert_issue(result, "未")

    def test_missing_empty_and_whitespace_guid_are_invalid(self):
        for guid_xml in ("", "<guid/>", "<guid> \n\t </guid>"):
            with self.subTest(guid=guid_xml):
                result = self.parse(f'<manifest schema-ver="1">{guid_xml}</manifest>')
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["guid"], "")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, "guid")

    def test_duplicate_guid_is_not_arbitrarily_selected(self):
        result = self.parse(self.manifest("<guid>another.mod</guid>"))
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["guid"], "")
        self.assert_issue(result, "guid")

    def test_missing_schema_is_invalid(self):
        for attribute in ("", ' schema-ver=""'):
            with self.subTest(attribute=attribute):
                result = self.parse(f"<manifest{attribute}><guid>mod</guid></manifest>")
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, "schema-ver")

    def test_unknown_schema_does_not_interpret_migrations(self):
        for schema in ("0", "2", "01", "1.0", " 1 ", "未来"):
            with self.subTest(schema=schema):
                result = self.parse(
                    self.manifest(
                        '<migrationInfo><info migrationType="StripAll" guidOld="old"/></migrationInfo>',
                        schema=schema,
                    )
                )
                self.assertEqual(result["status"], "unsupported")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, "schema-ver")

    def test_migrate_defaults_type_and_target_even_when_blank(self):
        for attributes in ("", ' migrationType="" guidNew=""', ' migrationType="  " guidNew="  "'):
            with self.subTest(attributes=attributes):
                result = self.parse(
                    self.manifest(
                        f'<migrationInfo><info guidOld=" old.mod " category=" co_top " '
                        f'idOld=" 123 " idNew="456"{attributes}/></migrationInfo>',
                        guid=" current.mod ",
                    )
                )
                self.assertEqual(result["status"], "ok")
                self.assertEqual(
                    result["migrations"],
                    [{"type": "Migrate", "old_guid": "old.mod", "new_guid": "current.mod",
                      "category": "co_top", "id_old": 123, "id_new": 456}],
                )

    def test_explicit_migrate_target_and_numeric_category_are_preserved(self):
        result = self.parse(self.manifest(
            '<migrationInfo><info migrationType="Migrate" guidOld="old" guidNew=" other.mod " '
            'category="105" idOld="0" idNew="+42"/></migrationInfo>'
        ))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["migrations"], [
            {"type": "Migrate", "old_guid": "old", "new_guid": "other.mod",
             "category": "105", "id_old": 0, "id_new": 42},
        ])

    def test_migrate_requires_each_field_without_fabricating_zero_ids(self):
        complete = {"guidOld": "old", "category": "co_top", "idOld": "123", "idNew": "456"}
        for field in complete:
            for value in (None, "", "   "):
                with self.subTest(field=field, value=value):
                    attributes = complete.copy()
                    if value is None:
                        del attributes[field]
                    else:
                        attributes[field] = value
                    xml_attributes = " ".join(f'{key}="{item}"' for key, item in attributes.items())
                    result = self.parse(self.manifest(
                        f"<migrationInfo><info {xml_attributes}/></migrationInfo>"
                    ))
                    self.assertEqual(result["status"], "invalid")
                    self.assertEqual(result["migrations"], [])
                    self.assert_issue(result, field)

    def test_invalid_ids_are_not_coerced_into_valid_migrations(self):
        for field in ("idOld", "idNew"):
            for value in ("abc", "1.5", "0x10", "1_000", "１２３", "2147483648", "-2147483649"):
                with self.subTest(field=field, value=value):
                    attributes = {"idOld": "1", "idNew": "2"}
                    attributes[field] = value
                    result = self.parse(self.manifest(
                        '<migrationInfo><info guidOld="old" category="co_top" '
                        f'idOld="{attributes["idOld"]}" idNew="{attributes["idNew"]}"/>'
                        '</migrationInfo>'
                    ))
                    self.assertEqual(result["status"], "invalid")
                    self.assertEqual(result["migrations"], [])
                    self.assert_issue(result, field)

    def test_signed_int32_id_boundaries_are_preserved(self):
        result = self.parse(self.manifest(
            '<migrationInfo><info guidOld="old" category="co_top" '
            'idOld="-2147483648" idNew="2147483647"/></migrationInfo>'
        ))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["migrations"][0]["id_old"], -2147483648)
        self.assertEqual(result["migrations"][0]["id_new"], 2147483647)

    def test_migrate_all_and_strip_all_need_no_category_or_ids(self):
        for migration_type in ("MigrateAll", "StripAll"):
            for extra in ("", ' category="invalid" idOld="invalid" idNew="invalid"'):
                with self.subTest(migration_type=migration_type, extra=extra):
                    result = self.parse(self.manifest(
                        f'<migrationInfo><info migrationType="{migration_type}" '
                        f'guidOld=" old "{extra}/></migrationInfo>'
                    ))
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(result["migrations"], [
                        {"type": migration_type, "old_guid": "old", "new_guid": "current.mod",
                         "category": None, "id_old": None, "id_new": None},
                    ])

    def test_all_migration_types_still_require_old_guid(self):
        for migration_type in ("MigrateAll", "StripAll"):
            for attributes in ("", ' guidOld=""', ' guidOld="  "'):
                with self.subTest(migration_type=migration_type, attributes=attributes):
                    result = self.parse(self.manifest(
                        f'<migrationInfo><info migrationType="{migration_type}"'
                        f'{attributes}/></migrationInfo>'
                    ))
                    self.assertEqual(result["status"], "invalid")
                    self.assertEqual(result["migrations"], [])
                    self.assert_issue(result, "guidOld")

    def test_unknown_type_is_reported_and_not_accepted_as_a_migration(self):
        for migration_type in ("未来类型", "migrate", "0", "Migrate, StripAll"):
            with self.subTest(migration_type=migration_type):
                result = self.parse(self.manifest(
                    f'<migrationInfo><info migrationType="{migration_type}" guidOld="old" '
                    'category="co_top" idOld="1" idNew="2"/></migrationInfo>'
                ))
                self.assertEqual(result["status"], "unsupported")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, migration_type)

    def test_mixed_entries_preserve_valid_occurrences_and_report_each_bad_entry(self):
        result = self.parse(self.manifest(
            '<migrationInfo>'
            '<info migrationType="MigrateAll" guidOld="same" guidNew="target"/>'
            '<info migrationType="FutureType" guidOld="unknown"/>'
            '<info guidOld="broken"/>'
            '<info migrationType="StripAll" guidOld="strip"/>'
            '<info migrationType="MigrateAll" guidOld="same" guidNew="target"/>'
            '</migrationInfo>'
        ))
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["migrations"], [
            {"type": "MigrateAll", "old_guid": "same", "new_guid": "target",
             "category": None, "id_old": None, "id_new": None},
            {"type": "StripAll", "old_guid": "strip", "new_guid": "current.mod",
             "category": None, "id_old": None, "id_new": None},
            {"type": "MigrateAll", "old_guid": "same", "new_guid": "target",
             "category": None, "id_old": None, "id_new": None},
        ])
        for fragment in ("FutureType", "category", "idOld", "idNew"):
            self.assert_issue(result, fragment)

    def test_only_direct_migration_info_entries_are_used(self):
        result = self.parse(self.manifest(
            '<other><migrationInfo><info migrationType="StripAll" guidOld="nested"/>'
            '</migrationInfo></other>'
            '<info migrationType="StripAll" guidOld="outside"/>'
        ))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["migrations"], [])

    def test_only_root_manifest_is_read_and_archive_is_unchanged(self):
        path = self.archive([
            ("manifest.xml", self.manifest()),
            ("nested/manifest.xml", "not XML"),
            ("other.xml", "not XML"),
            ("../must-not-extract.bin", b"synthetic payload"),
        ])
        before = path.read_bytes()
        files_before = set(self.directory.rglob("*"))
        result = self.read_manifest(path)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["guid"], "current.mod")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(set(self.directory.rglob("*")), files_before)

    def test_nested_alias_and_directory_entries_do_not_replace_root_manifest(self):
        for member in ("nested/manifest.xml", "./manifest.xml", "../manifest.xml",
                       "/manifest.xml", "nested\\manifest.xml", "manifest.xml/"):
            with self.subTest(member=member):
                result = self.read_manifest(self.archive([(member, self.manifest())]))
                self.assertEqual(result["status"], "invalid")
                self.assert_issue(result, "根目录")

    def test_empty_zip_is_missing_a_manifest(self):
        result = self.read_manifest(self.archive([]))
        self.assertEqual(result["status"], "invalid")
        self.assert_issue(result, "manifest.xml")

    def test_duplicate_root_entries_are_rejected_even_when_identical(self):
        for second in (self.manifest(), self.manifest(guid="different.mod")):
            with self.subTest(second=second):
                path = self.archive([("manifest.xml", self.manifest()), ("manifest.xml", second)])
                result = self.read_manifest(path)
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["guid"], "")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, "多个")

    def test_case_variant_root_entries_are_also_ambiguous(self):
        result = self.read_manifest(self.archive([
            ("manifest.xml", self.manifest()), ("Manifest.XML", self.manifest(guid="other")),
        ]))
        self.assertEqual(result["status"], "invalid")
        self.assert_issue(result, "多个")

    def test_case_variant_single_root_manifest_is_read(self):
        result = self.read_manifest(self.archive([("Manifest.XML", self.manifest())]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["guid"], "current.mod")

    def test_bad_and_truncated_zip_return_chinese_issues(self):
        path = self.archive([("manifest.xml", self.manifest())])
        truncated = path.read_bytes()[:-22]
        for contents in (b"", b"not a zip", b"PK\x03\x04broken", truncated):
            with self.subTest(contents=contents[:20]):
                path.write_bytes(contents)
                result = self.read_manifest(path)
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, "ZIP")

    def test_nonexistent_path_and_directory_return_chinese_issues(self):
        for path in (self.directory / "不存在.zipmod", self.directory):
            with self.subTest(path=path):
                result = self.read_manifest(path)
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["path"], str(path))
                self.assert_issue(result, "读取")

    def test_crc_error_is_not_accepted(self):
        path = self.archive([("manifest.xml", self.manifest())])
        payload = path.read_bytes().replace(b"current.mod", b"corrupt.mod", 1)
        path.write_bytes(payload)
        result = self.read_manifest(path)
        self.assertEqual(result["status"], "invalid")
        self.assert_issue(result, "ZIP")

    def test_corrupt_deflate_is_reported_without_leaking_a_decompressor_exception(self):
        path = self.archive([("manifest.xml", self.manifest())], compression=zipfile.ZIP_DEFLATED)
        payload = bytearray(path.read_bytes())
        filename_length, extra_length = struct.unpack_from("<HH", payload, 26)
        payload[30 + filename_length + extra_length] = 7  # DEFLATE 保留块类型。
        path.write_bytes(payload)
        result = self.read_manifest(path)
        self.assertEqual(result["status"], "invalid")
        self.assert_issue(result, "ZIP")

    def test_unknown_zip_compression_is_unsupported(self):
        path = self.archive([("manifest.xml", self.manifest())])
        payload = bytearray(path.read_bytes())
        central = payload.index(b"PK\x01\x02")
        struct.pack_into("<H", payload, 8, 99)
        struct.pack_into("<H", payload, central + 10, 99)
        path.write_bytes(payload)
        result = self.read_manifest(path)
        self.assertEqual(result["status"], "unsupported")
        self.assert_issue(result, "压缩")

    def test_encrypted_manifest_is_unsupported(self):
        path = self.archive([("manifest.xml", self.manifest())])
        payload = bytearray(path.read_bytes())
        central = payload.index(b"PK\x01\x02")
        struct.pack_into("<H", payload, 6, 1)
        struct.pack_into("<H", payload, central + 8, 1)
        path.write_bytes(payload)
        result = self.read_manifest(path)
        self.assertEqual(result["status"], "unsupported")
        self.assert_issue(result, "加密")

    def test_xml_byte_size_limit_includes_exact_boundary(self):
        base = self.manifest().encode("utf-8")
        limit = 2 * 1024 * 1024
        for size, expected in ((limit, "ok"), (limit + 1, "invalid")):
            with self.subTest(size=size):
                payload = base.replace(b"</manifest>", b" " * (size - len(base)) + b"</manifest>")
                self.assertEqual(len(payload), size)
                result = self.parse(payload, compression=zipfile.ZIP_DEFLATED)
                self.assertEqual(result["status"], expected)
                if expected == "invalid":
                    self.assertEqual(result["guid"], "")
                    self.assert_issue(result, "2 MiB")

    def test_doctype_rejected_in_utf8_and_utf16_before_entity_expansion(self):
        declarations = (
            '<!DOCTYPE manifest>',
            '<!DOCTYPE manifest [<!ENTITY sample "expanded">]>',
            '<!DOCTYPE manifest SYSTEM "file:///nonexistent-synthetic.dtd">',
        )
        for declaration in declarations:
            for encoding in ("utf-8", "utf-16", "utf-16-le", "utf-16-be"):
                with self.subTest(declaration=declaration, encoding=encoding):
                    xml = declaration + self.manifest()
                    result = self.parse(xml.encode(encoding))
                    self.assertEqual(result["status"], "invalid")
                    self.assertEqual(result["guid"], "")
                    self.assert_issue(result, "DOCTYPE")

    def test_doctype_text_in_comment_or_cdata_is_not_a_declaration(self):
        result = self.parse(self.manifest(
            '<!-- <!DOCTYPE manifest> -->'
            '<name><![CDATA[<!DOCTYPE is just text]]></name>'
        ))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["name"], "<!DOCTYPE is just text")

    def test_utf16_manifest_without_doctype_is_supported(self):
        xml = '<?xml version="1.0" encoding="utf-16"?>' + self.manifest("<name>中文模组</name>")
        result = self.parse(xml.encode("utf-16"))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["name"], "中文模组")

    def test_unknown_xml_encoding_is_reported(self):
        result = self.parse(b'<?xml version="1.0" encoding="not-a-real-encoding"?>' + self.manifest().encode())
        self.assertEqual(result["status"], "unsupported")
        self.assert_issue(result, "编码")

    def test_malformed_xml_wrong_root_and_multiple_roots_are_invalid(self):
        for xml in (b"", b"\xff\xff", "<manifest", "<manifest></other>",
                    '<other schema-ver="1"><guid>mod</guid></other>',
                    self.manifest() + self.manifest()):
            with self.subTest(xml=str(xml)[:70]):
                result = self.parse(xml)
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["migrations"], [])
                self.assert_issue(result, "XML")


if __name__ == "__main__":
    unittest.main()
