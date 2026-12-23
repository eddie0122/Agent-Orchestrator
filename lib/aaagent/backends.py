"""Worker backends: opencode (`opencode run`), headless Claude Code (`claude -p`) and
Google Antigravity (`agy -p`).

This module knows how to build a job's command and how to read and describe the JSON lines each
backend writes. It must not import session, dispatch, worker, tasks or models (import cycles);
config and sandbox are fine.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from . import compat, sandbox
from .config import ANTIGRAVITY_PREFIX, ROOT, Config, infer_backend, is_macos

HOOKS = ROOT / "claude" / "hooks"
DIM, BOLD, RED, GREEN, RESET = "\033[2m", "\033[1m", "\033[31m", "\033[32m", "\033[0m"


def color_enabled() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def paint(code: str, text: str) -> str:
    return f"{code}{text}{RESET}" if color_enabled() else text


def _short(value, limit: int = 110) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# -- the claude binary ---------------------------------------------------------

MACOS_CLAUDE_FALLBACKS = ("/opt/homebrew/bin/claude", "/usr/local/bin/claude")


def find_claude(cfg: Config) -> str | None:
    configured = cfg.orchestrator.get("claude_bin")
    if configured:
        return configured if Path(configured).is_file() else None
    if os.environ.get("AAAGENT_CLAUDE_BIN"):
        return os.environ["AAAGENT_CLAUDE_BIN"]
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    home = Path.home()
    suffix = ".exe" if compat.is_windows() else ""
    for cand in (home / ".local" / "bin" / f"claude{suffix}",
                 home / ".claude" / "local" / f"claude{suffix}"):
        if cand.is_file():
            return str(cand)
    if is_macos():
        for cand in MACOS_CLAUDE_FALLBACKS:
            if Path(cand).is_file():
                return cand
    bundled = []
    for ext_root in (".vscode-server", ".vscode", ".cursor-server"):
        bundled += glob.glob(str(home / ext_root / "extensions" / "anthropic.claude-code-*" /
                                 "resources" / "native-binary" / f"claude{suffix}"))

    def version_key(p: str):
        m = re.search(r"claude-code-(\d+)\.(\d+)\.(\d+)", p)
        return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)
    return max(bundled, key=version_key) if bundled else None


def worker_claude(cfg: Config) -> str | None:
    """The claude binary for worker jobs: workers.claude_bin, else the chat's."""
    configured = cfg.worker_claude_bin
    if configured:
        return configured if Path(configured).is_file() else None
    return find_claude(cfg)


# -- the Antigravity CLI -------------------------------------------------------

MACOS_AGY_FALLBACKS = ("/opt/homebrew/bin/agy", "/usr/local/bin/agy")


def antigravity_slug(model: str) -> str:
    """The `agy` model slug from an `antigravity/<slug>` model id (unchanged otherwise)."""
    text = str(model)
    return text[len(ANTIGRAVITY_PREFIX):] if text.startswith(ANTIGRAVITY_PREFIX) else text


def find_agy(cfg: Config) -> str | None:
    """The official `agy` binary: configured path, PATH, then common install locations."""
    configured = cfg.agy_bin
    if configured:
        return configured if Path(configured).is_file() else None
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    home = Path.home()
    local = home / ".local" / "bin" / ("agy.exe" if compat.is_windows() else "agy")
    if local.is_file():
        return str(local)
    if compat.is_windows():
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            cand = Path(localappdata) / "agy" / "bin" / "agy.exe"
            if cand.is_file():
                return str(cand)
    if is_macos():
        for cand in MACOS_AGY_FALLBACKS:
            if Path(cand).is_file():
                return cand
    return None


# -- the agent's system prompt ------------------------------------------------

def agent_prompt(agent: str) -> str:
    """The body of `opencode/agents/<agent>.md`, after its YAML frontmatter; "" when missing."""
    path = ROOT / "opencode" / "agents" / f"{agent}.md"
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ""
    ends = [i for i, line in enumerate(lines) if line.strip() == "---"]
    if len(ends) < 2 or ends[0] != 0:
        return ""
    return "\n".join(lines[ends[1] + 1:]).strip()


# -- settings ------------------------------------------------------------------

def _hook(name: str) -> str:
    python, path = str(sys.executable), str(HOOKS / name)
    if compat.is_windows():
        # Claude Code runs hooks through Git Bash, which wants POSIX paths and quoting.
        python, path = python.replace("\\", "/"), path.replace("\\", "/")
    return f"{shlex.quote(python)} {shlex.quote(path)}"


def claude_settings(phase: str) -> dict:
    """The `--settings` value for a worker job."""
    role = " reviewer" if phase == "review" else ""
    guard = {"matcher": "Read|Edit|Write|MultiEdit|NotebookEdit",
             "hooks": [{"type": "command", "command": _hook("guard_worker.py") + role}]}
    if phase == "commit":
        permissions = {
            "allow": ["Bash(git status*)", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)",
                      "Bash(git add *)", "Bash(git restore --staged *)", "Bash(git commit *)",
                      "Bash(git rev-parse*)", "Read", "Glob", "Grep"],
            "deny": ["Edit", "Write", "MultiEdit", "NotebookEdit", "Bash(git push*)",
                     "Bash(git commit*--amend*)", "Bash(git add -A*)", "Bash(git add --all*)",
                     "Bash(git add .)", "Bash(git add *.aaagent*)"],
        }
    else:
        permissions = {
            "allow": ["Bash", "Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Glob", "Grep"],
            "deny": ["Bash(git commit*)", "Bash(git push*)", "Bash(git reset*)", "Bash(git rebase*)",
                     "Bash(git clean*)", "Bash(git stash*)", "Bash(git checkout*)",
                     "Bash(git switch*)", "Bash(sudo *)", "Bash(su *)", "Bash(systemctl *)",
                     "Bash(shutdown*)", "Bash(reboot*)", "Bash(docker rm *)", "Bash(docker rmi *)",
                     "Bash(docker stop *)", "Bash(docker kill *)", "Bash(docker volume rm *)",
                     "Bash(docker compose down*)", "Bash(docker-compose down*)"],
        }
    return {"permissions": permissions, "hooks": {"PreToolUse": [guard]}}


def with_settings(cmd: list[str], extra: dict) -> list[str]:
    """A copy of `cmd` with `extra` merged into its `--settings` JSON.

    With no `--settings` the pair is inserted before the last argument (the prompt).
    """
    out = list(cmd)
    if "--settings" in out:
        index = out.index("--settings")
        try:
            old = json.loads(out[index + 1])
        except (IndexError, json.JSONDecodeError):
            old = {}
        out[index + 1] = json.dumps({**old, **extra})
    else:
        out[-1:-1] = ["--settings", json.dumps(extra)]
    return out


# -- Antigravity settings -------------------------------------------------------

# `command(X)` matches a word prefix; `command(regex:…)` matches a whole command line, so
# `git -C dir push` cannot slip past the `command(git push)` rule.
ANTIGRAVITY_DENIED_COMMANDS = (
    "git push", "git reset", "git rebase", "git clean", "git stash", "git checkout",
    "git switch", "sudo", "su", "systemctl", "shutdown", "reboot",
    "docker rm", "docker rmi", "docker stop", "docker kill", "docker volume rm",
    "docker compose down", "docker-compose down",
)
ANTIGRAVITY_DENIED_GIT_VERBS = (
    "push", "reset", "rebase", "clean", "stash", "checkout", "switch",
)
ANTIGRAVITY_COMMIT_ALLOW = (
    "git status", "git diff", "git log", "git show", "git add",
    "git restore --staged", "git commit", "git rev-parse",
)


def _antigravity_git_subcommand_regex(verb: str) -> str:
    """Match `verb` only as the git subcommand, after optional global options.

    `command(regex:…)` matches a whole command line and deny beats allow, so a loose
    `git( .*)? reset( .*)?` would also refuse `git commit -m "fix: reset the form"`.
    """
    return f"git( -[^ ]+( [^ -][^ ]*)?)* {verb}( .*)?"


