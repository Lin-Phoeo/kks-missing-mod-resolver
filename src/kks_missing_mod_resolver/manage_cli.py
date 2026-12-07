"""Scriptable management; writes require an explicit apply/download/undo command."""
import argparse
import json
from pathlib import Path

from .catalog import CatalogClient, lookup
from .exporting import export_json
from .manager import Manager


def main(argv=None):
    parser = argparse.ArgumentParser(description="KKS 模组管理：扫描、目录、文件操作与回执")
    parser.add_argument("--state-dir", help="独立配置/缓存/历史目录")
    sub = parser.add_subparsers(dest="command", required=True)
    config = sub.add_parser("configure", help="保存配置")
    config.add_argument("--game-root", required=True)
    config.add_argument("--game", choices=["kk", "kks"], default="kks")
    config.add_argument("--library", action="append", default=[])
    config.add_argument("--workers", type=int, default=4)
    check = sub.add_parser("check", help="扫描，默认全库")
    check.add_argument("cards", nargs="*")
    check.add_argument("--type", choices=["character", "coordinate", "scene"], action="append")
    check.add_argument("--force", action="store_true")
    health = sub.add_parser("health", help="只读检查模组清单、重复 GUID 和文件完整性")
    health.add_argument("--deep", action="store_true", help="读取完整文件摘要和包内 CRC")
    health.add_argument("--include-library", action="store_true", help="也检查备份和资料目录")
    catalog = sub.add_parser("catalog", help="默认只读缓存")
    group = catalog.add_mutually_exclusive_group()
    group.add_argument("--refresh", action="store_true")
    group.add_argument("--import-file")
    group.add_argument("--import-original", help="只读取原 MMManager EXE 的内置 CSV，不执行原程序")
    group.add_argument("--export-file", help="导出当前游戏的七列目录 CSV，拒绝覆盖")
    plan = sub.add_parser("plan", help="生成文件操作预览，不执行")
    plan.add_argument("operation", choices=["install", "backup", "restore", "delete_backup"])
    plan.add_argument("paths", nargs="+")
    plan.add_argument("--out", required=True, help="新计划文件；拒绝覆盖")
    apply = sub.add_parser("apply", help="执行审核过的计划")
    apply.add_argument("plan")
    apply.add_argument("--yes", action="store_true", required=True)
    download = sub.add_parser("download", help="按本地目录中的 GUID 下载")
    download.add_argument("guid")
    download.add_argument("--url", help="多候选时指定目录中某项的精确 URL")
    download.add_argument("--allow-unknown-game", action="store_true")
    download.add_argument("--yes", action="store_true", required=True)
    undo = sub.add_parser("undo", help="按回执撤销文件动作")
    undo.add_argument("receipt")
    undo.add_argument("--yes", action="store_true", required=True)
    resume = sub.add_parser("resume", help="继续下载任务的未完成项")
    resume.add_argument("receipt")
    resume.add_argument("--yes", action="store_true", required=True)
    legacy = sub.add_parser("import-config", help="从旧版 config.ini 导入目录与选项")
    legacy.add_argument("ini")
    legacy.add_argument("--yes", action="store_true", required=True)
    sub.add_parser("history", help="列出扫描和动作历史")
    sub.add_parser("clear-cache", help="清除扫描缓存，保留历史")
    args = parser.parse_args(argv)
    manager = Manager(args.state_dir)
    try:
        if args.command == "configure":
            root = Path(args.game_root).resolve()
            if not (root / "mods").is_dir():
                raise ValueError("游戏目录必须包含 mods")
            result = manager.store.save_settings({**manager.store.settings(), "game_root": str(root),
                       "game": args.game, "library_paths": args.library, "workers": args.workers})
        elif args.command == "check":
            report = manager.inspect(cards=args.cards or None, types=args.type, force=args.force)
            result = {"summary": report["summary"], "history_path": report["history_path"],
                      "cancelled": report["cancelled"], "cache": report.get("cache")}
        elif args.command == "catalog":
            client = CatalogClient(manager.store.root / "catalog")
            game = manager.store.settings()["game"]
            if args.import_original:
                result = client.import_original(args.import_original, game=game)
            elif args.export_file:
                result = client.export_file(args.export_file, game=game)
            elif args.refresh or args.import_file:
                result = manager.catalog(import_path=args.import_file)
            else:
                result = client.cached(game=game)
            if "entries" in result:
                result = {**{k: v for k, v in result.items() if k != "entries"}, "count": len(result["entries"])}
        elif args.command == "health":
            result = manager.health(deep=args.deep, include_library=args.include_library)
        elif args.command == "plan":
            result = manager.plan(args.operation, args.paths)
            export_json(result, args.out)
        elif args.command == "apply":
            plan_value = json.loads(Path(args.plan).read_text(encoding="utf-8"))
            result = manager.execute(plan_value["operation"], [], plan=plan_value)
        elif args.command == "download":
            cache = CatalogClient(manager.store.root / "catalog").cached(game=manager.store.settings()["game"])
            entries = lookup(cache, args.guid)
            if args.url:
                entries = [e for e in entries if e["url"] == args.url]
            if len(entries) != 1:
                raise ValueError(f"找到 {len(entries)} 个候选；多版本请用 --url 明确选择，未找到请先更新目录")
            result = manager.download(entries, allow_unknown_game=args.allow_unknown_game)
        elif args.command == "undo":
            result = manager.undo(args.receipt)
        elif args.command == "resume":
            result = manager.resume_download(args.receipt)
        elif args.command == "import-config":
            from .legacy_config import read_legacy_config
            result = manager.store.save_settings(read_legacy_config(args.ini, manager.store.settings()))
        elif args.command == "history":
            result = {"scans": [str(p) for p in manager.store.history()],
                      "health": [str(p) for p in (manager.store.root / "health").glob("*.json")],
                      "actions": [str(p) for p in (manager.store.root / "actions").glob("*.json")]}
        else:
            manager.clear_cache()
            result = {"cleared": True}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("overall") in ("failed", "partial", "cancelled"):
            return 1
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"操作未完成：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
