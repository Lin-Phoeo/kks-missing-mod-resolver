"""Exercise real Tk controls against a temporary game and a loopback download."""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tests")]
from test_manager import ManagerTests
from kks_missing_mod_resolver.desktop import ManagerApp, filedialog, messagebox


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (OSError, AttributeError):
        pass
    ManagerTests.setUpClass()
    fixture = ManagerTests()
    fixture.setUp()
    card = fixture.card(("installed", "local", "backup", "remote"))
    local = fixture.archive(fixture.library / "local.zipmod", "local")
    fixture.archive(fixture.game / "mods/installed.zipmod", "installed")
    fixture.archive(fixture.game / "mods_backup/folder/backup.zipmod", "backup")
    catalog = fixture.catalog_file()
    original_sha = hashlib.sha256(card.read_bytes()).hexdigest()
    errors, checks = [], []
    messagebox.showerror = lambda *a, **kw: errors.append(a)
    messagebox.showinfo = lambda *a, **kw: None
    messagebox.askyesno = lambda *a, **kw: True
    app = ManagerApp(state_dir=fixture.manager.store.root)
    app.report_callback_exception = lambda *a: errors.append([str(v) for v in a])

    def check(name, truth):
        if not truth:
            raise AssertionError(name)
        checks.append(name)

    def capture(name, window=None):
        from PIL import ImageGrab
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
        user32.GetAncestor.restype = wintypes.HWND
        target = window or app
        target.update()
        handle = user32.GetAncestor(target.winfo_id(), 2)
        ImageGrab.grab(window=handle).save(out / name)

    def idle():
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            app.update()
            if not app.busy and not app.page_requests and not app._debounce_handles:
                break
            time.sleep(.015)
        check("worker_finished", not app.busy and not app.page_requests)
        if errors:
            raise AssertionError(errors)

    def rescan():
        app.start_btn.invoke()
        idle()

    def select(guid):
        item = next(key for key, rows in app.rows.items() if rows[0]["guid"] == guid)
        app.tree.selection_set(item)
        app.tree.event_generate("<<TreeviewSelect>>")
        app.update()

    def act(guid, operation):
        select(guid)
        app.action_buttons[operation].invoke()
        app.update()
        app.candidate_tree.selection_set("0")
        app.candidate_apply.invoke()
        idle()
        if operation != "download":
            check("plan_before_" + operation, bool(app.last_plan["tasks"]))
            app.plan_apply.invoke()
            idle()
        check(operation + "_completed", app.last_receipt["overall"] == "completed")

    try:
        app.update()
        check("default_full_library", app.mode.get() == "全库")
        capture("empty.png")
        check("actions_disabled_without_selection", app.action_buttons['install'].instate(['disabled']))
        filedialog.askopenfilename = lambda **kw: str(catalog)
        app.import_catalog()
        idle()
        rescan()
        check("all_result_types_visible", {"installed", "local_available", "restore_available", "download_available"} == {r["status"] for r in app.report["results"]})
        check("paths_collapse_after_report", not app.paths_open)
        app.chips['actionable'].invoke()
        check("actionable_filter", len(app.tree.get_children()) == 3)
        select('local')
        check("only_relevant_local_action", not app.action_buttons['install'].instate(['disabled']) and app.action_buttons['restore'].instate(['disabled']))
        capture("dependencies.png")
        app.chips['attention'].invoke()
        check("empty_filter_message", bool(app.empty_label.winfo_manager()) and not app.tree.get_children())
        app.clear_filters()
        app.geometry("1120x800")
        app.update()
        check("footer_inside_small_window", app.export_button.winfo_rooty() + app.export_button.winfo_height() <= app.winfo_rooty() + app.winfo_height())
        check("small_window_keeps_table", app.tree.winfo_height() >= 140)
        for key, widget in (("export", app.export_button), ("install", app.action_buttons['install']), ("scope", app.mode_box)):
            check("small_window_control_" + key, widget.winfo_width() >= widget.winfo_reqwidth()
                  and widget.winfo_rootx() >= app.winfo_rootx()
                  and widget.winfo_rootx() + widget.winfo_width() <= app.winfo_rootx() + app.winfo_width())
        capture("small-window.png")
        app.geometry("1360x900")
        app.update()
        rescan()
        check("warm_cache_used", app.report["cache"]["hits"] >= 4)
        app.search.set("no-such-guid")
        idle()
        check("search_empty", not app.tree.get_children())
        app.search.set("")
        idle()
        act("local", "install")
        check("install_keeps_source", local.is_file() and (fixture.game / "mods/KKSResolver/local.zipmod").is_file())
        rescan()
        act("backup", "restore")
        check("restore_moved_from_backup", not (fixture.game / "mods_backup/folder/backup.zipmod").exists())
        rescan()
        act("remote", "download")
        check("real_local_http_download", (fixture.game / "mods/KKSResolver/remote.zipmod").is_file())
        rescan()
        check("dependencies_now_installed", {r["status"] for r in app.report["results"]} == {"installed"})
        app.inventory()
        app.update()
        check("inventory_lists_all_files", len(app.inventory_tree.get_children()) == 4)
        app.show_page("dependencies")
        target = fixture.game / "mods/KKSResolver/local.zipmod"
        app.prepare_action("backup", [str(target)])
        idle()
        app.plan_apply.invoke()
        idle()
        check("backup_removed_install_copy", not target.exists())
        receipt = app.last_receipt["receipt_path"]
        app.history_window()
        idle()
        key = next(key for key in app.history_tree.get_children() if app.history_tree.item(key)["values"][-1] == Path(receipt).name)
        app.history_tree.selection_set(key)
        app.history_show()
        check('history_selects_receipt_for_export', app.last_receipt['receipt_path'] == receipt)
        history_copy = out / 'history-selected.json'
        filedialog.asksaveasfilename = lambda **kw: str(history_copy)
        app.export_receipt()
        check('history_export_is_displayed_receipt', json.loads(history_copy.read_text(encoding='utf-8'))['receipt_path'] == receipt)
        app.close_details()
        app.history_undo()
        idle()
        check("history_undo_restores_file", target.is_file())
        app.prepare_action("install", [str(local)])
        idle()
        check("conflict_refuses_overwrite", not app.last_plan["tasks"] and bool(app.last_plan["issues"]))
        app.plan_window.destroy()
        app.mode.set("所选卡片")
        app.cards = [str(card)]
        rescan()
        check("selected_scan_scope_kept", app.report["scan_scope"]["mode"] == "selected" and not app.report["automatic_backup_eligible"])
        for kind in ("json", "csv"):
            path = out / ("report." + kind)
            filedialog.asksaveasfilename = lambda **kw: str(path)
            app.export(kind)
            check(kind + "_exported", path.is_file())
        app.mode.set("全库")
        rescan()
        check("original_card_unchanged", hashlib.sha256(card.read_bytes()).hexdigest() == original_sha)
        app.settings_window()
        app.update()
        check("settings_page_opens", app.pages['settings'].winfo_ismapped())
        app.show_page("dependencies")
        for combination in (("character", "coordinate"), ("character", "scene"), ("coordinate", "scene")):
            app.settings_window()
            for key, variable in app.settings_types.items():
                variable.set(key in combination)
            app.settings_save.invoke()
            app.update()
            check("saved_type_combination_" + "_".join(combination), set(app.manager.store.settings()['scan_types']) == set(combination))
            rescan()
            check("custom_scope_" + "_".join(combination), set(app.report['scan_scope']['types']) == set(combination) and not app.report['automatic_backup_eligible'])
        app.mode.set("全库")
        rescan()
        app.update()
        app.help_window()
        app.update()
        check("help_available", app.pages['help'].winfo_ismapped())
        app.show_page("dependencies")
        capture("desktop.png")
        duplicate = fixture.game / "mods/duplicate.zipmod"
        duplicate.write_bytes((fixture.game / "mods/installed.zipmod").read_bytes())
        (fixture.game / "mods/broken.zipmod").write_bytes(b"broken archive")
        app.action_buttons['health'].invoke()
        app.health_run.invoke()
        idle()
        check("health_quick_covers_installed_only", len(app.last_health['files']) == 6 and not app.last_health['deep'])
        check("health_duplicate_unchecked", app.last_health['duplicates'][0]['classification'] == 'unchecked')
        check("health_detects_broken", any(row['status'] == 'invalid' for row in app.last_health['files']))
        app.health_filter.set('重复 GUID')
        app.health_render()
        check("duplicate_filter", len(app.health_tree.get_children()) == 2)
        app.health_mode.set("深度 CRC / SHA-256")
        app.health_run.invoke()
        idle()
        check("health_exact_duplicate", app.last_health['duplicates'][0]['classification'] == 'identical')
        check("health_reads_crc", all(row['crc_checked'] for row in app.last_health['files'] if row['status'] == 'ok'))
        app.health_filter.set('全部文件')
        app.health_render()
        capture('health.png')
        health_export = out / 'health.json'
        filedialog.asksaveasfilename = lambda **kw: str(health_export)
        app.health_export()
        check('health_exported', health_export.is_file())
        check('health_history_saved', Path(app.last_health['history_path']).is_file())
        check('health_does_not_move_files', duplicate.is_file() and (fixture.game / 'mods/broken.zipmod').is_file())
        app.show_page("dependencies")
        filedialog.askopenfilename = lambda **kw: str(health_export)
        app.open_report()
        app.update()
        check('exported_health_reopens', len(app.health_tree.get_children()) == 6 and app.last_health['deep'])
        app.show_page("dependencies")
        reopened = ManagerApp(report=json.loads(health_export.read_text(encoding='utf-8')), state_dir=fixture.root / 'report-only-state')
        reopened.update()
        check('health_startup_report_dispatch', reopened.last_health['deep'] and len(reopened.health_tree.get_children()) == 6 and reopened.report is None)
        reopened.destroy()
        app.history_window()
        idle()
        check('health_in_history', any(app.history_tree.item(i)['values'][1] == '健康检查' for i in app.history_tree.get_children()))
        app.show_page("dependencies")
        recovery = {"schema_version": 1, "operation": "download", "overall": "receipt_error", "journal_error": "synthetic locked journal",
                    "receipt_path": str(out / 'locked.json'), "results": [{"entry": {"name": "first.zipmod"}, "status": "downloaded", "path": "synthetic/first.zipmod"},
                    {"entry": {"name": "second.zipmod"}, "status": "pending"}], "summary": {"downloaded": 1, "pending": 1}}
        notices = []
        previous_notify = messagebox.showerror
        messagebox.showerror = lambda *a, **kw: notices.append(a)
        app.close_requested = True
        app.events.put(('receipt_error', {'message': 'synthetic journal failure', 'receipt': recovery}))
        app.poll()
        app.update()
        check('receipt_error_cancels_exit', app.winfo_exists() and not app.close_requested and bool(notices))
        emergency = out / 'emergency-receipt.json'
        filedialog.asksaveasfilename = lambda **kw: str(emergency)
        app.export_receipt()
        check('emergency_receipt_exported', json.loads(emergency.read_text(encoding='utf-8'))['results'][0]['status'] == 'downloaded')
        messagebox.showerror = previous_notify
        app.close_details()
        result = {"passed": len(checks), "checks": checks, "errors": errors,
                  "method": "real Tk controls; synthetic installation; loopback HTTP; dialog destinations and confirmations supplied by harness",
                  "summary": app.report["summary"]}
        (out / "acceptance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"passed": len(checks), "evidence": str(out)}, ensure_ascii=False))
    finally:
        if errors:
            (out / "errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")
        app.destroy()
        fixture.doCleanups()
        ManagerTests.tearDownClass()


if __name__ == "__main__":
    main()
