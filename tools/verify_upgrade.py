"""Real Windows shell-drop and Tk workflows against disposable fixtures."""
import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import struct
import sys
import threading
import time
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tests")]
from test_manager import ManagerTests
from test_catalog_seed import container_bytes, csv_bytes as seed_csv
from kks_missing_mod_resolver.catalog import CatalogClient
from kks_missing_mod_resolver.desktop import ManagerApp, filedialog, messagebox


def shell_drop(hwnd, paths):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    user.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user.SendMessageW.restype = ctypes.c_ssize_t
    data = struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(map(str, paths)) + "\0\0").encode("utf-16-le")
    handle = kernel.GlobalAlloc(0x42, len(data))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    pointer = kernel.GlobalLock(handle)
    if not pointer:
        raise ctypes.WinError(ctypes.get_last_error())
    ctypes.memmove(pointer, data, len(data))
    kernel.GlobalUnlock(handle)
    user.SendMessageW(hwnd, 0x0233, handle, 0)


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
    app = None
    checks, errors = [], []
    messagebox.showerror = lambda *a, **kw: errors.append(a)
    messagebox.showinfo = lambda *a, **kw: None
    messagebox.askyesno = lambda *a, **kw: True

    def check(name, value):
        if not value:
            raise AssertionError(name)
        checks.append(name)

    def idle():
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            app.update()
            if not app.busy and not app.page_requests and not app._debounce_handles:
                break
            time.sleep(.02)
        check("background_job_finished", not app.busy and not app.page_requests)
        if errors:
            raise AssertionError(errors)

    def shot(name, window=None):
        from PIL import ImageGrab
        window = window or app
        window.update()
        user = ctypes.windll.user32
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        ImageGrab.grab(window=user.GetAncestor(window.winfo_id(), 2)).save(args.out / name)

    try:
        card = fixture.card(("installed", "local", "backup", "remote", "missing"))
        named = card.with_name("中文 带 空格.png")
        named.write_bytes(card.read_bytes())
        fixture.archive(fixture.library / "local.zipmod", "local")
        fixture.archive(fixture.game / "mods/installed.zipmod", "installed")
        fixture.archive(fixture.game / "mods_backup/backup.zipmod", "backup")
        fixture.catalog_file()
        app = ManagerApp(state_dir=fixture.manager.store.root)
        app.report_callback_exception = lambda *a: errors.append([str(v) for v in a])
        app.update()
        check("native_drop_registered", bool(app.file_drop and app.file_drop.hwnd))
        shot("empty.png")
        shell_drop(app.file_drop.hwnd, [named, named])
        app.update()
        check("shell_drop_unicode_dedup", app.cards == [str(named)])
        check("drop_selected_mode", app.mode.get() == "所选卡片")
        app.start_btn.invoke()
        idle()
        check("drop_scan_results", {r['status'] for r in app.report['results']} ==
              {"installed", "local_available", "restore_available", "download_available", "missing"})
        shot("dependencies.png")
        app.geometry("1120x800")
        app.update()
        shot("minimum-window.png")
        check("footer_visible", app.selection_actions.winfo_rooty() < app.winfo_rooty() + app.winfo_height() - 20)
        old_cards = list(app.cards)
        app.set_busy(True)
        shell_drop(app.file_drop.hwnd, [fixture.game])
        app.update()
        check("busy_drop_rejected", app.cards == old_cards)
        app.set_busy(False)
        shell_drop(app.file_drop.hwnd, [fixture.game / "UserData/chara"])
        app.update()
        check("folder_drop_accepted", app.cards == [str(fixture.game / "UserData/chara")])
        app.game.set("KK")
        app.game_box.event_generate("<<ComboboxSelected>>")
        app.update()
        check("fresh_kk_profile_empty", app.mods.get() == "")
        kk = fixture.root / "KK 游戏"
        (kk / "mods").mkdir(parents=True)
        kk_card = kk / "UserData/chara/角色.png"
        kk_card.parent.mkdir(parents=True)
        kk_card.write_bytes(named.read_bytes())
        fixture.archive(kk / "mods/local.zipmod", "local", ("Koikatsu",))
        app.mods.set(str(kk))
        shell_drop(app.file_drop.hwnd, [kk_card])
        app.update()
        app.start_btn.invoke()
        idle()
        check("kk_manifest_matched", any(r['guid'] == 'local' and r['status'] == 'installed' for r in app.report['results']))
        app.game.set("KKS")
        app.game_box.event_generate("<<ComboboxSelected>>")
        app.update()
        check("kks_profile_restored", Path(app.mods.get()).parent.resolve() == fixture.game.resolve())
        remote = fixture.manager.catalog(force=False)['entries'][0]
        cancelled = threading.Event()
        cancelled.set()
        job = app.manager.download([remote], cancelled)
        app.download_queue()
        idle()
        check("download_queue_lists_interrupted", bool(app.download_tree.get_children()))
        app.download_tree.selection_set("0")
        app.download_resume()
        idle()
        check("queue_resume_downloaded", app.last_receipt['results'][0]['status'] == 'downloaded')
        check("queue_parent_record", Path(app.last_receipt['resumed_from']).resolve() == Path(job['receipt_path']).resolve())
        app.download_queue()
        idle()
        shot("downloads.png", app.download_tree.winfo_toplevel())
        legacy = fixture.root / "config.ini"
        legacy.write_text(f"[DEFAULT]\ngame_path={fixture.game}\npng_workers=3\n[ACTIVE]\nchara=true\nscene=false\ncoordinate=true\n", encoding='utf-8')
        filedialog.askopenfilename = lambda **kw: str(legacy)
        app.import_legacy_config()
        check("legacy_settings_saved", app.manager.store.settings()['workers'] == 3)
        check("legacy_type_combination", app.settings_value['scan_types'] == ['character', 'coordinate'])
        entries = [{"name": f"[作者{i % 3}] 测试包 {i:04d}", "guid": f"sample.{i}", "author": f"作者{i % 3}",
                    "category": "服装" if i % 2 else "地图", "size_text": "2 MiB", "url": f"http://127.0.0.1/{i}.zipmod"}
                   for i in range(751)]
        with patch("kks_missing_mod_resolver.catalog.CatalogClient.cached", return_value={"entries": entries, "source": "synthetic", "issues": []}):
            app.catalog_window()
            idle()
        app.update()
        check("catalog_first_page", len(app.catalog_tree.get_children()) == 250)
        for _ in range(3):
            app.catalog_next.invoke()
        check("catalog_last_page_accessible", len(app.catalog_tree.get_children()) == 1 and "4 / 4" in app.catalog_page_text.get())
        app.catalog_query.set("sample.750")
        idle()
        check("catalog_search_beyond_first_page", len(app.catalog_tree.get_children()) == 1)
        app.catalog_query.set("")
        idle()
        app.catalog_author.set("作者1")
        app.catalog_category.set("服装")
        check("catalog_author_category_filters", len(app.catalog_tree.get_children()) == 125)
        shot("catalog.png", app.catalog_view)
        app.catalog_view.destroy()
        source = fixture.catalog_file()
        filedialog.askopenfilename = lambda **kw: str(source)
        app.import_catalog()
        idle()
        app.catalog_window()
        idle()
        check("catalog_import_updates_rows", len(app.catalog_tree.get_children()) == 1)
        exported = args.out / "catalog-export.csv"
        filedialog.asksaveasfilename = lambda **kw: str(exported)
        app.export_catalog()
        idle()
        check("catalog_export_from_ui", exported.exists() and "remote.zipmod" in exported.read_text(encoding="utf-8-sig"))
        check("catalog_export_result_visible", "已导出 1 项" in app.status.get())
        original = fixture.root / "合成 原程序.exe"
        original.write_bytes(container_bytes([("step3_kk/d_download.csv", seed_csv([
            ["1", "http://127.0.0.1/first.zipmod", "[甲作者] first.zipmod", "", "1M", "duplicate", ""],
            ["2", "http://127.0.0.1/second.zipmod", "[乙作者] second.zipmod", "", "2M", "duplicate", ""]]), True, b"x")]))
        filedialog.askopenfilename = lambda **kw: str(original)
        app.import_original_catalog()
        idle()
        app.update()
        check("catalog_original_import_from_ui", len(app.catalog_tree.get_children()) == 2)
        data = CatalogClient(app.manager.store.root / "catalog").cached()
        check("catalog_original_source_preserved", data["metadata"]["source_type"] == "original-exe" and
              Path(data["source"]).resolve() == original.resolve())
        check("catalog_duplicate_guid_retained", [r["guid"] for r in data["entries"]] == ["duplicate", "duplicate"])
        shot("catalog-imported.png", app.catalog_view)
        check("no_tk_errors", not errors)
        (args.out / "acceptance.json").write_text(json.dumps({"checks": checks, "passed": len(checks), "errors": errors,
            "native_shell_message": "WM_DROPFILES with real HDROP", "explorer_mouse_gesture": "not used",
            "synthetic_inputs_only": True}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"passed": len(checks), "out": str(args.out)}))
    finally:
        if app:
            app.destroy()
        fixture.tearDown()
        ManagerTests.tearDownClass()


if __name__ == "__main__":
    main()
