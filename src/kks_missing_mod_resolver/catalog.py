"""只获取七列 CSV 目录；不下载其中的模组，也不按 GUID 合并候选。"""

from __future__ import annotations

import base64
import csv
from datetime import datetime, timezone
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_URL = (
    "https://cdn.jsdelivr.net/gh/LumineTheMeme/"
    "bmbmbmbmbmtestooo@main/kk/d_download.csv"
)
MAX_CATALOG_BYTES = 32 * 1024 * 1024
CACHE_TTL_SECONDS = 3600
REQUEST_TIMEOUT = 10
CHUNK_BYTES = 64 * 1024
_MAX_CACHE_BYTES = ((MAX_CATALOG_BYTES + 2) // 3) * 4 + 16384
_HEADER = ["index", "url", "name", "time", "size", "guid", "md5"]
_SOURCE_FIELDS = [f"source_{name}" for name in _HEADER]
_EXCLUSIVE_FOLDERS = {
    "kk": {"Exclusive KK", "KK_MaterialEditor", "KK_UncensorSelector"},
    "kks": {"Exclusive KKS", "KKS_Maps", "KKS_MaterialEditor", "KKS_UncensorSelector"},
    "ec": {"Exclusive EC", "EC_Fixes", "EC_UncensorSelector"},
}
_SHARED_CATEGORIES = {"animations", "bleeding edge", "exclusive kk kks", "fixes", "maps", "studio", "shared"}


class _Cancelled(Exception):
    pass


class _TransferError(OSError):
    """A request/body transport failure, distinct from local file I/O errors."""


def _check_cancel(cancel):
    if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
        raise _Cancelled("用户取消操作")


def _notify(progress, text, done, total):
    if progress is not None:
        progress(text, done, total)


def _game(game):
    if not isinstance(game, str) or game.strip().lower() not in {"kk", "kks"}:
        raise ValueError("目标游戏必须是 KK 或 KKS；EC 专属目录不纳入这两种目标")
    return game.strip().lower()


def _http_url(value):
    if not isinstance(value, str) or not value or re.search(r"[\x00-\x20\x7f]", value):
        raise ValueError("URL 为空或含未编码的空白、控制字符")
    try:
        parts = urllib.parse.urlsplit(value)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            raise ValueError("URL 仅允许带主机名的 HTTP(S) 地址")
        if parts.username is not None or parts.password is not None:
            raise ValueError("URL 不允许包含登录凭据")
        port = parts.port
        host = parts.hostname.encode("idna").decode("ascii")
        if ":" in host:
            host = f"[{host}]"
        netloc = host + (f":{port}" if port is not None else "")
        return urllib.parse.urlunsplit((
            parts.scheme.lower(), netloc,
            urllib.parse.quote(parts.path, safe="/%:@!$&'()*+,;=-._~"),
            urllib.parse.quote(parts.query, safe="/%?:@!$&'()*+,;=-._~"), "",
        ))
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"HTTP(S) 地址无效：{exc}") from exc


class _HttpRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _http_url(newurl))


def _open_http(url):
    request = urllib.request.Request(
        _http_url(url), headers={"Accept-Encoding": "identity", "User-Agent": "KKS-Mod-Resolver/0.1"},
    )
    response = urllib.request.build_opener(_HttpRedirects()).open(request, timeout=REQUEST_TIMEOUT)
    try:
        _http_url(response.geturl())
        if response.status != 200:
            raise ValueError(f"服务器返回非完整响应（HTTP {response.status}），已拒绝")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("服务器返回压缩的 HTTP 内容，无法按原文件字节校验")
        return response
    except Exception:
        response.close()
        raise


def _content_length(response):
    values = response.headers.get_all("Content-Length", [])
    if not values:
        return None
    if (len(values) != 1 or not re.fullmatch(r"[0-9]{1,20}", values[0].strip())
            or response.headers.get("Transfer-Encoding")):
        raise ValueError("Content-Length 无效、重复或与传输编码冲突")
    return int(values[0].strip())


