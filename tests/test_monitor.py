"""Unit tests for the monitor engine and GUI helpers.

No network and no gallery-dl: subprocess-facing code is mocked.
Run:  python -m unittest discover -s tests -v
"""

import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_module(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


monitor = load_module("chan_monitor_core_test", "4chan-Monitor.py")

# The GUI module imports tkinter at module level. CI's setup-python
# builds (notably 3.9 on ubuntu-24.04) may not ship a working one, and
# the apt python3-tk package only covers the system Python. Worse, a
# present-but-broken _tkinter raises plain ImportError/OSError (missing
# or incompatible libtk/libtcl shared libraries), not
# ModuleNotFoundError. Engine tests must still run there, so an
# unavailable tkinter skips GUI-helper tests instead of killing test
# collection. Any other GUI import error still fails loudly.
def _is_tkinter_unavailable(exc):
    """True if exc means tkinter itself is missing or unusable."""
    name = getattr(exc, "name", None)
    if name and (
        name == "tkinter" or name.startswith("tkinter.")
        or name == "_tkinter"
    ):
        return True
    if type(exc).__name__ == "TclError":
        return True
    if type(exc).__module__.startswith("tkinter"):
        return True
    if isinstance(exc, (ImportError, OSError)):
        message = str(exc).lower()
        return any(
            token in message
            for token in (
                "tkinter", "_tkinter", "libtk", "libtcl",
                "tk8.", "tcl8.",
            )
        )
    return False


try:
    gui = load_module("chan_monitor_gui_test", "4chan-Monitor-GUI.pyw")
    GUI_IMPORT_ERROR = None
except Exception as exc:  # noqa: BLE001 - re-raised unless tkinter
    if not _is_tkinter_unavailable(exc):
        raise
    sys.modules.pop("chan_monitor_gui_test", None)
    gui = None
    GUI_IMPORT_ERROR = exc

requires_gui = unittest.skipUnless(
    gui is not None, f"GUI module unavailable: {GUI_IMPORT_ERROR}"
)


class TkinterUnavailableTest(unittest.TestCase):
    def test_import_failure_variants(self):
        missing = ModuleNotFoundError(
            "No module named 'tkinter'", name="tkinter"
        )
        self.assertTrue(_is_tkinter_unavailable(missing))
        broken_lib = ImportError(
            "libtk8.6.so.0: cannot open shared object file: "
            "No such file or directory"
        )
        self.assertTrue(_is_tkinter_unavailable(broken_lib))
        undefined = ImportError(
            "/path/_tkinter.cpython-39-x86_64-linux-gnu.so: "
            "undefined symbol: Tcl_CreateInterp"
        )
        self.assertTrue(_is_tkinter_unavailable(undefined))
        os_error = OSError("libtcl8.6.so.0: cannot open shared object")
        self.assertTrue(_is_tkinter_unavailable(os_error))

        class TclError(Exception):
            pass

        self.assertTrue(
            _is_tkinter_unavailable(TclError("no display name"))
        )
        # Unrelated GUI import errors must still fail loudly.
        self.assertFalse(
            _is_tkinter_unavailable(
                ModuleNotFoundError(
                    "No module named 'requests'", name="requests"
                )
            )
        )
        self.assertFalse(
            _is_tkinter_unavailable(
                ImportError("cannot import name 'helper' from 'engine'")
            )
        )
        self.assertFalse(
            _is_tkinter_unavailable(
                OSError("Permission denied: 4chan-Monitor-GUI.pyw")
            )
        )
        self.assertFalse(
            _is_tkinter_unavailable(RuntimeError("tkinter exploded"))
        )


class ParseUrlsTest(unittest.TestCase):
    def test_dedupe_bom_quotes_case_fragments(self):
        text = (
            "\ufeffhttps://boards.4chan.org/g/thread/123#p9\n"
            "https://boards.4channel.org/g/thread/123/slug\n"
            '" https://boards.4chan.org/a/thread/5 " # note\n'
            "HTTPS://BOARDS.4CHAN.ORG/V/THREAD/77\n"
            "not a url\nhttps://\n"
        )
        self.assertEqual(
            monitor.parse_urls(text),
            [
                "https://boards.4chan.org/g/thread/123",
                "https://boards.4chan.org/a/thread/5",
                "https://boards.4chan.org/v/thread/77",
            ],
        )

    def test_angle_brackets_and_punctuation(self):
        self.assertEqual(
            monitor.parse_urls(
                "<https://boards.4chan.org/g/thread/42>.\n"
                "(https://boards.4chan.org/a/thread/7),"
            ),
            [
                "https://boards.4chan.org/g/thread/42",
                "https://boards.4chan.org/a/thread/7",
            ],
        )

    def test_merge_url_lists(self):
        merged, added, dupes = monitor.merge_url_lists(
            ["https://boards.4chan.org/g/thread/1"],
            [
                "https://boards.4channel.org/g/thread/1/x",
                "https://boards.4chan.org/g/thread/2",
                "https://boards.4chan.org/g/thread/2",
            ],
        )
        self.assertEqual(len(merged), 2)
        self.assertEqual(added, ["https://boards.4chan.org/g/thread/2"])
        self.assertEqual(len(dupes), 2)

    def test_archive_urls(self):
        self.assertEqual(
            monitor.archive_urls_for("https://boards.4chan.org/wg/thread/99"),
            ["https://archive.palanq.win/wg/thread/99", "https://archived.moe/wg/thread/99"],
        )
        self.assertEqual(monitor.archive_urls_for("https://example.com/x"), [])


class ClassifyTest(unittest.TestCase):
    def test_thread_gone_vs_file_gone(self):
        dead = monitor.RunResult(4, err="[4chan][error] HttpError: '404 Not Found' for 'u'")
        partial = monitor.RunResult(
            4,
            err="[downloader.http][warning] '404 Not Found' for 'i'\n"
            "[download][error] Failed to download 1.jpg",
        )
        self.assertEqual(monitor.classify(dead), "dead")
        self.assertEqual(monitor.classify(partial), "partial")

    def test_blocked_unsupported_ok_error(self):
        self.assertEqual(
            monitor.classify(monitor.RunResult(4, err="[4chan][error] HttpError: '429 x'")),
            "blocked",
        )
        self.assertEqual(
            monitor.classify(monitor.RunResult(64, err="[gallery-dl][error] Unsupported URL 'u'")),
            "unsupported",
        )
        self.assertEqual(monitor.classify(monitor.RunResult(0, out="./a/404.jpg")), "ok")
        self.assertEqual(
            monitor.classify(monitor.RunResult(4, err="[4chan][error] ConnectionError: x")),
            "error",
        )


class LoopCountTest(unittest.TestCase):
    def test_invalid_never_infinite(self):
        for bad in ("-1", "abc", "", "1.5", "  "):
            self.assertIsNone(monitor.parse_loop_count(bad), bad)
        self.assertEqual(monitor.parse_loop_count("0"), 0)
        self.assertEqual(monitor.parse_loop_count(" 3 "), 3)

    def test_argparse_rejects_negative(self):
        with self.assertRaises(SystemExit):
            monitor.build_parser().parse_args(["--loops", "-2"])


class FileStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old_cfg = monitor.CFG
        monitor.CFG = replace(
            monitor.CFG,
            list_file=self.dir / "threads_4chan.txt",
            log_file=self.dir / "log_4chan.txt",
            new_box=self.dir / "new_4chan.txt",
            priority_box=self.dir / "priority_4chan.txt",
            pause_file=self.dir / "pause_4chan.txt",
            stats_file=self.dir / "stats_4chan.txt",
            fail_log=self.dir / "failures_4chan.txt",
        )
        monitor.stop_event.clear()

    def tearDown(self):
        monitor.CFG = self.old_cfg
        monitor.stop_event.clear()
        self.tmp.cleanup()

    def test_atomic_write_and_stats_roundtrip(self):
        stats = dict(monitor.DEFAULT_STATS, TOTAL_SUCCESS=7, TOTAL_CYCLES=2)
        monitor.save_stats(stats)
        self.assertEqual(monitor.load_stats()["TOTAL_SUCCESS"], 7)
        self.assertEqual(monitor.load_stats_from(self.dir / "missing.txt")["TOTAL_SUCCESS"], 0)
        leftovers = list(self.dir.glob(".*.tmp"))
        self.assertEqual(leftovers, [])

    def test_absorb_new_box_dedupes_and_deletes(self):
        monitor.CFG.list_file.write_text("https://boards.4chan.org/g/thread/1\n")
        monitor.CFG.new_box.write_text(
            "https://boards.4channel.org/g/thread/1/slug\n"
            "https://boards.4chan.org/g/thread/2\n"
        )
        # Added + already-queued duplicate (re-adding means recheck,
        # so duplicates are reported back for dead-mark clearing).
        self.assertEqual(monitor.absorb_new_box(), 2)
        self.assertFalse(monitor.CFG.new_box.exists())
        self.assertEqual(
            monitor.read_urls(monitor.CFG.list_file),
            ["https://boards.4chan.org/g/thread/1", "https://boards.4chan.org/g/thread/2"],
        )

    def test_remove_dead_from_both_queues(self):
        url = "https://boards.4chan.org/g/thread/9"
        monitor.CFG.list_file.write_text(url + "\nhttps://boards.4chan.org/g/thread/10\n")
        monitor.CFG.priority_box.write_text(url + "\n")
        self.assertEqual(monitor.remove_dead([url]), 1)
        self.assertEqual(monitor.read_urls(monitor.CFG.priority_box), [])

    def test_instance_lock_excludes_second_holder(self):
        with monitor.instance_lock(self.dir) as first:
            self.assertTrue(first)
            with monitor.instance_lock(self.dir) as second:
                self.assertFalse(second)
        with monitor.instance_lock(self.dir) as third:
            self.assertTrue(third)


class ProcessThreadTest(unittest.TestCase):
    def setUp(self):
        monitor.stop_event.clear()

    def tearDown(self):
        monitor.stop_event.clear()

    def counters(self):
        return {}

    def test_retry_then_success(self):
        results = [
            monitor.RunResult(4, err="[4chan][error] ConnectionError: x"),
            monitor.RunResult(0, out="./gallery-dl/a.jpg"),
        ]
        counters = self.counters()
        with mock.patch.object(monitor, "run_gallery_dl", side_effect=results), \
                mock.patch.object(monitor, "interruptible_sleep", return_value=False), \
                mock.patch.object(monitor, "wait_if_paused"):
            ok = monitor.process_thread(
                "https://boards.4chan.org/g/thread/1", "NORMAL", False,
                counters, [], 0,
            )
        self.assertTrue(ok)
        self.assertEqual(counters["CYCLE_SUCCESS"], 1)

    def test_dead_thread_goes_to_dead_list_without_archive(self):
        counters, dead = self.counters(), []
        result = monitor.RunResult(4, err="[4chan][error] HttpError: '404 Not Found'")
        with mock.patch.object(monitor, "run_gallery_dl", return_value=result), \
                mock.patch.object(monitor, "interruptible_sleep", return_value=False), \
                mock.patch.object(monitor, "wait_if_paused"), \
                mock.patch.object(monitor, "log_failure"):
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/1", "NORMAL", False,
                counters, dead, 0, use_archive=False,
            )
        self.assertEqual(dead, ["https://boards.4chan.org/g/thread/1"])
        self.assertEqual(counters["CYCLE_404"], 1)

    def test_blocked_sleeps_and_keeps_thread(self):
        counters, dead = self.counters(), []
        result = monitor.RunResult(4, err="[4chan][error] HttpError: '429 Too Many'")
        with mock.patch.object(monitor, "run_gallery_dl", return_value=result), \
                mock.patch.object(monitor, "wait_if_paused"), \
                mock.patch.object(monitor, "log_failure"), \
                mock.patch.object(
                    monitor, "interruptible_sleep", return_value=False
                ) as sleep:
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/1", "NORMAL", False,
                counters, dead, 0,
            )
        sleep.assert_called_once_with(monitor.CFG.blocked_sleep)
        self.assertEqual(dead, [])
        self.assertEqual(counters["CYCLE_BLOCKED"], 1)

    def test_dry_run_never_calls_gallery_dl(self):
        counters = self.counters()
        with mock.patch.object(monitor, "run_gallery_dl") as run, \
                mock.patch.object(monitor, "wait_if_paused"):
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/1", "NORMAL", True,
                counters, [], 0,
            )
        run.assert_not_called()
        self.assertEqual(counters["CYCLE_SKIPPED"], 1)