def _resolved_path(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _unique_paths(paths) -> list[Path]:
    out: list[Path] = []
    for path in paths:
        resolved = _resolved_path(Path(path))
        if resolved not in out:
            out.append(resolved)
    return out


def antigravity_settings(phase: str, project: Path, workdir: Path, task_id: str,
                         cfg: Config, sandboxed: bool) -> dict:
    """The `--settings` dict for one `agy -p` job (overrides settings.json for this run only).

    Permission rules are `action(target)`; deny beats allow. Path globs are not supported, so
    concrete absolute paths are listed. A worktree task has its task folder in both the project
    and the workdir, and both are covered.
    """
    roots = _unique_paths((project, workdir))
    project, workdir = roots[0], roots[-1]
    task_dirs = _unique_paths(r / ".aaagent" / "tasks" / task_id for r in roots)

    deny = [f"command({cmd})" for cmd in ANTIGRAVITY_DENIED_COMMANDS]
    deny += [f"command(regex:{_antigravity_git_subcommand_regex(verb)})"
             for verb in ANTIGRAVITY_DENIED_GIT_VERBS]
    if phase != "commit":
        deny.append("command(git commit)")
        deny.append(f"command(regex:{_antigravity_git_subcommand_regex('commit')})")
    else:
        deny += ["command(git commit --amend)", "command(git add -A)",
                 "command(git add --all)", "command(git add .)"]
    hidden = sandbox.hidden_files(project, workdir, [".env", ".env.*"])
    if sandboxed and phase != "commit":
        hidden += sandbox.hidden_files(project, workdir, list(cfg.sandbox_hide))
    deny += [f"read_file({path})" for path in _unique_paths(hidden)]

    allow: list[str] = []
    if phase == "commit":
        allow += [f"command({cmd})" for cmd in ANTIGRAVITY_COMMIT_ALLOW]
        allow.append(f"read_file({workdir})")
        deny.append("write_file(*)")
    else:
        # Leaving out command(*) under sandboxed=True makes agy prompt instead of running
        # commands freely; enableTerminalSandbox + proceed-in-sandbox then approves them only
        # when the command runs inside agy's OS sandbox.
        if not sandboxed:
            allow.append("command(*)")
        else:
            allow += [f"read_url({domain})" for domain in cfg.sandbox_allowed_domains]
        allow.append(f"read_file({workdir})")
        if sandboxed and phase in ("implement", "fix", "review"):
            writable = _unique_paths(Path(os.path.expanduser(str(value)))
                                     for value in cfg.sandbox_writable)
            allow += [f"write_file({path})" for path in writable if path.is_dir()]
        if phase in ("implement", "fix"):
            allow.append(f"write_file({workdir})")
            for d in task_dirs:
                allow.append(f"read_file({d})")
                allow.append(f"write_file({d})")
            deny += [f"write_file({path})"
                     for path in sandbox.protected_files(project, workdir, task_id, phase)]
            deny += [f"write_file({d / 'state.json'})" for d in task_dirs]
        elif phase == "review":
            # The reviewer may only write its review into the task folder.
            for d in task_dirs:
                allow.append(f"write_file({d})")
            try:
                entries = list(workdir.iterdir())
            except OSError:
                entries = []
            deny += [f"write_file({_resolved_path(entry)})"
                     for entry in entries if entry.name != ".aaagent"]
            deny += [f"write_file({path})"
                     for path in sandbox.protected_files(project, workdir, task_id, phase)]
            deny += [f"write_file({d / 'state.json'})" for d in task_dirs]
            deny += [f"write_file({r / '.aaagent' / 'config.toml'})"
                     for r in (project, workdir)]

    settings = {"permissions": {"allow": allow, "deny": deny}}
    if sandboxed and phase != "commit":
        settings["enableTerminalSandbox"] = True
        settings["toolPermission"] = "proceed-in-sandbox"
    return settings


# -- the command ---------------------------------------------------------------

def command(job: dict, cfg: Config, project: Path | None = None,
            sandboxed: bool = False) -> list[str]:
    """The argv that runs `job` on its backend."""
    backend = job.get("backend") or infer_backend(job["model"])
    if backend == "antigravity":
        return _antigravity_command(job, cfg, project=project, sandboxed=sandboxed)
    if backend == "claude":
        claude = worker_claude(cfg)
        if not claude:
            raise FileNotFoundError(
                "Claude Code CLI not found (set workers.claude_bin or orchestrator.claude_bin)")
        cmd = [claude, "-p", "--output-format", "stream-json", "--verbose",
               "--model", job["model"],
               "--permission-mode", "default" if job["phase"] == "commit" else "acceptEdits",
               "--settings", json.dumps(claude_settings(job["phase"])),
               "--strict-mcp-config"]
        system = agent_prompt(job["agent"])
        if system:
            cmd += ["--append-system-prompt", system]
        if job.get("thinking"):
            cmd += ["--effort", job["thinking"]]
        if job.get("session"):
            cmd += ["--resume", job["session"]]
        cmd.append(job["prompt"])
        return cmd

    model = job["model"] + ("#" + job["thinking"] if job.get("thinking") else "")
    cmd = [cfg.opencode_bin, "run", "--auto", "--agent", job["agent"], "-m", model,
           "--format", "json", "--title", f"aaagent {job['task']} {job['phase']} r{job['round']}"]
    if job.get("session"):
        cmd += ["--session", job["session"]]
    cmd.append(job["prompt"])
    return cmd


def _antigravity_command(job: dict, cfg: Config, project: Path | None,
                         sandboxed: bool) -> list[str]:
    agy = find_agy(cfg)
    if not agy:
        raise FileNotFoundError(
            "Antigravity CLI (agy) not found (install it from "
            "https://antigravity.google/docs/cli/ or set workers.agy_bin)")
    workdir = Path(job["cwd"]) if job.get("cwd") else (Path(project) if project else Path.cwd())
    root = Path(project) if project else workdir
    system = agent_prompt(job["agent"])
    prompt = f"{system}\n\n{job['prompt']}" if system else job["prompt"]
    settings = antigravity_settings(job["phase"], root, workdir, str(job["task"]),
                                    cfg, sandboxed)
    cmd = [agy, "-p", prompt, "--output-format", "stream-json", "--model",
           antigravity_slug(job["model"]), "--mode", "accept-edits",
           "--disable-slash-commands", "--settings", json.dumps(settings)]
    if job.get("thinking"):
        cmd += ["--effort", job["thinking"]]
    if job.get("session"):
        cmd += ["--conversation", str(job["session"]).removeprefix("agy:")]
    if workdir != root:
        cmd += ["--add-dir", str(root / ".aaagent" / "tasks" / str(job["task"]))]
    return cmd


# -- one event -----------------------------------------------------------------

def _claude_error(event: dict) -> str:
    return str(event.get("result") or event.get("subtype") or "claude reported an error")


def read_event(backend: str, event: dict) -> dict:
    """Session, error and token counts of one JSON event; everything missing counts as 0/None."""
    out = {"session": None, "error": None, "input": 0, "output": 0}
    if backend == "antigravity":
        return _read_antigravity_event(event)
    if backend == "claude":
        sid = event.get("session_id")
        if isinstance(sid, str) and sid:
            out["session"] = sid
        if event.get("type") == "result":
            usage = event.get("usage") or {}
            out["input"] = (int(usage.get("input_tokens") or 0)
                            + int(usage.get("cache_creation_input_tokens") or 0)
                            + int(usage.get("cache_read_input_tokens") or 0))
            out["output"] = int(usage.get("output_tokens") or 0)
            if event.get("is_error"):
                out["error"] = _claude_error(event)
        return out

    sid = event.get("sessionID")
    if isinstance(sid, str) and sid.startswith("ses"):
        out["session"] = sid
    if event.get("type") == "error":
        err = event.get("error") or {}
        out["error"] = err.get("message") or json.dumps(err)
    part_tokens = (event.get("part") or {}).get("tokens") or {}
    out["input"] = int(part_tokens.get("input") or 0)
    out["output"] = int(part_tokens.get("output") or 0)
    return out


def _antigravity_error(result: dict) -> str:
    status = result.get("status")
    return str(result.get("error") or f"antigravity ended with status {status or 'unknown'}")


def _read_antigravity_event(event: dict) -> dict:
    out = {"session": None, "error": None, "input": 0, "output": 0}
    nested = (event.get("init"), event.get("step_update"), event.get("result"))
    for cand in (event.get("conversation_id"),
                 *((n or {}).get("conversation_id") for n in nested)):
        if isinstance(cand, str) and cand:
            out["session"] = "agy:" + cand
            break
    if event.get("event") == "result":
        result = event.get("result") or {}
        usage = result.get("usage") or {}
        out["input"] = int(usage.get("input_tokens") or 0)
        out["output"] = int(usage.get("output_tokens") or 0)
        if result.get("status") != "SUCCESS":
            out["error"] = _antigravity_error(result)
    # Step usage is a breakdown of the final result; never add it here.
    return out


# -- one readable line ---------------------------------------------------------

def describe(backend: str, event: dict, project: Path) -> str | None:
    """One or more readable output lines for a JSON event, or None."""
    if backend == "antigravity":
        return _describe_antigravity(event, project)
    if backend == "claude":
        return _describe_claude(event, project)
    return _describe_opencode(event, project)


def _describe_opencode(event: dict, project: Path) -> str | None:
    kind = event.get("type")
    part = event.get("part") or {}
    if kind == "tool_use":
        state = part.get("state") or {}
        inp = state.get("input") or {}
        target = inp.get("command") or inp.get("path") or inp.get("filePath") or inp.get("pattern") or inp
        if isinstance(target, str):
            target = compat.under(target, str(project)) or target
        line = f"  {part.get('tool', '?'):>6}  {_short(target)}"
        if state.get("status") == "error":
            return paint(RED, line + f"  ✗ {_short(state.get('error', ''), 60)}")
        return line
    if kind == "text" and part.get("text", "").strip():
        return paint(DIM, "  » " + _short(part["text"], 300))
    if kind == "error":
        err = event.get("error") or {}
        return paint(RED, f"  error: {err.get('message', err)}")
    return None


def _describe_claude(event: dict, project: Path) -> str | None:
    kind = event.get("type")
    if kind == "assistant":
        lines = []
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                inp = block.get("input") or {}
                target = (inp.get("command") or inp.get("file_path") or inp.get("path")
                          or inp.get("pattern") or inp)
                if isinstance(target, str):
                    target = compat.under(target, str(project)) or target
                lines.append(f"  {block.get('name', '?'):>6}  {_short(target)}")
            elif block.get("type") == "text" and (block.get("text") or "").strip():
                lines.append(paint(DIM, "  » " + _short(block["text"], 300)))
        return "\n".join(lines) if lines else None
    if kind == "result" and event.get("is_error"):
        return paint(RED, f"  error: {_claude_error(event)}")
    return None


def _describe_antigravity(event: dict, project: Path) -> str | None:
    kind = event.get("event")
    if kind == "step_update":
        step = event.get("step_update") or {}
        if step.get("state") != "DONE":
            return None
        if step.get("step_type") == "tool":
            info = step.get("tool_info") or {}
            params = info.get("parameters") or {}
            target = params.get("Path") or params.get("CommandLine") or params
            if isinstance(target, str):
                target = compat.under(target, str(project)) or target
            line = f"  {step.get('tool_name', '?'):>6}  {_short(target)}"
            err = info.get("error")
            if err:
                message = err.get("message") if isinstance(err, dict) else err
                return paint(RED, line + f"  ✗ {_short(message or '', 60)}")
            return line
        if step.get("step_type") == "agent_response":
            text = step.get("text_delta") or ""
            if str(text).strip():
                return paint(DIM, "  » " + _short(text, 300))
        return None
    if kind == "result":
        result = event.get("result") or {}
        if result.get("status") != "SUCCESS":
            return paint(RED, f"  error: {_antigravity_error(result)}")
        response = result.get("response") or ""
        if str(response).strip():
            return paint(DIM, "  » " + _short(response, 300))
    return None


# -- sessions ------------------------------------------------------------------

def session_fits(backend: str, session) -> bool:
    """Whether a stored session id belongs to this backend (a switched worker starts afresh)."""
    if not session:
        return False
    if backend == "antigravity":
        return str(session).startswith("agy:")
    if backend == "claude":
        return not str(session).startswith("ses") and not str(session).startswith("agy:")
    return str(session).startswith("ses")
