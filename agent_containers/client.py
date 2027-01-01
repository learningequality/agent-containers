from __future__ import annotations

import contextlib
import json
import os
import stat
import time
import uuid
from pathlib import Path
from typing import BinaryIO

from agent_containers.broker import ALIVE
from agent_containers.broker import BROKER_DIR
from agent_containers.broker import CANCEL
from agent_containers.broker import EXIT_CANCELLED
from agent_containers.broker import REQUESTS
from agent_containers.broker import RESULTS
from agent_containers.broker import remove_result
from agent_containers.errors import EXIT_TOOL_ERROR
from agent_containers.layout import IGNORE_ALL

HEARTBEAT_STALE = 5.0
CLAIMED_STALE = 60.0
POLL_INTERVAL = 0.1
CANCEL_WAIT = 30.0
PICKUP_WAIT = 10.0
STREAMS = ("stdout", "stderr")


def _unanswered(worktree: Path) -> str:
    return (
        f"agent-containers: nothing answered for {worktree}. Outside your sandbox, run `agent-containers install`; "
        f"if it is installed, add a folder holding this worktree with `agent-containers roots add <folder>`\n"
    )


def _lost(worktree: Path) -> str:
    return f"agent-containers: the broker for {worktree} stopped responding before the command finished\n"


def _last_beat(worktree: Path) -> float | None:
    try:
        info = os.lstat(worktree / BROKER_DIR / ALIVE)
    except OSError:
        return None
    return info.st_mtime if stat.S_ISREG(info.st_mode) else None


def broker_alive(worktree: Path) -> bool:
    beat = _last_beat(worktree)
    return beat is not None and time.time() - beat < HEARTBEAT_STALE


class _Heartbeat:
    def __init__(self, worktree: Path):
        self._worktree = worktree
        self._beat = _last_beat(worktree)
        self._changed_at = time.monotonic()
        self._closed = False

    def stopped(self) -> bool:
        beat = _last_beat(self._worktree)
        if beat is not None and beat != self._beat:
            self._beat = beat
            self._changed_at = time.monotonic()
            self._closed = beat == 0
        return self._closed or time.monotonic() - self._changed_at > CLAIMED_STALE


def request(
    worktree: Path,
    command: str,
    target: str | None,
    argv: list[str],
    cwd: str,
    *,
    out: BinaryIO,
    err: BinaryIO,
    no_egress: bool = False,
) -> int:
    broker = worktree / BROKER_DIR
    (broker / REQUESTS).mkdir(parents=True, exist_ok=True)
    ignore = broker.parent / ".gitignore"
    if not os.path.lexists(ignore):
        ignore.write_text(IGNORE_ALL)
    request_id = uuid.uuid4().hex
    asked = {"command": command, "target": target, "argv": argv, "cwd": cwd}
    if no_egress:
        asked["no_egress"] = True
    payload = json.dumps(asked).encode()
    temporary = broker / REQUESTS / f".{request_id}.tmp"
    queued = broker / REQUESTS / f"{request_id}.json"
    temporary.write_bytes(payload)
    heartbeat = _Heartbeat(worktree)
    temporary.rename(queued)
    asked_at = time.monotonic()
    result = broker / RESULTS / request_id
    sinks = dict(zip(STREAMS, (out, err), strict=True))
    fds: dict[str, int] = {}
    cancelled_at = None
    try:
        while True:
            try:
                stopped = heartbeat.stopped()
                done = _exit_code(result)
                _drain(result, sinks, fds)
                if done is not None:
                    return done
                if cancelled_at is not None and time.monotonic() - cancelled_at > CANCEL_WAIT:
                    return EXIT_CANCELLED
                if queued.exists():
                    if time.monotonic() - asked_at > PICKUP_WAIT:
                        with contextlib.suppress(FileNotFoundError):
                            queued.unlink()
                            err.write(_unanswered(worktree).encode())
                            return EXIT_TOOL_ERROR
                elif stopped or not result.exists():
                    err.write(_lost(worktree).encode())
                    return EXIT_TOOL_ERROR
                time.sleep(POLL_INTERVAL)
            except KeyboardInterrupt:
                with contextlib.suppress(FileNotFoundError):
                    queued.unlink()
                    return EXIT_CANCELLED
                if cancelled_at is None:
                    (broker / REQUESTS / f"{request_id}{CANCEL}").write_bytes(b"")
                    cancelled_at = time.monotonic()
    finally:
        for fd in fds.values():
            os.close(fd)
        remove_result(worktree, request_id)


def _exit_code(result: Path) -> int | None:
    try:
        fd = os.open(result / "exit", os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        text = os.read(fd, 64).decode(errors="replace").strip()
    finally:
        os.close(fd)
    return int(text) if text.lstrip("-").isdigit() else EXIT_TOOL_ERROR


def _drain(result: Path, sinks: dict[str, BinaryIO], fds: dict[str, int]) -> None:
    for name, sink in sinks.items():
        if name not in fds:
            with contextlib.suppress(OSError):
                fds[name] = os.open(result / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if name not in fds:
            continue
        while chunk := os.read(fds[name], 65536):
            sink.write(chunk)
        sink.flush()
