"""Persistent resumes exercise download_entry against disposable loopback HTTP."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from test_catalog_downloads import zip_bytes
from kks_missing_mod_resolver import catalog, downloads, resume


class ResumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kks-resume-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.destination = self.root / "mods"
        self.body = zip_bytes(extra_bytes=4 * catalog.CHUNK_BYTES)
        self.requests = []
        self.etag = '"fixture-v1"'
        self.modified = None
        self.date = "Mon, 07 Dec 2026 10:05:00 GMT"
        self.mode = "range"
        self.routes = {}
        self.hold_bytes = 1024 * 1024 + 2 * catalog.CHUNK_BYTES
        self.hold = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append({"path": self.path, **dict(self.headers)})
                route = owner.routes.get(self.path.split("?")[0], {})
                body = route.get("body", owner.body)
                mode = route.get("mode", owner.mode)
                data, status = body, route.get("status", 200)
                headers = {}
                range_value = self.headers.get("Range")
                if range_value and mode != "ignore" and status == 200:
                    offset = int(range_value.removeprefix("bytes=").removesuffix("-"))
                    if offset >= len(data):
                        status, data = 416, b""
                        headers["Content-Range"] = f"bytes */{len(body)}"
                    else:
                        status, data = 206, data[offset:]
                        start = offset + (1 if mode == "wrong_offset" else 0)
                        total = len(body) + (1 if mode == "wrong_total" else 0)
                        headers["Content-Range"] = f"bytes {start}-{len(body)-1}/{total}"
                etag = route.get("etag", owner.etag)
                if etag:
                    headers["ETag"] = etag
                if owner.modified:
                    headers["Last-Modified"] = owner.modified
                if mode == "wrong_length" and status == 206:
                    headers["Content-Length"] = str(len(data) + 2)
                try:
                    self.send_response_only(status)
                    if owner.date:
                        self.send_header("Date", owner.date)
                    if not route.get("no_length"):
                        self.send_header("Content-Length", headers.pop("Content-Length", str(len(data))))
                    for key, value in headers.items():
                        self.send_header(key, value)
                    for key, value in route.get("headers", []):
                        self.send_header(key, value)
                    self.end_headers()
                    if mode == "truncate":
                        data = data[:catalog.CHUNK_BYTES]
                    if mode == "paced":
                        self.wfile.write(data[:catalog.CHUNK_BYTES])
                        self.wfile.flush()
                        owner.hold.wait(1.0)
                        data = data[catalog.CHUNK_BYTES:]
                    if mode == "hold" and not range_value:
                        self.wfile.write(data[:owner.hold_bytes])
                        self.wfile.flush()
                        owner.hold.wait(20)
                        data = data[owner.hold_bytes:]
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)
        self.entry = {"guid": "example.mod", "url": f"http://127.0.0.1:{self.server.server_port}/mod.zipmod",
                      "name": "mod.zipmod", "md5": hashlib.md5(self.body).hexdigest()}

    def shutdown(self):
        self.hold.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def cancel_partial(self):
        stop = threading.Event()
        result = downloads.download_entry(self.entry, self.destination, cancel=stop,
            progress=lambda text, done, total: stop.set() if done else None)
        self.assertEqual("cancelled", result["status"], result)
        self.assertGreater(result["bytes"], 0)
        self.assertLess(result["bytes"], len(self.body))
        return result

    def assert_published(self, result):
        self.assertEqual("downloaded", result["status"], result)
        self.assertEqual(self.body, Path(result["path"]).read_bytes())
        self.assertEqual(hashlib.sha256(self.body).hexdigest(), result["sha256"])
        self.assertEqual(len(self.body), result["bytes"])
        receipt = json.loads(Path(result["receipt_path"]).read_text(encoding="utf-8"))
        self.assertEqual(result["resumed_bytes"], receipt["resumed_bytes"])
        self.assertEqual(result["attempts"], receipt["attempts"])

    def test_cancelled_download_resumes_with_if_range_and_full_validation(self):
        first = self.cancel_partial()
        self.assertTrue(first["resume"]["available"])
        metadata = Path(first["resume"]["metadata_path"])
        self.assertTrue(metadata.is_file())
        second = downloads.download_entry(self.entry, self.destination)
        self.assert_published(second)
        self.assertEqual(f"bytes={first['bytes']}-", self.requests[-1]["Range"])
        self.assertEqual(self.etag, self.requests[-1]["If-Range"])
        self.assertEqual(first["bytes"], second["resumed_bytes"])
        self.assertFalse(second["resume"]["available"])
        self.assertTrue(Path(first["receipt_path"]).is_file())

    def test_last_modified_can_validate_range(self):
        self.etag, self.modified = None, "Mon, 07 Dec 2026 10:00:00 GMT"
        first = self.cancel_partial()
        self.assertEqual("last-modified", first["resume"]["validator"])
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(self.modified, self.requests[-1]["If-Range"])

    def test_last_modified_requires_reliable_date_and_no_weak_etag(self):
        cases = [(None, None), (None, "Mon, 07 Dec 2026 10:00:00 GMT"),
                 (None, "Mon, 07 Dec 2026 09:59:59 GMT"), (None, "invalid"),
                 ('W/"weak"', self.date), ('"one", "two"', self.date)]
        self.modified = "Mon, 07 Dec 2026 10:00:00 GMT"
        for index, (etag, date) in enumerate(cases):
            with self.subTest(etag=etag, date=date):
                self.destination = self.root / str(index)
                self.etag, self.date = etag, date
                first = self.cancel_partial()
                self.assertFalse(first["resume"]["available"], first)
                result = downloads.download_entry(self.entry, self.destination)
                self.assert_published(result)
                self.assertNotIn("If-Range", self.requests[-1])

    def test_last_modified_resume_allows_a_later_response_date(self):
        self.etag, self.modified = None, "Mon, 07 Dec 2026 10:00:00 GMT"
        first = self.cancel_partial()
        self.date = "Mon, 07 Dec 2026 11:00:00 GMT"
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(first["bytes"], result["resumed_bytes"])

    def test_duplicate_validator_and_changed_redirect_are_rejected(self):
        first = self.cancel_partial()
        before = Path(first["path"]).read_bytes()
        self.routes["/mod.zipmod"] = {"status": 302, "headers": [("Location", "/changed.zipmod")]}
        result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"], result)
        self.assertEqual(before, Path(first["path"]).read_bytes())
        self.assertFalse(result["resume"]["available"])
        self.destination = self.root / "duplicate"
        self.routes = {"/mod.zipmod": {"headers": [("ETag", self.etag)]}}
        duplicate = self.cancel_partial()
        self.assertFalse(duplicate["resume"]["available"])

    def test_ignored_range_200_restarts_without_old_prefix(self):
        first = self.cancel_partial()
        before = Path(first["path"]).read_bytes()
        self.mode = "ignore"
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(0, result["resumed_bytes"])
        self.assertTrue(result["resume"]["restarted"])
        self.assertIn("Range", self.requests[-1])
        self.assertEqual(before, Path(first["path"]).read_bytes())

    def test_206_bad_offset_total_or_length_refuses_to_append(self):
        for mode in ("wrong_offset", "wrong_total", "wrong_length"):
            with self.subTest(mode=mode):
                self.destination = self.root / mode
                self.mode = "range"
                first = self.cancel_partial()
                before = Path(first["path"]).read_bytes()
                self.mode = mode
                result = downloads.download_entry(self.entry, self.destination)
                self.assertEqual("failed", result["status"], result)
                self.assertEqual(before, Path(first["path"]).read_bytes())
                self.assertFalse((self.destination / self.entry["name"]).exists())
                self.assertFalse(result["resume"]["available"])
                self.assertEqual(1, len(result["attempts"]))

    def test_206_entity_change_is_rejected(self):
        first = self.cancel_partial()
        before = Path(first["path"]).read_bytes()
        self.etag = '"fixture-v2"'
        result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"], result)
        self.assertIn("实体", result["reason"])
        self.assertEqual(before, Path(first["path"]).read_bytes())
        self.assertEqual(0, result["resumed_bytes"])

    def test_malformed_responses_and_unreliable_range_validators_keep_prefix(self):
        routes = [
            {"status": 206},
            {"headers": [("Content-Range", "bytes 0-1/2")]},
            {"headers": [("Content-Encoding", "identity"), ("Content-Encoding", "gzip")]},
            {"etag": None},
            {"etag": 'W/"fixture-v1"'},
            {"headers": [("ETag", self.etag)]},
            {"status": 416, "headers": [("Content-Range", f"bytes */{len(self.body)}")]},
        ]
        for index, route in enumerate(routes):
            with self.subTest(route=route):
                self.destination = self.root / str(index)
                self.routes = {}
                first = self.cancel_partial()
                before = Path(first["path"]).read_bytes()
                self.routes["/mod.zipmod"] = route
                result = downloads.download_entry(self.entry, self.destination)
                self.assertEqual("failed", result["status"], result)
                self.assertEqual(before, Path(first["path"]).read_bytes())
                self.assertFalse(result["resume"]["available"])
                self.assertEqual(0, result["resumed_bytes"])
                self.assertFalse((self.destination / self.entry["name"]).exists())

    def test_resume_progress_uses_three_arguments_and_full_file_baseline(self):
        first = self.cancel_partial()
        events = []

        def progress(text, done, total):
            if "正在下载：" in text:
                events.append((done, total))

        result = downloads.download_entry(self.entry, self.destination, progress=progress)
        self.assert_published(result)
        self.assertEqual((first["bytes"], len(self.body)), events[0])
        self.assertEqual((len(self.body), len(self.body)), events[-1])
        self.assertEqual(events, sorted(events))

    def test_unknown_total_can_resume_when_server_later_supplies_content_range(self):
        self.routes["/mod.zipmod"] = {"no_length": True}
        first = self.cancel_partial()
        state = json.loads(Path(first["resume"]["metadata_path"]).read_text(encoding="utf-8"))
        self.assertIsNone(state["total"])
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(first["bytes"], result["resumed_bytes"])

    def test_range_learned_total_is_saved_for_the_next_resume(self):
        self.routes["/mod.zipmod"] = {"no_length": True}
        self.cancel_partial()
        self.routes["/mod.zipmod"] = {"mode": "truncate"}
        interrupted = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", interrupted["status"], interrupted)
        state = json.loads(Path(interrupted["resume"]["metadata_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(self.body), state["total"])
        before = Path(interrupted["path"]).read_bytes()
        self.routes["/mod.zipmod"] = {"body": self.body + b"changed"}
        result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"], result)
        self.assertEqual(before, Path(interrupted["path"]).read_bytes())
        self.assertEqual(0, result["resumed_bytes"])

    def test_entity_changed_with_200_is_validated_as_a_new_file(self):
        self.entry["md5"] = ""
        self.cancel_partial()
        self.body = zip_bytes(extra_bytes=500)
        self.etag, self.mode = '"fixture-v2"', "ignore"
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(0, result["resumed_bytes"])

    def test_without_strong_validator_preserves_old_part_and_restarts(self):
        for etag in (None, 'W/"weak"'):
            with self.subTest(etag=etag):
                self.destination = self.root / str(etag is None)
                self.etag = etag
                first = self.cancel_partial()
                before = Path(first["path"]).read_bytes()
                self.assertFalse(first["resume"]["available"])
                result = downloads.download_entry(self.entry, self.destination)
                self.assert_published(result)
                self.assertNotIn("Range", self.requests[-1])
                self.assertEqual(before, Path(first["path"]).read_bytes())

    def complete_checkpoint(self):
        stop = threading.Event()
        result = downloads.download_entry(self.entry, self.destination, cancel=stop,
            progress=lambda text, done, total: stop.set() if "保存正式文件" in text else None)
        self.assertEqual("cancelled", result["status"], result)
        self.assertEqual(len(self.body), result["bytes"])
        return result

    def test_416_complete_local_file_still_gets_full_validation(self):
        first = self.complete_checkpoint()
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(len(self.body), result["resumed_bytes"])
        self.assertEqual(f"bytes={len(self.body)}-", self.requests[-1]["Range"])
        self.assertEqual(0, result["attempts"][0]["bytes"])
        self.assertFalse(Path(first["path"]).exists())

    def test_416_wrong_entity_length_does_not_publish(self):
        first = self.complete_checkpoint()
        before = Path(first["path"]).read_bytes()
        self.body = self.body[:-1]
        result = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", result["status"], result)
        self.assertIn("416", result["reason"])
        self.assertEqual(before, Path(first["path"]).read_bytes())

    def test_recovered_tail_is_checked_against_md5_guid_and_game(self):
        cases = [("md5", None, {"md5": "0" * 32}),
                 ("guid", None, {"guid": "other.mod"}),
                 ("game", zip_bytes(games=("Koikatsu",), extra_bytes=4 * catalog.CHUNK_BYTES), {})]
        for name, body, changes in cases:
            with self.subTest(name=name):
                self.destination = self.root / name
                if body:
                    self.body = body
                self.entry = {**self.entry, "guid": "example.mod", "md5": hashlib.md5(self.body).hexdigest(), **changes}
                first = self.cancel_partial()
                result = downloads.download_entry(self.entry, self.destination)
                self.assertEqual("failed", result["status"], result)
                self.assertEqual(first["bytes"], result["resumed_bytes"])
                self.assertFalse(result["resume"]["available"])
                self.assertFalse((self.destination / self.entry["name"]).exists())

    def test_uncommitted_tail_is_discarded_before_range_request(self):
        first = self.cancel_partial()
        with Path(first["path"]).open("ab") as stream:
            stream.write(b"uncommitted tail after last durable checkpoint")
        result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(first["bytes"], result["resumed_bytes"])

    def test_changed_prefix_or_bad_metadata_restarts_and_preserves_evidence(self):
        for corrupt in ("prefix", "metadata"):
            with self.subTest(corrupt=corrupt):
                self.destination = self.root / corrupt
                first = self.cancel_partial()
                if corrupt == "prefix":
                    with Path(first["path"]).open("r+b") as stream:
                        stream.write(b"BAD")
                else:
                    Path(first["resume"]["metadata_path"]).write_text('{"part":"../outside"}', encoding="utf-8")
                before = Path(first["path"]).read_bytes()
                result = downloads.download_entry(self.entry, self.destination)
                self.assert_published(result)
                self.assertEqual(0, result["resumed_bytes"])
                self.assertNotIn("Range", self.requests[-1])
                self.assertEqual(before, Path(first["path"]).read_bytes())

    def test_precancel_does_not_consume_checkpoint(self):
        first = self.cancel_partial()
        meta = Path(first["resume"]["metadata_path"])
        before, count = meta.read_bytes(), len(self.requests)
        result = downloads.download_entry(self.entry, self.destination, cancel=lambda: True)
        self.assertEqual("cancelled", result["status"])
        self.assertEqual(count, len(self.requests))
        self.assertEqual(before, meta.read_bytes())

    def test_url_signing_secrets_are_not_persisted(self):
        self.entry["url"] += "?source=fixture&token=PRIVATE-TEST-TOKEN&X-Amz-Signature=PRIVATE-SIGNATURE"
        result = self.cancel_partial()
        for path in self.destination.glob("*.json"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE-TEST-TOKEN", text)
            self.assertNotIn("PRIVATE-SIGNATURE", text)
        self.assertNotIn("PRIVATE-TEST-TOKEN", json.dumps(result))
        self.assertIn("source=fixture", result["attempts"][0]["url"])

    def test_checkpoint_writes_are_batched_and_final_offset_is_durable(self):
        self.body = zip_bytes(extra_bytes=3 * 1024 * 1024 + 123)
        self.entry["md5"] = hashlib.md5(self.body).hexdigest()
        writes = []
        real_write = downloads._write_receipt

        def record(path, data):
            if path.name.startswith(".kks-resume-"):
                writes.append(data["offset"])
                part = path.parent / data["part"]
                self.assertEqual(data["sha256"], hashlib.sha256(part.read_bytes()[:data["offset"]]).hexdigest())
            real_write(path, data)

        with patch.object(downloads, "_write_receipt", side_effect=record):
            result = downloads.download_entry(self.entry, self.destination)
        self.assert_published(result)
        self.assertEqual(0, writes[0])
        self.assertEqual(len(self.body), writes[-1])
        self.assertLess(len(writes), 12, writes)

    def test_checkpoint_save_failure_never_publishes_or_mirror_retries(self):
        real_write = downloads._write_receipt
        for failure in ("initial", "tail", "cancel"):
            with self.subTest(failure=failure):
                self.destination = self.root / failure
                stop = threading.Event()
                self.requests.clear()

                def fail(path, data):
                    if path.name.startswith(".kks-resume-") and (failure == "initial" or data["offset"]):
                        raise OSError("synthetic checkpoint full")
                    real_write(path, data)

                with patch.object(downloads, "_write_receipt", side_effect=fail), \
                     patch.object(downloads, "_mirror_urls", return_value=[self.entry["url"], self.entry["url"] + "?mirror=1"]):
                    result = downloads.download_entry(self.entry, self.destination, cancel=stop,
                        progress=lambda text, done, total: stop.set() if failure == "cancel" and done else None)
                self.assertEqual("failed", result["status"], result)
                self.assertIn("checkpoint full", result["reason"])
                self.assertFalse((self.destination / self.entry["name"]).exists())
                self.assertEqual(1, len(self.requests))
                self.assertFalse(result["resume"]["available"])
                self.assert_published(downloads.download_entry(self.entry, self.destination))

    def test_checkpoint_failure_retains_the_last_confirmed_prefix(self):
        self.body = zip_bytes(extra_bytes=3 * 1024 * 1024)
        self.entry["md5"] = hashlib.md5(self.body).hexdigest()
        real_write = downloads._write_receipt

        def fail(path, data):
            if path.name.startswith(".kks-resume-") and data["offset"] >= 2 * 1024 * 1024:
                raise OSError("synthetic metadata replacement failure")
            real_write(path, data)

        with patch.object(downloads, "_write_receipt", side_effect=fail):
            first = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", first["status"], first)
        self.assertFalse((self.destination / self.entry["name"]).exists())
        self.assertTrue(first["resume"]["available"])
        state = json.loads(Path(first["resume"]["metadata_path"]).read_text(encoding="utf-8"))
        self.assertEqual(first["resume"]["committed_bytes"], state["offset"])
        self.assertGreaterEqual(state["offset"], 1024 * 1024)
        self.assertGreater(Path(first["path"]).stat().st_size, state["offset"])
        self.assertEqual(state["sha256"], hashlib.sha256(Path(first["path"]).read_bytes()[:state["offset"]]).hexdigest())
        second = downloads.download_entry(self.entry, self.destination)
        self.assert_published(second)
        self.assertEqual(state["offset"], second["resumed_bytes"])

    def test_checkpoint_fsync_failure_stops_publication_and_releases_lock(self):
        real_save = resume.Checkpoint.save

        def fail(checkpoint, *args, **kwargs):
            with patch.object(resume.os, "fsync", side_effect=OSError("synthetic fsync failure")):
                return real_save(checkpoint, *args, **kwargs)

        with patch.object(resume.Checkpoint, "save", new=fail):
            first = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", first["status"], first)
        self.assertIn("fsync failure", first["reason"])
        self.assertFalse((self.destination / self.entry["name"]).exists())
        self.assert_published(downloads.download_entry(self.entry, self.destination))

    def test_slow_transfer_checkpoints_before_the_byte_threshold(self):
        self.mode = "paced"
        stop = threading.Event()
        observed = []

        def progress(text, done, total):
            if done > catalog.CHUNK_BYTES:
                metadata = next(self.destination.glob(".kks-resume-*.json"))
                observed.append(json.loads(metadata.read_text(encoding="utf-8"))["offset"])
                stop.set()

        first = downloads.download_entry(self.entry, self.destination, cancel=stop, progress=progress)
        self.assertEqual("cancelled", first["status"], first)
        self.assertGreater(observed[0], 0)
        self.assertLess(observed[0], 1024 * 1024)
        self.assertEqual(first["bytes"], first["resume"]["committed_bytes"])

    def test_cross_origin_redirect_restarts_without_range_headers(self):
        self.cancel_partial()
        owner = self
        received = []

        class RedirectTarget(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(dict(self.headers))
                self.send_response(200)
                self.send_header("Content-Length", str(len(owner.body)))
                self.send_header("ETag", owner.etag)
                self.end_headers()
                self.wfile.write(owner.body)

            def log_message(self, *args):
                pass

        target = ThreadingHTTPServer(("127.0.0.1", 0), RedirectTarget)
        target.daemon_threads = True
        worker = threading.Thread(target=target.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.routes["/mod.zipmod"] = {"status": 302, "headers": [
            ("Location", f"http://127.0.0.1:{target.server_port}/mod.zipmod")]}
        try:
            result = downloads.download_entry(self.entry, self.destination)
            self.assert_published(result)
            self.assertEqual(0, result["resumed_bytes"])
            self.assertNotIn("Range", received[0])
            self.assertNotIn("If-Range", received[0])
        finally:
            target.shutdown()
            target.server_close()
            worker.join(2)

    def test_transport_failure_saves_tail_and_resumes(self):
        self.mode = "truncate"
        first = downloads.download_entry(self.entry, self.destination)
        self.assertEqual("failed", first["status"], first)
        self.assertTrue(first["resume"]["available"])
        self.assertEqual(first["bytes"], first["resume"]["committed_bytes"])
        self.mode = "range"
        second = downloads.download_entry(self.entry, self.destination)
        self.assert_published(second)
        self.assertEqual(first["bytes"], second["resumed_bytes"])

    def test_mirror_switch_preserves_each_prefix_and_reuses_the_failed_source(self):
        primary, mirror = self.entry["url"], self.entry["url"].replace("/mod.zipmod", "/mirror.zipmod")
        other_body = zip_bytes(guid="foreign.mod", extra_bytes=4 * catalog.CHUNK_BYTES)
        self.routes = {"/mod.zipmod": {"mode": "truncate", "body": other_body},
                       "/mirror.zipmod": {"mode": "truncate"}}
        with patch.object(downloads, "_mirror_urls", return_value=[primary, mirror]):
            first = downloads.download_entry(self.entry, self.destination)
            self.assertEqual("failed", first["status"], first)
            self.assertTrue(first["resume"]["available"])
            self.assertEqual(2, len(list(self.destination.glob("*.part"))))
            self.assertNotIn("Range", self.requests[1])
            mirror_part = Path(first["path"])
            self.assertEqual(self.body[:first["bytes"]], mirror_part.read_bytes())
            self.routes["/mod.zipmod"] = {"status": 503}
            self.routes["/mirror.zipmod"] = {}
            second = downloads.download_entry(self.entry, self.destination)
        self.assert_published(second)
        self.assertEqual(first["bytes"], second["resumed_bytes"])
        self.assertEqual(f"bytes={first['bytes']}-", self.requests[-1]["Range"])
        remaining = list(self.destination.glob("*.part"))
        self.assertEqual(1, len(remaining))
        self.assertEqual(other_body[:catalog.CHUNK_BYTES], remaining[0].read_bytes())

    def test_unreachable_mirror_does_not_invalidate_primary_checkpoint(self):
        primary, mirror = self.entry["url"], self.entry["url"].replace("/mod.zipmod", "/mirror.zipmod")
        self.routes = {"/mod.zipmod": {"mode": "truncate"}, "/mirror.zipmod": {"status": 503}}
        with patch.object(downloads, "_mirror_urls", return_value=[primary, mirror]):
            first = downloads.download_entry(self.entry, self.destination)
            self.assertEqual("failed", first["status"], first)
            self.routes["/mod.zipmod"] = {}
            second = downloads.download_entry(self.entry, self.destination)
        self.assert_published(second)
        self.assertEqual(catalog.CHUNK_BYTES, second["resumed_bytes"])

    def test_invalid_mirror_response_keeps_the_other_source_checkpoint(self):
        primary, mirror = self.entry["url"], self.entry["url"].replace("/mod.zipmod", "/mirror.zipmod")
        self.routes = {"/mod.zipmod": {"mode": "truncate"}, "/mirror.zipmod": {"status": 206}}
        with patch.object(downloads, "_mirror_urls", return_value=[primary, mirror]):
            first = downloads.download_entry(self.entry, self.destination)
            self.assertEqual("failed", first["status"], first)
            self.assertTrue(first["resume"]["available"], first)
            self.routes["/mod.zipmod"] = {}
            second = downloads.download_entry(self.entry, self.destination)
        self.assert_published(second)
        self.assertEqual(catalog.CHUNK_BYTES, second["resumed_bytes"])

    def test_whole_file_hash_checks_disk_even_without_catalog_md5(self):
        self.entry["md5"] = ""

        def corrupt(text, done, total):
            if "正在下载：" in text and done == len(self.body):
                part = next(self.destination.glob("*.part"))
                with part.open("r+b") as stream:
                    stream.seek(len(self.body) // 2)
                    stream.write(b"y")

        result = downloads.download_entry(self.entry, self.destination, progress=corrupt)
        self.assertEqual("failed", result["status"], result)
        self.assertFalse((self.destination / self.entry["name"]).exists())
        self.assertFalse(result["resume"]["available"])

    def test_finalizer_exception_still_releases_the_process_lock(self):
        retained = []

        def fail_view(checkpoint):
            retained.append(checkpoint)
            raise RuntimeError("synthetic finalizer failure")

        with patch.object(resume.Checkpoint, "view", new=fail_view):
            with self.assertRaisesRegex(RuntimeError, "finalizer failure"):
                self.cancel_partial()
        self.addCleanup(retained[0].close)
        self.assertIsNone(retained[0].lock)
        self.assert_published(downloads.download_entry(self.entry, self.destination))

    CHILD = """import json, sys
