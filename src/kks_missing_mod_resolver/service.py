import concurrent.futures
from collections import Counter
from datetime import datetime, timezone
import os
from pathlib import Path
import threading

from . import __version__
from .references import read_card
from .resolver import build_index, resolve_reference
from .zipmods import read_manifest


class Cancelled(Exception):
    pass


def collect_files(paths, suffixes, cancel, excluded_paths=()):
    found, visited, errors = {}, set(), []
    excluded = [Path(p).resolve() for p in excluded_paths]

    def visit(path):
        if cancel.is_set():
            raise Cancelled("检查已取消")
        try:
            path = Path(path).resolve(strict=True)
            if any(path == p or path.is_relative_to(p) for p in excluded):
                return
            if path.is_file():
                if path.suffix.lower() in suffixes:
                    found[str(path).casefold()] = path
                return
            key = str(path).casefold()
            if key in visited:
                return
            visited.add(key)
            with os.scandir(path) as entries:
                for entry in entries:
                    # Resolve junctions and track visited targets to prevent cycles.
                    try:
                        if entry.is_dir(follow_symlinks=True) or entry.name.lower().endswith(tuple(suffixes)):
                            visit(Path(entry.path))
                    except OSError as exc:
                        errors.append(f"{entry.path}：{exc}")
        except OSError as exc:
            errors.append(f"{path}：{exc}")

    for path in paths:
        visit(path)
    return sorted(found.values()), errors


def scan(card_paths, installed_paths, local_paths=(), game="kks", cancel=None, progress=None, cache=None, workers=4, excluded_paths=()):
    cancel = cancel or threading.Event()
    progress = progress or (lambda text, done, total: None)
    if game not in ("kk", "kks"):
        raise ValueError("游戏必须是 KK 或 KKS")
    if not card_paths or not installed_paths:
        raise ValueError("请选择卡片和安装模组目录")
    if type(workers) is not int or not 1 <= workers <= 32:
        raise ValueError("线程数必须为1到32")

    def read_cached(kind, path, reader):
        if cache is None:
            return reader(path)
        cached = cache.get(kind, path)
        if cached is not None:
            return cached
        try:
            signature = cache.signature(path)
        except OSError:
            return reader(path)
        value = reader(path)
        cache.put(kind, path, value, signature)
        return value
    report = {"schema_version": 1, "app_version": __version__, "game": game,
              "created_at": datetime.now(timezone.utc).isoformat(), "cards": [], "results": [],
              "issues": [], "installed_manifests": [], "local_manifests": [], "cancelled": False,
              "scope": "只读目录检查；只覆盖已识别 Sideloader ZIPMOD 引用，不保证游戏内兼容"}
    try:
        progress("正在收集模组文件…", 0, 0)
        installed, errors = collect_files(installed_paths, {".zipmod", ".zip"}, cancel)
        report["issues"].extend(errors)
        local, errors = collect_files(local_paths, {".zipmod", ".zip"}, cancel, excluded_paths)
        report["issues"].extend(errors)
        installed_set = {str(p).casefold() for p in installed}
        local = [p for p in local if str(p).casefold() not in installed_set]
        total = len(installed) + len(local)
        files = [(p, "installed_manifests") for p in installed] + [(p, "local_manifests") for p in local]
        # Bounded batches avoid queuing every archive when cancel is requested.
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(files), 32):
                if cancel.is_set():
                    raise Cancelled("检查已取消")
                batch = files[start:start + 32]
                for (path, target), manifest in zip(batch, pool.map(lambda p: read_cached("manifest", p, read_manifest), [x[0] for x in batch])):
                    report[target].append(manifest)
                    if manifest.get("status") != "ok" or manifest.get("issues"):
                        report["issues"].extend(f"{path}：{issue}" for issue in manifest.get("issues", []))
                progress("正在读取模组清单…", min(start + len(batch), total), total)
        cards, errors = collect_files(card_paths, {".png"}, cancel)
        report["issues"].extend(errors)
        mod_index = build_index(report["installed_manifests"], report["local_manifests"])
        if not cards:
            report["issues"].append("所选路径没有 PNG 卡片")
        for i, path in enumerate(cards):
            if cancel.is_set():
                raise Cancelled("检查已取消")
            progress(f"正在检查：{path.name}", i, len(cards))
            if cancel.is_set():
                raise Cancelled("检查已取消")
            try:
                card = read_cached("card", path, read_card)
            except (OSError, ValueError) as exc:
                card = {"path": str(path), "status": "invalid", "kind": "unknown",
                        "references": [], "diagnostics": [str(exc)]}
            report["cards"].append(card)
            for ref in card["references"]:
                if cancel.is_set():
                    raise Cancelled("检查已取消")
                report["results"].append(resolve_reference(ref, game=game, index=mod_index))
        if cancel.is_set():
            raise Cancelled("检查已取消")
        progress("检查完成", len(cards), len(cards))
    except Cancelled:
        report["cancelled"] = True
        report["issues"].append("用户取消检查；当前结果只包含已处理的文件")
    if cache is not None:
        cache.save()
        report["cache"] = {"hits": cache.hits, "misses": cache.misses,
                           "validation": "path-size-mtime; use force scan for independent content verification"}
    report["summary"] = {
        "cards": len(report["cards"]), "references": len(report["results"]),
        "unique_guids": len({r["guid"] for r in report["results"]}),
        "statuses": dict(Counter(r["status"] for r in report["results"])),
        "card_statuses": dict(Counter(c["status"] for c in report["cards"])),
        "archives": len(report["installed_manifests"]) + len(report["local_manifests"]),
    }
    return report
