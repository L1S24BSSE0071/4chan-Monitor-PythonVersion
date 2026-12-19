# Polish notes - v1.2.5 (2026-12-19)

CI fix only (run #5 log supplied by Zohaib). No app behaviour
change.

- **WindowsPath instantiation on POSIX Python 3.9**: the sole
  ubuntu-24.04/3.9 failure was
  `test_runtime_path_windows_case_insensitive`, which mocks
  `os.name` to "nt"; `is_runtime_path` then constructed
  `Path("stop_4chan.txt")`, and Python 3.9 pathlib raises
  `NotImplementedError: cannot instantiate 'WindowsPath' on your
  system` (3.12 tolerates it, which is why only the 3.9 Linux job
  failed; tkinter was present and GUI tests ran). Runtime-file
  names are now plain strings joined onto the base path, so no
  Path flavour is constructed inside the function.

# Polish notes - v1.2.4 (2026-12-19)

CI fix only (run #4: both Windows jobs and ubuntu-latest/3.12
passed; ubuntu-24.04/3.9 still failed). No app behaviour change.

- **Broken-tkinter collection crash**: v1.2.3 tolerated a *missing*
  tkinter (`ModuleNotFoundError`), but a present-but-broken
  `_tkinter` on the setup-python 3.9 build raises plain
  `ImportError`/`OSError` instead (missing/incompatible
  `libtk8.6.so`/`libtcl8.6.so`, undefined symbols), which still
  killed test collection. The tolerant GUI import now covers any
  import failure that implicates tkinter/_tkinter/libtk/libtcl or
  raises `TclError`, skipping the 10 GUI-helper tests while engine
  tests run; unrelated GUI import errors still fail loudly. The
  GUI-helper tests never instantiate Tk/widgets, so no display is
  involved. Simulated locally with missing, broken-library, and
  TclError-raising tkinter stubs: suite passes with 10 skips each
  time. A Python 3.9 API audit found no post-3.9 runtime APIs in
  engine, GUI, or tests.

# Polish notes - v1.2.3 (2026-12-19)

CI fixes only (run #3: windows-latest 3.9/3.12 and
ubuntu-24.04/3.9 failed, ubuntu-latest/3.12 passed). No app
behaviour change; test suite made platform-honest.

- **Windows mode assertion**: `test_atomic_write_preserves_symlink_and_mode`
  asserted POSIX mode `0o640` after chmod; Windows chmod only
  honours the read-only bit (mode reports `0o666`), and elevated
  CI runners create symlinks so the skip never triggered. On
  Windows the test now asserts what the platform guarantees
  (symlink preserved, content replaced, file not read-only);
  the full mode equality stays on POSIX. App code unchanged.
- **tkinter collection crash**: tests imported the GUI module at
  collection time; setup-python 3.9 on ubuntu-24.04 has no
  tkinter (apt `python3-tk` covers only the system Python), so
  the whole suite died with `ModuleNotFoundError` before running
  a single engine test. A missing tkinter now skips the 10
  GUI-helper tests cleanly while engine tests still run; any
  other GUI import error still fails loudly.
- **Deep-nesting JSON test** reduced from 50,000 to 10,000
  levels: still far past the recursion limit (the intent), but
  gentler on the C stack, notably on Windows.

# Polish notes - v1.2.2 (2026-12-19)

Regression hunt over v1.2.1 (two independent read-only probes, CLI +
GUI under Xvfb, every finding reproduced before fixing). Stdlib
only; formats backward compatible; auto-deletion/notifications
still default off.

## High
- **GUI Export could overwrite the monitor's own files** in the
  chosen working folder (own-file check used the launch folder, not
  the selected one), and `stop_4chan.txt` / `monitor_4chan.lock`
  were missing from the refusal list entirely - exporting a summary
  over the stop file stopped a running monitor, and exporting over
  the lock file replaced the locked inode. Both fixed.
- **A 404 on the final retry was silently dropped** (the v1.2.1
  confirmation recheck consumed a retry attempt): no mark, no
  counter, no log. The recheck now gets its own attempt, including
  with `--retries 0`.

## Medium
- **Media-file 404s can never mark a thread dead**, whatever log
  category gallery-dl uses (`[http][error]` for an image URL
  previously classified dead); files downloaded in the same run
  also veto dead/unsupported marking. Thread/API/archive 404s
  still mark dead. (Research: gallery-dl logs deleted images under
  `[downloader.http]` and thread failures under the extractor
  category, but the category is not guaranteed across versions, so
  classification now keys off the URL in the error line.)
- **Small windows starved the queue lists** (unmapped/invisible at
  720x520-640): stats/downloads cards now hide on short windows so
  both lists stay visible.
- **Persisting settings silently rewrote invalid values**, worst
  case cycles -> 0 (run forever) on theme toggle/close. Invalid
  entries now keep their last valid saved value.
- **Dry-run hung on a pause marker** and `--dry-run --loops 0`
  spun preview cycles at full speed; dry-run ignores pause and
  previews one cycle for loops=0.
- **Lock-open failure crashed** GUI callbacks (lock path is a
  directory / unwritable folder); now reported as not-acquired.
- **Re-adding a still-queued dead thread** (GUI add, CLI/GUI
  import, drop-box) now clears the dead mark - explicit re-add
  means recheck. Import/drop-box partial failures no longer strand
  marks; dead-mark clearing failures surface instead of silently
  reporting success.
- Archive recovery counts files on disk even if the archive run
  then hit an error/block; downloaded-file counting ignores
  non-path stdout chatter; drop-box absorb no longer duplicates
  priority threads into normal when the priority queue is
  unreadable; auto-remove keeps marks when a queue is unreadable.
- Disk-full now exits 1 (fatal), not 130 (interrupted), and the
  completion sound no longer plays for interrupted/external stops.
- Export to a symlink loop tracebacked; clean error now. Queue
  sanitize warns when truncating over the 10,000 cap instead of
  silently dropping URLs. `--prune-dead` on an unreadable queue
  exits 1 like the other standalone actions.
- **Archive fallback transient failures no longer terminal-mark**
  (CLI probe report follow-up): a rate-limited / timed-out /
  network-error archive check previously printed "Not found in any
  archive" and marked the thread dead forever. It now stays
  retryable next cycle (blocked pauses like a normal rate-limit);
  only a confirmed archive miss marks dead.
- Prune failures (unreadable queue, corrupt status file, failed
  rewrite) now report failure - CLI exit 1, GUI error dialog -
  instead of exit 0 / "Pruned". Import reports URLs dropped by the
  10,000 cap instead of silently truncating. Dry-run export preview
  refuses the monitor's own files like the real export.
- Classification survives timestamped gallery-dl `output.log`
  formats and the old "No suitable extractor found" wording;
  `--limit-rate` magnitude is suffix-aware (`100000G` rejected,
  `100001` bytes/s accepted); status `last_checked` tolerates
  timezone travel (2-day future window); status cap covers both
  queues (20,000 marks); own-file check is case-insensitive on
  Windows (`THREADS_4CHAN.TXT`).

## Low / polish
- Hidden-selection memory expires for removed threads and folder
  switches (no resurrecting auto-selected rows); evicted download
  rows re-insert when re-reported; Ctrl+Enter/Ctrl+./Ctrl+P work
  from entries, Ctrl+E/I/P/L are case-insensitive; error dialogs no
  longer hold the instance lock; Export/Summary on a nonexistent
  folder error instead of writing empty files; prune counts unique
  threads; BOM-prefixed settings load; removing from one queue
  keeps status if the thread remains in the other.

## Verification (Linux VM, Windows target)
- Ruff 0.17.8 clean; `py_compile` clean.
- `--self-test` 34/34 (2 new). Unit tests: 81 pass (25 new).
- GUI smoke under Xvfb at 1100x820, 720x520, 720x640, 900x600:
  lists mapped at every size, persist-invalid-cycles, selection
  expiry, own-file export refusal.
- Dry-run tree-hash identical across monitor/prune/export/import.
- CI steps simulated locally in order; workflow unchanged.

## Still to verify on Windows (Zohaib)
- See `4chan-monitor-verify-steps.md`: CI result, Start-GUI.vbs,
  themes, small window, dry-run, one live run, dead-thread marking,
  pause/stop timing, completion sound.

---

# Polish notes - v1.2.1 (2026-12-19)

Adversarial bug-hunt pass over v1.2.0 (two independent read-only
hunts, CLI + GUI, every finding reproduced before fixing). Stdlib
only; settings/queue/status formats unchanged and backward
compatible; auto-deletion and notifications still default off.

## High
- **Corrupt settings could crash the GUI at startup.** A hand-edited
  `cycles` value like "\u00b2" (isdigit() is true, int() raises) or a
  multi-thousand-digit string killed `load_settings`; the same value
  typed in the GUI crashed the theme toggle. Settings validation is
  now strict ASCII with length caps, and never raises.
- **`--dry-run --prune-dead` actually pruned.** Dry-run now previews
  prune/import/export and writes nothing (hash-verified, including
  the status file); conflicting standalone flags are rejected
  (exit 2) instead of silently taking precedence.

## Medium
- **False dead-marking paths closed.** Classification precedence is
  now: exit code 0 wins over error text; a 429/403/Cloudflare block
  (transient) wins over 404/unsupported in the same output; log
  patterns are anchored to line starts so a downloaded path
  containing bracketed text can't look like an error log line. A
  404 is confirmed with one recheck before terminal marking
  (transient CDN 404s), archive "recovery" requires at least one
  actual file (empty/log-only archive output no longer counts),
  and a single blocked image in a downloaded thread is a partial
  download instead of a 5-minute whole-queue pause.
- **Import flattened the priority queue into normal.** JSON
  priority/normal split is preserved on import (GUI + CLI);
  wrong-shaped JSON errors instead of silently importing nothing;
  invalid lines are counted and reported.
- **Multi-URL paste dropped all but the first URL per line.**
  Space-separated URLs on one line all parse now.
- **Prune/remove could drop dead marks for threads still queued**
  when a queue was unreadable or its rewrite failed; marks are now
  kept in that case. Prune dialog/status counts only queued dead
  threads (stale marks are cleaned silently).
- **Re-adding a dead thread now rechecks it** (GUI add/import,
  CLI import, drop-box): the terminal mark is cleared on re-add,
  and GUI remove forgets status. Previously it stayed skipped
  forever with no visible reason.
- **Export/summary could overwrite the monitor's own files**
  (queue/status/stats); refused now. Unreadable queues error
  instead of exporting as empty.
- **GUI options/folder/cycles weren't saved on close**, and accepted
  cycle values like `1_0`/`+5` silently reset to 0 (run forever) on
  restart. Settings persist on close and values are normalised;
  jitter/retries get the same validation dialogs as cycles/rate.
- **GUI queue edits now take the instance lock**, so they can't race
  a CLI monitor using the same folder.
- Deep-nesting JSON (status/import/settings) raised RecursionError
  tracebacks; parsers now reject it cleanly. Drop-box absorb is
  size/queue capped and warns on invalid lines; import/add respect
  the 10,000 queue cap. Unreadable queue on a finite run exits
  instead of retrying forever; dry-run no longer rests in real time
  between cycles. Archive fallback stops on disk-full and doesn't
  hammer remaining archives when rate-limited.

## Low / polish
- Limit-rate validation: ASCII only, zero and absurd magnitudes
  rejected (GUI + CLI + settings); invalid rates no longer persist.
  Strict ASCII numeric parsing for loops/jitter/retries/cycles
  (no underscores/signs/non-ASCII digits), loops capped at 100,000.
- Queue filter matches the visible status suffix (`dead`, `ok`);
  selection survives filter hide/unhide; double-click acts on the
  clicked row only (empty area opens nothing); Ctrl+E/I/P no longer
  hijack text editing in entries; small windows keep header + queue
  header reachable; nonexistent working folder is an error, not
  empty queues; downloaded-rows cap counts filter-detached rows;
  export/summary status is running-aware and summary reads fresh
  state; completion sound only on normal completion, once.
- Status entries: canonical URL (leading-zero thread ids dedupe),
  strict last-checked timestamps (garbage/future cleared), ranked
  cap on load/save so terminal marks survive truncation.
  `atomic_write` preserves symlinks and file permissions.

## Verification (Linux VM, Windows target)
- Ruff 0.17.8 clean; `py_compile` clean; Python 3.9 grammar check.
- `--self-test` 32/32 (4 new). Unit tests: 56 pass (16 new
  regression tests pinning the bugs above).
- GUI smoke under Xvfb at 1100x820 and 720x520: suffix filter,
  selection memory, garbage-cycles theme toggle, double-click row
  accuracy, prune count, small-window headers, download cap under
  filter, persist-on-close.
- Fuzz: 20,000 URL mutations never accept a non-4chan host; 3,000
  random-corrupt files through status/queue/stats/settings parsers
  with no tracebacks; dry-run tree-hash identical across monitor,
  prune, export, import and summary modes.
- CI steps simulated locally in order (lint, compile, self-test,
  unit tests); workflow file unchanged.

## Still to verify on Windows (Zohaib)
- Previous list, plus: first CI run result, completion sound,
  open-in-browser/folder, native rendering at minimum window size,
  and dead-marking/re-adding against his real queues.

---

# Polish notes - v1.2.0 (2026-12-18)

Feature + optimization pass. Stdlib only, as before; old settings
files load unchanged (new keys are optional).

## New features
- **Dead threads are marked, kept, and skipped** instead of being
  silently deleted and (previously) re-checked until removal. State
  lives in `thread_status_4chan.json`; delete marked threads with
  `--prune-dead` / GUI **Prune dead**, or opt back into automatic
  deletion with `--auto-remove-dead` / the GUI checkbox.
- **Per-thread status**: state (waiting/ok/dead/archived/unsupported/
  blocked/error), last checked, last-new and total file counts,
  persisted across restarts. GUI queues show `[dead]` /
  `[ok, 3 new 14:02]` suffixes and a dead count; CLI `--status`
  prints the table; cycle/session summaries count dead-skipped.
- **Queue import/export** (`.txt`/`.json`) in the GUI (Ctrl+I/Ctrl+E)
  and CLI (`--import-queue`/`--export-queue`), with the usual strict
  URL validation and duplicate reporting.
- **Filter boxes** for both queues and the downloaded-files list;
  **Open in browser** for the selected thread (button, Ctrl+O,
  double-click); **Open folder** for downloads; **Export summary**
  (GUI button and CLI `--summary-file`).
- **Pacing controls**: jitter (random 0..N s extra delay between
  threads/cycles/retries), retries (0-10), and a download speed cap
  passed through to `gallery-dl --limit-rate` (flag verified against
  the gallery-dl man page; values like `500k`/`2.5M` validated).
  GUI options persist; CLI: `--jitter`, `--retries`, `--limit-rate`.
- **Completion sound** toggle (default off, failure-safe): GUI
  checkbox + `--notify`. **Help dialog** (F1 / Help button) listing
  shortcuts and the dead-thread behaviour.
- Skipped: board/filename folder organization (gallery-dl config
  already owns output layout; overriding it here would fight user
  configs) and Windows toast notifications (sound + status line cover
  it without PowerShell fragility).

## Dry-run verification
- End-to-end with a synthetic queue/priority/drop-box/status/stats/
  settings folder and a fake `gallery-dl` on PATH: SHA-256 tree hash
  identical before/after, fake gallery-dl never invoked, dead thread
  previewed as skipped, drop-box URLs previewed, `--limit-rate`
  shown in the previewed command. Locked in by unit tests (dry-run
  with status + drop-box modifies nothing; dead marks never persist
  from a dry run).

## Optimization (synthetic load, before -> after)
- GUI re-recording 2,000 already-listed files: 1308 ms -> 106 ms
  (path->row dict instead of scanning every row per file; cached
  resolved parent/base instead of realpath per file).
- GUI recording 2,000 new files: 426 ms -> 209 ms (same caching,
  placeholder flag instead of `get_children()` checks, no forced
  scroll per file).
- GUI queue refresh with unchanged files: 4.8 ms -> ~0 ms (mtime/size
  signature cache; the 1.5 s auto-refresh no longer re-reads and
  re-renders 1,000-URL queues when nothing changed).
- Queue list replacement (1,000 rows): 3.2 ms -> 2.0 ms (single
  multi-item insert).
- GUI stdout bridge, 20k lines in one chunk: 10.7 ms -> 6.1 ms
  (split once instead of repeated slicing).
- Status file writes are batched (every 25 threads + cycle end)
  instead of an atomic rewrite per thread.
- Queue sanitize reads each file once (was twice); result
  classification searches stdout/stderr in place instead of joining
  multi-MiB copies (measured roughly neutral, ~26-28 ms on a
  3.3 MiB log; kept for the memory saving).

## Fixes along the way
- Dry-run sanitize warning said invalid lines "will be removed";
  now "would be removed" in dry-run.
- Invalid cycle-count dialog showed a literal `{MAX_CYCLES}`.
- Options card wraps retries/speed onto a third row below 820 px
  instead of overflowing small windows.

## Verification (Linux VM, Windows target)
- `py_compile` clean; Ruff 0.17.8 clean; `--self-test` 28/28.
- Unit tests: 40 pass (30 previous + 10 new: status roundtrip/
  corruption, prune, dead-marked-kept-and-skipped across two cycles,
  auto-remove, dry-run purity with status, import/export + standalone
  actions, limit-rate/jitter/command, file counting/summary, GUI
  settings v1.2 + backward compatibility, writer large chunk).
- GUI smoke under Xvfb at 1100x820 and 720x520, light + dark:
  status suffixes/dead count, queue filter, copy bare URL, open in
  browser, new options persistence, download filter, help, prune,
  export queue/summary all behave; options card fits both widths.
- CI file unchanged (still valid; no new steps needed).

## Still to verify on Windows (Zohaib)
- Previous list, plus: completion sound, open-in-browser/folder,
  first CI run after uploading `.github/workflows/ci.yml`, and that
  threads marked dead in `thread_status_4chan.json` look right in
  the GUI against his real queues.

---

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
