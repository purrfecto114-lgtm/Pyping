from __future__ import annotations

import importlib
import ipaddress
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from .models import PingOutcome, PingRecord, QueueMessage, ResolvedTarget, ResultStatus, RunConfig

MAX_ERROR_DETAIL_LENGTH = 1000
MAX_SYSTEM_OUTPUT = 4000
_PING3_INIT_LOCK = threading.Lock()
_PING3_INITIALIZED = None


def safe_error_detail(value: object) -> str:
    return " ".join(str(value).replace("\x00", "").splitlines())[:MAX_ERROR_DETAIL_LENGTH]


class PingBackend:
    def __init__(self, ping_function: Callable | None = None):
        global _PING3_INITIALIZED

        self.import_error = ""
        self._ping = ping_function
        self._errors = None
        if ping_function is None:
            try:
                module = importlib.import_module("ping3")
                with _PING3_INIT_LOCK:
                    if _PING3_INITIALIZED is not module:
                        module.EXCEPTIONS = True
                        _PING3_INITIALIZED = module
                self._ping = module.ping
                self._errors = module.errors
            except Exception as exc:  # dependency initialization may also fail
                self._ping = None
                self.import_error = safe_error_detail(f"{type(exc).__name__}: {exc}")

    @property
    def available(self) -> bool:
        return self._ping is not None

    def _classify(self, exc: Exception) -> ResultStatus:
        if isinstance(exc, PermissionError):
            return ResultStatus.PERMISSION_ERROR
        if isinstance(exc, socket.gaierror):
            return ResultStatus.RESOLVE_ERROR

        for name, status in (
            ("DestinationUnreachable", ResultStatus.NETWORK_ERROR),
            ("Timeout", ResultStatus.TIMEOUT),
            ("HostUnknown", ResultStatus.RESOLVE_ERROR),
            ("DestinationNotFound", ResultStatus.RESOLVE_ERROR),
            ("PingError", ResultStatus.NETWORK_ERROR),
        ):
            if isinstance(exc, getattr(self._errors, name, ())):
                return status

        message = f"{type(exc).__name__} {exc}".lower()
        if isinstance(exc, TimeoutError) or "timeout" in message:
            return ResultStatus.TIMEOUT
        if any(word in message for word in ("hostunknown", "destinationnotfound", "resolve", "name or service")):
            return ResultStatus.RESOLVE_ERROR
        if isinstance(exc, OSError) or "unreachable" in message:
            return ResultStatus.NETWORK_ERROR
        return ResultStatus.INTERNAL_ERROR

    def ping(
        self,
        host: str,
        *,
        timeout: float,
        size: int,
        sequence: int,
        stop_event: threading.Event | None = None,
    ) -> PingOutcome:
        if self._ping is None:
            return PingOutcome(None, ResultStatus.MISSING_DEPENDENCY, self.import_error)
        try:
            value = self._ping(host, timeout=timeout, unit="ms", size=size, seq=sequence % 65536)
        except Exception as exc:
            status = self._classify(exc)
            if status == ResultStatus.TIMEOUT and stop_event is not None and stop_event.is_set():
                status = ResultStatus.CANCELLED
            detail = f"{type(exc).__name__}: {exc}" if status == ResultStatus.INTERNAL_ERROR else exc
            return PingOutcome(None, status, safe_error_detail(detail))

        if value is None:
            if stop_event is not None and stop_event.is_set():
                return PingOutcome(None, ResultStatus.CANCELLED)
            return PingOutcome(None, ResultStatus.TIMEOUT, "timeout")
        if value is False:
            return PingOutcome(None, ResultStatus.NETWORK_ERROR, "ping3 returned False")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return PingOutcome(None, ResultStatus.INTERNAL_ERROR, safe_error_detail(f"unexpected ping result: {value!r}"))
        if not math.isfinite(value) or value < 0:
            return PingOutcome(None, ResultStatus.INTERNAL_ERROR, safe_error_detail(f"invalid latency: {value!r}"))
        return PingOutcome(float(value), ResultStatus.SUCCESS)


def resolve_host(host: str) -> ResolvedTarget:
    base, _, user_scope = host.partition("%")
    try:
        literal = ipaddress.ip_address(base)
    except ValueError:
        literal = None

    infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    candidates = []
    for family, _, _, _, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        address, _, returned_scope = sockaddr[0].partition("%")
        if family == socket.AF_INET6 and ipaddress.IPv6Address(address).is_link_local:
            scope = user_scope or returned_scope or (sockaddr[3] if len(sockaddr) > 3 else 0)
            if scope:
                address = f"{address}%{scope}"
        candidates.append((family, address))
    if not candidates:
        raise socket.gaierror(f"No IPv4/IPv6 address found for {host}")

    if literal is None:
        family, address = min(candidates, key=lambda item: (item[0] != socket.AF_INET, item[1]))
    else:
        preferred = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
        family, address = min(candidates, key=lambda item: item[0] != preferred)
    return ResolvedTarget(host, address, family)


def parse_system_ping_output(stdout: str, stderr: str, returncode: int) -> PingOutcome:
    output = f"{stdout[:MAX_SYSTEM_OUTPUT]}\n{stderr[:MAX_SYSTEM_OUTPUT]}"[:MAX_SYSTEM_OUTPUT]
    detail = safe_error_detail(output)
    text = output.lower()
    if any(term in text for term in ("unreachable", "general failure", "无法访问", "不可达", "常规故障")):
        return PingOutcome(None, ResultStatus.NETWORK_ERROR, detail)
    if re.search(r"(?<![\d.,])100(?:[.,]0+)?\s*%\s*(?:(?:packet\s+)?loss|丢失|丢包)", text) or any(
        term in text for term in ("timed out", "timeout", "超时")
    ):
        return PingOutcome(None, ResultStatus.TIMEOUT, detail)
    if returncode == 0:
        rtt = re.search(
            r"(?:\btime|时间)\s*[=<]\s*(\d+(?:\.\d+)?)\s*ms", stdout[:MAX_SYSTEM_OUTPUT], re.IGNORECASE,
        )
        if rtt:
            return PingOutcome(float(rtt[1]), ResultStatus.SUCCESS)
        return PingOutcome(0.0, ResultStatus.SUCCESS, "RTT not parsable from system locale")
    return PingOutcome(None, ResultStatus.NETWORK_ERROR, detail or f"system ping exited with code {returncode}")