def _chunks(response, cancel, progress, text, limit=None):
    total = _content_length(response)
    if limit is not None and total is not None and total > limit:
        raise ValueError("目录 CSV 超过 32 MiB 上限")
    received = 0
    _notify(progress, text, 0, total or 0)
    while True:
        _check_cancel(cancel)
        read_size = CHUNK_BYTES if limit is None else min(CHUNK_BYTES, limit - received + 1)
        try:
            block = response.read1(read_size)
        except (OSError, http.client.HTTPException) as exc:
            raise _TransferError(_error_text(exc)) from exc
        if not block:
            break
        received += len(block)
        if limit is not None and received > limit:
            raise ValueError("目录 CSV 超过 32 MiB 上限")
        yield block
        _notify(progress, text, received, total or 0)
    _check_cancel(cancel)
    if total is not None and received != total:
        raise _TransferError(f"Content-Length 校验失败：应为 {total} 字节，实际 {received} 字节")


def _error_text(exc):
    if isinstance(exc, _Cancelled):
        return "操作已取消"
    if isinstance(exc, _TransferError):
        return str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        exc.close()
        return f"HTTP 请求失败（状态 {exc.code}）"
    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
        detail = getattr(exc, "reason", exc)
        if isinstance(detail, TimeoutError):
            return "网络请求超时"
        return f"网络请求失败：{detail}"
    if isinstance(exc, http.client.HTTPException):
        return f"HTTP 响应不完整或无效：{exc}"
    if isinstance(exc, OSError):
        return f"文件或网络读写失败：{exc}"
    return str(exc)


def _url_details(url):
    segments = urllib.parse.unquote(urllib.parse.urlsplit(url).path).split("/")
    folded = [s.casefold() for s in segments]
    category, author_folder = "", ""
    scope = "unknown"
    if "download" in folded:
        index = folded.index("download") + 1
        root = folded[index] if index < len(folded) else ""
        if root in {"ec", "emotioncreators"}:
            scope = "ec"
        elif root in {"aishs2", "ais", "ai", "hs2", "hs"}:
            scope = "other"
        elif root in {"kk", "kks"}:
            scope = root
    if "kkec" in folded and scope == "unknown":
        index = folded.index("kkec") + 1
        folder = segments[index] if index < len(segments) else ""
        if folder.casefold() == "sideloader modpack":
            category, scope = "Sideloader Modpack", "shared"
        elif folder.casefold().startswith("sideloader modpack - "):
            category = folder[len("Sideloader Modpack - "):]
            if category.casefold() in _SHARED_CATEGORIES:
                scope = "shared"
            for game, folders in _EXCLUSIVE_FOLDERS.items():
                if category.casefold() in {f.casefold() for f in folders}:
                    scope = game
                    break
        if category and index + 2 < len(segments):
            author_folder = segments[index + 1].strip().strip("[]").strip()
    return segments, category, scope, author_folder


def _include_url(url, game):
    return _url_details(url)[2] in {game, "shared", "unknown"}


def _entry_metadata(name, url):
    segments, category, scope, author_folder = _url_details(url)
    author, author_source = "", ""
    for candidate, source in ((name, "filename"), (segments[-1], "url")):
        match = re.match(r"^\[+([^\[\]\r\n]+)\]+", candidate.strip())
        if match and match[1].strip():
            author, author_source = match[1].strip(), source
            break
    if not author and author_folder:
        author, author_source = author_folder, "url"
    return {"author": author, "author_source": author_source,
            "category": category, "game_scope": scope}


