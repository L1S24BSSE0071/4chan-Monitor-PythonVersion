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
gui = load_module("chan_monitor_gui_test", "4chan-Monitor-GUI.pyw")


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
        self.assertEqual(monitor.absorb_new_box(), 1)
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

    def test_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            with mock.patch.object(gui, "settings_path", return_value=path):
                gui.save_settings({"theme": "dark"})
                self.assertEqual(gui.load_settings(), {"theme": "dark"})


if __name__ == "__main__":
    unittest.main()