class GuiHelperTest(unittest.TestCase):
    @requires_gui
    def test_queue_writer_filters_and_remembers_fatal(self):
        import queue as queue_module

        events = queue_module.Queue()
        writer = gui.QueueWriter(events)
        writer.write("[STARTUP] Checking gallery-dl...\nrandom noise\n")
        writer.write("[FATAL] gallery-dl not found")
        writer.flush()
        lines = [events.get_nowait()[1] for _ in range(events.qsize())]
        self.assertIn("[STARTUP] Checking gallery-dl...", lines)
        self.assertNotIn("random noise", lines)
        self.assertEqual(writer.last_fatal, "[FATAL] gallery-dl not found")

    def test_format_file_size_shared(self):
        self.assertEqual(monitor.format_file_size(0), "0 B")
        self.assertEqual(monitor.format_file_size(1536), "1.5 KiB")
        self.assertEqual(monitor.format_file_size(5 * 1024 * 1024), "5.0 MiB")

    @requires_gui
    def test_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            with mock.patch.object(gui, "settings_path", return_value=path):
                gui.save_settings({"theme": "dark"})
                self.assertEqual(gui.load_settings(), {"theme": "dark"})


if __name__ == "__main__":
    unittest.main()


class SecurityAndReliabilityTest(unittest.TestCase):
    def test_lookalike_credentials_and_foreign_urls_rejected(self):
        text = "\n".join([
            "https://boards.4chan.org.evil.example/g/thread/1",
            "https://user:pass@boards.4chan.org/g/thread/2",
            "https://example.com/g/thread/3",
            "ftp://boards.4chan.org/g/thread/4",
            "--config=/tmp/evil",
            "https://boards.4chan.org/g/thread/5/slug?x=1#y",
            "http://boards.4channel.org/a/thread/6",
        ])
        self.assertEqual(
            monitor.parse_urls(text),
            [
                "https://boards.4chan.org/g/thread/5",
                "https://boards.4chan.org/a/thread/6",
            ],
        )

    def test_stats_values_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stats.txt"
            path.write_text("TOTAL_SUCCESS=999999999999999999\nTOTAL_CYCLES=-5\n")
            stats = monitor.load_stats_from(path)
            self.assertEqual(stats["TOTAL_SUCCESS"], monitor.MAX_STATS_VALUE)
            self.assertEqual(stats["TOTAL_CYCLES"], 0)

    def test_oversized_queue_file_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "threads.txt"
            path.write_bytes(b"x" * (monitor.MAX_QUEUE_BYTES + 1))
            self.assertIsNone(monitor.read_urls(path))

    def test_log_failure_rotates_and_sanitises(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg = monitor.CFG
            monitor.CFG = replace(old_cfg, fail_log=Path(tmp) / "failures.txt")
            try:
                monitor.CFG.fail_log.write_text(
                    "old line\n" * 200_000, encoding="utf-8"
                )
                monitor.log_failure("boom\ninjected second line")
                content = monitor.CFG.fail_log.read_text(encoding="utf-8")
            finally:
                monitor.CFG = old_cfg
            self.assertLess(len(content), monitor.FAIL_LOG_MAX_BYTES)
            self.assertIn("boom injected second line", content)
            self.assertNotIn("\ninjected", content)

    def test_disk_full_stops_instead_of_retrying(self):
        counters = {}
        result = monitor.RunResult(
            4, err="[download][error] OSError: [Errno 28] No space left on device"
        )
        monitor.stop_event.clear()
        try:
            with mock.patch.object(monitor, "run_gallery_dl", return_value=result), \
                    mock.patch.object(monitor, "wait_if_paused"), \
                    mock.patch.object(monitor, "log_failure"):
                ok = monitor.process_thread(
                    "https://boards.4chan.org/g/thread/1", "NORMAL", False,
                    counters, [], 0,
                )
            self.assertFalse(ok)
            self.assertTrue(monitor.stop_event.is_set())
            self.assertEqual(counters["CYCLE_FAILED"], 1)
        finally:
            monitor.stop_event.clear()

    def test_dry_run_modifies_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            queue = folder / "threads_4chan.txt"
            drop = folder / "new_4chan.txt"
            queue.write_text("not a url\nhttps://boards.4chan.org/g/thread/1\n")
            drop.write_text("https://boards.4chan.org/g/thread/2\n")
            before = {p.name: p.read_bytes() for p in folder.iterdir()}
            code = monitor.main(
                ["--dry-run", "--loops", "1", "--no-clear", "--no-pause", "--quiet"],
                working_directory=folder,
            )
            after = {p.name: p.read_bytes() for p in folder.iterdir()}
            self.assertEqual(code, 0)
            self.assertEqual(before, after)

    def test_quiet_suppresses_info_not_warnings(self):
        import io

        out = io.StringIO()
        old_quiet = monitor.QUIET
        monitor.QUIET = True
        try:
            with mock.patch.object(monitor.sys, "stdout", out):
                monitor.cprint("info line", "white")
                monitor.cprint("warn line", "yellow")
        finally:
            monitor.QUIET = old_quiet
        self.assertNotIn("info line", out.getvalue())
        self.assertIn("warn line", out.getvalue())


class GuiHardeningTest(unittest.TestCase):
    @requires_gui
    def test_settings_validation(self):
        clean = gui._valid_settings({
            "theme": "dark",
            "data_dir": 123,
            "check_updates": "false",
            "use_archive": True,
            "cycles": "999999999",
            "unknown": "x",
        })
        self.assertEqual(clean, {"theme": "dark", "use_archive": True})
        self.assertEqual(gui._valid_settings({"cycles": 5}), {"cycles": "5"})
        self.assertEqual(gui._valid_settings("nope"), {})

    @requires_gui
    def test_corrupt_settings_file_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{not json", encoding="utf-8")
            with mock.patch.object(gui, "settings_path", return_value=path):
                self.assertEqual(gui.load_settings(), {})

    @requires_gui
    def test_download_path_containment(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "work"
            base.mkdir()
            inside = base / "gallery-dl" / "a.jpg"
            inside.parent.mkdir()
            inside.write_bytes(b"x")
            outside = Path(tmp) / "secret.txt"
            outside.write_bytes(b"x")
            self.assertTrue(gui._is_within(base, inside))
            self.assertFalse(gui._is_within(base, outside))
            self.assertFalse(gui._is_within(base, base / ".." / "secret.txt"))

    @requires_gui
    def test_queue_writer_pending_capped(self):
        import queue as queue_module

        writer = gui.QueueWriter(queue_module.Queue())
        writer.write("x" * 300_000)
        self.assertLessEqual(len(writer.pending), 100_000)


class ThreadStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old_cfg = monitor.CFG
        monitor.CFG = replace(
            monitor.CFG,
            list_file=self.dir / "threads_4chan.txt",
            log_file=self.dir / "log_4chan.txt",
            new_box=self.dir / "new_4chan.txt",
            priority_box=self.dir / "priority_4chan.txt",
            pause_file=self.dir / "pause_4chan.txt",
            stats_file=self.dir / "stats_4chan.txt",
            fail_log=self.dir / "failures_4chan.txt",
            status_file=self.dir / "thread_status_4chan.json",
            auto_remove_dead=False,
            jitter_seconds=0.0,
            limit_rate="",
            retry_sleep=0,
        )
        monitor.stop_event.clear()

    def tearDown(self):
        monitor.CFG = self.old_cfg
        monitor.stop_event.clear()
        self.tmp.cleanup()

    def test_status_roundtrip_and_corrupt_file(self):
        status = {}
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/1", "ok", new_files=4
        )
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/2", "dead", error="404"
        )
        self.assertTrue(monitor.save_thread_status(status))
        loaded = monitor.load_thread_status()
        self.assertEqual(loaded["g/1"]["total_files"], 4)
        self.assertTrue(monitor.is_terminal(loaded, "https://boards.4chan.org/g/thread/2"))
        self.assertEqual(monitor.status_suffix(loaded["g/2"]), "dead")
        monitor.CFG.status_file.write_text("{corrupt", encoding="utf-8")
        self.assertEqual(monitor.load_thread_status(), {})
        monitor.CFG.status_file.write_text(
            '{"g/1": {"url": "https://evil.example/g/thread/1", "state": "dead"},'
            ' "g/2": {"url": "https://boards.4chan.org/g/thread/2", "state": "bogus"}}',
            encoding="utf-8",
        )
        self.assertEqual(monitor.load_thread_status(), {})

    def test_prune_dead_threads(self):
        monitor.CFG.list_file.write_text(
            "https://boards.4chan.org/g/thread/1\n"
            "https://boards.4chan.org/g/thread/2\n"
        )
        status = {}
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/1", "archived"
        )
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/2", "ok", new_files=1
        )
        monitor.save_thread_status(status)
        self.assertEqual(monitor.prune_dead_threads(self.dir), 1)
        self.assertEqual(
            monitor.read_urls(monitor.CFG.list_file),
            ["https://boards.4chan.org/g/thread/2"],
        )
        self.assertNotIn("g/1", monitor.load_thread_status())

    def _run_main_with_fake_gallery(self, results_by_url, extra_args):
        calls = []

        def fake_run(url):
            calls.append(url)
            return results_by_url[url]

        with mock.patch.object(monitor, "check_gallery_dl", return_value="1.0"), \
                mock.patch.object(monitor, "run_gallery_dl", side_effect=fake_run), \
                mock.patch.object(monitor, "interruptible_sleep", return_value=False), \
                mock.patch.object(monitor, "log_failure"):
            code = monitor.main(
                ["--loops", "2", "--no-clear", "--no-pause",
                 "--no-update-check", "--quiet"] + extra_args,
                working_directory=self.dir,
            )
        return code, calls

    def test_dead_thread_marked_kept_and_skipped_next_cycle(self):
        dead_url = "https://boards.4chan.org/g/thread/1"
        ok_url = "https://boards.4chan.org/g/thread/2"
        monitor.CFG.list_file.write_text(dead_url + "\n" + ok_url + "\n")
        results = {
            dead_url: monitor.RunResult(4, err="[4chan][error] HttpError: '404 Not Found'"),
            ok_url: monitor.RunResult(0, out="./gallery-dl/a.jpg\n# ./gallery-dl/b.jpg\n"),
        }
        code, calls = self._run_main_with_fake_gallery(results, ["--no-archive"])
        self.assertEqual(code, 0)
        # Dead thread confirmed once (transient-404 guard), then
        # skipped in cycle 2; kept in queue.
        self.assertEqual(calls.count(dead_url), 2)
        self.assertEqual(calls.count(ok_url), 2)
        self.assertIn(dead_url, monitor.read_urls(monitor.CFG.list_file))
        status = monitor.load_thread_status()
        self.assertEqual(status["g/1"]["state"], "dead")
        self.assertEqual(status["g/2"]["state"], "ok")
        self.assertEqual(status["g/2"]["last_new"], 1)
        self.assertEqual(status["g/2"]["total_files"], 2)

    def test_auto_remove_dead_deletes_from_queue(self):
        dead_url = "https://boards.4chan.org/g/thread/1"
        monitor.CFG.list_file.write_text(dead_url + "\n")
        results = {
            dead_url: monitor.RunResult(4, err="[4chan][error] HttpError: '404 Not Found'"),
        }
        code, _calls = self._run_main_with_fake_gallery(
            results, ["--no-archive", "--auto-remove-dead"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(monitor.read_urls(monitor.CFG.list_file), [])

    def test_dry_run_with_status_and_dropbox_modifies_nothing(self):
        monitor.CFG.list_file.write_text("https://boards.4chan.org/g/thread/1\n")
        monitor.CFG.new_box.write_text("https://boards.4chan.org/g/thread/2\n")
        status = {}
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/1", "dead"
        )
        monitor.save_thread_status(status)
        before = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        code = monitor.main(
            ["--dry-run", "--loops", "1", "--no-clear", "--no-pause"],
            working_directory=self.dir,
        )
        after = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        self.assertEqual(code, 0)
        self.assertEqual(before, after)

    def test_import_export_roundtrip_and_standalone_actions(self):
        monitor.CFG.list_file.write_text("https://boards.4chan.org/g/thread/1\n")
        monitor.CFG.priority_box.write_text("https://boards.4chan.org/a/thread/2\n")
        export_path = self.dir / "queue.json"
        code = monitor.main(
            ["--export-queue", str(export_path), "--quiet"],
            working_directory=self.dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            monitor.import_queue_file(export_path),
            ["https://boards.4chan.org/a/thread/2",
             "https://boards.4chan.org/g/thread/1"],
        )
        txt_path = self.dir / "queue.txt"
        monitor.export_queue_file(
            txt_path,
            ["https://boards.4chan.org/g/thread/1"],
            ["https://boards.4chan.org/a/thread/2"],
        )
        self.assertEqual(len(monitor.import_queue_file(txt_path)), 2)
        # Import into a fresh folder merges and dedupes.
        monitor.CFG.list_file.write_text("https://boards.4chan.org/g/thread/1\n")
        code = monitor.main(
            ["--import-queue", str(export_path), "--quiet"],
            working_directory=self.dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(monitor.read_urls(monitor.CFG.list_file)), 1)
        # --status and --prune-dead exit cleanly.
        self.assertEqual(
            monitor.main(["--status"], working_directory=self.dir), 0
        )
        self.assertEqual(
            monitor.main(["--prune-dead", "--quiet"], working_directory=self.dir), 0
        )

    def test_limit_rate_jitter_and_command(self):
        self.assertTrue(monitor.validate_limit_rate("500k"))
        self.assertTrue(monitor.validate_limit_rate("2.5M"))
        for bad in ("", "-5", "500x", "1;rm -rf", "800k-2M"):
            self.assertFalse(monitor.validate_limit_rate(bad), bad)
        monitor.CFG = replace(monitor.CFG, limit_rate="500k", jitter_seconds=5.0)
        cmd = monitor.gallery_dl_command("https://boards.4chan.org/g/thread/1")
        self.assertIn("--limit-rate", cmd)
        self.assertEqual(cmd[-2:], ["--", "https://boards.4chan.org/g/thread/1"])
        with mock.patch.object(monitor.random, "uniform", return_value=2.5):
            self.assertEqual(monitor.jittered(10), 12.5)
        monitor.CFG = replace(monitor.CFG, jitter_seconds=0.0)
        self.assertEqual(monitor.jittered(10), 10)

    def test_count_downloaded_files_and_summary(self):
        self.assertEqual(
            monitor.count_downloaded_files("./a.jpg\n# ./b.jpg\n[info] x\n\n./c.webm"),
            (2, 1),
        )
        status = {}
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/1", "dead"
        )
        summary = monitor.build_session_summary(
            dict(monitor.DEFAULT_STATS, TOTAL_SUCCESS=3),
            ["https://boards.4chan.org/g/thread/1"], [], status,
        )
        self.assertIn("1 marked dead", summary)
        self.assertIn("OK: 3", summary)