def _parse(payload, game, cancel=None):
    _check_cancel(cancel)
    if len(payload) > MAX_CATALOG_BYTES:
        raise ValueError("目录 CSV 超过 32 MiB 上限")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("目录 CSV 必须是 UTF-8 编码（可带 BOM）") from exc
    entries, issues = [], []
    valid_rows = 0
    saw_header = False
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        for row in reader:
            _check_cancel(cancel)
            if not row or not any(value.strip() for value in row):
                continue
            original_row = row
            row = [value.strip() for value in original_row]
            if not valid_rows and [value.lower() for value in row] == _HEADER:
                saw_header = True
                continue
            if len(row) != 7:
                issues.append(f"第 {reader.line_num} 行不是七列，已跳过")
                continue
            _, url, name, _, size_text, guid, md5 = row
            if not guid or any(ord(c) < 32 for c in guid):
                issues.append(f"第 {reader.line_num} 行 GUID 为空或含控制字符，已跳过")
                continue
            try:
                url = _http_url(url)
            except ValueError as exc:
                issues.append(f"第 {reader.line_num} 行地址无效，已跳过：{exc}")
                continue
            if md5 and not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
                issues.append(f"第 {reader.line_num} 行 MD5 格式无效，不作为可信校验值")
                md5 = ""
            valid_rows += 1
            if _include_url(url, game):
                entries.append({"guid": guid, "url": url, "name": name,
                                "size_text": size_text, "md5": md5.lower(),
                                **dict(zip(_SOURCE_FIELDS, original_row)),
                                **_entry_metadata(name, url)})
    except csv.Error as exc:
        raise ValueError(f"目录 CSV 结构损坏：{exc}") from exc
    if not valid_rows and (not saw_header or issues):
        raise ValueError("目录没有可用的七列 CSV 行；未替换旧缓存")
    return entries, issues


def _bounded_file(path, limit, cancel=None, progress=None):
    _check_cancel(cancel)
    with Path(path).open("rb") as stream:
        total = os.fstat(stream.fileno()).st_size
        if total > limit:
            raise ValueError("文件超过允许大小，目录 CSV 上限为 32 MiB")
        blocks, received = [], 0
        _notify(progress, "正在读取本地模组目录", 0, total)
        while True:
            _check_cancel(cancel)
            block = stream.read(min(CHUNK_BYTES, limit - received + 1))
            _check_cancel(cancel)
            if not block:
                break
            received += len(block)
            if received > limit:
                raise ValueError("文件超过允许大小，目录 CSV 上限为 32 MiB")
            blocks.append(block)
            _notify(progress, "正在读取本地模组目录", received, total)
    _check_cancel(cancel)
    return b"".join(blocks)


def _metadata(payload, source_type):
    digest = hashlib.sha256(payload).hexdigest()
    return {"source_type": source_type, "source_sha256": digest, "csv_sha256": digest}


