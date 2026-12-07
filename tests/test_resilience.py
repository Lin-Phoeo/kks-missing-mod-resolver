"""Cancellation, cache recovery and mirror retries use synthetic local inputs only."""
from email.message import Message
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

from test_catalog_downloads import csv_bytes, zip_bytes
from test_core import character, extended, pack, png, text, extension
from kks_missing_mod_resolver import catalog, downloads, service
from kks_missing_mod_resolver.references import read_card
from kks_missing_mod_resolver.storage import ScanCache
from kks_missing_mod_resolver.zipmods import read_manifest


class TemporaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kks-resilience-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)


class OfflineImportTests(TemporaryTests):
    def setUp(self):
        super().setUp()
        self.client = catalog.CatalogClient(self.root / "cache")
        self.old = self.root / "old.csv"
        self.old.write_bytes(csv_bytes([self.row("old")]))
        self.previous = self.client.import_file(self.old)
        self.cache_path = next((self.root / "cache").glob("*.json"))
        self.original_cache = self.cache_path.read_bytes()
        self.new = self.root / "new.csv"
        self.new.write_bytes(csv_bytes([self.row("new")] * 3000))
        self.network = patch.object(catalog, "_open_http", side_effect=AssertionError("offline import sent HTTP"))
        self.network.start()
        self.addCleanup(self.network.stop)

    @staticmethod
    def row(guid):
        return ["1", f"https://example.invalid/{guid}.zipmod", guid, "", "1K", guid, ""]

    def assert_cancelled(self, result):
        self.assertIn("取消", "；".join(result["issues"]))
        self.assertEqual(self.original_cache, self.cache_path.read_bytes())
        self.assertFalse(list(self.cache_path.parent.glob("*.tmp")))

    def test_precancel_does_not_open_input_or_cache(self):
        stop = threading.Event()
        stop.set()
        with patch.object(Path, "open", side_effect=AssertionError("cancelled import opened a file")):
            result = self.client.import_file(self.new, cancel=stop)
        self.assert_cancelled(result)

    def test_cancel_during_chunked_read_retains_old_catalog(self):
        stop, progress = threading.Event(), []

        def update(label, done, total):
            progress.append((done, total))
            if done > 0:
                stop.set()

        result = self.client.import_file(self.new, cancel=stop, progress=update)
        self.assert_cancelled(result)
        self.assertTrue(any(0 < done < total for done, total in progress))
        self.assertEqual(self.previous["entries"], result["entries"])
        self.assertEqual(self.previous["fetched_at"], result["fetched_at"])

    def test_cancel_while_parsing_does_not_publish(self):
        stop = threading.Event()
        original = catalog._include_url

        def include(url, game):
            if url.endswith("/new.zipmod"):
                stop.set()
            return original(url, game)

        with patch.object(catalog, "_include_url", side_effect=include):
            result = self.client.import_file(self.new, cancel=stop)
        self.assert_cancelled(result)

    def test_cancel_after_cache_temp_fsync_before_replace(self):
        stop = threading.Event()
        fsync = catalog.os.fsync

        def synced(descriptor):
            fsync(descriptor)
            stop.set()

        with patch.object(catalog.os, "fsync", side_effect=synced), \
             patch.object(catalog.os, "replace", wraps=catalog.os.replace) as replace:
            result = self.client.import_file(self.new, cancel=stop)
        self.assert_cancelled(result)
        replace.assert_not_called()

    def test_old_signature_and_callable_cancel_remain_supported(self):
        result = self.client.import_file(self.old, "kk")
        self.assertEqual("old", result["entries"][0]["guid"])
        self.original_cache = self.cache_path.read_bytes()
        cancelled = self.client.import_file(self.new, "kks", lambda: True)
        self.assert_cancelled(cancelled)

    def test_success_reports_read_progress_and_replaces_cache(self):
        events = []
        result = self.client.import_file(self.new, progress=lambda *args: events.append(args))
        self.assertEqual(3000, len(result["entries"]))
        size = self.new.stat().st_size
        self.assertTrue(any(done == size and total == size for _, done, total in events))
        self.assertEqual(result["entries"], self.client.cached()["entries"])


