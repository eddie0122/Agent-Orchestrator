"""Detached background driver for `aaagent dispatch`.

`aaagent dispatch <task>` starts (or attaches to) a detached process that runs the
implement → review → fix loop. The command in the chat only follows the driver's log, so
closing the chat, the editor or a terminal cannot stop the work. Two followers never run
the loop themselves: `aaagent wait` also follows the driver while it is alive.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import tasks, worker
from .config import ROOT


def driver_file(task: tasks.Task) -> Path:
    return task.path / "driver.json"


def driver_log(task: tasks.Task) -> Path:
    return task.logs / "driver.log"


@contextmanager
def _lock(task: tasks.Task):
    """Serialize the start and the finish of one task's driver across processes."""
    task.path.mkdir(parents=True, exist_ok=True)
    with (task.path / "driver.lock").open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _record(task: tasks.Task) -> dict | None:
    try:
        data = json.loads(driver_file(task).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _matches(pid: int, task_id: str) -> bool:
    """Guard against pid reuse: /proc must still show this task's dispatch."""
    path = Path(f"/proc/{pid}/cmdline")
    if not path.exists():
        return True             # no /proc here: no better check is available
    try:
        args = [part.decode("utf-8", "replace") for part in path.read_bytes().split(b"\0") if part]
    except OSError:
        return False
    line = " ".join(args)
    return "dispatch" in line and task_id in line


def running(task: tasks.Task) -> dict | None:
    """The live driver record of this task, or None."""
    record = _record(task)
    if not record or record.get("exit_code") is not None:
        return None
    pid = record.get("pid")
    if not isinstance(pid, int) or not worker.pid_alive(pid):
        return None
    return record if _matches(pid, task.id) else None


def start(project: Path, task: tasks.Task, worker_override: str | None = None,
          force: bool = False) -> tuple[dict, subprocess.Popen | None]:
    """Start a detached driver under the lock, or return the one already running."""
    with _lock(task):
        record = running(task)
        if record:
            return record, None
        log = driver_log(task)
        log.parent.mkdir(parents=True, exist_ok=True)
        offset = log.stat().st_size if log.is_file() else 0
        with log.open("a") as fh:
            fh.write(f"--- dispatch started {time.strftime('%H:%M:%S')} ---\n")
        args = [sys.executable, str(ROOT / "bin" / "aaagent"), "dispatch", task.id, "--foreground"]
        if worker_override:
            args += ["--worker", worker_override]
        if force:
            args += ["--force"]
        env = {**os.environ, "AAAGENT_PROJECT": str(project), "PWD": str(project),
               "PYTHONUNBUFFERED": "1", "AAAGENT_DRIVER": "1"}
        with log.open("a") as fh:
            proc = subprocess.Popen(args, cwd=project, env=env, stdout=fh,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        record = {"pid": proc.pid, "started": tasks.now(), "log": str(log), "offset": offset,
                  "task": task.id, "args": args}
        worker.write_json(driver_file(task), record)
        return record, proc


def finish(task: tasks.Task, code: int) -> None:
    """Record the exit code, but only from the driver process itself."""
    with _lock(task):
        record = _record(task)
        if (not record or record.get("pid") != os.getpid()
                or record.get("exit_code") is not None):
            return
        record["exit_code"] = int(code)
        record["finished"] = tasks.now()
        worker.write_json(driver_file(task), record)


def _on_signal(signum, frame):
    raise KeyboardInterrupt


def follow(task: tasks.Task, record: dict, proc: subprocess.Popen | None = None,
           out=sys.stdout, timeout: float | None = None) -> int:
    """Print the driver's log from `record['offset']` until it exits; return its code.

    With `timeout`, stop following after that many seconds and return 124 instead; the
    driver keeps running. A driver that finished before the deadline still reports its code.
    """
    log = Path(record.get("log") or driver_log(task))
    pid = record.get("pid")
    pos = int(record.get("offset") or 0)
    skipped_header = False
    pending = ""
    deadline = time.monotonic() + timeout if timeout is not None else None

    def emit(text: str) -> None:
        """Relay complete log lines; the driver's error lines belong on stderr."""
        nonlocal pending
        lines = text.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            pending = lines.pop()
        else:
            pending = ""
        for line in lines:
            (sys.stderr if line.startswith("aaagent: ") else out).write(line)
        if lines:
            out.flush()
            sys.stderr.flush()

    def flush_pending() -> None:
        nonlocal pending
        if pending:
            out.write(pending)
            out.flush()
            pending = ""

    def dump() -> None:
        nonlocal pos, skipped_header
        try:
            with log.open("rb") as fh:
                fh.seek(pos)
                chunk = fh.read()
        except OSError:
            return
        if not chunk:
            return
        if not skipped_header:
            end = chunk.find(b"\n")
            if end < 0:
                return          # the header is not complete yet
            pos += end + 1
            chunk = chunk[end + 1:]
            skipped_header = True
        if chunk:
            pos += len(chunk)
            emit(pending + chunk.decode("utf-8", "replace"))

    handlers = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            handlers[sig] = signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass                # not the main thread, or an unsupported signal
    try:
        while True:
            dump()
            record = _record(task)
            if record and record.get("pid") == pid and record.get("exit_code") is not None:
                dump()
                flush_pending()
                return int(record["exit_code"])
            # A child we started must be reaped with poll(): a zombie still answers os.kill.
            alive = (proc.poll() is None if proc is not None else
                     (isinstance(pid, int) and worker.pid_alive(pid) and _matches(pid, task.id)))
            if not alive:
                record = _record(task)      # finish() may have won the race just after poll()
                if record and record.get("pid") == pid and record.get("exit_code") is not None:
                    dump()
                    flush_pending()
                    return int(record["exit_code"])
                dump()
                flush_pending()
                print(f"background dispatch of {task.id} ended without an exit code; "
                      f"see {log}", file=out)
                return 1
            if deadline is not None and time.monotonic() >= deadline:
                dump()
                flush_pending()
                seconds = int(timeout)
                print(f"still running in the background after {seconds}s; "
                      f"run `aaagent wait {task.id} --timeout {seconds}` to keep following",
                      file=out)
                return 124
            time.sleep(worker.poll_seconds(0.5))
    except KeyboardInterrupt:
        dump()
        flush_pending()
        print(f"stopped following; the dispatch keeps running in the background "
              f"(aaagent wait {task.id} follows it again)", file=out)
        return 130
    finally:
        for sig, old in handlers.items():
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass
