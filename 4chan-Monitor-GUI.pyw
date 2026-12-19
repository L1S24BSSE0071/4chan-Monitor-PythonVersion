#!/usr/bin/env pythonw
"""Tkinter front end for the 4chan Thread Monitor.

The monitor engine (4chan-Monitor.py) runs in a worker thread; every
widget update happens on the Tk main thread via an event queue.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import traceback
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from types import ModuleType
from typing import Optional

MONITOR_SCRIPT = Path(__file__).with_name("4chan-Monitor.py")

THEMES = {
    "light": {
        "background": "#f2f5f9",
        "surface": "#ffffff",
        "text": "#172033",
        "muted": "#667085",
        "accent": "#2563eb",
        "accent_active": "#1d4ed8",
        "accent_disabled": "#a9bde8",
        "border": "#dce3ed",
        "select_bg": "#dbeafe",
        "select_fg": "#1e3a8a",
    },
    "dark": {
        "background": "#161a23",
        "surface": "#202635",
        "text": "#e8ecf4",
        "muted": "#9aa5b8",
        "accent": "#3b82f6",
        "accent_active": "#2563eb",
        "accent_disabled": "#33507e",
        "border": "#39415a",
        "select_bg": "#274b8f",
        "select_fg": "#eaf1ff",
    },
}

STATUS_DOT_COLORS = {
    "stopped": "#98a2b3",
    "running": "#12b76a",
    "paused": "#f79009",
    "stopping": "#f79009",
    "error": "#f04438",
}


def settings_path() -> Path:
    """Per-user settings file (theme, options, last folder)."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home())
        return base / "4chanThreadMonitor" / "settings.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "4chan-thread-monitor" / "settings.json"


MAX_SETTINGS_BYTES = 64 * 1024
MAX_CYCLES = 100_000


def _valid_settings(data: object) -> dict:
    """Keep only known keys with sane types/values from settings.json."""
    if not isinstance(data, dict):
        return {}
    clean: dict = {}
    if data.get("theme") in THEMES:
        clean["theme"] = data["theme"]
    if isinstance(data.get("data_dir"), str) and len(data["data_dir"]) <= 1024:
        clean["data_dir"] = data["data_dir"]
    for key in ("check_updates", "use_archive", "auto_remove_dead", "notify_sound"):
        if isinstance(data.get(key), bool):
            clean[key] = data[key]
    for key, maximum in (("jitter_seconds", 60), ("retries", 10)):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= maximum:
            clean[key] = value
    rate = data.get("limit_rate")
    if isinstance(rate, str) and _valid_limit_rate(rate):
        clean["limit_rate"] = rate.strip()
    cycles = data.get("cycles")
    if isinstance(cycles, int) and not isinstance(cycles, bool):
        cycles = str(cycles)
    # Strict ASCII digits with a length cap: str.isdigit() also
    # accepts characters int() rejects ("\u00b2") and unbounded digit
    # strings, either of which crashed startup on corrupt settings.
    if (
        isinstance(cycles, str)
        and re.fullmatch(r"[0-9]{1,6}", cycles)
        and int(cycles) <= MAX_CYCLES
    ):
        clean["cycles"] = str(int(cycles))
    return clean


def _valid_limit_rate(rate: str) -> bool:
    """Mirror of the engine's gallery-dl --limit-rate validation."""
    if not rate.strip():
        return True  # blank = no cap
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([kKmMgG]?)", rate.strip())
    if not match:
        return False
    multiplier = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}
    effective = float(match.group(1)) * multiplier[match.group(2).lower()]
    return 1 <= effective <= 1_000_000_000


def load_settings() -> dict:
    try:
        path = settings_path()
        if path.stat().st_size > MAX_SETTINGS_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    try:
        return _valid_settings(data)
    except (ValueError, TypeError):
        return {}


def save_settings(data: dict) -> None:
    """Atomic settings write: a crash mid-save can't corrupt the file."""
    path = settings_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(_valid_settings(data), indent=2), encoding="utf-8")
        os.replace(tmp, path)


def enable_high_dpi() -> None:
    """Ask Windows for per-monitor DPI awareness before creating Tk."""
    if os.name != "nt":
        return
    with contextlib.suppress(Exception):
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()


