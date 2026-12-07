"""Durable download checkpoints and a Range-aware HTTP layer, without game I/O."""
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from . import catalog
from .catalog import _HttpRedirects, _check_cancel, _content_length, _http_url


CHECKPOINT_BYTES = 1024 * 1024
CHECKPOINT_SECONDS = 0.75


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def public_url(url):
    """Keep ordinary complete URLs, but never persist URL login/signing secrets."""
    parts = urllib.parse.urlsplit(url)
    query = []
    for item in parts.query.split("&"):
        key, sep, value = item.partition("=")
        if re.search(r"token|auth|key|sign|secret|password|credential|^sig$|^code$",
                     urllib.parse.unquote_plus(key), re.I):
            value = "REDACTED"
        query.append(key + sep + value)
    return urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1],
                                                  query="&".join(query), fragment=""))


def error_text(exc):
    message = catalog._error_text(exc)
    message = re.sub(r"https?://[^\s<>]+", lambda match: public_url(match[0]), message)
    return re.sub(r"(?i)((?:token|password|secret|authorization|signature|credential)=)[^&\s]+",
                  r"\1REDACTED", message)


class _RangeRedirects(_HttpRedirects):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(request.full_url)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            request.remove_header("Range")
            request.remove_header("If-range")
        return request


def open_http(url, offset=0, validator=None):
    headers = {"Accept-Encoding": "identity", "User-Agent": "KKS-Mod-Resolver/0.4"}
    if offset:
        headers.update({"Range": f"bytes={offset}-", "If-Range": validator["value"]})
    request = urllib.request.Request(_http_url(url), headers=headers)
    try:
        response = urllib.request.build_opener(_RangeRedirects()).open(request, timeout=catalog.REQUEST_TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code != 416 or not offset:
            raise
        response = exc
    try:
        _http_url(response.geturl())
        if response.status not in ({200, 206, 416} if offset else {200}):
            raise ValueError(f"服务器返回非完整响应（HTTP {response.status}），已拒绝")
        encodings = response.headers.get_all("Content-Encoding", [])
        if encodings and (len(encodings) != 1 or encodings[0].strip().lower() != "identity"):
            raise ValueError("服务器返回压缩的 HTTP 内容，无法按原文件字节校验")
        return response
    except Exception:
        response.close()
        raise


def validator(headers):
    etags = headers.get_all("ETag", [])
    if len(etags) == 1 and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etags[0]):
        return {"kind": "etag", "value": etags[0]}
    if etags:
        return None
    dates = headers.get_all("Last-Modified", [])
    response_dates = headers.get_all("Date", [])
    if (len(dates) == len(response_dates) == 1 and
            not any(ord(c) < 32 or ord(c) > 126 for c in dates[0] + response_dates[0])):
        try:
            modified, received = map(parsedate_to_datetime, (dates[0], response_dates[0]))
            # Conservatively allow clock skew; a bare date is not a strong validator.
            if (modified.tzinfo is not None and received.tzinfo is not None
                    and (received - modified).total_seconds() >= 60):
                return {"kind": "last-modified", "value": dates[0], "date": response_dates[0]}
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def validate_range(response, state, url):
    """Return full entity size, or reject before touching the saved prefix."""
    mark = validator(response.headers)
    if (digest(url) != state["source"] or digest(_http_url(response.geturl())) != state["resolved"]
            or mark is None or any(mark[k] != state["validator"][k] for k in ("kind", "value"))):
        raise ValueError("续传实体标记或响应地址已变化；拒绝拼接旧部分文件")
    values = response.headers.get_all("Content-Range", [])
    if len(values) != 1:
        raise ValueError("续传缺少唯一 Content-Range")
    if response.status == 416:
        match = re.fullmatch(r"bytes \*/([0-9]{1,20})", values[0])
        if match is None or int(match[1]) != state["offset"]:
            raise ValueError("HTTP 416 总长与本地完整长度不符")
        total = int(match[1])
    else:
        match = re.fullmatch(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})", values[0])
        if match is None:
            raise ValueError("续传 Content-Range 格式无效")
        start, end, total = map(int, match.groups())
        if start != state["offset"] or not start <= end < total or end != total - 1:
            raise ValueError("续传 Content-Range 偏移或结束位置不符")
        length = _content_length(response)
        if length is not None and length != end - start + 1:
            raise ValueError("续传 Content-Length 与 Content-Range 不符")
    if state["total"] is not None and total != state["total"]:
        raise ValueError("续传 Content-Range 总长与旧实体不符")
    return total


def _regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ValueError("断点文件不是独立普通文件，拒绝重解析点／硬链接")
    return True