from kks_missing_mod_resolver.downloads import download_entry
args = json.loads(sys.stdin.read())
print(json.dumps(download_entry(**args), ensure_ascii=True), flush=True)
"""

    def test_forced_process_exit_recovers_in_another_process(self):
        self.mode = "hold"
        self.body = zip_bytes(extra_bytes=3 * 1024 * 1024)
        self.entry["md5"] = hashlib.md5(self.body).hexdigest()
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
               "PYTHONIOENCODING": "utf-8"}
        args = json.dumps({"entry": self.entry, "destination_dir": str(self.destination)})
        command = [sys.executable, "-B", "-c", self.CHILD]
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env=env,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            child.stdin.write(args)
            child.stdin.close()
            child.stdin = None
            deadline, state = time.monotonic() + 6, None
            while time.monotonic() < deadline:
                parts = list(self.destination.glob("*.part"))
                if parts and parts[0].stat().st_size >= self.hold_bytes:
                    # The child now blocks on HTTP; observe JSON without racing its replace.
                    metadata = next(self.destination.glob(".kks-resume-*.json"))
                    state = json.loads(metadata.read_text(encoding="utf-8"))
                    if state["offset"] >= 1024 * 1024 and (self.destination / state["part"]).stat().st_size > state["offset"]:
                        break
                if child.poll() is not None:
                    self.fail(child.communicate()[1])
                time.sleep(0.01)
            self.assertIsNotNone(state)
            self.assertGreaterEqual(state["offset"], 1024 * 1024)
            self.assertGreater((self.destination / state["part"]).stat().st_size, state["offset"])
            locked = downloads.download_entry(self.entry, self.destination)
            self.assertEqual("failed", locked["status"])
            self.assertIn("占用", locked["reason"])
            # Only the synthetic child created above is terminated.
            child.kill()
            stdout, stderr = child.communicate(timeout=5)
            self.assertNotEqual(0, child.returncode)
            self.assertEqual("", stdout)
            self.hold.set()
            self.mode = "range"
            next_process = subprocess.run(command, input=args, text=True, capture_output=True,
                                          env=env, timeout=10,
                                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.assertEqual(0, next_process.returncode, next_process.stderr)
            result = json.loads(next_process.stdout)
            self.assert_published(result)
            self.assertEqual(state["offset"], result["resumed_bytes"])
            self.assertEqual(f"bytes={state['offset']}-", self.requests[-1]["Range"])
            self.assertEqual(self.etag, self.requests[-1]["If-Range"])
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
