"""Bounded, read-only archive health checks; no installation or game access."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import stat
import time
import zipfile
import zlib

from .resolver import game_compatible
from .service import Cancelled
from .zipmods import _MAX_XML_BYTES, read_manifest


CHUNK_BYTES = 256 * 1024
MAX_DIRECTORY_BYTES = 8 * 1024 * 1024
MAX_MEMBERS = 20_000
MAX_SCAN_ENTRIES = 200_000
MAX_FILES = 50_000
MAX_DEPTH = 64
MAX_TOTAL_UNCOMPRESSED = 8 * 1024**3
MAX_ARCHIVE_UNCOMPRESSED = 4 * 1024**3
MAX_MEMBER_BYTES = 1024**3
MAX_ARCHIVE_BYTES = 8 * 1024**3
MAX_TOTAL_HASH_BYTES = 16 * 1024**3
MAX_COMPRESSION_RATIO = 1000
MAX_METADATA_CHARS = 16 * 1024
MAX_TOTAL_METADATA_CHARS = 8 * 1024 * 1024
MAX_FILE_SECONDS = 120
MAX_SCAN_SECONDS = 900
_BOUNDED_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2}
_STATUSES = ("ok", "warning", "invalid", "unsupported", "cancelled")


class _Skipped(Exception):
    pass


class _Run:
    def __init__(self, cancel, progress):
        self.cancel = cancel
        self.progress = progress
        self.started = time.monotonic()
        self.file_started = None
        self.uncompressed = 0
        self.crc_bytes_read = 0
        self.hashed = 0
        self.metadata_chars = 0

    def checkpoint(self):
        if self.cancel is not None:
            requested = self.cancel.is_set() if hasattr(self.cancel, "is_set") else self.cancel()
            if requested:
                raise Cancelled("用户取消检查")
        now = time.monotonic()
        if now - self.started > MAX_SCAN_SECONDS:
            raise _Skipped("超过整轮检查时间上限")
        if self.file_started is not None and now - self.file_started > MAX_FILE_SECONDS:
            raise _Skipped("超过单文件检查时间上限")

    def notify(self, text, done, total):
        if self.progress is not None:
            self.progress(text, done, total)
        self.checkpoint()


def _signature(info):
    # Windows 3.12 stat/fstat disagree on ctime; compare it only within one source.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _snapshot(info):
    return (*_signature(info), info.st_ctime_ns)


def _safe_stat(path):
    """Inspect ancestors before the leaf; never resolve a reparse target."""
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise _Skipped(f"拒绝 symlink/junction/reparse 路径：{component}")
    return info


def _collect(paths, run, report, found):
    visited = set()
    entries_seen = 0
    stack = [(Path(os.path.abspath(os.fspath(path))), 0) for path in reversed(paths)]
    while stack:
        run.checkpoint()
        path, depth = stack.pop()
        key = os.path.normcase(str(path))
        if key in visited:
            continue
        visited.add(key)
        if any(part.casefold() == ".recycle" for part in path.parts):
            reason = "已排除 .recycle 历史回收子树"
            report["excluded"].append({"path": str(path), "reason": reason})
            report["issues"].append(f"{path}：{reason}")
            continue
        try:
            info = _safe_stat(path)
            if stat.S_ISREG(info.st_mode):
                if path.suffix.casefold() in {".zip", ".zipmod"}:
                    if len(found) >= MAX_FILES:
                        raise _Skipped("超过归档文件数量上限，枚举未完成")
                    found.append(path)
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise _Skipped("不是普通文件或目录")
            if depth > MAX_DEPTH:
                raise _Skipped("超过目录递归深度上限")
            with os.scandir(path) as entries:
                for entry in entries:
                    run.checkpoint()
                    entries_seen += 1
                    if entries_seen > MAX_SCAN_ENTRIES:
                        raise _Skipped("超过目录枚举条目上限，枚举未完成")
                    if entry.is_dir(follow_symlinks=False) or entry.is_symlink() or (
                        entry.name.casefold().endswith((".zip", ".zipmod"))
                    ):
                        stack.append((Path(entry.path), depth + 1))
        except (OSError, _Skipped) as error:
            reason = f"枚举已跳过：{error}"
            report["issues"].append(f"{path}：{reason}")
            report["skipped"].append({"path": str(path), "reason": reason})
            report["enumeration_complete"] = False
            if entries_seen > MAX_SCAN_ENTRIES or len(found) >= MAX_FILES:
                return


class _Reader:
    """Limit central-directory allocation before ZipFile builds its index."""
    def __init__(self, stream, path, run):
        self.stream, self.path, self.run = stream, path, run

    def __str__(self):
        return str(self.path)

    def read(self, size=-1):
        self.run.checkpoint()
        if size < 0:
            size = max(0, os.fstat(self.stream.fileno()).st_size - self.stream.tell())
        if size > MAX_DIRECTORY_BYTES:
            raise _Skipped("ZIP 单次读取/中央目录超过内存上限")
        data = self.stream.read(size)
        self.run.checkpoint()
        return data

    def seek(self, *args):
        self.run.checkpoint()
        return self.stream.seek(*args)

    def tell(self):
        return self.stream.tell()

    def seekable(self):
        return True


def _record(path, deep):
    return {
        "path": str(path), "guid": "", "name": "", "version": "", "games": [],
        "status": "warning", "issues": [], "sha256": None, "crc_checked": False,
        "size": 0, "manifest_checked": False, "skipped": [],
        "checks": {"manifest": "pending", "crc": "pending" if deep else "not_requested",
                   "sha256": "pending" if deep else "not_requested"},
    }


def _issue(record, text, status="warning"):
    record["issues"].append(text[:2048])
    rank = {"ok": 0, "warning": 1, "unsupported": 2, "invalid": 3, "cancelled": 4}
    if rank[status] > rank[record["status"]]:
        record["status"] = status


def _incomplete(record, reason, status="unsupported"):
    reason = reason[:2048]
    _issue(record, reason, status)
    record["skipped"].append(reason)
    record["sha256"] = None
    record["crc_checked"] = False
    for check, state in record["checks"].items():
        if state in {"pending", "running"}:
            record["checks"][check] = (
                "cancelled" if status == "cancelled" else
                "failed" if status == "invalid" and state == "running" else "not_checked"
            )
        elif check != "manifest" and state == "passed":
            record["checks"][check] = "incomplete"


def _member_limit(entry):
    if entry.flag_bits & 1:
        raise _Skipped(f"成员已加密：{entry.filename!r}")
    if entry.compress_type not in _BOUNDED_METHODS:
        raise _Skipped(f"成员压缩方式不支持有界解码（LZMA 亦跳过）：{entry.filename!r}")
    if entry.file_size > MAX_MEMBER_BYTES:
        raise _Skipped(f"成员解压大小超过上限：{entry.filename!r}")
    if entry.file_size > max(1, entry.compress_size) * MAX_COMPRESSION_RATIO:
        raise _Skipped(f"成员压缩比超过上限：{entry.filename!r}")


def _hash_archive(reader, record, run, done, total, label):
    reader.seek(0)
    digest = hashlib.sha256()
    size = 0
    while True:
        run.notify(f"{label}：{reader.path.name}（{size} 字节）", done, total)
        block = reader.read(min(CHUNK_BYTES, record["size"] - size + 1))
        if not block:
            break
        size += len(block)
        run.hashed += len(block)
        if size > record["size"]:
            raise _Skipped("SHA-256 读取时文件大小发生变化")
        digest.update(block)
    if size != record["size"]:
        raise _Skipped("SHA-256 读取时文件大小发生变化")
    return digest.hexdigest()


def _deep_check(archive, reader, record, run, done, total, baseline):
    entries = archive.infolist()
    expanded = sum(entry.file_size for entry in entries)
    if expanded > MAX_ARCHIVE_UNCOMPRESSED:
        raise _Skipped("单包总解压量超过上限")
    if run.uncompressed + expanded > MAX_TOTAL_UNCOMPRESSED:
        raise _Skipped("深检将超过整轮总解压量上限")
    if record["size"] > MAX_ARCHIVE_BYTES:
        raise _Skipped("归档大小超过深检读取上限")
    if run.hashed + record["size"] > MAX_TOTAL_HASH_BYTES:
        raise _Skipped("深检将超过整轮 SHA-256 读取量上限")
    for entry in entries:
        _member_limit(entry)
    # Reserve before decoding: a CRC failure can discard a whole decompressed block.
    run.uncompressed += expanded
    record["checks"]["crc"] = "running"
    for entry in entries:
        run.notify(f"CRC：{reader.path.name} / {entry.filename[:240]}", done, total)
        size, crc = 0, 0
        with archive.open(entry, "r") as stream:
            while True:
                run.checkpoint()
                block = stream.read(CHUNK_BYTES)
                run.checkpoint()
                if not block:
                    break
                size += len(block)
                run.crc_bytes_read += len(block)
                if size > entry.file_size:
                    raise zipfile.BadZipFile(f"实际成员大小超过声明：{entry.filename!r}")
                crc = zlib.crc32(block, crc)
                run.notify(f"CRC：{reader.path.name} / {entry.filename[:240]}（{size} 字节）", done, total)
        if size != entry.file_size or crc != entry.CRC:
            raise zipfile.BadZipFile(f"成员大小或 CRC 不符：{entry.filename!r}")
    record["checks"]["crc"] = "passed"
    record["crc_checked"] = True
    record["checks"]["sha256"] = "running"
    digest = _hash_archive(reader, record, run, done, total, "SHA-256")
    if digest != baseline:
        raise _Skipped("检查期间文件内容发生变化；前后 SHA-256 不一致，结果作废")
    record["sha256"] = digest
    record["checks"]["sha256"] = "passed"


def _inspect(path, record, game, deep, run, done, total):
    before = None
    try:
        run.checkpoint()
        info = _safe_stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise _Skipped("文件已不再是普通文件")
        before = _snapshot(info)
        record["size"] = info.st_size
        # Avoid cached seek/read data when another process changes the archive.
        with path.open("rb", buffering=0) as stream:
            opened = os.fstat(stream.fileno())
            if _signature(opened) != _signature(info):
                raise _Skipped("打开文件时发生变化，检查结果无效")
            descriptor_before = _snapshot(opened)
            reader = _Reader(stream, path, run)
            baseline = None
            if deep:
                if record["size"] > MAX_ARCHIVE_BYTES:
                    raise _Skipped("归档大小超过深检读取上限")
                if run.hashed + 2 * record["size"] > MAX_TOTAL_HASH_BYTES:
                    raise _Skipped("前后 SHA-256 将超过整轮读取量上限")
                record["checks"]["sha256"] = "running"
                baseline = _hash_archive(reader, record, run, done, total, "SHA-256 快照")
                record["checks"]["sha256"] = "pending"
            with zipfile.ZipFile(reader, "r") as archive:
                entries = archive.infolist()
                record["members"] = len(entries)
                if len(entries) > MAX_MEMBERS:
                    raise _Skipped("ZIP 成员数量超过上限")
                manifests = [entry for entry in entries if entry.filename.casefold() == "manifest.xml"]
                if len(manifests) == 1:
                    entry = manifests[0]
                    if entry.file_size > _MAX_XML_BYTES:
                        raise _Skipped("manifest.xml 解压后的 XML 超过 2 MiB 上限")
                    if entry.compress_type == zipfile.ZIP_LZMA:
                        raise _Skipped("LZMA 清单的输出和字典内存无可靠上限，已跳过")
                    if not entry.flag_bits & 1:
                        _member_limit(entry)
                        if run.uncompressed + entry.file_size > MAX_TOTAL_UNCOMPRESSED:
                            raise _Skipped("读取清单将超过整轮总解压量上限")
                        run.uncompressed += entry.file_size
                manifest = read_manifest(reader)
                metadata_chars = sum(len(value) for value in (
                    manifest["guid"], manifest["name"], manifest["version"],
                    *manifest["games"], *manifest["issues"],
                ))
                if metadata_chars > MAX_METADATA_CHARS:
                    raise _Skipped("单份清单元数据超过报告内存上限")
                if run.metadata_chars + metadata_chars > MAX_TOTAL_METADATA_CHARS:
                    raise _Skipped("清单元数据总量超过报告内存上限")
                run.metadata_chars += metadata_chars
                for key in ("guid", "name", "version", "games", "status", "issues"):
                    record[key] = manifest[key]
                record["manifest_checked"] = True
                record["checks"]["manifest"] = {
                    "ok": "passed", "invalid": "failed", "unsupported": "not_checked",
                }[manifest["status"]]
                if record["issues"] and record["status"] == "ok":
                    record["status"] = "warning"
                if record["games"] and not game_compatible(record, game):
                    _issue(record, f"game 声明与 {game.upper()} 不匹配或无法识别；未经游戏验证")
                if deep:
                    _deep_check(archive, reader, record, run, done, total, baseline)
            run.checkpoint()
            if _snapshot(os.fstat(stream.fileno())) != descriptor_before:
                raise _Skipped("检查期间文件发生变化，结果无效")
    except Cancelled:
        _incomplete(record, "用户取消；文件未完整检查", "cancelled")
        raise
    except _Skipped as error:
        _incomplete(record, f"未检查（not checked）：{error}")
    except (zipfile.BadZipFile, EOFError, zlib.error) as error:
        _incomplete(record, f"ZIP 损坏或 CRC 校验失败：{error}", "invalid")
    except (NotImplementedError, RuntimeError) as error:
        _incomplete(record, f"ZIP 压缩或加密特性不支持：{error}")
    except (OSError, ValueError) as error:
        _incomplete(record, f"无法读取 ZIP：{error}", "invalid")
    finally:
        if before is not None:
            try:
                changed = _snapshot(_safe_stat(path)) != before
            except (OSError, _Skipped):
                changed = True
            if changed:
                _incomplete(record, "检查期间文件或路径发生变化；摘要与 CRC 结果作废", "warning")
                record["checks"].update(manifest="changed", crc="changed", sha256="changed")
    return before


def _duplicates(records):
    by_guid = defaultdict(list)
    for record in records:
        if record["guid"]:
            by_guid[record["guid"]].append(record)
    groups = []
    for guid, group in sorted(by_guid.items()):
        if len(group) < 2:
            continue
        classification = "unchecked"
        if all(record["sha256"] and record["crc_checked"] for record in group):
            classification = "identical" if len({r["sha256"] for r in group}) == 1 else "different"
        groups.append({"guid": guid, "paths": [r["path"] for r in group],
                       "classification": classification})
        for record in group:
            _issue(record, f"重复 GUID：{guid}（{classification}）；未自动选择版本")
    return groups


def inspect_health(paths, game="kks", deep=False, cancel=None, progress=None) -> dict:
    """Inspect only supplied paths. Progress is (text, finished files, known files).

    cancel accepts a threading.Event or a zero-argument boolean callable.
    Shallow ok means the root manifest was read; it does not certify payload CRC.
    Every report is a point-in-time observation, never a game compatibility test.
    """
    if game not in {"kk", "kks"}:
        raise ValueError("游戏必须是 kk 或 kks")
    if type(deep) is not bool:
        raise ValueError("deep 必须显式传入布尔值")
    if not isinstance(paths, (list, tuple)):
        raise ValueError("paths 必须是文件或目录列表")
    run = _Run(cancel, progress)
    report = {
        "schema_version": 1, "kind": "health", "created_at": datetime.now(timezone.utc).isoformat(),
        "game": game, "deep": deep, "cancelled": False, "files": [], "duplicates": [],
        "summary": {}, "issues": [], "skipped": [], "excluded": [], "enumeration_complete": True,
        "scope": "只读清单检查；深检需显式启用；不证明游戏内兼容或来源可信",
        "limits": {
            "chunk_bytes": CHUNK_BYTES, "directory_bytes": MAX_DIRECTORY_BYTES,
            "members": MAX_MEMBERS, "scan_entries": MAX_SCAN_ENTRIES, "files": MAX_FILES,
            "directory_depth": MAX_DEPTH, "manifest_bytes": _MAX_XML_BYTES,
            "member_bytes": MAX_MEMBER_BYTES, "archive_uncompressed_bytes": MAX_ARCHIVE_UNCOMPRESSED,
            "total_uncompressed_bytes": MAX_TOTAL_UNCOMPRESSED, "archive_bytes": MAX_ARCHIVE_BYTES,
            "total_hash_bytes": MAX_TOTAL_HASH_BYTES, "compression_ratio": MAX_COMPRESSION_RATIO,
            "metadata_chars": MAX_METADATA_CHARS, "total_metadata_chars": MAX_TOTAL_METADATA_CHARS,
            "file_seconds": MAX_FILE_SECONDS, "scan_seconds": MAX_SCAN_SECONDS,
        },
    }
    found = []
    try:
        run.notify("正在枚举 ZIP/ZIPMOD…", 0, 0)
        _collect(paths, run, report, found)
    except Cancelled:
        report["cancelled"] = True
        report["enumeration_complete"] = False
    except _Skipped as error:
        report["enumeration_complete"] = False
        report["issues"].append(str(error))
    report["files"] = [_record(path, deep) for path in sorted(found)]
    signatures = {}
    done, total = 0, len(found)
    for record in report["files"]:
        if report["cancelled"]:
            _incomplete(record, "用户取消；未开始检查", "cancelled")
            continue
        run.file_started = time.monotonic()
        try:
            run.notify(f"正在检查：{Path(record['path']).name}", done, total)
            signatures[record["path"]] = _inspect(
                Path(record["path"]), record, game, deep, run, done, total,
            )
            done += 1
        except Cancelled:
            report["cancelled"] = True
            if record["status"] != "cancelled":
                _incomplete(record, "用户取消；未开始检查", "cancelled")
        except _Skipped as error:
            _incomplete(record, f"未检查（not checked）：{error}")
    run.file_started = None
    try:
        run.notify("检查已取消" if report["cancelled"] else "检查完成", done, total)
    except Cancelled:
        report["cancelled"] = True
    except _Skipped as error:
        report["issues"].append(str(error))
    for record in report["files"]:
        before = signatures.get(record["path"])
        if before is None or record["checks"]["manifest"] == "changed":
            continue
        try:
            run.checkpoint()
        except Cancelled:
            report["cancelled"] = True
            break
        except _Skipped as error:
            _incomplete(record, f"未检查（not checked）：最终状态核对未完成：{error}")
            continue
        try:
            changed = _snapshot(_safe_stat(Path(record["path"]))) != before
        except (OSError, _Skipped):
            changed = True
        if changed:
            _incomplete(record, "生成报告前文件或路径发生变化；摘要与 CRC 结果作废", "warning")
            record["checks"].update(manifest="changed", crc="changed", sha256="changed")
    report["duplicates"] = _duplicates(report["files"])
    if report["cancelled"]:
        report["issues"].append("用户取消检查；结果不完整，未枚举的文件不在报告中")
    for record in report["files"]:
        report["issues"].extend(f"{record['path']}：{issue}" for issue in record["issues"])
    counts = Counter(record["status"] for record in report["files"])
    report["summary"] = {
        "files": total, "statuses": {status: counts[status] for status in _STATUSES},
        "duplicates": len(report["duplicates"]),
        "crc_checked": sum(record["crc_checked"] for record in report["files"]),
        "hashed": sum(record["sha256"] is not None for record in report["files"]),
        "uncompressed_bytes": run.uncompressed, "hashed_bytes": run.hashed,
        "crc_bytes_read": run.crc_bytes_read,
    }
    return report
