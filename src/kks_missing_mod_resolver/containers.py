"""Read game containers without loading or modifying any game data."""

import re
import struct
import zlib

import msgpack

PNG = b"\x89PNG\r\n\x1a\n"
CHAR_MARKERS = ("【KoiKatuChara】", "【KoiKatuCharaSun】")
COORD_MARKERS = ("【KoiKatuClothes】", "【KoiKatuClothesSun】")
MAX_BLOCK = 512 * 1024 * 1024


class FormatError(ValueError):
    pass


class Reader:
    def __init__(self, data, pos=0):
        self.data, self.pos = data, pos

    def take(self, size):
        if not isinstance(size, int) or size < 0 or self.pos + size > len(self.data):
            raise FormatError("长度或位置超出文件边界")
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def i32(self):
        return struct.unpack("<i", self.take(4))[0]

    def i64(self):
        return struct.unpack("<q", self.take(8))[0]

    def string(self, max_bytes=4096):
        size = 0
        for shift in range(0, 35, 7):
            byte = self.take(1)[0]
            size |= (byte & 127) << shift
            if not byte & 128:
                if size > max_bytes:
                    raise FormatError("字符串长度超过读取上限")
                try:
                    return self.take(size).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise FormatError("字符串不是有效 UTF-8") from exc
        raise FormatError("无效的 7-bit 长度前缀")


def unpack(data):
    if len(data) > MAX_BLOCK:
        raise FormatError("扩展块过大")
    try:
        return msgpack.unpackb(data, raw=False, strict_map_key=False,
                               max_str_len=MAX_BLOCK, max_bin_len=MAX_BLOCK,
                               max_array_len=1_000_000, max_map_len=100_000,
                               max_ext_len=MAX_BLOCK)
    except (ValueError, TypeError, UnicodeError, msgpack.UnpackException) as exc:
        raise FormatError("MessagePack 数据无法解析：" + type(exc).__name__) from exc


def png_end(data):
    start = data.find(PNG, 0, 4096)
    if start < 0:
        raise FormatError("未找到 PNG 文件头")
    pos, chunks = start + 8, 0
    while pos + 12 <= len(data):
        size = struct.unpack_from(">I", data, pos)[0]
        kind = data[pos + 4:pos + 8]
        end = pos + size + 12
        if size > MAX_BLOCK or end > len(data):
            raise FormatError("PNG 数据块被截断")
        if chunks == 0 and (kind != b"IHDR" or size != 13):
            raise FormatError("PNG 缺少有效 IHDR")
        if kind == b"IEND":
            if size or data[end - 4:end] != struct.pack(">I", zlib.crc32(b"IEND")):
                raise FormatError("PNG IEND 校验不正确")
            return start, end
        pos, chunks = end, chunks + 1
        if chunks > 1_000_000:
            raise FormatError("PNG 数据块数量过多")
    raise FormatError("PNG 没有完整 IEND")


def _character(data, offset, label):
    r = Reader(data, offset)
    product = r.i32()
    marker = r.string()
    if marker not in CHAR_MARKERS or not 0 <= product <= 10000:
        raise FormatError("不是受支持的 KK/KKS 角色数据")
    version = r.string()
    if version != "0.0.0":
        raise FormatError("未知角色卡版本：" + version)
    r.take(r.i32())  # face image is not the container boundary
    size = r.i32()
    if size <= 0 or size > 4 * 1024 * 1024:
        raise FormatError("角色块目录长度异常")
    header = unpack(r.take(size))
    total = r.i64()
    base = r.pos
    if total < 0 or total > len(data) - base:
        raise FormatError("角色数据区长度越界")
    entries = header.get("lstInfo") if isinstance(header, dict) else None
    if not isinstance(entries, list) or len(entries) > 10000:
        raise FormatError("角色块目录结构不受支持")
    blocks = []
    for item in entries:
        if not isinstance(item, dict):
            raise FormatError("角色块目录包含无效条目")
        pos, length = item.get("pos"), item.get("size")
        if type(pos) is not int or type(length) is not int or min(pos, length) < 0:
            raise FormatError("角色块偏移不是非负整数")
        if pos + length > total:
            raise FormatError("角色块超出数据区")
        if item.get("name") == "KKEx":
            blocks.append({"payload": data[base + pos:base + pos + length],
                           "offset": base + pos, "version": item.get("version"),
                           "label": label})
    return {"kind": "character", "marker": marker, "version": version,
            "end": base + total, "blocks": blocks}