class ScanCacheRecoveryTests(TemporaryTests):
    def setUp(self):
        super().setUp()
        self.card = self.root / "card.png"
        self.card.write_bytes(png() + character(extended({"info": [pack({"ModID": "example.mod"})]})))
        self.mods = self.root / "mods"
        self.mods.mkdir()
        self.archive = self.mods / "mod.zipmod"
        self.archive.write_bytes(zip_bytes())
        self.cache_path = self.root / "scan-cache.json"
        self.card_value = read_card(self.card)
        self.manifest_value = read_manifest(self.archive)

    def cached(self, kind, path, item):
        key = kind + ":" + str(path.resolve()).casefold()
        self.cache_path.write_text(json.dumps({"version": 1, "items": {key: item}}), encoding="utf-8")
        return ScanCache(self.cache_path)

    def test_bad_items_and_missing_value_are_misses(self):
        signature = ScanCache.signature(self.card)
        for item in (None, "broken", [1], {"signature": signature},
                     {"signature": signature, "value": None},
                     {"signature": signature, "value": []}):
            with self.subTest(item=item):
                cache = self.cached("card", self.card, item)
                self.assertIsNone(cache.get("card", self.card))
                self.assertEqual((0, 1), (cache.hits, cache.misses))

    def test_bad_card_structures_and_nested_references_are_misses(self):
        changes = [
            {"status": []}, {"kind": None}, {"path": None}, {"diagnostics": "bad"},
            {"unhandled_plugins": None}, {"references": {}}, {"references": [None]},
            {"references": [{}]},
            {"references": [{**self.card_value["references"][0], "guid": []}]},
            {"references": [{**self.card_value["references"][0], "source_path": None}]},
            {"references": [{**self.card_value["references"][0], "label": []}]},
        ]
        for change in changes:
            with self.subTest(change=change):
                value = {**self.card_value, **change}
                cache = self.cached("card", self.card, {"signature": ScanCache.signature(self.card), "value": value})
                self.assertIsNone(cache.get("card", self.card))

    def test_bad_manifest_structures_and_migrations_are_misses(self):
        changes = [
            {"status": []}, {"guid": []}, {"guid": ""}, {"path": None}, {"name": None},
            {"games": "Koikatsu Sunshine"}, {"games": [None]}, {"issues": None},
            {"migrations": {}}, {"migrations": [None]}, {"migrations": [{}]},
            {"migrations": [{"type": "MigrateAll", "old_guid": [], "new_guid": "x"}]},
        ]
        for change in changes:
            with self.subTest(change=change):
                value = {**self.manifest_value, **change}
                cache = self.cached("manifest", self.archive, {"signature": ScanCache.signature(self.archive), "value": value})
                self.assertIsNone(cache.get("manifest", self.archive))

    def test_minimum_service_invalid_card_shape_is_safe(self):
        value = {"path": str(self.card), "status": "invalid", "kind": "unknown",
                 "references": [], "diagnostics": ["unreadable"]}
        cache = self.cached("card", self.card, {"signature": ScanCache.signature(self.card), "value": value})
        self.assertEqual(value, cache.get("card", self.card))

    def test_parsed_card_missing_plugin_coverage_is_not_a_hit(self):
        value = {key: item for key, item in self.card_value.items() if key != "unhandled_plugins"}
        cache = self.cached("card", self.card, {"signature": ScanCache.signature(self.card), "value": value})
        self.assertIsNone(cache.get("card", self.card))

    def test_actual_reader_contracts_can_hit_including_non_ok_results(self):
        scene = self.root / "scene.png"
        scene.write_bytes(png() + text("1.1.2.1") + text("【KStudio】") + extension(extended({})))
        image = self.root / "image.png"
        image.write_bytes(png())
        bad = self.root / "bad.zipmod"
        bad.write_bytes(b"not a zip")
        unknown = self.root / "unknown.zipmod"
        unknown.write_bytes(zip_bytes(xml='<manifest schema-ver="9"/>'))
        for kind, path, reader in [("card", self.card, read_card), ("card", scene, read_card),
                                   ("card", image, read_card), ("manifest", self.archive, read_manifest),
                                   ("manifest", bad, read_manifest), ("manifest", unknown, read_manifest)]:
            with self.subTest(kind=kind, path=path.name):
                value = reader(path)
                cache = self.cached(kind, path, {"signature": ScanCache.signature(path), "value": value})
                self.assertEqual(value, cache.get(kind, path))
                self.assertEqual((1, 0), (cache.hits, cache.misses))

    def test_real_scan_rereads_and_repairs_bad_nested_cache(self):
        items = {}
        for kind, path, value in [("card", self.card, {**self.card_value, "references": [{}]}),
                                  ("manifest", self.archive, {**self.manifest_value, "migrations": [{}]})]:
            items[kind + ":" + str(path.resolve()).casefold()] = {"signature": ScanCache.signature(path), "value": value}
        self.cache_path.write_text(json.dumps({"version": 1, "items": items}), encoding="utf-8")
        report = service.scan([self.card], [self.mods], cache=ScanCache(self.cache_path))
        self.assertEqual({"installed": 1}, report["summary"]["statuses"])
        self.assertEqual(2, report["cache"]["misses"])
        warm = service.scan([self.card], [self.mods], cache=ScanCache(self.cache_path))
        self.assertEqual(2, warm["cache"]["hits"])

    def test_invalid_cache_outer_shape_does_not_crash(self):
        for value in (None, [], "bad", {"version": 1, "items": []}):
            with self.subTest(value=value):
                self.cache_path.write_text(json.dumps(value), encoding="utf-8")
                self.assertIsNone(ScanCache(self.cache_path).get("card", self.card))