def _cache_metadata(data, payload):
    meta = data.get("metadata")
    if meta is None:
        kind = "http" if data["source"].startswith(("https://", "http://")) else "csv"
        return _metadata(payload, kind)
    if (not isinstance(meta, dict) or meta.get("csv_sha256") != data["sha256"]
            or meta.get("source_type") not in {"csv", "http", "original-exe"}
            or not isinstance(meta.get("source_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", meta["source_sha256"])):
        raise ValueError("缓存来源摘要记录不符")
    if meta["source_type"] != "original-exe" and meta["source_sha256"] != data["sha256"]:
        raise ValueError("缓存来源摘要记录不符")
    return dict(meta)


def _result(entries=(), issues=(), source="", fetched_at="", from_cache=False, stale=False, metadata=None):
    return {"entries": list(entries), "issues": list(issues), "source": source,
            "fetched_at": fetched_at, "from_cache": from_cache, "stale": stale,
            "metadata": dict(metadata or {})}


def import_file(path, game="kks", cancel=None, progress=None):
    """离线读取本地 UTF-8 CSV，不写缓存；需要持久化时使用客户端同名方法。"""
    source = str(Path(path).absolute())
    try:
        game = _game(game)
        payload = _bounded_file(path, MAX_CATALOG_BYTES, cancel, progress)
        entries, issues = _parse(payload, game, cancel)
        _check_cancel(cancel)
        return _result(entries, issues, source, datetime.now(timezone.utc).isoformat(),
                       metadata=_metadata(payload, "csv"))
    except (_Cancelled, OSError, ValueError) as exc:
        return _result(issues=[f"本地目录导入失败：{_error_text(exc)}"], source=source, stale=True)


def lookup(catalog, guid):
    """GUID 去除首尾空白后精确匹配，保留顺序和全部重复候选。"""
    guid = str(guid).strip()
    return [dict(entry) for entry in catalog.get("entries", []) if entry["guid"] == guid]


class CatalogClient:
    """缓存按来源 URL 隔离，存原始 CSV，供 KK/KKS 分别过滤。

    普通扫描使用 cached() 或 load(cache_only=True)，即使过期也绝不联网。
    显式 load() 在缓存一小时内直接读取；force 或过期时获取目录，失败回退并标 stale。
    fetched_at 是获取／导入时间，不是发布日。cancel 接受 Event 或无参布尔函数；
    progress(text, done, total) 使用字节，未知 total 为 0。同步网络 I/O 超时为 10 秒。
    """

    def __init__(self, cache_dir, url=DEFAULT_URL):
        self.cache_dir = Path(cache_dir)
        self.url = url
        key = hashlib.sha256(str(url).encode("utf-8")).hexdigest()[:24]
        self._cache_path = self.cache_dir / f"catalog-{key}.json"

    def _read_cache(self, game, cancel=None):
        data = json.loads(_bounded_file(self._cache_path, _MAX_CACHE_BYTES, cancel))
        if data["schema"] != 1 or data["url"] != self.url:
            raise ValueError("缓存格式或目录来源不符")
        stamp = datetime.fromisoformat(data["fetched_at"])
        if stamp.tzinfo is None or stamp.timestamp() > time.time() + 300:
            raise ValueError("缓存获取日期无效")
        if not isinstance(data["source"], str):
            raise ValueError("缓存来源记录无效")
        payload = base64.b64decode(data["csv"], validate=True)
        if hashlib.sha256(payload).hexdigest() != data["sha256"]:
            raise ValueError("缓存内容摘要不符")
        metadata = _cache_metadata(data, payload)
        entries, issues = _parse(payload, game, cancel)
        return _result(entries, issues, data["source"], data["fetched_at"], True,
                       time.time() - stamp.timestamp() >= CACHE_TTL_SECONDS, metadata)

    def _save_cache(self, payload, source, fetched_at, cancel=None, metadata=None):
        _check_cancel(cancel)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        data = {"schema": 1, "url": self.url, "source": source, "fetched_at": fetched_at,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "metadata": metadata if metadata is not None else _metadata(payload, "csv"),
                "csv": base64.b64encode(payload).decode("ascii")}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.cache_dir,
                                             suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            _check_cancel(cancel)
            os.replace(temporary, self._cache_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _cached(self, game, issues, cancel=None):
        try:
            return self._read_cache(game, cancel)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            issues.append(f"目录缓存不可用：{_error_text(exc)}")
            return None

    def _store_result(self, payload, source, game, issues, cancel=None, progress=None, metadata=None):
        _notify(progress, "正在解析本地模组目录", 0, 0)
        entries, row_issues = _parse(payload, game, cancel)
        _check_cancel(cancel)
        stamp = datetime.now(timezone.utc).isoformat()
        metadata = metadata if metadata is not None else _metadata(payload, "csv")
        issues = [*issues, *row_issues]
        try:
            _notify(progress, "正在保存目录缓存", len(payload), len(payload))
            self._save_cache(payload, source, stamp, cancel, metadata)
        except OSError as exc:
            issues.append(f"目录已读取，但缓存写入失败：{_error_text(exc)}")
        return _result(entries, issues, source, stamp, metadata=metadata)

    def _fallback(self, cached, issues):
        if cached is not None:
            return {**cached, "stale": True,
                    "issues": [*issues, "已回退到旧目录缓存；来源与获取日期沿用旧记录", *cached["issues"]]}
        return _result(issues=issues, source=str(self.url), stale=True)

    def cached(self, game="kks", cancel=None):
        """普通扫描专用：只读本客户端缓存，不创建文件、不发请求、不刷新日期。

        过期返回原条目并标 stale；缺失／损坏返回空条目与中文原因。先用
        import_file() 导入已有 CSV，或由用户显式 load(force=True) 建立缓存。
        """
        issues = []
        try:
            game = _game(game)
            _check_cancel(cancel)
            result = self._cached(game, issues, cancel)
            _check_cancel(cancel)
            if result is not None:
                if result["stale"]:
                    issues.append("目录缓存已过期；离线读取未刷新，获取日期沿用旧记录")
                return {**result, "issues": [*issues, *result["issues"]]}
            if not issues:
                issues.append("尚无目录缓存；请手动导入 CSV 或显式刷新目录")
        except (_Cancelled, ValueError) as exc:
            issues.append(f"离线目录读取未完成：{_error_text(exc)}")
        return _result(issues=issues, source=str(self.url), stale=True)

    def load(self, game="kks", force=False, cancel=None, progress=None, cache_only=False):
        """显式目录获取入口；cache_only=True 优先于 force，保证完全离线。"""
        if cache_only:
            return self.cached(game, cancel=cancel)
        issues = []
        cached = None
        try:
            game = _game(game)
            _check_cancel(cancel)
            cached = self._cached(game, issues, cancel)
            _check_cancel(cancel)
            if cached is not None and not force and not cached["stale"]:
                return {**cached, "issues": [*issues, *cached["issues"]]}
            with _open_http(self.url) as response:
                payload = b"".join(_chunks(response, cancel, progress, "正在获取模组目录", MAX_CATALOG_BYTES))
                source = response.geturl()
            return self._store_result(payload, source, game, issues, cancel,
                                      metadata=_metadata(payload, "http"))
        except (_Cancelled, OSError, ValueError, http.client.HTTPException) as exc:
            issues.append(f"目录获取未完成：{_error_text(exc)}")
            return self._fallback(cached, issues)

    def import_file(self, path, game="kks", cancel=None, progress=None):
        """分块读取本地 CSV；取消或失败保留旧缓存，不发网络请求。

        cancel 接受 Event 或无参布尔函数；progress(text, done, total) 报告读取
        字节与解析/保存阶段。原子替换前再次检查取消，提交后不回滚新缓存。
        """
        issues = []
        cached = None
        try:
            game = _game(game)
            _check_cancel(cancel)
            cached = self._cached(game, issues, cancel)
            payload = _bounded_file(path, MAX_CATALOG_BYTES, cancel, progress)
            return self._store_result(payload, str(Path(path).absolute()), game, issues, cancel, progress)
        except (_Cancelled, OSError, ValueError) as exc:
            issues.append(f"本地目录导入失败：{_error_text(exc)}")
            return self._fallback(cached, issues)

    def import_original(self, exe_path, game="kks", cancel=None, progress=None):
        """离线静态提取用户原 EXE 的 KK 目录；不启动程序、不提取代码或其他文件。"""
        from .catalog_seed import extract_original

        issues, cached = [], None
        try:
            game = _game(game)
            _check_cancel(cancel)
            cached = self._cached(game, issues, cancel)
            payload, metadata = extract_original(exe_path, max_csv_bytes=MAX_CATALOG_BYTES,
                                                 cancel=cancel, progress=progress)
            return self._store_result(payload, str(Path(exe_path).absolute()), game,
                                      issues, cancel, progress, metadata)
        except (_Cancelled, OSError, ValueError) as exc:
            issues.append(f"原版目录导入失败：{_error_text(exc)}")
            return self._fallback(cached, issues)

    def export_file(self, path, game="kks"):
        """只读缓存，独占新建七列 CSV；保留原始单元格，不去重、不替换来源时间。"""
        issues = []
        result = self._cached(_game(game), issues)
        if result is None:
            raise ValueError("；".join(issues) or "尚无目录缓存；请先导入 CSV、原版 EXE 或显式刷新目录")
        target = Path(path).absolute()
        digest = hashlib.sha256()
        with target.open("xb") as stream:
            stream.write(b"\xef\xbb\xbf")
            digest.update(b"\xef\xbb\xbf")
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow(_HEADER)
            for entry in result["entries"]:
                writer.writerow([entry[k] for k in _SOURCE_FIELDS])
                if buffer.tell() >= CHUNK_BYTES:
                    block = buffer.getvalue().encode("utf-8")
                    stream.write(block)
                    digest.update(block)
                    buffer.seek(0)
                    buffer.truncate()
            block = buffer.getvalue().encode("utf-8")
            stream.write(block)
            digest.update(block)
            stream.flush()
            os.fsync(stream.fileno())
        return {**result, "path": str(target), "count": len(result["entries"]),
                "sha256": digest.hexdigest()}
