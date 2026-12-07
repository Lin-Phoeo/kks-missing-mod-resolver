"""Application-owned configuration, cache and history, separate from game inputs."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import threading
import uuid

DEFAULTS = {
    "game_root": "", "game": "kks", "library_paths": [], "workers": 4,
    "cache_enabled": True, "use_catalog": True, "auto_backup_unused": False,
    "scan_types": ["character", "coordinate", "scene"],
    "game_profiles": {},
}


def app_directory():
    return Path(os.environ.get("APPDATA") or Path.home()) / "KKSModResolver"


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


class Storage:
    def __init__(self, root=None):
        self.root = Path(root) if root else app_directory()
        self.root.mkdir(parents=True, exist_ok=True)

    def settings(self):
        path = self.root / "settings.json"
        if not path.exists():
            return {**DEFAULTS, "library_paths": [], "scan_types": DEFAULTS["scan_types"][:], "game_profiles": {}}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return self.validate_settings({**DEFAULTS, **raw})
        except (OSError, ValueError, TypeError) as exc:
            self.log("settings_error", str(exc))
            raise ValueError("配置无法读取，原文件已保留：" + str(path)) from exc

    @staticmethod
    def validate_settings(value):
        if not isinstance(value, dict):
            raise ValueError("配置必须是对象")
        out = {key: value.get(key, default) for key, default in DEFAULTS.items()}
        if type(out["workers"]) is not int or not 1 <= out["workers"] <= 32:
            raise ValueError("线程数必须为1到32")
        if out["game"] not in ("kk", "kks") or not isinstance(out["game_root"], str):
            raise ValueError("游戏或目录设置无效")
        for key in ("cache_enabled", "use_catalog", "auto_backup_unused"):
            if type(out[key]) is not bool:
                raise ValueError(key + " 必须为布尔值")
        if not isinstance(out["library_paths"], list) or not all(isinstance(p, str) for p in out["library_paths"]):
            raise ValueError("资源目录必须为路径列表")
        if not isinstance(out["scan_types"], list) or not out["scan_types"] or not set(out["scan_types"]) <= {"character", "coordinate", "scene"}:
            raise ValueError("至少选择一种卡片类型")
        profiles = out["game_profiles"]
        if not isinstance(profiles, dict) or not set(profiles) <= {"kk", "kks"}:
            raise ValueError("游戏目录配置无效")
        for profile in profiles.values():
            if (not isinstance(profile, dict) or not isinstance(profile.get("game_root"), str)
                    or not isinstance(profile.get("library_paths"), list)
                    or not all(isinstance(p, str) for p in profile["library_paths"])):
                raise ValueError("游戏目录配置必须包含目录和资料路径")
        out["game_profiles"] = {game: {"game_root": p["game_root"], "library_paths": list(p["library_paths"])}
                                for game, p in profiles.items()}
        return out

    def save_settings(self, value):
        value = self.validate_settings(value)
        value["game_profiles"][value["game"]] = {
            "game_root": value["game_root"], "library_paths": list(value["library_paths"])}
        path = self.root / "settings.json"
        if path.exists():
            shutil.copy2(path, self.root / "settings.previous.json")
        atomic_json(path, value)
        self.log("settings_saved", "配置已保存")
        return value

    def switch_game(self, game):
        if game not in ("kk", "kks"):
            raise ValueError("游戏必须是 KK 或 KKS")
        value = self.settings()
        value["game_profiles"][value["game"]] = {
            "game_root": value["game_root"], "library_paths": list(value["library_paths"])}
        profile = value["game_profiles"].get(game, {"game_root": "", "library_paths": []})
        return self.save_settings({**value, **profile, "game": game})

    def log(self, event, message):
        directory = self.root / "logs"
        directory.mkdir(exist_ok=True)
        now = datetime.now(timezone.utc)
        with (directory / (now.strftime("%Y-%m-%d") + ".jsonl")).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": now.isoformat(), "event": event, "message": str(message)}, ensure_ascii=False) + "\n")

    def save_report(self, report):
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".json"
        path = self.root / "history" / name
        atomic_json(path, report)
        self.log("scan_saved", str(path))
        return path

    def history(self):
        folder = self.root / "history"
        return sorted(folder.glob("*.json"), reverse=True) if folder.exists() else []


class ScanCache:
    VERSION = 1

    def __init__(self, path, force=False):
        self.path = Path(path)
        self.force = force
        self.lock = threading.Lock()
        self.items, self.hits, self.misses = {}, 0, 0
        if self.path.exists():
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                if value.get("version") == self.VERSION and isinstance(value.get("items"), dict):
                    self.items = value["items"]
            except (OSError, ValueError, AttributeError):
                pass

    @staticmethod
    def signature(path):
        stat = Path(path).stat()
        return [stat.st_size, stat.st_mtime_ns]

    @staticmethod
    def _valid_value(kind, value):
        # These are reader results, not reports: they have no schema_version.
        if not isinstance(value, dict) or not all(isinstance(value.get(k), str) for k in ("path", "status")):
            return False

        def strings(items):
            return isinstance(items, list) and all(isinstance(item, str) for item in items)

        if kind == "card":
            if (value["status"] not in ("parsed", "partial", "invalid", "unsupported")
                    or not isinstance(value.get("kind"), str)
                    or not strings(value.get("diagnostics"))
                    or not strings(value.get("unhandled_plugins", [] if value["status"] == "invalid" else None))
                    or not isinstance(value.get("references"), list)):
                return False
            for ref in value["references"]:
                if (not isinstance(ref, dict)
                        or not all(isinstance(ref.get(k), str) for k in
                                   ("guid", "source_path", "source_plugin", "source_key", "label"))
                        or not ref["guid"].strip()
                        or not all(isinstance(ref.get(k, ""), str) for k in ("name", "author"))):
                    return False
            return True
        if kind == "manifest":
            if (value["status"] not in ("ok", "invalid", "unsupported")
                    or not all(isinstance(value.get(k), str) for k in ("guid", "name", "version", "author"))
                    or (value["status"] == "ok" and not value["guid"].strip())
                    or not strings(value.get("games")) or not strings(value.get("issues"))
                    or not isinstance(value.get("migrations"), list)):
                return False
            for rule in value["migrations"]:
                if (not isinstance(rule, dict)
                        or rule.get("type") not in ("Migrate", "MigrateAll", "StripAll")
                        or not all(isinstance(rule.get(k), str) and rule[k].strip() for k in ("old_guid", "new_guid"))):
                    return False
                if rule["type"] == "Migrate" and (
                        not isinstance(rule.get("category"), str) or not rule["category"].strip()
                        or not all(type(rule.get(k)) is int and -(2**31) <= rule[k] < 2**31 for k in ("id_old", "id_new"))):
                    return False
            return True
        return False

    def get(self, kind, path):
        key = kind + ":" + str(Path(path).resolve()).casefold()
        with self.lock:
            item = self.items.get(key)
            try:
                if not self.force and isinstance(item, dict) and item.get("signature") == self.signature(path):
                    value = item.get("value")
                    if self._valid_value(kind, value):
                        self.hits += 1
                        return value
            except OSError:
                pass
            self.misses += 1
        return None

    def put(self, kind, path, value, signature):
        try:
            if signature == self.signature(path):
                key = kind + ":" + str(Path(path).resolve()).casefold()
                with self.lock:
                    self.items[key] = {"signature": signature, "value": value}
        except OSError:
            pass

    def save(self):
        atomic_json(self.path, {"version": self.VERSION, "items": self.items})

    def clear(self):
        self.items = {}
        self.save()
