# 4chan Thread Monitor

[![CI](https://github.com/L1S24BSSE0071/4chan-monitor-python-version/actions/workflows/ci.yml/badge.svg)](https://github.com/L1S24BSSE0071/4chan-monitor-python-version/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

A robust, cross-platform Python monitor that keeps a list of 4chan threads downloaded using [gallery-dl](https://github.com/mikf/gallery-dl). It loops over your thread list, pulls down new media, marks dead threads and stops retrying them, backs off when rate-limited, and survives crashes and Ctrl+C without corrupting its files.

This is a Python rewrite of an earlier Windows batch script (`4chan-threads-monitor.bat`), built for reliability and easier maintenance.

## Features

- **Self-cleaning thread list**: strips BOMs, invisible/non-printable characters and blank lines, keeps only genuine `boards.4chan.org` / `boards.4channel.org` thread URLs (lookalike hosts, embedded credentials and other sites are rejected and reported), normalises them to a canonical form, and removes duplicates while preserving order
- **Priority queue**: threads in `priority_4chan.txt` are processed first in every cycle
- **Drop-box for new URLs**: paste links into `new_4chan.txt` at any time; they are merged into the main list on the next cycle (duplicates are reported and skipped), then the file is deleted
- **Pause / resume**: create `pause_4chan.txt` to pause, delete it to resume, no need to stop the script
- **Dead-thread handling**: dead/archived/unsupported threads are marked in `thread_status_4chan.json`, kept in the queue (shown as `[dead]` in the GUI) and skipped in later cycles instead of being retried forever. Delete them when you choose with **Prune dead** / `--prune-dead`, or opt into automatic removal (`--auto-remove-dead` / GUI checkbox). Rate limits trigger a cool-down and transient failures are retried
- **Automatic archive fallback**: when a 4chan thread returns 404, the monitor automatically checks matching third-party 4chan archives (`desuarchive.org`, `arch.b4k.co`, `4plebs.org`, `warosu.org`, `archive.palanq.win`, `thebarchive.com`, `archiveofsins.com`, and `archived.moe`) to recover any remaining posts/media before removing the thread from the active queue
- **Adaptive pacing**: sleeps shorter when the queue is large and longer when it is small
- **Atomic file writes**: list and stats files are written via temp file + `os.replace`, so a crash mid-write can't corrupt them
- **Graceful Ctrl+C**: the first press kills the running `gallery-dl` process and saves stats; the second forces an immediate exit
- **Hang protection**: any single `gallery-dl` run is killed after 10 minutes
- **Persistent statistics**: lifetime counters survive between sessions
- **Dry-run mode** that modifies nothing (it previews the queues plus the drop-box), a built-in **self-test**, and a unit-test suite (`tests/`)
- **Hardened inputs**: corrupt settings/stats/queue files are validated and size-capped, the failure log rotates instead of growing forever, a full disk stops the run instead of retrying, and the GUI only lists/opens downloaded files inside the working folder (never executables)
- **Single-instance lock**: two monitors (GUI and/or CLI) can't share one working folder and corrupt each other's queue/stats files
- **Per-thread status**: last checked, new/total file counts and state per thread, persisted across restarts; GUI queue shows `[dead]` / `[ok, 3 new 14:02]` suffixes, CLI `--status` prints the table
- **Queue import/export** (`.txt`/`.json`) in the GUI and via `--import-queue`/`--export-queue`, queue + downloaded-file filter boxes, open-thread-in-browser, session-summary export
- **Pacing controls**: jitter (random extra delay between threads/cycles), retries, and a download speed cap passed to `gallery-dl --limit-rate` (e.g. `500k`, `2.5M`), in the GUI options and CLI flags
- **GUI polish**: light/dark theme (remembered), status indicator, tooltips, keyboard shortcuts (F1 for help), multi-URL paste, downloaded-file totals with open-on-double-click, optional completion sound, and settings that persist between runs

## Requirements

- Python 3.9+ (Tkinter included with the standard Windows installer)
- [gallery-dl](https://github.com/mikf/gallery-dl) available on your `PATH`

The script itself uses only the Python standard library.

## Installation

```bash
git clone https://github.com/L1S24BSSE0071/4chan-monitor-python-version.git
cd 4chan-monitor-python-version
pip install -r requirements.txt
```

## Quick start

On Windows, double-click `Start-GUI.vbs`. It launches the GUI through `pythonw.exe`, without a command window, and shows an error dialog if Python cannot be found. You can also start it from PowerShell or Command Prompt with:

```powershell
pyw -3 .\4chan-Monitor-GUI.pyw
```

Add thread URLs to the normal or priority queue in the window (paste several at once, one per line or space-separated; duplicates across both queues are skipped), choose how many cycles to run (`0` means indefinitely), then select **Start monitoring**. If `gallery-dl` is missing or both queues are empty, the GUI tells you before starting instead of failing silently. Your theme, folder, cycle count and options are remembered for next time. The window sizes itself to the available screen and condenses its layout on shorter displays. While monitoring, new normal URLs are queued for the next cycle. The download panel lists file paths reported by gallery-dl and their actual on-disk sizes, with a running file count and total size; double-click a row (or select it and choose **Open selected**) to open the file. Files appear as gallery-dl reports them, including downloads recovered through archive mirrors and already-downloaded files gallery-dl skips. The full-width status line shows monitor state and download elapsed time without an estimated percentage. The GUI runs the monitor engine in-process, so it does not open a command terminal or launch a second copy of the monitor. Startup or runtime errors are shown directly; runtime details are saved to `4chan-Monitor-GUI.error.log` when possible.

To run the command-line version instead:

1. Create `threads_4chan.txt` in the folder you'll run the script from, with one thread URL per line:

   ```text
   https://boards.4chan.org/g/thread/123456789
   https://boards.4chan.org/wg/thread/987654321
   ```

2. Run the monitor:

   ```bash
   python 4chan-Monitor.py
   ```

3. When prompted, enter how many cycles to run (`0` = run forever).

Downloads are saved wherever gallery-dl is configured to put them. By default that is a `gallery-dl/` folder in the current working directory; change it in your [gallery-dl config](https://github.com/mikf/gallery-dl#configuration). gallery-dl skips files it has already downloaded, so re-checking a thread only fetches new media.

## Command-line options

| Option              | Description                                                                        |
| ------------------- | ---------------------------------------------------------------------------------- |
| `--loops N`         | Run `N` cycles, then exit. `0` means infinite. If omitted, you're asked at startup |
| `--dry-run`         | Print the `gallery-dl` command for each thread without downloading anything; also previews `--prune-dead`/`--import-queue`/`--export-queue` without writing |
| `--no-clear`        | Don't clear the terminal between cycles (useful for logs and CI)                   |
| `--no-pause`        | Don't wait for a key press before exiting                                          |
| `--no-update-check` | Skip the PyPI update check at startup                                              |
| `--no-archive`      | Skip third-party archive fallback when a 4chan thread returns 404                  |
| `--quiet`           | Suppress routine progress; warnings, errors and summary counters still print       |
| `--auto-remove-dead`| Delete dead/archived/unsupported threads (default: mark, keep, skip)                |
| `--jitter SECONDS`  | Add a random 0..SECONDS delay to pauses between threads/cycles (0-300)              |
| `--limit-rate RATE` | Cap download speed via `gallery-dl --limit-rate` (e.g. `500k`, `2.5M`)             |
| `--retries N`       | Retries per thread on transient errors (0-10, default 3)                            |
| `--notify`          | Play a completion sound when the session ends                                       |
| `--summary-file PATH`| Write a session summary (stats + per-thread status) to PATH at exit                |
| `--status`          | Print the per-thread status table and exit (modifies nothing)                       |
| `--prune-dead`      | Remove marked dead/archived/unsupported threads from the queues and exit            |
| `--export-queue PATH`| Export both queues to PATH (`.json` or `.txt`) and exit                            |
| `--import-queue PATH`| Import a `.json`/`.txt` queue file (JSON priority/normal split is preserved) and exit |
| `--stop-file PATH`  | Stop gracefully when the specified file exists                                    |
| `--self-test`       | Run the built-in sanity checks and exit                                            |
| `--help`            | Show usage information                                                             |
| `--version`         | Show the monitor version and exit                                                  |

Examples:

```bash
python 4chan-Monitor.py                              # interactive
python 4chan-Monitor.py --loops 0                    # run forever, no prompt
python 4chan-Monitor.py --dry-run --loops 1 --no-clear
python 4chan-Monitor.py --self-test
```

> **Tip:** for unattended runs (services, scheduled tasks), pass `--loops` and `--no-pause` so the script doesn't wait for input at startup or exit. Invalid or negative `--loops` values are rejected (they never silently mean "run forever"), and the exit code is `0` on a clean finish, `1` on a fatal startup error, `2` when no cycle count could be read, and `130` when interrupted with Ctrl+C.
>
> **Note:** `--dry-run` modifies nothing at all: no downloads, no queue sanitizing or drop-box merge (drop-box URLs are only previewed), no stats, not even the lock file. Combined with `--prune-dead`, `--import-queue` or `--export-queue` it previews that action instead of performing it. Only one standalone action (`--status`, `--prune-dead`, `--export-queue`, `--import-queue`) may be given per run. `--dry-run --loops 0` previews a single cycle and exits (a dry run has no rest between cycles, so "forever" would spin).

## Files

All files live in the directory you run the script from.

| File                 | Purpose                                                                                  |
| -------------------- | ---------------------------------------------------------------------------------------- |
| `threads_4chan.txt`  | Main queue, one URL per line. Cleaned on startup; dead threads stay listed, marked, until pruned |
| `priority_4chan.txt` | High-priority threads, processed first each cycle. Dead threads are marked and skipped until pruned |
| `new_4chan.txt`      | Drop new URLs here. They are merged into the main list and the file is deleted           |
| `pause_4chan.txt`    | Create this file to pause; delete it to resume                                           |
| `stop_4chan.txt`     | Created by the GUI to request a graceful stop; removed when the GUI exits               |
| `log_4chan.txt`      | Raw output of the most recent `gallery-dl` run (overwritten for each thread)             |
| `failures_4chan.txt` | Timestamped record of removals, blocks and failures (rotates at 1 MiB, keeping the newest half) |
| `stats_4chan.txt`    | Lifetime counters (`key=value` format, written atomically)                               |
| `monitor_4chan.lock` | Single-instance lock for the working folder (released automatically on exit/crash)       |
| `thread_status_4chan.json` | Per-thread state (waiting/ok/dead/archived/unsupported/blocked/error), last checked, new/total file counts |

## How it works

Each cycle the monitor:

1. Waits if `pause_4chan.txt` exists
2. Merges any URLs from `new_4chan.txt` into the main list
3. Reads the main and priority lists and picks pacing based on queue size
4. Processes `priority_4chan.txt` first, then the main list, running `gallery-dl --sleep-request 2.0 -- <url>` for each thread
5. Marks dead threads (removing them only with `--auto-remove-dead`), saves stats + per-thread status, prints a cycle summary
6. Rests before starting the next cycle

### Result handling

| What happened                                                              | Action                                                                                                     |
| -------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Exit code 0                                                                | Counted as success                                                                                         |
| Deleted individual image (`404`/`410` warning) in an otherwise live thread | Counted as success (partial download)                                                                      |
| Output contains `Unsupported URL`                                          | Marked unsupported and skipped (removed only with `--auto-remove-dead`)                                    |
| Exit code 0, or a `429`/`403` block anywhere in the output                 | Never marked dead: success counts as success, a block is transient and the thread stays queued             |
| Output contains thread `404`/`410` `HttpError` or `NotFoundError`          | Tries matching 4chan archive mirror(s) once (unless `--no-archive`), then marks the thread archived/dead and skips it in later cycles. If the archive check itself is rate-limited or fails transiently, the thread is kept retryable and rechecked next cycle instead of being marked dead |
| Extractor `429`/`403`/`ChallengeError`, or every image blocked            | Logged as blocked, pauses 5 minutes, thread stays in the queue (one blocked image in a downloaded thread is just a partial download) |
| Any other failure                                                          | Retried up to 3 times (10 s apart), then logged and kept for the next cycle                                |
| `gallery-dl` runs longer than 10 minutes                                   | Killed and treated as a failure                                                                            |

Dead/archived/unsupported threads are logged in `failures_4chan.txt`, marked in `thread_status_4chan.json`, and skipped in later cycles. They are only deleted from the queue files by `--prune-dead`, the GUI **Prune dead** button, or `--auto-remove-dead`.

### Adaptive pacing

| Queue size | Sleep between threads | Sleep between cycles |
| ---------- | --------------------- | -------------------- |
| 2 or fewer | 15 s                  | 60 s                 |
| 3 to 9     | 8 s                   | 30 s                 |
| 10 or more | 3 s                   | 15 s                 |

## Configuration

Settings are defined in the frozen `Config` dataclass near the top of the script:

| Setting                | Default | Meaning                                                      |
| ---------------------- | ------- | ------------------------------------------------------------ |
| `max_retries`          | `3`     | Retries per thread on a transient failure                    |
| `retry_sleep`          | `10`    | Seconds between retries                                      |
| `base_thread_sleep`    | `8`     | Normal pause between threads (s)                             |
| `min_thread_sleep`     | `3`     | Pause between threads when the queue is 10 or more (s)       |
| `max_thread_sleep`     | `15`    | Pause between threads when the queue is 2 or fewer (s)       |
| `base_cycle_sleep`     | `30`    | Normal pause between cycles (s)                              |
| `busy_cycle_sleep`     | `15`    | Pause between cycles when the queue is 10 or more (s)        |
| `idle_cycle_sleep`     | `60`    | Pause between cycles when the queue is 2 or fewer (s)        |
| `blocked_sleep`        | `300`   | Cool-down after a rate limit or Cloudflare block (s)         |
| `gallery_timeout`      | `600`   | Maximum runtime for one `gallery-dl` call (s)                |
| `sleep_request`        | `"2.0"` | Seconds passed to `gallery-dl --sleep-request`               |
| `use_archive_fallback` | `True`  | Check third-party archives once before marking a 404 thread dead |
| `auto_remove_dead`     | `False` | Delete dead threads instead of marking + skipping them       |
| `jitter_seconds`       | `0`     | Random extra delay added to thread/cycle pauses              |
| `limit_rate`           | `""`    | Download speed cap for `gallery-dl --limit-rate`             |
| `notify`               | `False` | Completion sound at session end                              |

File names are configured in the same place.

## Controls

| Action                   | Result                                                                   |
| ------------------------ | ------------------------------------------------------------------------ |
| `Ctrl+C` (once)          | Graceful stop: kills the current download, saves stats, prints a summary |
| `Ctrl+C` (twice)         | Force exit                                                               |
| Create `pause_4chan.txt` | Pause after the current thread                                           |
| Delete `pause_4chan.txt` | Resume                                                                   |

GUI shortcuts: `Ctrl+Enter` start, `Ctrl+P` pause/resume, `Ctrl+.` stop, `F5` refresh queues, `Ctrl+L` jump to the URL box, `Enter` in the URL box adds to the normal queue, `Delete` removes selected threads, `Ctrl+C` copies selected URLs, `Ctrl+O`/double-click opens the selected thread in your browser, `Ctrl+I` import, `Ctrl+E` export, `F1` help.

## Statistics

`stats_4chan.txt` keeps running totals across sessions:

```text
TOTAL_SESSIONS=0
TOTAL_CYCLES=0
TOTAL_SUCCESS=0
TOTAL_404=0
TOTAL_ARCHIVED=0
TOTAL_BLOCKED=0
TOTAL_FAILED=0
TOTAL_UNSUPPORTED=0
```

A per-cycle summary is printed after each cycle, and a full summary when the session ends.

## Troubleshooting

**`gallery-dl not found in PATH`**
Install it with `pip install gallery-dl` and make sure your Python scripts directory is on `PATH`. Check with `gallery-dl --version`. The GUI checks this before starting and shows the same guidance.

**`Another monitor is already using this folder`**
A GUI or CLI monitor is already running against that working folder. Stop it first, or pick a different folder — this lock prevents queue/stats corruption from two writers.

**Constant `[BLOCKED]` messages**
4chan or Cloudflare is rate-limiting you. Increase `base_thread_sleep` and `blocked_sleep`, or shorten your thread list.

**The script says the list is missing**
Create `threads_4chan.txt` in the folder you're running from, or drop URLs into `new_4chan.txt`.

**A thread is marked dead but should still be alive**
Check `failures_4chan.txt` for the reason, and `log_4chan.txt` for the last gallery-dl output. To make the monitor check it again, re-add it (GUI add, import, or the `new_4chan.txt` drop-box) — re-adding clears the dead mark even if it is still queued — or delete its entry from `thread_status_4chan.json` while the monitor is stopped.

## Development

```bash
python 4chan-Monitor.py --self-test          # built-in sanity checks
python -m unittest discover -s tests -v      # unit tests (no network, gallery-dl mocked)
ruff check .
```

CI (`.github/workflows/ci.yml`) runs Ruff, compile checks, the self-test and the unit tests on Windows and Ubuntu with Python 3.9 (the documented minimum) and 3.12. See `POLISH_NOTES.md` for the latest fix/polish changelog.

## Responsible use

Keep your request rates polite, respect 4chan's terms of service, and only archive content you are legally allowed to download and store.

## License

MIT
