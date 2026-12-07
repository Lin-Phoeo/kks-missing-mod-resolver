"""Resolve every occurrence; a migration for one slot cannot satisfy another."""

import re

STATUS_ZH = {
    "installed": "安装目录已找到",
    "duplicate": "安装目录有重复 GUID",
    "local_available": "资料目录找到，可手动安装",
    "migrated": "已找到对应迁移目标",
    "migration_review": "迁移规则需核对",
    "missing": "本次目录未找到",
    "incompatible": "清单游戏标记不匹配",
    "download_available": "远端目录找到，可下载",
    "restore_available": "备份中找到，可恢复",
}

KKS_NAMES = {"koikatsu sunshine", "koikatu sunshine", "コイカツ sunshine"}
KK_NAMES = {"koikatsu", "koikatu", "コイカツ", "koikatsu party", "koikatu party"}


def _decimal(value):
    text = str(value).strip()
    if len(text) > 12 or not re.fullmatch(r"[+-]?[0-9]+", text):
        return None
    number = int(text)
    return number if -(2**31) <= number < 2**31 else None


def game_compatible(mod, game="kks"):
    games = mod.get("games") or []
    names = KKS_NAMES if game == "kks" else KK_NAMES
    normalize = lambda value: "".join(str(value).casefold().split())
    return not games or bool({normalize(g) for g in games} & {normalize(g) for g in names})


def build_index(installed, local=()):
    index = {"installed": {}, "local": {}, "migrations": {}}
    for target, mods in (("installed", installed), ("local", local)):
        for mod in mods:
            if mod.get("status") != "ok":
                continue
            index[target].setdefault(mod["guid"], []).append(mod)
            if target == "installed":
                for rule in mod.get("migrations", []):
                    index["migrations"].setdefault(rule["old_guid"], []).append((mod, rule))
    return index


def resolve_reference(reference, installed=(), local=(), game="kks", index=None):
    index = index if index is not None else build_index(installed, local)
    guid = reference["guid"]
    exact = index["installed"].get(guid, [])
    usable = [m for m in exact if game_compatible(m, game)]
    row = {**reference, "candidates": [], "migration": None}
    if usable:
        status = "duplicate" if len(usable) > 1 else "installed"
        return {**row, "status": status, "status_zh": STATUS_ZH[status], "candidates": usable,
                "reason": "清单 GUID 精确匹配；文件存在不代表已在游戏内加载验证"}
    migration_hints = []
    for provider, rule in index["migrations"].get(guid, []):
        if not game_compatible(provider, game):
            continue
        kind = rule["type"]
        if kind == "Migrate":
            category, slot = _decimal(reference.get("category")), _decimal(reference.get("slot"))
            target_category, old_slot = _decimal(rule.get("category")), _decimal(rule.get("id_old"))
            if slot is not None and old_slot is not None and slot != old_slot:
                continue
            if None in (category, target_category, slot, old_slot):
                migration_hints.append({"provider": provider["path"], **rule})
                continue
            if category != target_category:
                continue
        if kind == "StripAll":
            migration_hints.append({"provider": provider["path"], **rule})
            continue
        if kind not in ("Migrate", "MigrateAll"):
            continue
        targets = [m for m in index["installed"].get(rule["new_guid"], []) if game_compatible(m, game)]
        if targets:
            return {**row, "status": "migrated", "status_zh": STATUS_ZH["migrated"],
                    "candidates": targets, "migration": {"provider": provider["path"], **rule},
                    "reason": "原 GUID 保留；此引用符合清单迁移规则，目标文件已找到，未实测游戏载入"}
        migration_hints.append({"provider": provider["path"], **rule})
    available = [m for m in index["local"].get(guid, []) if game_compatible(m, game)]
    if available:
        return {**row, "status": "local_available", "status_zh": STATUS_ZH["local_available"],
                "candidates": available, "reason": "仅在资料目录找到，尚未按安装目录计入"}
    if migration_hints:
        return {**row, "status": "migration_review", "status_zh": STATUS_ZH["migration_review"],
                "migration": migration_hints, "reason": "存在迁移声明，但缺少目标、类别/槽位或需 StripAll 游戏解析"}
    if exact:
        return {**row, "status": "incompatible", "status_zh": STATUS_ZH["incompatible"],
                "candidates": exact, "reason": "GUID 相同，但 manifest 的 game 标记不包含当前游戏"}
    return {**row, "status": "missing", "status_zh": STATUS_ZH["missing"],
            "reason": "仅表示在本次选择的目录里未找到；未联网查询"}
