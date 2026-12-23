#!/usr/bin/env python3
"""Restart an opencode chat once its reply has finished, after `aaagent pr`.

Claude Code chats get this from the Stop hook (`claude/hooks/chat_stop.py`). opencode has no
Stop hook, so `aaagent pr` (git mode `pr-auto`) starts this watcher detached instead. It asks
opencode for the chat's messages until the last one is an `idle` event created after the
watcher began, then runs `chat_stop.py` unchanged: that script hands the pending marker to
whichever backend can restart the chat (VSCode, a tmux pane, or nowhere in a plain terminal).

Every failure is appended to <project>/.aaagent/workers/chat-restart.log, in the same format
as `chat_restart.py`, because nobody is looking at this process' output.

`python -m aaagent.chat_idle <project> <session_id> <since_ms>` is the watcher's command line.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import compat, proc
from .config import ROOT, Config

# One export takes about 0.6 s; polling it every couple of seconds is enough and cheap.
DEFAULT_POLL_SECONDS = 3.0
# A chat left alone for half an hour is no longer something to wait for.
DEFAULT_WAIT_SECONDS = 1800.0
EXPORT_TIMEOUT_SECONDS = 30
STOP_HOOK_TIMEOUT_SECONDS = 60


def log(project: Path, text: str) -> None:
    """The same line format as `claude/hooks/chat_restart.py`'s log()."""
    try:
        folder = Path(project) / ".aaagent" / "workers"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "chat-restart.log").open("a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {text}\n")
    except OSError:
        pass


