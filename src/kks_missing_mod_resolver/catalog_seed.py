"""Bounded, data-only CArchive reader for a user-selected original EXE.

No bundled catalog, PyInstaller dependency, executable launch, marshal or bytecode
loading. Only the two exact KK CSV members can be decompressed, in memory.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import struct
import zlib

from .catalog import CHUNK_BYTES, _check_cancel, _notify


_MAGIC = b"MEI\x0c\x0b\x0a\x0b\x0e"
_COOKIE = struct.Struct("!8sIIII64s")
_ENTRY = struct.Struct("!IIIIBc")
_CATALOG = "step3_kk/d_download.csv"
_COMPANION = "step3_kk/d_url.csv"
_MAX_EXE_BYTES = 2 * 1024 * 1024 * 1024
_MAX_TOC_BYTES = 8 * 1024 * 1024


def _identity(stat):
    # Windows fstat/stat do not consistently use the same meaning for ctime.
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _read(stream, length):
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("原 EXE 容器不完整或读取期间发生变化")
    return data


def _hash_source(stream, total, cancel, progress):
    digest, done = hashlib.sha256(), 0
    _notify(progress, "正在计算原 EXE 来源摘要", 0, total)
    while done < total:
        _check_cancel(cancel)
        block = _read(stream, min(CHUNK_BYTES, total - done))
        digest.update(block)
        done += len(block)
        _notify(progress, "正在计算原 EXE 来源摘要", done, total)
    _check_cancel(cancel)
    return digest.hexdigest()


def _find_cookie(stream, total, cancel):
    end = total
    while end >= len(_MAGIC):
        _check_cancel(cancel)
        start = max(0, end - CHUNK_BYTES)
        stream.seek(start)
        block = _read(stream, end - start)
        found = block.rfind(_MAGIC)
        if found >= 0:
            position = start + found
            if position + _COOKIE.size > total:
                raise ValueError("PyInstaller 容器尾部不完整")
            stream.seek(position)
            _, size, toc_offset, toc_size, version, library = _COOKIE.unpack(_read(stream, _COOKIE.size))
            archive_start = position + _COOKIE.size - size
            if (archive_start < 0 or size < _COOKIE.size or not library.rstrip(b"\0")
                    or not 0 < toc_size <= _MAX_TOC_BYTES
                    or toc_offset + toc_size != size - _COOKIE.size):
                raise ValueError("PyInstaller 容器目录边界或大小无效")
            return archive_start, toc_offset, toc_size, version
        if start == 0:
            break
        end = start + len(_MAGIC) - 1
    raise ValueError("未找到受支持的 PyInstaller 容器；也可直接导入用户 CSV")


def _read_targets(stream, start, toc_offset, toc_size, cancel):
    stream.seek(start + toc_offset)
    table = _read(stream, toc_size)
    cursor, selected = 0, {}
    while cursor < len(table):
        _check_cancel(cancel)
        if len(table) - cursor < _ENTRY.size:
            raise ValueError("PyInstaller 资源目录项被截断")
        length, offset, packed, unpacked, compressed, kind = _ENTRY.unpack_from(table, cursor)
        if not _ENTRY.size < length <= len(table) - cursor:
            raise ValueError("PyInstaller 资源目录项长度无效")
        name_bytes = table[cursor + _ENTRY.size:cursor + length]
        raw_name, separator, padding = name_bytes.partition(b"\0")
        if not separator or padding.strip(b"\0") or len(raw_name) > 4096:
            raise ValueError("PyInstaller 资源名称无效")
        try:
            name = raw_name.decode("utf-8").replace("\\", "/")
        except UnicodeError as exc:
            raise ValueError("PyInstaller 资源名称不是 UTF-8") from exc
        if offset > toc_offset or packed > toc_offset - offset:
            raise ValueError("PyInstaller 资源位置超出数据边界")
        key = name.casefold()
        if key in {_CATALOG, _COMPANION}:
            if key in selected:
                raise ValueError("原 EXE 中存在重复 KK 目录资源，拒绝选择不确定来源")
            if kind not in (b"x", b"b") or compressed not in (0, 1):
                raise ValueError("KK 目录资源必须是普通数据，不能是脚本或其他类型")
            selected[key] = (name, offset, packed, unpacked, compressed)
        cursor += length
    if _CATALOG not in selected:
        raise ValueError("原 EXE 不含 step3_kk/d_download.csv；其他游戏目录不会替代 KK 目录")
    return selected


def _extract(stream, start, entry, limit, cancel, progress):
    name, offset, packed, unpacked, compressed = entry
    if unpacked > limit or packed > limit + 1024 * 1024:
        raise ValueError("原版目录 CSV 超过允许大小（最多 32 MiB）")
    if not compressed and packed != unpacked:
        raise ValueError("未压缩 CSV 的长度记录不一致")
    stream.seek(start + offset)
    decoder = zlib.decompressobj() if compressed else None
    result = bytearray()
    done = 0
    _notify(progress, "正在提取原版目录 CSV", 0, packed)
    try:
        while done < packed:
            _check_cancel(cancel)
            block = _read(stream, min(CHUNK_BYTES, packed - done))
            done += len(block)
            while block:
                _check_cancel(cancel)
                if decoder is None:
                    result.extend(block)
                    block = b""
                else:
                    result.extend(decoder.decompress(block, min(CHUNK_BYTES, limit - len(result) + 1)))
                    block = decoder.unconsumed_tail
                    if decoder.unused_data:
                        raise ValueError("CSV 压缩数据含额外内容")
                if len(result) > limit:
                    raise ValueError("原版目录 CSV 解压后超过允许大小（最多 32 MiB）")
                if len(result) > unpacked:
                    raise ValueError("CSV 实际长度超过容器声明长度")
            _notify(progress, "正在提取原版目录 CSV", done, packed)
    except zlib.error as exc:
        raise ValueError("原 EXE 的 CSV 压缩数据损坏") from exc
    _check_cancel(cancel)
    if len(result) != unpacked or (decoder is not None and not decoder.eof):
        raise ValueError("原 EXE 的 CSV 长度不符或压缩数据不完整")
    return bytes(result)


def extract_original(path, *, max_csv_bytes, cancel=None, progress=None):
    """Return KK CSV bytes and provenance; never write files or execute a member."""
    _check_cancel(cancel)
    path = Path(path)
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > _MAX_EXE_BYTES:
            raise ValueError("原 EXE 超过 2 GiB 读取上限；可改用直接导入 CSV")
        digest = _hash_source(stream, before.st_size, cancel, progress)
        start, toc_offset, toc_size, version = _find_cookie(stream, before.st_size, cancel)
        targets = _read_targets(stream, start, toc_offset, toc_size, cancel)
        payload = _extract(stream, start, targets[_CATALOG], max_csv_bytes, cancel, progress)
        metadata = {"source_type": "original-exe", "source_sha256": digest,
                    "csv_sha256": hashlib.sha256(payload).hexdigest(),
                    "archive_member": targets[_CATALOG][0],
                    "python_version": f"{version // 100}.{version % 100}"}
        if _COMPANION in targets:
            companion = _extract(stream, start, targets[_COMPANION], max_csv_bytes, cancel, progress)
            metadata["companion_csv"] = {"member": targets[_COMPANION][0],
                                         "sha256": hashlib.sha256(companion).hexdigest(),
                                         "bytes": len(companion)}
        _check_cancel(cancel)
        if (_identity(before) != _identity(os.fstat(stream.fileno()))
                or _identity(before) != _identity(path.stat())):
            raise ValueError("原 EXE 在读取期间发生变化；未替换目录缓存")
    return payload, metadata
