"""Verify the five detail/lifecycle fixes with real Tk and disposable fixtures.

Run serially in a Windows desktop session. This script opens its own windows;
screenshots never fall back to capturing the desktop. No real installation or
download is used. A successful run is not acceptance of the full Gemini spec.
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
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import traceback
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tests")]


def source_hashes():
    paths = [*(PROJECT / "src/kks_missing_mod_resolver").rglob("*.py"),
             PROJECT / "tests/test_manager.py", PROJECT / "tests/test_core.py",
             PROJECT / "tests/test_catalog_downloads.py",
             PROJECT / "tools/verify_gemini_layout.py", Path(__file__).resolve()]
    return {path.relative_to(PROJECT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(set(paths))}


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def bounds(widget):
    return [widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_width(), widget.winfo_height()]


class Gate:
    """Hold a real worker at a known point, without replacing the Tk scheduler."""

    def __init__(self, label, work):
        self.label, self.work = label, work
        self.entered, self.release, self.finished = (threading.Event() for _ in range(3))

    def __call__(self, *args, **kwargs):
        self.entered.set()
        try:
            if not self.release.wait(30):
                raise TimeoutError("Unreleased test gate: " + self.label)
            return self.work(*args, **kwargs)
        finally:
            self.finished.set()


class Scenario:
    def __init__(self, name, out):
        self.name, self.out = name, out
        self.app = self.fixture = None
        self.patches = ExitStack()
        self.threads, self.gates = [], []
        self.network_guards = []
        self.checks, self.errors, self.dialogs, self.cleanup_errors = [], [], [], []
        self.screenshots, self.exports, self.measurements = [], [], {}
        self.destroy_events = 0
        self.failure = None

    def check(self, name, condition, detail=""):
        if not condition:
            raise AssertionError(name + (": " + str(detail) if detail else ""))
        self.checks.append(name)

    def unexpected(self, label):
        def reject(*args, **kwargs):
            self.errors.append({"kind": label, "args": [str(arg) for arg in args[:2]]})
            raise AssertionError("Unexpected " + label)
        return reject

    def dialog(self, module, name, answers):
        pending = list(answers)

        def answer(*args, **kwargs):
            if not pending:
                return self.unexpected("extra dialog: " + name)(*args, **kwargs)
            value = pending.pop(0)
            self.dialogs.append({"method": name, "title": str(args[0] if args else kwargs.get("title", "")),
                                 "answer": value})
            return value
        return patch.object(module, name, side_effect=answer)

    def start(self, fixture_type, app_type):
        # These fallbacks catch unanticipated dialog entry points as well.
        self.patches.enter_context(patch("tkinter.messagebox._show", side_effect=self.unexpected("messagebox")))
        self.patches.enter_context(patch("tkinter.commondialog.Dialog.show", side_effect=self.unexpected("file dialog")))
        for target in ("urllib.request.OpenerDirector.open", "socket.socket.connect",
                       "socket.socket.connect_ex", "socket.getaddrinfo"):
            guard = self.patches.enter_context(patch(target, side_effect=self.unexpected("network: " + target)))
            self.network_guards.append(guard)
        original_start = threading.Thread.start

        def track_start(thread, *args, **kwargs):
            self.threads.append(thread)
            return original_start(thread, *args, **kwargs)
        self.patches.enter_context(patch.object(threading.Thread, "start", new=track_start))
        self.fixture = fixture_type()
        self.fixture.setUp()
        try:
            self.app = app_type(state_dir=self.fixture.manager.store.root)
        except Exception:
            self.app = tk._default_root  # Retain a partially constructed root for cleanup.
            raise

        def callback_error(*exc):
            self.errors.append({"kind": "Tk callback", "traceback": "".join(traceback.format_exception(*exc))})

        def destroyed(event):
            if event.widget is self.app:
                self.destroy_events += 1
        self.app.report_callback_exception = callback_error
        self.app.bind("<Destroy>", destroyed, add="+")
        self.app.geometry("1120x800+20+20")
        self.idle()
        self.wait(lambda: (self.app.winfo_width(), self.app.winfo_height()) == (1120, 800), "actual client size")
        self.check("fixture_state_only", self.app.manager.store.root.resolve() == self.fixture.manager.store.root.resolve())
        self.check("fixture_game_only", Path(self.app.settings_value["game_root"]).resolve() == self.fixture.game.resolve())
        self.measurements["tk_scaling"] = float(self.app.tk.call("tk", "scaling"))

    def alive(self):
        if self.app is None:
            return False
        try:
            return bool(self.app.winfo_exists())
        except tk.TclError:
            return False

    def pump(self, allow_closed=False):
        if self.alive():
            try:
                self.app.update()
            except tk.TclError:
                if not allow_closed or self.alive():
                    raise
        if self.errors:
            raise AssertionError("Tk callback, dialog or network error: " + str(self.errors))
        if not allow_closed and not self.alive():
            raise AssertionError("Root window was unexpectedly destroyed")

    def wait(self, predicate, label, *, seconds=12, allow_closed=False):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.pump(allow_closed)
            if predicate():
                return
            if not self.alive():
                raise AssertionError("Window closed before " + label)
            time.sleep(.01)
        raise AssertionError("Timed out: " + label)

    def idle(self):
        self.wait(lambda: not self.app.busy and not self.app.page_requests
                  and not self.app._debounce_handles and self.app.events.empty(),
                  "jobs, page reads and debounced callbacks to finish")

    def gate(self, label, work):
        gate = Gate(label, work)
        self.gates.append(gate)
        return gate

    def button(self, parent, text):
        matches = [widget for widget in descendants(parent)
                   if isinstance(widget, ttk.Button) and widget.cget("text") == text]
        self.check("unique_button_" + text, len(matches) == 1, len(matches))
        return matches[0]

    def disk_snapshot(self):
        return {path.relative_to(self.fixture.manager.store.root).as_posix():
                [hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns]
                for path in sorted(self.fixture.manager.store.root.rglob("*")) if path.is_file()}

    def shot(self, label):
        from PIL import ImageGrab
        if not self.alive():
            raise AssertionError("Cannot capture a destroyed window")
        self.app.update_idletasks()
        user = ctypes.windll.user32
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        handle = user.GetAncestor(self.app.winfo_id(), 2)
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if not handle or owner.value != os.getpid():
            raise AssertionError("Screenshot HWND does not belong to this process")
        target = self.out / f"{self.name}-{label}.png"
        with ImageGrab.grab(window=handle) as image:
            image.save(target)
            pixels = list(image.size)
        self.screenshots.append({"file": target.name, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                                 "pixels": pixels, "client_bounds": bounds(self.app),
                                 "page": self.app.active_page, "details_open": self.app.details_open,
                                 "tab": self.app.details_tabs.index("current")})

    def export_current(self, label, expected):
        target = self.fixture.root / (label + ".json")
        self.check(label + "_export_enabled", self.app.receipt_export_button.instate(["!disabled"]))
        with self.dialog(filedialog, "asksaveasfilename", [str(target)]) as choose:
            self.app.receipt_export_button.invoke()
            self.pump()
        self.check(label + "_save_dialog_once", choose.call_count == 1)
        self.check(label + "_file_created", target.is_file())
        payload = target.read_bytes()
        saved = json.loads(payload.decode("utf-8"))
        evidence = self.out / f"{self.name}-{label}.json"
        evidence.write_bytes(payload)
        self.exports.append({"file": evidence.name, "sha256": hashlib.sha256(payload).hexdigest(),
                             "equals_expected": saved == expected})
        self.check(label + "_json_matches_displayed_receipt", saved == expected, saved)

    def cleanup(self):
        self.measurements["before_cleanup"] = {"window_alive": self.alive(), "destroy_events": self.destroy_events}
        for gate in self.gates:
            gate.release.set()
        try:
            if self.app is not None:
                cancel = self.app.__dict__.get("cancel")
                if cancel is not None:
                    cancel.set()
                # Cleanup must not ask new questions after a failed assertion.
                self.app.close_requested = False
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if self.alive():
                    try:
                        self.app.update()
                    except Exception as exc:
                        self.cleanup_errors.append("drain: " + str(exc))
                        break
                pending = self.alive() and (self.app.__dict__.get("busy", False)
                                            or self.app.__dict__.get("page_requests"))
                if not pending and not any(thread.is_alive() for thread in self.threads):
                    break
                for thread in self.threads:
                    if thread.is_alive():
                        thread.join(timeout=.01)
                time.sleep(.01)
            live = [thread.name for thread in self.threads if thread.is_alive()]
            if live:
                self.cleanup_errors.append("Workers still alive; retained fixture: " + ", ".join(live))
                self.measurements["retained_fixture"] = str(self.fixture.root) if self.fixture is not None else None
            if self.alive():
                try:
                    self.app.destroy()
                except Exception as exc:
                    self.cleanup_errors.append("destroy: " + str(exc))
                    if self.alive():
                        tk.Tk.destroy(self.app)
            if self.fixture is not None and not live:
                try:
                    self.fixture.tearDown()
                finally:
                    if not self.fixture.doCleanups():
                        self.cleanup_errors.append("Fixture cleanup reported an error")
        except Exception as exc:
            self.cleanup_errors.append(str(exc))
        finally:
            self.patches.close()

    def result(self):
        return {"name": self.name,
                "status": "passed" if not self.failure and not self.errors and not self.cleanup_errors else "failed",
                "passed": len(self.checks), "checks": self.checks, "failure": self.failure,
                "errors": self.errors, "dialogs": self.dialogs, "cleanup_errors": self.cleanup_errors,
                "screenshots": self.screenshots, "exports": self.exports, "measurements": self.measurements,
                "destroy_events_including_cleanup": self.destroy_events,
                "threads": [{"name": thread.name, "alive_after_cleanup": thread.is_alive()} for thread in self.threads],
                "gates": [{"name": gate.label, "entered": gate.entered.is_set(), "released": gate.release.is_set(),
                           "finished": gate.finished.is_set()} for gate in self.gates]}


def synthetic_receipt(case, name, operation):
    path = case.fixture.manager.store.root / "actions" / (name + ".json")
    receipt = {"schema_version": 1, "operation": operation, "created_at": "2026-12-07T00:00:00+00:00",
               "overall": "completed", "cancelled": False, "receipt_path": str(path), "fixture_marker": name}
    if operation == "download":
        receipt.update(game="kks", game_root=str(case.fixture.game), summary={"downloaded": 1},
                       results=[{"entry": {"guid": "lifecycle." + name, "name": name + ".zipmod"},
                                 "status": "downloaded", "path": str(case.fixture.game / "mods" / (name + ".zipmod"))}])
    else:
        receipt.update(summary={"completed": 1}, tasks=[{"source": str(case.fixture.library / (name + ".zipmod")),
                       "target": str(case.fixture.game / "mods" / (name + ".zipmod")), "state": "completed"}])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt


def receipt_binding(case):
    app = case.app
    receipt_a = synthetic_receipt(case, "history-A", "install")
    receipt_b = synthetic_receipt(case, "download-B", "download")
    app.history_window()
    case.idle()
    rows = [row for row in app.history_tree.get_children()
            if app.history_tree.set(row, "path") == Path(receipt_a["receipt_path"]).name]
    case.check("history_reads_A_from_disk", len(rows) == 1)
    app.history_tree.selection_set(rows[0])
    case.pump()
    case.button(app.pages["history"], "查看记录").invoke()
    case.pump()
    text_a = app.receipt_text(receipt_a)
    case.check("history_shows_A", app.current_detail_receipt() == receipt_a
               and app.detail.get("1.0", "end-1c") == text_a and app.details_open)
    app.download_queue()
    case.idle()
    rows = app.download_tree.get_children()
    case.check("download_reads_only_B", len(rows) == 1)
    app.download_tree.selection_set(rows[0])
    case.pump()
    case.button(app.pages["downloads"], "查看明细").invoke()
    case.pump()
    case.check("downloads_show_B", app.current_detail_receipt() == receipt_b
               and app.detail.get("1.0", "end-1c") == app.receipt_text(receipt_b))
    case.check("global_last_receipt_is_B", app.last_receipt == receipt_b)
    app.history_window()
    case.idle()
    case.check("return_restores_history_A", app.active_page == "history" and app.details_open
               and app.detail.get("1.0", "end-1c") == text_a and app.current_detail_receipt() == receipt_a)
    case.export_current("restored-A", receipt_a)
    case.shot("history-A-restored")

    app.set_detail_text(app.receipt_text(receipt_b), diagnostics=True, receipt=receipt_b)
    app.details_tabs.select(1)
    case.pump()
    case.check("diagnostics_has_own_receipt_B", app.current_detail_receipt() == receipt_b)
    case.export_current("diagnostics-B", receipt_b)
    app.details_tabs.select(0)
    case.pump()
    case.check("normal_tab_still_has_A", app.current_detail_receipt() == receipt_a)
    case.export_current("normal-A", receipt_a)
    ordinary = "普通详情：这不是操作回执。"
    app.set_detail_text(ordinary)
    case.pump()
    case.check("ordinary_text_clears_only_normal_receipt", app.current_detail_receipt() is None
               and app.receipt_export_button.instate(["disabled"]))
    app.receipt_export_button.invoke()
    case.pump()
    with case.dialog(messagebox, "showinfo", [None]) as info:
        app.export_receipt()
    case.check("direct_export_rejects_stale_global_receipt", info.call_count == 1 and app.last_receipt == receipt_b)
    case.shot("ordinary-export-disabled")
    app.details_tabs.select(1)
    case.pump()
    case.check("normal_replacement_does_not_clear_diagnostics", app.current_detail_receipt() == receipt_b
               and app.receipt_export_button.instate(["!disabled"]))
    app.set_detail_text("普通检查范围：没有附加回执。", diagnostics=True)
    case.pump()
    case.check("ordinary_diagnostics_disables_export", app.current_detail_receipt() is None
               and app.receipt_export_button.instate(["disabled"]))
    app.download_queue()
    case.idle()
    case.check("history_edits_do_not_clear_download_receipt", app.current_detail_receipt() == receipt_b
               and app.receipt_export_button.instate(["!disabled"]))
    app.history_window()
    case.idle()
    case.check("plain_history_restores_without_receipt", app.details_tabs.index("current") == 1
               and app.detail.get("1.0", "end-1c") == ordinary and app.current_detail_receipt() is None
               and app.receipt_export_button.instate(["disabled"]))


def plan_origin(case):
    app = case.app
    local = case.fixture.archive(case.fixture.library / "lifecycle-install.zipmod", "lifecycle.install")
    original = local.read_bytes()
    help_text, help_scope = "帮助详情保留标记", "帮助范围保留标记"
    app.help_window()
    app.set_detail_text(help_text, title="帮助原有详情")
    app.set_detail_text(help_scope, diagnostics=True)
    app.open_details(True)
    case.pump()
    app.show_page("dependencies")
    app.set_detail_text("合成安装前的依赖详情")
    app.open_details()
    gate = case.gate("real-plan", app.manager.plan)
    with patch.object(app.manager, "plan", side_effect=gate) as plan_call:
        app.prepare_action("install", [str(local)])
        case.wait(gate.entered.is_set, "planning worker to enter its gate")
        case.check("planning_started_from_dependencies", app.busy and app.job_origin == "dependencies")
        app.help_window()
        case.pump()
        case.check("help_selected_before_plan_finishes", app.active_page == "help" and app.busy
                   and not gate.release.is_set())
        gate.release.set()
        case.wait(lambda: not app.busy and getattr(app, "plan_window", None) is not None
                  and app.plan_window.winfo_exists(), "real plan preview")
        case.check("real_plan_has_one_temporary_install", plan_call.call_count == 1 and len(app.last_plan["tasks"]) == 1
                   and app.last_plan["tasks"][0]["source"] == str(local.resolve()))
        case.check("preview_does_not_change_help_page", app.active_page == "help"
                   and app.detail.get("1.0", "end-1c") == help_text
                   and app.diagnostics.get("1.0", "end-1c") == help_scope)
        target = Path(app.last_plan["tasks"][0]["target"])
        case.check("install_target_is_temporary", target.resolve().is_relative_to(case.fixture.game.resolve()))
        case.check("plan_confirmation_enabled", app.plan_apply.instate(["!disabled"]))
        with patch.object(app.manager, "execute", wraps=app.manager.execute) as execute:
            app.plan_apply.invoke()
            case.idle()
        case.check("real_plan_executed_once", execute.call_count == 1)
    receipt = app.last_receipt
    case.check("temporary_install_completed", receipt["operation"] == "install" and receipt["overall"] == "completed"
               and target.read_bytes() == original and local.read_bytes() == original)
    case.check("receipt_persisted_in_fixture", Path(receipt["receipt_path"]).resolve().is_relative_to(case.fixture.root.resolve())
               and json.loads(Path(receipt["receipt_path"]).read_text(encoding="utf-8")) == receipt)
    case.check("help_survives_execution", app.active_page == "help" and app.details_open
               and app.detail_title.get() == "帮助原有详情" and app.details_tabs.index("current") == 1
               and app.detail.get("1.0", "end-1c") == help_text
               and app.diagnostics.get("1.0", "end-1c") == help_scope
               and app.current_detail_receipt() is None and app.receipt_export_button.instate(["disabled"]))
    case.check("plan_toplevel_closed", not any(isinstance(widget, tk.Toplevel) for widget in descendants(app)))
    case.shot("help-preserved")
    app.show_page("dependencies")
    case.pump()
    case.check("execution_receipt_belongs_to_dependencies", app.details_open and app.current_detail_receipt() == receipt
               and app.detail.get("1.0", "end-1c") == app.receipt_text(receipt))
    case.export_current("installed-receipt", receipt)
    case.shot("dependencies-receipt")


def download_origin(case):
    app = case.app
    receipt = synthetic_receipt(case, "origin-download", "download")
    app.set_detail_text("依赖页等待受控下载回执")
    app.open_details()
    app.help_window()
    help_text = "帮助详情：下载完成后仍须保留。"
    app.set_detail_text(help_text)
    app.open_details()
    gate = case.gate("download-result-stub", lambda *args, **kwargs: receipt)
    with patch.object(app.manager, "download", side_effect=gate) as download:
        app.start_download([{"guid": "lifecycle.download-origin", "name": "合成包"}], origin="dependencies")
        case.wait(gate.entered.is_set, "controlled download worker")
        case.check("explicit_download_origin_used", app.busy and app.job_origin == "dependencies"
                   and app.active_page == "help")
        gate.release.set()
        case.idle()
        case.check("download_boundary_called_once", download.call_count == 1)
    case.check("download_does_not_overwrite_help", app.active_page == "help" and app.detail.get("1.0", "end-1c") == help_text
               and app.current_detail_receipt() is None and app.receipt_export_button.instate(["disabled"]))
    app.show_page("dependencies")
    case.pump()
    case.check("download_receipt_written_to_explicit_origin", app.current_detail_receipt() == receipt
               and app.detail.get("1.0", "end-1c") == app.receipt_text(receipt))
    case.shot("explicit-origin")


def invalid_settings(case, action):
    app = case.app
    app.settings_window()
    case.idle()
    settings = app.pages["settings"]
    app.settings_workers.set("0")
    case.pump()
    draft = settings.draft()
    case.check("invalid_draft_exists", settings.is_dirty() and not app.settings_error.get())
    app.help_window()
    case.idle()
    old_game, old_key = app.game.get(), app.settings_value["game"]
    old_mods, old_library = app.mods.get(), app.library.get()
    disk = case.disk_snapshot()
    case.check("settings_hidden_before_attempt", app.active_page == "help" and not settings.winfo_ismapped())
    with case.dialog(messagebox, "askyesnocancel", [True]) as confirm, \
            patch.object(app.manager.store, "save_settings", wraps=app.manager.store.save_settings) as save:
        if action == "close":
            app.close()
        else:
            other = next(value for value in app.game_box.cget("values") if value != old_game)
            app.game.set(other)
            app.game_box.event_generate("<<ComboboxSelected>>")
        case.pump()
    case.check("save_was_requested_once", confirm.call_count == 1)
    case.check("invalid_save_keeps_window", case.alive() and not app.close_requested and case.destroy_events == 0)
    case.check("invalid_save_shows_settings", app.active_page == "settings" and settings.winfo_ismapped())
    labels = [widget for widget in descendants(settings) if isinstance(widget, ttk.Label)
              and str(widget.cget("textvariable")) == str(app.settings_error)]
    case.check("inline_error_is_present", bool(app.settings_error.get()) and len(labels) == 1)
    x, y, width, height = bounds(labels[0])
    left, top, outer_width, outer_height = bounds(app)
    case.check("inline_error_is_visible_inside_window", labels[0].winfo_ismapped() and width > 1 and height > 1
               and left <= x and top <= y and x + width <= left + outer_width and y + height <= top + outer_height)
    case.check("invalid_draft_preserved", app.settings_workers.get() == "0" and settings.is_dirty() and settings.draft() == draft)
    case.check("old_game_and_directories_preserved", app.game.get() == old_game and app.settings_value["game"] == old_key
               and app.mods.get() == old_mods and app.library.get() == old_library)
    case.check("invalid_save_does_not_write", save.call_count == 0 and case.disk_snapshot() == disk)
    case.measurements["inline_error"] = app.settings_error.get()
    case.shot("visible-error")


def deferred_close(case, variant):
    app = case.app
    app.settings_window()
    case.idle()
    settings = app.pages["settings"]
    baseline_workers = app.settings_workers.get()
    case.check("fixture_has_clean_settings", not settings.is_dirty() and baseline_workers not in ("7", "8"))
    if variant != "new":
        app.settings_workers.set("7")
        case.pump()
    initial_draft = settings.draft()
    disk = case.disk_snapshot()
    app.help_window()
    completed = []
    gate = case.gate("deferred-close-work", lambda cancel, progress: {"cancel_seen": cancel.is_set()})
    app.run_job(gate, completed.append, "合成后台任务：等待受控释放")
    case.wait(gate.entered.is_set, "background worker to wait")
    with case.dialog(messagebox, "askyesno", [] if variant == "new" else [True]) as discard, \
            case.dialog(messagebox, "askyesnocancel", [None]) as final_confirm:
        app.close()
        case.pump()
        case.check("close_waits_for_running_worker", case.alive() and app.busy and app.close_requested
                   and app.cancel.is_set() and not gate.finished.is_set())
        case.check("initial_confirmation_matches_draft", discard.call_count == (0 if variant == "new" else 1)
                   and final_confirm.call_count == 0)
        app.settings_window()
        if variant == "new":
            app.settings_workers.set("7")
        elif variant == "changed":
            app.settings_workers.set("8")
        case.pump()
        waiting_draft = settings.draft()
        case.check("waiting_draft_is_dirty", settings.is_dirty())
        case.check("draft_change_matches_scenario", (waiting_draft != initial_draft) == (variant != "unchanged"))
        case.measurements["draft_while_waiting"] = waiting_draft
        if variant == "unchanged":
            case.shot("approved-draft-waiting")
        gate.release.set()
        case.wait(lambda: bool(completed) and not app.busy, "worker result and deferred-close decision", allow_closed=True)
        case.check("worker_observed_cancellation", completed == [{"cancel_seen": True}] and gate.finished.is_set())
        if variant == "unchanged":
            case.check("approved_unchanged_draft_not_asked_again", discard.call_count == 1 and final_confirm.call_count == 0)
            case.check("approved_unchanged_draft_really_closes", not case.alive() and case.destroy_events == 1)
        else:
            case.check("new_draft_requires_final_confirmation", final_confirm.call_count == 1)
            case.check("cancel_final_confirmation_keeps_window", case.alive() and case.destroy_events == 0
                       and not app.close_requested and not app.busy)
            case.pump()
            case.check("cancel_final_confirmation_keeps_draft", settings.is_dirty() and settings.draft() == waiting_draft)
            app.help_window()
            app.settings_window()
            case.pump()
            case.check("window_remains_usable_after_cancel", app.active_page == "settings" and settings.draft() == waiting_draft)
            case.shot("cancelled-final-close")
    case.check("deferred_close_does_not_save_draft", case.disk_snapshot() == disk
               and str(app.manager.store.settings()["workers"]) == baseline_workers)


def diagnostics_scroll(case):
    app = case.app
    text = "\n".join(f"详情行 {index:03d}：合成内容。" for index in range(300))
    diagnostics = "\n".join(f"范围行 {index:03d}：合成诊断。" for index in range(300))
    app.set_detail_text(text, title="独立滚动位置")
    app.set_detail_text(diagnostics, diagnostics=True)
    app.open_details()
    case.pump()
    app.detail.yview_moveto(.18)
    case.pump()
    detail_before = app.detail.yview()[0]
    app.details_tabs.select(1)
    case.pump()
    app.diagnostics.yview_moveto(.53)
    case.pump()
    diagnostics_before = app.diagnostics.yview()[0]
    case.check("two_tabs_start_at_distinct_middle_offsets", .1 < detail_before < .3 and .4 < diagnostics_before < .7
               and abs(detail_before - diagnostics_before) > .2)
    app.help_window()
    app.set_detail_text("帮助详情短文。")
    app.set_detail_text("帮助范围短文。", diagnostics=True)
    app.open_details()
    case.pump()
    app.show_page("dependencies")
    case.idle()
    case.check("diagnostics_page_and_selected_tab_restored", app.active_page == "dependencies" and app.details_open
               and app.details_tabs.index("current") == 1 and app.detail_title.get() == "独立滚动位置")
    case.check("both_long_texts_restored", app.detail.get("1.0", "end-1c") == text
               and app.diagnostics.get("1.0", "end-1c") == diagnostics)
    diagnostics_after = app.diagnostics.yview()[0]
    case.check("diagnostics_scroll_restored", abs(diagnostics_after - diagnostics_before) <= .015,
               [diagnostics_before, diagnostics_after])
    app.details_tabs.select(0)
    case.pump()
    detail_after = app.detail.yview()[0]
    case.check("ordinary_scroll_independent", abs(detail_after - detail_before) <= .015, [detail_before, detail_after])
    app.details_tabs.select(1)
    case.pump()
    case.check("diagnostics_scroll_survives_tab_switch", abs(app.diagnostics.yview()[0] - diagnostics_before) <= .015)
    case.measurements["yview"] = {"detail_before": detail_before, "detail_after": detail_after,
                                   "diagnostics_before": diagnostics_before, "diagnostics_after": diagnostics_after,
                                   "tolerance": .015}
    case.shot("restored-middle")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New evidence directory; never overwrite an earlier run")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    before_hashes = source_hashes()
    started = datetime.now(timezone.utc).isoformat()
    results, cleanup_errors = [], []
    failure = None
    fixture_class_ready = False
    cases = [("receipt-binding", receipt_binding), ("plan-origin", plan_origin),
             ("download-origin", download_origin),
             ("invalid-close", lambda case: invalid_settings(case, "close")),
             ("invalid-game-switch", lambda case: invalid_settings(case, "game")),
             ("deferred-new-draft", lambda case: deferred_close(case, "new")),
             ("deferred-changed-draft", lambda case: deferred_close(case, "changed")),
             ("deferred-approved-draft", lambda case: deferred_close(case, "unchanged")),
             ("diagnostics-scroll", diagnostics_scroll)]
    try:
        if sys.platform != "win32":
            raise RuntimeError("Requires Windows and an interactive desktop session")
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError, AttributeError):
            pass
        from test_manager import ManagerTests
        from kks_missing_mod_resolver.desktop import ManagerApp

        ManagerTests.setUpClass()
        fixture_class_ready = True
        for name, verify in cases:
            case = Scenario(name, args.out)
            try:
                case.start(ManagerTests, ManagerApp)
                verify(case)
                if case.alive():
                    case.idle()
                    case.check("no_remaining_toplevel", not any(isinstance(widget, tk.Toplevel)
                                                               for widget in descendants(case.app)))
                case.check("no_network_requests", not any(guard.called for guard in case.network_guards)
                           and not case.fixture.server.hits)
                case.check("no_unexpected_dialogs_or_tk_errors", not case.errors)
            except (Exception, KeyboardInterrupt) as exc:
                case.failure = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()}
                if case.alive():
                    try:
                        case.shot("failure")
                    except Exception as capture_error:
                        case.failure["screenshot_error"] = str(capture_error)
            finally:
                case.cleanup()
                results.append(case.result())
            if case.cleanup_errors or (case.failure and case.failure["type"] == "KeyboardInterrupt"):
                break  # Do not start another Tk fixture while cleanup is uncertain.
    except (Exception, KeyboardInterrupt) as exc:
        failure = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()}
    finally:
        if fixture_class_ready:
            try:
                ManagerTests.tearDownClass()
            except Exception as exc:
                cleanup_errors.append(str(exc))
        after_hashes = source_hashes()
        changed = sorted(key for key in before_hashes.keys() | after_hashes.keys()
                         if before_hashes.get(key) != after_hashes.get(key))
        success = (failure is None and not cleanup_errors and not changed and len(results) == len(cases)
                   and all(result["status"] == "passed" for result in results))
        screenshots = [shot for result in results for shot in result["screenshots"]]
        report = {"status": "passed" if success else "failed", "passed": sum(result["passed"] for result in results),
                  "checks": [result["name"] + ":" + name for result in results for name in result["checks"]],
                  "scenarios": results, "scenario_count": len(results), "expected_scenarios": len(cases),
                  "not_run": [name for name, _ in cases if name not in {result["name"] for result in results}],
                  "failure": failure, "cleanup_errors": cleanup_errors,
                  "screenshots": screenshots, "screenshot_count": len(screenshots),
                  "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(),
                  "source_sha256": before_hashes, "source_sha256_after": after_hashes, "sources_changed": changed,
                  "environment": {"platform": platform.platform(), "python": sys.version, "tk": tk.TkVersion},
                  "method": "real Tk update and callbacks; temporary ManagerTests; controlled Event; own-window ImageGrab",
                  "limits": ["Checks cover five review findings, not the full Gemini spec or a feature count",
                             "History/download receipts are synthetic; plan/install uses the real backend in a temporary game",
                             "start_download uses a gated result stub; deferred close uses a controlled worker, not HTTP transfers",
                             "All native dialogs are patched; the inherited fixture owns an unused loopback server",
                             "Screenshots need human review; no real game, physical gestures, EXE or cross-PC acceptance"]}
        (args.out / "acceptance.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"status": report["status"], "passed": report["passed"], "scenarios": len(results),
                          "screenshots": len(screenshots), "failed_scenarios": [result["name"] for result in results
                          if result["status"] != "passed"], "sources_changed": changed, "out": str(args.out)}, ensure_ascii=False))
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
