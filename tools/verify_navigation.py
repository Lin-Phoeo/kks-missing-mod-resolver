"""Exercise the single-window shell with real Tk and disposable data."""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
import statistics
import sys
import threading
import time
import tkinter as tk
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tests")]
from test_manager import ManagerTests
from kks_missing_mod_resolver.desktop import ManagerApp, messagebox


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (OSError, AttributeError):
        pass
    ManagerTests.setUpClass()
    fixture = ManagerTests()
    fixture.setUp()
    errors, checks, measurements, notices = [], [], {}, []
    release = threading.Event()
    app = None

    def check(name, condition):
        if not condition:
            raise AssertionError(name)
        checks.append(name)

    def wait(predicate, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            app.update()
            if errors:
                raise AssertionError(errors)
            if predicate():
                return
            time.sleep(.01)
        raise AssertionError("timed out waiting for UI/worker")

    def idle():
        wait(lambda: not app.busy and not app.page_requests)

    def windows():
        return [child for child in app.winfo_children() if isinstance(child, tk.Toplevel)]

    def shot(name):
        from PIL import ImageGrab
        from ctypes import wintypes
        app.update()
        user = ctypes.windll.user32
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        ImageGrab.grab(window=user.GetAncestor(app.winfo_id(), 2)).save(args.out / name)

    def widgets(root):
        return 1 + sum(widgets(child) for child in root.winfo_children())

    try:
        card = fixture.card(("installed", "local"))
        fixture.archive(fixture.game / "mods/installed.zipmod", "installed")
        fixture.archive(fixture.library / "local.zipmod", "local")
        app = ManagerApp(state_dir=fixture.manager.store.root)
        app.report_callback_exception = lambda *a: errors.append([str(v) for v in a])
        messagebox.showerror = lambda *a, **kw: errors.append(a)
        messagebox.showinfo = lambda *a, **kw: notices.append(a)
        messagebox.askyesno = lambda *a, **kw: True
        messagebox.askyesnocancel = lambda *a, **kw: False
        app.update()
        app.inventory()
        app.update()
        check("empty_inventory_is_page_without_prompt", app.active_page == "inventory" and not notices and not windows())
        app.show_page("dependencies")
        app.cards, mode = [str(card)], app.mode
        mode.set("所选卡片")
        app.start_btn.invoke()
        idle()
        app.search.set("local")
        wait(lambda: not app._debounce_handles)
        app.tree.selection_set(app.tree.get_children()[0])
        app.update()
        selection = app.tree.selection()
        entries = [{"name": f"[作者{i % 10}] 模组 {i:05d}", "guid": f"package.{i}", "author": f"作者{i % 10}",
                    "category": "服装" if i % 2 else "地图", "url": f"http://127.0.0.1/{i}.zipmod"}
                   for i in range(20000)]
        data = {"entries": entries, "source": "synthetic 20,000 rows", "issues": []}
        called = []
        def slow_cache(*a, **kw):
            called.append(threading.get_ident())
            release.wait(8)
            return data
        with patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", side_effect=slow_cache):
            start = time.perf_counter()
            app.catalog_window()
            app.update_idletasks()
            measurements["cold_catalog_page_ms"] = round((time.perf_counter() - start) * 1000, 3)
            check("catalog_opens_before_read_finishes", bool(app.page_requests) and len(app.catalog_tree.get_children()) == 0)
            app.nav_buttons["help"].invoke()
            tick = []
            app.after(20, lambda: tick.append(True))
            wait(lambda: bool(tick))
            check("event_loop_responds_during_slow_read", app.active_page == "help" and bool(app.page_requests))
            release.set()
            idle()
            check("read_completion_does_not_steal_page", app.active_page == "help")
            check("catalog_io_off_ui_thread", called and called[0] != threading.get_ident())
            app.catalog_window()
            check("catalog_bounded_render", len(app.catalog_tree.get_children()) == 250 and "80" in app.catalog_page_text.get())
            app.catalog_query.set("package.19999")
            wait(lambda: not app._debounce_handles)
            check("search_reaches_last_of_20000", len(app.catalog_tree.get_children()) == 1)
            app.catalog_query.set("")
            wait(lambda: not app._debounce_handles)
            app.catalog_next.invoke()
            app.catalog_next.invoke()
            app.catalog_tree.selection_set("7")
            app.catalog_tree.yview_moveto(.6)
            app.update()
            page_text, selected, scroll = app.catalog_page_text.get(), app.catalog_tree.selection(), app.catalog_tree.yview()
            frame = app.catalog_view
            app.show_page("dependencies")
            check("dependency_filter_selection_kept", app.search.get() == "local" and app.tree.selection() == selection)
            app.catalog_window()
            app.update()
            check("catalog_state_kept", app.catalog_view is frame and app.catalog_page_text.get() == page_text and
                  app.catalog_tree.selection() == selected and app.catalog_tree.yview() == scroll and len(called) == 1)

        app.settings_window()
        app.settings_workers.set("7")
        before = app.manager.store.settings()["workers"]
        app.help_window()
        app.settings_window()
        check("settings_draft_survives_navigation", app.settings_workers.get() == "7" and app.manager.store.settings()["workers"] == before)
        for key in app.nav_buttons:
            app.nav_buttons[key].invoke()
            idle()
        count = widgets(app)
        identities = {key: id(frame) for key, frame in app.pages.items()}
        times = []
        for _ in range(8):
            for key, button in app.nav_buttons.items():
                started = time.perf_counter()
                button.invoke()
                app.update_idletasks()
                times.append((time.perf_counter() - started) * 1000)
                check("active_page_" + key, app.active_page == key)
                check("active_style_" + key, str(button.cget("style")) == "Current.Nav.TButton")
        measurements["warm_navigation_samples"] = len(times)
        measurements["warm_navigation_p95_ms"] = round(sorted(times)[int(len(times) * .95) - 1], 3)
        measurements["warm_navigation_median_ms"] = round(statistics.median(times), 3)
        check("navigation_does_not_create_windows", not windows())
        check("navigation_reuses_widgets", widgets(app) == count and identities == {key: id(frame) for key, frame in app.pages.items()})

        finished = []
        def task(cancel, progress):
            progress("合成后台任务", 1, 3)
            cancel.wait(10)
            return cancel.is_set()
        app.run_job(task, lambda result: finished.append(result), "合成后台任务")
        for key in ("catalog", "settings", "health", "downloads", "history", "help"):
            app.nav_buttons[key].invoke()
            app.update()
            check("busy_navigation_" + key, app.active_page == key)
        check("conflicting_actions_disabled", app.settings_save.instate(["disabled"]) and app.health_run.instate(["disabled"]))
        app.settings_save.invoke()
        check("busy_save_did_not_mutate_config", app.manager.store.settings()["workers"] == before)
        with patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", return_value=data):
            app.pages["catalog"].refresh()
            wait(lambda: not app.page_requests)
        check("read_completion_preserves_write_job", app.busy and app._done is not None and not finished)
        check("global_progress_visible_on_other_page", app.taskbar.winfo_ismapped() and app.cancel_btn.instate(["!disabled"]))
        shot("background-task.png")
        app.cancel_btn.invoke()
        idle()
        check("cancel_remains_available", finished == [True] and app.active_page == "help")

        app.catalog_window()
        app.geometry("1120x800")
        app.update()
        shot("catalog-single-window.png")
        for key in app.nav_buttons:
            app.nav_buttons[key].invoke()
            app.update()
            check("one_content_page_" + key, len(app.content_host.pack_slaves()) == 1)
            check("taskbar_in_window_" + key, app.cancel_btn.winfo_rooty() + app.cancel_btn.winfo_height() <= app.winfo_rooty() + app.winfo_height())
        app.show_page("dependencies")
        app.open_details()
        app.update()
        check("details_embedded", app.active_page == "dependencies" and app.details_open and app.tree.winfo_ismapped() and not windows())
        app.close_details()
        check("details_returns_to_origin", app.active_page == "dependencies")
        shot("dependencies-single-window.png")

        release.clear()
        late = []
        app.catalog_window()
        note = tk.StringVar(master=app)
        app._read_page("catalog", lambda: (release.wait(8), "old"), lambda value: late.append(value), note)
        app.game.set("KK")
        app.switch_game()
        release.set()
        with patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", return_value={"entries": [], "issues": [], "source": "new"}):
            app.catalog_window()
            idle()
        app.update()
        check("late_old_scope_result_ignored", not late and not app.catalog_tree.get_children())
        check("game_switch_invalidates_old_pages", app.settings_value["game"] == "kk" and app.catalog_view is not frame)
        with patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", side_effect=OSError("synthetic read failure")):
            app.pages["catalog"].refresh()
            idle()
        check("read_failure_stays_inline", not errors and not windows())
        with patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", return_value=data):
            app.pages["catalog"].refresh()
            idle()
        check("failed_read_can_retry", len(app.catalog_tree.get_children()) == 250)
        check("no_tk_errors", not errors)
        source_hashes = {str(path.relative_to(PROJECT)): hashlib.sha256(path.read_bytes()).hexdigest()
                         for path in (PROJECT / "src/kks_missing_mod_resolver").glob("*.py")}
        (args.out / "acceptance.json").write_text(json.dumps({"passed": len(checks), "checks": checks,
            "measurements": measurements, "errors": errors, "source_sha256": source_hashes,
            "method": "real Tk; synthetic installation and 20000 catalog rows; controlled read delays; no real game writes",
            "limits": "local timing only; not cross-PC or physical power-loss validation"}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"passed": len(checks), "measurements": measurements, "out": str(args.out)}, ensure_ascii=False))
    finally:
        release.set()
        if app is not None:
            app.destroy()
        fixture.tearDown()
        ManagerTests.tearDownClass()


if __name__ == "__main__":
    main()