class SystemPingBackend:
    def __init__(self, family: int | None = None, platform_name: str | None = None):
        self.family = family or socket.AF_INET
        self.platform_name = platform_name or sys.platform
        self._binary_family = socket.AF_INET
        self._binary = self._find_binary()
        self.import_error = "" if self._binary else "system ping executable not found"
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self._binary is not None

    def _find_binary(self) -> str | None:
        if self.platform_name == "win32":
            system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            binary = system_root / "System32" / "PING.EXE"
            return str(binary) if binary.is_absolute() and binary.is_file() else shutil.which("ping.exe")

        if self.family == socket.AF_INET6:
            binary = shutil.which("ping6")
            if binary or self.platform_name == "darwin":
                self._binary_family = socket.AF_INET6
                return binary
        return shutil.which("ping")

    def _build_command(self, host: str, *, timeout: float, size: int) -> list[str]:
        binary = self._binary
        if binary is None:
            raise FileNotFoundError(self.import_error)
        millis = str(max(1, math.ceil(timeout * 1000)))
        ipv6 = self.family == socket.AF_INET6
        if self.platform_name == "win32":
            return [binary, "-6" if ipv6 else "-4", "-n", "1", "-w", millis, "-l", str(size), host]

        command = [binary, "-n", "-c", "1"]
        if self.platform_name == "darwin":
            if not ipv6:
                command.extend(["-W", millis])
        else:
            if ipv6 and self._binary_family != socket.AF_INET6:
                command.append("-6")
            command.extend(["-W", f"{max(0.01, timeout):.2f}"])
        return [*command, "-s", str(size), host]

    def _child_environment(self) -> dict[str, str]:
        return {
            key: value
            for key, value in os.environ.items()
            if not getattr(sys, "frozen", False)
            or not (key in ("LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG") or key.startswith("DYLD_"))
        }

    def cancel(self) -> bool:
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                return False
            try:
                self._process.kill()
            except ProcessLookupError:
                return False
            return True

    def ping(
        self,
        host: str,
        *,
        timeout: float,
        size: int,
        sequence: int,
        stop_event: threading.Event | None = None,
    ) -> PingOutcome:
        if not self.available:
            return PingOutcome(None, ResultStatus.MISSING_DEPENDENCY, self.import_error)
        if stop_event is not None and stop_event.is_set():
            return PingOutcome(None, ResultStatus.CANCELLED)

        deadline = time.monotonic() + timeout
        try:
            process = subprocess.Popen(
                self._build_command(host, timeout=timeout, size=size),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="oem" if os.name == "nt" else None,
                errors="replace",
                env=self._child_environment(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except OSError as exc:
            status = ResultStatus.PERMISSION_ERROR if isinstance(exc, PermissionError) else ResultStatus.NETWORK_ERROR
            return PingOutcome(None, status, safe_error_detail(exc))

        with process:
            with self._lock:
                self._process = process
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    stopped = stop_event is not None and stop_event.is_set()
                    if process.poll() is not None:
                        stdout, stderr = process.communicate()
                        return parse_system_ping_output(stdout, stderr, process.returncode)
                    if stopped or remaining <= 0:
                        killed = self.cancel()
                        stdout, stderr = process.communicate()
                        if not killed:
                            return parse_system_ping_output(stdout, stderr, process.returncode)
                        status = ResultStatus.CANCELLED if stopped else ResultStatus.TIMEOUT
                        detail = safe_error_detail(f"{stdout[:MAX_SYSTEM_OUTPUT]}\n{stderr[:MAX_SYSTEM_OUTPUT]}")
                        return PingOutcome(None, status, detail)
                    try:
                        stdout, stderr = process.communicate(timeout=min(0.1, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                    return parse_system_ping_output(stdout, stderr, process.returncode)
            finally:
                with self._lock:
                    self._process = None


def system_ping_supported() -> bool:
    return any(SystemPingBackend(family).available for family in (socket.AF_INET, socket.AF_INET6))


def run_ping_session(
    config: RunConfig,
    backend: PingBackend | SystemPingBackend,
    out_queue: queue.Queue,
    stop_event: threading.Event,
) -> None:
    def send(kind: str, payload: object) -> None:
        out_queue.put(QueueMessage(config.session_id, kind, payload), timeout=5)

    reason = "completed"
    try:
        try:
            target = resolve_host(config.original_host)
        except socket.gaierror as exc:
            reason = "resolve_failed"
            send(reason, safe_error_detail(f"{type(exc).__name__}: {exc}"))
            return
        if stop_event.is_set():
            reason = "stopped"
            return
        send("resolved", target)

        anchor = time.monotonic()
        deadline = None if config.duration_seconds is None else anchor + config.duration_seconds
        interval = config.interval_seconds
        sequence = slot = 0
        tried_fallback = False
        while not stop_event.is_set() and (config.count is None or sequence < config.count):
            due = anchor + slot * interval
            if deadline is not None:
                due = min(due, deadline)
            if stop_event.wait(max(0, due - time.monotonic())):
                break
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                break
            timeout = config.timeout_seconds if deadline is None else min(config.timeout_seconds, deadline - now)
            sent_at = datetime.now()
            outcome = backend.ping(
                target.address, timeout=timeout, size=config.packet_size,
                sequence=sequence, stop_event=stop_event,
            )
            if not tried_fallback and outcome.status in (ResultStatus.PERMISSION_ERROR, ResultStatus.MISSING_DEPENDENCY):
                tried_fallback = True
                if not stop_event.is_set():
                    system = SystemPingBackend(family=target.family)
                    if system.available:
                        send("backend_switch", {
                            "reason": outcome.detail or outcome.status.value,
                            "backend": "system-ping",
                            "family": target.family_name,
                        })
                        if stop_event.is_set():
                            break
                        now = time.monotonic()
                        if deadline is not None and now >= deadline:
                            break
                        timeout = config.timeout_seconds if deadline is None else min(config.timeout_seconds, deadline - now)
                        sent_at = datetime.now()
                        backend = system
                        outcome = backend.ping(
                            target.address, timeout=timeout, size=config.packet_size,
                            sequence=sequence, stop_event=stop_event,
                        )

            sequence += 1
            send("record", PingRecord(sequence, sent_at, now - anchor, outcome.latency_ms, outcome.status, outcome.detail))
            # Use elapsed grid slots rather than replaying missed probes.
            slot = max(slot + 1, math.floor((time.monotonic() - anchor) / interval) + 1)
        if stop_event.is_set():
            reason = "stopped"
    except Exception as exc:
        reason = "internal_error"
        try:
            send("worker_error", safe_error_detail(f"{type(exc).__name__}: {exc}"))
        except queue.Full:
            pass
    finally:
        try:
            send("finished", reason)
        except queue.Full:
            pass
