import argparse
from collections import Counter
import ctypes
import fnmatch
import json
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .exporting import export_csv, export_json
from .resolver import STATUS_ZH
from .service import scan
from .theme import PALETTE, FONT, dark_window, install

STATUS_SHORT = {"missing": "缺失", "local_available": "可安装", "restore_available": "可恢复",
                "download_available": "可下载", "migration_review": "迁移待核", "incompatible": "游戏不符",
                "duplicate": "重复 GUID", "migrated": "已迁移", "installed": "已安装"}


def matches_search(row, query):
    needle = query.casefold().strip()
    if not needle:
        return True
    fields = [row.get(key, "") for key in ("guid", "name", "source_path")]
    fields.extend(m.get(key, "") for m in row.get("candidates", []) + row.get("remote_candidates", [])
                  for key in ("name", "path", "url"))
    return any(fnmatch.fnmatchcase(str(value).casefold(), "*" + needle + "*") for value in fields)


def report_kind(report):
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        raise ValueError("不是本程序支持的报告")
    if report.get("kind") == "health":
        if (not isinstance(report.get("files"), list) or not isinstance(report.get("duplicates"), list)
                or not isinstance(report.get("summary"), dict)
                or type(report.get("deep")) is not bool or type(report.get("cancelled")) is not bool):
            raise ValueError("健康报告字段不完整")
        for item in report["files"]:
            if (not isinstance(item, dict) or not isinstance(item.get("path"), str)
                    or item.get("status") not in ("ok", "warning", "invalid", "unsupported", "cancelled")):
                raise ValueError("健康报告文件条目无效")
        for group in report["duplicates"]:
            if (not isinstance(group, dict) or not isinstance(group.get("paths"), list)
                    or not all(isinstance(p, str) for p in group["paths"])
                    or group.get("classification") not in ("identical", "different", "unchecked")):
                raise ValueError("重复文件组无效")
        return "health"
    if not all(key in report for key in ("summary", "cards", "results", "scope", "issues")):
        raise ValueError("依赖报告字段不完整")
    return "scan"