class Tooltip:
    """Small hover tooltip for a widget (stdlib only)."""

    def __init__(self, widget: tk.Widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self.tip: Optional[tk.Toplevel] = None
        self._after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        self._after_id = self.widget.after(500, self._show)

    def _cancel(self) -> None:
        if self._after_id is not None:
            with contextlib.suppress(tk.TclError):
                self.widget.after_cancel(self._after_id)
            self._after_id = None

    def _show(self, _event=None) -> None:
        self._after_id = None
        if self.tip is not None:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        # Keep the tip on screen near the right/bottom edges.
        x = min(x, max(0, self.widget.winfo_screenwidth() - 320))
        y = min(y, max(0, self.widget.winfo_screenheight() - 60))
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(
            self.tip,
            text=self.text,
            background="#172033",
            foreground="#ffffff",
            font=("Segoe UI", 8),
            padx=8,
            pady=4,
        ).pack()

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


def _is_within(base: Path, path: Path) -> bool:
    """True when resolved ``path`` is ``base`` or inside it."""
    try:
        return path.resolve().is_relative_to(base.resolve())
    except (OSError, ValueError):
        return False


class QueueWriter:
    """stdout/stderr stand-in: forwards status lines to the GUI queue.

    Written to from the worker thread (and signal handlers), so all
    access to the partial-line buffer is lock-guarded.
    """

    def __init__(self, events: queue.Queue) -> None:
        self.events = events
        self.pending = ""
        self.last_fatal = ""
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        with self._lock:
            self.pending += text
            if len(self.pending) > 100_000:
                # A single endless line must not grow memory without bound.
                self.pending = self.pending[-100_000:]
            if "\n" in self.pending:
                lines = self.pending.split("\n")
                self.pending = lines.pop()
                for line in lines:
                    self._emit_status(line.rstrip("\r"))
        return len(text)

    def flush(self) -> None:
        with self._lock:
            if self.pending:
                self._emit_status(self.pending.rstrip("\r"))
                self.pending = ""

    def _emit_status(self, line: str) -> None:
        if "[FATAL]" in line:
            self.last_fatal = line.strip()
        if line.startswith(
            ("[STARTUP]", "[PAUSED]", "[RESUMED]", "[INTERRUPTED]", "[CYCLE]")
        ) or any(
            marker in line
            for marker in ("[FATAL]", "[OK]", "[FAILED]", "[BLOCKED]", " CYCLE:")
        ):
            self.events.put(("line", line))


def load_monitor_module(script: Path = MONITOR_SCRIPT) -> ModuleType:
    spec = importlib.util.spec_from_file_location("chan_monitor_core", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load monitor module from {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    stdout, stderr = sys.stdout, sys.stderr
    fallback_stdout = None
    fallback_stderr = None
    try:
        if stdout is None:
            fallback_stdout = io.StringIO()
            sys.stdout = fallback_stdout
        if stderr is None:
            fallback_stderr = io.StringIO()
            sys.stderr = fallback_stderr
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    finally:
        if fallback_stdout is not None:
            fallback_stdout.close()
            sys.stdout = stdout
        if fallback_stderr is not None:
            fallback_stderr.close()
            sys.stderr = stderr
    return module


def _spinbox_int(var: tk.StringVar, default: int, maximum: int) -> int:
    try:
        text = var.get().strip()
    except tk.TclError:
        return default
    if not re.fullmatch(r"[0-9]{1,6}", text):
        return default
    return max(0, min(maximum, int(text)))


class MonitorGUI:
    def __init__(
        self,
        root: tk.Tk,
        data_dir: Optional[Path] = None,
        monitor_module: Optional[ModuleType] = None,
    ) -> None:
        self.root = root
        self.events = queue.Queue()
        self.monitor = monitor_module or load_monitor_module()
        self.monitor.IS_TTY = False
        self.monitor.USE_COLOR = False
        self.worker: Optional[threading.Thread] = None
        self.active_directory: Optional[Path] = None
        self.downloaded_files = 0
        self.downloaded_bytes = 0
        self.downloaded_sizes: dict = {}
        self.settings = load_settings()
        self.theme_name = self.settings.get("theme", "light")
        if self.theme_name not in THEMES:
            self.theme_name = "light"
        self.stop_requested = False
        self.closing = False
        self.monitor_error: Optional[str] = None
        self.monitor_exit_code: Optional[int] = None
        self.monitor_error_saved = False
        self.owns_pause = False
        self.owns_stop = False

        saved_dir = self.settings.get("data_dir")
        self.data_dir = tk.StringVar(
            value=str(
                data_dir
                or (saved_dir if saved_dir and Path(saved_dir).is_dir() else None)
                or MONITOR_SCRIPT.parent.resolve()
            )
        )
        self.check_updates = tk.BooleanVar(
            value=bool(self.settings.get("check_updates", False))
        )
        self.use_archive = tk.BooleanVar(
            value=bool(self.settings.get("use_archive", True))
        )
        self.auto_remove_dead = tk.BooleanVar(
            value=bool(self.settings.get("auto_remove_dead", False))
        )
        self.notify_sound = tk.BooleanVar(
            value=bool(self.settings.get("notify_sound", False))
        )
        self.jitter_seconds = tk.StringVar(
            value=str(self.settings.get("jitter_seconds", 0))
        )
        self.retries = tk.StringVar(value=str(self.settings.get("retries", 3)))
        self.limit_rate = tk.StringVar(value=self.settings.get("limit_rate", ""))
        self.queue_filter = tk.StringVar()
        self.download_filter = tk.StringVar()
        self._queue_urls = {"normal": [], "priority": []}
        self._thread_status: dict = {}
        self._display_urls = {"normal": [], "priority": []}
        self._refresh_signature = None
        self._download_items: dict = {}
        self._downloads_placeholder = False
        self._resolved_parents: dict = {}
        self._detached_downloads: set = set()
        self.status = tk.StringVar(value="Stopped")
        self.stats_summary = tk.StringVar(value="")
        self.downloaded_files_label = tk.StringVar(value="No files yet")
        self.url = tk.StringVar()
        self.cycles = tk.StringVar(value=self.settings.get("cycles", "0"))
        self._url_placeholder = "Paste one or more thread URLs, then Add (Enter = normal queue)"
        self._url_placeholder_active = False

        root.title(f"4chan Thread Monitor v{self.monitor.VERSION}")
        screen_width = root.winfo_screenwidth()
        screen_height = root.winfo_screenheight()
        width = min(
            1100, max(320, screen_width - 24), max(700, int(screen_width * 0.9))
        )
        height = min(
            820, max(320, screen_height - 70), max(510, int(screen_height * 0.94))
        )
        root.geometry(f"{width}x{height}")
        root.minsize(min(700, screen_width - 24), min(500, screen_height - 80))
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.report_callback_exception = self._report_callback_exception
        self._configure_styles()
        self._build_ui()
        root.bind("<Configure>", self._on_resize)
        self._set_running(False)
        self.refresh_queues()
        self._set_wraplength(width)
        self._bind_shortcuts()
        self._show_url_placeholder()
        self._set_status(self.status.get(), "stopped")
        root.after(100, self._drain_events)
        root.after(1500, self._refresh_while_running)

    @property
    def running(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        self.colors = THEMES[self.theme_name]
        self.root.configure(background=self.colors["background"])
        style.configure("TFrame", background=self.colors["background"])
        style.configure("Card.TFrame", background=self.colors["surface"])
        style.configure(
            "TLabel",
            background=self.colors["background"],
            foreground=self.colors["text"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "Card.TLabel",
            background=self.colors["surface"],
            foreground=self.colors["text"],
        )
        style.configure(
            "Title.TLabel",
            background=self.colors["background"],
            foreground=self.colors["text"],
            font=("Segoe UI", 20, "bold"),
        )
        style.configure(
            "Section.TLabel",
            background=self.colors["surface"],
            foreground=self.colors["text"],
            font=("Segoe UI", 10, "bold"),
        )
        style.configure(
            "Muted.Card.TLabel",
            background=self.colors["surface"],
            foreground=self.colors["muted"],
        )
        style.configure(
            "Status.TLabel",
            background=self.colors["background"],
            foreground=self.colors["text"],
            font=("Segoe UI", 9, "bold"),
        )
        style.configure(
            "Primary.TButton",
            background=self.colors["accent"],
            foreground="#ffffff",
            padding=(14, 8),
            borderwidth=0,
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Primary.TButton",
            background=[
                ("disabled", self.colors["accent_disabled"]),
                ("active", self.colors["accent_active"]),
            ],
            foreground=[("disabled", "#f4f6fb"), ("!disabled", "#ffffff")],
        )
        style.configure(
            "Treeview",
            background=self.colors["surface"],
            fieldbackground=self.colors["surface"],
            foreground=self.colors["text"],
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background=self.colors["background"],
            foreground=self.colors["text"],
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Treeview",
            background=[("selected", self.colors["select_bg"])],
            foreground=[("selected", self.colors["select_fg"])],
        )
        style.configure("TButton", padding=(10, 7), font=("Segoe UI", 9))
        style.configure(
            "TEntry",
            padding=7,
            fieldbackground=self.colors["surface"],
            foreground=self.colors["text"],
        )
        style.configure(
            "TSpinbox",
            padding=5,
            fieldbackground=self.colors["surface"],
            foreground=self.colors["text"],
        )
        style.configure(
            "TCheckbutton",
            background=self.colors["surface"],
            foreground=self.colors["text"],
        )
        style.map(
            "TCheckbutton",
            background=[("active", self.colors["surface"])],
        )
    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=(10, 8))
        self.container = container
        container.pack(fill=tk.BOTH, expand=True)
        container.columnconfigure(1, weight=1)
        container.rowconfigure(3, weight=3)
        container.rowconfigure(6, weight=2)

        header = ttk.Frame(container)
        self.header_frame = header
        header.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))
        ttk.Label(
            header, text="4chan Thread Monitor", style="Title.TLabel"
        ).pack(side=tk.LEFT, anchor=tk.W)
        self.theme_button = ttk.Button(
            header,
            text="Dark mode" if self.theme_name == "light" else "Light mode",
            command=self.toggle_theme,
        )
        self.theme_button.pack(side=tk.RIGHT, anchor=tk.E)
        self.help_button = ttk.Button(
            header, text="Help (F1)", command=self.show_help
        )
        self.help_button.pack(side=tk.RIGHT, anchor=tk.E, padx=(0, 8))
        folder_card = ttk.Frame(
            container, style="Card.TFrame", padding=(10, 8)
        )
        self.folder_card = folder_card
        folder_card.grid(
            row=1, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )
        folder_card.columnconfigure(1, weight=1)
        ttk.Label(
            folder_card, text="Working folder", style="Section.TLabel"
        ).grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.directory_entry = ttk.Entry(
            folder_card, textvariable=self.data_dir
        )
        self.directory_entry.grid(row=0, column=1, sticky="ew")
        self.browse_button = ttk.Button(
            folder_card, text="Browse…", command=self._browse
        )
        self.browse_button.grid(row=0, column=2, padx=(8, 0))
        self.directory_entry.bind("<Return>", lambda _e: self.refresh_queues())
        self.directory_entry.bind("<FocusOut>", lambda _e: self.refresh_queues())

        options = ttk.Frame(
            container, style="Card.TFrame", padding=(10, 7)
        )
        self.options_frame = options
        options.grid(
            row=2, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )
        update_check = ttk.Checkbutton(
            options,
            text="Check gallery-dl updates",
            variable=self.check_updates,
        )
        update_check.grid(row=0, column=0, sticky="w")
        archive_check = ttk.Checkbutton(
            options,
            text="Archive fallback for dead threads",
            variable=self.use_archive,
        )
        self.archive_check = archive_check
        archive_check.grid(row=0, column=1, sticky="w", padx=(14, 0))
        self.cycles_label = ttk.Label(
            options,
            text="Cycles (0 = forever)",
            style="Muted.Card.TLabel",
        )
        self.cycles_label.grid(row=0, column=2, sticky="e", padx=(18, 8))
        self.cycles_entry = ttk.Spinbox(
            options, from_=0, to=MAX_CYCLES, width=8, textvariable=self.cycles
        )
        self.cycles_entry.grid(row=0, column=3, sticky="w")
        self.auto_remove_check = ttk.Checkbutton(
            options,
            text="Auto-remove dead",
            variable=self.auto_remove_dead,
        )
        self.auto_remove_check.grid(row=1, column=0, sticky="w", pady=(5, 0))
        self.notify_check = ttk.Checkbutton(
            options,
            text="Sound when done",
            variable=self.notify_sound,
        )
        self.notify_check.grid(row=1, column=1, sticky="w", padx=(14, 0), pady=(5, 0))
        ttk.Label(
            options, text="Jitter (s)", style="Muted.Card.TLabel"
        ).grid(row=1, column=2, sticky="e", padx=(18, 8), pady=(5, 0))
        self.jitter_entry = ttk.Spinbox(
            options, from_=0, to=60, width=5, textvariable=self.jitter_seconds
        )
        self.jitter_entry.grid(row=1, column=3, sticky="w", pady=(5, 0))
        self.retries_label = ttk.Label(
            options, text="Retries", style="Muted.Card.TLabel"
        )
        self.retries_label.grid(
            row=1, column=4, sticky="e", padx=(14, 8), pady=(5, 0)
        )
        self.retries_entry = ttk.Spinbox(
            options, from_=0, to=10, width=5, textvariable=self.retries
        )
        self.retries_entry.grid(row=1, column=5, sticky="w", pady=(5, 0))
        self.limit_rate_label = ttk.Label(
            options, text="Max speed", style="Muted.Card.TLabel"
        )
        self.limit_rate_label.grid(
            row=1, column=6, sticky="e", padx=(14, 8), pady=(5, 0)
        )
        self.limit_rate_entry = ttk.Entry(
            options, width=9, textvariable=self.limit_rate
        )
        self.limit_rate_entry.grid(row=1, column=7, sticky="w", pady=(5, 0))

        self.queue_frame = ttk.Frame(
            container, style="Card.TFrame", padding=(10, 8)
        )
        self.queue_frame.grid(
            row=3, column=0, columnspan=3, sticky="nsew", pady=(0, 10)
        )
        self.queue_frame.columnconfigure(0, weight=1)
        self.queue_frame.columnconfigure(1, weight=1)
        self.queue_frame.rowconfigure(2, weight=1)
        queue_header = ttk.Frame(self.queue_frame, style="Card.TFrame")
        self.queue_header = queue_header
        queue_header.grid(
            row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8)
        )
        ttk.Label(
            queue_header, text="Thread queues", style="Section.TLabel"
        ).pack(side=tk.LEFT)
        self.prune_button = ttk.Button(
            queue_header, text="Prune dead", command=self.prune_dead
        )
        self.prune_button.pack(side=tk.RIGHT)
        self.export_button = ttk.Button(
            queue_header, text="Export\u2026", command=self.export_queue
        )
        self.export_button.pack(side=tk.RIGHT, padx=(0, 6))
        self.import_button = ttk.Button(
            queue_header, text="Import\u2026", command=self.import_queue
        )
        self.import_button.pack(side=tk.RIGHT, padx=(0, 6))
        self.queue_filter_entry = ttk.Entry(
            queue_header, width=18, textvariable=self.queue_filter
        )
        self.queue_filter_entry.pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Label(
            queue_header, text="Filter", style="Muted.Card.TLabel"
        ).pack(side=tk.RIGHT, padx=(8, 4))
        self.queue_filter.trace_add("write", lambda *_a: self._render_queues())
        self.normal_count = tk.StringVar(value="0")
        self.priority_count = tk.StringVar(value="0")
        normal_header = ttk.Frame(self.queue_frame, style="Card.TFrame")
        normal_header.grid(row=1, column=0, sticky="ew", padx=(0, 8), pady=(0, 5))
        ttk.Label(
            normal_header, text="Normal", style="Card.TLabel"
        ).pack(side=tk.LEFT)
        ttk.Label(
            normal_header,
            textvariable=self.normal_count,
            style="Muted.Card.TLabel",
        ).pack(side=tk.RIGHT)
        priority_header = ttk.Frame(self.queue_frame, style="Card.TFrame")
        priority_header.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(0, 5))
        ttk.Label(
            priority_header, text="Priority", style="Card.TLabel"
        ).pack(side=tk.LEFT)
        ttk.Label(
            priority_header,
            textvariable=self.priority_count,
            style="Muted.Card.TLabel",
        ).pack(side=tk.RIGHT)

        self.normal_list = self._make_queue_list(self.queue_frame, 0)
        self.priority_list = self._make_queue_list(self.queue_frame, 1)
        self.remove_normal_button = ttk.Button(
            self.queue_frame,
            text="Remove selected",
            command=lambda: self.remove_selected("normal"),
        )
        self.remove_normal_button.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.remove_priority_button = ttk.Button(
            self.queue_frame,
            text="Remove selected",
            command=lambda: self.remove_selected("priority"),
        )
        self.remove_priority_button.grid(
            row=3, column=1, sticky="w", padx=(8, 0), pady=(8, 0)
        )
        self.open_normal_button = ttk.Button(
            self.queue_frame,
            text="Open in browser",
            command=lambda: self.open_selected_thread("normal"),
        )
        self.open_normal_button.grid(row=3, column=0, sticky="e", pady=(8, 0))
        self.open_priority_button = ttk.Button(
            self.queue_frame,
            text="Open in browser",
            command=lambda: self.open_selected_thread("priority"),
        )
        self.open_priority_button.grid(
            row=3, column=1, sticky="e", padx=(8, 0), pady=(8, 0)
        )

        add_frame = ttk.Frame(
            container, style="Card.TFrame", padding=(10, 7)
        )
        self.add_frame = add_frame
        add_frame.grid(
            row=4, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )
        add_frame.columnconfigure(0, weight=1)
        self.url_entry = ttk.Entry(add_frame, textvariable=self.url)
        self.url_entry.grid(
            row=0, column=0, sticky="ew", padx=(0, 8)
        )
        self.url_entry.bind(
            "<Return>", lambda _event: self.add_url("normal")
        )
        self.url_entry.bind("<FocusIn>", self._hide_url_placeholder)
        self.url_entry.bind("<FocusOut>", lambda _e: self._show_url_placeholder())
        self.add_normal_button = ttk.Button(
            add_frame,
            text="Add to normal",
            command=lambda: self.add_url("normal"),
        )
        self.add_normal_button.grid(row=0, column=1, padx=(0, 6))
        self.add_priority_button = ttk.Button(
            add_frame,
            text="Add to priority",
            command=lambda: self.add_url("priority"),
        )
        self.add_priority_button.grid(row=0, column=2)

        stats_card = ttk.Frame(
            container, style="Card.TFrame", padding=(10, 7)
        )
        self.stats_card = stats_card
        stats_card.grid(
            row=5, column=0, columnspan=3, sticky="ew", pady=(0, 10)
        )
        self.stats_label = ttk.Label(
            stats_card,
            textvariable=self.stats_summary,
            style="Muted.Card.TLabel",
        )
        self.stats_label.pack(side=tk.LEFT, anchor=tk.W)
        self.summary_button = ttk.Button(
            stats_card, text="Export summary\u2026", command=self.export_summary
        )
        self.summary_button.pack(side=tk.RIGHT)

        output_card = ttk.Frame(
            container, style="Card.TFrame", padding=(10, 8)
        )
        self.downloads_card = output_card
        output_card.grid(
            row=6, column=0, columnspan=3, sticky="nsew", pady=(0, 10)
        )
        output_card.columnconfigure(0, weight=1)
        output_card.rowconfigure(1, weight=1)
        downloads_header = ttk.Frame(output_card, style="Card.TFrame")
        downloads_header.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(
            downloads_header, text="Downloaded files", style="Section.TLabel"
        ).pack(side=tk.LEFT)
        ttk.Label(
            downloads_header,
            text="Actual size on disk",
            style="Muted.Card.TLabel",
        ).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Label(
            downloads_header,
            textvariable=self.downloaded_files_label,
            style="Muted.Card.TLabel",
        ).pack(side=tk.RIGHT)
        self.open_file_button = ttk.Button(
            downloads_header, text="Open selected", command=self._open_selected_file
        )
        self.open_file_button.pack(side=tk.RIGHT, padx=(0, 8))
        self.open_folder_button = ttk.Button(
            downloads_header, text="Open folder", command=self.open_downloads_folder
        )
        self.open_folder_button.pack(side=tk.RIGHT, padx=(0, 6))
        self.download_filter_entry = ttk.Entry(
            downloads_header, width=16, textvariable=self.download_filter
        )
        self.download_filter_entry.pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Label(
            downloads_header, text="Filter", style="Muted.Card.TLabel"
        ).pack(side=tk.RIGHT, padx=(8, 4))
        self.download_filter.trace_add(
            "write", lambda *_a: self._apply_download_filter()
        )
        files_frame = ttk.Frame(output_card, style="Card.TFrame")
        files_frame.grid(row=1, column=0, sticky="nsew")
        files_frame.rowconfigure(0, weight=1)
        files_frame.columnconfigure(0, weight=1)
        self.downloaded_files_view = ttk.Treeview(
            files_frame,
            columns=("path", "size"),
            show="headings",
            height=5,
            selectmode="browse",
        )
        self.downloaded_files_view.heading("path", text="File")
        self.downloaded_files_view.heading("size", text="Size")
        self.downloaded_files_view.column("path", width=700, minwidth=180, stretch=True)
        self.downloaded_files_view.column(
            "size", width=100, minwidth=80, stretch=False, anchor=tk.E
        )
        files_scrollbar = ttk.Scrollbar(
            files_frame, orient=tk.VERTICAL, command=self.downloaded_files_view.yview
        )
        files_horizontal_scrollbar = ttk.Scrollbar(
            files_frame,
            orient=tk.HORIZONTAL,
            command=self.downloaded_files_view.xview,
        )
        self.downloaded_files_view.configure(
            yscrollcommand=files_scrollbar.set,
            xscrollcommand=files_horizontal_scrollbar.set,
        )
        self.downloaded_files_view.grid(row=0, column=0, sticky="nsew")
        files_scrollbar.grid(row=0, column=1, sticky="ns")
        files_horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self.downloaded_files_view.bind(
            "<Double-Button-1>", self._double_click_file
        )
        self._show_downloads_placeholder()

        controls = ttk.Frame(container)
        controls.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.start_button = ttk.Button(
            controls,
            text="Start monitoring",
            style="Primary.TButton",
            command=self.start_monitor,
        )
        self.start_button.pack(side=tk.LEFT)
        self.pause_button = ttk.Button(
            controls, text="Pause", command=self.toggle_pause
        )
        self.pause_button.pack(side=tk.LEFT, padx=(8, 0))
        self.stop_button = ttk.Button(
            controls, text="Stop", command=self.stop_monitor
        )
        self.stop_button.pack(side=tk.LEFT, padx=(8, 0))
        self.refresh_button = ttk.Button(
            controls, text="Refresh queues", command=lambda: self.refresh_queues(force=True)
        )
        self.refresh_button.pack(side=tk.LEFT, padx=(8, 0))
        status_row = ttk.Frame(container)
        status_row.grid(row=7, column=0, columnspan=3, sticky="ew")
        status_row.columnconfigure(1, weight=1)
        self.status_dot = tk.Label(
            status_row,
            text="\u25cf",
            background=self.colors["background"],
            foreground=STATUS_DOT_COLORS["stopped"],
            font=("Segoe UI", 11),
        )
        self.status_dot.grid(row=0, column=0, sticky="nw", padx=(0, 6))
        self.status_label = ttk.Label(
            status_row,
            textvariable=self.status,
            style="Status.TLabel",
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=900,
        )
        self.status_label.grid(row=0, column=1, sticky="ew")
        self._tooltips = [
            Tooltip(self.start_button, "Start monitoring (Ctrl+Enter)"),
            Tooltip(self.pause_button, "Pause/resume after the current thread (Ctrl+P)"),
            Tooltip(self.stop_button, "Stop gracefully and save stats (Ctrl+.)"),
            Tooltip(self.refresh_button, "Reload queue files from disk (F5)"),
            Tooltip(self.browse_button, "Choose the folder holding the queue files"),
            Tooltip(self.add_normal_button, "Add URL(s) to the normal queue (Enter)"),
            Tooltip(self.add_priority_button, "Priority threads are checked first each cycle"),
            Tooltip(self.open_file_button, "Open the selected downloaded file"),
            Tooltip(self.theme_button, "Switch light/dark theme (remembered)"),
            Tooltip(
                self.cycles_entry,
                "0 = run forever until you stop it",
            ),
            Tooltip(self.help_button, "Keyboard shortcuts and about (F1)"),
            Tooltip(self.import_button, "Import URLs from a .txt/.json queue file (Ctrl+I)"),
            Tooltip(self.export_button, "Export both queues to a .txt/.json file (Ctrl+E)"),
            Tooltip(
                self.prune_button,
                "Delete threads marked dead/archived/unsupported from the queues",
            ),
            Tooltip(self.queue_filter_entry, "Show only queued threads matching this text"),
            Tooltip(
                self.auto_remove_check,
                "Off: dead threads stay in the queue, marked and skipped. "
                "On: they are deleted automatically",
            ),
            Tooltip(self.notify_check, "Play a sound when monitoring finishes"),
            Tooltip(
                self.jitter_entry,
                "Random extra delay (0 to this many seconds) between threads",
            ),
            Tooltip(self.retries_entry, "Retries per thread on transient errors"),
            Tooltip(
                self.limit_rate_entry,
                "Download speed cap, e.g. 500k or 2.5M. Blank = no cap",
            ),
            Tooltip(self.open_normal_button, "Open the selected thread in your browser (Ctrl+O)"),
            Tooltip(self.open_priority_button, "Open the selected thread in your browser (Ctrl+O)"),
            Tooltip(self.open_folder_button, "Open the working/downloads folder"),
            Tooltip(self.download_filter_entry, "Show only downloaded files matching this text"),
            Tooltip(self.summary_button, "Save lifetime stats + per-thread status as text"),
        ]

    def _make_queue_list(self, parent: ttk.Frame, column: int) -> tk.Listbox:
        frame = ttk.Frame(parent, style="Card.TFrame")
        frame.grid(
            row=2,
            column=column,
            sticky="nsew",
            padx=(0, 8) if column == 0 else (8, 0),
        )
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        listbox = tk.Listbox(
            frame,
            selectmode=tk.EXTENDED,
            height=5,
            activestyle="none",
            relief=tk.SOLID,
            borderwidth=1,
            highlightthickness=1,
            highlightbackground=self.colors["border"],
            highlightcolor=self.colors["accent"],
            background=self.colors["surface"],
            foreground=self.colors["text"],
            selectbackground=self.colors["select_bg"],
            selectforeground=self.colors["select_fg"],
            font=("Segoe UI", 9),
            exportselection=False,
        )
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=listbox.yview)
        horizontal_scrollbar = ttk.Scrollbar(
            frame, orient=tk.HORIZONTAL, command=listbox.xview
        )
        listbox.configure(
            yscrollcommand=scrollbar.set,
            xscrollcommand=horizontal_scrollbar.set,
        )
        listbox.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        return listbox

    # -- status, theme, settings, shortcuts -----------------------------

    def _set_status(self, message: str, state: str = "running") -> None:
        self.status.set(message)
        with contextlib.suppress(tk.TclError, AttributeError):
            self.status_dot.configure(
                foreground=STATUS_DOT_COLORS.get(state, STATUS_DOT_COLORS["stopped"])
            )

    def _persist_settings(self) -> None:
        self.settings.update(
            {
                "theme": self.theme_name,
                "data_dir": self.data_dir.get(),
                "check_updates": bool(self.check_updates.get()),
                "use_archive": bool(self.use_archive.get()),
                "auto_remove_dead": bool(self.auto_remove_dead.get()),
                "notify_sound": bool(self.notify_sound.get()),
            }
        )
        # Only persist numeric/rate fields that are currently valid.
        # Persisting a half-typed invalid value used to silently
        # rewrite it to a default - worst case cycles -> 0, which
        # means "run forever" on the next launch. Invalid entries
        # keep their last valid saved value instead; Start still
        # shows a validation dialog for them.
        for key, var, maximum in (
            ("jitter_seconds", self.jitter_seconds, 60),
            ("retries", self.retries, 10),
        ):
            text = var.get().strip()
            if re.fullmatch(r"[0-9]{1,6}", text) and int(text) <= maximum:
                self.settings[key] = int(text)
        cycles = self.cycles.get().strip()
        if re.fullmatch(r"[0-9]{1,6}", cycles) and int(cycles) <= MAX_CYCLES:
            self.settings["cycles"] = str(int(cycles))
        rate = self.limit_rate.get().strip()
        if _valid_limit_rate(rate):
            self.settings["limit_rate"] = rate
        save_settings(self.settings)

    def toggle_theme(self) -> None:
        self.theme_name = "dark" if self.theme_name == "light" else "light"
        self._configure_styles()
        for listbox in (self.normal_list, self.priority_list):
            listbox.configure(
                background=self.colors["surface"],
                foreground=self.colors["text"],
                selectbackground=self.colors["select_bg"],
                selectforeground=self.colors["select_fg"],
                highlightbackground=self.colors["border"],
                highlightcolor=self.colors["accent"],
            )
        self.status_dot.configure(background=self.colors["background"])
        self.theme_button.configure(
            text="Dark mode" if self.theme_name == "light" else "Light mode"
        )
        self.url_entry.configure(
            foreground=self.colors["muted"]
            if self._url_placeholder_active
            else self.colors["text"]
        )
        self._persist_settings()

    def _bind_shortcuts(self) -> None:
        def guarded(action):
            def handler(_event):
                # Ctrl+E/I/P etc. are text-editing keys inside
                # entries; don't pop dialogs while the user types.
                focus = self.root.focus_get()
                if focus is not None and focus.winfo_class() in (
                    "TEntry", "Entry", "TSpinbox", "Spinbox", "Text",
                ):
                    return None
                action()
                return "break"

            return handler

        # Start/stop/pause are not text-editing keys: they must work
        # even while focus is in an entry (e.g. right after typing
        # cycles). Only dialog-opening Ctrl+E/I stay guarded.
        self.root.bind("<Control-Return>", lambda _e: self.start_monitor())
        self.root.bind("<Control-p>", lambda _e: self.toggle_pause())
        self.root.bind("<Control-P>", lambda _e: self.toggle_pause())
        self.root.bind("<Control-period>", lambda _e: self.stop_monitor())
        self.root.bind("<F5>", lambda _e: self.refresh_queues(force=True))
        self.root.bind("<Control-l>", lambda _e: self.url_entry.focus_set())
        self.root.bind("<Control-L>", lambda _e: self.url_entry.focus_set())
        self.root.bind("<F1>", lambda _e: self.show_help())
        self.root.bind("<Control-i>", guarded(self.import_queue))
        self.root.bind("<Control-I>", guarded(self.import_queue))
        self.root.bind("<Control-e>", guarded(self.export_queue))
        self.root.bind("<Control-E>", guarded(self.export_queue))
        self.normal_list.bind(
            "<Double-Button-1>",
            lambda e: self._double_click_thread("normal", e),
        )
        self.priority_list.bind(
            "<Double-Button-1>",
            lambda e: self._double_click_thread("priority", e),
        )
        self.normal_list.bind(
            "<Control-o>", lambda _e: self.open_selected_thread("normal")
        )
        self.priority_list.bind(
            "<Control-o>", lambda _e: self.open_selected_thread("priority")
        )
        self.normal_list.bind(
            "<Delete>", lambda _e: self.remove_selected("normal")
        )
        self.priority_list.bind(
            "<Delete>", lambda _e: self.remove_selected("priority")
        )
        self.normal_list.bind("<Control-c>", lambda _e: self._copy_selection("normal"))
        self.priority_list.bind(
            "<Control-c>", lambda _e: self._copy_selection("priority")
        )

    def _selected_urls(self, queue_name: str) -> list:
        listbox = self.normal_list if queue_name == "normal" else self.priority_list
        display = self._display_urls[queue_name]
        return [display[i] for i in listbox.curselection() if i < len(display)]

    def _copy_selection(self, queue_name: str) -> str:
        selected = self._selected_urls(queue_name)
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(selected))
            self._set_status(
                f"Copied {len(selected)} URL{'s' if len(selected) != 1 else ''}",
                "running" if self.running else "stopped",
            )
        return "break"

    def _show_url_placeholder(self) -> None:
        if not self.url.get() and self.root.focus_get() is not self.url_entry:
            self._url_placeholder_active = True
            self.url.set(self._url_placeholder)
            self.url_entry.configure(foreground=self.colors["muted"])

    def _hide_url_placeholder(self, _event=None) -> None:
        if self._url_placeholder_active:
            self._url_placeholder_active = False
            self.url.set("")
            self.url_entry.configure(foreground=self.colors["text"])

    def _url_input(self) -> str:
        text = self.url.get()
        if self._url_placeholder_active:
            # Typing over a visible placeholder appends to it; keep only
            # what the user actually typed.
            if text.startswith(self._url_placeholder):
                return text[len(self._url_placeholder):]
            return text  # placeholder was replaced wholesale (e.g. paste)
        return text

    def _show_downloads_placeholder(self) -> None:
        if not self._download_items and not self._downloads_placeholder:
            self.downloaded_files_view.insert(
                "", tk.END, iid="placeholder",
                values=("No files downloaded yet this run", ""),
            )
            self._downloads_placeholder = True

    def _double_click_file(self, event) -> str:
        row = self.downloaded_files_view.identify_row(event.y)
        if not row or row == "placeholder":
            return "break"
        self.downloaded_files_view.selection_set(row)
        self._open_selected_file()
        return "break"

    def _open_selected_file(self) -> None:
        selection = self.downloaded_files_view.selection()
        if not selection or selection[0] == "placeholder":
            self._set_status(
                "Select a downloaded file first",
                "running" if self.running else "stopped",
            )
            return
        path = Path(self.downloaded_files_view.item(selection[0], "values")[0])
        if path.suffix.lower() in {
            ".exe", ".com", ".bat", ".cmd", ".vbs", ".js", ".jse",
            ".ps1", ".msi", ".scr", ".hta", ".lnk", ".jar",
        }:
            messagebox.showerror(
                "Refusing to open",
                "This looks like an executable or script, not downloaded "
                f"media, so it will not be opened:\n{path}",
            )
            return
        if not path.is_file():
            messagebox.showerror("File not found", f"This file no longer exists:\n{path}")
            return
        try:
            if os.name == "nt":
                os.startfile(path)  # noqa: S606 - user-selected local file
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError as error:
            messagebox.showerror("Could not open file", str(error))

    def _clear_downloaded_files(self) -> None:
        self.downloaded_files_view.delete(
            *self.downloaded_files_view.get_children()
        )
        self.downloaded_files = 0
        self.downloaded_bytes = 0
        self.downloaded_sizes = {}
        self._download_items = {}
        self._downloads_placeholder = False
        self._resolved_parents = {}
        self._detached_downloads = set()
        self.downloaded_files_label.set("No files yet")
        self._show_downloads_placeholder()

    def _format_file_size(self, size: int) -> str:
        return self.monitor.format_file_size(size)

    def _record_downloaded_file(self, line: str) -> None:
        text = line.strip().strip('"')
        # gallery-dl prefixes already-downloaded (skipped) files with "# ".
        if text.startswith("# "):
            text = text[2:].strip()
        if not text or text.startswith("["):
            return
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = (self.active_directory or Path.cwd()) / candidate
        try:
            # Resolve the parent once per folder (cached) instead of
            # realpath-ing every file; the containment check below
            # still rejects anything outside the working folder.
            parent_key = str(candidate.parent)
            resolved_parent = self._resolved_parents.get(parent_key)
            if resolved_parent is None:
                resolved_parent = candidate.parent.resolve(strict=True)
                if len(self._resolved_parents) < 1000:
                    self._resolved_parents[parent_key] = resolved_parent
            path = resolved_parent / candidate.name
            if candidate.is_symlink():
                path = candidate.resolve(strict=True)
            if not path.is_file():
                return
            # Only ever list files inside the working folder. A crafted
            # gallery-dl output line must not surface arbitrary local
            # files (which double-click would then open). The resolved
            # base is cached: resolving it per file dominated the cost
            # of recording large download batches.
            base_key = str(self.active_directory or Path.cwd())
            base = self._resolved_parents.get("base:" + base_key)
            if base is None:
                base = Path(base_key).resolve()
                self._resolved_parents["base:" + base_key] = base
            try:
                if not path.is_relative_to(base):
                    return
            except (OSError, ValueError):
                return
            size = path.stat().st_size
        except (OSError, ValueError):
            return

        display_path = str(path)
        if self._downloads_placeholder:
            self.downloaded_files_view.delete("placeholder")
            self._downloads_placeholder = False
        previous_size = self.downloaded_sizes.get(display_path)
        if previous_size is not None:
            # O(1) row lookup by path; the old code scanned every row
            # for every re-reported file (quadratic on big threads).
            self.downloaded_bytes += size - previous_size
            self.downloaded_sizes[display_path] = size
            item = self._download_items.get(display_path)
            if item is not None:
                self.downloaded_files_view.item(
                    item, values=(display_path, self._format_file_size(size))
                )
                self.downloaded_files_view.move(item, "", 0)
            else:
                # Row was evicted by the 200-row cap: re-insert it
                # (totals already counted this file once).
                item = self.downloaded_files_view.insert(
                    "", 0, values=(display_path, self._format_file_size(size))
                )
                self._download_items[display_path] = item
                while len(self._download_items) > 200:
                    oldest_path, evicted = next(
                        iter(self._download_items.items())
                    )
                    if oldest_path == display_path:
                        break
                    self._download_items.pop(oldest_path, None)
                    self._detached_downloads.discard(evicted)
                    with contextlib.suppress(tk.TclError):
                        self.downloaded_files_view.delete(evicted)
                self._apply_download_filter()
            self._update_downloaded_label()
            return

        item = self.downloaded_files_view.insert(
            "", 0, values=(display_path, self._format_file_size(size))
        )
        self._download_items[display_path] = item
        self.downloaded_sizes[display_path] = size
        self.downloaded_files += 1
        self.downloaded_bytes += size
        self._update_downloaded_label()
        # Cap total rows including filter-detached ones; counting
        # only attached children let a non-matching filter grow the
        # tree without bound.
        while len(self._download_items) > 200:
            oldest_path, evicted = next(iter(self._download_items.items()))
            self._download_items.pop(oldest_path, None)
            self._detached_downloads.discard(evicted)
            with contextlib.suppress(tk.TclError):
                self.downloaded_files_view.delete(evicted)
        while len(self.downloaded_sizes) > 5000:
            # Totals keep counting; only the per-file size cache is capped.
            self.downloaded_sizes.pop(next(iter(self.downloaded_sizes)))
        self._apply_download_filter()

    def _apply_download_filter(self) -> None:
        needle = self.download_filter.get().strip().lower()
        for display_path, item in list(self._download_items.items()):
            try:
                if not needle or needle in display_path.lower():
                    if item in self._detached_downloads:
                        self.downloaded_files_view.reattach(item, "", 0)
                        self._detached_downloads.discard(item)
                elif item not in self._detached_downloads:
                    self.downloaded_files_view.detach(item)
                    self._detached_downloads.add(item)
            except tk.TclError:
                self._download_items.pop(display_path, None)
                self._detached_downloads.discard(item)

    def _update_downloaded_label(self) -> None:
        if not self.downloaded_files:
            self.downloaded_files_label.set("No files yet")
            return
        self.downloaded_files_label.set(
            f"{self.downloaded_files} file"
            f"{'s' if self.downloaded_files != 1 else ''} this run"
            f" \u00b7 {self._format_file_size(self.downloaded_bytes)} total"
        )

    def _browse(self) -> None:
        selected = filedialog.askdirectory(
            initialdir=self.data_dir.get() or str(MONITOR_SCRIPT.parent)
        )
        if selected:
            self.data_dir.set(selected)
            self.refresh_queues()

    def _set_running(self, running: bool) -> None:
        state = tk.DISABLED if running else tk.NORMAL
        for control in (self.directory_entry, self.browse_button):
            control.configure(state=state)
        for control in self.options_frame.winfo_children():
            if isinstance(control, (ttk.Checkbutton, ttk.Spinbox, ttk.Entry)):
                control.configure(state=state)
        self.import_button.configure(state=state)
        self.prune_button.configure(state=state)
        self.start_button.configure(state=state)
        self.refresh_button.configure(state=state)
        self.pause_button.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.stop_button.configure(state=tk.NORMAL if running else tk.DISABLED)
        self._set_queue_controls(running)
        self.url_entry.configure(state=tk.NORMAL)
        self.add_normal_button.configure(state=tk.NORMAL)
        self.add_priority_button.configure(state=state)
        if not running:
            self.pause_button.configure(text="Pause")
            self.stop_button.configure(text="Stop")
            self.start_button.configure(text="Start monitoring")

    def _set_queue_controls(self, running: bool) -> None:
        # Lists stay enabled while running so they can be scrolled/copied;
        # only removal is locked (the engine owns the files then).
        state = tk.DISABLED if running else tk.NORMAL
        self.remove_normal_button.configure(state=state)
        self.remove_priority_button.configure(state=state)

    def _report_callback_exception(self, exception_type, error, tb) -> None:
        detail = "".join(traceback.format_exception(exception_type, error, tb))
        saved = self._save_runtime_error(detail)
        details = (
            f"Details saved to {self._error_log_path()}"
            if saved
            else "Could not save the error details to a file."
        )
        self._set_status(f"GUI error: {error}. {details}", "error")
        messagebox.showerror(
            "GUI error",
            f"{error}\n\n{details}",
            parent=self.root,
        )

    @staticmethod
    def _error_log_path() -> Path:
        return Path(__file__).with_suffix(".error.log")

    def _save_runtime_error(self, detail: str) -> bool:
        try:
            self._error_log_path().write_text(detail, encoding="utf-8")
        except OSError:
            return False
        return True

    def _queue_path(self, queue_name: str) -> Path:
        filename = (
            self.monitor.CFG.list_file
            if queue_name == "normal"
            else self.monitor.CFG.priority_box
        )
        directory = self.active_directory or Path(self.data_dir.get()).expanduser()
        return directory / Path(filename).name

    def _read_queue(self, queue_name: str):
        urls = self.monitor.read_urls(self._queue_path(queue_name))
        if urls is None:
            raise OSError(f"Could not read {self._queue_path(queue_name)}")
        return urls

    def _queue_signature(self, directory: Path):
        signature = []
        for name in (
            self.monitor.CFG.list_file.name,
            self.monitor.CFG.priority_box.name,
            self.monitor.CFG.stats_file.name,
            self.monitor.CFG.status_file.name,
        ):
            try:
                stat = (directory / name).stat()
                signature.append((name, stat.st_mtime_ns, stat.st_size))
            except OSError:
                signature.append((name, None, None))
        return tuple(signature)

    def refresh_queues(self, force: bool = False) -> None:
        directory = self.active_directory or Path(self.data_dir.get()).expanduser()
        if not directory.is_dir():
            self._queue_urls = {"normal": [], "priority": []}
            self._thread_status = {}
            self._render_queues()
            self._set_status(
                f"Working folder does not exist: {directory}", "error"
            )
            return
        signature = (str(directory), self._queue_signature(directory))
        if not force and signature == self._refresh_signature:
            return  # nothing on disk changed; skip re-reading/re-rendering
        if getattr(self, "_last_directory", None) not in (None, str(directory)):
            # Folder switch: selections belong to the old folder.
            self._hidden_selection = {"normal": set(), "priority": set()}
            for listbox in (self.normal_list, self.priority_list):
                listbox.selection_clear(0, tk.END)
            self._shown_urls = {"normal": [], "priority": []}
        self._last_directory = str(directory)
        try:
            normal = self._read_queue("normal")
            priority = self._read_queue("priority")
        except OSError as error:
            self._set_status(f"Queue read error: {error}", "error")
            return
        self._refresh_signature = signature
        self._queue_urls = {"normal": normal, "priority": priority}
        self._thread_status = self.monitor.load_thread_status(
            directory / self.monitor.CFG.status_file.name
        )
        self._render_queues()
        self._refresh_stats()
        if not self.running:
            hint = " | add a thread URL below to get started" if not (normal or priority) else ""
            self._set_status(
                f"Stopped | {len(priority)} priority, {len(normal)} normal{hint}",
                "stopped",
            )

    def monitor_status_entry(self, url: str):
        return self._thread_status.get(self.monitor.dedupe_key(url))

    def _render_queues(self) -> None:
        needle = self.queue_filter.get().strip().lower()
        for queue_name, listbox, count_var in (
            ("normal", self.normal_list, self.normal_count),
            ("priority", self.priority_list, self.priority_count),
        ):
            urls = self._queue_urls[queue_name]
            # Hidden-selection memory expires for threads no longer
            # in this queue, so a removed-then-re-added thread does
            # not resurrect auto-selected.
            memory = getattr(self, "_hidden_selection", None)
            if memory is not None:
                memory[queue_name] &= set(urls)
            dead = sum(
                1 for u in urls if self.monitor.is_terminal(self._thread_status, u)
            )
            count_var.set(
                f"{len(urls)} threads" + (f" ({dead} dead)" if dead else "")
            )
            shown = []
            texts = []
            for url in urls:
                entry = self.monitor_status_entry(url)
                suffix = self.monitor.status_suffix(entry)
                text = f"{url}  [{suffix}]" if suffix else url
                if not needle or needle in text.lower():
                    shown.append(url)
                    texts.append(text)
            self._display_urls[queue_name] = shown
            self._replace_list(listbox, texts, shown)

    def _refresh_stats(self) -> None:
        directory = self.active_directory or Path(self.data_dir.get()).expanduser()
        stats = self.monitor.load_stats_from(
            directory / self.monitor.CFG.stats_file.name
        )
        self.stats_summary.set(
            "Lifetime: "
            f"{stats['TOTAL_SESSIONS']} sessions | {stats['TOTAL_CYCLES']} cycles | "
            f"{stats['TOTAL_SUCCESS']} OK | {stats['TOTAL_404']} dead | "
            f"{stats['TOTAL_ARCHIVED']} archived | {stats['TOTAL_BLOCKED']} blocked | "
            f"{stats['TOTAL_FAILED']} failed | {stats['TOTAL_UNSUPPORTED']} unsupported"
        )

    def _replace_list(self, listbox: tk.Listbox, texts, urls) -> None:
        current = listbox.get(0, tk.END)
        if current == tuple(texts):
            return
        queue_name = "normal" if listbox is self.normal_list else "priority"
        previously_shown = getattr(self, "_shown_urls", {}).get(queue_name, [])
        selected_urls = {
            previously_shown[index]
            for index in listbox.curselection()
            if index < len(previously_shown)
        }
        # Remember selections hidden by the filter so clearing the
        # filter restores them; entries shown again leave the memory,
        # so a manual deselect is never undone.
        memory = getattr(self, "_hidden_selection", None)
        if memory is None:
            memory = self._hidden_selection = {"normal": set(), "priority": set()}
        shown_set = set(urls)
        selected_urls |= memory[queue_name] & shown_set
        memory[queue_name] = (memory[queue_name] | selected_urls) - shown_set
        try:
            top_fraction = listbox.yview()[0]
        except tk.TclError:
            top_fraction = 0.0
        listbox.delete(0, tk.END)
        if texts:
            # One Tcl call for the whole list instead of one per row.
            listbox.insert(tk.END, *texts)
        for index, url in enumerate(urls):
            if url in selected_urls:
                listbox.selection_set(index)
        if texts and top_fraction:
            listbox.yview_moveto(top_fraction)
        if not hasattr(self, "_shown_urls"):
            self._shown_urls = {}
        self._shown_urls[queue_name] = list(urls)

    def _refresh_while_running(self) -> None:
        try:
            if self.running:
                self.refresh_queues()
            self.root.after(1500, self._refresh_while_running)
        except tk.TclError:
            pass  # window is being destroyed

    @contextlib.contextmanager
    def _folder_lock(self):
        """Hold the engine instance lock for a queue mutation.

        Prevents GUI edits racing a CLI monitor using the same folder.
        Yields False (after telling the user) when another monitor
        holds the folder. Caller must not hold it while our own
        worker runs (guarded by ``self.running`` checks).
        """
        directory = self._working_directory()
        if not directory.is_dir():
            messagebox.showerror(
                "Invalid working folder",
                f"Folder does not exist:\n{directory}",
                parent=self.root,
            )
            yield False
            return
        with self.monitor.instance_lock(directory) as acquired:
            if not acquired:
                messagebox.showerror(
                    "Folder in use",
                    "Another monitor is already using this folder. "
                    "Stop it before editing the queues.",
                    parent=self.root,
                )
            yield acquired

    def _clear_status_marks(self, urls) -> bool:
        """Forget terminal marks for re-added/removed threads."""
        if not urls:
            return False
        directory = self._working_directory()
        status_path = directory / self.monitor.CFG.status_file.name
        status = self.monitor.load_thread_status(status_path)
        changed = False
        for url in urls:
            if status.pop(self.monitor.dedupe_key(url), None) is not None:
                changed = True
        if changed and not self.monitor.save_thread_status(
            status, status_path
        ):
            raise OSError(
                "Could not update thread status file; dead-thread "
                "marks may not have been cleared"
            )
        return changed

    def add_url(self, queue_name: str) -> None:
        parsed = self.monitor.parse_urls(self._url_input())
        if not parsed:
            messagebox.showerror(
                "Invalid URL",
                "Enter at least one valid 4chan thread URL.\n"
                "Example: https://boards.4chan.org/g/thread/123456789\n\n"
                "Other sites, board index pages and lookalike hosts are "
                "not accepted.",
            )
            return
        if queue_name == "normal" and self.running:
            # Drop-box is the designed channel while the engine runs.
            try:
                normal = self._read_queue("normal")
                priority = self._read_queue("priority")
                added, duplicates = self._add_to_drop_box(
                    parsed, normal, priority
                )
            except OSError as error:
                messagebox.showerror("Queue update failed", str(error))
                return
            self.url.set("")
            self._show_url_placeholder()
            self._set_status(
                f"Queued {added} for the next cycle"
                + (f" ({duplicates} already queued)" if duplicates else ""),
                "running",
            )
            return
        error = None
        with self._folder_lock() as acquired:
            if not acquired:
                return
            try:
                normal = self._read_queue("normal")
                priority = self._read_queue("priority")
                existing = normal if queue_name == "normal" else priority
                other = priority if queue_name == "normal" else normal
                _merged, added, duplicates = self.monitor.merge_url_lists(
                    existing + other, parsed
                )
                room = max(
                    0,
                    self.monitor.MAX_QUEUE_URLS
                    - len(normal)
                    - len(priority),
                )
                overflow = max(0, len(added) - room)
                added = added[:room]
                if added:
                    self._write_queue(queue_name, existing + added)
                # Re-adding a previously dead thread means recheck,
                # including one still queued (explicit user intent).
                cleared = self._clear_status_marks(added + duplicates)
            except OSError as exc:
                error = exc
        if error is not None:
            # Dialog after releasing the lock, so it can't block a
            # CLI monitor using the same folder.
            messagebox.showerror("Queue update failed", str(error))
            return
        self.url.set("")
        self._show_url_placeholder()
        self.refresh_queues(force=True)
        if added:
            notes = ""
            if duplicates:
                notes += f" ({len(duplicates)} already queued)"
            if overflow:
                notes += f" ({overflow} skipped, queue full)"
            self._set_status(
                f"Added {len(added)} to {queue_name} queue{notes}",
                "stopped",
            )
        elif overflow:
            self._set_status("Queue is full - nothing added", "error")
        elif cleared:
            self._set_status(
                "Already in a queue - dead mark cleared, will recheck",
                "stopped",
            )
        else:
            self._set_status("Already in a queue - nothing added", "stopped")

    def _add_to_drop_box(self, urls, normal, priority):
        if self.active_directory is None:
            raise OSError("Monitor working folder is unavailable")
        pending_path = self.active_directory / self.monitor.CFG.new_box.name
        pending = self.monitor.read_urls(pending_path)
        if pending is None:
            raise OSError(f"Could not read {pending_path}")
        _merged, added, duplicates = self.monitor.merge_url_lists(
            normal + priority + pending, urls
        )
        if added:
            content = "\n".join(pending + added) + "\n"
            self.monitor.atomic_write(pending_path, content)
        return len(added), len(duplicates)

    def remove_selected(self, queue_name: str) -> None:
        if self.running:
            self._set_status("Stop monitoring before removing threads", "running")
            return
        selected_urls = set(self._selected_urls(queue_name))
        if not selected_urls:
            return
        if not messagebox.askyesno(
            "Remove threads",
            f"Remove {len(selected_urls)} thread(s) from the {queue_name} queue?",
            parent=self.root,
        ):
            return
        error = None
        with self._folder_lock() as acquired:
            if not acquired:
                return
            try:
                urls = self._read_queue(queue_name)
                remaining = [url for url in urls if url not in selected_urls]
                self._write_queue(queue_name, remaining)
                # Removing a thread forgets its status, so re-adding
                # it later rechecks instead of inheriting a dead mark
                # - unless it is still queued in the other queue.
                other_name = (
                    "priority" if queue_name == "normal" else "normal"
                )
                still_queued = {
                    self.monitor.dedupe_key(u)
                    for u in self._read_queue(other_name)
                }
                self._clear_status_marks(
                    [
                        u
                        for u in sorted(selected_urls)
                        if self.monitor.dedupe_key(u) not in still_queued
                    ]
                )
            except OSError as exc:
                error = exc
        if error is not None:
            messagebox.showerror("Queue update failed", str(error))
            return
        self.refresh_queues(force=True)

    def _write_queue(self, queue_name: str, urls) -> None:
        content = "\n".join(urls) + ("\n" if urls else "")
        self.monitor.atomic_write(self._queue_path(queue_name), content)

    # -- help, import/export, prune, summary ----------------------------

    def show_help(self) -> None:
        messagebox.showinfo(
            "4chan Thread Monitor - help",
            f"Version {self.monitor.VERSION}\n\n"
            "Keyboard shortcuts:\n"
            "  Ctrl+Enter  Start monitoring\n"
            "  Ctrl+P      Pause / resume\n"
            "  Ctrl+.      Stop gracefully\n"
            "  F5          Refresh queues from disk\n"
            "  Ctrl+L      Focus the URL box\n"
            "  Ctrl+C      Copy selected thread URLs\n"
            "  Ctrl+O / double-click  Open selected thread in browser\n"
            "  Delete      Remove selected threads (asks first)\n"
            "  Ctrl+I      Import queue file\n"
            "  Ctrl+E      Export queues\n"
            "  F1          This help\n\n"
            "Dead threads are marked [dead] and skipped in later cycles; "
            "they stay in the queue until you Prune dead or enable "
            "Auto-remove dead threads. Per-thread status (last checked, "
            "new/total files) is kept in thread_status_4chan.json.",
            parent=self.root,
        )

    def _double_click_thread(self, queue_name: str, event) -> str:
        listbox = self.normal_list if queue_name == "normal" else self.priority_list
        index = listbox.nearest(event.y)
        bbox = listbox.bbox(index) if index >= 0 else None
        # Empty area below the last row: nearest() clamps to the last
        # row, which would open a thread the user didn't click.
        if bbox is None or not (bbox[1] <= event.y < bbox[1] + bbox[3]):
            return "break"
        listbox.selection_clear(0, tk.END)
        listbox.selection_set(index)
        return self.open_selected_thread(queue_name)

    def open_selected_thread(self, queue_name: str) -> str:
        selected = self._selected_urls(queue_name)
        if not selected:
            self._set_status(
                "Select a thread first",
                "running" if self.running else "stopped",
            )
            return "break"
        # URLs in the queues are validated genuine thread URLs.
        webbrowser.open(selected[0])
        return "break"

    def _working_directory(self) -> Path:
        return self.active_directory or Path(self.data_dir.get()).expanduser()

    def import_queue(self) -> None:
        if self.running:
            self._set_status("Stop monitoring before importing", "running")
            return
        path = filedialog.askopenfilename(
            title="Import queue file",
            filetypes=[("Queue files", "*.txt *.json"), ("All files", "*.*")],
        )
        if not path:
            return
        error = None
        with self._folder_lock() as acquired:
            if not acquired:
                return
            try:
                in_priority, in_normal, invalid, truncated = (
                    self.monitor.import_queue_file_split(Path(path))
                )
                normal = self._read_queue("normal")
                priority = self._read_queue("priority")
                _m, added_priority, dup_p = self.monitor.merge_url_lists(
                    priority + normal, in_priority
                )
                _m, added_normal, dup_n = self.monitor.merge_url_lists(
                    priority + normal + added_priority, in_normal
                )
                room = max(
                    0,
                    self.monitor.MAX_QUEUE_URLS
                    - len(priority)
                    - len(normal),
                )
                overflow = max(
                    0, len(added_priority) + len(added_normal) - room
                )
                added_priority = added_priority[:room]
                added_normal = added_normal[
                    : max(0, room - len(added_priority))
                ]
                added = added_priority + added_normal
                duplicates = dup_p + dup_n
                # Clear dead marks as each queue write lands (and for
                # already-queued duplicates: re-import = recheck), so
                # a partial failure can't strand a mark.
                self._clear_status_marks(duplicates)
                if added_priority:
                    self._write_queue(
                        "priority", priority + added_priority
                    )
                    self._clear_status_marks(added_priority)
                if added_normal:
                    self._write_queue("normal", normal + added_normal)
                    self._clear_status_marks(added_normal)
            except (OSError, ValueError) as exc:
                error = exc
        if error is not None:
            messagebox.showerror(
                "Import failed", str(error), parent=self.root
            )
            return
        self.refresh_queues(force=True)
        notes = ""
        if duplicates:
            notes += f" ({len(duplicates)} already queued)"
        if invalid:
            notes += f" ({invalid} invalid line(s) skipped)"
        if overflow:
            notes += f" ({overflow} skipped, queue full)"
        if truncated:
            notes += f" ({truncated} over the import cap)"
        self._set_status(
            f"Imported {len(added)} thread(s){notes}", "stopped"
        )

    def export_queue(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Export queues",
            defaultextension=".json",
            filetypes=[("JSON queue", "*.json"), ("Text queue", "*.txt")],
        )
        if not path:
            return
        directory = self._working_directory()
        if not directory.is_dir():
            messagebox.showerror(
                "Export failed",
                f"Working folder does not exist:\n{directory}",
                parent=self.root,
            )
            return
        try:
            self.monitor.export_queue_file(
                Path(path),
                self._read_queue("normal"),
                self._read_queue("priority"),
                directory=directory,
            )
        except OSError as error:
            messagebox.showerror("Export failed", str(error), parent=self.root)
            return
        self._set_status(
            f"Queues exported to {path}",
            "running" if self.running else "stopped",
        )

    def prune_dead(self) -> None:
        if self.running:
            self._set_status("Stop monitoring before pruning", "running")
            return
        directory = self._working_directory()
        status = self.monitor.load_thread_status(
            directory / self.monitor.CFG.status_file.name
        )
        try:
            queued = self._read_queue("normal") + self._read_queue("priority")
        except OSError as error:
            messagebox.showerror("Prune failed", str(error), parent=self.root)
            return
        dead = {
            self.monitor.dedupe_key(u)
            for u in queued
            if self.monitor.is_terminal(status, u)
        }
        if not dead:
            # Still clear stale marks for threads no longer queued.
            with self._folder_lock() as acquired:
                if not acquired:
                    return
                result = self.monitor.prune_dead_threads(directory)
            self.refresh_queues(force=True)
            if result < 0:
                messagebox.showerror(
                    "Prune failed",
                    "Prune could not complete (unreadable queue or "
                    "corrupt status file). Nothing was removed.",
                    parent=self.root,
                )
                return
            self._set_status("No dead threads in the queues to prune", "stopped")
            return
        if not messagebox.askyesno(
            "Prune dead threads",
            f"Remove {len(dead)} dead/archived/unsupported thread(s) "
            "from the queues?",
            parent=self.root,
        ):
            return
        with self._folder_lock() as acquired:
            if not acquired:
                return
            result = self.monitor.prune_dead_threads(directory)
        self.refresh_queues(force=True)
        if result < 0:
            messagebox.showerror(
                "Prune failed",
                "Prune could not complete (unreadable queue, corrupt "
                "status file, or a failed write). Dead marks were "
                "kept for threads still queued.",
                parent=self.root,
            )
            return
        self._set_status(f"Pruned {len(dead)} dead thread(s)", "stopped")

    def export_summary(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Export session summary",
            defaultextension=".txt",
            filetypes=[("Text summary", "*.txt")],
        )
        if not path:
            return
        directory = self._working_directory()
        if not directory.is_dir():
            messagebox.showerror(
                "Export failed",
                f"Working folder does not exist:\n{directory}",
                parent=self.root,
            )
            return
        if self.monitor.is_runtime_path(Path(path), directory):
            messagebox.showerror(
                "Export failed",
                "Refusing to overwrite the monitor's own file:\n" + path,
                parent=self.root,
            )
            return
        try:
            normal = self._read_queue("normal")
            priority = self._read_queue("priority")
        except OSError as error:
            messagebox.showerror("Export failed", str(error), parent=self.root)
            return
        summary = self.monitor.build_session_summary(
            self.monitor.load_stats_from(
                directory / self.monitor.CFG.stats_file.name
            ),
            normal,
            priority,
            self.monitor.load_thread_status(
                directory / self.monitor.CFG.status_file.name
            ),
        )
        try:
            self.monitor.atomic_write(Path(path), summary)
        except OSError as error:
            messagebox.showerror("Export failed", str(error), parent=self.root)
            return
        self._set_status(
            f"Summary exported to {path}",
            "running" if self.running else "stopped",
        )

    def open_downloads_folder(self) -> None:
        directory = self._working_directory()
        downloads = directory / "gallery-dl"
        target = downloads if downloads.is_dir() else directory
        try:
            if os.name == "nt":
                os.startfile(target)  # noqa: S606 - user's own folder
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except OSError as error:
            messagebox.showerror("Could not open folder", str(error), parent=self.root)


    def start_monitor(self) -> None:
        if self.running:
            return
        directory = Path(self.data_dir.get()).expanduser().resolve()
        if not directory.is_dir():
            messagebox.showerror("Invalid working folder", f"Folder does not exist:\n{directory}")
            return
        stop_file = directory / "stop_4chan.txt"
        if stop_file.exists():
            if not messagebox.askyesno(
                "Stop marker exists",
                "A stop marker from a previous run is still in this folder:\n"
                f"{stop_file}\n\nRemove it and start monitoring?",
                parent=self.root,
            ):
                return
            try:
                stop_file.unlink()
            except OSError as error:
                messagebox.showerror("Could not remove stop marker", str(error))
                return
        if not shutil.which("gallery-dl"):
            messagebox.showerror(
                "gallery-dl not found",
                "gallery-dl is not on your PATH, so downloads cannot run.\n\n"
                "Install it with:\n    pip install gallery-dl\n\n"
                "Then restart this app (or open a new terminal and check "
                "`gallery-dl --version`).",
                parent=self.root,
            )
            return
        try:
            queued = len(self._read_queue("normal")) + len(
                self._read_queue("priority")
            )
        except OSError:
            queued = -1
        if (
            queued == 0
            and not (directory / self.monitor.CFG.new_box.name).exists()
            and not messagebox.askyesno(
                "Queues are empty",
                "No threads are queued. The monitor will wait for URLs "
                "added to the normal queue.\n\nStart anyway?",
                parent=self.root,
            )
        ):
            self.url_entry.focus_set()
            return

        cycles_text = self.cycles.get().strip()
        if not re.fullmatch(r"[0-9]{1,6}", cycles_text) or int(cycles_text) > MAX_CYCLES:
            messagebox.showerror(
                "Invalid cycle count",
                f"Enter a whole number from 0 to {MAX_CYCLES}.",
                parent=self.root,
            )
            return
        cycles = int(cycles_text)
        self.cycles.set(str(cycles))
        for var, label, maximum in (
            (self.jitter_seconds, "Jitter", 60),
            (self.retries, "Retries", 10),
        ):
            text = var.get().strip()
            if not re.fullmatch(r"[0-9]{1,6}", text) or int(text) > maximum:
                messagebox.showerror(
                    f"Invalid {label.lower()}",
                    f"{label} must be a whole number from 0 to {maximum}.",
                    parent=self.root,
                )
                return
            var.set(str(int(text)))
        rate = self.limit_rate.get().strip()
        if rate and not self.monitor.validate_limit_rate(rate):
            messagebox.showerror(
                "Invalid max speed",
                "Enter a rate like 500k or 2.5M, or leave it blank for no cap.",
                parent=self.root,
            )
            return
        args = ["--loops", str(cycles), "--no-clear", "--no-pause"]
        if not self.check_updates.get():
            args.append("--no-update-check")
        if not self.use_archive.get():
            args.append("--no-archive")
        if self.auto_remove_dead.get():
            args.append("--auto-remove-dead")
        jitter = _spinbox_int(self.jitter_seconds, 0, 60)
        if jitter:
            args.extend(("--jitter", str(jitter)))
        args.extend(("--retries", str(_spinbox_int(self.retries, 3, 10))))
        if rate:
            args.extend(("--limit-rate", rate))
        args.extend(("--stop-file", str(stop_file)))

        self.stop_requested = False
        self.monitor_error = None
        self.monitor_exit_code = None
        self.monitor_error_saved = False
        self.owns_pause = False
        self.owns_stop = False
        self.active_directory = directory
        self.monitor.stop_event.clear()
        self.monitor.progress_callback = self._queue_progress
        self.monitor.download_output_callback = self._queue_download_output
        self._persist_settings()
        self._clear_downloaded_files()
        self._set_running(True)
        self.start_button.configure(text="Monitoring\u2026")
        self.pause_button.configure(
            text="Resume" if (directory / "pause_4chan.txt").exists() else "Pause"
        )
        self._set_status("Starting\u2026", "running")
        self.worker = threading.Thread(
            target=self._run_monitor, args=(args,), daemon=True
        )
        self.worker.start()

    def _run_monitor(self, args) -> None:
        writer = QueueWriter(self.events)
        return_code = None
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                return_code = self.monitor.main(
                    args, working_directory=self.active_directory
                )
            if return_code not in (None, 0, 130):
                detail = writer.last_fatal or f"Monitor exited with code {return_code}"
                self.monitor_error_saved = self._save_runtime_error(detail)
                self.events.put(("error", detail))
        except SystemExit as error:
            if error.code not in (None, 0):
                return_code = error.code if isinstance(error.code, int) else 1
                detail = writer.last_fatal or f"Monitor exited with code {return_code}"
                self.monitor_error_saved = self._save_runtime_error(detail)
                self.events.put(("error", detail))
        except Exception:  # worker boundary: report, never die silently
            detail = traceback.format_exc()
            self.monitor_error_saved = self._save_runtime_error(detail)
            self.events.put(("error", detail))
        finally:
            writer.flush()
            self.events.put(("exit", return_code))

    def _queue_progress(self, message: str, active: bool) -> None:
        self.events.put(("progress", (message, active)))

    def _queue_download_output(self, line: str, stream: str) -> None:
        self.events.put(("download_output", (line, stream)))

    def _on_resize(self, event) -> None:
        if event.widget is self.root:
            compact = event.height < 640
            very_compact = event.height < 560
            self.container.configure(
                padding=(6, 4) if very_compact else (8, 6) if compact else (10, 8)
            )
            card_padding = (6, 4) if compact else (10, 8)
            for card in (
                self.folder_card,
                self.options_frame,
                self.queue_frame,
                self.add_frame,
                self.stats_card,
                self.downloads_card,
            ):
                card.configure(padding=card_padding)
                card.grid_configure(pady=(0, 4) if compact else (0, 10))
            self.header_frame.grid_configure(
                pady=(0, 4) if compact else (0, 8)
            )
            # Keep the header and queue header (filter/import/export/
            # prune/theme/help) reachable even at minimum size. The
            # stats and downloads cards give up their space first:
            # without this the fixed cards starve the queue row and
            # the lists render unmapped/invisible on short windows.
            if event.height < 720:
                self.stats_card.grid_remove()
            else:
                self.stats_card.grid()
            if event.height < 720:
                self.downloads_card.grid_remove()
            else:
                self.downloads_card.grid()
            # Give the queues a fair share of a short window instead of
            # letting the downloads table (taller request) starve them.
            self.container.rowconfigure(3, weight=2 if very_compact else 3)
            self.container.rowconfigure(6, weight=1 if very_compact else 2)
            self.normal_list.configure(height=2 if very_compact else 3 if compact else 5)
            self.priority_list.configure(height=2 if very_compact else 3 if compact else 5)
            self.downloaded_files_view.configure(
                height=2 if very_compact else 3 if compact else 5
            )
            self.downloaded_files_view.column(
                "path", width=max(160, event.width - 190)
            )
            if event.width < 820:
                # Wrap retries + speed cap onto their own row rather
                # than squeezing the whole options card.
                self.retries_label.grid(
                    row=2, column=0, sticky="w", pady=(5, 0)
                )
                self.retries_entry.grid(
                    row=2, column=1, sticky="w", padx=(14, 0), pady=(5, 0)
                )
                self.limit_rate_label.grid(
                    row=2, column=2, sticky="e", padx=(18, 8), pady=(5, 0)
                )
                self.limit_rate_entry.grid(
                    row=2, column=3, sticky="w", pady=(5, 0)
                )
            else:
                self.retries_label.grid(
                    row=1, column=4, sticky="e", padx=(14, 8), pady=(5, 0)
                )
                self.retries_entry.grid(
                    row=1, column=5, sticky="w", pady=(5, 0)
                )
                self.limit_rate_label.grid(
                    row=1, column=6, sticky="e", padx=(14, 8), pady=(5, 0)
                )
                self.limit_rate_entry.grid(
                    row=1, column=7, sticky="w", pady=(5, 0)
                )
            self._set_wraplength(event.width)

    def _set_wraplength(self, width: int) -> None:
        self.status_label.configure(wraplength=max(280, width - 48))
        self.stats_label.configure(wraplength=max(280, width - 64))

    def toggle_pause(self) -> None:
        if not self.running or self.stop_requested or self.active_directory is None:
            return
        pause_file = self.active_directory / "pause_4chan.txt"
        try:
            if pause_file.exists():
                pause_file.unlink()
                self.owns_pause = False
                self.pause_button.configure(text="Pause")
                self._set_status("Resuming\u2026", "running")
            else:
                try:
                    pause_file.touch(exist_ok=False)
                    self.owns_pause = True
                except FileExistsError:
                    self.owns_pause = False  # created externally; just sync UI
                self.pause_button.configure(text="Resume")
                self._set_status("Pause requested\u2026", "paused")
        except OSError as error:
            messagebox.showerror("Pause control failed", str(error))

    def stop_monitor(self) -> bool:
        """Request a graceful stop. Returns False if the request failed."""
        if not self.running or self.active_directory is None:
            return False
        if self.stop_requested:
            return True
        try:
            (self.active_directory / "stop_4chan.txt").touch(exist_ok=False)
            self.owns_stop = True
        except FileExistsError:
            self.owns_stop = False  # someone else already requested a stop
        except OSError as error:
            messagebox.showerror("Stop request failed", str(error))
            return False
        self.stop_requested = True
        self.pause_button.configure(state=tk.DISABLED)
        self.stop_button.configure(state=tk.DISABLED)
        for control in (
            self.url_entry,
            self.add_normal_button,
            self.add_priority_button,
        ):
            control.configure(state=tk.DISABLED)
        self._set_status("Stopping gracefully\u2026", "stopping")
        return True

    def _drain_events(self) -> None:
        exited = False
        try:
            for _ in range(1000):
                try:
                    kind, value = self.events.get_nowait()
                except queue.Empty:
                    break
                if kind == "line":
                    if value.startswith("[PAUSED]"):
                        self._set_status("Paused - delete pause file or press Resume", "paused")
                    elif value.startswith("[RESUMED]"):
                        self._set_status("Running", "running")
                    elif value.startswith("[INTERRUPTED]"):
                        self._set_status("Stopping gracefully\u2026", "stopping")
                    elif "[FATAL]" in value:
                        self._set_status(value.strip(), "error")
                    elif "[OK]" in value:
                        self._set_status("Download complete", "running")
                    elif "[FAILED]" in value or "[BLOCKED]" in value:
                        self._set_status(value.strip(), "error")
                    elif value.startswith(("[CYCLE]", " CYCLE:")):
                        self._set_status("Starting cycle\u2026", "running")
                elif kind == "progress":
                    message, _active = value
                    self._set_status(self._progress_status(message), "running")
                elif kind == "download_output":
                    line, stream = value
                    if stream == "stdout":
                        self._record_downloaded_file(line)
                elif kind == "error":
                    self.monitor_error = value
                    summary = value.strip().splitlines()[-1] if value.strip() else "Unknown error"
                    self._set_status(f"Monitor error: {summary}", "error")
                elif kind == "exit":
                    self.monitor_exit_code = value
                    exited = True
        finally:
            if exited:
                self._monitor_exited()
            if not self.closing:
                with contextlib.suppress(tk.TclError):
                    self.root.after(100, self._drain_events)

    def _monitor_exited(self) -> None:
        self.worker = None
        if self.active_directory is not None:
            for name, owned in (
                ("pause_4chan.txt", self.owns_pause),
                ("stop_4chan.txt", self.owns_stop),
            ):
                if owned:
                    try:
                        (self.active_directory / name).unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        self._set_status(f"Could not remove {name}: {error}", "error")
        self.owns_pause = False
        self.owns_stop = False
        was_stopped_by_user = self.stop_requested
        self.stop_requested = False
        self.active_directory = None
        self.monitor.stop_event.clear()
        self.monitor.progress_callback = None
        self.monitor.download_output_callback = None
        self._set_running(False)
        self.refresh_queues()
        if self.closing:
            self.root.destroy()
            return
        if self.monitor_error:
            summary = self.monitor_error.strip().splitlines()[-1]
            self._set_status(f"Stopped after error: {summary}", "error")
            details = (
                f"Full details were saved to:\n{self._error_log_path()}"
                if self.monitor_error_saved
                else summary
            )
            messagebox.showerror(
                "Monitor stopped with an error",
                f"{summary}\n\n{details}",
                parent=self.root,
            )
        elif was_stopped_by_user:
            self._set_status("Stopped by user", "stopped")
        else:
            self._set_status("Stopped", "stopped")
        if (
            self.notify_sound.get()
            and not self.closing
            and not self.monitor_error
            and not was_stopped_by_user
            and self.monitor_exit_code in (None, 0)
        ):
            self.monitor.notify_completion()

    @staticmethod
    def _progress_status(message: str) -> str:
        if message.startswith("Downloading media: "):
            details = message[len("Downloading media: "):]
            _, separator, elapsed = details.partition(" (")
            label = "Downloading media…"
            if separator:
                label += f" ({elapsed.rstrip(')')})"
        elif message.startswith("Processing"):
            label = "Finalizing download…"
        else:
            return message
        return label

    def on_close(self) -> None:
        # Options/folder/cycles are remembered even when the user
        # closes without starting a run.
        with contextlib.suppress(tk.TclError):
            self._persist_settings()
        if self.worker is None:
            self.root.destroy()
            return
        if not self.worker.is_alive():
            self.closing = True
            self._monitor_exited()
            return
        # Only mark closing if the stop request succeeded; otherwise keep
        # the window open so the user sees the error and can retry.
        if messagebox.askyesno(
            "Monitor is running",
            "Stop monitoring and close the window?",
            parent=self.root,
        ) and self.stop_monitor():
            self.closing = True


def main() -> None:
    enable_high_dpi()
    root = None
    try:
        root = tk.Tk()
        MonitorGUI(root)
        root.mainloop()
    except Exception as error:  # last-resort startup error dialog
        details = traceback.format_exc()
        with contextlib.suppress(OSError):
            Path(__file__).with_suffix(".error.log").write_text(
                details, encoding="utf-8"
            )
        with contextlib.suppress(tk.TclError):
            if root is None:
                root = tk.Tk()
                root.withdraw()
            messagebox.showerror(
                "4chan Thread Monitor could not start",
                f"{error}\n\nDetails were saved beside the GUI as "
                f"{Path(__file__).with_suffix('.error.log').name}.",
                parent=root,
            )
    finally:
        if root is not None:
            with contextlib.suppress(tk.TclError):
                root.destroy()


if __name__ == "__main__":
    main()
