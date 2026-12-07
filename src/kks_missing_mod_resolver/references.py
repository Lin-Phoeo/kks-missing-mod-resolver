"""Interpret only documented Sideloader extension structures."""

import hashlib
from pathlib import Path

from .containers import MAX_BLOCK, FormatError, parse_card, unpack

UAR = "com.bepis.sideloader.universalautoresolver"
SCALARS = ("mapInfoGUID", "filterInfoGUID", "rampInfoGUID", "bgmInfoGUID")


def read_card(path):
    path = Path(path).resolve()
    if path.stat().st_size > MAX_BLOCK:
        raise ValueError("文件超过 512 MiB，请先拆分检查范围")
    data = path.read_bytes()
    parsed = parse_card(data)
    result = {k: v for k, v in parsed.items() if k not in ("blocks", "end")}
    result.update(path=str(path), sha256=hashlib.sha256(data).hexdigest(),
                  bytes=len(data), references=[], unhandled_plugins=[], extension_blocks=[])
    for block in parsed["blocks"]:
        block_view = {k: v for k, v in block.items() if k != "payload"}
        result["extension_blocks"].append(block_view)
        try:
            if block.get("version") not in (3, "3"):
                raise FormatError(f"尚未支持 KKEx 版本 {block.get('version')}")
            extended = unpack(block["payload"])
            if not isinstance(extended, dict):
                raise FormatError("扩展顶层不是插件字典")
            for plugin in extended:
                if plugin != UAR and plugin not in result["unhandled_plugins"]:
                    result["unhandled_plugins"].append(str(plugin))
            if UAR not in extended:
                continue
            plugin_data = extended[UAR]
            if not isinstance(plugin_data, list) or len(plugin_data) != 2 or not isinstance(plugin_data[1], dict):
                raise FormatError("Sideloader 扩展结构无法识别")
            if plugin_data[0] != 0:
                raise FormatError(f"尚未支持 Sideloader 扩展版本 {plugin_data[0]}")
            fields = plugin_data[1]

            def emit(guid, key, info):
                if guid is None or guid == "":
                    return
                if not isinstance(guid, str) or len(guid.encode("utf-8")) > 4096:
                    raise FormatError("模组 GUID 不是有效的短字符串")
                guid = guid.strip()
                if not guid:
                    return
                result["references"].append({
                    "guid": guid, "source_path": str(path), "source_plugin": UAR,
                    "source_key": key, "block_offset": block["offset"], "label": block["label"],
                    "slot": info.get("Slot"), "category": info.get("CategoryNo"),
                    "property": info.get("Property"), "scene_item": info.get("SceneDicKey"),
                    "name": info.get("Name") if isinstance(info.get("Name"), str) else "",
                    "author": info.get("Author") if isinstance(info.get("Author"), str) else "",
                })

            for key in ("info", "itemInfo", "patternInfo"):
                if key not in fields:
                    continue
                entries = fields[key]
                if not isinstance(entries, (list, tuple)):
                    raise FormatError(f"{key} 不是数组")
                for i, raw in enumerate(entries):
                    try:
                        info = unpack(raw) if isinstance(raw, bytes) else raw
                        if not isinstance(info, dict):
                            raise FormatError("引用记录不是字典")
                        if key == "patternInfo":
                            patterns = info.get("ObjectPatternInfo", {})
                            if not isinstance(patterns, dict):
                                raise FormatError("图案引用不是字典")
                            for pattern_id, p in patterns.items():
                                if not isinstance(p, dict):
                                    raise FormatError("图案记录不受支持")
                                emit(p.get("GUID"), f"{key}[{i}].ObjectPatternInfo[{pattern_id}]",
                                     {**p, "SceneDicKey": info.get("SceneDicKey")})
                        elif "ModID" not in info:
                            raise FormatError("引用记录缺少 ModID")
                        else:
                            emit(info["ModID"], f"{key}[{i}]", info)
                    except FormatError as exc:
                        result["status"] = "partial"
                        result["diagnostics"].append(f"{block['label']}/{key}[{i}]：{exc}")
            for key in SCALARS:
                if key in fields:
                    emit(fields[key], key, {})
            known = {"info", "itemInfo", "patternInfo", *SCALARS,
                     "mapInfoSlot", "filterInfoSlot", "rampInfoSlot", "bgmInfoSlot"}
            unknown = sorted(str(k) for k in fields if k not in known)
            if unknown:
                result["status"] = "partial"
                result["diagnostics"].append("Sideloader 中尚未解释的字段：" + "、".join(unknown))
        except FormatError as exc:
            result["status"] = "partial"
            result["diagnostics"].append(f"{block['label']}：{exc}")
    if result["unhandled_plugins"]:
        result["diagnostics"].append(
            f"另有 {len(result['unhandled_plugins'])} 类插件扩展尚未检查依赖；它们不等同于必装插件清单")
    result["coverage"] = "Sideloader ZIPMOD 引用；不包含所有插件、外部音频和材质资源"
    return result