class App(tk.Tk):
    def __init__(self, initial_cards=(), initial_mods="", initial_library="", report=None):
        super().__init__()
        self.title(f"KKS 中文模组管理器  {__version__}")
        self.geometry("1440x900")
        self.minsize(1120, 800)
        self.configure(bg=PALETTE["canvas"])
        self.cards = list(initial_cards)
        self.mods = tk.StringVar(value=initial_mods)
        self.library = tk.StringVar(value=initial_library)
        self.game = tk.StringVar(value="KKS")
        self.search = tk.StringVar()
        self.filter = tk.StringVar(value="全部状态")
        self.status = tk.StringVar(value="选择卡片与 mods 目录，开始检查。")
        self.quality = tk.StringVar(value="仅检查已识别的模组引用；不把未识别文件当作没有缺失。")
        self.card_text = tk.StringVar()
        self.report, self.rows = None, {}
        self.events, self.cancel = queue.Queue(), threading.Event()
        self.busy = False
        self.close_requested = False
        self.controls = []
        self.pages = {}
        self.nav_buttons = {}
        self.active_page = "dependencies"
        self.details_origin = "dependencies"
        self.detail_states = {}
        self.details_open = False
        self._debounce_handles = {}
        self._style()
        self._build()
        self._show_cards()
        self.render()
        dark_window(self)
        if report:
            self.show_report(report)
        self.search.trace_add("write", lambda *_: self.debounce("dependencies", self.render))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.poll_handle = None
        self.schedule_poll(100)
        self.file_drop = None
        try:
            from .file_drop import FileDrop
            self.file_drop = FileDrop(self, self.receive_drop)
        except OSError:
            self.status.set("系统拖放初始化失败；仍可使用选择卡片／目录。")

    def _style(self):
        self.theme = install(self)

    def schedule_poll(self, delay):
        if self.poll_handle is not None:
            self.after_cancel(self.poll_handle)
        self.poll_handle = self.after(delay, self.poll)

    def destroy(self):
        for handle in self._debounce_handles.values():
            self.after_cancel(handle)
        self._debounce_handles.clear()
        if getattr(self, "file_drop", None):
            self.file_drop.close()
        if getattr(self, "poll_handle", None) is not None:
            self.after_cancel(self.poll_handle)
            self.poll_handle = None
        super().destroy()

    def debounce(self, key, callback, delay=180):
        previous = self._debounce_handles.pop(key, None)
        if previous is not None:
            self.after_cancel(previous)
        def run():
            self._debounce_handles.pop(key, None)
            callback()
        self._debounce_handles[key] = self.after(delay, run)

    def _button(self, parent, text, command, **kwargs):
        button = ttk.Button(parent, text=text, command=command, **kwargs)
        self.controls.append(button)
        if self.busy:
            button.configure(state="disabled")
        return button

    def show_page(self, key):
        page = self.pages.get(key)
        if page is None or not page.winfo_exists():
            return False
        if key == self.active_page and page.winfo_manager():
            return True
        if hasattr(self, "detail"):
            self._remember_details()
            if self.details_open:
                self.workspace_panes.forget(self.details_window)
                self.details_open = False
        for child in self.content_host.pack_slaves():
            child.pack_forget()
        page.pack(fill="both", expand=True)
        self.active_page = key
        for name, button in self.nav_buttons.items():
            button.configure(style="Current.Nav.TButton" if name == key else "Nav.TButton")
        if hasattr(self, "detail"):
            state = self.detail_states.get(key, {})
            self._set_text(self.detail, state.get("text", "选择一条记录查看详情。"))
            self._set_text(self.diagnostics, state.get("diagnostics", "暂无检查范围记录。"))
            self.detail_title.set(state.get("title", "详细记录"))
            if state.get("open"):
                self.open_details(bool(state.get("tab")))
                self.detail.yview_moveto(state.get("scroll", 0))
                self.diagnostics.yview_moveto(state.get("diagnostics_scroll", 0))
            self.update_detail_actions()
        return True

    def focus_search(self, _=None):
        entry = getattr(self.pages.get(self.active_page), "search_entry", None)
        if entry is not None:
            entry.focus_set()
        return "break"

    def refresh_current(self, _=None):
        if self.active_page == "dependencies":
            self.start()
        else:
            refresh = getattr(self.pages.get(self.active_page), "refresh", None)
            if refresh:
                refresh()
        return "break"

    def _build(self):
        shell = ttk.Frame(self)
        shell.pack(fill="both", expand=True)
        self.sidebar = ttk.Frame(shell, padding=(12, 16, 12, 12), width=208)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        ttk.Label(self.sidebar, text="KK / KKS", style="Brand.TLabel").pack(anchor="w", padx=(8, 0))
        self.brand_sub = ttk.Label(self.sidebar, text="模组管理工作台", style="Sub.TLabel")
        self.brand_sub.pack(anchor="w", padx=(8, 0), pady=(3, 16))
        self.game_box = ttk.Combobox(self.sidebar, textvariable=self.game, values=["KKS", "KK"], state="readonly", width=15)
        self.game_box.pack(fill="x", pady=(0, 16))
        ttk.Separator(self.sidebar).pack(fill="x", pady=(0, 12))
        button = ttk.Button(self.sidebar, text="依赖检查", style="Current.Nav.TButton", command=lambda: self.show_page("dependencies"))
        button.pack(fill="x", pady=2)
        self.nav_buttons["dependencies"] = button
        self.nav = ttk.Frame(self.sidebar)
        self.nav.pack(fill="x", pady=6)
        self.nav_footer = ttk.Frame(self.sidebar)
        self.nav_footer.pack(side="bottom", fill="x")
        footer_text = f"v{__version__} · 本地运行" if len(__version__) <= 6 else f"v{__version__} · 内测"
        ttk.Label(self.nav_footer, text=footer_text, style="Caption.TLabel").pack(side="bottom", pady=(24, 0))
        ttk.Separator(shell, orient="vertical").pack(side="left", fill="y")
        workspace = ttk.Frame(shell)
        workspace.pack(fill="both", expand=True)
        self.taskbar = ttk.Frame(workspace, padding=(16, 8), style="Status.TFrame")
        self.taskbar.pack(side="bottom", fill="x")
        self.workspace_panes = ttk.Panedwindow(workspace, orient="horizontal")
        self.workspace_panes.pack(fill="both", expand=True)
        self.content_host = ttk.Frame(self.workspace_panes)
        self.workspace_panes.add(self.content_host, weight=1)
        page = self.page = ttk.Frame(self.content_host, padding=(16, 16, 16, 8))
        self.pages["dependencies"] = page
        page.pack(fill="both", expand=True)
        header = ttk.Frame(page)
        header.pack(fill="x", pady=(0, 12))
        titles = ttk.Frame(header)
        titles.pack(side="left")
        ttk.Label(titles, text="依赖检查", style="Title.TLabel").pack(anchor="w")
        self.header_summary = tk.StringVar(value="选择范围，检查卡片需要的模组")
        ttk.Label(titles, textvariable=self.header_summary, style="Caption.TLabel").pack(anchor="w", pady=(3, 0))
        self.start_btn = self._button(header, "开始检查", self.start, style="Accent.TButton")
        self.start_btn.pack(side="right")
        self.scopebar = ttk.Frame(page)
        self.scopebar.pack(fill="x", pady=(0, 10))
        self.paths_open = True
        self.paths_button = ttk.Button(self.scopebar, text="收起目录", style="Quiet.TButton", command=self.toggle_paths)
        self.paths_button.pack(side="right", padx=8)
        inputs = self.inputs = ttk.Frame(page, style="Panel.TFrame", padding=10)
        inputs.pack(fill="x")
        inputs.columnconfigure(1, weight=1)
        for row, title, variable in [(0, "游戏 / mods", self.mods), (1, "资料目录", self.library)]:
            ttk.Label(inputs, text=title, style="PanelSub.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 16), pady=4)
            entry = ttk.Entry(inputs, textvariable=variable)
            entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
            self.controls.append(entry)
            self._button(inputs, "选择目录", lambda v=variable: self.choose_directory(v)).grid(row=row, column=3, padx=(10, 0), pady=4)
        ttk.Label(inputs, text="卡片来源", style="PanelSub.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 16), pady=(8, 0))
        self.card_label = ttk.Label(inputs, textvariable=self.card_text, style="Panel.TLabel", wraplength=240)
        self.card_label.grid(row=2, column=1, sticky="w", pady=(8, 0))
        self._button(inputs, "选择卡片", self.choose_cards).grid(row=2, column=2, padx=(8, 0), pady=(8, 0))
        self._button(inputs, "卡片文件夹", self.choose_card_dir).grid(row=2, column=3, padx=(10, 0), pady=(8, 0))
        self.quick_filter = "all"
        self.chips = {}
        chipbar = ttk.Frame(page)
        chipbar.pack(fill="x", pady=(12, 8))
        for key, title in (("all", "全部引用"), ("actionable", "可以补齐"), ("attention", "需要处理"), ("resolved", "已满足")):
            button = ttk.Button(chipbar, text=title, style="Chip.TButton", command=lambda k=key: self.set_quick_filter(k))
            button.pack(side="left", padx=(0, 4))
            self.chips[key] = button
        filters = ttk.Frame(page)
        filters.pack(fill="x", pady=(0, 10))
        self.status_filter = ttk.Combobox(filters, textvariable=self.filter, values=["全部状态", *STATUS_ZH.values()], state="readonly", width=12)
        self.status_filter.pack(side="left")
        self.status_filter.bind("<<ComboboxSelected>>", lambda _: self.set_quick_filter("all", reset=False))
        ttk.Label(filters, text="搜索", style="Sub.TLabel").pack(side="left", padx=(14, 8))
        self.search_entry = ttk.Entry(filters, textvariable=self.search)
        self.search_entry.pack(side="left", fill="x", expand=True)
        page.search_entry = self.search_entry
        ttk.Button(filters, text="清除", style="Quiet.TButton", command=self.clear_filters).pack(side="left", padx=(4, 0))
        self.result_count = tk.StringVar(value="")
        table = ttk.Frame(page)
        table.pack(fill="both", expand=True)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("status", "name", "guid", "card")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended", height=4)
        for key, text, width in [("status", "状态", 100), ("name", "模组名称", 180), ("guid", "GUID / 唯一标识", 220), ("card", "引用卡片", 160)]:
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, minwidth=90)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        self.empty_label = ttk.Label(table, text="", style="PanelSub.TLabel", justify="center", anchor="center")
        self.tree.bind("<<TreeviewSelect>>", self.show_detail)
        self.tree.bind("<Double-1>", lambda _: self.open_details())
        self.tree.bind("<Return>", lambda _: self.open_details())
        self.tree.bind("<Control-a>", self.select_all)
        for tags, color in ((["missing", "incompatible"], "bad"), (["duplicate", "migration_review"], "warn"),
                            (["installed", "migrated"], "good"), (["local_available", "restore_available", "download_available"], "accent")):
            for tag in tags:
                self.tree.tag_configure(tag, foreground=PALETTE[color])
        footer = ttk.Frame(page, padding=(0, 6))
        footer.pack(fill="x", pady=(8, 10))
        self.selection_text = tk.StringVar(value="选择结果，查看可用操作")
        ttk.Label(footer, textvariable=self.selection_text, style="Caption.TLabel").pack(anchor="w", pady=(0, 6))
        actionrow = ttk.Frame(footer)
        actionrow.pack(fill="x")
        self.selection_actions = ttk.Frame(actionrow)
        self.selection_actions.pack(side="left")
        ttk.Button(actionrow, text="详情区", command=self.open_details, style="Quiet.TButton").pack(side="right")
        export_menu = tk.Menu(actionrow, tearoff=False)
        export_menu.add_command(label="导出中文 CSV", command=lambda: self.export("csv"))
        export_menu.add_command(label="导出完整 JSON", command=lambda: self.export("json"))
        export_menu.add_separator()
        export_menu.add_command(label="检查范围与未识别项", command=lambda: self.open_details(True))
        self.export_button = ttk.Menubutton(actionrow, text="报告", menu=export_menu)
        self.export_button.pack(side="right", padx=4)
        self.bar = ttk.Progressbar(self.taskbar, mode="determinate")
        self.bar.pack(fill="x", pady=(0, 5))
        self.cancel_btn = ttk.Button(self.taskbar, text="取消任务", command=self.request_cancel, state="disabled", style="Toolbar.TButton")
        self.cancel_btn.pack(side="right", padx=(8, 0))
        self.status_label = ttk.Label(self.taskbar, textvariable=self.status, style="Status.TLabel", wraplength=800)
        self.status_label.pack(side="left", fill="x", expand=True)
        table.pack_forget()
        footer.pack_forget()
        footer.pack(side="bottom", fill="x", pady=(8, 10))
        table.pack(fill="both", expand=True)
        self.details_window = ttk.Frame(self.workspace_panes, padding=8, width=330)
        detail_head = ttk.Frame(self.details_window)
        detail_head.pack(fill="x", pady=(8, 12))
        self.detail_title = tk.StringVar(value="详细记录")
        ttk.Label(detail_head, textvariable=self.detail_title, style="Section.TLabel").pack(side="left", padx=6)
        ttk.Button(detail_head, text="关闭", command=self.close_details, style="Quiet.TButton").pack(side="right")
        self.details_tabs = ttk.Notebook(self.details_window)
        self.details_tabs.pack(fill="both", expand=True)
        text_widgets = []
        for label in ("详情", "检查范围"):
            panel = ttk.Frame(self.details_tabs)
            text_widget = tk.Text(panel, wrap="word", width=28, height=10, font=(FONT, 10), padx=10, pady=10, state="disabled")
            scroll = ttk.Scrollbar(panel, command=text_widget.yview)
            scroll.pack(side="right", fill="y")
            text_widget.pack(side="left", fill="both", expand=True)
            text_widget.configure(yscrollcommand=scroll.set)
            self.details_tabs.add(panel, text=label)
            text_widgets.append(text_widget)
        self.detail, self.diagnostics = text_widgets
        self.details_tabs.bind("<<NotebookTabChanged>>", lambda _: self.update_detail_actions())
        self._set_text(self.detail, "选择一条结果，查看引用来源、槽位、匹配理由和候选文件。")
        self._set_text(self.diagnostics, "检查后显示解析边界、异常包和未识别的插件依赖。")
        self.bind("<F5>", self.refresh_current)
        self.bind("<Control-f>", self.focus_search)
        self.bind("<Escape>", lambda _: self.close_details())
        self.bind("<Configure>", self._layout_changed, add=True)

    def _layout_changed(self, event):
        if event.widget is self:
            self.sidebar.configure(width=196 if event.width < 1280 else 208)
            self.status_label.configure(wraplength=max(350, event.width - 410))

    def request_cancel(self):
        if self.busy:
            self.cancel.set()
            self.cancel_btn.configure(text="正在取消…", state="disabled")

    def clear_filters(self):
        self.search.set("")
        self.set_quick_filter("all")

    def toggle_paths(self):
        self.paths_open = not self.paths_open
        if self.paths_open:
            self.inputs.pack(fill="x", after=self.scopebar)
        else:
            self.inputs.pack_forget()
        self.paths_button.configure(text="收起目录" if self.paths_open else "目录设置")

    def select_all(self, _=None):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def set_quick_filter(self, key, reset=True):
        self.quick_filter = key
        if reset:
            self.filter.set("全部状态")
        self.render()

    @staticmethod
    def result_bucket(status):
        if status in ("local_available", "restore_available", "download_available"):
            return "actionable"
        if status in ("installed", "migrated"):
            return "resolved"
        return "attention"

    def open_details(self, diagnostics=False):
        self.details_origin = self.active_page
        self.details_tabs.select(1 if diagnostics else 0)
        if not self.details_open:
            self.workspace_panes.add(self.details_window, weight=0)
            self.details_open = True
            self.update_idletasks()
            width = self.workspace_panes.winfo_width()
            self.workspace_panes.sashpos(0, max(480, width - (360 if self.winfo_width() >= 1280 else 310)))
        self.detail_states.setdefault(self.active_page, {})["open"] = True

    def close_details(self):
        if self.details_open:
            self.workspace_panes.forget(self.details_window)
            self.details_open = False
            self.detail_states.setdefault(self.active_page, {})["open"] = False

    def _remember_details(self):
        state = self.detail_states.setdefault(self.active_page, {})
        state.update(text=self.detail.get("1.0", "end-1c"), diagnostics=self.diagnostics.get("1.0", "end-1c"),
                     title=self.detail_title.get(), open=self.details_open,
                     tab=self.details_tabs.index("current"), scroll=self.detail.yview()[0],
                     diagnostics_scroll=self.diagnostics.yview()[0])

    def current_detail_receipt(self):
        key = "diagnostics_receipt" if self.details_tabs.index("current") else "text_receipt"
        return self.detail_states.get(self.active_page, {}).get(key)

    def update_detail_actions(self):
        button = getattr(self, "receipt_export_button", None)
        if button is not None:
            button.configure(state="normal" if self.current_detail_receipt() else "disabled")

    def set_detail_text(self, text, *, page=None, diagnostics=False, title=None, receipt=None):
        key = page or self.active_page
        state = self.detail_states.setdefault(key, {})
        field = "diagnostics" if diagnostics else "text"
        state[field] = text
        state[field + "_receipt"] = receipt
        if title:
            state["title"] = title
        if key == self.active_page:
            self._set_text(self.diagnostics if diagnostics else self.detail, text)
            if title:
                self.detail_title.set(title)
            self.update_detail_actions()

    def _show_cards(self):
        if not self.cards:
            self.card_text.set("尚未选择")
        elif len(self.cards) == 1:
            self.card_text.set(Path(self.cards[0]).name)
        else:
            self.card_text.set(f"已选择 {len(self.cards)} 项；首项：{Path(self.cards[0]).name}")

    def choose_cards(self):
        paths = filedialog.askopenfilenames(title="选择角色卡、服装卡或场景卡", filetypes=[("游戏卡片 PNG", "*.png")])
        if paths:
            self.cards = list(paths)
            self._show_cards()

    def choose_card_dir(self):
        path = filedialog.askdirectory(title="选择待检查的卡片目录")
        if path:
            self.cards = [path]
            self._show_cards()

    def receive_drop(self, paths):
        from .file_drop import card_inputs
        if self.busy:
            self.status.set("当前任务正在运行，完成或取消后再拖入文件。")
            return
        accepted, rejected = card_inputs(paths)
        if accepted:
            self.show_page("dependencies")
            self.cards = accepted
            if hasattr(self, "mode"):
                self.mode.set("所选卡片")
            self._show_cards()
            if not self.paths_open:
                self.toggle_paths()
            self.status.set(f"已接收 {len(accepted)} 个卡片／目录，点击开始检查。" +
                            (f"另有 {len(rejected)} 项不属于卡片，未加入。" if rejected else ""))
        else:
            self.status.set("请拖入 PNG 角色卡、服装卡、场景卡或它们的文件夹。")

    def choose_directory(self, variable):
        path = filedialog.askdirectory(title="选择模组目录")
        if path:
            variable.set(path)

    def set_busy(self, busy):
        self.busy = busy
        self.bar.stop()
        self.bar.configure(mode="indeterminate" if busy else "determinate", value=0)
        if busy:
            self.bar.start(40)
        self.controls = [widget for widget in self.controls if widget.winfo_exists()]
        for widget in self.controls:
            widget.configure(state="disabled" if busy else "normal")
        self.game_box.configure(state="disabled" if busy else "readonly")
        self.cancel_btn.configure(text="取消任务", state="normal" if busy else "disabled")

    def show_progress(self, done, total):
        if total:
            self.bar.stop()
            self.bar.configure(mode="determinate", maximum=max(total, 1), value=done)
        elif str(self.bar.cget("mode")) != "indeterminate":
            self.bar.configure(mode="indeterminate")
            self.bar.start(40)

    def start(self):
        if self.busy:
            return
        if not self.cards or not self.mods.get().strip():
            messagebox.showinfo("还需选择路径", "请选择至少一张卡片，以及游戏的 mods 目录。")
            return
        self.cancel.clear()
        self.report = None
        self.render()
        self.set_busy(True)
        self.status.set("正在准备检查…")
        self.quality.set("读取中；完成后将单独列出坏文件和未检查的插件扩展。")
        cards, mods = self.cards[:], [self.mods.get().strip()]
        local = [self.library.get().strip()] if self.library.get().strip() else []
        game = "kks" if self.game.get().startswith("KKS") else "kk"

        def worker():
            try:
                report = scan(cards, mods, local, game, self.cancel,
                              lambda *args: self.events.put(("progress", args)))
                self.events.put(("result", report))
            except Exception as exc:
                self.events.put(("error", f"{type(exc).__name__}：{exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        for _ in range(50):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                text, done, total = value
                self.status.set(f"{text}  {done}/{total}" if total else text)
                self.show_progress(done, total)
            elif kind == "result":
                self.set_busy(False)
                self.show_report(value)
            else:
                self.set_busy(False)
                self.status.set("检查未完成：" + value)
                messagebox.showerror("检查未完成", value)
        if self.close_requested and not self.busy:
            self.destroy()
        else:
            self.schedule_poll(100)

    def show_report(self, report):
        self.report = report
        if self.paths_open:
            self.toggle_paths()
        summary = report["summary"]
        self.status.set(f"{'已取消，保留部分结果' if report.get('cancelled') else '检查完成'}："
                        f"{summary['cards']} 张卡片，{summary['archives']} 个模组包，"
                        f"{summary['unique_guids']} 个 GUID，{summary['references']} 处引用。")
        self.bar.configure(value=1, maximum=1)
        counts = Counter(c["status"] for c in report["cards"])
        unchecked = sum(bool(c.get("unhandled_plugins")) for c in report["cards"])
        manifests = report.get("installed_manifests", []) + report.get("local_manifests", [])
        bad_mods = sum(m.get("status") != "ok" for m in manifests)
        unknown_game = sum(not m.get("games") for m in manifests if m.get("status") == "ok")
        self.quality.set(f"范围提示：{counts['invalid']} 张解析失败，{counts['unsupported']} 张格式未支持，"
                         f"{counts['partial']} 张部分解析，{unchecked} 张含未检查插件扩展；"
                         f"{bad_mods} 个模组清单异常，{unknown_game} 个未声明游戏。")
        parts = [report["scope"], "", self.quality.get()]
        parts.extend(report.get("catalog", {}).get("issues", []))
        if report.get("automatic_backup_skipped"):
            parts.append(report["automatic_backup_skipped"])
        issue_counts = Counter(issue for m in manifests for issue in m.get("issues", []))
        if issue_counts:
            parts.extend(["", "模组清单提示（完整路径保留在 JSON 报告中）："])
            parts.extend(f"{count} 个：{issue}" for issue, count in issue_counts.most_common())
        manifest_issues = {f"{m['path']}：{issue}" for m in manifests for issue in m.get("issues", [])}
        parts.extend(issue for issue in report["issues"] if issue not in manifest_issues)
        for card in report["cards"]:
            parts.extend(["", str(card["path"]), "\n".join(card.get("diagnostics", []))])
            if card.get("unhandled_plugins"):
                parts.append("未检查的插件扩展：" + "、".join(card["unhandled_plugins"]))
        self.set_detail_text("\n".join(parts), page="dependencies", diagnostics=True)
        self.header_summary.set(f"{summary['cards']} 张卡片 · {summary['unique_guids']} 个 GUID · {summary['references']} 处引用")
        self.render()

    def render(self):
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.selection_text.set("选择结果，查看可用操作")
        self.update_selection_actions()
        totals = Counter()
        for row in (self.report or {}).get("results", []):
            totals[self.result_bucket(row["status"])] += 1
        for key, title in (("all", "全部引用"), ("actionable", "可以补齐"), ("attention", "需要处理"), ("resolved", "已满足")):
            count = sum(totals.values()) if key == "all" else totals[key]
            self.chips[key].configure(text=f"{title}  {count}" if self.report else title,
                                      style="Active.Chip.TButton" if self.quick_filter == key else "Chip.TButton")
        if not self.report:
            self.header_summary.set("选择范围，检查卡片需要的模组")
            self.result_count.set("")
            self.empty_label.configure(text="拖入卡片，开始检查\n\n支持角色卡、服装卡、场景卡及整个文件夹")
            self.empty_label.place(relx=.5, rely=.5, anchor="center")
            return
        needle = self.search.get().casefold().strip()
        groups = {}
        for row in self.report["results"]:
            if self.quick_filter != "all" and self.result_bucket(row["status"]) != self.quick_filter:
                continue
            if self.filter.get() != "全部状态" and row["status_zh"] != self.filter.get():
                continue
            if not matches_search(row, needle):
                continue
            key = row["status"], row["guid"], row["source_path"]
            groups.setdefault(key, []).append(row)
        priority = {"missing": 0, "download_available": 1, "restore_available": 2, "local_available": 3,
                    "migration_review": 4, "incompatible": 5, "duplicate": 6, "migrated": 7, "installed": 8}
        for i, (key, rows) in enumerate(sorted(groups.items(), key=lambda kv: (priority.get(kv[0][0], 99), kv[0][1]))):
            row = rows[0]
            title = row.get("name") or (row["candidates"][0].get("name") if row["candidates"] else "") or "未提供名称"
            if title == "未提供名称" and row["candidates"]:
                title = Path(row["candidates"][0]["path"]).name
            item = str(i)
            self.rows[item] = rows
            self.tree.insert("", "end", iid=item, values=(STATUS_SHORT.get(row["status"], row["status_zh"]), title,
                             row["guid"], Path(row["source_path"]).name), tags=(row["status"],))
        self.result_count.set(f"{len(groups)} 组结果")
        if groups:
            self.empty_label.place_forget()
        else:
            self.empty_label.configure(text="当前筛选没有结果\n\n清除筛选，或重新检查其他卡片")
            self.empty_label.place(relx=.5, rely=.5, anchor="center")
        self.set_detail_text(f"显示 {len(groups)} 组结果；选择一行查看完整引用和候选。", page="dependencies", title="依赖详情")

    def update_selection_actions(self):
        pass

    def show_detail(self, _=None):
        selected = self.tree.selection()
        self.selection_text.set(f"已选 {len(selected)} 组 · Ctrl / Shift 可多选" if selected else "选择结果，查看可用操作")
        self.update_selection_actions()
        if not selected or selected[0] not in self.rows:
            return
        rows = self.rows[selected[0]]
        r = rows[0]
        lines = [r["status_zh"] + "  ·  " + r["guid"], r["reason"], "来源：" + r["source_path"], ""]
        for item in rows:
            lines.append(f"• {item['label']} / {item['source_key']}  槽位：{item.get('slot')}  属性：{item.get('property') or '未提供'}")
        for mod in r["candidates"]:
            lines.extend(["", "候选：" + mod["path"], f"版本：{mod.get('version') or '未声明'}  作者：{mod.get('author') or '未声明'}"])
            lines.append("游戏声明：" + ("、".join(mod.get("games", [])) or "未声明，兼容性未知"))
            lines.extend(mod.get("issues", []))
        for mod in r.get("remote_candidates", []):
            lines.extend(["", "可下载：" + mod.get("name", ""), mod["url"], "大小：" + mod.get("size_text", "未知")])
        if r.get("migration"):
            lines.extend(["", "迁移规则：", json.dumps(r["migration"], ensure_ascii=False, indent=2)])
        self.set_detail_text("\n".join(lines), page="dependencies", title="依赖详情")

    @staticmethod
    def _set_text(widget, text):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def export(self, kind):
        if not self.report:
            return
        path = filedialog.asksaveasfilename(title="另存检查报告", defaultextension="." + kind,
                    filetypes=[("JSON 检查报告" if kind == "json" else "中文 CSV 表格", "*." + kind)])
        if not path:
            return
        try:
            (export_json if kind == "json" else export_csv)(self.report, path)
            self.status.set("已导出：" + path)
        except FileExistsError:
            messagebox.showinfo("请使用新文件名", "该文件已经存在，请选择新的报告文件名。")
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc))

    def close(self):
        if self.busy:
            self.cancel.set()
            self.close_requested = True
            self.status.set("正在停止后续操作并保存结果…")
        else:
            self.destroy()


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    parser = argparse.ArgumentParser(description="KKS 中文缺失模组助手")
    parser.add_argument("--cards", nargs="*", default=[])
    parser.add_argument("--mods", default="")
    parser.add_argument("--library", default="")
    parser.add_argument("--report", help="打开本程序 JSON 报告")
    parser.add_argument("--state-dir", help="指定配置和历史目录")
    args = parser.parse_args()
    report = None
    if args.report:
        try:
            report = json.loads(Path(args.report).read_text(encoding="utf-8"))
            report_kind(report)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    from .desktop import ManagerApp
    try:
        app = ManagerApp(args.cards, args.mods, args.library, report, state_dir=args.state_dir)
    except (OSError, ValueError) as exc:
        messagebox.showerror("无法读取本地设置", str(exc) + "\n\n请检查目录是否可写、配置格式是否有效。\n可以用 --state-dir 指定一个新的可写文件夹；已有配置不会被自动删除。")
        return 2
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
