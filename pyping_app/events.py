from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .models import PingRecord, ResultStatus


@dataclass(frozen=True)
class FailureEvent:
    kind: str
    status: str
    first_failure_seq: int
    first_failure_ts: datetime
    last_failure_seq: int
    last_failure_ts: datetime
    first_recovery_seq: int | None
    first_recovery_ts: datetime | None
    timeout_count: int
    error_count: int
    recovered: bool

    @property
    def failure_count(self) -> int:
        return self.timeout_count + self.error_count

    @property
    def observation_span_seconds(self) -> float:
        end = self.first_recovery_ts or self.last_failure_ts
        return max(0.0, (end - self.first_failure_ts).total_seconds())


@dataclass(frozen=True)
class FailureEventRow(FailureEvent):
    event_id: int


class FailureEventTracker:
    def __init__(self) -> None:
        self._active: FailureEvent | None = None

    def process(self, record: PingRecord) -> FailureEvent | None:
        if record.status in (ResultStatus.SUCCESS, ResultStatus.CANCELLED):
            closed = self.mark_boundary()
            if closed is not None and record.status == ResultStatus.SUCCESS:
                return replace(
                    closed, recovered=True,
                    first_recovery_seq=record.sequence, first_recovery_ts=record.timestamp,
                )
            return closed

        is_timeout = record.status == ResultStatus.TIMEOUT
        kind = "network" if is_timeout or record.status == ResultStatus.NETWORK_ERROR else "local"
        if self._active is not None and self._active.kind == kind:
            self._active = replace(
                self._active, last_failure_seq=record.sequence, last_failure_ts=record.timestamp,
                timeout_count=self._active.timeout_count + int(is_timeout),
                error_count=self._active.error_count + int(not is_timeout),
            )
            return None

        closed = self.mark_boundary()
        self._active = FailureEvent(
            kind, record.status.value, record.sequence, record.timestamp,
            record.sequence, record.timestamp, None, None,
            int(is_timeout), int(not is_timeout), False,
        )
        return closed

    def mark_boundary(self) -> FailureEvent | None:
        closed, self._active = self._active, None
        return closed

    def flush(self) -> FailureEvent | None:
        return self.mark_boundary()


def event_window(
    row: FailureEvent, bounds: tuple[datetime, datetime], margin: int | float,
) -> tuple[datetime, datetime]:
    padding = timedelta(seconds=margin)
    observed_end = row.first_recovery_ts or row.last_failure_ts
    return (
        max(bounds[0], row.first_failure_ts - padding),
        min(bounds[1], observed_end + padding) + timedelta(microseconds=1),
    )
