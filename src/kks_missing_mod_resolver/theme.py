"""Shared graphite surfaces for the desktop and its secondary windows."""
import ctypes
import tkinter as tk
from tkinter import font as tkfont, ttk

PALETTE = {
    "canvas": "#16181c", "panel": "#1e2127", "raised": "#262a32",
    "input": "#16181c", "edge": "#2e333d", "text": "#e6e8ec",
    "muted": "#a0a7b4", "accent": "#8bbcff", "accent_ink": "#ffffff",
    "selection": "#263b59", "good": "#64c995", "warn": "#e4b45c",
    "bad": "#f28b8b", "disabled": "#6f7785",
    "subtle": "#20242b", "status": "#121418", "edge_strong": "#454c5a",
    "hover": "#303641", "pressed": "#22262e", "disabled_bg": "#1b1e24",
    "selection_inactive": "#2a2f3a",
    # Existing table tags use accent as text; white buttons need a darker blue.
    "primary": "#2563eb", "primary_hover": "#1d4ed8", "primary_pressed": "#1e40af",
}
FONT = "Microsoft YaHei UI"
TOKENS = {
    "font.title": (FONT, 15, "bold"),
    "font.section": (FONT, 11, "bold"),
    "font.body": (FONT, 10),
    "font.button": (FONT, 10, "bold"),
    "font.caption": (FONT, 9),
    "font.heading": (FONT, 9, "bold"),
    # Geometry values are pixels at 96 DPI; fonts above remain in points.
    "button.padding": (12, 5),
    "toolbar.padding": (8, 4),
    "nav.padding": (12, 7),
    "chip.padding": (12, 6),
    "field.padding": (8, 4),
    "heading.padding": (10, 5),
    "table.min_rowheight": 28,
    "table.padding_y": 4,
}