class GuiSettingsV12Test(unittest.TestCase):
    @requires_gui
    def test_new_settings_keys_and_backward_compatibility(self):
        old = gui._valid_settings({"theme": "dark", "cycles": "2"})
        self.assertEqual(old, {"theme": "dark", "cycles": "2"})
        clean = gui._valid_settings({
            "auto_remove_dead": True,
            "notify_sound": "yes",
            "jitter_seconds": 15,
            "retries": 99,
            "limit_rate": "500k",
        })
        self.assertEqual(
            clean,
            {"auto_remove_dead": True, "jitter_seconds": 15,
             "limit_rate": "500k"},
        )

    @requires_gui
    def test_queue_writer_large_chunk(self):
        import queue as queue_module

        events = queue_module.Queue()
        writer = gui.QueueWriter(events)
        writer.write("".join(f"[OK] thread {i}\n" for i in range(5000)))
        self.assertEqual(events.qsize(), 5000)
        self.assertEqual(writer.pending, "")


class V121RegressionTest(unittest.TestCase):
    """Adversarial-pass fixes: each test pins a confirmed v1.2.0 bug."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old_cfg = monitor.CFG
        monitor.CFG = replace(
            monitor.CFG,
            list_file=self.dir / "threads_4chan.txt",
            log_file=self.dir / "log_4chan.txt",
            new_box=self.dir / "new_4chan.txt",
            priority_box=self.dir / "priority_4chan.txt",
            pause_file=self.dir / "pause_4chan.txt",
            stats_file=self.dir / "stats_4chan.txt",
            fail_log=self.dir / "failures_4chan.txt",
            status_file=self.dir / "thread_status_4chan.json",
            auto_remove_dead=False,
            jitter_seconds=0.0,
            limit_rate="",
            retry_sleep=0,
        )
        monitor.stop_event.clear()

    def tearDown(self):
        monitor.CFG = self.old_cfg
        monitor.stop_event.clear()
        self.tmp.cleanup()

    def test_classify_precedence_never_false_dead(self):
        dead = "[4chan][error] HttpError: '404 Not Found' for 'u'\n"
        blocked = "[4chan][error] HttpError: '429 Too Many Requests'\n"
        unsupported = "[gallery-dl][error] Unsupported URL 'x'\n"
        # Exit 0 wins over error text (recovered warnings).
        self.assertEqual(monitor.classify(monitor.RunResult(0, err=dead)), "ok")
        self.assertEqual(
            monitor.classify(monitor.RunResult(0, err=unsupported)), "ok"
        )
        # Transient block wins over terminal signals in same output.
        self.assertEqual(
            monitor.classify(monitor.RunResult(4, err=blocked + dead)),
            "blocked",
        )
        self.assertEqual(
            monitor.classify(monitor.RunResult(4, err=blocked + unsupported)),
            "blocked",
        )
        # Downloaded paths containing log-like text are not log lines.
        trap = "./x/[4chan][error] HttpError: '404 Not Found'.jpg\n"
        self.assertEqual(monitor.classify(monitor.RunResult(0, out=trap)), "ok")
        trap2 = "./x/[gallery-dl][error] Unsupported URL.jpg\n"
        self.assertEqual(
            monitor.classify(monitor.RunResult(4, out=trap2)), "error"
        )

    def test_dry_run_standalone_actions_modify_nothing(self):
        monitor.CFG.list_file.write_text(
            "https://boards.4chan.org/g/thread/1\n"
            "https://boards.4chan.org/g/thread/2\n"
        )
        status = {}
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/1", "dead"
        )
        monitor.save_thread_status(status)
        before = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        for argv in (
            ["--dry-run", "--prune-dead"],
            ["--dry-run", "--export-queue", str(self.dir / "out.json")],
        ):
            code = monitor.main(argv, working_directory=self.dir)
            self.assertEqual(code, 0, argv)
        after = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        self.assertEqual(before, after)

    def test_conflicting_standalone_flags_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            monitor.main(
                ["--status", "--prune-dead"], working_directory=self.dir
            )
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit):
            monitor.main(
                ["--status", "--summary-file", str(self.dir / "s.txt")],
                working_directory=self.dir,
            )

    def test_import_keeps_priority_split_and_reports_invalid(self):
        src = self.dir / "queue.json"
        src.write_text(
            '{"priority": ["https://boards.4chan.org/a/thread/7"],'
            ' "normal": ["https://boards.4chan.org/g/thread/8",'
            ' "https://example.com/g/thread/9", 42]}'
        )
        code = monitor.main(
            ["--import-queue", str(src), "--quiet"],
            working_directory=self.dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            monitor.read_urls(monitor.CFG.priority_box),
            ["https://boards.4chan.org/a/thread/7"],
        )
        self.assertEqual(
            monitor.read_urls(monitor.CFG.list_file),
            ["https://boards.4chan.org/g/thread/8"],
        )
        bad = self.dir / "bad.json"
        bad.write_text('{"priority": "https://boards.4chan.org/a/thread/7"}')
        with self.assertRaises(ValueError):
            monitor.import_queue_file_split(bad)

    def test_multi_url_line_and_strict_numbers(self):
        self.assertEqual(
            monitor.parse_urls(
                "https://boards.4chan.org/g/thread/1 "
                "https://boards.4chan.org/a/thread/2 # note "
                "https://boards.4chan.org/v/thread/3"
            ),
            [
                "https://boards.4chan.org/g/thread/1",
                "https://boards.4chan.org/a/thread/2",
            ],
        )
        for bad in ("1_0", "+5", "٥", "100001", "9" * 5000):
            self.assertIsNone(monitor.parse_loop_count(bad), bad)
        self.assertEqual(monitor.parse_loop_count(" 10 "), 10)
        for bad_rate in ("0", "0k", "0.0M", "٥٠٠k", "999999999G"):
            self.assertFalse(monitor.validate_limit_rate(bad_rate), bad_rate)

    def test_prune_keeps_marks_when_queue_unreadable(self):
        monitor.CFG.list_file.write_text(
            "https://boards.4chan.org/g/thread/1\n" + "x" * (6 * 1024 * 1024)
        )
        status = {}
        monitor.record_thread_result(
            status, "https://boards.4chan.org/g/thread/1", "dead"
        )
        monitor.save_thread_status(status)
        self.assertEqual(monitor.prune_dead_threads(self.dir), -1)
        self.assertIn("g/1", monitor.load_thread_status())

    def test_status_entry_validation_and_table_dead_count(self):
        monitor.CFG.status_file.write_text(
            '{"g/1": {"url": "https://boards.4channel.org/g/thread/1/slug",'
            ' "state": "ok", "last_checked": "0123456789ABCDEFGHIJ",'
            ' "last_new": 3},'
            ' "g/9": {"url": "https://boards.4chan.org/g/thread/9",'
            ' "state": "dead", "last_checked": "2999-01-01 00:00:00"}}'
        )
        loaded = monitor.load_thread_status()
        self.assertEqual(
            loaded["g/1"]["url"], "https://boards.4chan.org/g/thread/1"
        )
        self.assertEqual(loaded["g/1"]["last_checked"], "")
        self.assertEqual(loaded["g/9"]["last_checked"], "")
        self.assertEqual(monitor.status_suffix(loaded["g/1"]), "ok, 3 new")
        table = monitor.format_status_table(
            ["https://boards.4chan.org/g/thread/1"], [], loaded
        )
        self.assertIn("1 queued, 0 marked dead", table)

    def test_export_refuses_runtime_files(self):
        with self.assertRaises(OSError):
            monitor.export_queue_file(
                monitor.CFG.list_file,
                ["https://boards.4chan.org/g/thread/1"],
                [],
            )

    def test_readded_dead_thread_rechecked_via_dropbox(self):
        dead_url = "https://boards.4chan.org/g/thread/1"
        status = {}
        monitor.record_thread_result(status, dead_url, "dead")
        monitor.save_thread_status(status)
        monitor.CFG.new_box.write_text(dead_url + "\n")
        calls = []

        def fake_run(url):
            calls.append(url)
            return monitor.RunResult(0, out="./gallery-dl/a.jpg\n")

        with mock.patch.object(
            monitor, "check_gallery_dl", return_value="1.0"
        ), mock.patch.object(
            monitor, "run_gallery_dl", side_effect=fake_run
        ), mock.patch.object(
            monitor, "interruptible_sleep", return_value=False
        ):
            code = monitor.main(
                ["--loops", "1", "--no-clear", "--no-pause",
                 "--no-update-check", "--quiet"],
                working_directory=self.dir,
            )
        self.assertEqual(code, 0)
        self.assertEqual(calls, [dead_url])
        self.assertEqual(
            monitor.load_thread_status()["g/1"]["state"], "ok"
        )

    @requires_gui
    def test_settings_corrupt_cycles_never_crashes(self):
        self.assertEqual(gui._valid_settings({"cycles": "²"}), {})
        self.assertEqual(gui._valid_settings({"cycles": "9" * 5000}), {})
        self.assertEqual(
            gui._valid_settings({"cycles": "007"}), {"cycles": "7"}
        )
        self.assertEqual(gui._valid_settings({"limit_rate": "500KB"}), {})
        self.assertEqual(gui._valid_settings({"limit_rate": "0"}), {})
        self.assertEqual(
            gui._valid_settings({"limit_rate": "500k"}),
            {"limit_rate": "500k"},
        )


class V121MoreRegressionTest(unittest.TestCase):
    def test_leading_zero_thread_ids_dedupe(self):
        self.assertEqual(
            monitor.parse_urls(
                "https://boards.4chan.org/g/thread/000123\n"
                "https://boards.4chan.org/g/thread/123"
            ),
            ["https://boards.4chan.org/g/thread/123"],
        )

    def test_deep_nesting_json_never_crashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp) / "deep.json"
            # 10k depth is far past the recursion limit (the intent) but
            # gentler on the C stack than 50k, notably on Windows.
            deep.write_text("[" * 10000 + "]" * 10000)
            self.assertEqual(monitor.load_thread_status(deep), {})
            with self.assertRaises(ValueError):
                monitor.import_queue_file_split(deep)

    def test_atomic_write_preserves_symlink_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target.txt"
            target.write_text("old\n")
            target.chmod(0o640)
            link = Path(tmp) / "link.txt"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("symlinks unavailable")
            monitor.atomic_write(link, "new\n")
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(), "new\n")
            if monitor.os.name == "nt":
                # Windows chmod only honours the read-only bit; the
                # POSIX mode bits report 0o666 regardless of 0o640.
                # What Windows guarantees: the file stays writable
                # (not read-only) after the atomic replace.
                self.assertTrue(target.stat().st_mode & 0o200)
            else:
                self.assertEqual(target.stat().st_mode & 0o777, 0o640)


class V121ClassifyArchiveTest(unittest.TestCase):
    def test_blocked_image_in_downloaded_thread_is_partial(self):
        res = monitor.RunResult(
            4,
            out="./gallery-dl/a.jpg\n./gallery-dl/b.jpg\n",
            err="[downloader.http][warning] '403 Forbidden' for 'u'\n"
            "[download][error] Failed to download c.jpg\n",
        )
        self.assertEqual(monitor.classify(res), "partial")
        # Extractor-level block still blocks even with files present.
        res2 = monitor.RunResult(
            4,
            out="./gallery-dl/a.jpg\n",
            err="[4chan][error] ChallengeError: cloudflare\n",
        )
        self.assertEqual(monitor.classify(res2), "blocked")
        # Recovered 429 warning + timeout failure = error, not blocked.
        res3 = monitor.RunResult(
            4,
            err="[downloader.http][warning] '429 Too Many Requests' (1/5)\n"
            "[downloader.http][warning] ReadTimeoutError: timed out\n"
            "[download][error] Failed to download a.jpg\n",
        )
        self.assertEqual(monitor.classify(res3), "error")

    def test_archive_success_requires_files(self):
        counters = {}
        empty = monitor.RunResult(0, out="[desuarchive][info] nothing\n")
        with mock.patch.object(monitor, "run_gallery_dl", return_value=empty), \
                mock.patch.object(monitor, "wait_if_paused"), \
                mock.patch.object(monitor, "log_failure"):
            self.assertFalse(
                monitor.try_archive_fallback(
                    "https://boards.4chan.org/g/thread/1", counters
                )
            )
        self.assertNotIn("CYCLE_ARCHIVED", counters)

    def test_transient_404_confirmed_before_terminal(self):
        counters, dead, status = {}, [], {}
        results = [
            monitor.RunResult(4, err="[4chan][error] HttpError: '404 Not Found'"),
            monitor.RunResult(0, out="./gallery-dl/a.jpg\n"),
        ]
        with mock.patch.object(monitor, "run_gallery_dl", side_effect=results), \
                mock.patch.object(monitor, "interruptible_sleep", return_value=False), \
                mock.patch.object(monitor, "wait_if_paused"), \
                mock.patch.object(monitor, "log_failure"):
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/1", "NORMAL", False,
                counters, dead, 0, use_archive=False, status=status,
            )
        self.assertEqual(dead, [])
        self.assertEqual(status["g/1"]["state"], "ok")


class V122RegressionTest(unittest.TestCase):
    """Regression-hunt fixes: each test pins a confirmed v1.2.1 bug."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old_cfg = monitor.CFG
        monitor.CFG = replace(
            monitor.CFG,
            list_file=self.dir / "threads_4chan.txt",
            log_file=self.dir / "log_4chan.txt",
            new_box=self.dir / "new_4chan.txt",
            priority_box=self.dir / "priority_4chan.txt",
            pause_file=self.dir / "pause_4chan.txt",
            stats_file=self.dir / "stats_4chan.txt",
            fail_log=self.dir / "failures_4chan.txt",
            status_file=self.dir / "thread_status_4chan.json",
            retry_sleep=0,
        )
        monitor.stop_event.clear()

    def tearDown(self):
        monitor.CFG = self.old_cfg
        monitor.stop_event.clear()
        self.tmp.cleanup()

    def test_media_404_is_not_dead_thread(self):
        # Category is not guaranteed: [http][error] for an image URL
        # must never terminal-mark the thread.
        for category in ("http", "gallery-dl", "4chan"):
            res = monitor.RunResult(
                4,
                err=f"[{category}][error] HttpError: '404 Not Found' "
                "for 'https://i.4cdn.org/g/9.jpg'\n"
                "[download][error] Failed to download 9.jpg\n",
            )
            self.assertNotEqual(monitor.classify(res), "dead", category)
        # Thread/API 404 still dead; files downloaded veto terminal.
        dead = monitor.RunResult(
            4,
            err="[http][error] HttpError: '404 Not Found' for "
            "'https://a.4cdn.org/g/thread/2.json'\n",
        )
        self.assertEqual(monitor.classify(dead), "dead")
        with_files = monitor.RunResult(
            4,
            out="./gallery-dl/4chan/g/2/1.jpg\n",
            err="[4chan][error] HttpError: '404 Not Found' for "
            "'https://a.4cdn.org/g/thread/2.json'\n",
        )
        self.assertEqual(monitor.classify(with_files), "partial")

    def test_dead_on_final_retry_is_confirmed_not_dropped(self):
        monitor.CFG = replace(monitor.CFG, max_retries=1)
        results = [
            monitor.RunResult(4, err="[4chan][error] ConnectionError: x"),
            monitor.RunResult(
                4, err="[4chan][error] HttpError: '404 Not Found'"
            ),
            monitor.RunResult(
                4, err="[4chan][error] HttpError: '404 Not Found'"
            ),
        ]
        counters, dead, status = {}, [], {}
        with mock.patch.object(
            monitor, "run_gallery_dl", side_effect=results
        ) as run, mock.patch.object(
            monitor, "interruptible_sleep", return_value=False
        ), mock.patch.object(monitor, "wait_if_paused"), mock.patch.object(
            monitor, "log_failure"
        ):
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/2", "NORMAL", False,
                counters, dead, 0, use_archive=False, status=status,
            )
        self.assertEqual(run.call_count, 3)
        self.assertEqual(dead, ["https://boards.4chan.org/g/thread/2"])
        self.assertEqual(counters["CYCLE_404"], 1)
        self.assertEqual(status["g/2"]["state"], "dead")

    def test_dead_with_zero_retries_still_confirmed(self):
        monitor.CFG = replace(monitor.CFG, max_retries=0)
        results = [
            monitor.RunResult(
                4, err="[4chan][error] HttpError: '404 Not Found'"
            ),
            monitor.RunResult(0, out="./gallery-dl/a.jpg\n"),
        ]
        counters, dead, status = {}, [], {}
        with mock.patch.object(
            monitor, "run_gallery_dl", side_effect=results
        ), mock.patch.object(
            monitor, "interruptible_sleep", return_value=False
        ), mock.patch.object(monitor, "wait_if_paused"), mock.patch.object(
            monitor, "log_failure"
        ):
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/2", "NORMAL", False,
                counters, dead, 0, use_archive=False, status=status,
            )
        self.assertEqual(dead, [])
        self.assertEqual(status["g/2"]["state"], "ok")

    def test_runtime_path_covers_stop_and_lock(self):
        for name in ("stop_4chan.txt", "monitor_4chan.lock",
                     "threads_4chan.txt"):
            self.assertTrue(
                monitor.is_runtime_path(self.dir / name, self.dir), name
            )
            with self.assertRaises(OSError):
                monitor.export_queue_file(
                    self.dir / name, [], [], directory=self.dir
                )
        # Same filename in another folder is a legitimate export.
        other = self.dir / "elsewhere"
        other.mkdir()
        monitor.export_queue_file(
            other / "threads_4chan.txt", [], [], directory=self.dir
        )
        self.assertTrue((other / "threads_4chan.txt").exists())

    def test_lock_open_failure_yields_false(self):
        (self.dir / "monitor_4chan.lock").mkdir()
        with monitor.instance_lock(self.dir) as acquired:
            self.assertFalse(acquired)

    def test_dry_run_loops_zero_previews_one_cycle(self):
        monitor.CFG.list_file.write_text(
            "https://boards.4chan.org/g/thread/1\n"
        )
        code = monitor.main(
            ["--dry-run", "--loops", "0", "--no-clear", "--no-pause"],
            working_directory=self.dir,
        )
        self.assertEqual(code, 0)
        self.assertFalse((self.dir / "stats_4chan.txt").exists())

    def test_import_duplicate_clears_dead_mark(self):
        url = "https://boards.4chan.org/g/thread/1"
        monitor.CFG.list_file.write_text(url + "\n")
        status = {}
        monitor.record_thread_result(status, url, "dead")
        monitor.save_thread_status(status)
        src = self.dir / "queue.txt"
        src.write_text(url + "\n")
        code = monitor.main(
            ["--import-queue", str(src), "--quiet"],
            working_directory=self.dir,
        )
        self.assertEqual(code, 0)
        self.assertEqual(monitor.load_thread_status(), {})

    def test_count_downloaded_ignores_chatter(self):
        out = (
            "Some postprocessor message\n"
            "# ./x/skip.jpg\n./x/1.jpg\n[info] hi\n"
        )
        self.assertEqual(monitor.count_downloaded_files(out), (1, 1))

    def test_remove_dead_keys_keeps_mark_when_queue_unreadable(self):
        url = "https://boards.4chan.org/g/thread/1"
        monitor.CFG.list_file.write_text(url + "\n")
        monitor.CFG.priority_box.mkdir()  # unreadable as a file
        removed = monitor.remove_dead_keys([url])
        self.assertEqual(removed, set())

    def test_absorb_leaves_dropbox_when_priority_unreadable(self):
        url = "https://boards.4chan.org/g/thread/1"
        monitor.CFG.list_file.write_text("")
        monitor.CFG.priority_box.mkdir()
        monitor.CFG.new_box.write_text(url + "\n")
        self.assertEqual(monitor.absorb_new_box_urls(), [])
        self.assertTrue(monitor.CFG.new_box.exists())
        self.assertEqual(monitor.read_urls(monitor.CFG.list_file), [])

    def test_dry_run_ignores_pause_marker(self):
        monitor.CFG.list_file.write_text(
            "https://boards.4chan.org/g/thread/1\n"
        )
        monitor.CFG.pause_file.write_text("")
        code = monitor.main(
            ["--dry-run", "--loops", "1", "--no-clear", "--no-pause"],
            working_directory=self.dir,
        )
        self.assertEqual(code, 0)

    def test_prune_unreadable_queue_exits_1(self):
        monitor.CFG.list_file.mkdir()
        code = monitor.main(
            ["--prune-dead"], working_directory=self.dir
        )
        self.assertEqual(code, 1)

    def test_export_symlink_loop_is_clean_error(self):
        loop = self.dir / "loop"
        try:
            loop.symlink_to(loop)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        code = monitor.main(
            ["--export-queue", str(loop)], working_directory=self.dir
        )
        self.assertEqual(code, 1)


