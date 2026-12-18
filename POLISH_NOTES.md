# Polish notes - v1.1.0 (2026-12-18)

Fix-and-polish pass over the CLI (`4chan-Monitor.py`) and GUI
(`4chan-Monitor-GUI.pyw`). No new dependencies: stdlib only, gallery-dl
remains the single external tool.

## Bugs fixed

### High
- **Invalid cycle count meant "run forever".** `--loops -1`, a typo at the
  prompt, or just pressing Enter all silently became infinite mode.
  Invalid/negative values are now rejected, the prompt re-asks, and EOF
  exits with code 2 and guidance to pass `--loops`.
- **Two monitors could share one folder.** GUI + CLI (or two GUIs) writing
  the same queue/stats files could corrupt them. A single-instance OS
  file lock (`monitor_4chan.lock`) now guards the working folder; it is
  released automatically on exit or crash.
- **GUI hid fatal startup errors.** `gallery-dl` missing showed only
  "Monitor exited with code 1". The GUI now preflights gallery-dl with
  install guidance, and surfaces the real `[FATAL]` line if the engine
  stops. The engine raises instead of `sys.exit()`-ing inside the GUI
  worker thread.

### Medium
- Interrupted cycles lost their counters and dead-thread removals; both
  are now folded into lifetime stats on shutdown.
- Queue lists were disabled while monitoring, so they couldn't be
  scrolled or copied. They stay interactive; only removal is locked.
- Small-window layout starved the queue lists (unreadable slivers at
  720x520). Compact mode now hides the stats card, rebalances row
  weights, and keeps options on one row down to 680px wide.
- Pause/stop file races (file created externally between check and
  create) showed error dialogs; the UI now just syncs state.
- Closing the window after a failed stop request orphaned the monitor;
  the window now stays open so the error can be acted on.
- A stale stop marker blocked startup with no recourse; the GUI now
  offers to remove it. Empty queues prompt before starting a wait loop.
- `run_gallery_dl` could read stale log files when output files failed
  to open; output is decoded with replacement instead of dropping bytes.
- A broken GUI progress callback could kill a download; callbacks are
  now exception-isolated. The GUI stdout bridge is lock-guarded.

### Low
- URLs pasted as `<https://...>` or `(https://...).` were rejected or
  kept their punctuation; both forms parse cleanly now.
- Version strings disagreed (`V 1.0` banner vs `1.1` user agent); now a
  single `VERSION = "1.1.0"` plus a `--version` flag.
- Exit codes are meaningful: 0 clean, 1 fatal startup, 2 no cycle
  count, 130 interrupted.
- `os.system("cls"/"clear")` replaced with shell-free subprocess calls;
  broken-pipe on stdout no longer crashes the CLI.

## GUI polish
- Light/dark theme toggle, remembered with folder/cycles/options in a
  per-user settings file (`%APPDATA%\4chanThreadMonitor\settings.json`
  on Windows).
- Status dot (stopped/running/paused/stopping/error) beside the status
  line; tooltips on all main controls; high-DPI awareness on Windows.
- Paste multiple URLs at once; duplicates across both queues reported.
- Downloaded panel: running total size, empty-state row, already-skipped
  files (`# path` from gallery-dl) shown, double-click / Open selected.
- Shortcuts: Ctrl+Enter start, Ctrl+P pause, Ctrl+. stop, F5 refresh,
  Ctrl+L URL box, Delete remove selected, Ctrl+C copy selected URLs.
- URL placeholder text, empty-queue hint, folder field refreshes queues
  on Enter/focus-out.

## CLI polish
- `--help` with examples, `--version`, validated `--loops`, stop-file
  folder warning, shared helpers (`format_file_size`, `merge_url_lists`,
  `load_stats_from`) reused by the GUI instead of duplicated logic.

## Verification (Linux VM, Windows target)
- `py_compile` clean for both files.
- Built-in `--self-test`: 23/23 pass.
- Unit tests (`tests/test_monitor.py`, network/gallery-dl mocked):
  19 tests pass - parsing/dedupe, classification, loop-count validation,
  atomic writes/stats, drop-box merge, dead removal, instance lock,
  retry/blocked/dead/dry-run processing, GUI writer/settings helpers.
- Ruff clean with the committed `ruff.toml`.
- End-to-end CLI run against a fake `gallery-dl` in a temp folder:
  cycle, download, stats and lock file all correct; EOF at the prompt
  exits 2.
- GUI smoke-tested under Xvfb at 1100x820 and 720x520, light and dark,
  with screenshots inspected: multi-add + dedupe, priority add,
  downloaded totals, theme toggle, remove selected all work.

## Still to verify on Windows (Zohaib)
- `Start-GUI.vbs` launch, high-DPI scaling, dark theme with the native
  Windows ttk rendering, `os.startfile` open-file behaviour.
- Real gallery-dl run against a live thread (archive fallback included).
- Pause/resume/stop marker behaviour with the real engine timing.
