"""Application workflow shared by desktop controls and the command line."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import uuid

from .resolver import STATUS_ZH, game_compatible
from .service import scan
from .storage import Storage, ScanCache, atomic_json
from .zipmods import read_manifest

CARD_FOLDERS = {"character": "UserData/chara", "coordinate": "UserData/coordinate", "scene": "UserData/studio/scene"}


class DownloadReceiptError(OSError):
    def __init__(self, message, receipt):
        super().__init__(message)
        self.receipt = receipt
        receipt.update(overall="receipt_error", journal_error=str(message),
                       finished_at=datetime.now(timezone.utc).isoformat())
        receipt["summary"] = dict(Counter(r["status"] for r in receipt["results"]))


def under(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


class Manager:
    def __init__(self, state_dir=None):
        self.store = Storage(state_dir)

    def inspect(self, cards=None, types=None, force=False, cancel=None, progress=None):
        settings = self.store.settings()
        game_root = Path(settings["game_root"])
        if not settings["game_root"] or not (game_root / "mods").is_dir():
            raise ValueError("请选择包含 mods 文件夹的游戏目录")
        types = settings["scan_types"] if types is None else types
        if not types or not set(types) <= set(CARD_FOLDERS):
            raise ValueError("扫描类型无效")
        full = cards is None
        paths = [game_root / CARD_FOLDERS[t] for t in types] if full else cards
        backup = game_root / "mods_backup"
        local = settings["library_paths"] + ([str(backup)] if backup.is_dir() else [])
        cache = ScanCache(self.store.root / "scan-cache.json", force=force) if settings["cache_enabled"] else None
        self.store.log("scan_started", json.dumps({"paths": [str(p) for p in paths], "game": settings["game"]}, ensure_ascii=False))
        report = scan(paths, [game_root / "mods"], local, settings["game"], cancel, progress, cache,
                      settings["workers"], excluded_paths=[backup / ".recycle"])
        report["scan_scope"] = {"game_root": str(game_root.resolve()), "mode": "game_library" if full else "selected",
                                "types": types if full else [], "full_card_library": full and set(types) == set(CARD_FOLDERS)}
        for row in report["results"]:
            if row["status"] == "local_available" and any(under(m["path"], backup) for m in row["candidates"]):
                row.update(status="restore_available", status_zh=STATUS_ZH["restore_available"], reason="在游戏备份目录找到；可选择恢复。")
        if settings["use_catalog"]:
            from .catalog import CatalogClient
            client = CatalogClient(self.store.root / "catalog")
            # An ordinary scan uses local cache only. Updating the catalogue is explicit.
            try:
                catalog = client.cached(game=settings["game"], cancel=cancel)
                report["catalog"] = {k: v for k, v in catalog.items() if k != "entries"}
                by_guid = {}
                for entry in catalog["entries"]:
                    by_guid.setdefault(entry["guid"], []).append(entry)
                for row in report["results"]:
                    if row["status"] in ("missing", "incompatible", "migration_review"):
                        candidates = by_guid.get(row["guid"], [])
                        if candidates:
                            row["remote_candidates"] = candidates
                            if row["status"] == "missing":
                                row.update(status="download_available", status_zh=STATUS_ZH["download_available"],
                                           reason="远端目录有此 GUID；下载后还会校验清单和完整性。")
                            row["name"] = row.get("name") or candidates[0].get("name", "")
            except (OSError, ValueError) as exc:
                report["issues"].append("下载目录读取失败：" + str(exc))
        if cancel is not None and cancel.is_set():
            report["cancelled"] = True
        requested = {r["guid"] for r in report["results"]}
        migration_targets = {m["guid"] for r in report["results"] if r["status"] == "migrated" for m in r["candidates"]}
        migration_providers = set()
        for row in report["results"]:
            rules = row.get("migration") or []
            for rule in rules if isinstance(rules, list) else [rules]:
                if rule.get("provider"):
                    migration_providers.add(rule["provider"])
                if rule.get("new_guid"):
                    migration_targets.add(rule["new_guid"])
        report["unreferenced"] = [m for m in report["installed_manifests"] if m["status"] == "ok"
                                  and m["guid"] not in requested | migration_targets and m["path"] not in migration_providers]
        report["unreferenced_backups"] = [m for m in report["local_manifests"] if m["status"] == "ok"
                                          and under(m["path"], backup) and m["guid"] not in requested | migration_targets
                                          and m["path"] not in migration_providers]
        report["unreferenced_scope"] = "只代表本次识别到的卡片引用，不能证明游戏或其他插件不再需要这些模组。"
        complete = (report["scan_scope"]["full_card_library"] and bool(report["cards"]) and not report["cancelled"]
                    and not report["issues"] and all(c["status"] == "parsed" and not c.get("unhandled_plugins") for c in report["cards"])
                    and all(r["status"] in ("installed", "duplicate", "migrated") for r in report["results"]))
        report["automatic_backup_eligible"] = complete
        report["summary"]["statuses"] = dict(Counter(r["status"] for r in report["results"]))
        history = self.store.save_report(report)
        report["history_path"] = str(history)
        if settings["auto_backup_unused"]:
            if complete:
                tasks = [m["path"] for m in report["unreferenced"]]
                if tasks:
                    receipt = self.execute("backup", tasks, cancel=cancel, progress=progress)
                    report["automatic_backup_receipt"] = receipt
                    report["automatic_backup_status"] = receipt["overall"]
                    report["inventory_stale"] = any(t.get("source_removed") or t.get("state") == "completed" for t in receipt.get("tasks", []))
                    report["cancelled"] = report["cancelled"] or receipt.get("cancelled", False) or bool(cancel and cancel.is_set())
            else:
                report["automatic_backup_skipped"] = "扫描范围或依赖覆盖不完整，自动备份已跳过；可在未引用列表中自行选择。"
        atomic_json(history, report)
        return report

    def catalog(self, force=True, import_path=None, cancel=None, progress=None):
        from .catalog import CatalogClient
        settings = self.store.settings()
        client = CatalogClient(self.store.root / "catalog")
        result = (client.import_file(import_path, game=settings["game"], cancel=cancel, progress=progress) if import_path else
                  client.load(game=settings["game"], force=force, cancel=cancel, progress=progress))
        self.store.log("catalog_loaded", f"{len(result['entries'])} 项 / {result.get('source')}")
        return result

    def health(self, deep=False, include_library=False, cancel=None, progress=None):
        from .health import inspect_health
        settings = self.store.settings()
        game = Path(settings["game_root"])
        if not settings["game_root"] or not (game / "mods").is_dir():
            raise ValueError("请先选择包含 mods 的游戏目录")
        paths = [game / "mods"]
        if include_library:
            paths.extend(Path(p) for p in settings["library_paths"])
            if (game / "mods_backup").is_dir():
                paths.append(game / "mods_backup")
        report = inspect_health(paths, game=settings["game"], deep=deep, cancel=cancel, progress=progress)
        report["scope"] = {"roots": [str(p.resolve()) for p in paths], "include_library": include_library,
                           "note": "跨备份/资料目录的重复不等于安装冲突；结果只代表文件检查，不是游戏兼容认证。"}
        for entry in report["files"]:
            entry["location"] = ("installed" if under(entry["path"], game / "mods") else
                                 "backup" if under(entry["path"], game / "mods_backup") else "library")
        path = self.store.root / "health" / (uuid.uuid4().hex + ".json")
        report["history_path"] = str(path)
        atomic_json(path, report)
        self._finish_log(report, "health_finished", str(path))
        return report

    def clear_cache(self):
        ScanCache(self.store.root / "scan-cache.json").clear()
        self.store.log("cache_cleared", "扫描缓存已清空；历史和下载目录保留")

    def plan(self, operation, paths, cancel=None, progress=None):
        from .actions import build_plan
        settings = self.store.settings()
        plan = build_plan(operation, paths, settings["game_root"], allowed_sources=settings["library_paths"],
                          cancel=cancel, progress=progress)
        plan["warnings"] = []
        if operation in ("install", "restore") and not plan.get("cancelled"):
            accepted = []
            for task in plan["tasks"]:
                manifest = read_manifest(task["source"])
                if manifest["status"] != "ok" or not game_compatible(manifest, settings["game"]):
                    plan["issues"].append({"source": task["source"], "code": "manifest_rejected",
                                           "message": "ZIPMOD 清单损坏或明确声明为其他游戏"})
                else:
                    accepted.append(task)
                    if not manifest.get("games"):
                        plan["warnings"].append(task["source"] + "：未声明游戏，兼容性需游戏内验证")
            plan["tasks"] = accepted
        return plan

    def execute(self, operation, paths, cancel=None, progress=None, plan=None):
        from .actions import execute_plan
        plan = plan if plan is not None else self.plan(operation, paths, cancel=cancel, progress=progress)
        receipt_path = self.store.root / "actions" / (uuid.uuid4().hex + ".json")
        receipt_path.parent.mkdir(exist_ok=True)
        result = execute_plan(plan, receipt_path, cancel=cancel, progress=progress)
        self._finish_log(result, "action_finished", str(receipt_path))
        return result

    def _finish_log(self, result, event, message):
        try:
            self.store.log(event, message)
        except OSError as exc:
            result.setdefault("runtime_warnings", []).append("动作结果已保留，附加日志写入失败：" + str(exc))

    def download(self, entries, cancel=None, progress=None, allow_unknown_game=False, resumed_from=None):
        from .downloads import download_entry
        cancel = cancel or threading.Event()
        settings = self.store.settings()
        if not settings["game_root"] or not (Path(settings["game_root"]) / "mods").is_dir():
            raise ValueError("请先设置游戏目录")
        destination = Path(settings["game_root"]) / "mods" / "KKSResolver"
        receipt_path = self.store.root / "actions" / (uuid.uuid4().hex + ".json")
        receipt = {"schema_version": 1, "operation": "download", "created_at": datetime.now(timezone.utc).isoformat(),
                   "game": settings["game"], "game_root": str(Path(settings["game_root"]).resolve()),
                   "allow_unknown_game": allow_unknown_game, "resumed_from": resumed_from,
                   "results": [{"entry": entry, "status": "pending", "reason": "尚未执行"} for entry in entries],
                   "cancelled": False, "overall": "running", "receipt_path": str(receipt_path)}

        def persist():
            receipt["summary"] = dict(Counter(r["status"] for r in receipt["results"]))
            try:
                atomic_json(receipt_path, receipt)
            except OSError as exc:
                raise DownloadReceiptError(str(exc), receipt) from exc

        persist()
        for index, item in enumerate(receipt["results"], 1):
            if cancel.is_set():
                receipt["cancelled"] = True
                break
            item.update(status="running", reason="正在处理")
            persist()
            def report_progress(text, done, total):
                if progress:
                    progress(f"{index}/{len(receipt['results'])} · {text}", done, total)

            result = download_entry(item["entry"], destination, game=settings["game"], cancel=cancel, progress=report_progress,
                                    allow_unknown_game=allow_unknown_game)
            item.update(result)
            if result.get("status") == "cancelled":
                receipt["cancelled"] = True
            persist()
        receipt["summary"] = dict(Counter(r["status"] for r in receipt["results"]))
        receipt["cancelled"] = receipt["cancelled"] or cancel.is_set()
        receipt["overall"] = ("cancelled" if receipt["cancelled"] else
                              "partial" if receipt["summary"].get("failed") else "completed")
        receipt["finished_at"] = datetime.now(timezone.utc).isoformat()
        persist()
        self._finish_log(receipt, "download_finished", str(receipt_path))
        return receipt

    def pending_download(self, receipt_path):
        receipt = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
        if (receipt.get("schema_version") != 1 or receipt.get("operation") != "download"
                or not isinstance(receipt.get("results"), list)):
            raise ValueError("不是可继续的下载任务")
        settings = self.store.settings()
        if (receipt.get("game") != settings["game"] or not receipt.get("game_root")
                or Path(receipt["game_root"]).resolve() != Path(settings["game_root"]).resolve()):
            raise ValueError("请切回此任务原来的游戏和目录；旧版未记录目标的任务请从目录重新选择")
        entries = []
        for item in receipt["results"]:
            if item.get("status") not in ("downloaded", "exists"):
                entry = item.get("entry")
                if not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and entry[k] for k in ("guid", "url")):
                    raise ValueError("任务中的下载条目不完整")
                entries.append(entry)
        return entries, receipt.get("allow_unknown_game") is True

    def resume_download(self, receipt_path, cancel=None, progress=None):
        entries, allow_unknown = self.pending_download(receipt_path)
        if not entries:
            raise ValueError("此任务已经完成，没有待继续的下载")
        return self.download(entries, cancel, progress, allow_unknown, str(Path(receipt_path).resolve()))

    def undo(self, receipt_path, cancel=None, progress=None):
        from .actions import rollback
        receipt = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
        target = self.store.root / "actions" / ("rollback-" + uuid.uuid4().hex + ".json")
        result = rollback(receipt, target, cancel=cancel, progress=progress)
        self._finish_log(result, "rollback_finished", str(target))
        return result
