#!/usr/bin/env python3
"""Monitor 4chan threads and download new media with gallery-dl.

The GUI (4chan-Monitor-GUI.pyw) imports this module in-process, so the
public helpers here double as the shared engine for both front ends.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import locale
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Set

VERSION = "1.2.5"


@dataclass(frozen=True)
class Config:
    list_file: Path = Path("threads_4chan.txt")
    log_file: Path = Path("log_4chan.txt")
    new_box: Path = Path("new_4chan.txt")
    priority_box: Path = Path("priority_4chan.txt")
    pause_file: Path = Path("pause_4chan.txt")
    stats_file: Path = Path("stats_4chan.txt")
    fail_log: Path = Path("failures_4chan.txt")
    status_file: Path = Path("thread_status_4chan.json")
    max_retries: int = 3
    # Dead/archived/unsupported threads are marked and skipped by
    # default; only delete them from the queues when explicitly asked.
    auto_remove_dead: bool = False
    jitter_seconds: float = 0.0
    limit_rate: str = ""
    notify: bool = False
    base_thread_sleep: int = 8
    min_thread_sleep: int = 3
    max_thread_sleep: int = 15
    base_cycle_sleep: int = 30
    busy_cycle_sleep: int = 15
    idle_cycle_sleep: int = 60
    gallery_timeout: int = 600
    blocked_sleep: int = 300
    retry_sleep: int = 10
    sleep_request: str = "2.0"
    use_archive_fallback: bool = True


CFG = Config()

URL_RE = re.compile(r"^https?://[^\s/]+", re.IGNORECASE)
WS_RE = re.compile(r"\s+")
NOT_PRINTABLE_RE = re.compile(r"[^\x20-\x7E]+")
THREAD_RE = re.compile(
    r"^https?://boards\.4chan(?:nel)?\.org/([a-z0-9]{1,10})/thread/(\d{1,12})(?:[/?#]|$)",
    re.IGNORECASE,
)
# Resource caps: queue/settings/stats files are user-editable, so never
# let a corrupt or hostile file exhaust memory or wedge the UI.
MAX_QUEUE_URLS = 10_000
MAX_QUEUE_BYTES = 5 * 1024 * 1024
MAX_STATS_VALUE = 999_999_999
MAX_LOG_BYTES = 4 * 1024 * 1024
FAIL_LOG_MAX_BYTES = 1024 * 1024
MAX_STATUS_BYTES = 10 * 1024 * 1024
# Two queues can each hold MAX_QUEUE_URLS, so status marks for
# every queued thread need twice that headroom.
MAX_STATUS_ENTRIES = 2 * MAX_QUEUE_URLS
# gallery-dl --limit-rate values, e.g. 500k, 2.5M (verified against
# the gallery-dl man page; ranges like 800k-2M are not accepted here).
LIMIT_RATE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([kKmMgG]?)$")
MAX_CYCLES = 100_000
# Per-thread states persisted in thread_status_4chan.json. Terminal
# states are skipped in later cycles instead of being retried forever.
THREAD_STATES = ("waiting", "ok", "dead", "archived", "unsupported", "blocked", "error")
TERMINAL_STATES = frozenset({"dead", "archived", "unsupported"})
QUIET = False
DRY_RUN = False
FATAL_STOP = False

ARCHIVE_MAP = {
    "desuarchive.org": {
        "a", "aco", "an", "c", "co", "d", "fit", "g", "his", "int",
        "k", "m", "mlp", "mu", "q", "qa", "r9k", "tg", "trash", "vr", "wsg",
    },
    "arch.b4k.co": {"v", "vg", "vm", "vmg", "vp", "vrpg", "vst"},
    "4plebs.org": {"adv", "f", "hr", "mlpol", "mo", "o", "pol", "s4s", "sp", "trv", "tv", "x"},
    "warosu.org": {"3", "biz", "cgl", "ck", "diy", "fa", "ic", "jp", "lit", "sci", "vt"},
    "archive.palanq.win": {"e", "n", "news", "out", "p", "pw", "toy", "vip", "w", "wg", "wsr"},
    "thebarchive.com": {"b", "bant"},
    "archiveofsins.com": {"h", "hc", "hm", "i", "lgbt", "r", "s", "soc", "t", "u", "y"},
}

# Log-line patterns are anchored to the start of a line: gallery-dl
# prints downloaded file paths on stdout, and a path containing
# bracketed text must never be mistaken for an error log line. An
# optional leading timestamp is allowed because gallery-dl's
# output.log format is user-configurable; without it a timestamped
# format would make every dead/blocked thread classify as a plain
# error and retry forever.
_LOG_PREFIX = (
    r"^[ \t]*(?:\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}"
    r"(?:[.,]\d+)?[ \t]+)?"
)
THREAD_GONE_RE = re.compile(
    _LOG_PREFIX + r"\[(?!(?:downloader\b|download\]))[^\]]+\]\[error\]\s+(?:HttpError:\s*'?(?:404|410)\b|NotFoundError:)",
    re.I | re.M,
)
BLOCKED_RE = re.compile(_LOG_PREFIX + r"\[[^\]]+\]\[(?:error|warning)\]\s+(?:(?:HttpError:\s*)?'?(?:429|403)\b|ChallengeError:)", re.I | re.M)
EXTRACTOR_BLOCKED_RE = re.compile(
    _LOG_PREFIX + r"\[(?!(?:downloader\b|download\]))[^\]]+\]\[(?:error|warning)\]\s+(?:(?:HttpError:\s*)?'?(?:429|403)\b|ChallengeError:)",
    re.I | re.M,
)
# Very old gallery-dl releases said "No suitable extractor found".
UNSUPPORTED_RE = re.compile(_LOG_PREFIX + r"\[[^\]]+\]\[error\]\s+(?:Unsupported URL|No suitable extractor found)", re.I | re.M)
ERROR_LINE_RE = re.compile(_LOG_PREFIX + r"\[[^\]]+\]\[error\]", re.I | re.M)
FAILED_DL_RE = re.compile(_LOG_PREFIX + r"\[[^\]]+\]\[error\]\s+Failed to download", re.I | re.M)
DL_WARN_RE = re.compile(_LOG_PREFIX + r"\[downloader[^\]]*\]\[warning\]", re.I | re.M)
DL_404_WARN_RE = re.compile(_LOG_PREFIX + r"\[downloader[^\]]*\]\[warning\]\s+(?:HttpError:\s*)?'?(?:404|410)\b", re.I | re.M)
DL_404_ERR_RE = re.compile(_LOG_PREFIX + r"\[downloader[^\]]*\]\[error\]\s+(?:HttpError:\s*)?'?(?:404|410)\b", re.I | re.M)
FILE_GONE_RE = re.compile(
    _LOG_PREFIX + r"(?:\[[^\]]+\]\[warning\]|\[downloader[^\]]*\]\[error\])\s+(?:HttpError:\s*)?'?(?:404|410)\b",
    re.I | re.M,
)

COLORS = {
    "cyan": "\033[96m",
    "green": "\033[92m",
    "yellow": "\033[93m",
    "red": "\033[91m",
    "white": "\033[97m",
    "gray": "\033[90m",
    "reset": "\033[0m",
}
IS_TTY = bool(sys.stdout and sys.stdout.isatty())
SPINNER = "|/-\\"


def _enable_ansi() -> bool:
    if os.environ.get("NO_COLOR") or not IS_TTY:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
        except (OSError, AttributeError, ValueError):
            return False
    return True


USE_COLOR = _enable_ansi()


def cprint(msg: str = "", color: str = "white") -> None:
    if QUIET and color not in ("red", "yellow"):
        return
    if USE_COLOR:
        msg = f"{COLORS.get(color, '')}{msg}{COLORS['reset']}"
    stream = sys.stdout
    if stream is None:
        return
    try:
        stream.write(msg + "\n")
        stream.flush()
    except UnicodeEncodeError:
        # Legacy Windows consoles (cp1252) choke on emoji/CJK in paths.
        encoding = getattr(stream, "encoding", None) or "utf-8"
        with contextlib.suppress(BrokenPipeError, OSError, ValueError):
            stream.write(msg.encode(encoding, "replace").decode(encoding) + "\n")
            stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass


def press_any_key_to_exit() -> None:
    cprint("Press any key to exit...", "white")
    with contextlib.suppress(EOFError, OSError, KeyboardInterrupt):
        try:
            import msvcrt
            msvcrt.getch()
        except ImportError:
            input()


stop_event = threading.Event()
current_proc: Optional[subprocess.Popen] = None
stop_file: Optional[Path] = None
progress_callback: Optional[Callable[[str, bool], None]] = None
download_output_callback: Optional[Callable[[str, str], None]] = None


def report_progress(message: str, active: bool) -> None:
    # A broken UI callback must never kill a download in progress.
    if progress_callback is not None:
        with contextlib.suppress(Exception):
            progress_callback(message, active)


def report_download_output(line: str, stream: str) -> None:
    if download_output_callback is not None:
        with contextlib.suppress(Exception):
            download_output_callback(line, stream)


def format_file_size(size: int) -> str:
    """Human-readable byte size, e.g. ``1536`` -> ``1.5 KiB``."""
    value = float(max(0, size))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def merge_url_lists(existing: List[str], incoming: List[str]):
    """Merge ``incoming`` into ``existing`` preserving order.

    Returns ``(merged, added, duplicates)`` where ``added``/``duplicates``
    are the incoming URLs that were new / already known (thread identity
    is board + thread id, so slug/fragment variants count as duplicates).
    """
    known = {dedupe_key(u) for u in existing}
    merged = list(existing)
    added: List[str] = []
    duplicates: List[str] = []
    for url in incoming:
        key = dedupe_key(url)
        if key in known:
            duplicates.append(url)
        else:
            known.add(key)
            merged.append(url)
            added.append(url)
    return merged, added, duplicates


def validate_limit_rate(rate: str) -> bool:
    """True for gallery-dl --limit-rate values like ``500k``/``2.5M``.

    Zero and absurd magnitudes are rejected: gallery-dl would either
    error on every thread or the cap would be meaningless.
    """
    if not rate:
        return False
    match = LIMIT_RATE_RE.match(rate.strip())
    if not match:
        return False
    # Judge the effective rate, not the bare number: 100000G is
    # absurd, 100001 (bytes/s) is fine, 0.0001k is under 1 B/s.
    multiplier = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}
    effective = float(match.group(1)) * multiplier[match.group(2).lower()]
    return 1 <= effective <= 1_000_000_000


def jittered(seconds: float) -> float:
    """``seconds`` plus a random 0..jitter delay (spreads requests out)."""
    if CFG.jitter_seconds > 0 and seconds > 0:
        return seconds + random.uniform(0, CFG.jitter_seconds)
    return seconds


def gallery_dl_command(url: str) -> List[str]:
    """The exact gallery-dl argv used for ``url`` (also shown in dry-run)."""
    cmd = ["gallery-dl", "--sleep-request", CFG.sleep_request]
    if CFG.limit_rate:
        cmd += ["--limit-rate", CFG.limit_rate]
    cmd += ["--", url]
    return cmd


def count_downloaded_files(out: str) -> tuple:
    """``(new, skipped)`` file counts from gallery-dl stdout lines.

    gallery-dl prints one path per downloaded file and prefixes
    already-downloaded (skipped) files with ``# ``; log lines start
    with ``[``.
    """
    new = skipped = 0
    for line in out.splitlines():
        text = line.strip().strip('"')
        if not text or text.startswith("["):
            continue
        if re.match(r"(?i)(warning|error):", text):
            continue
        is_skipped = text.startswith("# ")
        if is_skipped:
            text = text[2:].strip()
        # Only path-like lines count: postprocessor/other chatter on
        # stdout must not inflate file counts (or veto dead-marking).
        if not re.search(
            r"(?:[/\\][^/\\]+|\.(?:jpe?g|png|gif|webp|webm|mp4|mov|"
            r"mkv|zip|json|txt|pdf|mp3|wav|flac|ogg|avif|bmp|tiff?|svg))$",
            text,
            re.I,
        ):
            continue
        if is_skipped:
            skipped += 1
        else:
            new += 1
    return new, skipped


def notify_completion() -> None:
    """Best-effort completion sound; never raises, no-op if unsupported."""
    with contextlib.suppress(Exception):
        if os.name == "nt":
            import winsound

            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        elif sys.stdout is not None:
            sys.stdout.write("\a")
            sys.stdout.flush()


def stop_requested() -> bool:
    if stop_file is not None and stop_file.exists():
        stop_event.set()
    return stop_event.is_set()


def interruptible_sleep(seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stop_requested():
            return True
        time.sleep(min(0.2, max(0.0, end - time.monotonic())))
    return stop_requested()


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=True,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        with contextlib.suppress(OSError):
            proc.kill()


def atomic_write(path: Path, content: str) -> None:
    # Writing through a symlinked queue/status file must update the
    # target, not silently replace the link with a regular file.
    if path.is_symlink():
        try:
            path = path.resolve()
        except RuntimeError as error:  # symlink loop
            raise OSError(str(error)) from error
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        with contextlib.suppress(OSError):
            # mkstemp creates 0600; keep the replaced file's mode.
            os.chmod(tmp, path.stat().st_mode & 0o777)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def safe_write(path: Path, content: str) -> bool:
    try:
        atomic_write(path, content)
        return True
    except OSError as e:
        cprint(f"[WARN] Could not write {path}: {e}", "yellow")
        return False


def cleanup_stale_temp() -> None:
    err_file = CFG.log_file.with_name(CFG.log_file.name + ".err")
    dirs = {
        p.parent
        for p in (CFG.list_file, CFG.log_file, CFG.new_box, CFG.priority_box, CFG.pause_file, CFG.stats_file, CFG.fail_log, CFG.status_file)
    }
    cutoff = time.time() - 3600
    temp_files = []
    for d in dirs:
        if not d.exists():
            continue
        for p in d.glob(".*_4chan.*.tmp"):
            # Never delete a temp another process may still be writing.
            with contextlib.suppress(OSError):
                if p.stat().st_mtime < cutoff:
                    temp_files.append(p)
    for p in (*temp_files, err_file):
        with contextlib.suppress(OSError):
            p.unlink()


def dedupe_key(url: str) -> str:
    m = THREAD_RE.match(url)
    if m:
        return f"{m.group(1).lower()}/{int(m.group(2))}"
    return url.split("#", 1)[0].rstrip("/").lower()


def archive_urls_for(url: str) -> List[str]:
    m = THREAD_RE.match(url)
    if not m:
        return []
    board, tid = m.group(1).lower(), str(int(m.group(2)))
    urls: List[str] = []
    for host, boards in ARCHIVE_MAP.items():
        if board in boards:
            urls.append(f"https://{host}/{board}/thread/{tid}")
    urls.append(f"https://archived.moe/{board}/thread/{tid}")
    return urls


def _extract_urls(line: str) -> List[str]:
    """Every genuine thread URL on one line (paste may hold several)."""
    cleaned = NOT_PRINTABLE_RE.sub("", WS_RE.sub(" ", line))
    for char in ('"', "'", "<", ">", "`"):
        cleaned = cleaned.replace(char, " ")
    urls: List[str] = []
    for token in cleaned.split():
        if token.startswith("#"):
            break  # trailing comment
        # Strip sentence punctuation pasted around a link, e.g. "(https://.../123)."
        candidate = token.lstrip("([{").rstrip(").,;:!?]}")
        match = THREAD_RE.match(candidate)
        if not match:
            # Only genuine 4chan thread URLs are accepted. This rejects
            # lookalike hosts, embedded credentials, non-4chan URLs and
            # anything that could smuggle options into gallery-dl.
            continue
        board = match.group(1).lower()
        if int(match.group(2)) == 0:
            continue
        tid = str(int(match.group(2)))  # 000123 is thread 123
        urls.append(f"https://boards.4chan.org/{board}/thread/{tid}")
    return urls


def _extract_url(line: str) -> Optional[str]:
    urls = _extract_urls(line)
    return urls[0] if urls else None


def _parse_urls_capped(text: str):
    """``(urls, truncated)``: unique URLs up to the queue cap, plus
    how many further unique URLs the cap dropped (so import can
    report them instead of silently losing threads)."""
    seen: Set[str] = set()
    out: List[str] = []
    truncated = 0
    for line in text.splitlines():
        for cleaned in _extract_urls(line):
            key = dedupe_key(cleaned)
            if key not in seen:
                seen.add(key)
                if len(out) < MAX_QUEUE_URLS:
                    out.append(cleaned)
                else:
                    truncated += 1
    return out, truncated


def parse_urls(text: str) -> List[str]:
    return _parse_urls_capped(text)[0]


def _decode_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8-sig", errors="ignore")


def read_urls(path: Path) -> Optional[List[str]]:
    try:
        if path.stat().st_size > MAX_QUEUE_BYTES:
            return None
        return parse_urls(_decode_bytes(path.read_bytes()))
    except FileNotFoundError:
        return []
    except OSError:
        return None


def check_gallery_dl() -> str:
    """Return the gallery-dl version string or raise RuntimeError."""
    cprint("[STARTUP] Checking gallery-dl...", "white")
    if not shutil.which("gallery-dl"):
        raise RuntimeError(
            "gallery-dl not found in PATH. Install it with: pip install gallery-dl "
            "(then check `gallery-dl --version` works in a new terminal)"
        )
    try:
        r = subprocess.run(
            ["gallery-dl", "--version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        ver = (r.stdout or r.stderr or "").strip()
        if r.returncode != 0 or not ver:
            raise RuntimeError(ver or f"exit code {r.returncode}")
        ver = ver.splitlines()[0].strip()
        cprint(f"[STARTUP] Found: {ver}", "green")
        return ver
    except RuntimeError:
        raise
    except Exception as e:  # subprocess/OS errors at a system boundary
        raise RuntimeError(f"gallery-dl check failed: {e}") from e


def _version_tuple(v: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", v.split("-")[0])[:4]]
    return tuple(nums + [0] * (4 - len(nums)))


def check_pypi_update(ver_raw: str) -> None:
    ver = re.sub(r"^gallery-dl\s*", "", ver_raw.strip(), flags=re.I)
    try:
        req = urllib.request.Request(
            "https://pypi.org/pypi/gallery-dl/json",
            headers={"User-Agent": f"4chan-monitor/{VERSION}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = resp.read(1024 * 1024)
        latest = json.loads(payload.decode())["info"]["version"]
        if not isinstance(latest, str):
            raise ValueError("unexpected version payload")
        if _version_tuple(latest) > _version_tuple(ver):
            cprint(f"[UPDATE] gallery-dl {latest} available (you have {ver}) -> pip install -U gallery-dl", "yellow")
        else:
            cprint(f"[STARTUP] gallery-dl is up to date ({ver})", "green")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        cprint("[STARTUP] Update check skipped (offline)", "gray")
    print()


def _dropped_line_count(raw_text: str, kept: int) -> int:
    """Non-blank, non-comment lines holding no valid thread URL."""
    return sum(
        1
        for ln in raw_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#") and not _extract_urls(ln)
    )


def sanitize_list(dry_run: bool = False) -> None:
    if not dry_run:
        cleanup_stale_temp()
    for path in (CFG.priority_box, CFG.list_file):
        if not path.exists():
            continue
        try:
            if path.stat().st_size > MAX_QUEUE_BYTES:
                raise OSError("queue file too large")
            raw_text = _decode_bytes(path.read_bytes())
        except OSError:
            cprint(f"[WARN] {path} is unreadable right now; skipping sanitize", "yellow")
            continue
        urls = parse_urls(raw_text)
        total_valid = len({
            dedupe_key(u)
            for ln in raw_text.splitlines()
            for u in _extract_urls(ln)
        })
        if total_valid > MAX_QUEUE_URLS:
            cprint(
                f"[WARN] {path.name}: {total_valid} valid URLs exceeds "
                f"the {MAX_QUEUE_URLS} queue cap; "
                f"{'would keep' if dry_run else 'keeping'} the first "
                f"{MAX_QUEUE_URLS}",
                "yellow",
            )
        dropped = _dropped_line_count(raw_text, len(urls))
        if dropped:
            cprint(
                f"[WARN] {path.name}: {dropped} line(s) are not valid 4chan "
                f"thread URLs and {'would be' if dry_run else 'will be'} removed",
                "yellow",
            )
        if dry_run:
            cprint(f"[DRY-RUN] {path.name}: {len(urls)} URLs (not modified)", "gray")
        elif safe_write(path, "\n".join(urls) + ("\n" if urls else "")):
            cprint(f"[STARTUP] {path.name} sanitized: {len(urls)} URLs", "green")
    print()


DEFAULT_STATS = {
    "TOTAL_SESSIONS": 0,
    "TOTAL_CYCLES": 0,
    "TOTAL_SUCCESS": 0,
    "TOTAL_404": 0,
    "TOTAL_ARCHIVED": 0,
    "TOTAL_BLOCKED": 0,
    "TOTAL_FAILED": 0,
    "TOTAL_UNSUPPORTED": 0,
}
COUNTER_MAP = {
    "TOTAL_SUCCESS": "CYCLE_SUCCESS",
    "TOTAL_404": "CYCLE_404",
    "TOTAL_ARCHIVED": "CYCLE_ARCHIVED",
    "TOTAL_BLOCKED": "CYCLE_BLOCKED",
    "TOTAL_FAILED": "CYCLE_FAILED",
    "TOTAL_UNSUPPORTED": "CYCLE_UNSUPPORTED",
}


def load_stats_from(path: Path) -> Dict[str, int]:
    stats = DEFAULT_STATS.copy()
    try:
        if path.stat().st_size > 1024 * 1024:
            return stats
        lines = _decode_bytes(path.read_bytes()).splitlines()
    except OSError:
        return stats
    for line in lines:
        k, sep, v = line.partition("=")
        k = k.strip()
        if sep and k in stats:
            with contextlib.suppress(ValueError):
                stats[k] = min(MAX_STATS_VALUE, max(0, int(v.strip())))
    return stats


def load_stats() -> Dict[str, int]:
    return load_stats_from(CFG.stats_file)


def save_stats(stats: Dict[str, int]) -> None:
    safe_write(CFG.stats_file, "\n".join(f"{k}={v}" for k, v in stats.items()) + "\n")


# -- per-thread status (thread_status_4chan.json) -----------------------
# Keyed by dedupe_key (board/thread-id). Lets dead threads stay in the
# queue, visibly marked, without being retried every cycle, and gives
# the GUI/CLI a last-checked / file-count view that survives restarts.


def _valid_status_entry(entry: object) -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    url = entry.get("url")
    state = entry.get("state")
    if not isinstance(url, str) or not THREAD_RE.match(url):
        return None
    if state not in THREAD_STATES:
        return None
    match = THREAD_RE.match(url)
    canonical = (
        f"https://boards.4chan.org/{match.group(1).lower()}"
        f"/thread/{int(match.group(2))}"
    )
    clean = {"url": canonical, "state": state}
    checked = entry.get("last_checked")
    # Only the exact timestamp format we write; anything else (hand
    # edits, future dates) would render as garbage in the GUI suffix.
    if isinstance(checked, str) and re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", checked
    ):
        try:
            when = datetime.strptime(checked, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            when = None
        # Allow up to 2 days "future": the file may have been
        # written in a timezone ahead of this clock (e.g. PKT file
        # read on a UTC machine). Absurd hand-edited dates still go.
        clean["last_checked"] = (
            checked
            if when is not None
            and when <= datetime.now().replace(microsecond=0)
            + timedelta(days=2)
            else ""
        )
    else:
        clean["last_checked"] = ""
    for key in ("last_new", "total_files", "checks"):
        value = entry.get(key)
        clean[key] = (
            min(MAX_STATS_VALUE, max(0, value))
            if isinstance(value, int) and not isinstance(value, bool)
            else 0
        )
    error = entry.get("last_error")
    clean["last_error"] = error[:200] if isinstance(error, str) else ""
    return clean


def load_thread_status(path: Optional[Path] = None) -> Dict[str, dict]:
    """Load persisted per-thread status; corrupt/hostile files -> {}."""
    path = path or CFG.status_file
    try:
        if path.stat().st_size > MAX_STATUS_BYTES:
            return {}
        data = json.loads(_decode_bytes(path.read_bytes()))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    status: Dict[str, dict] = {}
    for key, entry in data.items():
        clean = _valid_status_entry(entry)
        if clean is not None and isinstance(key, str):
            status[dedupe_key(clean["url"])] = clean
    if len(status) > MAX_STATUS_ENTRIES:
        ranked = sorted(
            status.items(),
            key=lambda item: (
                item[1].get("state") in TERMINAL_STATES,
                item[1].get("last_checked", ""),
            ),
            reverse=True,
        )
        status = dict(ranked[:MAX_STATUS_ENTRIES])
    return status


def save_thread_status(status: Dict[str, dict], path: Optional[Path] = None) -> bool:
    if len(status) > MAX_STATUS_ENTRIES:
        # Bound growth from threads long gone from the queues: keep
        # terminal marks first, then the most recently checked.
        ranked = sorted(
            status.items(),
            key=lambda item: (
                item[1].get("state") in TERMINAL_STATES,
                item[1].get("last_checked", ""),
            ),
            reverse=True,
        )
        status = dict(ranked[:MAX_STATUS_ENTRIES])
    return safe_write(
        path or CFG.status_file,
        json.dumps(status, indent=1, sort_keys=True) + "\n",
    )


def record_thread_result(
    status: Dict[str, dict],
    url: str,
    state: str,
    new_files: int = 0,
    error: str = "",
) -> dict:
    """Update ``status`` in memory for one checked thread; returns entry."""
    key = dedupe_key(url)
    entry = status.get(key) or {
        "url": url, "state": "waiting", "last_checked": "",
        "last_new": 0, "total_files": 0, "checks": 0, "last_error": "",
    }
    entry["url"] = url
    entry["state"] = state if state in THREAD_STATES else "error"
    entry["last_checked"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry["last_new"] = min(MAX_STATS_VALUE, max(0, new_files))
    entry["total_files"] = min(MAX_STATS_VALUE, entry.get("total_files", 0) + max(0, new_files))
    entry["checks"] = min(MAX_STATS_VALUE, entry.get("checks", 0) + 1)
    entry["last_error"] = " ".join(error.splitlines())[:200]
    status[key] = entry
    return entry


def is_terminal(status: Dict[str, dict], url: str) -> bool:
    entry = status.get(dedupe_key(url))
    return bool(entry) and entry.get("state") in TERMINAL_STATES


def status_suffix(entry: Optional[dict]) -> str:
    """Short human label for queue lists, e.g. ``dead``/``ok, 3 new``."""
    if not entry:
        return ""
    state = entry.get("state", "")
    if state in TERMINAL_STATES or state in ("blocked", "error"):
        return state
    if state == "ok":
        when = entry.get("last_checked", "")[11:16]
        label = f"ok, {entry.get('last_new', 0)} new"
        return f"{label} {when}".strip()
    return ""


def format_status_table(
    normal: List[str], priority: List[str], status: Dict[str, dict]
) -> str:
    lines = [f"{'QUEUE':<9} {'STATE':<12} {'LAST CHECKED':<20} {'NEW':>5} {'TOTAL':>7}  URL"]
    seen = set()
    for label, urls in (("priority", priority), ("normal", normal)):
        for url in urls:
            key = dedupe_key(url)
            if key in seen:
                continue
            seen.add(key)
            entry = status.get(key) or {}
            lines.append(
                f"{label:<9} {entry.get('state', 'waiting'):<12} "
                f"{entry.get('last_checked') or '-':<20} "
                f"{entry.get('last_new', 0):>5} {entry.get('total_files', 0):>7}  {url}"
            )
    if not seen:
        lines.append("(no threads queued)")
    dead = sum(
        1
        for key in seen
        if (status.get(key) or {}).get("state") in TERMINAL_STATES
    )
    lines.append(f"{len(seen)} queued, {dead} marked dead/archived/unsupported")
    return "\n".join(lines)


def _status_file_corrupt(path: Path) -> bool:
    """True when a status file exists but cannot be parsed at all
    (load_thread_status would silently treat it as empty)."""
    try:
        if path.stat().st_size == 0:
            return False
        if path.stat().st_size > MAX_STATUS_BYTES:
            return True
        data = json.loads(_decode_bytes(path.read_bytes()))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        return True
    return not isinstance(data, dict)


def prune_dead_threads(directory: Optional[Path] = None) -> int:
    """Remove terminal-state threads from both queues + status file.

    Status marks are only dropped for threads actually removed (or no
    longer queued): if a queue is unreadable or its rewrite fails, the
    marks stay, so dead threads are not silently re-checked.
    Returns the number removed, or -1 when the prune could not be
    completed (unreadable queue, corrupt status, failed rewrite) so
    callers never report a failed prune as success.
    """
    base = directory or CFG.list_file.parent
    if _status_file_corrupt(base / CFG.status_file.name):
        cprint("[WARN] Status file is corrupt; prune skipped", "yellow")
        return -1
    status = load_thread_status(base / CFG.status_file.name)
    dead_keys = {
        key for key, entry in status.items() if entry.get("state") in TERMINAL_STATES
    }
    if not dead_keys:
        return 0
    queues = {}
    for name in (CFG.list_file.name, CFG.priority_box.name):
        current = read_urls(base / name)
        if current is None:
            cprint(f"[WARN] {name} is unreadable; prune skipped", "yellow")
            return -1
        queues[name] = current
    removed = 0
    failed = False
    still_queued = set()
    for name, current in queues.items():
        kept = [u for u in current if dedupe_key(u) not in dead_keys]
        if len(kept) == len(current):
            continue
        if safe_write(base / name, "\n".join(kept) + ("\n" if kept else "")):
            removed += len(current) - len(kept)
        else:
            failed = True
            still_queued.update(
                dedupe_key(u) for u in current if dedupe_key(u) in dead_keys
            )
    for key in dead_keys - still_queued:
        status.pop(key, None)
    if not save_thread_status(status, base / CFG.status_file.name):
        failed = True
    if failed:
        cprint("[WARN] Prune could not finish writing; marks kept "
               "for threads still queued", "yellow")
        return -1
    return removed


def is_runtime_path(path: Path, directory: Optional[Path] = None) -> bool:
    """True when ``path`` is one of the monitor's own runtime files.

    Export/summary targets are user-chosen; overwriting a queue,
    status or stats file with an export would destroy live state.
    """
    base = directory or CFG.list_file.parent
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):  # RuntimeError: symlink loop
        return False
    # Plain names, not Path objects: constructing Path() picks the
    # flavour from os.name, which tests mock to "nt" on POSIX --
    # Python 3.9 then raises NotImplementedError for WindowsPath.
    names = (
        CFG.list_file.name, CFG.priority_box.name, CFG.new_box.name,
        CFG.pause_file.name, CFG.stats_file.name, CFG.fail_log.name,
        CFG.status_file.name, CFG.log_file.name,
        "stop_4chan.txt", "monitor_4chan.lock",
    )
    for name in names:
        try:
            candidate = (base / name).resolve()
        except (OSError, RuntimeError):
            continue
        if resolved == candidate:
            return True
        # NTFS is case-insensitive but resolve() may preserve the
        # typed case for a not-yet-existing export target, so
        # THREADS_4CHAN.TXT must still count as the queue file.
        if os.name == "nt" and (
            str(resolved).casefold() == str(candidate).casefold()
        ):
            return True
    return False


def export_queue_file(
    path: Path,
    normal: List[str],
    priority: List[str],
    directory: Optional[Path] = None,
) -> None:
    """Export queues as JSON (``.json``) or plain URL text."""
    if is_runtime_path(path, directory):
        raise OSError(
            f"refusing to overwrite the monitor's own file: {path}"
        )
    if path.suffix.lower() == ".json":
        payload = {
            "app": "4chan-thread-monitor",
            "version": VERSION,
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "priority": priority,
            "normal": normal,
        }
        atomic_write(path, json.dumps(payload, indent=2) + "\n")
    else:
        _merged, _added, _dupes = merge_url_lists(priority, normal)
        atomic_write(path, "\n".join(_merged) + ("\n" if _merged else ""))


def import_queue_file_split(path: Path):
    """Read a queue file as ``(priority, normal, invalid, truncated)``.

    ``truncated`` counts unique URLs dropped by the per-list queue
    cap, so a huge import file never loses threads silently.

    JSON exports keep their priority/normal split; plain text (and a
    bare JSON list / ``urls`` key) imports into the normal queue.
    Wrong-shaped JSON raises ValueError instead of silently importing
    nothing.
    """
    if path.stat().st_size > MAX_QUEUE_BYTES:
        raise OSError(f"{path} is too large to import")
    raw = _decode_bytes(path.read_bytes())
    if path.suffix.lower() != ".json":
        urls, truncated = _parse_urls_capped(raw)
        invalid = _dropped_line_count(raw, len(urls))
        return [], urls, invalid, truncated
    try:
        data = json.loads(raw)
    except RecursionError:
        raise ValueError("queue file JSON is nested too deeply") from None
    if isinstance(data, list):
        values = data
        priority_values: List[str] = []
        normal_values = values
    elif isinstance(data, dict):
        if not any(key in data for key in ("priority", "normal", "urls")):
            raise ValueError(
                "not a queue export: expected 'priority'/'normal' lists"
            )
        priority_values = data.get("priority", [])
        normal_values = data.get("normal", data.get("urls", []))
        if not isinstance(priority_values, list) or not isinstance(
            normal_values, list
        ):
            raise ValueError(
                "not a queue export: 'priority'/'normal' must be lists"
            )
    else:
        raise ValueError("not a queue export: expected a JSON object or list")
    invalid = 0
    truncated = 0
    parsed = []
    for values in (priority_values, normal_values):
        strings = [v for v in values if isinstance(v, str)]
        invalid += len(values) - len(strings)
        urls, dropped = _parse_urls_capped("\n".join(strings))
        truncated += dropped
        invalid += sum(1 for v in strings if not _extract_urls(v))
        parsed.append(urls)
    return parsed[0], parsed[1], invalid, truncated


def import_queue_file(path: Path) -> List[str]:
    """Read URLs from an exported .json/.txt queue file (validated)."""
    priority, normal, _invalid, _truncated = import_queue_file_split(path)
    merged, _added, _dupes = merge_url_lists(priority, normal)
    return merged


def clear_terminal_status(status: Dict[str, dict], urls: List[str]) -> int:
    """Forget terminal marks for re-added threads (user intent: recheck)."""
    cleared = 0
    for url in urls:
        key = dedupe_key(url)
        entry = status.get(key)
        if entry and entry.get("state") in TERMINAL_STATES:
            status.pop(key, None)
            cleared += 1
    return cleared


def build_session_summary(
    totals: Dict[str, int],
    normal: List[str],
    priority: List[str],
    status: Dict[str, dict],
) -> str:
    lines = [
        f"4chan Thread Monitor v{VERSION} - session summary",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"Sessions: {totals.get('TOTAL_SESSIONS', 0)}  Cycles: {totals.get('TOTAL_CYCLES', 0)}",
        f"OK: {totals.get('TOTAL_SUCCESS', 0)}  404: {totals.get('TOTAL_404', 0)}  "
        f"Archived: {totals.get('TOTAL_ARCHIVED', 0)}  Blocked: {totals.get('TOTAL_BLOCKED', 0)}  "
        f"Failed: {totals.get('TOTAL_FAILED', 0)}  Unsupported: {totals.get('TOTAL_UNSUPPORTED', 0)}",
        "",
        format_status_table(normal, priority, status),
        "",
    ]
    return "\n".join(lines)


def absorb_new_box_urls() -> List[str]:
    """Merge the drop-box into the main queue.

    Returns added URLs plus already-queued duplicates (the caller
    clears dead marks for both: re-adding means recheck).
    """
    if not CFG.new_box.exists():
        return []
    try:
        if CFG.new_box.stat().st_size > MAX_QUEUE_BYTES:
            cprint(
                f"[WARN] {CFG.new_box.name} is too large; leaving it untouched",
                "yellow",
            )
            return []
        raw = CFG.new_box.read_bytes()
    except OSError:
        return []
    existing = read_urls(CFG.list_file)
    if existing is None:
        return []
    priority = read_urls(CFG.priority_box)
    if priority is None:
        # Don't duplicate priority threads into normal (or delete
        # the drop-box) when the priority queue can't be read.
        return []
    raw_text = _decode_bytes(raw)
    incoming = parse_urls(raw_text)
    invalid = _dropped_line_count(raw_text, len(incoming))
    if invalid:
        cprint(
            f"[WARN] {CFG.new_box.name}: {invalid} line(s) are not valid "
            "4chan thread URLs and will be ignored",
            "yellow",
        )
    _merged, added, duplicates = merge_url_lists(existing + priority, incoming)
    room = max(0, MAX_QUEUE_URLS - len(existing) - len(priority))
    overflow = added[room:]
    added = added[:room]
    if overflow:
        cprint(
            f"[WARN] Queue is full ({MAX_QUEUE_URLS}); "
            f"{len(overflow)} drop-box URL(s) left for later",
            "yellow",
        )
    dupes = len(duplicates)
    events = [(f"  [ADDED] {url}", "green") for url in added] + [
        (f"  [DUPLICATE] {url}", "yellow") for url in duplicates
    ]
    if added and not safe_write(
        CFG.list_file, "\n".join(existing + added) + "\n"
    ):
        return []
    for msg, color in events:
        cprint(msg, color)
    if added or dupes:
        cprint(f"[INFO] Merge complete: {len(added)} added, {dupes} duplicates", "cyan")
        print()
    if not overflow:
        with contextlib.suppress(OSError):
            if CFG.new_box.read_bytes() == raw:
                CFG.new_box.unlink()
    # Duplicates included: deliberately re-adding a queued-but-dead
    # thread via the drop-box means "recheck it", so the caller
    # clears terminal marks for these too.
    return added + duplicates


def absorb_new_box() -> int:
    return len(absorb_new_box_urls())


def wait_if_paused() -> None:
    if DRY_RUN:
        return  # a preview must not hang on a pause marker
    if stop_requested():
        return
    if not CFG.pause_file.exists():
        return
    cprint(f"[PAUSED] Delete {CFG.pause_file} to resume...", "yellow")
    while CFG.pause_file.exists() and not stop_requested():
        if interruptible_sleep(0.5):
            return
    if stop_requested():
        return
    cprint("[RESUMED]", "green")
    print()


def remove_dead_keys(dead_urls: List[str]) -> Set[str]:
    """Remove dead threads from both queues; return keys actually removed.

    Keys whose queue rewrite failed are not returned, so callers keep
    their status marks instead of re-checking them next cycle.
    """
    dead_keys = {dedupe_key(u) for u in dead_urls if URL_RE.match(u)}
    if not dead_keys:
        return set()
    removed_keys: Set[str] = set()
    still_queued: Set[str] = set()
    for path in (CFG.list_file, CFG.priority_box):
        current = read_urls(path)
        if current is None:
            # Unreadable queue may still hold the thread: keep its
            # mark so it is not silently re-checked next cycle.
            still_queued |= dead_keys
            continue
        if not current:
            continue
        kept = [u for u in current if dedupe_key(u) not in dead_keys]
        if len(kept) == len(current):
            continue
        if safe_write(path, "\n".join(kept) + ("\n" if kept else "")):
            removed_keys.update(dedupe_key(u) for u in current if dedupe_key(u) in dead_keys)
        else:
            still_queued.update(
                dedupe_key(u) for u in current if dedupe_key(u) in dead_keys
            )
    removed_keys -= still_queued
    if removed_keys:
        cprint(f"[CLEANUP] Removed {len(removed_keys)} dead threads from list", "yellow")
    return removed_keys


def remove_dead(dead_urls: List[str]) -> int:
    return len(remove_dead_keys(dead_urls))


@dataclass
class RunResult:
    code: int
    out: str = ""
    err: str = ""
    interrupted: bool = False
    timed_out: bool = False


def _clear_spinner() -> None:
    if IS_TTY:
        sys.stdout.write("\r" + " " * 60 + "\r")
        sys.stdout.flush()


def run_gallery_dl(url: str) -> RunResult:
    global current_proc
    if stop_requested():
        return RunResult(-1, interrupted=True)
    err_path = CFG.log_file.with_name(CFG.log_file.name + ".err")
    cmd = gallery_dl_command(url)
    popen_kw = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    start = time.monotonic()
    output_opened = False
    timed_out = False
    code = 1
    last_reported_elapsed = -1
    report_progress(f"Downloading media: {url}", True)
    try:
        with CFG.log_file.open("wb") as out_f, err_path.open("wb") as err_f:
            output_opened = True
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                bufsize=0,
                cwd=str(CFG.list_file.parent),
                **popen_kw,
            )
            current_proc = proc
            reader_errors = []
            reader_failed = threading.Event()
            output_encoding = locale.getpreferredencoding(False)

            def forward_output(pipe, output_file, stream_name: str) -> None:
                try:
                    while True:
                        chunk = pipe.readline()
                        if not chunk:
                            break
                        output_file.write(chunk)
                        output_file.flush()
                        if stream_name == "stdout":
                            report_download_output(
                                chunk.decode(output_encoding, "replace").rstrip("\r\n"),
                                stream_name,
                            )
                except Exception as e:  # noqa: BLE001 - reader thread boundary
                    reader_errors.append(e)
                    reader_failed.set()
                finally:
                    pipe.close()

            readers = [
                threading.Thread(
                    target=forward_output,
                    args=(proc.stdout, out_f, "stdout"),
                    daemon=True,
                ),
                threading.Thread(
                    target=forward_output,
                    args=(proc.stderr, err_f, "stderr"),
                    daemon=True,
                ),
            ]
            for reader in readers:
                reader.start()
            spin = 0
            while True:
                try:
                    proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if reader_failed.is_set():
                    kill_tree(proc)
                    break
                if stop_requested():
                    _clear_spinner()
                    cprint("  [INTERRUPTED] Stopping gallery-dl", "yellow")
                    kill_tree(proc)
                    break
                elapsed = int(time.monotonic() - start)
                if elapsed != last_reported_elapsed:
                    report_progress(
                        f"Downloading media: {url} ({elapsed // 60:02d}:{elapsed % 60:02d})",
                        True,
                    )
                    last_reported_elapsed = elapsed
                if elapsed >= CFG.gallery_timeout:
                    _clear_spinner()
                    cprint(f"  [TIMEOUT] {CFG.gallery_timeout}s exceeded, killing process", "red")
                    timed_out = True
                    kill_tree(proc)
                    break
                if IS_TTY:
                    mins, secs = divmod(elapsed, 60)
                    sys.stdout.write(f"\r  [{SPINNER[spin % 4]}] Scraping... [{mins:02d}:{secs:02d}]  ")
                    sys.stdout.flush()
                    spin += 1
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            for reader in readers:
                reader.join(timeout=5)
            if any(reader.is_alive() for reader in readers):
                cprint("  [ERROR] Could not finish reading gallery-dl output", "red")
                kill_tree(proc)
                for reader in readers:
                    reader.join(timeout=1)
            if reader_errors:
                raise OSError(f"Could not capture gallery-dl output: {reader_errors[0]}")
            _clear_spinner()
            code = proc.returncode if proc.returncode is not None else 1
    except FileNotFoundError:
        cprint("  [FATAL] gallery-dl not found", "red")
        return RunResult(1, err="[gallery-dl][error] gallery-dl executable not found\n")
    except OSError as e:
        if stop_requested():
            return RunResult(-1, interrupted=True)
        cprint(f"  [ERROR] {e}", "red")
        return RunResult(1, err=f"[os][error] {e}\n")
    finally:
        current_proc = None
        report_progress("Processing download result...", False)
        out_bytes = b""
        err_bytes = b""
        if output_opened:
            with contextlib.suppress(OSError):
                out_bytes = _read_tail(CFG.log_file)
            with contextlib.suppress(OSError):
                err_bytes = _read_tail(err_path)
                if err_bytes:
                    with CFG.log_file.open("ab") as f:
                        f.write(err_bytes)
            with contextlib.suppress(OSError):
                err_path.unlink()
    if stop_requested():
        return RunResult(-1, interrupted=True)
    return RunResult(
        code,
        out_bytes.decode("utf-8", "replace"),
        err_bytes.decode("utf-8", "replace"),
        timed_out=timed_out,
    )


def _read_tail(path: Path, limit: int = MAX_LOG_BYTES) -> bytes:
    """Last ``limit`` bytes of a file (classification only needs the tail)."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - limit))
        return f.read()


def combined_output(res: RunResult) -> str:
    chunks = []
    if res.out:
        chunks.append(res.out)
    if res.err:
        chunks.append(res.err)
    return "\n".join(chunks)


DISK_FULL_RE = re.compile(
    r"^[ \t]*\[[^\]]+\]\[(?:error|warning)\].*no space left"
    r"|^[ \t]*\[[^\]]+\]\[error\].*\bOSError\b.*no space",
    re.I | re.M,
)


def _search_both(pattern: re.Pattern, res: RunResult) -> bool:
    # Search stdout/stderr separately instead of joining multi-MiB
    # copies of both just to classify the result.
    return bool(pattern.search(res.out) or pattern.search(res.err))


def _count_both(pattern: re.Pattern, res: RunResult) -> int:
    return len(pattern.findall(res.out)) + len(pattern.findall(res.err))


_MEDIA_URL_RE = re.compile(
    r"https?://(?:i\.4cdn\.org|is\d*\.4chan(?:nel)?\.org|"
    r"media\.4cdn\.org)/[^\s'\"]*"
    r"|[^\s'\"]+\.(?:jpe?g|png|gif|webp|webm|mp4)(?:[?#][^\s'\"]*)?",
    re.I,
)


def _thread_gone(res: RunResult) -> bool:
    """True for a thread-level 404/410, not a single media file.

    gallery-dl normally logs a deleted image under
    ``[downloader.http]``, but the category for a media 404 is not
    guaranteed across versions: a line like
    ``[http][error] HttpError: '404 Not Found' for
    'https://i.4cdn.org/g/9.jpg'`` must not mark the whole thread
    dead. Lines whose URL is a media file are ignored here; a
    thread/API/archive URL (or no URL at all) still counts.
    """
    for text in (res.out, res.err):
        for line in text.splitlines():
            if not THREAD_GONE_RE.search(line):
                continue
            urls = re.findall(r"https?://[^\s'\"]+", line)
            if urls and all(
                _MEDIA_URL_RE.search(url) and "/thread/" not in url
                for url in urls
            ):
                continue
            return True
    return False


def classify(res: RunResult) -> str:
    # Exit code 0 wins: gallery-dl recovered from any warnings it
    # logged, so error text alone must never mark a live thread dead.
    if res.code == 0:
        if _search_both(FILE_GONE_RE, res) or _search_both(FAILED_DL_RE, res):
            return "partial"
        return "ok"
    # A rate-limit/Cloudflare block is transient and wins over any
    # terminal signal in the same output: marking the thread dead
    # from a blocked response would skip it forever. But a single
    # blocked *image* in an otherwise downloaded thread is a partial
    # download, not a reason to pause everything for five minutes.
    if _search_both(EXTRACTOR_BLOCKED_RE, res):
        # Extractor-level block pauses everything even if some files
        # landed first (Cloudflare); it is never terminal.
        return "blocked"
    if _search_both(BLOCKED_RE, res):
        new_files, skipped_files = count_downloaded_files(res.out)
        if new_files + skipped_files > 0:
            return "partial"
        # Downloader-only block plus other failures (e.g. a recovered
        # 429 warning and a timeout) is a plain error, not a block.
        other_warns = _count_both(DL_WARN_RE, res) - _count_both(
            BLOCKED_RE, res
        )
        return "error" if other_warns > 0 else "blocked"
    if _search_both(UNSUPPORTED_RE, res) or _thread_gone(res):
        # Files were downloaded/skipped in this same run, so the
        # thread plainly existed: never terminal-mark it from error
        # text that arrived alongside real output.
        new_files, skipped_files = count_downloaded_files(res.out)
        if new_files + skipped_files > 0:
            return "partial"
        if _search_both(UNSUPPORTED_RE, res):
            return "unsupported"
        return "dead"
    failed = _count_both(FAILED_DL_RE, res)
    dl_404_errs = _count_both(DL_404_ERR_RE, res)
    other_errors = _count_both(ERROR_LINE_RE, res) - failed - dl_404_errs
    non_404_dl_warns = _count_both(DL_WARN_RE, res) - _count_both(DL_404_WARN_RE, res)
    if (failed or dl_404_errs) and other_errors == 0 and non_404_dl_warns == 0 and _count_both(FILE_GONE_RE, res) >= failed:
        return "partial"
    return "error"


def last_error_line(err: str) -> str:
    all_lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    err_lines = [ln for ln in all_lines if ERROR_LINE_RE.search(ln)]
    if err_lines:
        last_err = err_lines[-1]
        if FAILED_DL_RE.search(last_err):
            warns = [ln for ln in all_lines if DL_WARN_RE.search(ln)]
            if warns:
                non_404 = [ln for ln in warns if not DL_404_WARN_RE.search(ln)]
                chosen = non_404[-1] if non_404 else warns[-1]
                return f"{chosen} -> {last_err}"[:200]
        return last_err[:200]
    return all_lines[-1][:200] if all_lines else ""


def log_failure(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean = " ".join(str(msg).splitlines())[:500]
    with contextlib.suppress(OSError):
        if (
            CFG.fail_log.exists()
            and CFG.fail_log.stat().st_size > FAIL_LOG_MAX_BYTES
        ):
            tail = _read_tail(CFG.fail_log, FAIL_LOG_MAX_BYTES // 2)
            atomic_write(
                CFG.fail_log, tail.decode("utf-8", "replace").split("\n", 1)[-1]
            )
        with CFG.fail_log.open("a", encoding="utf-8", newline="\n") as f:
            f.write(f"[{ts}] {clean}\n")


def try_archive_fallback(url: str, counters: Dict[str, int]):
    """True recovered, False confirmed miss, "blocked"/"transient"
    when the archive could not be checked (rate-limit, timeout,
    network error - retry next cycle, never terminal-mark), None
    when interrupted / disk-full."""
    arch_urls = archive_urls_for(url)
    if not arch_urls:
        return False
    cprint("  [404] Thread dead on 4chan, trying archive fallback...", "yellow")
    transient = False
    for arch_url in arch_urls:
        wait_if_paused()
        if stop_event.is_set():
            return None
        cprint(f"  [ARCHIVE] {arch_url}", "cyan")
        res = run_gallery_dl(arch_url)
        if res.interrupted or stop_event.is_set():
            return None
        if _search_both(DISK_FULL_RE, res):
            log_failure(f"DISK FULL (archive): {url}")
            cprint("  [FATAL] Disk full during archive fallback - stopping", "red")
            globals()["FATAL_STOP"] = True
            stop_event.set()
            return None
        if res.timed_out:
            transient = True
            continue
        kind = classify(res)
        new_files, skipped_files = count_downloaded_files(res.out)
        # "Recovered" requires actual files: an archive returning
        # exit 0 with empty/log-only output recovered nothing. Files
        # on disk count even if the run then hit an error/block.
        if new_files + skipped_files > 0:
            cprint("  [ARCHIVE OK] Recovered from archive", "green")
            log_failure(f"404 ARCHIVED ({arch_url}): {url}")
            counters.setdefault("CYCLE_ARCHIVED", 0)
            counters["CYCLE_ARCHIVED"] += 1
            return True
        if kind == "blocked":
            # Rate-limited: don't hammer the remaining archives, and
            # don't terminal-mark the thread - the archive was never
            # actually checked, so retry on a later cycle.
            cprint("  [ARCHIVE BLOCKED] Rate-limited, skipping other archives", "yellow")
            return "blocked"
        if kind == "error":
            # Network/other failure: not a confirmed miss, so the
            # thread stays retryable. ("partial"/"ok" with no files
            # means the archive answered but held nothing usable -
            # a genuine miss.)
            transient = True
    if transient:
        cprint("  [ARCHIVE RETRY] Archive check failed transiently; "
               "will retry next cycle", "yellow")
        return "transient"
    cprint("  [ARCHIVE MISS] Not found in any archive", "yellow")
    return False


def process_thread(
    url: str,
    label: str,
    dry_run: bool,
    counters: Dict[str, int],
    dead_list: List[str],
    thread_sleep: float,
    has_more_work: bool = True,
    use_archive: bool = True,
    status: Optional[Dict[str, dict]] = None,
) -> bool:
    for key in (
        "CYCLE_SUCCESS", "CYCLE_404", "CYCLE_ARCHIVED", "CYCLE_BLOCKED",
        "CYCLE_FAILED", "CYCLE_SKIPPED", "CYCLE_UNSUPPORTED",
        "CYCLE_DEAD_SKIPPED",
    ):
        counters.setdefault(key, 0)

    def record(state: str, new_files: int = 0, error: str = "") -> None:
        # Dry-run must never mutate persisted status.
        if status is not None and not dry_run:
            record_thread_result(status, url, state, new_files, error)

    wait_if_paused()
    if stop_event.is_set():
        return False
    cprint(f"[{label}] {url}", "white")
    if dry_run:
        cmd = " ".join(gallery_dl_command(url))
        cprint(f"  [DRY-RUN] {cmd}", "yellow")
        print()
        counters["CYCLE_SKIPPED"] += 1
        return True
    dead_confirmed = False
    # The 404 confirmation recheck gets its own extra attempt: it
    # must not consume a retry, or a 404 landing on the final retry
    # (or with --retries 0) would be silently dropped / unconfirmed.
    max_attempts = CFG.max_retries + 1
    attempt = 0
    skip_retry_sleep = False
    while attempt < max_attempts:
        if attempt > 0 and not skip_retry_sleep:
            cprint(f"  [RETRY {attempt}/{CFG.max_retries}] {CFG.retry_sleep}s...", "yellow")
            if interruptible_sleep(jittered(CFG.retry_sleep)):
                return False
            wait_if_paused()
            if stop_event.is_set():
                return False
        res = run_gallery_dl(url)
        if res.interrupted or stop_event.is_set():
            return False
        if res.timed_out:
            log_failure(f"TIMEOUT after {CFG.gallery_timeout}s: {url}")
            record("error", error=f"timeout after {CFG.gallery_timeout}s")
            cprint("  [FAILED] Timed out, keeping in queue for next cycle", "red")
            print()
            counters["CYCLE_FAILED"] += 1
            return True
        if _search_both(DISK_FULL_RE, res):
            log_failure(f"DISK FULL: {url}")
            record("error", error="disk full")
            cprint("  [FATAL] Disk full - stopping so downloads are not "
                   "repeatedly retried against a full drive", "red")
            counters["CYCLE_FAILED"] += 1
            globals()["FATAL_STOP"] = True
            stop_event.set()
            return False
        kind = classify(res)
        if kind in ("ok", "partial"):
            new_files, skipped_files = count_downloaded_files(res.out)
            record("ok", new_files)
            detail = f" ({new_files} new, {skipped_files} already had)"
            if kind == "partial":
                cprint(f"  [OK] Downloaded{detail}; some images no longer exist on the server", "green")
            else:
                cprint(f"  [OK] Downloaded successfully{detail}", "green")
            counters["CYCLE_SUCCESS"] += 1
            if thread_sleep > 0:
                cprint(f"  [PAUSE] {thread_sleep:.0f}s...", "white")
                print()
                return not interruptible_sleep(thread_sleep)
            print()
            return True
        if kind == "unsupported":
            log_failure(f"UNSUPPORTED: {url}")
            record("unsupported", error="unsupported URL")
            dead_list.append(url)
            action = "removing" if CFG.auto_remove_dead else "marked unsupported, will be skipped"
            cprint(f"  [UNSUPPORTED] URL not supported, {action}", "yellow")
            print()
            counters["CYCLE_UNSUPPORTED"] += 1
            return True
        if kind == "dead" and not dead_confirmed:
            # One transient 404 must not skip a live thread forever:
            # confirm once before archive fallback / terminal marking.
            dead_confirmed = True
            max_attempts += 1
            skip_retry_sleep = True
            attempt += 1
            cprint("  [404?] Confirming thread is really gone...", "yellow")
            if interruptible_sleep(jittered(CFG.retry_sleep)):
                return False
            wait_if_paused()
            if stop_event.is_set():
                return False
            continue
        if kind == "dead":
            archived = False
            if use_archive and CFG.use_archive_fallback and archive_urls_for(url):
                archived = try_archive_fallback(url, counters)
                if archived is None:
                    return False
                if archived in ("blocked", "transient"):
                    # Dead on 4chan but the archive could not be
                    # checked: keep the thread retryable instead of
                    # terminal-marking it on a transient failure.
                    log_failure(f"404 (archive {archived}): {url}")
                    record("blocked" if archived == "blocked" else "error",
                           error=f"archive {archived}; will retry")
                    print()
                    if archived == "blocked":
                        counters["CYCLE_BLOCKED"] += 1
                        if has_more_work:
                            return not interruptible_sleep(CFG.blocked_sleep)
                    else:
                        counters["CYCLE_FAILED"] += 1
                    return True
                if not archived:
                    log_failure(f"404 (archive miss): {url}")
            else:
                log_failure(f"404: {url}")
                cprint("  [404] Thread not found", "yellow")
            record("archived" if archived else "dead",
                   error="" if archived else "thread 404")
            dead_list.append(url)
            if not CFG.auto_remove_dead:
                state = "archived" if archived else "dead"
                cprint(f"  [MARKED {state.upper()}] Kept in queue, skipped in "
                       "later cycles (prune or enable auto-remove to delete)", "yellow")
            print()
            counters["CYCLE_404"] += 1
            return True
        if kind == "blocked":
            log_failure(f"BLOCKED: {url}")
            record("blocked", error="rate-limited")
            counters["CYCLE_BLOCKED"] += 1
            if not has_more_work:
                cprint("  [BLOCKED] Rate-limited", "red")
                print()
                return True
            wait = CFG.blocked_sleep
            wait_str = f"{wait // 60}m" if wait >= 60 and wait % 60 == 0 else f"{wait}s"
            cprint(f"  [BLOCKED] Rate-limited, pausing {wait_str}", "red")
            print()
            return not interruptible_sleep(wait)
        if attempt >= max_attempts - 1:
            detail = last_error_line(combined_output(res))
            log_failure(f"FAILED max retries: {url}" + (f" | {detail}" if detail else ""))
            record("error", error=detail or "failed after retries")
            cprint("  [FAILED] Keeping in queue for next cycle", "red")
            print()
            counters["CYCLE_FAILED"] += 1
            return True
        skip_retry_sleep = False
        attempt += 1
    return True


def _self_test_stop_file() -> bool:
    global stop_file
    was_stopped = stop_event.is_set()
    previous_stop_file = stop_file
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            stop_file = Path(temp_dir) / "stop.txt"
            stop_event.clear()
            stop_file.touch()
            return stop_requested()
    finally:
        stop_file = previous_stop_file
        if was_stopped:
            stop_event.set()
        else:
            stop_event.clear()


@contextlib.contextmanager
def instance_lock(directory: Path) -> Iterator[bool]:
    """Hold an OS file lock so two monitors can't share one folder.

    Yields True when the lock was acquired. The lock is released by the
    OS if the process dies, so there is no stale-lock cleanup to do.
    """
    lock_path = directory / "monitor_4chan.lock"
    handle = None
    locked = False
    try:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handle = lock_path.open("a+b")
        except OSError:
            # Unwritable folder / lock path is a directory: report
            # "not acquired" instead of crashing the caller.
            yield False
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            locked = False
        yield locked
    finally:
        if handle is not None:
            if locked:
                with contextlib.suppress(OSError):
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()


def parse_loop_count(text: str) -> Optional[int]:
    """Parse a cycle count; None means invalid (never silently infinite).

    Strict ASCII digits only: int() would also accept underscores,
    signs and non-ASCII digits, which then fail to round-trip through
    settings/validation elsewhere.
    """
    text = text.strip()
    if not re.fullmatch(r"[0-9]{1,6}", text):
        return None
    value = int(text)
    return value if value <= MAX_CYCLES else None


def _non_negative_int(text: str) -> int:
    value = parse_loop_count(text)
    if value is None:
        raise argparse.ArgumentTypeError(
            f"expected a whole number from 0 to {MAX_CYCLES}, got {text!r} (0 = run forever)"
        )
    return value


def prompt_loop_count() -> int:
    """Ask for a cycle count until valid; EOF/KeyboardInterrupt propagate."""
    while True:
        answer = input("Loop Count: ")
        value = parse_loop_count(answer)
        if value is not None:
            return value
        cprint("Please enter a whole number: 0 = run forever, 1+ = that many cycles.", "yellow")


def _self_test_status() -> bool:
    status: Dict[str, dict] = {}
    url = "https://boards.4chan.org/g/thread/1"
    record_thread_result(status, url, "ok", new_files=3)
    record_thread_result(status, url, "dead", error="thread 404")
    entry = status[dedupe_key(url)]
    return (
        is_terminal(status, url)
        and entry["total_files"] == 3
        and entry["checks"] == 2
        and status_suffix(entry) == "dead"
    )


def run_self_test() -> int:
    dead_err = "[4chan][error] HttpError: '404 Not Found' for 'https://a.4cdn.org/g/thread/2.json'\n"
    file_gone = (
        "[downloader.http][warning] '404 Not Found' for 'https://i.4cdn.org/g/9.jpg'\n"
        "[download][error] Failed to download 9.jpg\n"
    )
    dl_err_gone = (
        "[downloader.http][error] HttpError: '404 Not Found' for 'https://i.4cdn.org/g/9.jpg'\n"
        "[download][error] Failed to download 9.jpg\n"
    )
    mixed_dl_err = (
        "[downloader.http][warning] '404 Not Found' for 'https://i.4cdn.org/g/9.jpg' (1/2)\n"
        "[downloader.http][warning] '404 Not Found' for 'https://i.4cdn.org/g/9.jpg' (2/2)\n"
        "[download][error] Failed to download 9.jpg\n"
        "[downloader.http][warning] ReadTimeoutError: timed out (1/2)\n"
        "[download][error] Failed to download 10.jpg\n"
    )
    text = (
        "\ufeffhttps://boards.4chan.org/g/thread/123#p9\n"
        "https://boards.4channel.org/g/thread/123/some-slug\n"
        '\ufeff   " https://boards.4chan.org/a/thread/5 "   # anime\n'
        "HTTPS://BOARDS.4CHAN.ORG/V/THREAD/77\tinline-tab-note\n"
        "https://\n"
        "not a url\n\n"
    )
    cases = [
        ("missing file -> []", read_urls(Path("nonexistent-file")) == []),
        (
            "stop file requests graceful shutdown",
            _self_test_stop_file(),
        ),
        (
            "parse: dedupe + BOM + quotes + tabs + case + fragments + comments",
            parse_urls(text)
            == [
                "https://boards.4chan.org/g/thread/123",
                "https://boards.4chan.org/a/thread/5",
                "https://boards.4chan.org/v/thread/77",
            ],
        ),
        (
            "healthy thread whose filenames contain 404/429/403 stays alive",
            classify(RunResult(0, out="./gallery-dl/4chan/g/1/1700004041404.jpg\n./x/1429403.png\n")) == "ok",
        ),
        ("thread 404", classify(RunResult(4, err=dead_err)) == "dead"),
        (
            "media-file 404 under any log category is not dead",
            classify(RunResult(4, err="[http][error] HttpError: '404 Not Found' for 'https://i.4cdn.org/g/9.jpg'\n[download][error] Failed to download 9.jpg\n")) != "dead",
        ),
        (
            "files downloaded veto dead marking",
            classify(RunResult(4, out="./gallery-dl/4chan/g/2/1.jpg\n", err=dead_err)) == "partial",
        ),
        ("429", classify(RunResult(4, err="[4chan][error] HttpError: '429 Too Many Requests' for 'u'")) == "blocked"),
        (
            "downloader 429 failure is blocked",
            classify(RunResult(4, err="[downloader.http][warning] '429 Too Many Requests' for 'u'\n[download][error] Failed to download 1.jpg")) == "blocked",
        ),
        (
            "429 warning in stdout is still blocked",
            classify(RunResult(4, out="[downloader.http][warning] '429 Too Many Requests' for 'u'\n[download][error] Failed to download 1.jpg\n")) == "blocked",
        ),
        (
            "recovered 429 warning with exit code 0 is ok",
            classify(RunResult(0, err="[downloader.http][warning] '429 Too Many Requests' for 'u' (1/5)\n")) == "ok",
        ),
        (
            "404 warning in stdout is still treated as partial",
            classify(RunResult(4, out="[downloader.http][warning] '404 Not Found' for 'https://i.4cdn.org/g/9.jpg'\n[download][error] Failed to download 9.jpg\n")) == "partial",
        ),
        (
            "cloudflare",
            classify(RunResult(8, err="[4chan][error] ChallengeError: cloudflare (403 Forbidden) for 'u'")) == "blocked",
        ),
        ("unsupported", classify(RunResult(64, err="[gallery-dl][error] Unsupported URL 'https://x.y/z'")) == "unsupported"),
        ("deleted image in live thread is not a dead thread", classify(RunResult(4, err=file_gone)) == "partial"),
        ("downloader 404 error is partial, not dead thread", classify(RunResult(4, err=dl_err_gone)) == "partial"),
        ("404 image + timeout image is retried as error", classify(RunResult(4, err=mixed_dl_err)) == "error"),
        ("network error is retried", classify(RunResult(4, err="[4chan][error] ConnectionError: boom")) == "error"),
        ("exit 0 wins over 404 error text", classify(RunResult(0, err=dead_err)) == "ok"),
        (
            "429 wins over 404 in same output (never false-dead)",
            classify(RunResult(4, err="[4chan][error] HttpError: '429 Too Many Requests'\n" + dead_err)) == "blocked",
        ),
        (
            "log-like downloaded path is not a log line",
            classify(RunResult(4, out="./x/[gallery-dl][error] Unsupported URL.jpg\n")) == "error",
        ),
        (
            "multiple URLs on one line all parse",
            parse_urls("https://boards.4chan.org/g/thread/1 https://boards.4chan.org/a/thread/2")
            == ["https://boards.4chan.org/g/thread/1", "https://boards.4chan.org/a/thread/2"],
        ),
        ("version tuple padding", _version_tuple("1.28") == _version_tuple("1.28.0") and _version_tuple("1.29") > _version_tuple("1.28.9")),
        (
            "parse: angle brackets and sentence punctuation",
            parse_urls("<https://boards.4chan.org/g/thread/42>.\n(https://boards.4chan.org/a/thread/7),")
            == ["https://boards.4chan.org/g/thread/42", "https://boards.4chan.org/a/thread/7"],
        ),
        ("loop count: invalid never means infinite", parse_loop_count("-1") is None and parse_loop_count("abc") is None and parse_loop_count("") is None and parse_loop_count("0") == 0),
        ("file size formatting", format_file_size(0) == "0 B" and format_file_size(1536) == "1.5 KiB"),
        (
            "merge dedupes by thread identity",
            merge_url_lists(
                ["https://boards.4chan.org/g/thread/1"],
                ["https://boards.4channel.org/g/thread/1/slug", "https://boards.4chan.org/g/thread/2"],
            )[1:] == (["https://boards.4chan.org/g/thread/2"], ["https://boards.4channel.org/g/thread/1/slug"]),
        ),
        ("last_error_line includes downloader warning context", "ReadTimeoutError" in last_error_line(mixed_dl_err)),
        (
            "parse: lookalike hosts, credentials and non-4chan URLs rejected",
            parse_urls(
                "https://boards.4chan.org.evil.example/g/thread/1\n"
                "https://user:pass@boards.4chan.org/g/thread/2\n"
                "https://example.com/g/thread/3\n"
                "ftp://boards.4chan.org/g/thread/4\n"
                "--config-evil\n"
                "https://boards.4chan.org/g/thread/5?x=1#y"
            )
            == ["https://boards.4chan.org/g/thread/5"],
        ),
        (
            "limit-rate validation",
            validate_limit_rate("500k") and validate_limit_rate("2.5M")
            and not validate_limit_rate("") and not validate_limit_rate("-5")
            and not validate_limit_rate("500x") and not validate_limit_rate("1;rm")
            and not validate_limit_rate("0") and not validate_limit_rate("999999999G"),
        ),
        (
            "downloaded file counting (new vs skipped)",
            count_downloaded_files("./a/1.jpg\n# ./a/2.jpg\n[4chan][info] x\n\n./a/3.webm\n") == (2, 1),
        ),
        (
            "thread status record + terminal detection",
            _self_test_status(),
        ),
        (
            "gallery-dl command keeps URL after --",
            gallery_dl_command("https://boards.4chan.org/g/thread/1")[-2:]
            == ["--", "https://boards.4chan.org/g/thread/1"],
        ),
        (
            "archive fallback URL generation",
            archive_urls_for("https://boards.4chan.org/g/thread/123/slug")
            == ["https://desuarchive.org/g/thread/123", "https://archived.moe/g/thread/123"]
            and archive_urls_for("https://boards.4chan.org/wg/thread/99")
            == ["https://archive.palanq.win/wg/thread/99", "https://archived.moe/wg/thread/99"],
        ),
    ]
    failed = [name for name, ok in cases if not ok]
    for name, ok in cases:
        cprint(f"  [{'PASS' if ok else 'FAIL'}] {name}", "green" if ok else "red")
    if failed:
        cprint(f"Self-test FAILED ({len(failed)}/{len(cases)})", "red")
        return 1
    cprint("Self-test passed!", "green")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor and download 4chan threads using gallery-dl.",
        epilog=(
            "Examples:\n"
            "  python 4chan-Monitor.py                 interactive prompt\n"
            "  python 4chan-Monitor.py --loops 0       run forever (Ctrl+C to stop)\n"
            "  python 4chan-Monitor.py --loops 3 --no-pause\n"
            "  python 4chan-Monitor.py --dry-run --loops 1 --no-clear\n"
            "  python 4chan-Monitor.py --status        per-thread status table\n"
            "  python 4chan-Monitor.py --prune-dead    delete marked-dead threads\n"
            "  python 4chan-Monitor.py --export-queue queue.json\n"
            "  python 4chan-Monitor.py --self-test"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"4chan Thread Monitor {VERSION}")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be downloaded without downloading")
    parser.add_argument(
        "--loops",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="Number of cycles to run (0 = run forever). Asked at startup if omitted",
    )
    parser.add_argument("--no-clear", action="store_true", help="Don't clear screen between cycles")
    parser.add_argument("--no-pause", action="store_true", help="Don't wait for a key press before exiting")
    parser.add_argument("--no-update-check", action="store_true", help="Skip the PyPI update check at startup")
    parser.add_argument("--no-archive", action="store_true", help="Skip archive fallback when a thread 404s")
    parser.add_argument("--quiet", action="store_true", help="Suppress routine progress; warnings, errors and summary counters still print")
    parser.add_argument("--stop-file", type=Path, help="Stop gracefully when this file exists")
    parser.add_argument("--self-test", action="store_true", help="Run internal self-tests and exit")
    parser.add_argument(
        "--auto-remove-dead", action="store_true",
        help="Delete dead/archived/unsupported threads from the queues "
             "(default: mark them, keep them, skip them in later cycles)",
    )
    parser.add_argument(
        "--jitter", type=_jitter_seconds, default=0.0, metavar="SECONDS",
        help="Add a random 0..SECONDS delay to pauses between threads/cycles/retries",
    )
    parser.add_argument(
        "--limit-rate", type=_limit_rate, default=None, metavar="RATE",
        help="Cap download speed via gallery-dl --limit-rate (e.g. 500k, 2.5M)",
    )
    parser.add_argument(
        "--retries", type=_retries, default=3, metavar="N",
        help="Retries per thread on transient errors (0-10, default 3)",
    )
    parser.add_argument(
        "--notify", action="store_true",
        help="Play a completion sound when the session ends",
    )
    parser.add_argument(
        "--summary-file", type=Path, metavar="PATH",
        help="Write a session summary (stats + per-thread status) to PATH at exit",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="Print the per-thread status table and exit (modifies nothing)",
    )
    parser.add_argument(
        "--prune-dead", action="store_true",
        help="Remove marked dead/archived/unsupported threads from the queues and exit",
    )
    parser.add_argument(
        "--export-queue", type=Path, metavar="PATH",
        help="Export both queues to PATH (.json or .txt) and exit",
    )
    parser.add_argument(
        "--import-queue", type=Path, metavar="PATH",
        help="Import URLs from a .json/.txt queue file into the normal queue and exit",
    )
    return parser


def _jitter_seconds(text: str) -> float:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text.strip()):
        raise argparse.ArgumentTypeError(f"expected seconds, got {text!r}")
    value = float(text)
    if not 0 <= value <= 300:
        raise argparse.ArgumentTypeError("jitter must be between 0 and 300 seconds")
    return value


def _limit_rate(text: str) -> str:
    if not validate_limit_rate(text):
        raise argparse.ArgumentTypeError(
            f"expected a rate like 500k or 2.5M, got {text!r}"
        )
    return text.strip()


def _retries(text: str) -> int:
    value = parse_loop_count(text)
    if value is None or value > 10:
        raise argparse.ArgumentTypeError("retries must be a whole number from 0 to 10")
    return value


def _read_both_queues():
    """(normal, priority) or None when either queue is unreadable.

    Treating an unreadable queue as empty would export/prune/import
    against a fiction and could overwrite real data.
    """
    normal = read_urls(CFG.list_file)
    priority = read_urls(CFG.priority_box)
    if normal is None or priority is None:
        return None
    return normal, priority


def _standalone_action(args: argparse.Namespace) -> Optional[int]:
    """--status/--export-queue (read-only) and, under the instance
    lock, --prune-dead/--import-queue. None = not a standalone run.

    --dry-run previews every standalone action and writes nothing.
    """
    if args.status:
        queues = _read_both_queues()
        if queues is None:
            cprint("[FATAL] A queue file is unreadable right now", "red")
            return 1
        normal, priority = queues
        print(format_status_table(normal, priority, load_thread_status()))
        return 0
    if args.export_queue is not None:
        queues = _read_both_queues()
        if queues is None:
            cprint("[FATAL] A queue file is unreadable right now", "red")
            return 1
        normal, priority = queues
        if args.dry_run:
            if is_runtime_path(args.export_queue):
                cprint(
                    "[FATAL] Refusing to overwrite the monitor's own "
                    f"file: {args.export_queue}",
                    "red",
                )
                return 1
            cprint(
                f"[DRY-RUN] Export would write {len(priority)} priority + "
                f"{len(normal)} normal threads -> {args.export_queue}; "
                "nothing written",
                "yellow",
            )
            return 0
        try:
            export_queue_file(args.export_queue, normal, priority)
        except OSError as error:
            cprint(f"[FATAL] Could not export queue: {error}", "red")
            return 1
        print(
            f"[EXPORT] {len(priority)} priority + {len(normal)} normal "
            f"threads -> {args.export_queue}"
        )
        return 0
    if args.prune_dead:
        if args.dry_run:
            queues = _read_both_queues()
            if queues is None:
                cprint("[FATAL] A queue file is unreadable right now", "red")
                return 1
            normal, priority = queues
            status = load_thread_status()
            count = sum(
                1
                for url in normal + priority
                if is_terminal(status, url)
            )
            cprint(
                f"[DRY-RUN] Prune would remove {count} "
                "dead/archived/unsupported thread(s); nothing written",
                "yellow",
            )
            return 0
        if _read_both_queues() is None:
            cprint("[FATAL] A queue file is unreadable right now", "red")
            return 1
        removed = prune_dead_threads()
        if removed < 0:
            cprint("[FATAL] Prune did not complete; see warning above", "red")
            return 1
        print(f"[PRUNE] Removed {removed} dead/archived/unsupported thread(s)")
        return 0
    if args.import_queue is not None:
        try:
            in_priority, in_normal, invalid, truncated = import_queue_file_split(
                args.import_queue
            )
        except (OSError, ValueError) as error:
            cprint(f"[FATAL] Could not import queue: {error}", "red")
            return 1
        queues = _read_both_queues()
        if queues is None:
            cprint("[FATAL] A queue file is unreadable right now", "red")
            return 1
        normal, priority = queues
        _m, added_priority, dup_p = merge_url_lists(
            priority + normal, in_priority
        )
        _m, added_normal, dup_n = merge_url_lists(
            priority + normal + added_priority, in_normal
        )
        room = max(0, MAX_QUEUE_URLS - len(priority) - len(normal))
        overflow = max(0, len(added_priority) + len(added_normal) - room)
        added_priority = added_priority[:room]
        added_normal = added_normal[: max(0, room - len(added_priority))]
        added = added_priority + added_normal
        duplicates = dup_p + dup_n
        notes = ""
        if duplicates:
            notes += f", {len(duplicates)} already queued"
        if invalid:
            notes += f", {invalid} invalid line(s) skipped"
        if overflow:
            notes += f", {overflow} skipped (queue full)"
        if truncated:
            notes += f", {truncated} over the {MAX_QUEUE_URLS} import cap"
        if args.dry_run:
            cprint(
                f"[DRY-RUN] Import would add {len(added)} thread(s)"
                f"{notes}; nothing written",
                "yellow",
            )
            return 0
        # Re-importing a queued-but-dead thread is user intent to
        # recheck it, same as re-adding a removed one: clear marks
        # for duplicates too. Clear after each successful queue
        # write so a partial failure can't strand a dead mark on a
        # thread that did get queued.
        def clear_marks(urls) -> None:
            if urls:
                status = load_thread_status()
                if clear_terminal_status(status, urls):
                    save_thread_status(status)

        clear_marks(duplicates)
        if added_priority:
            if not safe_write(
                CFG.priority_box,
                "\n".join(priority + added_priority) + "\n",
            ):
                return 1
            clear_marks(added_priority)
        if added_normal:
            if not safe_write(
                CFG.list_file, "\n".join(normal + added_normal) + "\n"
            ):
                return 1
            clear_marks(added_normal)
        print(f"[IMPORT] Added {len(added)} thread(s){notes}")
        return 0
    return None


def main(argv: Optional[List[str]] = None, working_directory: Optional[Path] = None) -> int:
    """Entry point. Returns a process exit code (GUI calls this in-process)."""
    global CFG, stop_file, QUIET, DRY_RUN, FATAL_STOP
    args = build_parser().parse_args(argv)
    QUIET = bool(args.quiet)
    DRY_RUN = bool(args.dry_run)
    FATAL_STOP = False

    standalone_flags = [
        name
        for name, active in (
            ("--status", args.status),
            ("--prune-dead", args.prune_dead),
            ("--export-queue", args.export_queue is not None),
            ("--import-queue", args.import_queue is not None),
        )
        if active
    ]
    if len(standalone_flags) > 1:
        build_parser().error(
            "choose only one of " + ", ".join(standalone_flags)
        )
    if args.self_test:
        if standalone_flags or args.summary_file is not None or args.loops is not None:
            build_parser().error(
                "--self-test cannot be combined with other actions"
            )
        return run_self_test()
    if standalone_flags and args.summary_file is not None:
        build_parser().error(
            "--summary-file only applies to a monitoring run, not "
            + standalone_flags[0]
        )
    if standalone_flags and args.notify:
        build_parser().error(
            "--notify only applies to a monitoring run, not "
            + standalone_flags[0]
        )
    if standalone_flags and args.loops is not None:
        build_parser().error(
            "--loops only applies to a monitoring run, not "
            + standalone_flags[0]
        )
    stop_event.clear()
    stop_file = args.stop_file
    if stop_file is not None and not stop_file.parent.exists():
        cprint(f"[WARN] Stop file folder does not exist: {stop_file.parent}", "yellow")
    if working_directory is not None:
        directory = working_directory.resolve()
        CFG = replace(
            CFG,
            list_file=directory / CFG.list_file.name,
            log_file=directory / CFG.log_file.name,
            new_box=directory / CFG.new_box.name,
            priority_box=directory / CFG.priority_box.name,
            pause_file=directory / CFG.pause_file.name,
            stats_file=directory / CFG.stats_file.name,
            fail_log=directory / CFG.fail_log.name,
            status_file=directory / CFG.status_file.name,
        )
    # Per-run options are set explicitly every call so a GUI re-run
    # never inherits the previous run's flags.
    CFG = replace(
        CFG,
        auto_remove_dead=bool(args.auto_remove_dead),
        jitter_seconds=float(args.jitter),
        limit_rate=args.limit_rate or "",
        max_retries=int(args.retries),
        notify=bool(args.notify),
        use_archive_fallback=not args.no_archive,
    )
    read_only = args.status or args.export_queue is not None
    if args.dry_run or read_only:
        # A dry run (and read-only actions) modify nothing - not even
        # the lock file.
        standalone = _standalone_action(args)
        return standalone if standalone is not None else _run_monitor(args)
    with instance_lock(CFG.list_file.parent) as acquired:
        if not acquired:
            cprint(
                "[FATAL] Another monitor is already using this folder. "
                "Stop it first, or choose a different working folder.",
                "red",
            )
            return 1
        standalone = _standalone_action(args)
        return standalone if standalone is not None else _run_monitor(args)


def _run_monitor(args: argparse.Namespace) -> int:
    def clear_screen() -> None:
        if args.no_clear or not IS_TTY:
            return
        if USE_COLOR:
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
        elif os.name == "nt":
            subprocess.run(["cmd", "/c", "cls"], check=False)
        else:
            subprocess.run(["clear"], check=False)

    clear_screen()
    cprint("=" * 79, "cyan")
    cprint(f"  4CHAN THREAD MONITOR - v{VERSION}", "cyan")
    cprint("=" * 79, "cyan")
    print()
    if args.dry_run:
        cprint("[DRY-RUN MODE] No files will be downloaded", "yellow")
        print()
        cprint("[STARTUP] dry-run (gallery-dl check skipped)", "gray")
        print()
    else:
        try:
            ver = check_gallery_dl()
        except RuntimeError as error:
            cprint(f"[FATAL] {error}", "red")
            return 1
        if not args.no_update_check:
            check_pypi_update(ver)
    sanitize_list(dry_run=args.dry_run)

    if args.loops is not None:
        max_loops = args.loops
    else:
        cprint("How many monitor cycles to run? (0 = run forever)", "white")
        try:
            max_loops = prompt_loop_count()
        except EOFError:
            cprint(
                "[EXIT] No input available. Pass --loops N for unattended runs "
                "(0 = run forever).",
                "yellow",
            )
            return 2
        except KeyboardInterrupt:
            print()
            cprint("[EXIT] Interrupted at prompt, exiting.", "yellow")
            return 130
        print()
        clear_screen()
    if args.dry_run and max_loops == 0:
        # A dry run rests 0s between cycles, so "forever" would spin
        # preview cycles at full speed. Preview one cycle instead.
        cprint("[DRY-RUN] Previewing one cycle (0 = forever does not "
               "apply to dry-run)", "yellow")
        max_loops = 1

    totals = load_stats()
    totals["TOTAL_SESSIONS"] += 1
    # Loaded read-only in dry-run (to preview dead-thread skips);
    # only ever written back in a real run.
    thread_status = load_thread_status()
    if not args.dry_run:
        # Garbage-collect status for threads no longer queued (or in
        # the drop-box) so the file can't grow without bound; a
        # re-added thread is rechecked anyway.
        known_urls = read_urls(CFG.list_file)
        known_prio = read_urls(CFG.priority_box)
        known_box = read_urls(CFG.new_box)
        if known_urls is not None and known_prio is not None:
            known_keys = {
                dedupe_key(u)
                for u in known_urls + known_prio + (known_box or [])
            }
            stale = [k for k in thread_status if k not in known_keys]
            for key in stale:
                thread_status.pop(key, None)
            if stale:
                save_thread_status(thread_status)

    def persist_status() -> None:
        if not args.dry_run:
            save_thread_status(thread_status)

    def on_signal(signum, frame):
        if stop_event.is_set():
            cprint("\n[FORCE EXIT] Terminating...", "red")
            proc = current_proc
            if proc is not None:
                kill_tree(proc)
            os._exit(1)
        stop_event.set()
        cprint("\n[INTERRUPTED] Stopping gracefully...", "yellow")

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGINT, on_signal)
        for sig_name in ("SIGBREAK", "SIGTERM"):
            if hasattr(signal, sig_name):
                signal.signal(getattr(signal, sig_name), on_signal)

    current_loop = 0
    pending_counters: Optional[Dict[str, int]] = None
    pending_dead: List[str] = []

    try:
        while not stop_event.is_set():
            wait_if_paused()
            if stop_event.is_set():
                break
            # A thread the user deliberately re-adds via the drop-box
            # gets rechecked even if previously marked dead.
            added_urls = [] if args.dry_run else absorb_new_box_urls()
            if clear_terminal_status(thread_status, added_urls):
                persist_status()
            queue_urls = read_urls(CFG.list_file)
            prio_urls = read_urls(CFG.priority_box)
            if args.dry_run and queue_urls is not None:
                drop_urls = read_urls(CFG.new_box) or []
                if drop_urls:
                    queue_urls, _added, _dupes = merge_url_lists(
                        queue_urls, drop_urls
                    )
            if queue_urls is None or prio_urls is None:
                if args.dry_run or max_loops > 0:
                    cprint(
                        "[FATAL] Thread list is locked/unreadable "
                        "(too large or not readable); exiting",
                        "red",
                    )
                    return 1
                cprint("[WARN] Thread list is locked/unreadable, retrying in 10s", "yellow")
                if interruptible_sleep(10):
                    break
                continue
            prio_keys = {dedupe_key(u) for u in prio_urls}
            all_jobs = [("PRIORITY", u) for u in prio_urls] + [
                ("NORMAL", u) for u in queue_urls if dedupe_key(u) not in prio_keys
            ]
            # Marked dead/archived/unsupported threads are not retried.
            jobs = [(label, u) for label, u in all_jobs if not is_terminal(thread_status, u)]
            dead_skipped = [u for _label, u in all_jobs if is_terminal(thread_status, u)]
            if dead_skipped:
                verb = "removing" if CFG.auto_remove_dead else "skipped, kept in queue"
                cprint(
                    f"[DEAD] {len(dead_skipped)} marked dead/archived/unsupported "
                    f"thread(s) {verb}",
                    "yellow",
                )
            if not jobs and dead_skipped and max_loops == 0 and not args.dry_run:
                if CFG.auto_remove_dead:
                    for key in remove_dead_keys(dead_skipped):
                        thread_status.pop(key, None)
                    persist_status()
                    continue
                cprint("[WAIT] Only dead threads queued. Waiting 60s for new URLs...", "yellow")
                if interruptible_sleep(jittered(60)):
                    break
                clear_screen()
                continue
            if not jobs and not dead_skipped:
                if args.dry_run or max_loops > 0:
                    cprint(f"[WAIT] No threads queued ({CFG.list_file}).", "yellow")
                    break
                cprint(f"[WAIT] No threads queued ({CFG.list_file}). Waiting 60s...", "yellow")
                if interruptible_sleep(60):
                    break
                clear_screen()
                continue
            queue_size = len(jobs)
            current_loop += 1
            totals["TOTAL_CYCLES"] += 1
            thread_sleep = CFG.base_thread_sleep
            cycle_sleep = CFG.base_cycle_sleep
            if queue_size <= 2:
                thread_sleep, cycle_sleep = CFG.max_thread_sleep, CFG.idle_cycle_sleep
            elif queue_size >= 10:
                thread_sleep, cycle_sleep = CFG.min_thread_sleep, CFG.busy_cycle_sleep
            cprint("=" * 79, "cyan")
            cprint(
                f" CYCLE: {current_loop} | TIME: {datetime.now().strftime('%H:%M:%S')} | QUEUE: {queue_size} | SLEEP: {thread_sleep}s",
                "cyan",
            )
            if args.dry_run:
                cprint(" MODE: DRY-RUN", "yellow")
            cprint("=" * 79, "cyan")
            print()
            counters = {
                "CYCLE_SUCCESS": 0,
                "CYCLE_404": 0,
                "CYCLE_ARCHIVED": 0,
                "CYCLE_BLOCKED": 0,
                "CYCLE_FAILED": 0,
                "CYCLE_SKIPPED": 0,
                "CYCLE_UNSUPPORTED": 0,
                "CYCLE_DEAD_SKIPPED": len(dead_skipped),
            }
            dead_accum: List[str] = list(dead_skipped) if CFG.auto_remove_dead else []
            pending_counters = counters
            pending_dead = dead_accum
            is_last_cycle = max_loops > 0 and current_loop >= max_loops
            for idx, (label, url) in enumerate(jobs):
                not_last_job = idx < queue_size - 1
                pause_s = jittered(thread_sleep) if not_last_job else 0
                has_more = not_last_job or not is_last_cycle
                if not process_thread(
                    url, label, args.dry_run, counters, dead_accum, pause_s,
                    has_more, not args.no_archive, status=thread_status,
                ):
                    break
                # Persist terminal marks immediately (a hard kill
                # must not resurrect dead threads) and batch the
                # rest every 10 threads.
                if is_terminal(thread_status, url) or (idx + 1) % 10 == 0:
                    persist_status()
            removed_keys = (
                remove_dead_keys(dead_accum)
                if dead_accum and CFG.auto_remove_dead
                else set()
            )
            removed_count = len(removed_keys)
            for key in removed_keys:
                thread_status.pop(key, None)
            persist_status()
            pending_dead = []
            for total_key, cycle_key in COUNTER_MAP.items():
                totals[total_key] += counters[cycle_key]
            pending_counters = None
            if not args.dry_run:
                save_stats(totals)
            if stop_event.is_set():
                cprint("\n[INTERRUPTED] Exiting..." if args.dry_run else "\n[INTERRUPTED] Stats saved, exiting...", "yellow")
                break
            print()
            cprint("-" * 71, "cyan")
            cprint(f" CYCLE {current_loop} SUMMARY", "cyan")
            cprint("-" * 71, "cyan")
            cprint(f"  Success     : {counters['CYCLE_SUCCESS']}", "green")
            cprint(f"  404 Dead    : {counters['CYCLE_404']}", "yellow")
            cprint(f"  Dead skipped: {counters['CYCLE_DEAD_SKIPPED']}", "gray")
            cprint(f"  Archived    : {counters['CYCLE_ARCHIVED']}", "cyan")
            cprint(f"  Blocked     : {counters['CYCLE_BLOCKED']}", "yellow")
            cprint(f"  Unsupported : {counters['CYCLE_UNSUPPORTED']}", "yellow")
            cprint(f"  Failed      : {counters['CYCLE_FAILED']}", "red")
            cprint(f"  Skipped     : {counters['CYCLE_SKIPPED']}", "gray")
            cprint("-" * 71, "cyan")
            cprint(
                f" ALL-TIME  Cycles:{totals['TOTAL_CYCLES']}  OK:{totals['TOTAL_SUCCESS']}  404:{totals['TOTAL_404']}  Archived:{totals['TOTAL_ARCHIVED']}  Blocked:{totals['TOTAL_BLOCKED']}  Failed:{totals['TOTAL_FAILED']}  Unsupported:{totals['TOTAL_UNSUPPORTED']}",
                "white",
            )
            cprint("-" * 71, "cyan")
            print()
            if is_last_cycle:
                cprint("[SYSTEM] Max cycles reached. Exiting.", "cyan")
                break
            if max_loops > 0 and removed_count > 0 and not (
                read_urls(CFG.list_file) or read_urls(CFG.priority_box) or CFG.new_box.exists()
            ):
                cprint("[WAIT] No threads remaining in queue. Exiting.", "yellow")
                break
            if args.dry_run or queue_size == 0:
                clear_screen()
                continue
            rest = jittered(cycle_sleep)
            cprint(f"[SYSTEM] Resting {rest:.0f}s...", "white")
            if interruptible_sleep(rest):
                break
            clear_screen()
    except KeyboardInterrupt:
        cprint("\n[INTERRUPTED] Saving...", "yellow")
        stop_event.set()
    finally:
        # An interrupted cycle still counts: fold its counters (and dead
        # threads found so far) into the lifetime totals before saving.
        if pending_dead and CFG.auto_remove_dead:
            for key in remove_dead_keys(pending_dead):
                thread_status.pop(key, None)
        if pending_counters is not None:
            for total_key, cycle_key in COUNTER_MAP.items():
                totals[total_key] += pending_counters[cycle_key]
        if args.dry_run and args.summary_file is not None:
            cprint(
                "[DRY-RUN] Summary file not written in dry-run mode",
                "yellow",
            )
        if not args.dry_run:
            save_stats(totals)
            persist_status()
            if args.summary_file is not None and is_runtime_path(
                args.summary_file
            ):
                cprint(
                    "[WARN] Refusing to overwrite the monitor's own "
                    f"file with the summary: {args.summary_file}",
                    "yellow",
                )
            elif args.summary_file is not None:
                summary = build_session_summary(
                    totals,
                    read_urls(CFG.list_file) or [],
                    read_urls(CFG.priority_box) or [],
                    thread_status,
                )
                if safe_write(args.summary_file, summary):
                    cprint(f"[SUMMARY] Written to {args.summary_file}", "cyan")
        proc = current_proc
        if proc is not None:
            kill_tree(proc)
    print()
    cprint("=" * 79, "cyan")
    cprint("  SESSION COMPLETE (interrupted)" if stop_event.is_set() else "  SESSION COMPLETE", "cyan")
    cprint("=" * 79, "cyan")
    cprint(f"  Sessions    : {totals['TOTAL_SESSIONS']}   (cycles: {totals['TOTAL_CYCLES']})", "white")
    cprint(f"  Success     : {totals['TOTAL_SUCCESS']}", "green")
    cprint(f"  404 Dead    : {totals['TOTAL_404']}", "yellow")
    cprint(f"  Archived    : {totals['TOTAL_ARCHIVED']}", "cyan")
    cprint(f"  Blocked     : {totals['TOTAL_BLOCKED']}", "yellow")
    cprint(f"  Failed      : {totals['TOTAL_FAILED']}", "red")
    cprint(f"  Unsupported : {totals['TOTAL_UNSUPPORTED']}", "yellow")
    cprint("=" * 79, "cyan")
    print()
    if CFG.notify and not args.dry_run and not stop_event.is_set():
        notify_completion()
    if sys.stdin is not None and sys.stdin.isatty() and not args.no_pause and not stop_event.is_set():
        press_any_key_to_exit()
    if FATAL_STOP:
        return 1
    return 130 if stop_event.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
