#!/usr/bin/env python3
"""Google Antigravity chat hook: guard edits, record the chat, handle Stop.

Runs as `<python> claude/hooks/agy_chat.py <event> <project>`, where <event> is
`guard` (PreToolUse), `record` (SessionStart / PreInvocation) or `stop` (Stop).
Prints exactly one JSON object on stdout and always exits 0. Because agy's hooks
fail open, the guard fails CLOSED on any exception or malformed input.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOKS.parents[1] / "lib"))

DENY_GUARD = "aaagent: edit and command guard failed; blocked for safety"
SEGMENT_SPLIT = re.compile(r"[;&|(\n]")
# Leading words that do not change which program runs, so `env A=1 git push` and
# `/usr/bin/git push` cannot slip past the git deny rules.
PREFIX_WORDS = frozenset({"env", "command", "exec", "nohup", "time", "sudo",
                          "then", "do", "else", "{", "!"})
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GIT_BIN = re.compile(r"^(?:.*[/\\])?git(?:\.exe)?$", re.IGNORECASE)


def _deny(reason: str) -> dict:
    return {"decision": "deny", "reason": reason}


def _resolve(path: Path, cwd: Path) -> Path:
    try:
        if not path.is_absolute():
            path = cwd / path
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _git_line(segment: str) -> str | None:
    """Reduce a shell segment to a leading `git …` command, ignoring wrappers."""
    part = segment.strip().rstrip(")").strip()
    while part:
        words = part.split(None, 1)
        word = words[0]
        rest = words[1].strip() if len(words) > 1 else ""
        if ASSIGNMENT.match(word) or word in PREFIX_WORDS:
            part = rest
            continue
        if GIT_BIN.match(word):
            return "git" + (f" {rest}" if rest else "")
        return None
    return None


def _forbidden_git(line: str, project: Path) -> str | None:
    """The first denied git subcommand in any shell segment of `line`."""
    from aaagent import session
    from aaagent.backends import _antigravity_git_subcommand_regex

    patterns = [(pattern.split()[1].rstrip("*"),
                 _antigravity_git_subcommand_regex(pattern.split()[1].rstrip("*")))
                for pattern in session._denied_git(project)]
    for segment in SEGMENT_SPLIT.split(line):
        part = _git_line(segment)
        if part is None:
            continue
        for verb, pattern in patterns:
            if re.fullmatch(pattern, part):
                return verb
    return None


def _guard(event: dict, project: Path) -> dict:
    tool_call = event.get("toolCall")
    if not isinstance(tool_call, dict):
        return _deny(DENY_GUARD)
    name = tool_call.get("name")
    args = tool_call.get("args")
    if not isinstance(args, dict):
        args = {}
    cwd = _resolve(Path(str(event.get("cwd") or os.getcwd())), Path.cwd())
    project = _resolve(project, Path.cwd())

    if name in ("write_file", "edit_file"):
        target = args.get("Path")
        if not isinstance(target, str) or not target.strip():
            return _deny(DENY_GUARD)
        path = _resolve(Path(target), cwd)
        allowed = [_resolve(project / ".aaagent", cwd)]
        artifact = event.get("artifactDirectoryPath")
        if isinstance(artifact, str) and artifact.strip():
            allowed.append(_resolve(Path(artifact), cwd))
        if any(path == a or a in path.parents for a in allowed):
            return {"decision": "allow"}
        return _deny(
            f"aaagent: you are the planner and reviewer, so you cannot edit {path}. "
            f"Put the change in a plan (`aaagent new \"<title>\"`, write plan.md, "
            f"`aaagent dispatch <task>`) or in a review's required changes, and a worker "
            f"will implement it.")
    if name == "run_command":
        line = args.get("CommandLine")
        if not isinstance(line, str) or not line.strip():
            return _deny(DENY_GUARD)
        verb = _forbidden_git(line, project)
        if verb:
            return _deny(f"aaagent: you are the planner and cannot run `git {verb}`; "
                         "put the change in a plan or a review and a worker will do it.")
        return {"decision": "allow"}
    return {"decision": "allow"}


def _record(event: dict, project: Path) -> None:
    conv = event.get("conversationId")
    if not isinstance(conv, str) or not conv:
        return
    root = event.get("rootConversationId")
    if isinstance(root, str) and root and root != conv:
        return  # a subagent's conversation, not the orchestrator chat
    name = event.get("hookEventName")
    if name != "SessionStart" and not (name == "PreInvocation"
                                       and event.get("invocationNum") in (0, "0")):
        return
    from aaagent import session, sessions

    session_id = "agy:" + conv
    try:
        current = json.loads((project / ".aaagent" / "chat.json").read_text())
    except (OSError, ValueError):
        current = {}
    if not (isinstance(current, dict) and current.get("session_id") == session_id):
        session.record_chat(project, session_id, None, "antigravity")
    prompt = event.get("lastUserInput")
    if isinstance(prompt, str) and prompt:
        sessions.record_prompt(project, session_id, prompt)


def _stop(event: dict, project: Path) -> None:
    if event.get("fullyIdle") is False:
        return
    env = dict(os.environ)
    env["AAAGENT_PROJECT"] = str(project)
    subprocess.run([sys.executable, str(HOOKS / "chat_stop.py")], cwd=project, env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                   check=False)


def main() -> int:
    event_name = sys.argv[1] if len(sys.argv) > 1 else ""
    project = Path(sys.argv[2]) if len(sys.argv) > 2 else Path.cwd()
    try:
        data = json.loads(sys.stdin.read())
        if not isinstance(data, dict):
            raise ValueError("hook event must be a JSON object")
    except Exception:  # noqa: BLE001
        data = None

    if event_name == "guard":
        try:
            decision = _deny(DENY_GUARD) if data is None else _guard(data, project)
        except Exception:  # noqa: BLE001 - agy hooks fail open, so guard must fail closed
            decision = _deny(DENY_GUARD)
        print(json.dumps(decision))
        return 0
    try:
        if event_name == "record":
            _record(data or {}, project)
        elif event_name == "stop":
            _stop(data or {}, project)
    except Exception:  # noqa: BLE001 - bookkeeping hooks must never block the chat
        pass
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
