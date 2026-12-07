"""仅临时合成 CSV/ZIP 与回环 HTTP；不读取游戏目录或访问真实模组源。"""

import csv
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlsplit
import warnings
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kks_missing_mod_resolver import catalog, downloads


HEADER = ["index", "url", "name", "time", "size", "guid", "md5"]


def csv_bytes(rows, header=True, bom=False):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    if header:
        writer.writerow(HEADER)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig" if bom else "utf-8")


def zip_bytes(guid="example.mod", games=("Koikatsu Sunshine",), *, xml=None,
              members=None, extra_bytes=0):
    if xml is None:
        xml = ('<manifest schema-ver="1"><guid>' + guid + '</guid>'
               + ''.join(f'<game>{game}</game>' for game in games) + '</manifest>')
    stream = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, value in (members if members is not None else [("manifest.xml", xml)]):
                archive.writestr(name, value)
            if extra_bytes:
                archive.writestr("payload.bin", b"x" * extra_bytes)
    return stream.getvalue()


class LocalHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.hits.append(self.path)
                route = self.server.routes.get(urlsplit(self.path).path, {"status": 404})
                body = route.get("body", b"")
                if route.get("delay_headers"):
                    time.sleep(route["delay_headers"])
                try:
                    self.send_response(route.get("status", 200))
                    length = route.get("length", len(body))
                    if length is not None:
                        self.send_header("Content-Length", str(length))
                    for name, value in route.get("headers", {}).items():
                        self.send_header(name, value)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if route.get("delay_body"):
                        prefix = route.get("prefix", 0)
                        self.wfile.write(body[:prefix])
                        self.wfile.flush()
                        time.sleep(route["delay_body"])
                        body = body[prefix:]
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.server.routes = {}
        cls.server.hits = []
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="catalog-downloads-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "中文临时目录"
        self.root.mkdir()
        self.cache = self.root / "缓存"
        self.destination = self.root / "下载"
        self.server.routes = {}
        self.server.hits = []
        self.client = catalog.CatalogClient(self.cache, self.base_url + "/catalog.csv")

    def serve(self, path, body=b"", **options):
        self.server.routes[path] = {"body": body, **options}
        return self.base_url + path

    def row(self, guid="example.mod", url=None, name="服装.zipmod", md5="", size="9.8M"):
        return ["1", url or self.base_url + "/mod.zipmod", name, "2026-12-07", size, guid, md5]

    def entry(self, body=None, **changes):
        body = zip_bytes() if body is None else body
        result = {"guid": "example.mod", "url": self.serve("/mod.zipmod", body),
                  "name": "服装.zipmod", "size_text": "9.8M",
                  "md5": hashlib.md5(body, usedforsecurity=False).hexdigest()}
        result.update(changes)
        return result

    def receipt(self, result):
        files = list(self.destination.glob("*.part.receipt.json"))
        self.assertTrue(files)
        receipts = [json.loads(path.read_text(encoding="utf-8")) for path in files]
        matching = [r for r in receipts if r.get("path") == result["path"]
                    and r.get("status") == result["status"]]
        self.assertTrue(matching, receipts)
        return matching[-1]

    def assert_failed_part(self, result, reason):
        self.assertEqual(result["status"], "failed", result)
        self.assertIn(reason, result["reason"])
        path = Path(result["path"])
        self.assertEqual(path.suffix, ".part")
        self.assertTrue(path.is_file())
        self.assertFalse((self.destination / "服装.zipmod").exists())
        self.assertEqual(result["bytes"], path.stat().st_size)
        self.assertEqual(result["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(self.receipt(result)["status"], "failed")


class CatalogTests(LocalHTTPTests):
    def test_seven_columns_duplicate_candidates_bom_and_quoted_name(self):
        payload = csv_bytes([self.row(guid=" example.mod ", name='中文, "外套".zipmod'),
                             self.row(url=self.base_url + "/other.zipmod")], bom=True)
        self.serve("/catalog.csv", payload)
        progress = []
        result = self.client.load(progress=lambda *args: progress.append(args))
        self.assertEqual(set(result), {"entries", "issues", "source", "fetched_at", "from_cache", "stale", "metadata"})
        self.assertEqual(result["metadata"]["csv_sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(len(result["entries"]), 2)
        self.assertEqual(result["entries"][0]["name"], '中文, "外套".zipmod')
        self.assertEqual(result["entries"][0]["size_text"], "9.8M")
        self.assertEqual(len(catalog.lookup(result, " example.mod ")), 2)
        self.assertEqual(catalog.lookup(result, "EXAMPLE.MOD"), [])
        self.assertEqual(result["issues"], [])
        self.assertFalse(result["from_cache"])
        self.assertFalse(result["stale"])
        self.assertIsNotNone(datetime.fromisoformat(result["fetched_at"]).tzinfo)
        self.assertEqual(result["source"], self.base_url + "/catalog.csv")
        self.assertEqual(progress[-1][1:], (len(payload), len(payload)))
        self.assertEqual(self.server.hits, ["/catalog.csv"])

    def test_filter_cached_kk_kks_ec_folder_rules_and_unknown_paths(self):
        folders = {
            "kk": ["Exclusive KK", "KK_MaterialEditor", "KK_UncensorSelector"],
            "kks": ["Exclusive KKS", "KKS_Maps", "KKS_MaterialEditor", "KKS_UncensorSelector"],
            "ec": ["Exclusive EC", "EC_Fixes", "EC_UncensorSelector"],
            "common": ["Shared", "Unknown future folder"],
        }
        rows = []
        for group, names in folders.items():
            for name in names:
                url = self.base_url + "/download/KKEC/" + quote("Sideloader Modpack - " + name) + "/a.zipmod"
                rows.append(self.row(guid=group, url=url))
        rows.append(self.row(guid="common", url=self.base_url + "/elsewhere.zipmod"))
        self.serve("/catalog.csv", csv_bytes(rows, header=False))
        kks = self.client.load("KKS")
        kk = self.client.load("KK")
        self.assertEqual({e["guid"] for e in kks["entries"]}, {"kks", "common"})
        self.assertEqual({e["guid"] for e in kk["entries"]}, {"kk", "common"})
        self.assertEqual(len(kks["entries"]), 7)
        self.assertEqual(len(kk["entries"]), 6)
        self.assertTrue(kk["from_cache"])
        self.assertEqual(self.server.hits, ["/catalog.csv"])

    def test_offline_import_function_and_client_persist_source(self):
        path = self.root / "离线目录.csv"
        path.write_bytes(csv_bytes([self.row()]))
        with patch.object(catalog, "_open_http", side_effect=AssertionError("离线不应联网")):
            standalone = catalog.import_file(path, "kks")
            imported = self.client.import_file(path, "kks")
            cached = self.client.load()
        self.assertEqual(standalone["entries"], imported["entries"])
        self.assertEqual(imported["source"], str(path))
        self.assertFalse(imported["from_cache"])
        self.assertTrue(cached["from_cache"])
        self.assertFalse(cached["stale"])
        self.assertEqual(cached["source"], str(path))
        self.assertEqual(cached["fetched_at"], imported["fetched_at"])

    def test_force_failure_preserves_cached_source_and_date(self):
        self.serve("/catalog.csv", csv_bytes([self.row()]))
        fresh = self.client.load()
        cache_path = next(self.cache.glob("catalog-*.json"))
        saved = cache_path.read_bytes()
        self.serve("/catalog.csv", status=503)
        result = self.client.load(force=True)
        self.assertTrue(result["from_cache"])
        self.assertTrue(result["stale"])
        self.assertEqual(result["source"], fresh["source"])
        self.assertEqual(result["fetched_at"], fresh["fetched_at"])
        self.assertIn("503", "；".join(result["issues"]))
        self.assertEqual(cache_path.read_bytes(), saved)

    def test_cached_and_cache_only_never_network_even_expired_forced_or_missing(self):
        with patch.object(catalog, "_open_http", side_effect=AssertionError("离线入口不得联网")):
            missing = self.client.cached()
            self.assertEqual(missing["entries"], [])
            self.assertTrue(missing["stale"])
            self.assertFalse(self.cache.exists())
            source = self.root / "本地.csv"
            source.write_bytes(csv_bytes([self.row()]))
            self.client.import_file(source)
            path = next(self.cache.glob("catalog-*.json"))
            data = json.loads(path.read_text(encoding="utf-8"))
            data["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            path.write_text(json.dumps(data), encoding="utf-8")
            before = path.read_bytes()
            for result in (self.client.cached(), self.client.load(cache_only=True, force=True)):
                self.assertEqual(len(result["entries"]), 1)
                self.assertTrue(result["stale"])
                self.assertTrue(result["from_cache"])
                self.assertEqual(result["fetched_at"], data["fetched_at"])
            self.assertEqual(path.read_bytes(), before)
            path.write_text("broken", encoding="utf-8")
            result = self.client.load(cache_only=True)
            self.assertEqual(result["entries"], [])
            self.assertTrue(result["issues"])
        self.assertEqual(self.server.hits, [])

    def test_expired_cache_refreshes_and_bad_import_falls_back_offline(self):
        self.serve("/catalog.csv", csv_bytes([self.row()]))
        self.client.load()
        path = next(self.cache.glob("catalog-*.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        data["fetched_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        path.write_text(json.dumps(data), encoding="utf-8")
        self.serve("/catalog.csv", csv_bytes([self.row(guid="new.mod")]))
        self.assertEqual(self.client.load()["entries"][0]["guid"], "new.mod")
        with patch.object(catalog, "_open_http", side_effect=AssertionError("导入失败不应联网")):
            result = self.client.import_file(self.root / "不存在.csv")
        self.assertTrue(result["stale"])
        self.assertTrue(result["from_cache"])
        self.assertEqual(result["entries"][0]["guid"], "new.mod")

    def test_bad_rows_are_reported_and_invalid_md5_is_not_trusted(self):
        self.serve("/catalog.csv", csv_bytes([
            self.row(md5="NOT-A-HASH"), self.row(guid=""),
            self.row(url="file:///C:/private.zip"), ["bad", "row"],
        ]))
        result = self.client.load()
        self.assertEqual(len(result["entries"]), 1)
        self.assertEqual(result["entries"][0]["md5"], "")
        self.assertEqual(len(result["issues"]), 4)
        self.assertTrue(all(any('\u4e00' <= c <= '\u9fff' for c in issue) for issue in result["issues"]))

    def test_bad_payload_does_not_replace_cache(self):
        self.serve("/catalog.csv", csv_bytes([self.row()]))
        self.client.load()
        cache_path = next(self.cache.glob("catalog-*.json"))
        old = cache_path.read_bytes()
        for payload in (b"<html>error</html>", b"\xff", b'"unterminated',
                        csv_bytes([self.row(guid=""), ["invalid"]])):
            with self.subTest(payload=payload[:50]):
                self.serve("/catalog.csv", payload)
                result = self.client.load(force=True)
                self.assertTrue(result["stale"], result)
                self.assertTrue(result["from_cache"], result)
                self.assertEqual(cache_path.read_bytes(), old)

    def test_empty_header_is_valid_but_empty_body_is_not(self):
        self.serve("/catalog.csv", csv_bytes([]))
        result = self.client.load()
        self.assertFalse(result["stale"])
        self.assertEqual(result["entries"], [])
        self.serve("/catalog.csv", b"")
        self.assertTrue(self.client.load(force=True)["stale"])

    def test_corrupt_cache_and_write_failure_have_chinese_issues(self):
        self.serve("/catalog.csv", csv_bytes([self.row()]))
        self.client.load()
        next(self.cache.glob("catalog-*.json")).write_text("not-json", encoding="utf-8")
        recovered = self.client.load()
        self.assertFalse(recovered["from_cache"])
        self.assertIn("缓存不可用", "；".join(recovered["issues"]))
        with patch.object(self.client, "_save_cache", side_effect=OSError("模拟磁盘失败")):
            result = self.client.load(force=True)
        self.assertFalse(result["stale"])
        self.assertEqual(len(result["entries"]), 1)
        self.assertIn("缓存写入失败", "；".join(result["issues"]))

    def test_cache_is_isolated_by_url_and_verifies_payload_hash(self):
        self.serve("/catalog.csv", csv_bytes([self.row()]))
        self.client.load()
        self.serve("/another.csv", status=404)
        other = catalog.CatalogClient(self.cache, self.base_url + "/another.csv").load()
        self.assertFalse(other["from_cache"])
        self.assertEqual(other["entries"], [])
        path = next(self.cache.glob("catalog-*.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sha256"] = "0" * 64
        path.write_text(json.dumps(data), encoding="utf-8")
        self.serve("/catalog.csv", status=503)
        result = self.client.load()
        self.assertEqual(result["entries"], [])
        self.assertIn("摘要不符", "；".join(result["issues"]))

    def test_catalog_32mib_limit_advertised_streamed_and_local(self):
        self.assertEqual(catalog.MAX_CATALOG_BYTES, 32 * 1024 * 1024)
        self.serve("/catalog.csv", b"", length=catalog.MAX_CATALOG_BYTES + 1)
        self.assertIn("32 MiB", "；".join(self.client.load()["issues"]))
        self.serve("/catalog.csv", b"x" * (catalog.MAX_CATALOG_BYTES + 1), length=None)
        self.assertIn("32 MiB", "；".join(self.client.load()["issues"]))
        path = self.root / "过大.csv"
        with path.open("wb") as stream:
            stream.truncate(catalog.MAX_CATALOG_BYTES + 1)
        self.assertIn("32 MiB", "；".join(self.client.import_file(path)["issues"]))

    def test_catalog_limit_is_inclusive(self):
        payload = csv_bytes([self.row()])
        self.serve("/catalog.csv", payload)
        with patch.object(catalog, "MAX_CATALOG_BYTES", len(payload)):
            self.assertFalse(self.client.load()["stale"])

    def test_content_length_short_response_and_timeout(self):
        payload = csv_bytes([self.row()])
        self.serve("/catalog.csv", payload, length=len(payload) + 1)
        self.assertIn("Content-Length", "；".join(self.client.load()["issues"]))
        self.serve("/catalog.csv", payload, delay_body=0.15)
        with patch.object(catalog, "REQUEST_TIMEOUT", 0.03):
            result = self.client.load()
        self.assertIn("超时", "；".join(result["issues"]))

    def test_cancel_before_request_and_mid_stream(self):
        stop = threading.Event()
        stop.set()
        result = self.client.load(cancel=stop)
        self.assertIn("取消", "；".join(result["issues"]))
        self.assertEqual(self.server.hits, [])
        stop.clear()
        self.serve("/catalog.csv", csv_bytes([self.row()] * 2000))
        result = self.client.load(cancel=stop, progress=lambda text, done, total: stop.set() if done else None)
        self.assertIn("取消", "；".join(result["issues"]))
        self.assertFalse(list(self.cache.glob("catalog-*.json")))

    def test_url_and_game_restrictions_and_redirects(self):
        for url in ("file:///tmp/catalog.csv", "ftp://example.invalid/catalog.csv", "http://a:b@127.0.0.1/", "http://127.0.0.1/\n"):
            with self.subTest(url=url):
                result = catalog.CatalogClient(self.cache, url).load()
                self.assertEqual(result["entries"], [])
                self.assertTrue(result["issues"])
        self.assertTrue(self.client.load(game="ec")["issues"])
        self.assertEqual(self.server.hits, [])
        self.serve("/catalog.csv", status=302, headers={"Location": self.base_url + "/final.csv"})
        self.serve("/final.csv", csv_bytes([self.row()]))
        result = self.client.load()
        self.assertEqual(result["source"], self.base_url + "/final.csv")
        self.serve("/catalog.csv", status=302, headers={"Location": "ftp://example.invalid/private"})
        self.assertTrue(self.client.load(force=True)["stale"])


class DownloadTests(LocalHTTPTests):
    def test_success_hash_receipt_and_progress_ignore_approximate_size(self):
        body = zip_bytes(extra_bytes=100000)
        entry = self.entry(body, md5=hashlib.md5(body, usedforsecurity=False).hexdigest().upper())
        progress = []
        result = downloads.download_entry(entry, self.destination, progress=lambda *args: progress.append(args))
        self.assertEqual(set(result), {"status", "path", "sha256", "bytes", "reason", "compatibility",
                                       "receipt_path", "attempts", "resume", "resumed_bytes"})
        self.assertEqual(result["status"], "downloaded", result)
        self.assertEqual(Path(result["path"]).read_bytes(), body)
        self.assertEqual(result["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["bytes"], len(body))
        self.assertEqual(progress[-1][1:], (len(body), len(body)))
        self.assertEqual(sorted(p[1] for p in progress), [p[1] for p in progress])
        receipt = self.receipt(result)
        receipt_path = Path(result["receipt_path"])
        self.assertTrue(receipt_path.is_absolute())
        self.assertEqual(receipt_path.parent, self.destination.resolve())
        self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8")), receipt)
        self.assertEqual(receipt["receipt_path"], result["receipt_path"])
        self.assertEqual(result["attempts"], [{
            "url": entry["url"], "resolved_url": entry["url"], "status": "downloaded", "error": "",
            "bytes": len(body), "content_length": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "md5": hashlib.md5(body, usedforsecurity=False).hexdigest(),
        }])
        self.assertEqual(receipt["attempts"], result["attempts"])
        self.assertEqual(receipt["manifest"]["guid"], entry["guid"])
        self.assertFalse(receipt["resume_supported"])
        self.assertFalse(list(self.destination.glob("*.part")))
        self.assertEqual(result["compatibility"], "declared")

    def test_unknown_content_length_and_no_md5_are_honest(self):
        body = zip_bytes()
        entry = self.entry(body, md5="")
        self.serve("/mod.zipmod", body, length=None)
        progress = []
        result = downloads.download_entry(entry, self.destination, progress=lambda *args: progress.append(args))
        self.assertEqual(result["status"], "downloaded", result)
        self.assertIn("未提供可用 MD5", result["reason"])
        self.assertIsNone(self.receipt(result)["content_length"])
        self.assertEqual(progress[0][2], 0)

    def test_existing_verified_md5_skips_network(self):
        body = zip_bytes()
        entry = self.entry(body)
        self.destination.mkdir()
        target = self.destination / entry["name"]
        target.write_bytes(body)
        before = target.stat().st_mtime_ns
        result = downloads.download_entry(entry, self.destination)
        self.assertEqual(result["status"], "exists", result)
        self.assertEqual(target.stat().st_mtime_ns, before)
        self.assertEqual(result["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(self.server.hits, [])
        self.assertEqual(self.receipt(result)["status"], "exists")

    def test_without_md5_existing_file_requires_downloaded_content_match(self):
        body = zip_bytes()
        entry = self.entry(body, md5="")
        self.destination.mkdir()
        target = self.destination / entry["name"]
        target.write_bytes(body)
        result = downloads.download_entry(entry, self.destination)
        self.assertEqual(result["status"], "exists", result)
        self.assertEqual(self.server.hits, ["/mod.zipmod"])
        self.assertEqual(target.read_bytes(), body)
        self.assertFalse(list(self.destination.glob("*.part")))

    def test_same_name_different_file_is_never_overwritten(self):
        entry = self.entry()
        self.destination.mkdir()
        target = self.destination / entry["name"]
        target.write_bytes(b"unrelated existing file")
        for md5 in (entry["md5"], ""):
            with self.subTest(md5=bool(md5)):
                result = downloads.download_entry({**entry, "md5": md5}, self.destination)
                self.assertEqual(result["status"], "failed", result)
                self.assertIn("未覆盖", result["reason"])
                self.assertEqual(target.read_bytes(), b"unrelated existing file")
                self.assertTrue(Path(result["path"]).is_file())

    def test_wrong_md5_keeps_complete_part_and_receipt(self):
        result = downloads.download_entry(self.entry(md5="0" * 32), self.destination)
        self.assert_failed_part(result, "MD5")

    def test_guid_and_game_validation_precede_promotion(self):
        cases = [
            (zip_bytes(guid="another.mod"), "GUID"),
            (zip_bytes(games=("Koikatu",)), "game"),
            (zip_bytes(games=()), "未声明 game"),
            (zip_bytes(games=("UnknownGame",)), "game"),
        ]
        for body, reason in cases:
            with self.subTest(reason=reason, body=body[:30]):
                self.assert_failed_part(downloads.download_entry(self.entry(body), self.destination), reason)

    def test_game_spellings_and_multiple_declarations(self):
        for game, names in (("kks", ("KoikatsuSunshine",)), ("kks", ("Koikatu Sunshine",)),
                            ("kk", ("Koikatu",)), ("kk", ("Koikatsu Party",)),
                            ("kks", ("Koikatu", "Koikatsu Sunshine"))):
            with self.subTest(game=game, names=names):
                body = zip_bytes(games=names)
                entry = self.entry(body, name=f"{len(self.server.hits)}.zipmod")
                result = downloads.download_entry(entry, self.destination, game=game)
                self.assertEqual(result["status"], "downloaded", result)

    def test_allow_unknown_game_is_explicit_and_never_allows_declared_mismatch(self):
        body = zip_bytes(games=())
        entry = self.entry(body)
        strict = downloads.download_entry(entry, self.destination)
        self.assert_failed_part(strict, "未声明 game")
        allowed = downloads.download_entry(entry, self.destination, allow_unknown_game=True)
        self.assertEqual(allowed["status"], "downloaded", allowed)
        self.assertEqual(allowed["compatibility"], "undeclared")
        self.assertIn("未声明游戏，需游戏内验证", allowed["reason"])
        self.assertEqual(self.receipt(allowed)["compatibility"], "undeclared")
        self.assertTrue(self.receipt(allowed)["allow_unknown_game"])
        existing = downloads.download_entry(entry, self.destination, allow_unknown_game=True)
        self.assertEqual(existing["status"], "exists", existing)
        self.assertEqual(existing["compatibility"], "undeclared")
        mismatched = self.entry(zip_bytes(games=("Koikatu",)), name="不匹配.zipmod")
        result = downloads.download_entry(mismatched, self.destination, allow_unknown_game=True)
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("不匹配", result["reason"])
        self.assertFalse((self.destination / "不匹配.zipmod").exists())
        result = downloads.download_entry(entry, self.destination, allow_unknown_game="true")
        self.assertEqual(result["status"], "failed")

    def test_bad_zip_root_duplicates_schema_and_doctype_are_rejected(self):
        valid = '<manifest schema-ver="1"><guid>example.mod</guid><game>Koikatsu Sunshine</game></manifest>'
        cases = [
            (b"not zip", "ZIP"),
            (zip_bytes(members=[("nested/manifest.xml", valid)]), "根目录"),
            (zip_bytes(members=[("manifest.xml", valid), ("MANIFEST.XML", valid)]), "多个"),
            (zip_bytes(xml=valid.replace('schema-ver="1"', 'schema-ver="2"')), "schema"),
            (zip_bytes(xml='<!DOCTYPE manifest []>' + valid), "DOCTYPE"),
        ]
        for body, reason in cases:
            with self.subTest(reason=reason):
                self.assert_failed_part(downloads.download_entry(self.entry(body), self.destination), reason)

    def test_short_transfer_and_timeout_keep_actual_received_bytes(self):
        body = zip_bytes(extra_bytes=10000)
        entry = self.entry(body)
        self.serve("/mod.zipmod", body[:100], length=len(body))
        result = downloads.download_entry(entry, self.destination)
        self.assert_failed_part(result, "Content-Length")
        self.assertEqual(result["bytes"], 100)
        self.serve("/mod.zipmod", body, prefix=100, delay_body=0.15)
        with patch.object(catalog, "REQUEST_TIMEOUT", 0.03):
            result = downloads.download_entry(entry, self.destination)
        self.assert_failed_part(result, "超时")
        self.assertEqual(result["bytes"], 100)

    def test_cancel_retains_part_and_next_attempt_does_not_resume(self):
        body = zip_bytes(extra_bytes=3 * catalog.CHUNK_BYTES)
        entry = self.entry(body)
        stop = threading.Event()
        result = downloads.download_entry(entry, self.destination, cancel=stop,
                                          progress=lambda text, done, total: stop.set() if done else None)
        self.assertEqual(result["status"], "cancelled", result)
        partial = Path(result["path"])
        saved = partial.read_bytes()
        self.assertGreater(len(saved), 0)
        self.assertLess(len(saved), len(body))
        self.assertEqual(result["bytes"], len(saved))
        self.assertFalse(self.receipt(result)["resume_supported"])
        self.assertFalse((self.destination / entry["name"]).exists())
        resumed = downloads.download_entry(entry, self.destination)
        self.assertEqual(resumed["status"], "downloaded", resumed)
        self.assertEqual(partial.read_bytes(), saved)
        self.assertEqual(Path(resumed["path"]).read_bytes(), body)

    def test_pre_cancel_and_invalid_entries_make_no_request(self):
        entry = self.entry()
        result = downloads.download_entry(entry, self.destination, cancel=lambda: True)
        self.assertEqual(result["status"], "cancelled")
        for changes in ({"url": "file:///private.zip"}, {"url": "ftp://example.invalid/file.zip"},
                        {"guid": "  "}, {"md5": "not-a-checksum"}):
            with self.subTest(changes=changes):
                result = downloads.download_entry({**entry, **changes}, self.destination)
                self.assertEqual(result["status"], "failed", result)
        self.assertEqual(self.server.hits, [])
        self.assertFalse(self.destination.exists())

    def test_safe_chinese_filename_traversal_reserved_and_url_fallback(self):
        cases = [("../../中文衣服.zipmod", "中文衣服.zipmod"),
                 (r"C:\outside\CON.zipmod", "_CON.zipmod"),
                 ("evil.exe", "evil.exe.zipmod"),
                 ("a\x00b?.ZIP", "a_b_.zip"),
                 ("..%2f..%2f外套.zipmod", "外套.zipmod"),
                 ("", "mod.zipmod")]
        for name, safe in cases:
            with self.subTest(name=name):
                result = downloads.download_entry(self.entry(name=name), self.destination)
                self.assertEqual(result["status"], "downloaded", result)
                self.assertEqual(Path(result["path"]).name, safe)
                self.assertEqual(Path(result["path"]).parent, self.destination.resolve())
        self.assertFalse((self.root / "中文衣服.zipmod").exists())

    def test_redirect_schemes_http_errors_and_partial_responses_are_rejected(self):
        entry = self.entry()
        for options, reason in [
            ({"status": 404}, "404"),
            ({"status": 206}, "非完整"),
            ({"headers": {"Content-Encoding": "gzip"}}, "压缩"),
            ({"status": 302, "headers": {"Location": "ftp://example.invalid/file.zip"}}, "HTTP"),
        ]:
            with self.subTest(options=options):
                self.serve("/mod.zipmod", b"", **options)
                self.assert_failed_part(downloads.download_entry(entry, self.destination), reason)

    def test_http_redirect_can_download_verified_zip(self):
        body = zip_bytes()
        entry = self.entry(body)
        self.serve("/mod.zipmod", status=302, headers={"Location": self.base_url + "/final.zip"})
        self.serve("/final.zip", body)
        result = downloads.download_entry(entry, self.destination)
        self.assertEqual(result["status"], "downloaded", result)
        self.assertEqual(self.receipt(result)["resolved_url"], self.base_url + "/final.zip")

    def test_name_collision_at_publish_does_not_overwrite_racing_file(self):
        entry = self.entry()

        def competing_writer(text, done, total):
            if "保存正式文件" in text:
                (self.destination / entry["name"]).write_bytes(b"created by another writer")

        result = downloads.download_entry(entry, self.destination, progress=competing_writer)
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual((self.destination / entry["name"]).read_bytes(), b"created by another writer")
        self.assertTrue(Path(result["path"]).is_file())

    def test_cancel_at_validation_prevents_promotion(self):
        entry = self.entry()
        stop = threading.Event()

        def stop_before_save(text, done, total):
            if "保存正式文件" in text:
                stop.set()

        result = downloads.download_entry(entry, self.destination, cancel=stop, progress=stop_before_save)
        self.assertEqual(result["status"], "cancelled", result)
        self.assertFalse((self.destination / entry["name"]).exists())
        self.assertTrue(Path(result["path"]).exists())

    def test_destination_symlink_and_symlink_parent_are_rejected(self):
        actual = self.root / "其他位置"
        actual.mkdir()
        link = self.root / "目录链接"
        try:
            link.symlink_to(actual, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"系统未允许创建符号链接：{exc}")
        entry = self.entry()
        for destination in (link, link / "新子目录"):
            result = downloads.download_entry(entry, destination)
            self.assertEqual(result["status"], "failed", result)
            self.assertIn("重定向", result["reason"])
        self.assertEqual(list(actual.iterdir()), [])
        self.assertEqual(self.server.hits, [])

    @unittest.skipUnless(os.name == "nt", "junction 仅用于 Windows")
    def test_destination_windows_junction_is_rejected(self):
        actual = self.root / "junction目标"
        actual.mkdir()
        link = self.root / "junction入口"
        command = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(actual)],
                                 capture_output=True, timeout=5)
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertTrue(link.is_junction())
        result = downloads.download_entry(self.entry(), link / "新子目录")
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("重定向", result["reason"])
        self.assertEqual(list(actual.iterdir()), [])
        self.assertEqual(self.server.hits, [])


if __name__ == "__main__":
    unittest.main()