def is_idle_after(export: dict, since_ms: int) -> bool:
    """True when the export's last message is an idle event created at or after `since_ms`.

    While the assistant is still working the last message has another type, so an earlier
    turn's idle event can never count: its `created` is older than the watcher's start.
    """
    try:
        messages = export["messages"]
        last = messages[-1]
        if not isinstance(last, dict) or last.get("type") != "idle":
            return False
        created = last.get("time", {}).get("created")
        return isinstance(created, (int, float)) and created >= since_ms
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def chat_running(session_id: str, opencode_bin: str, run=subprocess.run) -> bool | None:
    """Whether the chat's opencode process is still running; None when that is unknown.

    A running chat looks like `opencode --standalone -s ses_aaagent… /path/to/project` in
    `ps`. The watcher's own command line also carries the session id, so only a process whose
    argv[0] is the opencode binary and that is not an `export` counts. `ps` failures and
    timeouts are unknown (`None`): keep waiting rather than restart a chat that may be there.
    """
    if compat.is_windows():
        try:
            procs, _ = proc.process_table()
        except Exception:  # noqa: BLE001 - no process table means unknown, keep waiting
            return None
        if not procs:
            return None
        me = os.getpid()
        for entry in procs:
            argv = entry.argv
            command = " ".join(argv).lower()
            if (entry.pid == me or not argv or "export" in argv
                    or "chat_idle" in command or "opencode" not in command):
                continue
            for index, token in enumerate(argv[:-1]):
                if token in ("-s", "--session") and argv[index + 1] == session_id:
                    return True
        return False
    try:
        done = run(["ps", "-eo", "args="], capture_output=True, text=True, timeout=10,
                   stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 - ps may be missing or blocked: unknown, keep waiting
        return None
    if done.returncode != 0:
        return None
    names = {os.path.basename(opencode_bin), "opencode"}
    for line in (done.stdout or "").splitlines():
        tokens = line.split()
        if not tokens or os.path.basename(tokens[0]) not in names or "export" in tokens:
            continue
        for index, token in enumerate(tokens[:-1]):
            if token in ("-s", "--session") and tokens[index + 1] == session_id:
                return True
    return False


def wait_until_idle(project: Path, session_id: str, since_ms: int, opencode_bin: str,
                    poll: float = DEFAULT_POLL_SECONDS, limit: float = DEFAULT_WAIT_SECONDS,
                    sleep=time.sleep, run=subprocess.run, alive=None,
                    status: dict | None = None) -> bool:
    """Poll `opencode session export` until the chat finished a reply, or give up.

    Failed runs and unreadable JSON are ignored: opencode may still be starting, or the chat
    may be in the middle of a turn. `limit` is measured with the monotonic clock.

    `alive` is called before every export: when it reports the chat process gone twice in a
    row the wait stops, so a closed chat is not polled for half an hour. `status`, when given,
    is filled with `{"reason": "gone"|"timeout"}` so the caller can log why it stopped.
    """
    env = dict(os.environ)
    env["PWD"] = str(project)
    command = compat.resolve_argv(
        [opencode_bin, "session", "export", str(session_id), "--standalone"])
    deadline = time.monotonic() + limit
    gone = 0
    while True:
        if alive is not None:
            running = alive()
            if running is False:
                gone += 1
                if gone >= 2:
                    if status is not None:
                        status["reason"] = "gone"
                    return False
            else:
                gone = 0
        try:
            done = run(command, capture_output=True, text=True, timeout=EXPORT_TIMEOUT_SECONDS,
                       stdin=subprocess.DEVNULL, cwd=project, env=env)
            if done.returncode == 0 and is_idle_after(json.loads(done.stdout or "{}"), since_ms):
                return True
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if status is not None:
                status["reason"] = "timeout"
            return False
        sleep(min(poll, remaining))


def run_stop_hook(project: Path) -> None:
    """Run `chat_stop.py` as the Stop hook would, with the chat's environment inherited."""
    env = dict(os.environ)
    env["AAAGENT_PROJECT"] = str(project)
    env["PWD"] = str(project)
    subprocess.run([sys.executable, str(ROOT / "claude" / "hooks" / "chat_stop.py")],
                   stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=project,
                   env=env, timeout=STOP_HOOK_TIMEOUT_SECONDS)


def main(argv: list[str]) -> int:
    """Wait for the chat's reply, then hand the pending marker to the Stop hook.

    Arguments: `<project> <session_id> <since_ms>`. Timed out means the chat never answered:
    the marker is dropped so a later Claude Stop hook cannot fire it by surprise.
    """
    project: Path | None = None
    try:
        if len(argv) < 3:
            return 0
        project = Path(argv[0])
        session_id = str(argv[1])
        since_ms = int(argv[2])
        cfg = Config.load(project)
        status: dict = {}
        if wait_until_idle(project, session_id, since_ms, cfg.opencode_bin,
                           alive=lambda: chat_running(session_id, cfg.opencode_bin),
                           status=status):
            log(project, f"opencode chat {session_id} finished its reply; restarting the chat")
            run_stop_hook(project)
        else:
            (project / ".aaagent" / "new-chat-pending.json").unlink(missing_ok=True)
            why = ("the opencode chat is gone" if status.get("reason") == "gone"
                   else "did not finish in time")
            log(project, f"opencode chat {session_id} {why}; dropped the new-chat request")
    except Exception:  # noqa: BLE001 - a detached watcher must only ever log its failures
        if project is not None:
            log(project, "could not wait for the opencode chat:\n" + traceback.format_exc())
    return 0


def start_watcher(project: Path) -> bool:
    """Start the detached watcher when the open project's chat is an opencode one.

    `since_ms` is taken here, at spawn time: an idle event of the reply that is being written
    right now is newer than this, while every earlier turn's idle event is older.
    """
    try:
        data = json.loads((Path(project) / ".aaagent" / "chat.json").read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    session_id = data.get("session_id")
    if data.get("backend") != "opencode" or not session_id:
        return False
    try:
        env = dict(os.environ)
        lib = str(ROOT / "lib")
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = lib + (os.pathsep + existing if existing else "")
        env["AAAGENT_PROJECT"] = str(project)
        env["PWD"] = str(project)
        subprocess.Popen(
            [sys.executable, "-m", "aaagent.chat_idle", str(project), str(session_id),
             str(int(time.time() * 1000))],
            **compat.detached_kwargs(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=project, env=env)
    except Exception:  # noqa: BLE001 - a watcher problem must never break `aaagent pr`
        return False
    return True


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
