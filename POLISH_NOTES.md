# Polish notes - v1.1.1 (2026-12-18)

Second, deeper audit pass after v1.1.0 shipped. Stdlib only, as before.

## Security / input hardening
- **Only genuine 4chan thread URLs are accepted now.** Lookalike hosts
  (`boards.4chan.org.evil.example`), embedded credentials
  (`user:pass@boards.4chan.org`), other sites, non-http(s) schemes and
  option-like strings are rejected; accepted URLs are normalised to
  `https://boards.4chan.org/<board>/thread/<id>`. Queue sanitising
  reports how many lines were dropped for this reason. Note: any
  non-4chan URLs previously kept in a queue file will be removed on
  the next startup (with the warning above).
- `gallery-dl` is invoked with `--` before the URL, so a URL can never
  be parsed as a command-line option.
- The GUI only lists downloaded files **inside the working folder**
  (a crafted gallery-dl output line can't surface arbitrary local
  files) and refuses to open executables/scripts on double-click.
- Settings file: known keys only, strict types (a `"false"` string no
  longer reads as true), size cap, atomic save. Queue files are
  size/URL-count capped; stats values are capped; the PyPI update
  check caps its response size.
- Failure-log entries are single-line (no log injection) and the log
  rotates at 1 MiB instead of growing forever.

## Reliability
- **Dry-run now modifies nothing**: no queue sanitising, no drop-box
  merge (drop-box URLs are previewed), no stats, no lock file.
- **Disk full stops the run** with a clear message instead of retrying
  every thread against a full drive.
- gallery-dl output is read tail-capped (4 MiB) for classification, so
  a huge thread can't exhaust memory; the GUI event drain and
  downloaded-size cache are capped; a single endless stdout line
  can't grow the GUI writer buffer without bound.
- Console output survives legacy Windows encodings (cp1252) by
  replacing unencodable characters instead of dropping the line.
- Stale temp cleanup only removes temps older than an hour.

## GUI / CLI polish
- Removing queued threads asks for confirmation (Delete key included).
- Tooltips appear after a short delay and stay on screen at edges.
- Window title shows the version; theme toggle also recolours the URL
  placeholder; cycle count is capped and validated consistently;
  invalid-URL message explains only 4chan thread URLs are accepted.
- New `--quiet` flag: suppresses routine progress, keeps warnings,
  errors and summary counters.

## Repo / CI
- `.gitignore` now covers all runtime files (queues, logs, stats,
  lock, `gallery-dl/` downloads, `*.part`) so they can't be committed
  by accident.
- README badges (CI, Python, license) and accuracy updates.
- CI finalized: checkout v6 / setup-python v5, Windows + Ubuntu,
  Python 3.9 (documented minimum; Linux job pins ubuntu-24.04 because
  ubuntu-latest/26.04 has no 3.9 build) and 3.12, concurrency
  cancellation, 15-minute timeout, least-privilege permissions,
  Ruff range-pinned. Dependabot also watches pip now.
- The workflow file itself still needs a one-time manual upload via
  the GitHub web UI (the Muse GitHub App lacks workflows permission);
  the CI badge activates after that.

## Verification (Linux VM, Windows target)
- `py_compile` clean; Ruff clean; `--self-test` 24/24.
- Unit tests: 30 pass (19 from v1.1.0 + 11 new: URL rejection,
  stats/queue caps, log rotation, disk-full stop, dry-run purity,
  quiet mode, settings validation, download containment).
- GUI smoke under Xvfb (1100x820 and 720x520, light + dark): add,
  theme toggle, remove confirmation decline/accept, download
  containment all behave.
- CI steps simulated locally in order: lint, compile, self-test,
  unit tests.

## Still to verify on Windows (Zohaib)
- Same list as v1.1.0, plus: first CI run after uploading
  `.github/workflows/ci.yml`, and queue files containing old
  non-4chan URLs being dropped with the new warning.

---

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
