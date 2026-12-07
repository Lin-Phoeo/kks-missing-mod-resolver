"""Desktop workflows for dependency repair, inventory and package health."""
import json
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .gui import App, report_kind
from .manager import DownloadReceiptError, Manager, under
from .actions import ReceiptError
from .theme import PALETTE, dark_window
from .transfer_progress import TransferProgress, size_text

OPERATIONS = {"install": "安装", "backup": "移到备份", "restore": "恢复", "delete_backup": "移入备份回收区",
              "download": "下载", "rollback": "撤销"}


class ManagerApp(App):
    def __init__(self, initial_cards=(), initial_mods="", initial_library="", report=None, state_dir=None):
        self.manager = Manager(state_dir)
        self.settings_value = self.manager.store.settings()
        self.views = []
        self.last_receipt = None
        self.last_plan = None
        self.action_buttons = {}
        self._done = None
        self.page_requests = {}
        self.stale_pages = set()
        self.inventory_stale = False
        self.job_origin = "dependencies"
        self._approved_close_draft = None
        settings = self.settings_value
        initial_mods = initial_mods or (str(Path(settings["game_root"]) / "mods") if settings["game_root"] else "")
        initial_library = initial_library or (settings["library_paths"][0] if settings["library_paths"] else "")
        health_report = report if report and report_kind(report) == "health" else None
        super().__init__(initial_cards, initial_mods, initial_library, None if health_report else report)
        self.game.set("KKS" if settings["game"] == "kks" else "KK")
        type_modes = {("character",): "角色卡", ("coordinate",): "服装卡", ("scene",): "场景卡"}
        selected_types = settings["scan_types"]
        self.mode = tk.StringVar(value="所选卡片" if self.cards else
                                 "全库" if len(selected_types) == 3 else type_modes.get(tuple(selected_types), "自定义类型"))
        self.force_scan = tk.BooleanVar(value=False)
        toolbar = self.scopebar
        ttk.Label(toolbar, text="检查范围", style="Sub.TLabel").pack(side="left")
        self.mode_box = ttk.Combobox(toolbar, textvariable=self.mode, values=["全库", "角色卡", "服装卡", "场景卡", "自定义类型", "所选卡片"], state="readonly", width=12)
        self.mode_box.pack(side="left", padx=8)
        scan_options = tk.Menu(toolbar, tearoff=False)
        scan_options.add_checkbutton(label="强制重读全部文件", variable=self.force_scan)
        scan_options.add_command(label="自定义类型设置…", command=self.settings_window)
        options_button = ttk.Menubutton(toolbar, text="扫描选项", menu=scan_options)
        options_button.pack(side="left")
        self.controls.append(options_button)
        for key, label, callback in (
                ("install", "安装所选", lambda: self.reference_action("install")),
                ("restore", "恢复所选", lambda: self.reference_action("restore")),
                ("download", "下载所选", self.reference_download)):
            button = self._button(self.selection_actions, label, callback)
            button.pack(side="left", padx=(0, 6))
            self.action_buttons[key] = button
        for key, label, callback in (
                ("inventory", "模组文件", self.inventory),
                ("health", "健康检查", self.health_window),
                ("catalog", "下载目录", self.catalog_window),
                ("downloads", "下载任务", self.download_queue),
                ("history", "操作历史", self.history_window)):
            button = ttk.Button(self.nav, text=label, command=callback, style="Nav.TButton")
            button.pack(fill="x", pady=2)
            self.action_buttons[key] = button
            self.nav_buttons[key] = button
        for key, label, callback in (("settings", "设置", self.settings_window), ("help", "使用帮助", self.help_window)):
            button = ttk.Button(self.nav_footer, text=label, command=callback, style="Nav.TButton")
            button.pack(fill="x")
            self.nav_buttons[key] = button
        menu = tk.Menu(self)
        self.config(menu=menu)
        for name, commands in (
            ("文件", [("打开历史报告…", self.open_report), ("打开记录文件夹", self.open_state)]),
            ("下载目录", [("更新在线目录", self.update_catalog), ("从原程序导入…", self.import_original_catalog),
                      ("导入离线 CSV…", self.import_catalog), ("导出目录 CSV…", self.export_catalog), ("浏览目录", self.catalog_window)]),
            ("设置", [("目录 / 缓存 / 线程…", self.settings_window), ("导入旧版 INI…", self.import_legacy_config), ("清空扫描缓存", self.clear_cache)]),
        ):
            child = tk.Menu(menu, tearoff=False)
            menu.add_cascade(label=name, menu=child)
            for label, command in commands:
                child.add_command(label=label, command=command)
        self.mode.trace_add("write", lambda *_: self._show_cards())
        self.game_box.bind("<<ComboboxSelected>>", self.switch_game)
        self._show_cards()
        if not report:
            self.status.set("就绪 · 选择游戏目录后开始检查；资料目录可留空。")
        if initial_mods and self.paths_open:
            self.toggle_paths()
        self.update_selection_actions()
        self.receipt_export_button = ttk.Button(self.details_window, text="另存操作回执…", command=self.export_receipt, style="Quiet.TButton")
        self.receipt_export_button.pack(side="bottom", before=self.details_tabs, anchor="e", pady=(0, 8))
        self.update_detail_actions()
        if health_report:
            self.health_window(health_report)

    def show_page(self, key):
        shown = super().show_page(key)
        if shown:
            if key in self.stale_pages:
                self._refresh_page(key)
        return shown

    def _page(self, key):
        if self.show_page(key):
            return None
        frame = ttk.Frame(self.content_host, padding=12)
        self.pages[key] = frame
        self.show_page(key)
        return frame

    def _refresh_page(self, key):
        frame = self.pages.get(key)
        if frame is not None and frame.winfo_exists() and hasattr(frame, "refresh"):
            self.stale_pages.discard(key)
            frame.refresh()

    def _invalidate_pages(self, *keys):
        self.stale_pages.update(keys)
        if self.active_page in keys:
            self._refresh_page(self.active_page)

    def _reset_pages(self):
        self.show_page("dependencies")
        self.close_details()
        self.detail_states.clear()
        for handle in self._debounce_handles.values():
            self.after_cancel(handle)
        self._debounce_handles.clear()
        self.page_requests.clear()
        for key, frame in list(self.pages.items()):
            if key not in ("dependencies", "details"):
                frame.destroy()
                del self.pages[key]
        self.stale_pages.clear()
        self.nav_buttons["settings"].configure(text="设置")
        self.last_health = None
        self.set_detail_text("已切换工作范围，请重新检查。", page="dependencies")
        for window in self.views:
            if window.winfo_exists():
                window.destroy()
        self.views = []

    def _read_page(self, key, work, finish, note):
        frame, token = self.pages[key], object()
        self.page_requests[key] = (frame, token)
        note.set("正在读取本地记录…")

        def worker():
            try:
                value, error = work(), None
            except Exception as exc:
                value, error = None, f"{type(exc).__name__}：{exc}"
            self.events.put(("page_read", (key, frame, token, finish, note, value, error)))
        threading.Thread(target=worker, daemon=True).start()

    def _finish_page_read(self, payload):
        key, frame, token, finish, note, value, error = payload
        if self.page_requests.get(key) != (frame, token):
            return
        del self.page_requests[key]
        if self.pages.get(key) is not frame or not frame.winfo_exists():
            return
        if error:
            note.set("读取失败，可刷新重试：" + error)
        else:
            finish(value)

    def set_busy(self, busy):
        super().set_busy(busy)
        if hasattr(self, "mode_box"):
            self.mode_box.configure(state="disabled" if busy else "readonly")
        self.update_selection_actions()
        for page in self.pages.values():
            if page.winfo_exists() and hasattr(page, "update_actions"):
                page.update_actions()

    def update_selection_actions(self):
        selected = self.selected_references() if hasattr(self, "tree") else []
        backup = Path(self.settings_value["game_root"]) / "mods_backup"
        available = [r for r in selected if r["status"] in ("local_available", "restore_available")]
        counts = {"install": len({m["path"] for r in available for m in r["candidates"] if not under(m["path"], backup)}),
                  "restore": len({m["path"] for r in available for m in r["candidates"] if under(m["path"], backup)}),
                  "download": len({m["url"] for r in selected for m in r.get("remote_candidates", [])})}
        allowed = {k: bool(v) for k, v in counts.items()}
        if selected:
            self.selection_text.set(f"已选 {len(self.tree.selection())} 组 → 本地 {counts['install']} 个 · 备份 {counts['restore']} 个 · 下载 {counts['download']} 个候选")
        for key, value in allowed.items():
            button = self.action_buttons.get(key)
            if button:
                button.configure(state="normal" if value and not self.busy and not self.inventory_stale else "disabled")

    def help_window(self):
        window = self._page("help")
        if window is None:
            return
        ttk.Label(window, text="使用帮助", style="Title.TLabel", padding=(12, 8)).pack(anchor="w")
        box = tk.Text(window, wrap="word", padx=22, pady=18)
        scroll = ttk.Scrollbar(window, command=box.yview)
        scroll.pack(side="right", fill="y")
        box.configure(yscrollcommand=scroll.set)
        box.pack(fill="both", expand=True, padx=12, pady=12)
        self._set_text(box, "开始使用\n\n"
                       "1. 选择游戏目录，或它里面的 mods 文件夹。资料目录用于查找已下载但尚未安装的模组，可以留空。\n\n"
                       "2. 选择全库、卡片类型或自己的卡片。开始检查后，点“可以补齐”集中处理能安装、恢复或下载的项目。\n\n"
                       "3. Ctrl / Shift 多选结果，选择底部操作。先检查源文件、目标位置和版本，再确认。\n\n"
                       "4. 健康检查不需要卡片，可独立找重复 GUID、坏包、未知游戏声明。深度检查还会读取包内全部内容并计算摘要，需要更长时间。\n\n"
                       "5. 文件备份和清理都有历史记录，可撤销。相同 GUID 不代表文件完全相同，不会自动选择新旧版本。\n\n"
                       "快捷键\nF5：开始检查    Ctrl+F：搜索    Ctrl+A：选中表格所有结果    Enter：详情\n\n"
                       "范围\n“已满足”是清单匹配结果；“未引用”仅针对本次卡片。未知格式、插件外部资源和游戏实测兼容性需另行核对。普通扫描离线运行，联网更新和下载由你主动发起。")

    def _show_cards(self):
        if hasattr(self, "mode") and self.mode.get() != "所选卡片":
            scope = self.mode.get()
            if scope == "自定义类型":
                scope = " + ".join({"character": "角色卡", "coordinate": "服装卡", "scene": "场景卡"}[key] for key in self.settings_value["scan_types"])
            self.card_text.set("按游戏目录扫描：" + scope)
        else:
            super()._show_cards()

    def choose_cards(self):
        super().choose_cards()
        if self.cards:
            self.mode.set("所选卡片")

    def choose_card_dir(self):
        super().choose_card_dir()
        if self.cards:
            self.mode.set("所选卡片")

    def switch_game(self, _=None):
        if self.busy:
            return
        game = "kks" if self.game.get().startswith("KKS") else "kk"
        old_game = self.settings_value["game"]
        if game == old_game:
            return
        if not self.confirm_settings_draft():
            self.game.set("KKS" if old_game == "kks" else "KK")
            return
        try:
            current = self.mods.get().strip()
            root = Path(current)
            if root.name.casefold() == "mods":
                root = root.parent
            first = self.library.get().strip()
            self.manager.store.save_settings({**self.settings_value,
                "game_root": str(root) if current else "",
                "library_paths": ([first] if first else []) + self.settings_value["library_paths"][1:]})
            self.settings_value = self.manager.store.switch_game(game)
            value = self.settings_value
            self.mods.set(str(Path(value["game_root"]) / "mods") if value["game_root"] else "")
            self.library.set(value["library_paths"][0] if value["library_paths"] else "")
            self.cards = []
            self.mode.set("全库")
            self.report = None
            self.render()
            self.status.set(f"已切换到 {game.upper()}，游戏目录和资料目录分别保存。")
            if not self.paths_open:
                self.toggle_paths()
            self.inventory_stale = False
            self._reset_pages()
        except (OSError, ValueError) as exc:
            self.game.set("KKS" if old_game == "kks" else "KK")
            messagebox.showerror("切换未完成", str(exc), parent=self)

    def sync_settings(self):
        value = dict(self.settings_value)
        path = Path(self.mods.get().strip())
        root = path.parent if path.name.casefold() == "mods" else path
        if not self.mods.get().strip() or not (root / "mods").is_dir():
            raise ValueError("请选择游戏目录或其 mods 文件夹")
        value["game_root"] = str(root.resolve())
        value["game"] = "kks" if self.game.get().startswith("KKS") else "kk"
        selection = {"全库": ["character", "coordinate", "scene"], "角色卡": ["character"],
                     "服装卡": ["coordinate"], "场景卡": ["scene"]}.get(self.mode.get())
        if selection:
            value["scan_types"] = selection
        first = self.library.get().strip()
        extra = value["library_paths"][1:]
        value["library_paths"] = list(dict.fromkeys(([first] if first else []) + extra))
        self.settings_value = self.manager.store.save_settings(value)
        self.mods.set(str(root / "mods"))

    def import_legacy_config(self):
        if self.busy:
            return
        if not self.confirm_settings_draft():
            return
        from .legacy_config import read_legacy_config
        path = filedialog.askopenfilename(title="选择原 MMManager 的 config.ini", filetypes=[("INI 配置", "*.ini")], parent=self)
        if not path:
            return
        try:
            value = read_legacy_config(path, self.settings_value)
            text = (f"游戏：{value['game'].upper()}\n目录：{value['game_root']}\n线程：{value['workers']}\n"
                    f"自动备份未引用：{'开启' if value['auto_backup_unused'] else '关闭'}\n\n导入这些设置？")
            if not messagebox.askyesno("导入设置预览", text, parent=self):
                return
            self.settings_value = self.manager.store.save_settings(value)
            self.game.set("KKS" if value["game"] == "kks" else "KK")
            self.mods.set(str(Path(value["game_root"]) / "mods"))
            self.library.set(value["library_paths"][0] if value["library_paths"] else "")
            self.mode.set("自定义类型")
            self.cards = []
            self.report = None
            self.render()
            self._reset_pages()
            self.status.set("旧版设置已导入，可开始检查。")
        except (OSError, ValueError) as exc:
            messagebox.showerror("导入失败", str(exc), parent=self)

    def run_job(self, work, done, text, *, transfer=False, origin=None):
        if self.busy:
            return
        self.cancel.clear()
        self._done = done
        self.job_origin = origin or getattr(self, "active_page", "dependencies")
        self.set_busy(True)
        self.mode_box.configure(state="disabled")
        self.status.set(text)

        def worker():
            meter = TransferProgress()

            def progress(label, count, total):
                if transfer and "正在下载：" in label:
                    self.events.put(("transfer", (meter.format(label, count, total), count, total)))
                else:
                    self.events.put(("progress", (label, count, total)))

            try:
                value = work(self.cancel, progress)
                self.events.put(("job_done", value))
            except (ReceiptError, DownloadReceiptError) as exc:
                self.events.put(("receipt_error", {"message": str(exc), "receipt": exc.receipt}))
            except Exception as exc:
                self.events.put(("job_error", f"{type(exc).__name__}：{exc}"))
        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        for _ in range(60):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "page_read":
                self._finish_page_read(value)
            elif kind in ("progress", "transfer"):
                text, done, total = value
                self.status.set(f"{text}  {done}/{total}" if total and kind == "progress" else text)
                self.show_progress(done, total)
            else:
                self.set_busy(False)
                self.mode_box.configure(state="readonly")
                callback, self._done = self._done, None
                if kind == "job_error":
                    self.status.set("操作未完成：" + value)
                    messagebox.showerror("操作未完成", value, parent=self)
                elif kind == "receipt_error":
                    self.close_requested = False
                    self.show_receipt(value["receipt"])
                    self.set_detail_text(self.receipt_text(value["receipt"]), title="回执保存异常", receipt=value["receipt"])
                    self.open_details()
                    self.status.set("文件操作已停止：部分文件可能已变动，磁盘回执可能滞后。请查看详情。")
                    messagebox.showerror("回执保存失败", value["message"] + "\n已保留最新状态并取消退出。请在详情中另存操作回执。", parent=self)
                elif callback:
                    callback(value)
        if self.close_requested and not self.busy:
            self.close_requested = False
            if self._settings_draft() == self._approved_close_draft or self.confirm_settings_draft():
                self.destroy()
                return
        self.schedule_poll(80)

    def start(self):
        if self.busy:
            return
        try:
            self.sync_settings()
            mode = self.mode.get()
            if mode == "所选卡片" and not self.cards:
                raise ValueError("请先选择卡片或卡片目录")
            cards = self.cards[:] if mode == "所选卡片" else None
            types = {"全库": ["character", "coordinate", "scene"], "角色卡": ["character"],
                     "服装卡": ["coordinate"], "场景卡": ["scene"], "自定义类型": self.settings_value["scan_types"]}.get(mode)
            force = self.force_scan.get()
            self.report = None
            self.render()
            self.run_job(lambda c, p: self.manager.inspect(cards, types, force, c, p), self.show_report, "正在检查…")
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法开始", str(exc), parent=self)

    def show_report(self, report):
        self.inventory_stale = bool(report.get("inventory_stale"))
        super().show_report(report)
        self._invalidate_pages("inventory", "history")
        if report.get("automatic_backup_skipped"):
            self.status.set(self.status.get() + "；自动备份已跳过，详情见报告。")
        if report.get("automatic_backup_receipt"):
            receipt = report["automatic_backup_receipt"]
            self.last_receipt = receipt
            label = {"completed": "完成", "cancelled": "已取消", "partial": "部分完成", "failed": "失败"}.get(receipt["overall"], receipt["overall"])
            self.status.set(self.status.get() + f" 自动备份：{label}。" + ("重新检查可刷新列表。" if report.get("inventory_stale") else "未移动文件。"))
            prior = self.detail_states.get("dependencies", {}).get("diagnostics", "")
            self.set_detail_text(prior + "\n自动备份回执\n" + self.receipt_text(receipt), page="dependencies", diagnostics=True, receipt=receipt)

    def export_receipt(self):
        receipt = self.current_detail_receipt()
        if not receipt:
            messagebox.showinfo("暂无操作记录", "执行安装、下载或备份后可在这里保存回执。", parent=self)
            return
        path = filedialog.asksaveasfilename(title="另存操作回执", defaultextension=".json", filetypes=[("JSON", "*.json")], parent=self)
        if path:
            try:
                with open(path, "x", encoding="utf-8") as stream:
                    json.dump(receipt, stream, ensure_ascii=False, indent=2)
                self.status.set("操作回执已另存：" + path)
            except OSError as exc:
                messagebox.showerror("回执未保存", str(exc), parent=self)

    def _window(self, title, size="950x570"):
        window = tk.Toplevel(self)
        window.title(title)
        window.geometry(size)
        window.transient(self)
        dark_window(window)
        self.views.append(window)
        return window

    def _table(self, parent, columns):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, padx=12, pady=10)
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", selectmode="extended", height=5)
        for key, label, width in columns:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=60)
        scroll = ttk.Scrollbar(frame, command=tree.yview)
        scroll.pack(side="right", fill="y")
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        horizontal.pack(side="bottom", fill="x")
        tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        tree.pack(fill="both", expand=True)
        return tree

    def _pick(self, title, candidates, callback, download=False):
        if not candidates:
            messagebox.showinfo("没有可操作项", "请先选中对应结果；多选可使用 Ctrl 或 Shift。", parent=self)
            return
        origin = self.active_page
        window = self._window(title)
        tree = self._table(window, [("name", "模组 / 文件", 260), ("guid", "GUID", 200), ("source", "来源", 440)])
        for i, row in enumerate(candidates):
            tree.insert("", "end", iid=str(i), values=(row.get("name") or Path(row.get("path", "")).name,
                         row.get("guid", ""), row.get("url") or row.get("path")))
        if len(candidates) == 1:
            tree.selection_set("0")
        allow = tk.BooleanVar(value=False)
        if download:
            ttk.Checkbutton(window, text="允许未声明游戏的旧包（仍校验 GUID 和摘要；需游戏内验证）", variable=allow).pack(anchor="w", padx=12)
        ttk.Label(window, text="同一 GUID 若有多个版本，请选择需要的文件。", style="Sub.TLabel").pack(anchor="w", padx=12)

        def submit():
            chosen = [candidates[int(i)] for i in tree.selection()]
            if chosen:
                option = allow.get()
                window.destroy()
                callback(chosen, option, origin=origin) if download else callback(chosen, origin=origin)
        apply_button = ttk.Button(window, text="下载到 mods/KKSResolver" if download else "生成操作预览", command=submit)
        apply_button.pack(anchor="e", padx=12, pady=12)
        self.candidate_apply = apply_button
        self.candidate_window, self.candidate_tree, self.candidate_submit = window, tree, submit

    def selected_references(self):
        return [row for i in self.tree.selection() for row in self.rows.get(i, [])]

    def reference_action(self, operation):
        if self.busy:
            return
        if self.inventory_stale:
            self.status.set("文件已有变动，请重新检查后再操作这份依赖快照。")
            return
        try:
            self.sync_settings()
        except (OSError, ValueError) as exc:
            messagebox.showerror("路径无效", str(exc), parent=self)
            return
        backup = Path(self.settings_value["game_root"]) / "mods_backup"
        candidates = {}
        for row in self.selected_references():
            if row["status"] not in ("local_available", "restore_available"):
                continue
            for item in row["candidates"]:
                if (operation == "restore") == under(item["path"], backup):
                    candidates[item["path"]] = item
        self._pick(OPERATIONS[operation] + "候选", list(candidates.values()),
                   lambda rows, origin: self.prepare_action(operation, [r["path"] for r in rows], origin=origin))

    def reference_download(self):
        if self.busy or self.inventory_stale:
            return
        entries = {r["url"]: r for row in self.selected_references() for r in row.get("remote_candidates", [])}
        self._pick("选择要下载的模组", list(entries.values()), self.start_download, download=True)

    def start_download(self, entries, allow_unknown=False, *, origin=None):
        if self.busy:
            return
        try:
            self.sync_settings()
        except (OSError, ValueError) as exc:
            messagebox.showerror("路径无效", str(exc), parent=self)
            return
        if len({e["guid"] for e in entries}) != len(entries):
            messagebox.showinfo("同一模组选择了多个版本", "每次请为同一 GUID 选择一个版本，避免重复安装。", parent=self)
            return
        self.run_job(lambda c, p: self.manager.download(entries, c, p, allow_unknown_game=allow_unknown),
                     self.show_receipt, "正在下载并校验…", transfer=True, origin=origin)

    def prepare_action(self, operation, paths, *, origin=None):
        if not paths or self.busy:
            return
        origin = origin or self.active_page
        self.run_job(lambda c, p: self.manager.plan(operation, paths, cancel=c, progress=p),
                     lambda plan: self.show_plan(plan, origin=origin), "正在核对文件并生成预览…", origin=origin)

    def show_plan(self, plan, *, origin=None):
        origin = origin or self.active_page
        self.last_plan = plan
        if self.close_requested or plan.get("cancelled"):
            self.status.set("操作计划已取消，未执行文件改动。")
            return
        window = self._window(OPERATIONS[plan["operation"]] + "预览")
        ttk.Label(window, text=f"将处理 {len(plan['tasks'])} 个文件；排除 {len(plan['issues'])} 项。", padding=12).pack(anchor="w")
        tree = self._table(window, [("source", "源文件", 420), ("target", "目标文件", 420)])
        for i, task in enumerate(plan["tasks"]):
            tree.insert("", "end", iid=str(i), values=(task["source"], task["target"]))
        notes = [x["message"] for x in plan["issues"]] + plan.get("warnings", [])
        if plan["operation"] == "backup":
            notes.insert(0, "移到备份后游戏将不再加载这些文件。未引用只针对本次扫描范围。")
        if notes:
            box = tk.Text(window, height=5, wrap="word", font=("Microsoft YaHei UI", 9))
            box.pack(fill="x", padx=12)
            self._set_text(box, "\n".join(notes))

        def apply():
            if self.busy:
                return
            window.destroy()
            self.run_job(lambda c, p: self.manager.execute(plan["operation"], [], c, p, plan=plan), self.show_receipt, "正在执行…", origin=origin)
        button = ttk.Button(window, text="确认" + OPERATIONS[plan["operation"]], command=apply,
                            state="normal" if plan["tasks"] else "disabled")
        button.pack(anchor="e", padx=12, pady=12)
        self.plan_window, self.plan_apply = window, button

    def show_receipt(self, receipt):
        self.last_receipt = receipt
        states = {"completed": "完成", "failed": "失败", "pending": "未执行", "running": "处理中",
                  "cancelled": "已取消", "skipped": "跳过", "downloaded": "已下载", "exists": "已存在",
                  "partial": "部分完成", "receipt_error": "回执保存失败"}
        counts = [(k, v) for k, v in receipt.get("summary", {}).items() if v] or list(receipt.get("summary", {}).items())
        summary = "，".join(f"{states.get(k, k)} {v}" for k, v in counts)
        self.status.set(f"{OPERATIONS.get(receipt.get('operation'), '操作')}：{states.get(receipt.get('overall'), receipt.get('overall'))}。{summary}。重新扫描可刷新安装状态。")
        self.set_detail_text(self.receipt_text(receipt), page=self.job_origin, title="操作回执", receipt=receipt)
        self.inventory_stale = True
        self.update_selection_actions()
        self._invalidate_pages("inventory", "history", "downloads")
        for window in self.views:
            if window.winfo_exists():
                window.destroy()
        self.views = []

    @staticmethod
    def receipt_text(receipt):
        lines = ["操作记录：" + receipt.get("receipt_path", ""), ""]
        lines.extend(receipt.get("runtime_warnings", []))
        if receipt.get("journal_error"):
            lines.extend(["磁盘回执可能滞后：" + str(receipt["journal_error"]), "以下为停止时的实际内存状态。"])
        for item in receipt.get("tasks", receipt.get("results", [])):
            state = str(item.get("state") or item.get("status"))
            state = {"downloaded": "已下载", "completed": "完成", "failed": "失败", "cancelled": "已取消", "pending": "未执行", "running": "处理中 / 状态待确认", "exists": "已存在", "skipped": "跳过"}.get(state, state)
            lines.extend([str(item.get("source") or item.get("path") or item.get("entry", {}).get("name", "")),
                          state, str(item.get("error") or item.get("reason") or "")])
            if item.get("receipt_path"):
                lines.append("逐包回执：" + item["receipt_path"])
            if item.get("resumed_bytes"):
                lines.append("已验证并接续的已有数据：" + size_text(item["resumed_bytes"]))
            if receipt.get("overall") == "receipt_error" and receipt.get("operation") != "download":
                flags = (("restored_source", "原位置已恢复"), ("target_removed", "目标副本已移除")) if receipt.get("operation") == "rollback" else (("target_created", "目标已生成"), ("source_removed", "源文件已移除"))
                lines.append("；".join(label + "：" + ("是" if item.get(key) else "否") for key, label in flags))
        lines.extend(i.get("message", str(i)) for i in receipt.get("issues", []))
        return "\n".join(lines)

    def inventory(self):
        window = self._page("inventory")
        if window is None:
            return
        header = ttk.Frame(window, padding=(12, 8))
        header.pack(fill="x")
        ttk.Label(header, text="模组文件", style="Title.TLabel").pack(side="left")
        note = tk.StringVar()
        ttk.Label(window, textvariable=note, style="Sub.TLabel", padding=(12, 6)).pack(anchor="w")
        kind = tk.StringVar(value="已安装")
        query = tk.StringVar()
        top = ttk.Frame(window, padding=12)
        top.pack(fill="x")
        tabs = ttk.Frame(window)
        tabs.pack(fill="x", before=top, padx=12, pady=(4, 0))
        for title in ("已安装", "本次未引用", "备份", "备份中未引用", "资料"):
            ttk.Radiobutton(tabs, text=title, value=title, variable=kind, style="Segment.TRadiobutton").pack(side="left", padx=(0, 4))
        ttk.Label(top, text="搜索", style="Sub.TLabel").pack(side="left")
        window.search_entry = ttk.Entry(top, textvariable=query)
        window.search_entry.pack(side="left", fill="x", expand=True, padx=12)
        tree = self._table(window, [("name", "名称", 230), ("guid", "GUID", 190), ("version", "版本", 90), ("path", "位置", 460)])
        rows = {}
        def render(*_):
            rows.clear()
            tree.delete(*tree.get_children())
            report = self.report or {}
            backup = Path(report.get("scan_scope", {}).get("game_root", self.settings_value["game_root"])) / "mods_backup"
            note.set("请先在依赖检查中完成扫描。" if not report else
                     "文件已有变动；这是上次扫描的快照，请重新检查后再操作。" if self.inventory_stale else
                     "本次扫描结果；未引用不代表所有卡片和插件都不需要它。")
            if kind.get() == "已安装":
                items = report.get("installed_manifests", [])
            elif kind.get() == "本次未引用":
                items = report.get("unreferenced", [])
            elif kind.get() == "备份中未引用":
                items = report.get("unreferenced_backups", [])
            else:
                items = [m for m in report.get("local_manifests", []) if (kind.get() == "备份") == under(m["path"], backup)]
            for m in items:
                if query.get().casefold() not in (m.get("name", "") + m.get("guid", "") + m["path"]).casefold():
                    continue
                key = str(len(rows))
                rows[key] = m
                tree.insert("", "end", iid=key, values=(m.get("name") or Path(m["path"]).name, m.get("guid"), m.get("version"), m["path"]))
            update_actions()
        kind.trace_add("write", render)
        query.trace_add("write", lambda *_: self.debounce("inventory", render))
        buttons = ttk.Frame(window, padding=12)
        buttons.pack(fill="x")
        def act(operation):
            if self.inventory_stale:
                self.status.set("文件已有变动，请重新检查后再操作模组文件。")
                return
            self.prepare_action(operation, [rows[i]["path"] for i in tree.selection() if i in rows])
        operations = {"已安装": "backup", "本次未引用": "backup", "备份": "restore", "备份中未引用": "delete_backup", "资料": "install"}
        primary = self._button(header, "备份所选", lambda: act(operations[kind.get()]), style="Accent.TButton")
        primary.pack(side="right")
        recycle = self._button(buttons, "移入备份回收区", lambda: act("delete_backup"))
        recycle.pack(side="left")
        def update_actions(_=None):
            allowed = bool(tree.selection()) and not self.busy and not self.inventory_stale
            primary.configure(text=OPERATIONS[operations[kind.get()]] + "所选", state="normal" if allowed else "disabled")
            recycle.configure(state="normal" if allowed and kind.get() in ("备份", "备份中未引用") else "disabled")
        tree.bind("<<TreeviewSelect>>", update_actions)
        window.update_actions = update_actions
        ttk.Button(buttons, text="返回依赖检查", command=lambda: self.show_page("dependencies")).pack(side="right")
        def details(_=None):
            chosen = [rows[i] for i in tree.selection() if i in rows]
            if chosen:
                lines = [f"{m.get('name') or Path(m['path']).name}\nGUID：{m.get('guid') or '未提供'}\n版本：{m.get('version') or '未声明'}\n{m['path']}" for m in chosen]
                self.set_detail_text("\n\n".join(lines), title="模组文件详情")
                self.open_details()
        tree.bind("<Double-1>", details)
        tree.bind("<Return>", details)
        window.refresh = render
        self.inventory_tree, self.inventory_kind, self.inventory_render = tree, kind, render
        render()

    def update_catalog(self):
        if self.busy:
            return
        self.run_job(lambda c, p: self.manager.catalog(cancel=c, progress=p), self.show_catalog_result, "正在更新下载目录…")

    def import_catalog(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(title="导入下载目录 CSV", filetypes=[("目录 CSV", "*.csv")], parent=self)
        if path:
            self.run_job(lambda c, p: self.manager.catalog(import_path=path, cancel=c, progress=p), self.show_catalog_result, "正在读取目录…")

    def import_original_catalog(self):
        if self.busy:
            return
        from .catalog import CatalogClient
        path = filedialog.askopenfilename(title="从原 MMManager 读取内置目录（不运行程序）",
            filetypes=[("MMManager 程序", "*.exe")], parent=self)
        if path:
            client = CatalogClient(self.manager.store.root / "catalog")
            game = self.settings_value["game"]
            self.run_job(lambda c, p: client.import_original(path, game=game, cancel=c, progress=p),
                self.show_catalog_result, "正在提取原程序的离线目录…")

    def export_catalog(self):
        if self.busy:
            return
        from .catalog import CatalogClient
        path = filedialog.asksaveasfilename(title="导出七列目录 CSV", defaultextension=".csv",
            filetypes=[("目录 CSV", "*.csv")], parent=self)
        if path:
            client = CatalogClient(self.manager.store.root / "catalog")
            game = self.settings_value["game"]

            def done(value):
                self.status.set(f"已导出 {value.get('count', 0):,} 项目录：{value.get('path', path)}")

            self.run_job(lambda c, p: client.export_file(path, game=game), done, "正在导出下载目录…")

    def show_catalog_result(self, value):
        self.status.set(("目录操作已取消。" if self.cancel.is_set() else "") + f"下载目录：{len(value['entries'])} 项" + ("（使用旧缓存或尚无缓存）" if value.get("stale") else "") + "。重新检查可匹配缺失项。")
        self.set_detail_text("来源：" + value.get("source", "") + "\n" + "\n".join(value.get("issues", [])), page="catalog", title="目录来源")
        self._invalidate_pages("catalog")

    def catalog_window(self):
        window = self._page("catalog")
        if window is None:
            return
        from .catalog import CatalogClient
        catalog, search_rows = {"entries": []}, []
        self.catalog_view = window
        query = tk.StringVar()
        author = tk.StringVar(value="全部作者线索")
        category = tk.StringVar(value="全部分类")
        actions = ttk.Frame(window, padding=(12, 8))
        actions.pack(fill="x")
        ttk.Label(actions, text="下载目录", style="Title.TLabel").pack(side="left")
        download = self._button(actions, "下载所选", lambda: self._pick("下载预览",
            [rows[i] for i in tree.selection() if i in rows], self.start_download, download=True), style="Accent.TButton")
        download.pack(side="right")
        source_menu = tk.Menu(actions, tearoff=False)
        for label, callback in (("导入离线 CSV…", self.import_catalog), ("从原程序读取目录…", self.import_original_catalog),
                                ("导出目录 CSV…", self.export_catalog), ("主动更新在线目录", self.update_catalog)):
            source_menu.add_command(label=label, command=callback)
        source_button = ttk.Menubutton(actions, text="目录源", menu=source_menu)
        source_button.pack(side="right", padx=8)
        self.controls.append(source_button)
        if self.busy:
            source_button.configure(state="disabled")
        self.catalog_source_menu = source_menu
        summary = tk.StringVar(value="正在读取本地目录…")
        ttk.Label(window, textvariable=summary, style="Sub.TLabel", padding=(18, 0)).pack(anchor="w")
        toolbar = ttk.Frame(window, padding=(12, 10))
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="搜索").pack(side="left", padx=(0, 8))
        entry = ttk.Entry(toolbar, textvariable=query, width=10)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        window.search_entry = entry
        author_box = ttk.Combobox(toolbar, textvariable=author, values=["全部作者线索"], width=12, state="readonly")
        author_box.pack(side="left", padx=(0, 6))
        category_box = ttk.Combobox(toolbar, textvariable=category, values=["全部分类"], width=8, state="readonly")
        category_box.pack(side="left")
        tree = self._table(window, [("name", "模组名称", 330), ("author", "作者线索", 130),
             ("category", "分类", 150), ("guid", "GUID", 260), ("size", "标注大小", 85)])
        rows, matches, page = {}, [], [0]
        page_text = tk.StringVar()
        page_size = 250

        def draw():
            rows.clear()
            tree.delete(*tree.get_children())
            total_pages = max(1, (len(matches) + page_size - 1) // page_size)
            page[0] = max(0, min(page[0], total_pages - 1))
            for item in matches[page[0] * page_size:(page[0] + 1) * page_size]:
                key = str(len(rows))
                rows[key] = item
                tree.insert("", "end", iid=key, values=(item["name"], item.get("author") or "—",
                    item.get("category") or "—", item["guid"], item.get("size_text", "")))
            page_text.set(f"{len(matches):,} 项 · {page[0] + 1} / {total_pages} 页")
            previous.configure(state="normal" if page[0] else "disabled")
            following.configure(state="normal" if page[0] + 1 < total_pages else "disabled")

        def render(*_, reset=True):
            if reset:
                page[0] = 0
            matches.clear()
            needle = query.get().strip().casefold()
            for item, search_text in search_rows:
                if author.get() != "全部作者线索" and item.get("author") != author.get():
                    continue
                if category.get() != "全部分类" and item.get("category") != category.get():
                    continue
                if needle in search_text:
                    matches.append(item)
            draw()

        def turn(delta):
            page[0] += delta
            draw()

        def source():
            self.set_detail_text("目录来源：" + str(catalog.get("source", "")) +
                "\n获取时间：" + str(catalog.get("fetched_at", "")) +
                "\n\n作者线索由目录或文件名提取，用于查找，不作为作者身份认证。\n" +
                "\n".join(catalog.get("issues", [])) + "\n\n来源记录\n" +
                json.dumps({k: v for k, v in catalog.items() if k not in ("entries", "issues")}, ensure_ascii=False, indent=2), title="目录来源")
            self.open_details()

        def details(_=None):
            chosen = [rows[i] for i in tree.selection() if i in rows]
            if not chosen:
                return
            guids = {i["guid"] for i in chosen}
            candidates = [item for item in catalog["entries"] if item["guid"] in guids]
            lines = [f"已选 {len(chosen)} 项；同 GUID 候选共 {len(candidates)} 项，未合并版本。"]
            for item in candidates:
                lines.append(f"\n{item['name']}\nGUID：{item['guid']}\n作者线索：{item.get('author') or '未提供'}\n分类：{item.get('category') or '未提供'}\n标注大小：{item.get('size_text') or '未提供'}\n{item['url']}")
            self.set_detail_text("\n".join(lines), title="候选包对比")
            self.open_details()

        def update_actions(_=None):
            download.configure(state="normal" if tree.selection() and not self.busy and "catalog" not in self.page_requests else "disabled")
        tree.bind("<<TreeviewSelect>>", update_actions)
        tree.bind("<Double-1>", details)
        tree.bind("<Return>", details)
        window.update_actions = update_actions
        self.catalog_details = details
        self.catalog_download = download

        bar = ttk.Frame(window, padding=(12, 8))
        bar.pack(fill="x")
        previous = ttk.Button(bar, text="上一页", command=lambda: turn(-1), style="Toolbar.TButton")
        previous.pack(side="left")
        ttk.Label(bar, textvariable=page_text, style="Sub.TLabel").pack(side="left", padx=8)
        following = ttk.Button(bar, text="下一页", command=lambda: turn(1), style="Toolbar.TButton")
        following.pack(side="left")
        ttk.Button(bar, text="候选详情", command=details, style="Quiet.TButton").pack(side="right")
        ttk.Button(bar, text="来源详情", command=source, style="Quiet.TButton").pack(side="right", padx=(0, 4))

        def finish(value):
            data, indexed, authors, categories = value
            catalog.clear()
            catalog.update(data)
            search_rows[:] = indexed
            author_box.configure(values=["全部作者线索", *authors])
            category_box.configure(values=["全部分类", *categories])
            if author.get() != "全部作者线索" and author.get() not in authors:
                author.set("全部作者线索")
            if category.get() != "全部分类" and category.get() not in categories:
                category.set("全部分类")
            summary.set(f"{self.settings_value['game'].upper()}  ·  {len(data['entries']):,} 项  ·  本地目录缓存" if data["entries"] else
                        "尚无下载目录 · 从原程序或 CSV 导入，也可更新在线目录。")
            if data.get("issues"):
                summary.set(summary.get() + f"  ·  {len(data['issues'])} 项提示见来源详情")
            render(reset=False)

        def load():
            client, game = CatalogClient(self.manager.store.root / "catalog"), self.settings_value["game"]
            def work():
                data = client.cached(game=game)
                indexed = [(item, " ".join(str(item.get(k, "")) for k in ("name", "guid", "author", "category", "url")).casefold()) for item in data["entries"]]
                authors = sorted({i["author"] for i in data["entries"] if i.get("author")}, key=str.casefold)
                categories = sorted({i["category"] for i in data["entries"] if i.get("category")}, key=str.casefold)
                return data, indexed, authors, categories
            self._read_page("catalog", work, finish, summary)
        ttk.Button(actions, text="重读缓存", command=load, style="Quiet.TButton").pack(side="right")
        query.trace_add("write", lambda *_: self.debounce("catalog", render))
        for variable in (author, category):
            variable.trace_add("write", render)
        render()
        self.catalog_tree, self.catalog_query = tree, query
        self.catalog_author, self.catalog_category = author, category
        self.catalog_next, self.catalog_previous = following, previous
        self.catalog_page_text, self.catalog_render = page_text, render
        window.refresh = load
        load()
        update_actions()

    def history_window(self):
        window = self._page("history")
        if window is None:
            return
        header = ttk.Frame(window, padding=(12, 8))
        header.pack(fill="x")
        ttk.Label(header, text="操作历史", style="Title.TLabel").pack(side="left")
        note = tk.StringVar()
        ttk.Label(window, textvariable=note, style="Sub.TLabel", padding=(12, 6)).pack(anchor="w")
        tree = self._table(window, [("time", "时间（UTC）", 190), ("kind", "类型", 150), ("status", "结果", 140), ("path", "记录文件", 360)])
        rows = {}

        def read():
            paths = (self.manager.store.history() + list((self.manager.store.root / "actions").glob("*.json"))
                     + list((self.manager.store.root / "health").glob("*.json")))
            values = []
            for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(value, dict):
                        values.append((path, value))
                except (OSError, ValueError):
                    continue
            return values

        def finish(values):
            chosen = {rows[i][0] for i in tree.selection() if i in rows}
            tree.delete(*tree.get_children())
            rows.clear()
            for path, value in values:
                key = str(len(rows))
                rows[key] = (path, value)
                label = "健康检查" if value.get("kind") == "health" else OPERATIONS.get(value.get("operation"), "扫描")
                tree.insert("", "end", iid=key, values=(value.get("created_at", ""), label, {"completed": "完成", "cancelled": "已取消", "partial": "部分完成", "running": "中断 / 未完成", "failed": "失败", "receipt_error": "回执异常"}.get(value.get("overall"), "已保存"), path.name))
                if path in chosen:
                    tree.selection_add(key)
            note.set(f"{len(rows)} 条本地记录" if rows else "还没有操作记录，完成检查或文件操作后会保存在这里。")

        def load():
            self._read_page("history", read, finish, note)

        def selected():
            return rows.get(tree.selection()[0]) if tree.selection() else None

        def show():
            row = selected()
            if row:
                if "cards" in row[1]:
                    self.show_report(row[1])
                    self.show_page("dependencies")
                elif row[1].get("kind") == "health":
                    self.health_window(row[1])
                else:
                    self.last_receipt = row[1]
                    self.set_detail_text(self.receipt_text(row[1]), title="历史操作详情", receipt=row[1])
                    self.open_details()

        def undo():
            if self.busy:
                return
            row = selected()
            if not row:
                return
            path, receipt = row
            if receipt.get("operation") not in ("install", "backup", "restore", "delete_backup"):
                messagebox.showinfo("不可撤销此类记录", "选择安装、备份、恢复或备份清理记录。下载文件可在模组管理中移到备份。", parent=window)
                return
            if messagebox.askyesno("撤销文件操作", f"撤销 {OPERATIONS[receipt['operation']]}，共 {len(receipt['tasks'])} 项。\n已改动的文件将保留并报告冲突。", parent=window):
                self.run_job(lambda c, p: self.manager.undo(path, c, p), self.show_receipt, "正在撤销…")
        buttons = ttk.Frame(window, padding=12)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="查看记录", command=show).pack(side="left")
        undo_button = self._button(header, "撤销所选操作", undo, style="Accent.TButton")
        undo_button.pack(side="right")
        ttk.Button(buttons, text="刷新", command=load).pack(side="left", padx=8)
        ttk.Button(buttons, text="打开日志文件夹", command=self.open_state).pack(side="right")
        def update_actions(_=None):
            row = selected()
            allowed = row and row[1].get("operation") in ("install", "backup", "restore", "delete_backup")
            undo_button.configure(state="normal" if allowed and not self.busy else "disabled")
        window.update_actions = update_actions
        tree.bind("<<TreeviewSelect>>", update_actions)
        tree.bind("<Double-1>", lambda _: show())
        tree.bind("<Return>", lambda _: show())
        update_actions()
        self.history_tree, self.history_undo, self.history_show = tree, undo, show
        window.refresh = load
        load()

    def download_queue(self):
        window = self._page("downloads")
        if window is None:
            return
        header = ttk.Frame(window, padding=(18, 16))
        header.pack(fill="x")
        title_row = ttk.Frame(header)
        title_row.pack(fill="x")
        ttk.Label(title_row, text="下载任务", style="Title.TLabel").pack(side="left")
        note = tk.StringVar()
        ttk.Label(header, textvariable=note, style="Sub.TLabel").pack(anchor="w", pady=(5, 0))
        tree = self._table(window, [("time", "开始时间（UTC）", 185), ("game", "游戏", 55),
            ("status", "状态", 105), ("done", "已完成 / 总数", 120), ("root", "目标安装目录", 330)])
        rows = {}
        labels = {"completed": "已完成", "cancelled": "已暂停", "partial": "部分失败", "failed": "失败",
                  "running": "进行中 / 待继续", "receipt_error": "回执待核对"}

        def read():
            paths = list((self.manager.store.root / "actions").glob("*.json"))
            jobs = []
            for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if value.get("operation") != "download" or not isinstance(value.get("results"), list):
                        continue
                    jobs.append((path, value))
                except (OSError, ValueError, TypeError):
                    continue
            continued = {str(Path(value["resumed_from"]).resolve()) for _, value in jobs
                         if isinstance(value.get("resumed_from"), str) and value["resumed_from"]}
            return [(path, value) for path, value in jobs if str(path.resolve()) not in continued]

        def finish(jobs):
            chosen = {rows[i][0] for i in tree.selection() if i in rows}
            tree.delete(*tree.get_children())
            rows.clear()
            for path, value in jobs:
                try:
                    done = sum(r.get("status") in ("downloaded", "exists") for r in value["results"])
                    key = str(len(rows))
                    rows[key] = (path, value)
                    tree.insert("", "end", iid=key, values=(value.get("created_at", "")[:19].replace("T", " "),
                        value.get("game", "未记录").upper(), labels.get(value.get("overall"), "待核对"),
                        f"{done} / {len(value['results'])}", value.get("game_root", "旧版任务未记录目标")))
                    if path in chosen:
                        tree.selection_add(key)
                except (ValueError, TypeError, AttributeError):
                    continue
            note.set(f"{len(rows)} 个任务 · 继续时跳过完成项，并重新核验暂存内容。" if rows else
                     "还没有下载任务。先在依赖检查或下载目录选择需要的模组。")

        def render():
            self._read_page("downloads", read, finish, note)

        def selected():
            return rows.get(tree.selection()[0]) if tree.selection() else None

        def show():
            row = selected()
            if row:
                self.last_receipt = row[1]
                self.set_detail_text(self.receipt_text(row[1]), title="下载任务详情", receipt=row[1])
                self.open_details()

        def resume():
            row = selected()
            if not row or self.busy:
                return
            try:
                self.sync_settings()
                entries, _ = self.manager.pending_download(row[0])
                if not entries:
                    messagebox.showinfo("已完成", "这个任务的所有文件均已完成。", parent=window)
                    return
                if not messagebox.askyesno("继续下载", f"继续 {len(entries)} 项未完成下载，已完成项跳过。\n目标：{row[1]['game_root']}", parent=window):
                    return
                self.run_job(lambda c, p: self.manager.resume_download(row[0], c, p), self.show_receipt, "正在继续下载…", transfer=True)
            except (OSError, ValueError, TypeError) as exc:
                messagebox.showerror("无法继续任务", str(exc), parent=window)

        bar = ttk.Frame(window, padding=14)
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新", command=render).pack(side="left")
        ttk.Button(bar, text="查看明细", command=show).pack(side="left", padx=8)
        resume_button = self._button(title_row, "继续所选任务", resume, style="Accent.TButton")
        resume_button.pack(side="right")
        ttk.Button(bar, text="前往下载目录", command=self.catalog_window, style="Quiet.TButton").pack(side="right")
        def update_actions(_=None):
            row = selected()
            pending = row and any(r.get("status") not in ("downloaded", "exists") for r in row[1]["results"])
            resume_button.configure(state="normal" if pending and not self.busy else "disabled")
        window.update_actions = update_actions
        tree.bind("<<TreeviewSelect>>", update_actions)
        tree.bind("<Double-1>", lambda _: show())
        tree.bind("<Return>", lambda _: show())
        update_actions()
        render()
        window.refresh = render
        self.download_tree, self.download_resume, self.download_render = tree, resume, render

    def _settings_draft(self):
        page = self.pages.get("settings")
        if page is not None and page.winfo_exists() and page.is_dirty():
            return page.draft()
        return None

    def confirm_settings_draft(self):
        page = self.pages.get("settings")
        if page is None or not page.winfo_exists() or not hasattr(page, "is_dirty") or not page.is_dirty():
            return True
        if self.busy:
            return messagebox.askyesno("未保存设置", "设置草稿尚未保存。放弃草稿并等待当前任务安全停止后退出？", parent=self)
        choice = messagebox.askyesnocancel("未保存设置", "保存设置草稿吗？\n是：保存后继续；否：放弃；取消：留在当前状态。", parent=self)
        if choice is None:
            return False
        if choice and not page.save_draft():
            self.show_page("settings")
            return False
        return True

    def close(self):
        if self.confirm_settings_draft():
            self._approved_close_draft = self._settings_draft()
            super().close()

    def settings_window(self):
        window = self._page("settings")
        if window is None:
            return
        header = ttk.Frame(window, padding=(12, 8))
        header.pack(fill="x")
        ttk.Label(header, text="设置", style="Title.TLabel").pack(side="left")
        dirty_label = tk.StringVar(value="")
        ttk.Label(header, textvariable=dirty_label, style="Dirty.TLabel").pack(side="left", padx=12)
        error = tk.StringVar(value="")
        error_label = ttk.Label(window, textvariable=error, foreground=PALETTE["bad"], wraplength=560)
        error_label.pack(fill="x", padx=12)
        window.bind("<Configure>", lambda e: error_label.configure(wraplength=max(320, e.width - 36)))
        frame = ttk.Frame(window, padding=(12, 6))
        frame.pack(fill="both", expand=True)
        value = self.settings_value
        workers = tk.StringVar(value=str(value["workers"]))
        flags = {k: tk.BooleanVar(value=value[k]) for k in ("cache_enabled", "use_catalog", "auto_backup_unused")}
        type_flags = {key: tk.BooleanVar(value=key in value["scan_types"]) for key in ("character", "coordinate", "scene")}
        ttk.Label(frame, text="扫描范围", style="Section.TLabel").pack(anchor="w", pady=(2, 6))
        types = ttk.Frame(frame)
        types.pack(fill="x", pady=(0, 8))
        for key, label in (("character", "角色卡"), ("coordinate", "服装卡"), ("scene", "场景卡")):
            ttk.Checkbutton(types, text=label, variable=type_flags[key]).pack(side="left")
        ttk.Label(frame, text="资料目录", style="Section.TLabel").pack(anchor="w", pady=(6, 2))
        ttk.Label(frame, text="每行一个目录；扫描时一起检索。", style="Caption.TLabel").pack(anchor="w")
        paths = tk.Text(frame, height=4, width=50, font=("Microsoft YaHei UI", 10))
        paths.pack(fill="x", pady=(4, 6))
        paths.insert("1.0", "\n".join(value["library_paths"]))
        line = ttk.Frame(frame)
        line.pack(fill="x", pady=6)
        ttk.Label(line, text="扫描线程（1–32）").pack(side="left")
        ttk.Spinbox(line, from_=1, to=32, textvariable=workers, width=5).pack(side="left", padx=12)
        for key, label in [("cache_enabled", "使用扫描缓存"), ("use_catalog", "检查时使用本地下载目录"),
                           ("auto_backup_unused", "完整全库扫描后自动备份未引用模组（默认关闭）")]:
            ttk.Checkbutton(frame, text=label, variable=flags[key]).pack(anchor="w", pady=3)
        shortcuts = ttk.Frame(frame)
        shortcuts.pack(fill="x", pady=(12, 0))
        self._button(shortcuts, "导入旧版 INI…", self.import_legacy_config).pack(side="left")
        ttk.Button(shortcuts, text="打开记录文件夹", command=self.open_state, style="Quiet.TButton").pack(side="left", padx=8)
        ttk.Button(shortcuts, text="使用帮助", command=self.help_window, style="Quiet.TButton").pack(side="left")

        def draft():
            return {"workers": workers.get(), "library_paths": paths.get("1.0", "end-1c").strip(),
                    "scan_types": [key for key, selected in type_flags.items() if selected.get()],
                    **{k: v.get() for k, v in flags.items()}}
        baseline = draft()

        def update(*_):
            changed = draft() != baseline
            dirty_label.set("未保存更改" if changed else "")
            self.nav_buttons["settings"].configure(text="设置 ·" if changed else "设置")
            button.configure(state="normal" if changed and not self.busy else "disabled")

        def save():
            if self.busy:
                return False
            try:
                try:
                    workers_count = int(workers.get().strip())
                except ValueError:
                    raise ValueError("扫描线程必须为1–32之间的整数。") from None
                changed = {**self.settings_value, "library_paths": [p.strip() for p in paths.get("1.0", "end").splitlines() if p.strip()],
                           "workers": workers_count, "scan_types": [key for key, value in type_flags.items() if value.get()],
                           **{k: v.get() for k, v in flags.items()}}
                if not 1 <= changed["workers"] <= 32:
                    raise ValueError("扫描线程必须为1–32之间的整数。")
                if not changed["scan_types"]:
                    raise ValueError("请至少选择一种卡片类型。")
                if changed["auto_backup_unused"] and not self.settings_value["auto_backup_unused"]:
                    if not messagebox.askyesno("启用自动备份", "完整全库扫描后将自动把未引用模组移到 mods_backup。\n未知依赖或不完整扫描将跳过，仍不能推断所有游戏用途。", parent=window):
                        return False
                self.settings_value = self.manager.store.save_settings(changed)
                self.library.set(changed["library_paths"][0] if changed["library_paths"] else "")
                self.mode.set("自定义类型")
                baseline.clear()
                baseline.update(draft())
                error.set("")
                update()
                self.status.set("设置已保存，下次检查使用新设置。")
                return True
            except (ValueError, OSError) as exc:
                error.set("设置未保存：" + str(exc))
                return False
        button = self._button(header, "保存设置", save, style="Accent.TButton")
        button.pack(side="right")
        for variable in [workers, *flags.values(), *type_flags.values()]:
            variable.trace_add("write", update)
        def text_changed(_=None):
            if paths.edit_modified():
                paths.edit_modified(False)
                update()
        paths.edit_modified(False)
        paths.bind("<<Modified>>", text_changed)
        window.update_actions = update
        window.is_dirty = lambda: draft() != baseline
        window.draft = draft
        window.save_draft = save
        self.settings_save, self.settings_types = button, type_flags
        self.settings_workers, self.settings_error = workers, error
        update()

    def health_window(self, initial_report=None):
        window = self._page("health")
        if window is None:
            if initial_report and not self.busy:
                self.health_finish(initial_report)
            return
        head = ttk.Frame(window, padding=(16, 16, 16, 8))
        head.pack(fill="x")
        ttk.Label(head, text="模组健康检查", style="Title.TLabel").pack(side="left")
        include = tk.BooleanVar(value=False)
        toolbar = ttk.Frame(window, padding=(16, 10))
        toolbar.pack(fill="x")
        ttk.Checkbutton(toolbar, text="含备份和资料", variable=include).pack(side="right")
        selected_filter = tk.StringVar(value="全部文件")
        box = ttk.Combobox(toolbar, textvariable=selected_filter, values=["全部文件", "重复 GUID", "异常 / 待核", "检查正常"], state="readonly", width=12)
        box.pack(side="left")
        note = tk.StringVar(value="无需选择卡片。先运行快速检查；确认重复内容时再做深度检查。")
        note_label = ttk.Label(window, textvariable=note, style="Sub.TLabel", padding=(16, 4), wraplength=560)
        note_label.pack(anchor="w")
        window.bind("<Configure>", lambda e: note_label.configure(wraplength=max(320, e.width - 36)))
        tree = self._table(window, [("status", "包检查", 100), ("name", "模组 / 文件", 190),
                                    ("guid", "GUID", 190), ("conflict", "索引冲突", 100), ("content", "内容校验", 150), ("path", "位置", 260)])
        rows = {}
        report = {}
        names = {"ok": "正常", "warning": "需核对", "invalid": "损坏 / 无效", "unsupported": "不支持", "cancelled": "已取消"}
        for key, color in (("invalid", "bad"), ("warning", "warn"), ("unsupported", "warn"), ("ok", "good")):
            tree.tag_configure(key, foreground=PALETTE[color])

        def render(*_):
            rows.clear()
            tree.delete(*tree.get_children())
            duplicated = {path: group["classification"] for group in report.get("duplicates", []) for path in group["paths"]}
            for entry in report.get("files", []):
                kind = selected_filter.get()
                if kind == "重复 GUID" and entry["path"] not in duplicated:
                    continue
                if kind == "异常 / 待核" and entry["status"] == "ok":
                    continue
                if kind == "检查正常" and entry["status"] != "ok":
                    continue
                key = str(len(rows))
                rows[key] = entry
                state = names.get(entry["status"], entry["status"])
                classification = duplicated.get(entry["path"])
                content = {"identical": "字节完全一致", "different": "内容不同", "unchecked": "未校验内容"}.get(classification, "已读内容摘要" if entry.get("sha256") else "未计算摘要")
                tree.insert("", "end", iid=key, values=(state, entry.get("name") or Path(entry["path"]).name,
                            entry.get("guid") or "—", "同 GUID" if classification else "—", content, entry["path"]), tags=(entry["status"],))

        def finish(value):
            self.last_health = value
            self._invalidate_pages("history")
            self.status.set(f"健康检查{'已取消' if value['cancelled'] else '完成'} · {len(value['files'])} 个文件，{len(value['duplicates'])} 组重复 GUID")
            if not window.winfo_exists():
                return
            report.clear()
            report.update(value)
            count = sum(f["status"] != "ok" for f in value["files"])
            note.set(f"{'深度' if value['deep'] else '快速'}检查 · {len(value['files'])} 个文件 · {len(value['duplicates'])} 组重复 GUID · {count} 个异常 / 待核。" +
                     ("已取消，结果不完整。" if value['cancelled'] else "") + (f"详细提示 {len(value.get('issues', []))} 项，见导出报告。" if value.get('issues') else ""))
            render()

        def run(deep=False):
            if self.busy:
                return
            try:
                self.sync_settings()
                with_library = include.get()
                self.run_job(lambda c, p: self.manager.health(deep=deep, include_library=with_library, cancel=c, progress=p), finish, "正在检查模组文件…")
            except (OSError, ValueError) as exc:
                messagebox.showerror("无法检查", str(exc), parent=window)

        def detail(_=None):
            entries = [rows[i] for i in tree.selection()]
            if not entries:
                return
            lines = []
            for entry in entries:
                lines.extend([entry['path'], names.get(entry['status'], entry['status']),
                              "包内 CRC：" + ("已完整检查" if entry.get('crc_checked') else "未完整检查"),
                              "SHA-256：" + (entry.get('sha256') or "未完成"), *entry.get('issues', []), ""])
                for group in report.get('duplicates', []):
                    if entry['path'] in group['paths']:
                        lines.extend(["重复内容：" + {"identical": "文件完全相同", "different": "内容不同，不能自动判断应留哪个版本", "unchecked": "内容尚未确认"}.get(group['classification'], group['classification']), *group['paths'], ""])
            self.set_detail_text("\n".join(lines), title="健康检查详情")
            self.open_details()

        def export():
            if not report:
                return
            path = filedialog.asksaveasfilename(title="导出健康报告", defaultextension=".json", filetypes=[("JSON", "*.json")], parent=window)
            if path:
                try:
                    with open(path, "x", encoding="utf-8") as stream:
                        json.dump(report, stream, ensure_ascii=False, indent=2)
                    self.status.set("健康报告已导出：" + path)
                except (OSError, ValueError) as exc:
                    messagebox.showerror("导出失败", str(exc), parent=window)

        mode = tk.StringVar(value="快速清单检查")
        mode_box = ttk.Combobox(toolbar, textvariable=mode, values=["快速清单检查", "深度 CRC / SHA-256"], state="readonly", width=17)
        run_button = self._button(head, "运行检查", lambda: run(mode.get().startswith("深度")), style="Accent.TButton")
        run_button.pack(side="right", padx=8)
        mode_box.pack(side="left", padx=8)
        box.bind("<<ComboboxSelected>>", render)
        tree.bind("<Double-1>", detail)
        bottom = ttk.Frame(window, padding=16)
        bottom.pack(fill="x")
        ttk.Button(bottom, text="查看选中详情", command=detail).pack(side="left")
        self._button(bottom, "备份所选", lambda: self.prepare_action("backup", [rows[i]["path"] for i in tree.selection() if i in rows])).pack(side="left", padx=8)
        ttk.Button(bottom, text="导出报告", command=export).pack(side="right")
        self.health_tree, self.health_filter, self.health_render = tree, selected_filter, render
        self.health_run, self.health_mode, self.health_export = run_button, mode, export
        self.health_finish = finish
        if initial_report:
            finish(initial_report)

    def clear_cache(self):
        if not self.busy:
            self.manager.clear_cache()
            self.status.set("扫描缓存已清空，历史与下载目录保留。")

    def open_report(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(title="打开检查报告", filetypes=[("JSON", "*.json")], parent=self)
        if path:
            try:
                report = json.loads(Path(path).read_text(encoding="utf-8"))
                if report_kind(report) == "health":
                    self.health_window(report)
                else:
                    self.show_report(report)
                    self.show_page("dependencies")
            except (OSError, ValueError, TypeError) as exc:
                messagebox.showerror("报告无法读取", str(exc), parent=self)

    def open_state(self):
        os.startfile(str(self.manager.store.root))
