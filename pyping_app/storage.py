from __future__ import annotations

import csv
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable

from .events import FailureEvent, FailureEventRow
from .fileio import atomic_output_path, normalize_output_path, spreadsheet_safe_text
from .models import ChartSample, PingRecord, RangeStatistics, ResultStatus

MAX_CHART_POINTS = 50_000
MAX_RECORD_DETAIL_LENGTH = 1000
DEFAULT_FAILURE_EVENT_LIMIT = 500
MAX_FAILURE_EVENTS = 100_000
RANGE_FILTER = "wall_ts >= ? AND wall_ts < ?"


class SessionStore:
    def __init__(self) -> None:
        fd, self.path = tempfile.mkstemp(prefix="pyping_", suffix=".sqlite3")
        os.close(fd)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            f"""
            CREATE TABLE records (
                sequence INTEGER PRIMARY KEY CHECK(sequence > 0),
                wall_ts REAL NOT NULL CHECK(wall_ts > 0),
                elapsed REAL NOT NULL CHECK(elapsed >= 0),
                latency REAL CHECK(latency IS NULL OR latency >= 0),
                status TEXT NOT NULL CHECK(status IN (
                    'success', 'timeout', 'resolve_error', 'permission_error',
                    'network_error', 'internal_error', 'missing_dependency', 'cancelled'
                )),
                detail TEXT NOT NULL CHECK(length(detail) <= {MAX_RECORD_DETAIL_LENGTH}),
                CHECK(
                    (status = 'success' AND latency IS NOT NULL) OR
                    (status <> 'success' AND latency IS NULL)
                )
            )
            """
        )
        self._conn.execute("CREATE INDEX idx_records_wall_ts ON records(wall_ts)")
        self._conn.executescript("""
            CREATE TABLE failure_events (
                event_id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('network', 'local')),
                status TEXT NOT NULL,
                first_failure_seq INTEGER NOT NULL,
                first_failure_ts REAL NOT NULL,
                last_failure_seq INTEGER NOT NULL,
                last_failure_ts REAL NOT NULL,
                first_recovery_seq INTEGER,
                first_recovery_ts REAL,
                timeout_count INTEGER NOT NULL,
                error_count INTEGER NOT NULL,
                recovered INTEGER NOT NULL CHECK(recovered IN (0, 1))
            );
            CREATE INDEX idx_events_first_failure_ts
                ON failure_events(first_failure_ts DESC, event_id DESC);
        """)
        self._conn.commit()
        self._closed = False
        self._readers = 0
        self._delete_pending = False

    def insert_many(self, records: Iterable[PingRecord], *, events: Iterable[FailureEvent] = ()) -> int:
        rows = [
            (record.sequence, record.timestamp.timestamp(), record.elapsed_seconds,
             record.latency_ms, record.status.value, record.detail)
            for record in records
        ]
        event_rows = [
            (event.kind, event.status, event.first_failure_seq, event.first_failure_ts.timestamp(),
             event.last_failure_seq, event.last_failure_ts.timestamp(), event.first_recovery_seq,
             None if event.first_recovery_ts is None else event.first_recovery_ts.timestamp(),
             event.timeout_count, event.error_count, int(event.recovered))
            for event in events
        ]
        with self._lock:
            try:
                if rows:
                    self._conn.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?)", rows)
                if event_rows:
                    self._conn.executemany("""
                        INSERT INTO failure_events (
                            kind, status, first_failure_seq, first_failure_ts,
                            last_failure_seq, last_failure_ts, first_recovery_seq,
                            first_recovery_ts, timeout_count, error_count, recovered
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, event_rows)
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                raise
        return len(rows)

    def insert_event(self, event: FailureEvent) -> None:
        self.insert_many((), events=(event,))

    @contextmanager
    def _read_snapshot(self):
        database_uri = Path(self.path).resolve().as_uri() + "?mode=ro"
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Session store is closed")
            connection = sqlite3.connect(database_uri, uri=True)
            self._readers += 1
        try:
            connection.execute("BEGIN")
            yield connection
        finally:
            try:
                connection.close()
            finally:
                with self._lock:
                    self._readers -= 1
                    self._delete_if_unused()

    @staticmethod
    def _bounds(connection: sqlite3.Connection) -> tuple[datetime, datetime] | None:
        first = connection.execute("SELECT MIN(wall_ts) FROM records").fetchone()[0]
        if first is None:
            return None
        last = connection.execute("SELECT MAX(wall_ts) FROM records").fetchone()[0]
        return datetime.fromtimestamp(first), datetime.fromtimestamp(last)

    def count(self) -> int:
        with self._read_snapshot() as connection:
            return connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]

    def bounds(self) -> tuple[datetime, datetime] | None:
        with self._read_snapshot() as connection:
            return self._bounds(connection)

    @staticmethod
    def _failure_events(connection: sqlite3.Connection, limit: int) -> list[FailureEventRow]:
        rows = connection.execute("""
            SELECT event_id, kind, status, first_failure_seq, first_failure_ts,
                   last_failure_seq, last_failure_ts, first_recovery_seq,
                   first_recovery_ts, timeout_count, error_count, recovered
            FROM failure_events
            ORDER BY first_failure_ts DESC, event_id DESC LIMIT ?
        """, (max(1, min(limit, MAX_FAILURE_EVENTS)),)).fetchall()
        return [
            FailureEventRow(
                kind, status, first_seq, datetime.fromtimestamp(first_ts),
                last_seq, datetime.fromtimestamp(last_ts), recovery_seq,
                None if recovery_ts is None else datetime.fromtimestamp(recovery_ts),
                timeouts, errors, bool(recovered), event_id,
            )
            for (event_id, kind, status, first_seq, first_ts, last_seq, last_ts,
                 recovery_seq, recovery_ts, timeouts, errors, recovered) in rows
        ]

    def failure_events(self, limit: int = DEFAULT_FAILURE_EVENT_LIMIT) -> list[FailureEventRow]:
        with self._read_snapshot() as connection:
            return self._failure_events(connection, limit)

    def chart_overview(self) -> tuple[tuple[datetime, datetime] | None, int, list[FailureEventRow]]:
        with self._read_snapshot() as connection:
            count = connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
            return self._bounds(connection), count, self._failure_events(connection, DEFAULT_FAILURE_EVENT_LIMIT)

    @staticmethod
    def _range_statistics(connection: sqlite3.Connection, start_ts: float, end_ts: float) -> RangeStatistics:
        total, success, timeout, cancelled, average, minimum, maximum = connection.execute(f"""
            SELECT COUNT(*), COUNT(latency), COUNT(CASE WHEN status = 'timeout' THEN 1 END),
                   COUNT(CASE WHEN status = 'cancelled' THEN 1 END),
                   AVG(latency), MIN(latency), MAX(latency)
            FROM records WHERE {RANGE_FILTER}
        """, (start_ts, end_ts)).fetchone()
        return RangeStatistics(total, success, timeout, total - success - timeout - cancelled,
                               average, minimum, maximum, cancelled)

    def range_statistics(self, start: datetime, end: datetime) -> RangeStatistics:
        with self._read_snapshot() as connection:
            return self._range_statistics(connection, start.timestamp(), end.timestamp())

    @staticmethod
    def _check_max_points(max_points: int) -> None:
        if not 1 <= max_points <= MAX_CHART_POINTS:
            raise ValueError(f"max_points must be between 1 and {MAX_CHART_POINTS}")

    @staticmethod
    def _chart_samples(
        connection: sqlite3.Connection, start_ts: float, end_ts: float, max_points: int, count: int,
    ) -> tuple[list[ChartSample], bool, int]:
        if count <= max_points:
            rows = connection.execute(f"""
                SELECT wall_ts, latency, status
                FROM records WHERE {RANGE_FILTER} ORDER BY sequence
            """, (start_ts, end_ts))
            samples = []
            for timestamp, latency, status_value in rows:
                status = ResultStatus(status_value)
                samples.append(ChartSample(
                    datetime.fromtimestamp(timestamp), latency, status,
                    timeout_count=int(status == ResultStatus.TIMEOUT),
                    error_count=int(status not in (ResultStatus.SUCCESS, ResultStatus.TIMEOUT, ResultStatus.CANCELLED)),
                ))
            return samples, False, count

        bucket_width = (end_ts - start_ts) / max_points
        rows = connection.execute(f"""
            SELECT AVG(wall_ts), MIN(wall_ts), MAX(wall_ts), AVG(latency), MIN(latency), MAX(latency),
                   COUNT(CASE WHEN status = 'timeout' THEN 1 END),
                   COUNT(CASE WHEN status NOT IN ('success', 'timeout', 'cancelled') THEN 1 END),
                   COUNT(*)
            FROM records WHERE {RANGE_FILTER}
            GROUP BY CAST(MIN((wall_ts - ?) / ?, ?) AS INTEGER)
            ORDER BY MIN(wall_ts)
        """, (start_ts, end_ts, start_ts, bucket_width, max_points - 1))
        samples = []
        for timestamp, first, last, latency, minimum, maximum, timeouts, errors, size in rows:
            if latency is not None:
                status = ResultStatus.SUCCESS
            elif timeouts:
                status = ResultStatus.TIMEOUT
            elif errors:
                status = ResultStatus.NETWORK_ERROR
            else:
                status = ResultStatus.CANCELLED
            samples.append(ChartSample(
                datetime.fromtimestamp(min(max(timestamp, first), last)), latency, status,
                timeouts, errors, size, minimum, maximum,
            ))
        return samples, True, count

    def chart_samples(
        self, start: datetime, end: datetime, *, max_points: int = 5000,
    ) -> tuple[list[ChartSample], bool, int]:
        self._check_max_points(max_points)
        start_ts, end_ts = start.timestamp(), end.timestamp()
        with self._read_snapshot() as connection:
            count = connection.execute(
                f"SELECT COUNT(*) FROM records WHERE {RANGE_FILTER}", (start_ts, end_ts),
            ).fetchone()[0]
            return self._chart_samples(connection, start_ts, end_ts, max_points, count)

    def chart_snapshot(
        self, start: datetime, end: datetime, max_points: int = 5000,
    ) -> tuple[RangeStatistics, list[ChartSample], bool, int]:
        self._check_max_points(max_points)
        start_ts, end_ts = start.timestamp(), end.timestamp()
        with self._read_snapshot() as connection:
            stats = self._range_statistics(connection, start_ts, end_ts)
            samples, aggregated, count = self._chart_samples(connection, start_ts, end_ts, max_points, stats.total)
        return stats, samples, aggregated, count

    def export_csv(
        self,
        path: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        batch_size: int = 5000,
    ) -> int:
        """Atomically export a committed, read-only snapshot.

        A separate read-only connection keeps the GUI writer responsive under WAL
        mode. The destination is replaced only after the complete CSV has been
        flushed, so a failed export cannot destroy an existing file or leave a
        misleading partial result.
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")

        target = normalize_output_path(path)
        protected = {
            Path(self.path).resolve(),
            Path(self.path + "-wal").resolve(),
            Path(self.path + "-shm").resolve(),
        }
        if target.resolve(strict=False) in protected:
            raise ValueError("CSV destination must not overwrite the active session database")

        query = (
            "SELECT sequence, wall_ts, elapsed, latency, status, detail "
            "FROM records"
        )
        params: list[float] = []
        clauses: list[str] = []
        if start is not None:
            clauses.append("wall_ts >= ?")
            params.append(start.timestamp())
        if end is not None:
            clauses.append("wall_ts < ?")
            params.append(end.timestamp())
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY sequence"

        count = 0
        with self._read_snapshot() as connection:
            cursor = connection.execute(query, params)
            with atomic_output_path(target, suffix=".csv.tmp") as temporary:
                with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(
                        (
                            "sequence",
                            "timestamp",
                            "elapsed_seconds",
                            "latency_ms",
                            "status",
                            "detail",
                        )
                    )
                    while True:
                        rows = cursor.fetchmany(batch_size)
                        if not rows:
                            break
                        for sequence, wall_ts, elapsed, latency, status, detail in rows:
                            writer.writerow(
                                (
                                    sequence,
                                    datetime.fromtimestamp(wall_ts).isoformat(
                                        sep=" ", timespec="milliseconds"
                                    ),
                                    f"{float(elapsed):.6f}",
                                    "" if latency is None else f"{float(latency):.6f}",
                                    spreadsheet_safe_text(status),
                                    spreadsheet_safe_text(detail),
                                )
                            )
                        count += len(rows)
                    handle.flush()
                    os.fsync(handle.fileno())
        return count

    def close(self, *, delete: bool = True) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._delete_pending = delete
            try:
                self._conn.close()
            finally:
                self._delete_if_unused()

    def _delete_if_unused(self) -> None:
        if self._delete_pending and self._readers == 0:
            for candidate in (self.path, self.path + "-wal", self.path + "-shm"):
                try:
                    os.remove(candidate)
                except FileNotFoundError:
                    pass
            self._delete_pending = False

    def __enter__(self) -> "SessionStore":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()