class Checkpoint:
    """Each source has a stable part; one OS lock protects the whole download."""
    def __init__(self, directory, identity, name, write_json):
        self.key = digest(json.dumps(identity, sort_keys=True, ensure_ascii=False))
        self.directory, self.name, self.write_json = directory, name, write_json
        self.index_path = directory / (".kks-resume-" + self.key + ".json")
        self.primary_source = digest(identity["url"])
        self.source, self.path = self.primary_source, self.index_path
        self.prefix = f".{name}.{self.key}."
        self.part = self.state = self.lock = None
        self.restarted = False
        self.reason = "尚无可恢复检查点"
        self.persisted = self.save_failed = False
        self.metadata_dirty = False
        self.last_saved = time.monotonic()

    def acquire(self):
        path = self.index_path.with_suffix(".lock")
        _regular(path)
        stream = path.open("a+b")
        try:
            if not path.stat().st_size:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            raise OSError("同一下载已有进程占用，未改动断点") from exc
        self.lock = stream

    def close(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def source_path(self, url):
        source = digest(url)
        return (self.index_path if source == self.primary_source else
                self.index_path.with_name(self.index_path.stem + "-" + source + ".json"))

    def latest_first(self, urls):
        def modified(url):
            try:
                return self.source_path(url).stat().st_mtime_ns
            except FileNotFoundError:
                return 0
        return sorted(urls, key=modified, reverse=True)

    def select(self, url):
        self.source, self.path = digest(url), self.source_path(url)
        self.part = self.state = None
        self.persisted = self.save_failed = False
        self.metadata_dirty = False
        self.reason = "尚无可恢复检查点"
        self.last_saved = time.monotonic()

    def recover(self, cancel, url=None):
        if url is not None:
            self.select(url)
        if not _regular(self.path):
            return None
        try:
            if self.path.stat().st_size > 32768:
                return None
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("schema") != 1 or data.get("identity") != self.key
                    or data.get("phase") not in ("partial", "validated")
                    or data.get("source") != self.source or "total" not in data
                    or type(data.get("offset")) is not int or data["offset"] <= 0
                    or (data.get("total") is not None and
                        (type(data["total"]) is not int or data["total"] < data["offset"]))
                    or not all(isinstance(data.get(k), str) and re.fullmatch("[0-9a-f]{64}", data[k])
                               for k in ("source", "resolved", "sha256"))):
                return None
            mark = data.get("validator")
            if (not isinstance(mark, dict) or mark.get("kind") not in ("etag", "last-modified")
                    or not isinstance(mark.get("value"), str)):
                return None
            from email.message import Message
            headers = Message()
            headers["ETag" if mark["kind"] == "etag" else "Last-Modified"] = mark["value"]
            if mark["kind"] == "last-modified":
                if not isinstance(mark.get("date"), str):
                    return None
                headers["Date"] = mark["date"]
            if validator(headers) != mark:
                return None
            name = data.get("part", "")
            if (not isinstance(name, str) or Path(name).name != name or "/" in name or "\\" in name
                    or not name.startswith(self.prefix) or not name.endswith(".part")):
                return None
            part = self.directory / name
            if not _regular(part) or part.stat().st_size < data["offset"]:
                return None
            sha, md5, remaining = hashlib.sha256(), hashlib.md5(usedforsecurity=False), data["offset"]
            with part.open("rb") as stream:
                while remaining:
                    _check_cancel(cancel)
                    block = stream.read(min(catalog.CHUNK_BYTES, remaining))
                    if not block:
                        return None
                    sha.update(block)
                    md5.update(block)
                    remaining -= len(block)
            if sha.hexdigest() != data["sha256"]:
                self.reason = "已保存前缀摘要不符，保留旧文件并重新下载"
                return None
            _check_cancel(cancel)
            if part.stat().st_size > data["offset"]:
                with part.open("r+b") as stream:
                    stream.truncate(data["offset"])
                    stream.flush()
                    os.fsync(stream.fileno())
            self.part, self.state = part, data
            self.persisted = True
            self.reason = "检查点前缀已重新核验"
            return sha, md5
        except (OSError, ValueError, TypeError, KeyError):
            self.reason = "断点元数据不可用，保留旧文件并重新下载"
            return None

    def new_part(self):
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=self.prefix, suffix=".part", delete=False) as stream:
            self.part = Path(stream.name)
        self.state = None
        self.persisted = False
        return self.part

    def begin(self, url, response, total):
        self.persisted = False
        self.state = {"schema": 1, "identity": self.key, "part": self.part.name,
                      "source": digest(url), "resolved": digest(_http_url(response.geturl())),
                      "validator": validator(response.headers), "total": total,
                      "offset": 0, "sha256": hashlib.sha256().hexdigest(), "phase": "partial"}
        self.reason = ("已建立实体检查点" if self.state["validator"] else
                       "服务器未提供可靠实体标记，下次保留旧部分文件并重新下载")

    def confirm_total(self, total):
        if self.state["total"] is None:
            self.state = {**self.state, "total": total}
            self.metadata_dirty = True

    def save(self, stream, sha, count, *, force=False):
        now = time.monotonic()
        if self.persisted and not self.metadata_dirty and (count == self.state["offset"] or
                (not force and count - self.state["offset"] < CHECKPOINT_BYTES
                 and now - self.last_saved < CHECKPOINT_SECONDS)):
            return
        state = {**self.state, "offset": count, "sha256": sha.hexdigest()}
        try:
            stream.flush()
            os.fsync(stream.fileno())
            self.write_json(self.path, state)
        except (OSError, ValueError) as exc:
            self.save_failed = True
            self.reason = "检查点保存失败，只能使用上次已确认的前缀"
            raise OSError("断点检查点保存失败：" + error_text(exc)) from exc
        self.state = state
        self.persisted = True
        self.metadata_dirty = False
        self.last_saved = now

    def invalidate(self):
        if self.state is not None:
            self.state = {**self.state, "phase": "invalid"}
            self.reason = "实体或完整性校验不通过，已禁止使用此检查点"
            self.write_json(self.path, self.state)

    def view(self):
        state = self.state or {}
        available = bool(self.persisted and state.get("validator") and state.get("offset", 0) > 0
                         and state.get("phase") in ("partial", "validated")
                         and self.part is not None and self.part.is_file())
        return {"available": available, "metadata_path": str(self.path),
                "committed_bytes": state.get("offset", 0),
                "validator": (state.get("validator") or {}).get("kind", ""),
                "restarted": self.restarted, "reason": self.reason}
