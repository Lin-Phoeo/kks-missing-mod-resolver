"""显式下载一个候选；校验后才发布文件，失败或取消保留独立 .part 和回执。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import unicodedata
import urllib.parse
import uuid

from .catalog import (
    CHUNK_BYTES, _Cancelled, _TransferError, _check_cancel, _chunks, _content_length,
    _game, _http_url, _notify,
)
from .resume import Checkpoint, error_text as _error_text, open_http as _open_http, public_url, validate_range
from .zipmods import read_manifest


_GAME_NAMES = {
    "kk": {"koikatsu", "koikatu", "koikatsuparty", "koikatuparty", "コイカツ"},
    "kks": {"koikatsusunshine", "koikatusunshine", "コイカツsunshine"},
}
_RESERVED_NAMES = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)
_MIRRORS = {"sideload.betterrepack.com": "sideload2.betterrepack.com",
            "sideload2.betterrepack.com": "sideload.betterrepack.com"}


def _mirror_urls(url):
    parts = urllib.parse.urlsplit(url)
    other = _MIRRORS.get(parts.hostname)
    if other is None or parts.port not in (None, 443 if parts.scheme == "https" else 80):
        return [url]
    netloc = other + (f":{parts.port}" if parts.port is not None else "")
    return [url, urllib.parse.urlunsplit(parts._replace(netloc=netloc))]


def _safe_name(entry, url):
    raw = entry.get("name") or urllib.parse.unquote(urllib.parse.urlsplit(url).path).rsplit("/", 1)[-1]
    if not isinstance(raw, str):
        raise ValueError("下载文件名必须是文本")
    raw = unicodedata.normalize("NFC", urllib.parse.unquote(raw)).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join("_" if c in '<>:"/\\|?*' or unicodedata.category(c).startswith("C") else c for c in raw)
    name = name.strip(" .") or "mod"
    suffix = Path(name).suffix
    if suffix.lower() not in {".zip", ".zipmod"}:
        suffix = ".zipmod"
        stem = name
    else:
        stem = name[:-len(suffix)]
    stem = stem[:80].rstrip(" .") or "mod"
    if _RESERVED_NAMES.fullmatch(stem.split(".", 1)[0]):
        stem = "_" + stem
    return stem + suffix.lower()


def _check_manifest(path, guid, game, allow_unknown_game):
    manifest = read_manifest(path)
    if manifest["status"] != "ok":
        raise ValueError("ZIP 根清单校验失败：" + "；".join(manifest["issues"]))
    if manifest["guid"] != guid:
        raise ValueError(f"清单 GUID 不符：期望 {guid}，实际 {manifest['guid']}")
    compatibility = "declared"
    if not manifest["games"]:
        if not allow_unknown_game:
            raise ValueError("清单未声明 game，目标游戏兼容性未知；不生成正式文件")
        compatibility = "undeclared"
    else:
        declared = {"".join(name.casefold().split()) for name in manifest["games"]}
        if not declared & _GAME_NAMES[game]:
            raise ValueError(f"清单 game 与目标 {game.upper()} 不匹配：{', '.join(manifest['games'])}")
    return {"guid": manifest["guid"], "games": manifest["games"],
            "status": manifest["status"], "compatibility": compatibility}


def _is_redirect(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _guard_directory(path):
    for ancestor in (*reversed(path.parents), path):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            continue
        if _is_redirect(info):
            raise ValueError("目的目录或其父目录包含 symlink/junction 重解析点，已拒绝路径重定向")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("目的目录路径中存在非目录文件")


def _hash_file(path, cancel, progress):
    if _is_redirect(path.lstat()) or not path.is_file():
        raise ValueError("目标名称已存在且不是普通文件，已拒绝覆盖")
    sha256 = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    count = 0
    total = path.stat().st_size
    with path.open("rb") as stream:
        while True:
            _check_cancel(cancel)
            block = stream.read(CHUNK_BYTES)
            if not block:
                break
            sha256.update(block)
            md5.update(block)
            count += len(block)
            _notify(progress, "正在校验已有文件", count, total)
    _check_cancel(cancel)
    return sha256.hexdigest(), md5.hexdigest(), count


def _write_receipt(path, data):
    _guard_directory(path.parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".receipt-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _publish(part, target):
    # 同目录硬链接原子创建且绝不覆盖已有名字；Windows rename 同样拒绝覆盖。
    if os.name == "nt":
        os.rename(part, target)
    else:
        os.link(part, target)
        part.unlink()


def download_entry(entry, destination_dir, game="kks", cancel=None, progress=None,
                   allow_unknown_game=False):
    """校验后发布，返回原回执字段及 resume / resumed_bytes。

    cancel 接受 Event 或无参布尔函数；progress 的 done/total 均为字节，未知
    total 为 0。阻塞网络 I/O 最多等待请求超时。有效检查点在独立进程也能恢复；
    无可靠实体标记时保留旧 .part 并从零下载。每次调用保留独立回执。
    size_text 只是展示值。非空 MD5 必须为 32 位十六进制；核对目录给出的
    摘要不证明来源真实性。默认 game 必须有匹配声明；显式传 True 才允许
    allow_unknown_game，成功标 compatibility=undeclared；已声明不匹配仍拒绝。
    compatibility=declared 仅表示声明匹配，unchecked 表示未完成清单校验。
    目的目录及现有父目录包含 symlink/junction 等重解析点时拒绝写入。
    仅 sideload/sideload2.betterrepack.com 的标准 HTTP(S) 端口可互为备用；
    只对请求/传输失败重试一次，不重试校验、文件写入或取消；每个镜像独立保存
    检查点，切换时仅续用该地址已核验的前缀。约每 1 MiB 或 0.75 秒保存一次，
    取消、异常和传输结束补存；检查点保存失败阻止发布。
    attempts 保留请求 URL、最终 URL、错误及独立传输字节/摘要/HTTP 长度，
    登录和签名参数脱敏。resume.available 表示落盘检查点可用；resumed_bytes
    仅计本次已由 206/416 确认采用的前缀字节。完成时仍核验整个文件。
    receipt_path 为空表示尚未分配回执；非空不保证回执写入成功，须同时读 reason。
    """
    result = {"status": "failed", "path": "", "sha256": "", "bytes": 0,
              "reason": "", "compatibility": "unchecked", "receipt_path": "", "attempts": [],
              "resume": {"available": False, "metadata_path": "", "committed_bytes": 0,
                         "validator": "", "restarted": False, "reason": "尚未建立检查点"},
              "resumed_bytes": 0}
    part = receipt_path = target = None
    checkpoint = locked_checkpoint = None
    attempt = candidate = None
    receipt = {"schema": 1, "started_at": datetime.now(timezone.utc).isoformat(),
               "resume_supported": False, "status": "preparing", "manifest": None,
               "attempts": result["attempts"]}
    sha256 = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    try:
        game = _game(game)
        if not isinstance(allow_unknown_game, bool):
            raise ValueError("allow_unknown_game 必须显式传入布尔值")
        if not isinstance(entry, dict):
            raise ValueError("下载条目必须是字典")
        guid = entry.get("guid", "")
        if not isinstance(guid, str) or not guid.strip():
            raise ValueError("下载条目缺少非空 GUID")
        guid = guid.strip()
        url = _http_url(entry.get("url", ""))
        expected_md5 = entry.get("md5") or ""
        if not isinstance(expected_md5, str) or (expected_md5 and not re.fullmatch(r"[0-9a-fA-F]{32}", expected_md5)):
            raise ValueError("下载条目的 MD5 必须为空或 32 位十六进制，不能跳过无效校验值")
        expected_md5 = expected_md5.lower()
        name = _safe_name(entry, url)
        _check_cancel(cancel)
        directory = Path(os.path.abspath(destination_dir))
        _guard_directory(directory)
        directory.mkdir(parents=True, exist_ok=True)
        _guard_directory(directory)
        directory = directory.resolve(strict=True)
        target = directory / name
        identity = {"url": url, "guid": guid, "game": game, "md5": expected_md5,
                    "name": name, "allow_unknown_game": allow_unknown_game}
        checkpoint = locked_checkpoint = Checkpoint(directory, identity, name, _write_receipt)
        checkpoint.acquire()
        urls = checkpoint.latest_first(_mirror_urls(url))
        recovered = checkpoint.recover(cancel, urls[0])
        part = checkpoint.part if recovered else checkpoint.new_part()
        if recovered:
            sha256, md5 = recovered
            result["bytes"] = checkpoint.state["offset"]
        result["path"] = str(part)
        receipt_path = (part.with_name(part.stem + ".run-" + uuid.uuid4().hex + ".part.receipt.json")
                        if recovered else Path(str(part) + ".receipt.json"))
        result["receipt_path"] = str(receipt_path)
        receipt.update({"url": public_url(url), "guid": guid, "game": game, "name": name,
                        "expected_md5": expected_md5, "size_text": str(entry.get("size_text", "")),
                        "allow_unknown_game": allow_unknown_game,
                        "part_path": str(part), "target_path": str(target), "status": "started"})
        _write_receipt(receipt_path, receipt)
        _check_cancel(cancel)

        if os.path.lexists(target) and expected_md5:
            existing_sha, existing_md5, existing_bytes = _hash_file(target, cancel, progress)
            if existing_md5 != expected_md5:
                raise ValueError(f"同名文件内容不同，未覆盖：{target.name}")
            receipt["manifest"] = _check_manifest(target, guid, game, allow_unknown_game)
            result["compatibility"] = receipt["manifest"]["compatibility"]
            _check_cancel(cancel)
            part.unlink()
            result.update(status="exists", path=str(target), sha256=existing_sha, bytes=existing_bytes,
                          reason="同名文件的 MD5 与清单已核对；未重新下载")
            receipt["actual_md5"] = existing_md5
        else:
            for index, current_url in enumerate(urls):
                _check_cancel(cancel)
                _guard_directory(directory)
                candidate = checkpoint
                if index:
                    # The first checkpoint owns the lock for all paired sources.
                    candidate = Checkpoint(directory, identity, name, _write_receipt)
                    recovered = candidate.recover(cancel, current_url)
                    if recovered:
                        checkpoint, part = candidate, candidate.part
                        sha256, md5 = recovered
                        result.update(path=str(part), bytes=candidate.state["offset"], resumed_bytes=0)
                        receipt["part_path"] = str(part)
                offset = candidate.state["offset"] if recovered else 0
                transferred, transfer_sha, transfer_md5 = 0, hashlib.sha256(), hashlib.md5(usedforsecurity=False)
                attempt = {"url": public_url(current_url), "resolved_url": "", "status": "running",
                           "error": "", "bytes": 0, "content_length": None}
                if offset:
                    attempt["offset"] = offset
                result["attempts"].append(attempt)
                receipt.update(resolved_url="", content_length=None)
                _write_receipt(receipt_path, receipt)
                try:
                    _check_cancel(cancel)
                    try:
                        response = (_open_http(current_url, offset=offset, validator=candidate.state["validator"])
                                    if offset else _open_http(current_url))
                    except (OSError, http.client.HTTPException) as exc:
                        raise _TransferError(_error_text(exc)) from exc
                    with response:
                        attempt["resolved_url"] = receipt["resolved_url"] = public_url(response.geturl())
                        attempt["content_length"] = receipt["content_length"] = _content_length(response)
                        if offset and response.status in (206, 416):
                            total = validate_range(response, candidate.state, current_url)
                            result["resumed_bytes"] = offset
                            if response.status == 206:
                                checkpoint.confirm_total(total)
                        elif response.status == 200:
                            total = _content_length(response)
                            if response.headers.get_all("Content-Range", []):
                                raise ValueError("完整 HTTP 200 响应不应含 Content-Range")
                            if candidate is not checkpoint or result["bytes"]:
                                checkpoint = candidate
                                part = checkpoint.new_part()
                                result["path"] = receipt["part_path"] = str(part)
                            checkpoint.restarted = bool(offset) or checkpoint.restarted
                            offset = 0
                            sha256, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
                            result["bytes"] = result["resumed_bytes"] = 0
                            checkpoint.begin(current_url, response, total)
                        else:
                            raise ValueError("服务器返回非完整响应；没有对应检查点，拒绝拼接")
                        if response.status != 416:
                            _check_cancel(cancel)
                            with part.open("r+b" if offset else "wb") as stream:
                                stream.seek(offset)
                                checkpoint.save(stream, sha256, result["bytes"], force=True)
                                def update(text, done, length):
                                    _notify(progress, text, offset + done, total or 0)
                                try:
                                    for block in _chunks(response, cancel, update, f"正在下载：{name}"):
                                        _check_cancel(cancel)
                                        if total is not None and result["bytes"] + len(block) > total:
                                            raise ValueError("接收内容超过 HTTP 声明总长，拒绝拼接")
                                        stream.write(block)
                                        sha256.update(block)
                                        md5.update(block)
                                        result["bytes"] += len(block)
                                        transfer_sha.update(block)
                                        transfer_md5.update(block)
                                        transferred += len(block)
                                        checkpoint.save(stream, sha256, result["bytes"])
                                    if total is not None and result["bytes"] != total:
                                        raise _TransferError("Content-Length 校验失败：接收长度不足完整实体总长")
                                finally:
                                    if not checkpoint.save_failed:
                                        checkpoint.save(stream, sha256, result["bytes"], force=True)
                        _check_cancel(cancel)
                        attempt["status"] = "received"
                except _TransferError as exc:
                    attempt.update(status="failed", error=_error_text(exc))
                    attempt.update(bytes=transferred, sha256=transfer_sha.hexdigest(), md5=transfer_md5.hexdigest())
                    _write_receipt(receipt_path, receipt)
                    _check_cancel(cancel)
                    if index + 1 == len(urls):
                        raise
                    continue
                finally:
                    attempt.update(bytes=transferred, sha256=transfer_sha.hexdigest(), md5=transfer_md5.hexdigest())
                    receipt["actual_md5"] = md5.hexdigest()
                break
            actual_sha, whole_md5, actual_bytes = _hash_file(part, cancel, None)
            if actual_sha != sha256.hexdigest() or actual_bytes != result["bytes"]:
                raise ValueError("完整文件 SHA-256 或长度与接收内容不符；不生成正式文件")
            result["sha256"] = actual_sha
            receipt["actual_md5"] = whole_md5
            if expected_md5 and whole_md5 != expected_md5:
                raise ValueError("MD5 校验失败；保留 .part，不生成正式文件")
            _check_cancel(cancel)
            _notify(progress, "正在校验 ZIP 根清单与游戏声明", result["bytes"], result["bytes"])
            receipt["manifest"] = _check_manifest(part, guid, game, allow_unknown_game)
            result["compatibility"] = receipt["manifest"]["compatibility"]
            _check_cancel(cancel)
            if os.path.lexists(target):
                existing_sha, _, existing_bytes = _hash_file(target, cancel, progress)
                if existing_sha != result["sha256"] or existing_bytes != result["bytes"]:
                    raise ValueError(f"同名文件内容不同，未覆盖：{target.name}")
                _check_cancel(cancel)
                part.unlink()
                result.update(status="exists", path=str(target), reason="下载内容与已有文件逐字节摘要一致；未覆盖")
            else:
                _notify(progress, "校验完成，正在保存正式文件", result["bytes"], result["bytes"])
                _check_cancel(cancel)
                receipt.update(status="validated", sha256=result["sha256"], bytes=result["bytes"])
                _write_receipt(receipt_path, receipt)
                _guard_directory(directory)
                _publish(part, target)
                result.update(status="downloaded", path=str(target), reason="下载完成，已完成 ZIP 根清单校验")
            if not expected_md5:
                result["reason"] += "；目录未提供可用 MD5"
        if result["compatibility"] == "undeclared":
            result["reason"] += "；未声明游戏，需游戏内验证"
        else:
            result["reason"] += "；目标游戏声明匹配，未在游戏内验证"
    except _Cancelled:
        result.update(status="cancelled", reason="下载已取消；已接收部分保留为 .part，续传条件见 resume")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        result.update(status="failed", reason=f"下载未完成：{_error_text(exc)}")
        invalid = candidate if candidate is not None else checkpoint
        if isinstance(exc, ValueError) and invalid is not None and invalid.state is not None:
            try:
                invalid.invalidate()
            except OSError as failure:
                result["reason"] += f"；断点失效标记保存失败：{_error_text(failure)}"
    finally:
        try:
            if attempt is not None and attempt["status"] in ("running", "received"):
                attempt["status"] = result["status"]
                attempt["error"] = result["reason"] if result["status"] in ("failed", "cancelled") else ""
            if part is not None and part.exists():
                result["sha256"] = sha256.hexdigest()
            if checkpoint is not None:
                result["resume"] = checkpoint.view()
                receipt["resume_supported"] = bool((checkpoint.state or {}).get("validator"))
            if receipt_path is not None:
                receipt.update(result)
                receipt["completed_at"] = datetime.now(timezone.utc).isoformat()
                receipt.setdefault("actual_md5", md5.hexdigest())
                try:
                    _write_receipt(receipt_path, receipt)
                    result["reason"] += f"；回执：{receipt_path.name}"
                except (OSError, ValueError) as exc:
                    result["reason"] += f"；回执保存失败：{_error_text(exc)}"
        finally:
            if locked_checkpoint is not None:
                locked_checkpoint.close()
    return result