class V122ProbeFollowupTest(unittest.TestCase):
    """CLI-probe report follow-ups: archive transient failures must
    not terminal-mark, prune failures must not read as success,
    import cap truncation must be reported, classification must
    survive timestamped gallery-dl log formats."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old_cfg = monitor.CFG
        monitor.CFG = replace(
            monitor.CFG,
            list_file=self.dir / "threads_4chan.txt",
            log_file=self.dir / "log_4chan.txt",
            new_box=self.dir / "new_4chan.txt",
            priority_box=self.dir / "priority_4chan.txt",
            pause_file=self.dir / "pause_4chan.txt",
            stats_file=self.dir / "stats_4chan.txt",
            fail_log=self.dir / "failures_4chan.txt",
            status_file=self.dir / "thread_status_4chan.json",
            retry_sleep=0,
            blocked_sleep=0,
        )
        monitor.stop_event.clear()

    def tearDown(self):
        monitor.CFG = self.old_cfg
        monitor.stop_event.clear()
        self.tmp.cleanup()

    def _dead_thread(self, archive_result):
        dead404 = monitor.RunResult(
            4, err="[4chan][error] HttpError: '404 Not Found'"
        )
        counters, dead, status = {}, [], {}
        archive_results = (
            archive_result
            if isinstance(archive_result, list)
            else [archive_result]
        )
        with mock.patch.object(
            monitor, "run_gallery_dl",
            side_effect=[dead404, dead404] + archive_results,
        ), mock.patch.object(
            monitor, "interruptible_sleep", return_value=False
        ), mock.patch.object(monitor, "wait_if_paused"), mock.patch.object(
            monitor, "log_failure"
        ):
            monitor.process_thread(
                "https://boards.4chan.org/g/thread/1", "NORMAL", False,
                counters, dead, 0, has_more_work=False, status=status,
            )
        return counters, dead, status

    def test_archive_blocked_is_not_terminal(self):
        blocked = monitor.RunResult(
            4, err="[desuarchive][error] HttpError: '429 Too Many Requests'"
        )
        counters, dead, status = self._dead_thread(blocked)
        self.assertEqual(dead, [])
        self.assertEqual(status["g/1"]["state"], "blocked")
        self.assertEqual(counters["CYCLE_BLOCKED"], 1)
        self.assertEqual(counters["CYCLE_404"], 0)

    def test_archive_error_is_not_terminal(self):
        error = monitor.RunResult(
            4, err="[desuarchive][error] ConnectionError: reset"
        )
        # Both archive hosts error transiently.
        counters, dead, status = self._dead_thread([error, error])
        self.assertEqual(dead, [])
        self.assertEqual(status["g/1"]["state"], "error")
        self.assertEqual(counters["CYCLE_FAILED"], 1)

    def test_archive_blocked_with_files_recovers(self):
        # Files on disk count as recovered even if the archive run
        # then hit a block.
        res = monitor.RunResult(
            4,
            out="./gallery-dl/desuarchive/g/1/1.jpg\n",
            err="[desuarchive][error] HttpError: '429 Too Many Requests'",
        )
        counters, dead, status = self._dead_thread(res)
        self.assertEqual(status["g/1"]["state"], "archived")
        self.assertEqual(counters["CYCLE_ARCHIVED"], 1)

    def test_timestamped_log_lines_classify(self):
        dead = monitor.RunResult(
            4,
            err="2026-12-19 14:00:00 [4chan][error] "
            "HttpError: '404 Not Found' for "
            "'https://a.4cdn.org/g/thread/1.json'\n",
        )
        self.assertEqual(monitor.classify(dead), "dead")
        blocked = monitor.RunResult(
            4,
            err="2026-12-19T14:00:00 [4chan][error] "
            "HttpError: '429 Too Many Requests'\n",
        )
        self.assertEqual(monitor.classify(blocked), "blocked")
        old_unsupported = monitor.RunResult(
            4,
            err="[gallery-dl][error] No suitable extractor found "
            "for 'https://example.com/x'\n",
        )
        self.assertEqual(monitor.classify(old_unsupported), "unsupported")

    def test_prune_corrupt_status_fails_loudly(self):
        url = "https://boards.4chan.org/g/thread/1"
        monitor.CFG.list_file.write_text(url + "\n")
        monitor.CFG.status_file.write_text("{not json")
        self.assertEqual(monitor.prune_dead_threads(self.dir), -1)
        self.assertEqual(monitor.CFG.list_file.read_text(), url + "\n")

    def test_prune_write_failure_fails_loudly(self):
        url = "https://boards.4chan.org/g/thread/1"
        monitor.CFG.list_file.write_text(url + "\n")
        status = {}
        monitor.record_thread_result(status, url, "dead")
        monitor.save_thread_status(status)
        with mock.patch.object(monitor, "safe_write", return_value=False):
            self.assertEqual(monitor.prune_dead_threads(self.dir), -1)
        self.assertIn("g/1", monitor.load_thread_status())

    def test_import_cap_truncation_is_reported(self):
        import json as json_module

        urls = [
            f"https://boards.4chan.org/g/thread/{i}"
            for i in range(1, monitor.MAX_QUEUE_URLS + 2)
        ]
        src = self.dir / "big.json"
        src.write_text(json_module.dumps({"priority": urls, "normal": []}))
        priority, normal, invalid, truncated = (
            monitor.import_queue_file_split(src)
        )
        self.assertEqual(len(priority), monitor.MAX_QUEUE_URLS)
        self.assertEqual(truncated, 1)
        self.assertEqual(invalid, 0)

    def test_dry_run_export_runtime_target_refused(self):
        monitor.CFG.list_file.write_text(
            "https://boards.4chan.org/g/thread/1\n"
        )
        code = monitor.main(
            ["--dry-run", "--export-queue",
             str(self.dir / "threads_4chan.txt")],
            working_directory=self.dir,
        )
        self.assertEqual(code, 1)

    @requires_gui
    def test_limit_rate_magnitude_is_suffix_aware(self):
        self.assertFalse(monitor.validate_limit_rate("100000G"))
        self.assertTrue(monitor.validate_limit_rate("100001"))
        self.assertFalse(monitor.validate_limit_rate("0.0001k"))
        self.assertTrue(monitor.validate_limit_rate("500k"))
        self.assertEqual(
            gui._valid_settings({"limit_rate": "100000G"}), {}
        )
        self.assertEqual(
            gui._valid_settings({"limit_rate": "100001"}),
            {"limit_rate": "100001"},
        )

    def test_last_checked_timezone_future_kept(self):
        now = monitor.datetime.now().replace(microsecond=0)
        fmt = "%Y-%m-%d %H:%M:%S"
        entry = {
            "url": "https://boards.4chan.org/g/thread/1",
            "state": "dead",
            "last_checked": (now + monitor.timedelta(hours=5)).strftime(fmt),
        }
        clean = monitor._valid_status_entry(entry)
        self.assertEqual(clean["last_checked"], entry["last_checked"])
        entry["last_checked"] = (
            now + monitor.timedelta(days=30)
        ).strftime(fmt)
        self.assertEqual(
            monitor._valid_status_entry(entry)["last_checked"], ""
        )

    def test_status_cap_covers_both_queues(self):
        status = {}
        for i in range(1, monitor.MAX_QUEUE_URLS + 2):
            monitor.record_thread_result(
                status, f"https://boards.4chan.org/g/thread/{i}", "dead"
            )
        self.assertTrue(monitor.save_thread_status(status))
        self.assertEqual(
            len(monitor.load_thread_status()), monitor.MAX_QUEUE_URLS + 1
        )

    def test_runtime_path_windows_case_insensitive(self):
        with mock.patch.object(monitor.os, "name", "nt"):
            self.assertTrue(
                monitor.is_runtime_path(
                    self.dir / "THREADS_4CHAN.TXT", self.dir
                )
            )
