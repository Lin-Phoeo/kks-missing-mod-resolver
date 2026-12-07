"""Check the Gemini layout with real Tk and disposable ManagerTests inputs.

Run sequentially with the other desktop checks. Screenshots capture only this
process's window; checks are assertions, not a count of implemented features.
"""
import argparse
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import time
import tkinter as tk
from tkinter import ttk
import traceback
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tests")]


def source_hashes():
    paths = [*(PROJECT / "src/kks_missing_mod_resolver").glob("*.py"),
             PROJECT / "tests/test_manager.py", PROJECT / "tests/test_core.py",
             PROJECT / "tests/test_catalog_downloads.py", Path(__file__).resolve()]
    return {path.relative_to(PROJECT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(paths)}


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New evidence directory")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    started = datetime.now(timezone.utc).isoformat()
    before_hashes = source_hashes()
    checks, errors, notices, screenshots, cleanup_errors = [], [], [], [], []
    measurements = {}
    failure = None
    app = fixture = None
    fixture_class_ready = False

    def check(name, condition, detail=""):
        if not condition:
            raise AssertionError(name + (": " + str(detail) if detail else ""))
        checks.append(name)

    def pump():
        app.update()
        if errors:
            raise AssertionError("Tk callback or unexpected dialog: " + str(errors))

    def wait(predicate, label, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            pump()
            if predicate():
                return
            time.sleep(.01)
        raise AssertionError("Timed out: " + label)

    def idle():
        wait(lambda: not app.busy and not app.page_requests and not app._debounce_handles,
             "job, page reads and debounced searches to finish")

    def windows():
        return [str(widget) for widget in descendants(app) if isinstance(widget, tk.Toplevel)]

    def bounds(widget):
        return [widget.winfo_rootx(), widget.winfo_rooty(),
                widget.winfo_width(), widget.winfo_height()]

    def inside(widget):
        x, y, width, height = bounds(widget)
        left, top, outer_width, outer_height = bounds(app)
        return (bool(widget.winfo_ismapped()) and width > 1 and height > 1
                and left <= x and top <= y
                and x + width <= left + outer_width
                and y + height <= top + outer_height)

    def resize(width, height):
        app.geometry(f"{width}x{height}+20+20")
        wait(lambda: (app.winfo_width(), app.winfo_height()) == (width, height)
             and not app._debounce_handles, f"actual client size {width}x{height}")
        measurements[f"client_{width}x{height}"] = bounds(app)

    def shot(name):
        from PIL import ImageGrab
        app.update_idletasks()
        user = ctypes.windll.user32
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        handle = user.GetAncestor(app.winfo_id(), 2)
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if not handle or owner.value != os.getpid():
            raise AssertionError("Screenshot target is not this process's Tk window")
        target = args.out / name
        with ImageGrab.grab(window=handle) as image:
            image.save(target)
            pixels = list(image.size)
        screenshots.append({"file": name, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                            "pixels": pixels, "client_bounds": bounds(app),
                            "page": app.active_page, "details_open": app.details_open,
                            "taskbar_bounds": bounds(app.taskbar)})

    def state_snapshot():
        return {path.relative_to(fixture.manager.store.root).as_posix():
                [hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns]
                for path in sorted(fixture.manager.store.root.rglob("*")) if path.is_file()}

    def variable_label(parent, variable):
        return [widget for widget in descendants(parent) if isinstance(widget, ttk.Label)
                and str(widget.cget("textvariable")) == str(variable)]

    try:
        if sys.platform != "win32":
            raise RuntimeError("This acceptance script requires Windows and a desktop session")
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
        from test_manager import ManagerTests
        from kks_missing_mod_resolver.desktop import ManagerApp, messagebox

        ManagerTests.setUpClass()
        fixture_class_ready = True
        fixture = ManagerTests()
        fixture.setUp()
        card = fixture.card(("layout.installed", "layout.local-only"))
        installed = fixture.archive(fixture.game / "mods/installed.zipmod", "layout.installed")
        local = fixture.archive(fixture.library / "local.zipmod", "layout.local-only")
        input_hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in (card, installed, local)}
        entries = [{"name": f"[合成作者{i % 3}] 模组 {i:04d}", "guid": f"layout.fixture.{i:04d}",
                    "author": f"合成作者{i % 3}", "category": "服装" if i % 2 else "地图",
                    "size_text": "合成数据", "url": f"http://127.0.0.1/{i}.zipmod"}
                   for i in range(600)]
        data = {"entries": entries, "source": "synthetic layout catalog", "issues": []}

        with ExitStack() as patches:
            network = patches.enter_context(patch("urllib.request.OpenerDirector.open",
                side_effect=AssertionError("Layout checks must not make HTTP requests")))
            patches.enter_context(patch.object(messagebox, "showerror",
                side_effect=lambda *a, **kw: errors.append([str(v) for v in a])))
            patches.enter_context(patch.object(messagebox, "showinfo",
                side_effect=lambda *a, **kw: notices.append([str(v) for v in a])))
            patches.enter_context(patch.object(messagebox, "askyesno", return_value=False))
            patches.enter_context(patch.object(messagebox, "askyesnocancel", return_value=None))
            app = ManagerApp(state_dir=fixture.manager.store.root)
            app.report_callback_exception = lambda *a: errors.append([str(v) for v in a])
            idle()
            check("state_is_fixture_owned", app.manager.store.root.resolve() == fixture.manager.store.root.resolve())
            check("game_selector_is_sidebar_child", app.game_box.master is app.sidebar)
            check("initial_no_toplevel", not windows(), windows())
            measurements["tk_scaling"] = float(app.tk.call("tk", "scaling"))

            app.cards = [str(card)]
            app.mode.set("所选卡片")
            app.start_btn.invoke()
            idle()
            check("synthetic_scan_has_expected_results", bool(app.report) and
                  {row["status"] for row in app.report["results"]} == {"installed", "local_available"})
            app.search.set("no-such-layout-reference")
            app.search.set("layout.local-only")
            check("dependency_search_is_debounced", bool(app._debounce_handles))
            idle()
            dependency_rows = app.tree.get_children()
            check("dependency_search_uses_last_value", len(dependency_rows) == 1
                  and app.tree.set(dependency_rows[0], "guid") == "layout.local-only")
            app.tree.selection_set(app.tree.get_children()[0])
            pump()
            selection = app.tree.selection()
            dependency_text = "合成依赖详情：local；只使用临时卡片。"
            dependency_scope = "合成依赖范围；与目录详情分开保存。"
            app.set_detail_text(dependency_text, title="合成依赖详情")
            app.set_detail_text(dependency_scope, diagnostics=True)
            app.open_details()
            pump()
            check("details_keeps_dependency_page", app.active_page == "dependencies")
            check("details_open_and_tree_visible", app.details_open and app.tree.winfo_ismapped()
                  and app.details_window.winfo_ismapped())
            close_buttons = [widget for widget in descendants(app.details_window)
                             if isinstance(widget, ttk.Button) and widget.cget("text") == "关闭"]
            check("one_detail_close_control", len(close_buttons) == 1)
            detail_close = close_buttons[0]
            detail_close.invoke()
            pump()
            check("detail_close_preserves_selection", not app.details_open and app.active_page == "dependencies"
                  and app.tree.winfo_ismapped() and app.tree.selection() == selection)
            app.open_details()

            patches.enter_context(patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", return_value=data))
            app.catalog_window()
            idle()
            check("new_catalog_detail_starts_closed", not app.details_open and app.detail.get("1.0", "end-1c") != dependency_text)
            menu = app.catalog_source_menu
            end = menu.index("end")
            menu_items = list(range(end + 1)) if end is not None else []
            check("catalog_source_has_four_commands", len(menu_items) == 4 and
                  all(menu.type(index) == "command" and menu.entrycget(index, "command") for index in menu_items))
            check("catalog_source_command_labels", [menu.entrycget(index, "label") for index in menu_items] ==
                  ["导入离线 CSV…", "从原程序读取目录…", "导出目录 CSV…", "主动更新在线目录"])
            check("catalog_download_disabled_without_selection", not app.catalog_tree.selection()
                  and app.catalog_download.instate(["disabled"]))
            app.catalog_query.set("no-such-layout-candidate")
            app.catalog_query.set(entries[-1]["guid"])
            check("catalog_search_is_debounced", bool(app._debounce_handles))
            idle()
            children = app.catalog_tree.get_children()
            check("catalog_search_reaches_last_page_candidate", len(children) == 1 and
                  app.catalog_tree.set(children[0], "guid") == entries[-1]["guid"])
            app.catalog_tree.selection_set(children[0])
            pump()
            check("catalog_download_enabled_with_selection", app.catalog_download.instate(["!disabled"]))
            app.catalog_details()
            pump()
            catalog_text = app.detail.get("1.0", "end-1c")
            catalog_scope = "合成目录范围；不属于卡片扫描。"
            app.set_detail_text(catalog_scope, diagnostics=True)
            check("catalog_detail_is_its_own_content", app.active_page == "catalog" and app.details_open
                  and entries[-1]["guid"] in catalog_text and dependency_text not in catalog_text)
            app.show_page("dependencies")
            pump()
            check("dependency_details_restored", app.details_open and app.detail.get("1.0", "end-1c") == dependency_text
                  and app.diagnostics.get("1.0", "end-1c") == dependency_scope
                  and app.detail_title.get() == "合成依赖详情" and app.tree.selection() == selection)
            detail_close.invoke()
            app.catalog_window()
            pump()
            check("closing_dependency_does_not_close_catalog", app.details_open
                  and app.detail.get("1.0", "end-1c") == catalog_text
                  and app.diagnostics.get("1.0", "end-1c") == catalog_scope
                  and app.detail_title.get() == "候选包对比")
            detail_close.invoke()
            app.show_page("dependencies")
            pump()
            check("dependency_closed_state_restored", not app.details_open
                  and app.detail.get("1.0", "end-1c") == dependency_text)
            app.open_details()
            app.catalog_window()
            pump()
            check("catalog_closed_state_independent", not app.details_open
                  and app.detail.get("1.0", "end-1c") == catalog_text)
            app.set_busy(True)
            try:
                pump()
                check("catalog_download_disabled_when_busy", app.catalog_download.instate(["disabled"]))
            finally:
                app.set_busy(False)
            pump()
            check("catalog_download_reenabled_after_busy", app.catalog_download.instate(["!disabled"]))
            app.catalog_tree.selection_remove(*app.catalog_tree.selection())
            pump()
            check("catalog_download_disabled_after_deselect", app.catalog_download.instate(["disabled"]))
            app.catalog_tree.selection_set(children[0])
            pump()

            app.settings_window()
            idle()
            settings_page = app.pages["settings"]
            stored_workers = app.manager.store.settings()["workers"]
            original_marker = str(app.nav_buttons["settings"].cget("text"))
            dirty_labels = [widget for widget in descendants(settings_page) if isinstance(widget, ttk.Label)
                            and str(widget.cget("style")) == "Dirty.TLabel"]
            check("settings_draft_interface", callable(settings_page.is_dirty) and callable(settings_page.save_draft)
                  and len(dirty_labels) == 1)
            dirty_variable = dirty_labels[0].cget("textvariable")
            check("settings_initially_clean", not settings_page.is_dirty() and app.settings_save.instate(["disabled"])
                  and app.settings_workers.get() == str(stored_workers) and stored_workers != 7)
            disk_before_draft = state_snapshot()
            app.settings_workers.set("7")
            pump()
            check("settings_edit_marks_dirty", settings_page.is_dirty() and app.settings_save.instate(["!disabled"])
                  and str(app.nav_buttons["settings"].cget("text")) != original_marker and bool(app.getvar(dirty_variable)))
            app.catalog_window()
            idle()
            app.settings_window()
            idle()
            check("settings_draft_survives_page_switch", app.pages["settings"] is settings_page
                  and app.settings_workers.get() == "7" and settings_page.is_dirty()
                  and state_snapshot() == disk_before_draft)
            app.settings_workers.set("0")
            pump()
            with patch.object(app.manager.store, "save_settings", wraps=app.manager.store.save_settings) as save_settings:
                rejected = settings_page.save_draft()
            pump()
            check("invalid_workers_returns_false", rejected is False)
            check("invalid_workers_does_not_write", not save_settings.called and state_snapshot() == disk_before_draft)
            inline_errors = variable_label(settings_page, app.settings_error)
            check("invalid_workers_error_is_inline", bool(app.settings_error.get()) and len(inline_errors) == 1
                  and inline_errors[0].winfo_ismapped() and not errors and not windows())
            check("invalid_workers_keeps_draft", app.settings_workers.get() == "0" and settings_page.is_dirty())
            for width, height in ((1120, 800), (1440, 900)):
                resize(width, height)
                check(f"settings_error_inside_{width}x{height}", inside(inline_errors[0]))
                ini_buttons = [widget for widget in descendants(settings_page)
                               if isinstance(widget, ttk.Button) and widget.cget("text") == "导入旧版 INI…"]
                check(f"settings_shortcuts_unclipped_{width}x{height}", len(ini_buttons) == 1
                      and inside(ini_buttons[0]) and ini_buttons[0].winfo_height() >= ini_buttons[0].winfo_reqheight())
                check(f"settings_taskbar_inside_{width}x{height}", inside(app.taskbar) and inside(app.cancel_btn))
                shot(f"settings-invalid-{width}x{height}.png")
            app.settings_workers.set("7")
            saved = settings_page.save_draft()
            pump()
            check("valid_workers_saved", saved is True and app.manager.store.settings()["workers"] == 7)
            check("settings_save_clears_dirty_and_error", not settings_page.is_dirty() and not app.settings_error.get()
                  and app.settings_save.instate(["disabled"]) and not app.getvar(dirty_variable)
                  and str(app.nav_buttons["settings"].cget("text")) == original_marker)

            app.settings_workers.set("8")
            pump()
            old_game, old_key = app.game.get(), app.settings_value["game"]
            old_mods, old_library = app.mods.get(), app.library.get()
            old_cards, old_report = list(app.cards), app.report
            pages_before_cancel = dict(app.pages)
            disk_before_cancel = state_snapshot()
            other_game = next(value for value in app.game_box.cget("values") if value != old_game)
            with patch.object(messagebox, "askyesnocancel", return_value=None) as confirm:
                app.game.set(other_game)
                app.game_box.event_generate("<<ComboboxSelected>>")
                pump()
            check("game_switch_asks_about_draft", confirm.call_count == 1)
            check("cancelled_game_switch_keeps_scope", app.game.get() == old_game and app.settings_value["game"] == old_key
                  and app.mods.get() == old_mods and app.library.get() == old_library
                  and app.cards == old_cards and app.report is old_report)
            check("cancelled_game_switch_keeps_draft_and_pages", app.pages == pages_before_cancel
                  and app.active_page == "settings" and app.settings_workers.get() == "8" and settings_page.is_dirty())
            check("cancelled_game_switch_does_not_write", state_snapshot() == disk_before_cancel)
            app.settings_workers.set("7")
            pump()
            check("reverting_saved_value_clears_marker", not settings_page.is_dirty()
                  and app.settings_save.instate(["disabled"]) and not app.getvar(dirty_variable)
                  and str(app.nav_buttons["settings"].cget("text")) == original_marker)

            for key, button in app.nav_buttons.items():
                button.invoke()
                idle()
                check("warm_page_" + key, app.active_page == key and not windows())
            page_identities = {key: id(page) for key, page in app.pages.items()}
            widget_count = sum(1 for _ in descendants(app))
            for width, height in ((1120, 800), (1440, 900)):
                size = f"{width}x{height}"
                resize(width, height)
                for key, button in app.nav_buttons.items():
                    button.invoke()
                    idle()
                    check(f"one_content_page_{size}_{key}", app.active_page == key
                          and app.content_host.pack_slaves() == [app.pages[key]])
                    check(f"taskbar_inside_{size}_{key}", inside(app.taskbar) and inside(app.cancel_btn))
                    check(f"no_toplevel_{size}_{key}", not windows(), windows())
                app.show_page("dependencies")
                app.open_details()
                idle()
                check("dependency_open_geometry_" + size, app.active_page == "dependencies" and app.details_open
                      and app.tree.winfo_ismapped() and inside(detail_close) and inside(app.taskbar))
                check("sidebar_game_visible_" + size, inside(app.game_box)
                      and inside(app.brand_sub) and app.brand_sub.winfo_width() >= app.brand_sub.winfo_reqwidth())
                shot(f"dependencies-details-{size}.png")
                detail_close.invoke()
                pump()
                check("close_keeps_selection_" + size, not app.details_open and app.tree.selection() == selection)
                app.catalog_window()
                app.open_details()
                idle()
                app.set_busy(True)
                try:
                    pump()
                    catalog_buttons = {widget.cget("text"): widget for widget in descendants(app.pages["catalog"])
                                       if isinstance(widget, ttk.Button)}
                    check("busy_catalog_geometry_" + size, app.catalog_download.instate(["disabled"])
                          and app.catalog_tree.winfo_ismapped() and inside(detail_close)
                          and all(label in catalog_buttons and inside(catalog_buttons[label])
                                  and catalog_buttons[label].winfo_width() >= catalog_buttons[label].winfo_reqwidth()
                                  for label in ("上一页", "下一页", "来源详情", "候选详情", "重读缓存"))
                          and inside(app.taskbar) and inside(app.cancel_btn))
                    shot(f"catalog-busy-details-{size}.png")
                finally:
                    app.set_busy(False)
                idle()
                check("pages_reused_" + size, page_identities == {key: id(page) for key, page in app.pages.items()}
                      and sum(1 for _ in descendants(app)) == widget_count and not windows())
            check("all_debounces_drained", not app._debounce_handles)
            check("six_requested_screenshots", len(screenshots) == 6)
            check("synthetic_inputs_unchanged", all(hashlib.sha256(path.read_bytes()).hexdigest() == digest
                  for path, digest in input_hashes.items()))
            check("no_http_requests", not network.called and not fixture.server.hits)
            check("no_unexpected_dialogs_or_tk_errors", not errors and not notices)
            check("sources_unchanged_during_checks", source_hashes() == before_hashes)
    except Exception as exc:
        failure = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()}
        if app is not None:
            try:
                shot("failure.png")
            except Exception as capture_error:
                failure["screenshot_error"] = str(capture_error)
    finally:
        if app is not None:
            try:
                app.cancel.set()
                deadline = time.monotonic() + 12
                while (app.busy or app.page_requests) and time.monotonic() < deadline:
                    app.update()
                    time.sleep(.01)
                if app.busy or app.page_requests:
                    cleanup_errors.append("Background work did not stop; fixture cleanup skipped")
                app.destroy()
            except Exception as exc:
                cleanup_errors.append(str(exc))
        if fixture is not None and not cleanup_errors:
            try:
                fixture.tearDown()
                if not fixture.doCleanups():
                    cleanup_errors.append("Fixture cleanup reported an error")
            except Exception as exc:
                cleanup_errors.append(str(exc))
        if fixture_class_ready:
            try:
                ManagerTests.tearDownClass()
            except Exception as exc:
                cleanup_errors.append(str(exc))
        after_hashes = source_hashes()
        success = failure is None and not errors and not cleanup_errors and before_hashes == after_hashes
        result = {"status": "passed" if success else "failed", "passed": len(checks), "checks": checks,
                  "failure": failure, "errors": errors, "notices": notices, "cleanup_errors": cleanup_errors,
                  "screenshots": screenshots, "screenshot_count": len(screenshots),
                  "measurements": measurements, "started_at": started,
                  "finished_at": datetime.now(timezone.utc).isoformat(),
                  "environment": {"platform": platform.platform(), "python": sys.version,
                                  "tk": tk.TkVersion},
                  "source_sha256": before_hashes, "source_sha256_after": after_hashes,
                  "method": "real Tk update; temporary ManagerTests fixture; 600 synthetic catalog rows; own-window ImageGrab",
                  "limits": ["Assertion count is not a count of new features; screenshots require human review",
                             "Busy gating uses set_busy, not a real download or cancellation acceptance",
                             "HTTP is blocked; fixture owns an unused loopback server",
                             "No real game inputs, Explorer gestures, portable EXE, cross-PC or performance certification"]}
        (args.out / "acceptance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"status": result["status"], "passed": len(checks), "screenshots": len(screenshots),
                          "failure": failure["message"] if failure else None, "out": str(args.out)}, ensure_ascii=False))
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