def _extension(r, label):
    if r.string() != "KKEx":
        raise FormatError("未找到预期的 KKEx 扩展块")
    version, size = r.i32(), r.i32()
    if size <= 0 or size > MAX_BLOCK:
        raise FormatError("KKEx 长度无效")
    offset = r.pos
    payload = r.take(size)
    if version != 3:
        raise FormatError(f"尚未支持 KKEx 版本 {version}")
    if not isinstance(unpack(payload), dict):
        raise FormatError("KKEx 顶层不是字典")
    return {"payload": payload, "offset": offset, "version": version, "label": label}


def parse_card(data):
    result = {"kind": "unknown", "version": None, "status": "invalid",
              "blocks": [], "diagnostics": []}
    try:
        # Studio exports can contain the raw character record, with its PNG inside.
        raw = Reader(data)
        raw.i32()
        try:
            raw_marker = raw.string()
        except FormatError:
            raw_marker = ""
        if raw_marker in CHAR_MARKERS:
            parsed = _character(data, 0, "角色数据导出")
            return {**result, **parsed, "status": "parsed", "layout": "character_export"}
        _, end = png_end(data)
        if end == len(data):
            return {**result, "kind": "image", "status": "unsupported",
                    "diagnostics": ["普通 PNG，没有游戏数据；不计为无缺失的卡片"]}
        r = Reader(data, end)
        r.i32()
        try:
            marker = r.string()
        except FormatError:
            marker = ""
        if marker in CHAR_MARKERS:
            parsed = _character(data, end, "角色卡")
            return {**result, **parsed, "status": "parsed"}
        if marker in COORD_MARKERS:
            version, name = r.string(), r.string()
            if version != "0.0.0":
                raise FormatError("未知服装卡版本：" + version)
            r.take(r.i32())
            result.update(kind="coordinate", version=version, name=name, status="partial")
            if r.pos < len(data):
                result["blocks"].append(_extension(r, "服装卡"))
            result["status"] = "parsed"
            return result
        scene_version = Reader(data, end).string()
        if not re.fullmatch(r"1\.\d+(?:\.\d+){0,3}", scene_version):
            raise FormatError("未识别的 KK/KKS 数据标记或场景版本")
        result.update(kind="scene", version=scene_version, status="partial")
        scene_marker = "【KStudio】".encode()
        needle = bytes([len(scene_marker)]) + scene_marker + b"\x04KKEx"
        index = data.find(needle, end)
        candidates = 0
        while index >= 0 and candidates < 1000:
            candidates += 1
            try:
                block = _extension(Reader(data, index + 1 + len(scene_marker)), "场景扩展")
                result["blocks"].append(block)
            except FormatError as exc:
                result["diagnostics"].append(f"场景扩展候选 @{index}：{exc}")
            index = data.find(needle, index + len(needle))
        embedded = set()
        for char_marker in CHAR_MARKERS:
            encoded = char_marker.encode()
            needle = bytes([len(encoded)]) + encoded
            index = data.find(needle, end)
            count = 0
            while index >= 4 and count < 1000:
                count += 1
                try:
                    parsed = _character(data, index - 4, f"场景内角色 @{index - 4}")
                    for block in parsed["blocks"]:
                        if block["offset"] not in embedded:
                            result["blocks"].append(block)
                            embedded.add(block["offset"])
                except FormatError as exc:
                    result["diagnostics"].append(f"嵌入角色候选 @{index} 未通过：{exc}")
                index = data.find(needle, index + len(needle))
            if count == 1000:
                result["diagnostics"].append("角色候选过多，达到扫描上限")
        result["blocks"].sort(key=lambda b: b["offset"])
        result["diagnostics"].append("已检查场景扩展和有效嵌入角色；未解析整个原生场景树")
        if not result["blocks"]:
            result["diagnostics"].append("未找到可验证扩展，不能据此断言没有依赖")
        return result
    except (FormatError, struct.error) as exc:
        result["diagnostics"].append(str(exc))
        return result
