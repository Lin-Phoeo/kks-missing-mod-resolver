"""只读 zipmod 根清单，不推断安装状态或游戏实测兼容性。"""

from __future__ import annotations

import lzma
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib


_MAX_XML_BYTES = 2 * 1024 * 1024
_COMPRESSION_METHODS = {
    zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA,
}


class _ForbiddenDoctype(ValueError):
    pass


class _ManifestTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise _ForbiddenDoctype("不允许 DOCTYPE 声明")


def _issue(result: dict, message: str, status: str = "invalid") -> dict:
    result["issues"].append(message)
    if result["status"] != "invalid":
        result["status"] = status
    return result


def _text(element: ET.Element | None) -> str:
    return "" if element is None else "".join(element.itertext()).strip()


def _int32(value: str) -> int | None:
    if re.fullmatch(r"[+-]?[0-9]+", value) is None:
        return None
    digits = value.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 10:
        return None
    number = int(digits) * (-1 if value.startswith("-") else 1)
    return number if -(2**31) <= number < 2**31 else None


def _read_migrations(root: ET.Element, result: dict) -> None:
    for index, info in enumerate(root.findall("migrationInfo/info"), 1):
        migration_type = info.get("migrationType", "").strip() or "Migrate"
        if migration_type not in {"Migrate", "MigrateAll", "StripAll"}:
            _issue(
                result,
                f"第 {index} 条迁移的 migrationType 未知：{migration_type!r}；已跳过。",
                "unsupported",
            )
            continue

        issue_count = len(result["issues"])
        migration = {
            "type": migration_type,
            "old_guid": info.get("guidOld", "").strip(),
            "new_guid": info.get("guidNew", "").strip() or result["guid"],
            "category": None,
            "id_old": None,
            "id_new": None,
        }
        if not migration["old_guid"]:
            _issue(result, f"第 {index} 条迁移缺少非空 guidOld；已跳过。")

        if migration_type == "Migrate":
            migration["category"] = info.get("category", "").strip()
            if not migration["category"]:
                _issue(result, f"第 {index} 条迁移缺少非空 category；已跳过。")
            for attribute, key in (("idOld", "id_old"), ("idNew", "id_new")):
                value = info.get(attribute, "").strip()
                if not value:
                    _issue(result, f"第 {index} 条迁移缺少非空 {attribute}；已跳过。")
                    continue
                migration[key] = _int32(value)
                if migration[key] is None:
                    _issue(
                        result,
                        f"第 {index} 条迁移的 {attribute} 必须是十进制 32 位有符号整数；已跳过。",
                    )

        if len(result["issues"]) == issue_count:
            result["migrations"].append(migration)


def read_manifest(path: str | Path) -> dict:
    """读取唯一的根 manifest.xml（文件名大小写不敏感），不解包或写入。

    status：结构或字段损坏为 invalid；未知 schema、迁移类型、编码、压缩方式
    或加密清单为 unsupported；其余为 ok。invalid 优先于 unsupported。
    出错迁移不进入 migrations，有效条目保留原顺序和重复出现。

    category 保留声明字符串（不依赖游戏枚举），ID 为 32 位整数；MigrateAll
    和 StripAll 的 category、ID 为 None。games 仅是声明，ok 不证明兼容性。
    支持 ZIP 的储存、DEFLATE、BZIP2 和 LZMA；XML 上限为解压后的 2 MiB。
    """
    result = {
        "path": str(path),
        "guid": "",
        "name": "",
        "version": "",
        "author": "",
        "games": [],
        "migrations": [],
        "issues": [],
        "status": "ok",
    }
    try:
        with zipfile.ZipFile(path, "r") as archive:
            manifests = [
                entry for entry in archive.infolist()
                if not entry.is_dir() and entry.filename.casefold() == "manifest.xml"
            ]
            if not manifests:
                return _issue(result, "ZIP 根目录缺少 manifest.xml。")
            if len(manifests) != 1:
                return _issue(result, "ZIP 根目录存在多个 manifest.xml，无法确定唯一清单。")
            entry = manifests[0]
            if entry.file_size > _MAX_XML_BYTES:
                return _issue(result, "manifest.xml 解压后的 XML 大小超过 2 MiB，已拒绝。")
            if entry.flag_bits & 1:
                return _issue(result, "不支持加密的 manifest.xml。", "unsupported")
            if entry.compress_type not in _COMPRESSION_METHODS:
                return _issue(result, "不支持 manifest.xml 使用的 ZIP 压缩方式。", "unsupported")
            with archive.open(entry, "r") as stream:
                payload = stream.read(_MAX_XML_BYTES + 1)
            if len(payload) > _MAX_XML_BYTES:
                return _issue(result, "manifest.xml 解压后的 XML 大小超过 2 MiB，已拒绝。")
            if len(payload) != entry.file_size:
                return _issue(result, "ZIP 中 manifest.xml 的实际大小与目录记录不符。")
    except NotImplementedError:
        return _issue(result, "不支持该 ZIP 清单的压缩方式或存储特性。", "unsupported")
    except RuntimeError:
        return _issue(result, "无法解码 ZIP 清单：可能已加密或缺少压缩支持。", "unsupported")
    except (zipfile.BadZipFile, EOFError, zlib.error, lzma.LZMAError):
        return _issue(result, "ZIP 文件损坏或清单完整性校验失败。")
    except (OSError, ValueError):
        return _issue(result, "无法读取 ZIP 文件：路径不可用、文件不可读或压缩数据损坏。")

    try:
        parser = ET.XMLParser(target=_ManifestTreeBuilder())
        root = ET.fromstring(payload, parser=parser)
    except _ForbiddenDoctype:
        return _issue(result, "manifest.xml 含有 DOCTYPE 声明，已拒绝。")
    except ET.ParseError as error:
        line, column = error.position
        return _issue(result, f"manifest.xml 的 XML 格式无效（第 {line} 行，第 {column + 1} 列）。")
    except (LookupError, ValueError):
        return _issue(result, "manifest.xml 使用了不支持的 XML 编码。", "unsupported")

    if root.tag != "manifest":
        return _issue(result, "XML 根元素必须是 manifest。")
    schema = root.get("schema-ver")
    if schema is None or not schema.strip():
        return _issue(result, "manifest.xml 缺少非空 schema-ver，必须声明为 1。")
    if schema != "1":
        return _issue(result, f"不支持 schema-ver={schema!r}；仅支持 1。", "unsupported")

    guids = root.findall("guid")
    if len(guids) > 1:
        return _issue(result, "manifest.xml 存在多个 guid，无法确定唯一标识。")
    if not guids or not _text(guids[0]):
        return _issue(result, "manifest.xml 缺少非空 guid。")
    result["guid"] = _text(guids[0])
    for field in ("name", "version", "author"):
        result[field] = _text(root.find(field))
    result["games"] = [value for game in root.findall("game") if (value := _text(game))]
    if not result["games"]:
        result["issues"].append("未声明非空 game；游戏兼容性未知，未经实测验证。")
    _read_migrations(root, result)
    return result
