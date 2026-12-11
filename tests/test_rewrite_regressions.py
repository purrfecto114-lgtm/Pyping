from __future__ import annotations

import ast
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pyping_app.charting import format_chart_tick
from pyping_app.core import PingBackend, SystemPingBackend, resolve_host, run_ping_session
from pyping_app.models import PingRecord, ResultStatus, RunConfig, RunStatistics
from pyping_app.storage import SessionStore
from pyping_app.validators import ValidationError, parse_packet_size

ROOT = Path(__file__).resolve().parents[1]


class ProbeRegressionTests(unittest.TestCase):
    def test_inflight_timeout_after_stop_is_written_as_cancelled(self):
        entered = threading.Event()
        stop = threading.Event()
        outcomes = queue.Queue()

        def timed_out(*args, **kwargs):
            entered.set()
            stop.wait(2)
            return None

        config = RunConfig(1, "127.0.0.1", 8, 0.1, 1.0, 5, None, datetime.now())
        worker = threading.Thread(
            target=run_ping_session, args=(config, PingBackend(timed_out), outcomes, stop), daemon=True,
        )
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
        finally:
            stop.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        records = [message.payload for message in list(outcomes.queue) if message.kind == "record"]
        self.assertEqual([record.status for record in records], [ResultStatus.CANCELLED])
        stats = RunStatistics()
        stats.update(records[0])
        self.assertEqual((stats.total, stats.cancelled, stats.measured, stats.failed), (1, 1, 0, 0))
        self.assertEqual(stats.failure_rate, 0)

    def test_system_ping_kills_and_reaps_inflight_child(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            command = [
                sys.executable, "-c",
                "from pathlib import Path; import sys, time; Path(sys.argv[1]).touch(); time.sleep(4)",
                str(ready),
            ]
            backend = SystemPingBackend()
            backend._binary = sys.executable
            stop = threading.Event()
            results = queue.Queue()

            def run():
                results.put(backend.ping("127.0.0.1", timeout=3, size=8, sequence=0, stop_event=stop))

            with mock.patch.object(backend, "_build_command", return_value=command), mock.patch.object(
                backend, "cancel", wraps=backend.cancel,
            ) as cancel:
                worker = threading.Thread(target=run, daemon=True)
                worker.start()
                try:
                    deadline = time.monotonic() + 2
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists(), "system probe did not start")
                    process = backend._process
                    self.assertIsNotNone(process)
                finally:
                    stopped_at = time.monotonic()
                    stop.set()
                    worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertLess(time.monotonic() - stopped_at, 0.25)
                cancel.assert_called_once_with()
            self.assertIsNotNone(process.poll())
            self.assertEqual(results.get_nowait().status, ResultStatus.CANCELLED)

    def test_frozen_system_ping_cleans_library_search_environment(self):
        injected = {"LD_LIBRARY_PATH": "/bad", "DYLD_LIBRARY_PATH": "/bad", "DYLD_INSERT_LIBRARIES": "/bad"}
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.dict(os.environ, injected):
            environment = SystemPingBackend()._child_environment()
        self.assertTrue(injected.keys().isdisjoint(environment))

    def test_scope_is_removed_for_non_link_local_address(self):
        response = [(socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("2001:db8::1", 0, 0, 7))]
        with mock.patch("pyping_app.core.socket.getaddrinfo", return_value=response):
            self.assertEqual(resolve_host("2001:db8::1%7").address, "2001:db8::1")

    def test_too_small_payload_reports_the_icmp_minimum(self):
        with self.assertRaises(ValidationError) as error:
            parse_packet_size("7")
        self.assertEqual(error.exception.key, "error_size_too_small")


class ChartRegressionTests(unittest.TestCase):
    def test_snapshot_stays_consistent_with_a_concurrent_write(self):
        base = datetime(2026, 12, 10, 23, 59, 59)
        end = base + timedelta(seconds=3)
        with SessionStore() as store:
            store.insert_many([PingRecord(1, base, 0, 10, ResultStatus.SUCCESS)])
            read_stats = store._range_statistics

            def add_record(connection, start_ts, end_ts):
                stats = read_stats(connection, start_ts, end_ts)
                store.insert_many([
                    PingRecord(2, base + timedelta(seconds=1), 1, None, ResultStatus.CANCELLED),
                ])
                return stats

            with mock.patch.object(store, "_range_statistics", side_effect=add_record):
                stats, samples, aggregated, count = store.chart_snapshot(base, end)
            self.assertEqual((stats.total, len(samples), count), (1, 1, 1))
            self.assertFalse(aggregated)
            self.assertEqual(store.range_statistics(base, end).total, 2)

    def test_cross_day_ticks_include_month_and_day(self):
        first = datetime(2026, 12, 10, 23, 59, 59)
        last = first + timedelta(seconds=1)
        self.assertEqual(format_chart_tick(first.timestamp(), first, last), "12-10 23:59:59")
        self.assertEqual(format_chart_tick(last.timestamp(), first, last), "12-11 00:00:00")
        self.assertEqual(format_chart_tick(first.timestamp(), first, first), "23:59:59")

    def test_png_export_does_not_import_excluded_modules(self):
        spec = ast.parse((ROOT / "packaging/Pyping.spec").read_text(encoding="utf-8"))
        exclusions, = [ast.literal_eval(node.value) for node in ast.walk(spec)
                       if isinstance(node, ast.keyword) and node.arg == "excludes"]
        script = """
import importlib.abc
import sys
from datetime import datetime
from pathlib import Path

class ExcludedModules(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in sys.argv[2:]:
            raise ModuleNotFoundError(fullname)

sys.meta_path.insert(0, ExcludedModules())
from pyping_app.charting import render_chart_png
from pyping_app.i18n import LANGUAGES
from pyping_app.models import RangeStatistics

with_font = datetime(2026, 12, 10)
path = Path(sys.argv[1])
render_chart_png(str(path), samples=[], stats=RangeStatistics(0, 0, 0, 0, None, None, None),
                 host="127.0.0.1", start=with_font, end=with_font,
                 translations=LANGUAGES["en_US"], aggregated=False)
assert path.read_bytes().startswith(bytes.fromhex("89504e470d0a1a0a"))
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chart.png"
            subprocess.run([sys.executable, "-c", script, str(path), *exclusions], cwd=ROOT, check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