def install(root):
    c = PALETTE
    scale = float(root.tk.call("tk", "scaling")) / (96 / 72)

    def pixels(value):
        return max(1, round(value * scale))

    def padding(token):
        return tuple(pixels(value) for value in TOKENS[token])

    root.configure(bg=c["canvas"])
    root.option_add("*Menu.font", TOKENS["font.body"])
    for key, value in {"background": c["raised"], "foreground": c["text"],
                       "activeBackground": c["selection"], "activeForeground": c["text"],
                       "disabledForeground": c["disabled"]}.items():
        root.option_add("*Menu." + key, value)
    root.option_add("*TCombobox*Listbox.font", TOKENS["font.body"])
    root.option_add("*TCombobox*Listbox.background", c["raised"])
    root.option_add("*TCombobox*Listbox.foreground", c["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", c["selection"])
    root.option_add("*TCombobox*Listbox.selectForeground", c["text"])
    for key, value in {"background": c["input"], "foreground": c["text"],
                       "insertBackground": c["accent"], "selectBackground": c["selection"],
                       "selectForeground": c["text"], "relief": "flat", "borderWidth": 0,
                       "highlightThickness": 1, "highlightBackground": c["edge"],
                       "highlightColor": c["accent"]}.items():
        root.option_add("*Text." + key, value)
    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", font=TOKENS["font.body"], background=c["canvas"], foreground=c["text"],
                bordercolor=c["edge"], lightcolor=c["edge"], darkcolor=c["edge"], focuscolor=c["accent"])
    s.configure("TFrame", background=c["canvas"])
    s.configure("Panel.TFrame", background=c["panel"])
    s.configure("Subtle.TFrame", background=c["subtle"])
    s.configure("Status.TFrame", background=c["status"])
    s.configure("TLabel", background=c["canvas"])
    s.map("TLabel", foreground=[("disabled", c["disabled"])])
    s.configure("Title.TLabel", font=TOKENS["font.title"])
    s.configure("Brand.TLabel", font=TOKENS["font.title"], foreground=c["text"])
    s.configure("Section.TLabel", font=TOKENS["font.section"])
    s.configure("Sub.TLabel", foreground=c["muted"])
    s.configure("Panel.TLabel", background=c["panel"])
    s.configure("PanelSub.TLabel", background=c["panel"], foreground=c["muted"])
    s.configure("Detail.TLabel", font=TOKENS["font.body"], background=c["panel"], foreground=c["muted"])
    s.configure("Caption.TLabel", font=TOKENS["font.caption"], foreground=c["muted"])
    s.configure("Dirty.TLabel", font=TOKENS["font.caption"], foreground=c["warn"])
    s.configure("Status.TLabel", font=TOKENS["font.caption"], background=c["status"], foreground=c["muted"])
    s.configure("TButton", padding=padding("button.padding"), background=c["raised"], borderwidth=1,
                relief="flat", focusthickness=1, anchor="center", width=0)
    s.map("TButton", background=[("disabled", c["disabled_bg"]), ("pressed", c["pressed"]), ("active", c["hover"])],
          foreground=[("disabled", c["disabled"])],
          bordercolor=[("disabled", c["edge"]), ("focus", c["accent"]), ("active", c["edge_strong"])])
    s.configure("Toolbar.TButton", padding=padding("toolbar.padding"))
    s.configure("TMenubutton", padding=padding("toolbar.padding"), background=c["raised"],
                foreground=c["text"], arrowcolor=c["muted"], borderwidth=1, relief="flat")
    s.map("TMenubutton", background=[("disabled", c["disabled_bg"]), ("pressed", c["pressed"]), ("active", c["hover"])],
          foreground=[("disabled", c["disabled"])],
          arrowcolor=[("disabled", c["disabled"]), ("active", c["text"])],
          bordercolor=[("disabled", c["edge"]), ("focus", c["accent"]), ("active", c["edge_strong"])])
    primary_states = [("disabled", c["disabled_bg"]), ("pressed", c["primary_pressed"]), ("active", c["primary_hover"])]
    s.configure("Accent.TButton", background=c["primary"], foreground=c["accent_ink"],
                font=TOKENS["font.button"], bordercolor=c["primary"], lightcolor=c["primary"],
                darkcolor=c["primary"], focuscolor=c["accent_ink"])
    s.map("Accent.TButton", background=primary_states, lightcolor=primary_states, darkcolor=primary_states,
          bordercolor=[("disabled", c["edge"]), ("focus", c["accent_ink"]), *primary_states[1:]],
          foreground=[("disabled", c["disabled"]), ("!disabled", c["accent_ink"])])
    s.configure("Nav.TButton", background=c["canvas"], foreground=c["muted"], anchor="w",
                padding=padding("nav.padding"), borderwidth=0)
    s.configure("Current.Nav.TButton", background=c["selection"], foreground=c["text"], font=TOKENS["font.button"])
    s.configure("Quiet.TButton", background=c["canvas"], foreground=c["muted"], borderwidth=0,
                padding=padding("toolbar.padding"))
    for kind in ("Nav.TButton", "Quiet.TButton"):
        s.map(kind, background=[("disabled", c["canvas"]), ("pressed", c["pressed"]), ("active", c["subtle"])],
              foreground=[("disabled", c["disabled"]), ("active", c["text"])])
    s.configure("Chip.TButton", background=c["panel"], padding=padding("chip.padding"), borderwidth=1,
                anchor="w", font=TOKENS["font.button"])
    s.configure("Active.Chip.TButton", background=c["selection"], foreground=c["accent"])
    for kind, foreground in (("Current.Nav.TButton", c["text"]), ("Active.Chip.TButton", c["accent"])):
        s.map(kind, background=[("disabled", c["disabled_bg"]), ("!disabled", c["selection"])],
              foreground=[("disabled", c["disabled"]), ("!disabled", foreground)])
    for kind in ("TEntry", "TCombobox", "TSpinbox"):
        s.configure(kind, fieldbackground=c["input"], background=c["raised"], padding=padding("field.padding"),
                    foreground=c["text"], arrowcolor=c["muted"], insertcolor=c["accent"],
                    selectbackground=c["selection"], selectforeground=c["text"])
        s.map(kind, background=[("disabled", c["panel"]), ("pressed", c["pressed"]), ("active", c["hover"])],
              fieldbackground=[("disabled", c["panel"]), ("readonly", c["input"])],
              foreground=[("disabled", c["disabled"]), ("readonly", c["text"])],
              arrowcolor=[("disabled", c["disabled"]), ("!disabled", c["muted"])],
              bordercolor=[("disabled", c["edge"]), ("focus", c["accent"]), ("active", c["edge_strong"])],
              selectbackground=[("!disabled", c["selection"])], selectforeground=[("!disabled", c["text"])])
    for kind in ("TCheckbutton", "TRadiobutton"):
        s.configure(kind, padding=pixels(2), indicatorbackground=c["input"], indicatormargin=pixels(4),
                    indicatorsize=pixels(14), indicatorforeground=c["text"],
                    upperbordercolor=c["edge_strong"], lowerbordercolor=c["edge_strong"])
        s.map(kind, background=[("active", c["canvas"])], foreground=[("disabled", c["disabled"])],
              indicatorbackground=[("disabled", c["panel"]), ("selected", c["primary"]),
                                   ("alternate", c["primary"]), ("active", c["raised"])],
              indicatorforeground=[("disabled", c["disabled"]), ("selected", c["accent_ink"])])
    s.layout("Segment.TRadiobutton", s.layout("TButton"))
    s.configure("Segment.TRadiobutton", padding=padding("toolbar.padding"), background=c["panel"],
                foreground=c["muted"], borderwidth=1, relief="flat", focusthickness=1, anchor="center", width=0)
    s.map("Segment.TRadiobutton",
          background=[("disabled", c["disabled_bg"]), ("selected", c["selection"]),
                      ("pressed", c["pressed"]), ("active", c["hover"])],
          foreground=[("disabled", c["disabled"]), ("selected", c["text"]), ("active", c["text"])],
          bordercolor=[("disabled", c["edge"]), ("focus", c["accent"]),
                       ("selected", c["edge_strong"]), ("active", c["edge_strong"])])
    body_font = tkfont.Font(root=root, font=TOKENS["font.body"])
    rowheight = max(pixels(TOKENS["table.min_rowheight"]),
                    body_font.metrics("linespace") + 2 * pixels(TOKENS["table.padding_y"]))
    s.configure("Treeview", font=TOKENS["font.body"], background=c["panel"], fieldbackground=c["panel"], rowheight=rowheight,
                borderwidth=0, lightcolor=c["panel"], darkcolor=c["panel"])
    s.configure("Treeview.Heading", background=c["raised"], foreground=c["muted"],
                font=TOKENS["font.heading"], padding=padding("heading.padding"), relief="flat")
    s.map("Treeview", background=[("disabled", c["panel"]), ("selected", "focus", c["selection"]),
                                 ("selected", c["selection_inactive"])],
          foreground=[("disabled", c["disabled"]), ("selected", c["text"])],
          bordercolor=[("disabled", c["edge"]), ("focus", c["accent"])])
    s.map("Treeview.Heading", background=[("pressed", c["pressed"]), ("active", c["hover"])])
    s.configure("TNotebook", background=c["canvas"], borderwidth=0)
    s.configure("TNotebook.Tab", background=c["panel"], padding=padding("button.padding"))
    tab_states = [("disabled", c["disabled_bg"]), ("selected", c["selection"]), ("active", c["hover"])]
    s.map("TNotebook.Tab", background=tab_states, lightcolor=tab_states, padding=[],
          foreground=[("disabled", c["disabled"]), ("selected", c["accent"])])
    s.configure("Horizontal.TProgressbar", troughcolor=c["panel"], background=c["primary"],
                lightcolor=c["primary"], darkcolor=c["primary"], bordercolor=c["panel"],
                borderwidth=0, thickness=pixels(3))
    s.configure("TSeparator", background=c["edge"])
    for direction in ("Vertical", "Horizontal"):
        s.configure(direction + ".TScrollbar", background=c["raised"], troughcolor=c["panel"],
                    arrowcolor=c["muted"], borderwidth=0, arrowsize=pixels(12),
                    lightcolor=c["raised"], darkcolor=c["raised"], bordercolor=c["panel"])
        s.map(direction + ".TScrollbar", background=[("disabled", c["panel"]), ("pressed", c["edge_strong"]), ("active", c["hover"])])
    return s


def dark_window(window):
    window.configure(bg=PALETTE["canvas"])
    if hasattr(ctypes, "windll"):
        def apply():
            try:
                hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
                flag = ctypes.c_int(1)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(flag), ctypes.sizeof(flag))
            except (AttributeError, OSError, tk.TclError):
                pass
        window.after_idle(apply)
