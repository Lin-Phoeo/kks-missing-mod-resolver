"""Read the old manager's INI as settings; never execute its pipeline."""
import configparser
from pathlib import Path

from .storage import Storage


def read_legacy_config(path, current):
    path = Path(path)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("配置文件超过 1 MiB")
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(path.read_text(encoding="utf-8-sig"))
        root_text = parser.get("DEFAULT", "game_path", fallback="").strip()
        if not root_text:
            raise ValueError("旧版配置没有游戏目录")
        root = Path(root_text)
        if not root.is_absolute():
            root = path.parent / root
        if root.name.casefold() == "mods":
            root = root.parent
        root = root.resolve()
        if not (root / "mods").is_dir():
            raise ValueError("旧版配置的游戏目录不存在，或没有 mods 文件夹")
        game = ("kks" if (root / "KoikatsuSunshine_Data").is_dir() else
                "kk" if (root / "Koikatu_Data").is_dir() else current["game"])
        libraries = (current["library_paths"] if game == current["game"] else
                     current.get("game_profiles", {}).get(game, {}).get("library_paths", []))
        types = [key for key, old in (("character", "chara"), ("coordinate", "coordinate"), ("scene", "scene"))
                 if parser.getboolean("ACTIVE", old, fallback=True)]
        workers = parser.getint("DEFAULT", "png_workers", fallback=current["workers"])
        result = {**current, "game_root": str(root), "game": game, "scan_types": types,
                  "library_paths": list(libraries),
                  "workers": max(1, min(32, workers)),
                  "cache_enabled": parser.getboolean("MOD_CACHE", "enable_cache", fallback=True),
                  "auto_backup_unused": parser.getboolean("ACTIVE", "auto_unload_unused", fallback=False)}
        return Storage.validate_settings(result)
    except (configparser.Error, UnicodeError) as exc:
        raise ValueError("无法读取旧版 INI 配置：" + str(exc)) from exc
