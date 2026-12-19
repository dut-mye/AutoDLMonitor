#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AutoDL 显卡空闲监控 —— tkinter 桌面界面（无第三方 GUI 依赖）"""

from __future__ import annotations

import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any, Optional

import autodl_monitor as core

core.set_verbose(False)  # GUI 里不要往 stdout 打提示

def _resource_dir() -> Path:
    """打包成 exe 后资源解包在临时目录；源码运行就是脚本所在目录。"""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent))


def _data_dir() -> Path:
    """配置写在 exe 旁边；源码运行就是脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


RESOURCE_DIR = _resource_dir()
DATA_DIR = _data_dir()
CONFIG_PATH = DATA_DIR / "config.json"
ICON_PATH = RESOURCE_DIR / "autodl.ico"
ICON_PNG = RESOURCE_DIR / "autodl.png"

BG = "#0B0F14"          # 窗口底色
PANEL = "#111821"       # 面板
PANEL2 = "#0E151D"      # 表格底
INPUT_BG = "#16212C"    # 输入框底
INPUT_BORDER = "#2A3A4A"
BORDER = "#1E2A36"
TEXT = "#E6EDF3"
MUTED = "#A3B1C2"
ACCENT = "#22D3EE"      # 主色（青）
ACCENT_DARK = "#0E7490"
OK_COLOR = "#34D399"
WARN_COLOR = "#F59E0B"
ERR_COLOR = "#F87171"
ALERT_BG = "#10B981"
ALERT_BG2 = "#F59E0B"

FONT = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_NUM = ("Consolas", 22, "bold")
FONT_MONO = ("Consolas", 11, "bold")


def enable_dpi_awareness() -> None:
    try:
        from ctypes import windll  # type: ignore

        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _log_path(raw: str) -> str:
    if not raw:
        return ""
    path = Path(raw)
    return str(path if path.is_absolute() else DATA_DIR / path)


class App:
    def __init__(self, root: tk.Tk, cfg_path: Path, autostart: bool = False) -> None:
        self.root = root
        self.cfg_path = cfg_path
        self.autostart = autostart
        try:
            self.cfg = core.Config.load(cfg_path)
        except SystemExit as exc:
            messagebox.showerror("配置错误", str(exc))
            raise

        self.client = self._new_client()
        self.regions: list[core.Region] = []
        self.stocks: list[core.GpuStock] = []
        self.region: Optional[core.Region] = None
        self.gpu_name: str = ""
        self.snapshot: Optional[core.Snapshot] = None
        self.state = core.AlertState()
        self.notifier = core.Notifier(self.cfg.notify)
        # 「弹窗」开关同时管系统通知，避免关了弹窗还弹 Windows 通知
        self.notifier.cfg["toast"] = bool(self.cfg.notify.get("popup", True))
        self.logger = core.Logger(_log_path(self.cfg.log_file))

        self.running = False
        self.fetching = False
        self.timer_id: Optional[str] = None
        self.overlay: Optional[tk.Frame] = None
        self.overlay_visible = False
        self.overlay_suppress_until = 0.0
        self.overlay_test_until = 0.0
        self.overlay_blink_job: Optional[str] = None
        self.overlay_hide_job: Optional[str] = None
        self.countdown_job: Optional[str] = None
        self.overlay_deadline = 0.0
        self.blink_job: Optional[str] = None
        self._login_prompted = False
        self._logging_in = False
        self._login_cancel = False
        self._resume_after_login = False
        self.queue: "queue.Queue[tuple[str, Any]]" = queue.Queue()

        self._build_ui()
        self.root.after(100, self._drain)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._load_regions()

    # ------------------------------------------------------------------ 基础
    def _new_client(self) -> core.AutoDLClient:
        req = self.cfg.request
        return core.AutoDLClient(
            timeout=core.to_int(req.get("timeout"), 15),
            retries=core.to_int(req.get("retries"), 3),
            proxy=str(req.get("proxy") or ""),
            authorization=self.cfg.authorization,
            source=self.cfg.source,
        )

    def _post(self, kind: str, payload: Any = None) -> None:
        self.queue.put((kind, payload))

    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                try:
                    self._handle(kind, payload)
                except Exception as exc:  # 别让单个事件把界面搞崩
                    self._set_status(f"界面处理异常：{exc}", ERR_COLOR)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _handle(self, kind: str, payload: Any) -> None:
        if kind == "regions":
            self._on_regions(payload)
        elif kind == "stocks":
            self._on_stocks(payload)
        elif kind == "snapshot":
            self._on_snapshot(payload)
        elif kind == "error":
            self._on_error(str(payload))
        elif kind == "login_status":
            self._on_login_status(str(payload))
        elif kind == "login_ok":
            self._on_login_ok(payload)
        elif kind == "login_failed":
            self._on_login_failed(payload)

    # ------------------------------------------------------------------ 界面
    def _setup_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(
            "TButton",
            background="#16202B",
            foreground=TEXT,
            bordercolor="#26313D",
            darkcolor="#16202B",
            lightcolor="#16202B",
            focuscolor="#16202B",
            relief="flat",
            padding=(16, 8),
            font=FONT,
        )
        style.map(
            "TButton",
            background=[("pressed", ACCENT_DARK), ("active", "#1F2E3D")],
            foreground=[("disabled", "#46525E")],
            bordercolor=[("active", ACCENT)],
        )
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#04141A",
            bordercolor=ACCENT,
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("pressed", ACCENT_DARK), ("active", "#67E8F9")],
            foreground=[("disabled", "#0B3B45")],
        )

        style.configure(
            "TCombobox",
            fieldbackground=INPUT_BG,
            background=INPUT_BG,
            foreground=TEXT,
            arrowcolor=ACCENT,
            bordercolor=INPUT_BORDER,
            lightcolor=INPUT_BG,
            darkcolor=INPUT_BG,
            selectbackground=INPUT_BG,
            selectforeground=TEXT,
            padding=6,
        )
        style.map("TCombobox", fieldbackground=[("readonly", INPUT_BG)], foreground=[("readonly", TEXT)])
        self.root.option_add("*TCombobox*Listbox.background", PANEL2)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT_DARK)
        self.root.option_add("*TCombobox*Listbox.selectForeground", TEXT)

        for name in ("TSpinbox", "TEntry"):
            style.configure(
                name,
                fieldbackground=INPUT_BG,
                background=INPUT_BG,
                foreground=TEXT,
                arrowcolor="#C9D4DF",
                arrowsize=int(10 * self.scale),
                bordercolor=INPUT_BORDER,
                lightcolor=INPUT_BG,
                darkcolor=INPUT_BG,
                insertcolor=ACCENT,
                padding=(8, 5),
            )
            style.map(
                name,
                fieldbackground=[("readonly", PANEL2)],
                background=[("active", "#1F2E3D")],
                arrowcolor=[("active", ACCENT)],
                foreground=[("disabled", MUTED)],
            )

        style.configure("TLabel", background=PANEL, foreground=TEXT, font=FONT)
        style.configure("Unit.TLabel", background=PANEL, foreground="#8FA0B3", font=FONT_SMALL)
        style.configure(
            "TCheckbutton", background=PANEL, foreground=TEXT, focuscolor=PANEL, font=FONT_SMALL
        )
        style.map(
            "TCheckbutton",
            background=[("active", PANEL)],
            indicatorcolor=[("selected", ACCENT), ("!selected", PANEL2)],
        )

        style.configure(
            "Treeview",
            background=PANEL2,
            fieldbackground=PANEL2,
            foreground=TEXT,
            borderwidth=0,
            rowheight=int(26 * self.scale),
            font=FONT_SMALL,
        )
        style.configure(
            "Treeview.Heading",
            background=PANEL,
            foreground=ACCENT,
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        style.map("Treeview", background=[("selected", "#123B4A")], foreground=[("selected", TEXT)])
        style.configure(
            "Vertical.TScrollbar",
            background="#22303E",
            troughcolor=PANEL2,
            bordercolor=PANEL2,
            arrowcolor=MUTED,
            lightcolor="#22303E",
            darkcolor="#22303E",
            relief="flat",
            arrowsize=int(12 * self.scale),
        )
        style.map("Vertical.TScrollbar", background=[("active", ACCENT_DARK)])

    def _build_ui(self) -> None:
        self.root.title("AutoDL 显卡空闲监控")
        # 按系统 DPI 放大窗口尺寸，避免 125%/150% 缩放下控件被挤出去
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.root.geometry(f"{int(1060 * self.scale)}x{int(700 * self.scale)}")
        self.root.minsize(int(900 * self.scale), int(600 * self.scale))
        self.root.configure(bg=BG)
        try:
            if ICON_PATH.exists():
                self.root.iconbitmap(str(ICON_PATH))
        except Exception:
            pass
        self._setup_style()

        # ---- 顶栏 ----
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=14, pady=(10, 6))
        try:
            self.logo = tk.PhotoImage(file=str(ICON_PNG))
            tk.Label(header, image=self.logo, bg=BG).pack(side="left", padx=(0, 10))
        except Exception:
            pass
        tk.Label(header, text="AUTODL", bg=BG, fg=ACCENT, font=("Consolas", 16, "bold")).pack(side="left")
        tk.Label(header, text="  显卡空闲监控", bg=BG, fg=TEXT, font=("Microsoft YaHei UI", 12)).pack(side="left")
        self.dot = tk.Label(header, text="● 未开始", bg=BG, fg=MUTED, font=FONT_SMALL)
        self.dot.pack(side="right")

        # ---- 监控目标面板 ----
        panel = tk.Frame(self.root, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        panel.pack(fill="x", padx=14, pady=(0, 8))
        panel.grid_columnconfigure(1, weight=1)
        panel.grid_columnconfigure(3, weight=2)

        ttk.Label(panel, text="区域").grid(row=0, column=0, padx=(16, 8), pady=(14, 6), sticky="w")
        self.region_box = ttk.Combobox(panel, width=26, state="readonly", font=FONT)
        self.region_box.grid(row=0, column=1, pady=(14, 6), sticky="ew")
        self.region_box.bind("<<ComboboxSelected>>", self._on_region_changed)

        ttk.Label(panel, text="显卡").grid(row=0, column=2, padx=(20, 8), pady=(14, 6), sticky="w")
        self.gpu_box = ttk.Combobox(panel, width=30, state="readonly", font=FONT)
        self.gpu_box.grid(row=0, column=3, padx=(0, 16), pady=(14, 6), sticky="ew")
        self.gpu_box.bind("<<ComboboxSelected>>", self._on_gpu_changed)

        # 参数行：六项等宽平铺
        params = tk.Frame(panel, bg=PANEL)
        params.grid(row=1, column=0, columnspan=4, padx=16, pady=(0, 12), sticky="ew")
        for idx in range(7):
            params.grid_columnconfigure(idx, weight=1, uniform="param")

        def cell(idx: int, label: str, factory) -> tk.Widget:
            box = tk.Frame(params, bg=PANEL)
            box.grid(row=0, column=idx, sticky="ew", padx=(0 if idx == 0 else 12, 0))
            ttk.Label(box, text=label, style="Unit.TLabel").pack(anchor="w")
            widget = factory(box)
            widget.pack(fill="x", pady=(5, 0))
            return widget

        def switch_factory(var: tk.StringVar):
            def make(parent: tk.Misc) -> ttk.Combobox:
                box = ttk.Combobox(
                    parent, textvariable=var, values=("是", "否"), state="readonly", font=FONT
                )
                box.bind("<<ComboboxSelected>>", self._on_toggle)
                return box

            return make

        self.interval_var = tk.StringVar(value=str(self.cfg.interval))
        cell(
            0,
            "刷新（秒）",
            lambda p: ttk.Spinbox(p, from_=5, to=3600, textvariable=self.interval_var, font=FONT),
        )

        self.min_idle_var = tk.StringVar(value=str(self.cfg.min_idle))
        cell(
            1,
            "阈值（卡）",
            lambda p: ttk.Spinbox(p, from_=1, to=8, textvariable=self.min_idle_var, font=FONT),
        )

        self.expand_var = tk.StringVar(
            value="" if self.cfg.min_expand_gb <= 0 else str(self.cfg.min_expand_gb)
        )
        cell(2, "可扩容 ≥（GB）", lambda p: ttk.Entry(p, textvariable=self.expand_var, font=FONT))

        self.sound_var = tk.StringVar(value="是" if self.cfg.notify.get("beep", True) else "否")
        self.popup_var = tk.StringVar(value="是" if self.cfg.notify.get("popup", True) else "否")
        self.push_var = tk.StringVar(value="是" if self.cfg.notify.get("pushplus", True) else "否")
        cell(3, "提示音", switch_factory(self.sound_var))
        cell(4, "弹窗", switch_factory(self.popup_var))
        cell(5, "PushPlus", switch_factory(self.push_var))

        self.machine_var = tk.StringVar(value=self.cfg.machine_id)
        cell(
            6,
            "机器ID（留空=不限）",
            lambda p: ttk.Entry(p, textvariable=self.machine_var, font=FONT),
        )

        # 按钮行：五个按钮等宽铺满，两端对齐
        actions = tk.Frame(panel, bg=PANEL)
        actions.grid(row=2, column=0, columnspan=4, padx=12, pady=(0, 14), sticky="ew")
        for idx in range(5):
            actions.grid_columnconfigure(idx, weight=1)

        ttk.Button(actions, text="登录", command=self._login).grid(
            row=0, column=0, sticky="ew", padx=4
        )
        self.run_btn = ttk.Button(
            actions, text="开始监控", style="Accent.TButton", command=self._toggle_run
        )
        self.run_btn.grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(actions, text="立即刷新", command=self._refresh_once).grid(
            row=0, column=2, sticky="ew", padx=4
        )
        ttk.Button(
            actions, text="打开算力市场", command=lambda: webbrowser.open(core.MARKET_URL)
        ).grid(row=0, column=3, sticky="ew", padx=4)
        ttk.Button(actions, text="测试提醒", command=self._test_notify).grid(
            row=0, column=4, sticky="ew", padx=4
        )

        # ---- 数字卡片 ----
        stats = tk.Frame(self.root, bg=BG)
        stats.pack(fill="x", padx=14)
        self.stat_values: dict[str, tk.Label] = {}
        for idx, (key, title) in enumerate(
            (("rentable", "可租机器"), ("idle", "空闲卡数"), ("total", "总卡数"), ("price", "最低价"))
        ):
            card = tk.Frame(stats, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
            card.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 10, 0))
            stats.grid_columnconfigure(idx, weight=1)
            tk.Label(card, text=title, bg=PANEL, fg=MUTED, font=FONT_SMALL).pack(
                anchor="w", padx=16, pady=(10, 0)
            )
            value = tk.Label(card, text="—", bg=PANEL, fg=ACCENT, font=FONT_NUM)
            value.pack(anchor="w", padx=16, pady=(2, 10))
            self.stat_values[key] = value

        # ---- 状态条 ----
        self.banner = tk.Label(
            self.root,
            text="准备就绪",
            bg=PANEL,
            fg=MUTED,
            font=("Microsoft YaHei UI", 14, "bold"),
            anchor="w",
            padx=14,
            pady=10,
        )
        self.banner.pack(fill="x", padx=14, pady=(10, 6))

        # ---- 机器列表 ----
        table_wrap = tk.Frame(self.root, bg=BG)
        table_wrap.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        columns = ("region", "machine", "idle", "cards", "status", "price", "expand", "cuda")
        self.tree = ttk.Treeview(
            table_wrap, columns=columns, show="headings", height=12, style="Treeview"
        )
        headings = {
            "region": ("机房", 150, "w"),
            "machine": ("机器ID", 200, "w"),
            "idle": ("空闲", 80, "center"),
            "cards": ("卡数", 80, "center"),
            "status": ("状态", 100, "center"),
            "price": ("元/时", 100, "e"),
            "expand": ("可扩容", 100, "e"),
            "cuda": ("CUDA", 90, "center"),
        }
        for col, (text, width, anchor) in headings.items():
            self.tree.heading(col, text=text)
            self.tree.column(
                col,
                width=int(width * self.scale),
                anchor=anchor,
                stretch=col in ("region", "machine"),
            )
        self.tree.tag_configure("free", background="#0F2E26", foreground="#6EE7B7")
        self.tree.tag_configure("busy", foreground="#C9D4DF")
        self.tree.pack(side="left", fill="both", expand=True)

        scroll = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)

        # ---- 状态栏 ----
        bottom = tk.Frame(self.root, bg=BG)
        bottom.pack(fill="x", padx=16, pady=(0, 10))
        self.status = tk.Label(bottom, text="", bg=BG, fg="#C9D4DF", font=FONT_SMALL, anchor="w")
        self.status.pack(side="left")
        self.source_label = tk.Label(bottom, text="", bg=BG, fg="#8FA0B3", font=FONT_SMALL, anchor="e")
        self.source_label.pack(side="right")

        self._build_overlay()

    # ------------------------------------------------------------------ 遮罩提醒
    def _build_overlay(self) -> None:
        """整窗覆盖的有卡提醒层，place 到整个客户区，不用时 place_forget。"""
        overlay = tk.Frame(self.root, bg=ALERT_BG)
        self.overlay = overlay
        self.overlay_widgets: list[tk.Widget] = [overlay]

        box = tk.Frame(overlay, bg=ALERT_BG)
        box.place(relx=0.5, rely=0.5, anchor="center")

        self.overlay_title = tk.Label(
            box,
            text="★★★ AutoDL 有卡了 ★★★",
            bg=ALERT_BG,
            fg="white",
            font=("Microsoft YaHei UI", 30, "bold"),
        )
        self.overlay_title.pack(pady=(0, 6))

        self.overlay_gpu = tk.Label(
            box, text="", bg=ALERT_BG, fg="#eafff2", font=("Microsoft YaHei UI", 16, "bold")
        )
        self.overlay_gpu.pack(pady=(0, 14))

        self.overlay_lines = tk.Label(
            box,
            text="",
            bg=ALERT_BG,
            fg="#eafff2",
            font=("Microsoft YaHei UI", 13),
            justify="center",
        )
        self.overlay_lines.pack(pady=(0, 26))

        btns = tk.Frame(box, bg=ALERT_BG)
        btns.pack()
        tk.Button(
            btns,
            text="去抢卡",
            command=self._open_market,
            relief="flat",
            bg="white",
            fg="#0b7a43",
            activebackground="#d8f5e3",
            font=("Microsoft YaHei UI", 14, "bold"),
            padx=28,
            pady=8,
        ).pack(side="left")
        tk.Button(
            btns,
            text="知道了",
            command=lambda: self._hide_overlay(manual=True),
            relief="flat",
            bg="#0b7a43",
            fg="white",
            activebackground="#096635",
            activeforeground="white",
            font=("Microsoft YaHei UI", 14),
            padx=24,
            pady=8,
        ).pack(side="left", padx=16)

        self.overlay_hint = tk.Label(
            box, text="", bg=ALERT_BG, fg="#c9f5db", font=("Microsoft YaHei UI", 9)
        )
        self.overlay_hint.pack(pady=(18, 0))

        for w in (
            overlay,
            box,
            self.overlay_title,
            self.overlay_gpu,
            self.overlay_lines,
            self.overlay_hint,
            btns,
        ):
            self.overlay_widgets.append(w)

    def _show_overlay(self, snap: Optional[core.Snapshot], test: bool = False) -> None:
        """把整个窗口盖成绿色大提醒；test=True 时是手动测试。"""
        if self.overlay is None or not self._popup_on():
            return
        if not test and time.monotonic() < self.overlay_suppress_until:
            return

        region = self.region.name if self.region else ""
        gpu = (snap.gpu_name if snap else self.gpu_name) or "未选显卡"
        self.overlay_title.configure(
            text="★★★ 测试提醒 ★★★" if test else "★★★ AutoDL 有卡了 ★★★"
        )
        self.overlay_gpu.configure(text=f"{gpu}   ·   {region or '未选区域'}")

        if test:
            lines = [
                "能看到这个覆盖提醒，说明弹窗是正常的。",
                "",
                f"{core.now_str('%H:%M:%S')} · 真实有卡时会显示台数、卡数和最低价",
            ]
        else:
            lines = [
                f"可租 {len(snap.rentable)} 台        空闲 {snap.idle} 卡 / 共 {snap.total} 卡",
                f"最低 ￥{snap.min_price:.2f}/时" if snap.min_price else "价格未知",
            ]
            if snap.rentable:
                lines.append(f"最便宜：{snap.rentable[0].label} 空闲 {snap.rentable[0].idle} 卡")
            if self.cfg.min_expand_gb > 0:
                lines.append(f"筛选：数据盘可扩容 ≥ {self.cfg.min_expand_gb} GB")
            lines.append(f"{core.now_str('%H:%M:%S')} · 点「去抢卡」直接打开算力市场")
        self.overlay_lines.configure(text="\n".join(lines))

        # 停留时长 = 刷新间隔：收起后下一轮刷新又会盖上来
        stay = max(3, int(self.cfg.interval))
        # 测试弹窗期间，别让下一轮刷新把它立刻收掉
        self.overlay_test_until = time.monotonic() + stay if test else 0.0

        # 窗口最小化时也要让它跳出来，否则「弹了但看不见」
        try:
            if self.root.state() == "iconic":
                self.root.deiconify()
            self.root.lift()
        except Exception:
            pass

        self.overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.overlay.lift()
        self.overlay_visible = True
        self.overlay_deadline = time.monotonic() + stay
        self._countdown_tick()
        self._overlay_blink(10)

        if self.overlay_hide_job is not None:
            try:
                self.root.after_cancel(self.overlay_hide_job)
            except Exception:
                pass
        self.overlay_hide_job = self.root.after(stay * 1000, self._hide_overlay)

    def _countdown_tick(self) -> None:
        """把「N 秒后自动收起」做成倒计时。"""
        if not self.overlay_visible or self.overlay is None:
            self.countdown_job = None
            return
        remain = max(0, int(round(self.overlay_deadline - time.monotonic())))
        self.overlay_hint.configure(
            text=f"还剩 {remain} 秒自动收起，也可点「知道了」"
        )
        if remain > 0:
            self.countdown_job = self.root.after(200, self._countdown_tick)
        else:
            self.countdown_job = None

    def _overlay_blink(self, remaining: int) -> None:
        if self.overlay is None or not self.overlay_visible:
            return
        color = ALERT_BG if remaining % 2 == 0 else ALERT_BG2
        for w in getattr(self, "overlay_widgets", []):
            try:
                w.configure(bg=color)
            except Exception:
                pass
        if remaining <= 0:
            for w in getattr(self, "overlay_widgets", []):
                try:
                    w.configure(bg=ALERT_BG)
                except Exception:
                    pass
            self.overlay_blink_job = None
            return
        self.overlay_blink_job = self.root.after(160, self._overlay_blink, remaining - 1)

    def _hide_overlay(self, manual: bool = False) -> None:
        if self.overlay is None:
            return
        self.overlay_visible = False
        self.overlay_test_until = 0.0
        # 只有手动点「知道了」才冷却；自动收起后下一轮要能立刻再盖上来
        if manual:
            # 只压住「这一下」，别把下一轮（最小 5s）也吞掉
            self.overlay_suppress_until = time.monotonic() + 2.0
        else:
            self.overlay_suppress_until = 0.0
        if self.overlay_blink_job is not None:
            try:
                self.root.after_cancel(self.overlay_blink_job)
            except Exception:
                pass
            self.overlay_blink_job = None
        if self.overlay_hide_job is not None:
            try:
                self.root.after_cancel(self.overlay_hide_job)
            except Exception:
                pass
            self.overlay_hide_job = None
        if self.countdown_job is not None:
            try:
                self.root.after_cancel(self.countdown_job)
            except Exception:
                pass
            self.countdown_job = None
        try:
            self.overlay.place_forget()
        except Exception:
            pass
        for w in getattr(self, "overlay_widgets", []):
            try:
                w.configure(bg=ALERT_BG)
            except Exception:
                pass

    # ------------------------------------------------------------------ 数据
    def _load_regions(self) -> None:
        self._set_status("正在读取区域列表 ...")

        def work() -> None:
            try:
                self._post("regions", self.client.regions())
            except Exception as exc:
                self._post("error", f"区域列表读取失败：{exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_regions(self, regions: list[core.Region]) -> None:
        self.regions = regions
        labels = [f"{r.name}（{r.data_center}）" for r in regions]
        self.region_box["values"] = labels

        target, _ = core.resolve_region(regions, self.cfg.region)
        self.region = target or (regions[0] if regions else None)
        if self.region:
            self.region_box.current(regions.index(self.region))
            self._load_stocks(self.region)
        self._clear_error()
        self._set_status(f"已读取 {len(regions)} 个区域")

        if not self.cfg.authorization:
            self._set_status("还没登录：点【登录】扫码后即可读取库存", WARN_COLOR)
            self.root.after(300, self._login_if_needed)
        elif not self.cfg.token_valid():
            self._set_status("登录已过期，请重新扫码", WARN_COLOR)
            self.root.after(300, self._login_if_needed)

    def _login_if_needed(self) -> None:
        """启动时：没有 token 或已过期，才弹登录；有效就直接用缓存。"""
        if self.cfg.source != "market":
            return
        if self.cfg.token_valid():
            return
        if self._login_prompted:
            return
        self._login_prompted = True
        self._login()

    def _load_stocks(self, region: core.Region) -> None:
        self._set_status(f"正在读取 {region.name} 的显卡列表 ...")
        self.gpu_box["values"] = []

        def work() -> None:
            try:
                stocks = self.client.gpu_stock(region)
                self._post("stocks", stocks)
            except Exception as exc:
                self._post("error", f"显卡列表读取失败：{exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_stocks(self, stocks: list[core.GpuStock]) -> None:
        self.stocks = stocks
        self.gpu_box["values"] = [s.gpu_type for s in stocks]

        target, _ = core.resolve_gpu(stocks, self.cfg.gpu)
        stock = target or (stocks[0] if stocks else None)
        if stock:
            self.gpu_box.current(stocks.index(stock))
            self.gpu_name = stock.gpu_type
            self._update_title()
        if target is None:
            self._set_status(f"没匹配到「{self.cfg.gpu}」，先默认选了 {self.gpu_name}，请确认", WARN_COLOR)
        else:
            self._set_status(f"共 {len(stocks)} 个型号，点【开始监控】开始盯")

        # 已经在监控中（换区域导致重载）：继续，不重置状态、也不用再点开始
        if self.running and self.gpu_name:
            self._fetch()
        elif self._resume_after_login and self.gpu_name and self._can_fetch():
            self._resume_after_login = False
            self._start()
        elif self.autostart and self.gpu_name and self._can_fetch():
            self._start()

    # ------------------------------------------------------------------ 事件
    def _can_fetch(self) -> bool:
        """market 口径需要 token；pro 口径不需要。"""
        return self.cfg.source != "market" or bool(self.cfg.authorization)

    def _cancel_timer(self) -> None:
        if self.timer_id is not None:
            try:
                self.root.after_cancel(self.timer_id)
            except Exception:
                pass
            self.timer_id = None

    def _on_region_changed(self, _event: Optional[tk.Event] = None) -> None:
        idx = self.region_box.current()
        if 0 <= idx < len(self.regions):
            self.region = self.regions[idx]
            # 运行中也只是换目标继续盯，不重新「开始监控」
            self._cancel_timer()
            self.gpu_name = ""
            self.snapshot = None
            for item in self.tree.get_children():
                self.tree.delete(item)
            self._load_stocks(self.region)

    def _on_gpu_changed(self, _event: Optional[tk.Event] = None) -> None:
        idx = self.gpu_box.current()
        if 0 <= idx < len(self.stocks):
            self.gpu_name = self.stocks[idx].gpu_type
        self._update_title()
        if self.running:
            # 换型号立即刷新一次，但保持运行状态
            self._cancel_timer()
            self._fetch()

    def _update_title(self, available: Optional[bool] = None) -> None:
        region = self.region.name if self.region else "未选区域"
        gpu = self.gpu_name or "未选显卡"
        prefix = "★★★ 有卡 ★★★  " if available else ""
        self.root.title(f"{prefix}AutoDL 显卡监控 — {region} · {gpu}")

    # ------------------------------------------------------------------ 刷新
    def _interval_value(self) -> int:
        """界面上的刷新秒数（最小 5），随时可改，改完下一轮就生效。"""
        try:
            value = int(self.interval_var.get())
        except (ValueError, tk.TclError):
            value = self.cfg.interval
        return max(5, value)

    def _read_controls(self) -> bool:
        try:
            interval = int(self.interval_var.get())
            min_idle = int(self.min_idle_var.get())
        except ValueError:
            messagebox.showwarning("参数不对", "刷新秒数和阈值都要填整数。")
            return False
        if interval < 5:
            interval = 5
            self.interval_var.set("5")
        self.cfg.interval = interval
        self.cfg.min_idle = max(1, min_idle)

        raw_expand = self.expand_var.get().strip()
        if raw_expand and not raw_expand.isdigit():
            messagebox.showwarning("参数不对", "「可扩容」要么留空，要么填整数 GB。")
            return False
        self.cfg.min_expand_gb = int(raw_expand) if raw_expand else 0
        self.cfg.machine_id = self.machine_var.get().strip()
        return True

    def _toggle_run(self) -> None:
        """同一个按钮：没跑就开监控，跑着就停。"""
        if self.running:
            self._stop()
        else:
            self._start()

    def _set_run_button(self, running: bool) -> None:
        self.run_btn.configure(
            text="停止监控" if running else "开始监控",
            style="TButton" if running else "Accent.TButton",
        )

    def _start(self) -> None:
        if self.region is None or not self.gpu_name:
            messagebox.showinfo("还没选好", "先把区域和显卡选上。")
            return
        if not self._read_controls():
            return
        if not self._can_fetch():
            messagebox.showwarning("还没登录", "list 页的数据要登录才能读，点【登录】扫一下码。")
            return

        self.cfg.region = self.region.name
        self.cfg.gpu = self.gpu_name
        self.cfg.save(self.cfg_path)

        self.state = core.AlertState()
        self.running = True
        self._set_run_button(True)
        self._set_dot("● 监控中", OK_COLOR)
        self._set_status("监控中 ...")
        self._tick()

    def _stop(self, silent: bool = False) -> None:
        if not self.running and silent:
            return
        self.running = False
        if self.timer_id is not None:
            try:
                self.root.after_cancel(self.timer_id)
            except Exception:
                pass
            self.timer_id = None
        self._hide_overlay()
        self.overlay_suppress_until = 0.0
        self._set_run_button(False)
        self._set_dot("● 已停止", MUTED)
        if not silent:
            self._truncate_log()
            self._set_status("已停止监控，monitor.log 已清空")

    def _truncate_log(self) -> None:
        """停止监控时清空 monitor.log，界面上的结果保留。"""
        path = getattr(self.logger, "path", None)
        if not path:
            return
        try:
            Path(path).write_text("", encoding="utf-8")
        except Exception:
            pass

    def _schedule(self, delay_ms: int) -> None:
        if not self.running:
            return
        if self.timer_id is not None:
            try:
                self.root.after_cancel(self.timer_id)
            except Exception:
                pass
        self.timer_id = self.root.after(max(1000, delay_ms), self._tick)

    def _refresh_once(self) -> None:
        if self.region is None or not self.gpu_name:
            return
        if not self._read_controls():
            return
        self._fetch()

    def _tick(self) -> None:
        if not self.running:
            return
        self._fetch()

    def _expand_value(self) -> int:
        """「可扩容」输入框：留空 = 不筛。"""
        raw = self.expand_var.get().strip()
        return int(raw) if raw.isdigit() else 0

    def _fetch(self) -> None:
        if self.fetching or self.region is None:
            return
        self.fetching = True
        region, gpu_name, cfg = self.region, self.gpu_name, self.cfg
        cfg.min_expand_gb = self._expand_value()

        def work() -> None:
            try:
                snap = core.build_snapshot(
                    self.client, region, cfg, gpu_name, machine_id=cfg.machine_id
                )
                self._post("snapshot", snap)
            except Exception as exc:
                self._post("error", f"{type(exc).__name__}: {exc}")
            finally:
                self.fetching = False

        threading.Thread(target=work, daemon=True).start()

    def _on_snapshot(self, snap: core.Snapshot) -> None:
        self.snapshot = snap
        self.state.checks += 1
        self.cfg.interval = self._interval_value()

        available = core.snapshot_available(snap, self.cfg)
        self._render(snap, available)

        # 只要这一轮有卡就提醒（不只在「从无到有」时提醒）
        if available:
            self._alert(snap)

        self.state.available = available
        self.logger.write(
            f"GUI {self.region.data_center if self.region else ''} {snap.gpu_name} "
            f"idle={snap.idle} total={snap.total} rentable={len(snap.rentable)} available={available}"
        )

        if self.running:
            self._schedule(max(5, self.cfg.interval) * 1000)

    # ------------------------------------------------------------------ 提醒
    def _alert(self, snap: core.Snapshot) -> None:
        title, body = core.build_alert(self.region, snap, self.cfg)  # type: ignore[arg-type]
        self.state.last_alert_at = time.monotonic()
        self.state.alerts_sent += 1
        self.logger.write(f"ALERT {title}")

        # 先弹窗、闪烁：推送要走网络（PushPlus 超时 10 秒），别让它卡住界面
        self._flash_banner()
        self._flash_taskbar()
        self._show_overlay(snap)

        threading.Thread(
            target=self._send_notify, args=(title, body), daemon=True
        ).start()

    def _send_notify(self, title: str, body: str) -> None:
        """声音 / 系统通知 / PushPlus，放到后台线程，避免阻塞界面。"""
        try:
            self.notifier.send(title, body, console=False)
        except Exception as exc:
            self.logger.write(f"NOTIFY_FAILED {exc}")

    def _flash_banner(self, remaining: int = 8) -> None:
        if self.blink_job is not None:
            try:
                self.root.after_cancel(self.blink_job)
            except Exception:
                pass
            self.blink_job = None
        self._banner_step(remaining, True)

    def _banner_step(self, remaining: int, on: bool) -> None:
        if remaining <= 0:
            self.banner.configure(bg=ALERT_BG, fg="white")
            self.blink_job = None
            return
        self.banner.configure(bg=ALERT_BG if on else ALERT_BG2, fg="white")
        self.blink_job = self.root.after(180, self._banner_step, remaining - 1, not on)

    def _flash_taskbar(self) -> None:
        """窗口在后台时也能看到任务栏闪烁。"""
        try:
            import ctypes
            from ctypes import wintypes

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("hwnd", wintypes.HWND),
                    ("dwFlags", wintypes.DWORD),
                    ("uCount", wintypes.UINT),
                    ("dwTimeout", wintypes.DWORD),
                ]

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x0000000F, 6, 0)  # ALL|TIMERNOFG
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception:
            pass

    def _popup_on(self) -> bool:
        return self.popup_var.get() == "是"

    def _on_toggle(self, _event: object = None) -> None:
        """提示音 / 弹窗 / PushPlus 下拉框，选完立即生效并写回配置。"""
        beep = self.sound_var.get() == "是"
        popup = self._popup_on()
        push = self.push_var.get() == "是"
        self.cfg.notify["beep"] = beep
        self.cfg.notify["popup"] = popup
        self.cfg.notify["pushplus"] = push
        # Notifier 内部是自己的一份副本，同步一下
        self.notifier.cfg["beep"] = beep
        self.notifier.cfg["toast"] = popup
        self.notifier.cfg["pushplus"] = push
        if not popup:
            self._hide_overlay()
        try:
            self.cfg.save(self.cfg_path)
        except Exception:
            pass
        self._set_status(
            f"提示音：{'开' if beep else '关'} · 弹窗：{'开' if popup else '关'}"
            f" · PushPlus：{'开' if push else '关'}"
        )

    def _test_notify(self) -> None:
        """发一条测试提醒：声音 / 系统通知 / PushPlus，并把覆盖层也弹一次。"""
        title = "AutoDL 监控测试"
        body = (
            f"区域：{self.region.name if self.region else '未选'}\n"
            f"显卡：{self.gpu_name or '未选'}\n"
            "看到这条就说明提醒渠道是通的。"
        )
        try:
            self.notifier.send(title, body, console=False)
        except Exception as exc:
            self._set_status(f"测试提醒发送失败：{exc}", ERR_COLOR)
            return
        if self._popup_on():
            self._show_overlay(self.snapshot, test=True)
            self._set_status("已发送测试提醒（声音 / 弹窗 / PushPlus）", OK_COLOR)
        else:
            self._set_status("已发送测试提醒（弹窗当前为「否」，覆盖层没弹）", OK_COLOR)

    def _open_market(self) -> None:
        webbrowser.open(core.MARKET_URL)

    def _render(self, snap: core.Snapshot, available: bool) -> None:
        is_market = snap.source == "market"

        # 只追踪某台机器时：找不到要明确说出来，别显示成「没卡」
        if snap.machine_id and not snap.machines:
            for item in self.tree.get_children():
                self.tree.delete(item)
            self.banner.configure(
                text=f"没找到机器 {snap.machine_id}：不在该区域，可能已下线或 ID 写错了",
                fg=WARN_COLOR,
                bg=PANEL,
            )
            self._set_dot("● 未找到机器", WARN_COLOR)
            self.source_label.configure(text="")
            self._update_title(False)
            return

        # 型号是跟着机器 ID 自动识别出来的，同步回下拉框
        if snap.machine_id and snap.gpu_name and snap.gpu_name != self.gpu_name:
            self.gpu_name = snap.gpu_name
            values = list(self.gpu_box["values"])
            if snap.gpu_name in values:
                self.gpu_box.current(values.index(snap.gpu_name))
            self._update_title()

        if is_market:
            self.stat_values["rentable"].configure(text=str(len(snap.rentable)))
            self.stat_values["price"].configure(text=f"￥{snap.min_price:.2f}" if snap.min_price else "—")
        else:
            self.stat_values["rentable"].configure(text="—")
            self.stat_values["price"].configure(text="—")
        self.stat_values["idle"].configure(text=str(snap.idle))
        self.stat_values["total"].configure(text=str(snap.total))

        if available:
            self.banner.configure(
                text=(
                    f"★★★ 有可租机器 ★★★   {snap.label}   空闲 {snap.idle} 卡 · "
                    + (f"机器 {snap.machine_id}" if snap.machine_id else f"{len(snap.rentable)} 台可租")
                ),
                fg="white",
                bg=ALERT_BG,
            )
            self._set_dot("● 有卡", ALERT_BG)
        else:
            self.banner.configure(
                text=f"暂无可租机器：{snap.label}"
                + (f"（机器 {snap.machine_id}）" if snap.machine_id else ""),
                fg="#C9D4DF",
                bg=PANEL,
            )
            self._set_dot("● 监控中" if self.running else "● 已停止", OK_COLOR if self.running else MUTED)
            if self.overlay_visible and time.monotonic() >= self.overlay_test_until:
                self._hide_overlay()
            self.overlay_suppress_until = 0.0  # 下次一有卡立刻再盖上来
        self._update_title(available)

        self.source_label.configure(
            text=f"已屏蔽 {snap.hidden} 台未上架" if snap.hidden else ""
        )

        for item in self.tree.get_children():
            self.tree.delete(item)
        for m in snap.machines[:300]:
            status = "可租" if m.has_free_slot else "已租完"
            values = (
                m.region_name or m.region_sign,
                m.machine_id,
                m.idle,
                m.gpu_number,
                status,
                f"￥{m.price:.2f}" if m.price else "-",
                f"{m.expand_gb} GB",
                m.cuda or "-",
            )
            self.tree.insert("", "end", values=values, tags=("free",) if m.has_free_slot else ("busy",))

        filter_note = ""
        if self.cfg.min_expand_gb > 0:
            filter_note = f" · 可扩容≥{self.cfg.min_expand_gb}GB（筛掉 {snap.filtered_out} 台）"

        self._set_status(
            f"第 {self.state.checks} 次检查 · {core.now_str('%H:%M:%S')} · 在架 {len(snap.machines)} 台{filter_note}"
            + (f" · 提醒 {self.state.alerts_sent} 次" if self.state.alerts_sent else "")
            + (f" · 异常 {self.state.errors} 次" if self.state.errors else "")
        )

    def _on_error(self, message: str) -> None:
        self.state.errors += 1
        self.logger.write(f"ERROR {message}")
        self._set_status(message, ERR_COLOR)
        self._set_dot("● 接口异常", ERR_COLOR)
        # 把原因固定显示在横幅上，别被下一轮「第 N 次检查」冲掉
        self.banner.configure(text=f"接口异常：{message}", fg=ERR_COLOR, bg=PANEL)

        # token 失效（过期/被踢）：清掉缓存，提示重新登录
        if "AuthorizeFailed" in message or "登录超时" in message:
            self.cfg.authorization = ""
            self.cfg.authorization_exp = 0
            try:
                self.cfg.save(self.cfg_path)
            except Exception:
                pass
            self.client = self._new_client()
            if not self._login_prompted:
                self._login_prompted = True
                self.root.after(300, self._login)
            return

        if self.running:
            self._schedule(max(5, self.cfg.interval) * 1000)

    # ------------------------------------------------------------------ 登录
    def _login(self) -> None:
        """直接开官网登录窗口：登录成功后自动读取并缓存，不再弹任何自己的窗口。"""
        if self._logging_in:
            self._set_status("正在等待登录 ...（关掉登录窗口可取消）")
            return
        if not core.find_browser():
            messagebox.showerror("没法登录", "没找到 Edge 或 Chrome。\n可以手动把 Authorization 填进 config.json。")
            return

        self._resume_after_login = self.running
        if self.running:
            self._stop(silent=True)

        self._logging_in = True
        self._login_cancel = False
        self._set_status("正在打开官网登录窗口 ...")
        threading.Thread(target=self._login_worker, daemon=True).start()

    def _login_worker(self) -> None:
        try:
            token = core.login_via_browser(
                timeout=600,
                on_status=lambda text: self._post("login_status", text),
                should_stop=lambda: self._login_cancel,
                profile_dir=DATA_DIR / "login_profile",
            )
        except core.AutoDLError as exc:
            self._post("login_failed", exc)
            return
        except Exception as exc:  # 兜底，别让线程静默死掉
            self._post("login_failed", core.AutoDLError("Unknown", str(exc)))
            return

        ok = core.verify_token(token)
        self._post("login_ok", (token, ok))

    def _on_login_status(self, text: str) -> None:
        self._set_status(text)

    def _on_login_ok(self, payload: tuple) -> None:
        token, ok = payload
        self._logging_in = False
        if not ok:
            self._set_status("登录态不可用，请重试", ERR_COLOR)
            messagebox.showerror("登录失败", "拿到的登录态不可用，请重试。")
            return

        self.cfg.set_token(token)
        self.cfg.save(self.cfg_path)
        self._login_prompted = False
        self.client = self._new_client()
        self._clear_error()
        exp = self.cfg.authorization_exp
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "未知"
        self._set_status(f"登录成功，已缓存到 {when}，正在重新读取数据 ...", OK_COLOR)
        self._load_regions()
        # 登录前本来在监控：等型号列表读回来后自动接着跑（见 _on_stocks）

    def _on_login_failed(self, exc: "core.AutoDLError") -> None:
        self._logging_in = False
        code = getattr(exc, "code", "")
        self.logger.write(f"LOGIN_FAILED {code} {exc}")
        if code == "Cancelled":
            self._set_status("已取消登录")
            return
        if code == "WindowClosed":
            self._set_status(str(exc))
            return
        if code == "BrowserFailed":
            self._set_status("浏览器起不来，登录窗口没打开", ERR_COLOR)
            tip = "" if core.is_admin() else "\n当前不是管理员，可以先试试右键「以管理员身份运行」。"
            messagebox.showerror(
                "没法打开登录窗口",
                f"{exc}\n\n常见原因：安全软件拦截，或浏览器被限制启动。{tip}",
            )
            return
        if code == "BlankPage":
            self._set_status("登录页一直空白", ERR_COLOR)
            tip = "" if core.is_admin() else "\n\n当前不是管理员：可以先右键「以管理员身份运行」再登录。"
            messagebox.showerror("登录页空白", f"{exc}{tip}")
            return
        if code == "NoBrowser":
            self._set_status("没找到浏览器，登录窗口打不开", ERR_COLOR)
            messagebox.showerror("没法登录", "没找到 Edge 或 Chrome。\n可以手动把 Authorization 填进 config.json。")
            return
        if code == "LoginTimeout":
            self._set_status("登录超时", ERR_COLOR)
            return
        self._set_status(f"登录失败：{exc}", ERR_COLOR)
        messagebox.showerror("登录失败", str(exc))

    def _clear_error(self) -> None:
        """把「接口异常」横幅复位，避免登录成功后还挂着旧报错。"""
        if str(self.banner.cget("text")).startswith("接口异常"):
            self.banner.configure(text="准备就绪", fg=MUTED, bg=PANEL)
            self._set_dot("● 监控中" if self.running else "● 已停止",
                          OK_COLOR if self.running else MUTED)

    def _set_status(self, text: str, color: str = MUTED) -> None:
        self.status.configure(text=text, fg=color)

    def _set_dot(self, text: str, color: str = MUTED) -> None:
        self.dot.configure(text=text, fg=color)

    def _on_close(self) -> None:
        self._login_cancel = True
        try:
            self.cfg.save(self.cfg_path)
        except Exception:
            pass
        self.root.destroy()


def main() -> int:
    enable_dpi_awareness()
    core.setup_console()
    autostart = any(arg in ("--autostart", "-a") for arg in sys.argv[1:])
    root = tk.Tk()
    try:
        App(root, CONFIG_PATH, autostart=autostart)
    except Exception as exc:
        messagebox.showerror("启动失败", f"{type(exc).__name__}: {exc}")
        return 1
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