class Response(io.BytesIO):
    def __init__(self, body, url, length=None):
        super().__init__(body)
        self.url, self.status = url, 200
        self.headers = Message()
        self.headers["Content-Length"] = str(len(body) if length is None else length)

    def geturl(self):
        return self.url


class MirrorRetryTests(TemporaryTests):
    primary = "https://sideload.betterrepack.com/KKEC/a%20b.zipmod?source=sideload.betterrepack.com"
    secondary = "https://sideload2.betterrepack.com/KKEC/a%20b.zipmod?source=sideload.betterrepack.com"

    def setUp(self):
        super().setUp()
        self.body = zip_bytes()
        self.destination = self.root / "mods"
        self.entry = {"guid": "example.mod", "url": self.primary, "name": "mod.zipmod",
                      "md5": hashlib.md5(self.body).hexdigest(), "size_text": "1K"}

    def saved(self, result):
        path = Path(result["receipt_path"])
        self.assertTrue(path.is_file())
        return json.loads(path.read_text(encoding="utf-8"))

    def test_network_failure_retries_only_paired_host_in_both_directions(self):
        for first, second in ((self.primary, self.secondary), (self.secondary, self.primary)):
            with self.subTest(first=first):
                entry = {**self.entry, "url": first}
                with patch.object(downloads, "_open_http", side_effect=[urllib.error.URLError("offline"), Response(self.body, second)]) as opening:
                    result = downloads.download_entry(entry, self.destination / str(len(first)))
                self.assertEqual("downloaded", result["status"], result)
                self.assertEqual([first, second], [c.args[0] for c in opening.call_args_list])
                self.assertEqual([first, second], [a["url"] for a in result["attempts"]])
                self.assertTrue(result["attempts"][0]["error"])
                self.assertEqual("", result["attempts"][1]["error"])
                self.assertEqual(result["attempts"], self.saved(result)["attempts"])

    def test_partial_transfer_retries_with_fresh_bytes_hashes_and_length(self):
        partial = b"discard this partial first response"
        with patch.object(downloads, "_open_http", side_effect=[Response(partial, self.primary, len(partial) + 500), Response(self.body, self.secondary)]):
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("downloaded", result["status"], result)
        self.assertEqual(self.body, Path(result["path"]).read_bytes())
        self.assertEqual(len(self.body), result["bytes"])
        self.assertEqual(hashlib.sha256(self.body).hexdigest(), result["sha256"])
        self.assertEqual(len(partial), result["attempts"][0]["bytes"])
        self.assertEqual(len(self.body), result["attempts"][1]["content_length"])
        self.assertEqual(self.entry["md5"], self.saved(result)["actual_md5"])

    def test_read_reset_retries_and_keeps_partial_attempt_evidence(self):
        response = Response(b"prefix", self.primary, 1000)
        with patch.object(response, "read1", side_effect=[b"prefix", ConnectionResetError("reset")]), \
             patch.object(downloads, "_open_http", side_effect=[response, Response(self.body, self.secondary)]):
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("downloaded", result["status"], result)
        self.assertEqual(6, result["attempts"][0]["bytes"])
        self.assertIn("reset", result["attempts"][0]["error"])
        self.assertEqual(hashlib.sha256(b"prefix").hexdigest(), result["attempts"][0]["sha256"])
        self.assertEqual(hashlib.sha256(self.body).hexdigest(), result["sha256"])

    def test_malformed_http_length_is_not_mirror_retried(self):
        response = Response(self.body, self.primary)
        response.headers.replace_header("Content-Length", "invalid")
        with patch.object(downloads, "_open_http", return_value=response) as opening:
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"])
        self.assertEqual(1, opening.call_count)
        self.assertIn("Content-Length", result["attempts"][0]["error"])

    def test_standard_port_preserves_scheme_path_and_query_on_fallback(self):
        first = "http://sideload.betterrepack.com:80/a?next=sideload2.betterrepack.com"
        second = "http://sideload2.betterrepack.com:80/a?next=sideload2.betterrepack.com"
        with patch.object(downloads, "_open_http", side_effect=[TimeoutError(), Response(self.body, second)]) as opening:
            result = downloads.download_entry({**self.entry, "url": first}, self.destination)
        self.assertEqual("downloaded", result["status"])
        self.assertEqual([first, second], [call.args[0] for call in opening.call_args_list])

    def test_existing_verified_file_has_receipt_but_no_attempt(self):
        self.destination.mkdir()
        (self.destination / self.entry["name"]).write_bytes(self.body)
        with patch.object(downloads, "_open_http", side_effect=AssertionError("existing file must skip HTTP")):
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("exists", result["status"])
        self.assertEqual([], result["attempts"])
        self.assertEqual("exists", self.saved(result)["status"])

    def test_two_network_failures_keep_all_attempts(self):
        errors = [urllib.error.HTTPError(self.primary, 503, "unavailable", {}, None), TimeoutError("timeout")]
        with patch.object(downloads, "_open_http", side_effect=errors) as opening:
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"])
        self.assertEqual(2, opening.call_count)
        self.assertEqual([self.primary, self.secondary], [a["url"] for a in result["attempts"]])
        self.assertTrue(all(a["error"] for a in result["attempts"]))
        self.assertEqual(result["attempts"], self.saved(result)["attempts"])

    def test_no_fallback_after_integrity_or_game_rejection(self):
        cases = [({**self.entry, "md5": "0" * 32}, self.body),
                 ({**self.entry, "guid": "wrong"}, self.body),
                 ({**self.entry, "md5": ""}, zip_bytes(games=("Koikatsu",))),
                 ({**self.entry, "md5": ""}, b"bad zip")]
        for index, (entry, body) in enumerate(cases):
            with self.subTest(index=index), patch.object(downloads, "_open_http", side_effect=lambda url: Response(body, url)) as opening:
                result = downloads.download_entry(entry, self.destination / str(index))
            self.assertEqual("failed", result["status"])
            self.assertEqual(1, opening.call_count)
            self.assertEqual(1, len(result["attempts"]))
            self.assertTrue(result["attempts"][0]["error"])
            self.saved(result)

    def test_similar_hosts_path_mentions_and_nonstandard_ports_are_not_rewritten(self):
        urls = ["https://sideload.betterrepack.com.evil.invalid/a", "https://other.betterrepack.com/a",
                "https://example.invalid/sideload.betterrepack.com/a?host=sideload2.betterrepack.com",
                "https://sideload.betterrepack.com:8443/a"]
        for index, url in enumerate(urls):
            with self.subTest(url=url), patch.object(downloads, "_open_http", side_effect=urllib.error.URLError("offline")) as opening:
                result = downloads.download_entry({**self.entry, "url": url}, self.destination / str(index))
            self.assertEqual(1, opening.call_count)
            self.assertEqual([url], [a["url"] for a in result["attempts"]])

    def test_disk_write_failure_does_not_trigger_mirror(self):
        original = Path.open

        def open_file(path, mode="r", *args, **kwargs):
            if path.suffix == ".part" and mode == "wb":
                raise OSError("synthetic disk full")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", new=open_file), patch.object(downloads, "_open_http", side_effect=lambda url: Response(self.body, url)) as opening:
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"])
        self.assertIn("disk full", result["reason"])
        self.assertLessEqual(opening.call_count, 1)
        self.assertLessEqual(len(result["attempts"]), 1)

    def test_progress_callback_failure_is_not_a_network_retry(self):
        def progress(*args):
            raise OSError("progress callback failed")

        with patch.object(downloads, "_open_http", side_effect=lambda url: Response(self.body, url)) as opening:
            result = downloads.download_entry(self.entry, self.destination, progress=progress)
        self.assertEqual("failed", result["status"])
        self.assertEqual(1, opening.call_count)

    def test_cancel_after_primary_failure_stops_fallback(self):
        stop = threading.Event()

        def fail(url):
            stop.set()
            raise urllib.error.URLError("offline")

        with patch.object(downloads, "_open_http", side_effect=fail) as opening:
            result = downloads.download_entry(self.entry, self.destination, cancel=stop)
        self.assertEqual("cancelled", result["status"])
        self.assertEqual(1, opening.call_count)
        self.assertEqual([self.primary], [a["url"] for a in result["attempts"]])
        self.saved(result)

    def test_cancel_during_read_keeps_part_and_no_retry(self):
        stop = threading.Event()
        body = zip_bytes(extra_bytes=catalog.CHUNK_BYTES * 3)
        entry = {**self.entry, "md5": ""}
        with patch.object(downloads, "_open_http", side_effect=lambda url: Response(body, url)) as opening:
            result = downloads.download_entry(entry, self.destination, cancel=stop,
                progress=lambda text, done, total: stop.set() if done else None)
        self.assertEqual("cancelled", result["status"])
        self.assertEqual(1, opening.call_count)
        self.assertEqual(result["bytes"], Path(result["path"]).stat().st_size)
        self.assertEqual(result["attempts"], self.saved(result)["attempts"])

    def test_receipt_path_is_structured_for_success_and_early_cancel(self):
        with patch.object(downloads, "_open_http", side_effect=lambda url: Response(self.body, url)):
            result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("downloaded", self.saved(result)["status"])
        stop = threading.Event()
        stop.set()
        with patch.object(downloads, "_open_http", side_effect=AssertionError("pre-cancel must not request")):
            cancelled = downloads.download_entry(self.entry, self.destination, cancel=stop)
        self.assertEqual("", cancelled["receipt_path"])
        self.assertEqual([], cancelled["attempts"])


if __name__ == "__main__":
    unittest.main()
