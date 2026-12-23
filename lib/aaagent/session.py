"""`aaagent` with no subcommand: open the chat with the orchestrator and start the workers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import attach, branching, compat, dispatch, gitutil, sessions, tasks, worker, worktrees
from .backends import (_antigravity_git_subcommand_regex, antigravity_slug, find_agy,
                       find_claude, session_fits)
from .config import (REVIEWER, ROOT, Config, infer_backend, project_config_path,
                     set_toml_value)

AAAGENT_BIN = ROOT / "bin" / "aaagent"
HOOKS = ROOT / "claude" / "hooks"

# Configuration variables the tmux panes must keep. tmux panes inherit the tmux server's
# environment, not the launcher's, so a server that was already running would lose these.
# Only this explicit list: marker variables (AAAGENT_DRIVER, AAAGENT_FOREGROUND, ...) must
# not leak into the panes.
FORWARDED_ENV = ("AAAGENT_USER_CONFIG", "AAAGENT_CLAUDE_BIN", "AAAGENT_OPENCODE_BIN",
                 "AAAGENT_AGY_BIN", "AAAGENT_GEMINI_DIR",
                 "AAAGENT_GH", "AAAGENT_FETCH_TIMEOUT", "AAAGENT_POLL_SECONDS", "AAAGENT_BIN")


def unfinished_tasks(project: Path, cfg: Config) -> list[str]:
    """One status line per task that is neither committed nor abandoned."""
    return [dispatch.status_line(task, cfg) for task in tasks.all_tasks(project)
            if task.load().get("status") not in tasks.FINAL_STATUSES]


def open_branch_section(cfg: Config, project: Path) -> str:
    """The paragraph that tells a new chat about a branch that is still open; "" if none."""
    try:
        info = branching.git_status(project, cfg).get("batch")
    except Exception:  # noqa: BLE001 - a git problem must never block the chat from starting
        return ""
    if not info:
        return ""
    ids = ", ".join(info.get("tasks") or []) or "-"
    return ("\n## Open branch from an earlier chat\n"
            f"The branch {info.get('branch')} (from {info.get('base')}) is still open with "
            f"{info.get('commits') or 0} commit(s); tasks: {ids}.\n"
            "Tell the user in your first reply and ask whether to open a pull request "
            "(`aaagent pr`), finish it without one (`aaagent branch-done`), or keep working on "
            "it (new tasks join it).\n")


def orchestrator_prompt(cfg: Config, project: Path | None = None) -> str:
    text = (ROOT / "prompts" / "orchestrator.md").read_text()
    workers = ", ".join(f"{w} ({cfg.worker_model(w)})" for w in cfg.worker_names())
    text = (text.replace("{workers}", workers)
                .replace("{default_worker}", cfg.default_worker)
                .replace("{fallback_worker}", cfg.fallback_worker))
    reviewer = cfg.reviewer_worker
    if reviewer:
        note = (ROOT / "prompts" / "orchestrator-worker-review.md").read_text()
        text += note.replace("{model}", cfg.worker_label(REVIEWER))
    pending = unfinished_tasks(project, cfg) if project else []
    if pending:
        text += ("\n## Unfinished work from an earlier chat\n"
                 "These tasks were open when this chat started:\n\n"
                 + "\n".join(f"- {line}" for line in pending) + "\n")
    if project:
        if gitutil.no_git(project):
            text += (ROOT / "prompts" / "orchestrator-no-git.md").read_text()
        else:
            text += open_branch_section(cfg, project)
            if worktrees.enabled(project, cfg):
                text += (ROOT / "prompts" / "orchestrator-worktree.md").read_text()
    return text


def _hook(name: str) -> str:
    python, path = str(sys.executable), str(HOOKS / name)
    if compat.is_windows():
        # Claude Code runs hooks through Git Bash, which wants POSIX paths and quoting.
        python, path = python.replace("\\", "/"), path.replace("\\", "/")
    return f"{shlex.quote(python)} {shlex.quote(path)}"


def _denied_git(project: Path) -> list[str]:
    """The git commands the Claude chat may never run; they match the opencode chat's list."""
    deny = ["git push*", "git commit*", "git reset*"]
    if gitutil.no_git(project):
        # There is no repository to create: aaagent's own history lives in .aaagent/shadow.git.
        deny.append("git init*")
    # The worker agent denies these too: the chat must not switch branches or discard work.
    deny += ["git rebase*", "git clean*", "git stash*", "git checkout*", "git switch*"]
    return deny


def _opencode_denied_git(project: Path) -> list[str]:
    """The git commands the opencode chat may never run (opencode's `shell` permissions)."""
    deny = ["git commit *", "git * commit *", "git push *", "git * push *", "git reset *"]
    if gitutil.no_git(project):
        deny.append("git init *")
    # The worker agent denies these too: the chat must not switch branches or discard work.
    deny += ["git rebase *", "git clean *", "git stash *", "git checkout *", "git switch *"]
    return deny


def claude_settings(project: Path) -> dict:
    deny = [f"Bash({pattern})" for pattern in _denied_git(project)]
    return {
        "permissions": {
            "allow": ["Bash(aaagent *)", "Bash(git status*)", "Bash(git diff*)", "Bash(git log*)",
                      "Bash(git show*)", "Read", "Glob", "Grep"],
            "deny": deny,
        },
        "hooks": {
            "PreToolUse": [{
                "matcher": "Edit|Write|MultiEdit|NotebookEdit",
                "hooks": [{"type": "command", "command": _hook("guard_edit.py")}],
            }],
            # Remembers the chat's session id in .aaagent/chat.json for `aaagent -c`, and the
            # project's chat sessions in .aaagent/sessions.json.
            "SessionStart": [{"hooks": [{"type": "command", "command": _hook("record_session.py")}]}],
            # Copies images the prompt mentions from the user's computer (VSCode Remote-SSH),
            # and titles the chat session in .aaagent/sessions.json.
            "UserPromptSubmit": [{"hooks": [
                {"type": "command", "command": _hook("local_images.py"), "timeout": 30},
                {"type": "command", "command": _hook("record_session.py")},
            ]}],
            # `aaagent pr` asks for a new chat: restart it once the reply has ended.
            "Stop": [{"hooks": [{"type": "command", "command": _hook("chat_stop.py")}]}],
        },
    }


def claude_command(project: Path, cfg: Config, claude: str, first_prompt: str | None,
                   resume_id: str | None = None, model: str | None = None) -> list[str]:
    cmd = [claude, "--model", model or cfg.planner_model,
           "--permission-mode", "acceptEdits",
           "--settings", json.dumps(claude_settings(project)),
           "--append-system-prompt", orchestrator_prompt(cfg, project),
           "-n", f"aaagent {project.name}"]
    if resume_id:
        cmd += ["--resume", resume_id]
    extra_args = [str(a) for a in cfg.orchestrator.get("extra_args", [])]
    if cfg.planner_thinking and "--effort" not in extra_args:
        cmd += ["--effort", cfg.planner_thinking]
    cmd += extra_args
    if first_prompt:
        cmd.append(first_prompt)
    return cmd


# -- opencode chats -----------------------------------------------------------

def opencode_chat_dir(project: Path) -> Path:
    return project / ".aaagent" / "opencode-chat"


def opencode_agent_text(cfg: Config, project: Path) -> str:
    """The opencode agent file: permissions plus the orchestrator's system prompt."""
    lines = [
        "---",
        "description: aaagent orchestrator (plans and reviews; workers implement)",
        "mode: primary",
        "permissions:",
        '  - action: "*"',
        '    resource: "*"',
        "    effect: allow",
        "  - action: edit",
        '    resource: "*"',
        "    effect: deny",
        # opencode matches edit resources against project-relative paths, so the absolute
        # project path here would silently allow nothing: allow both relative shapes.
        "  - action: edit",
        '    resource: ".aaagent/*"',
        "    effect: allow",
        "  - action: edit",
        '    resource: "*/.aaagent/*"',
        "    effect: allow",
    ]
    for pattern in _opencode_denied_git(project):
        lines += ["  - action: shell", f'    resource: "{pattern}"', "    effect: deny"]
    body = orchestrator_prompt(cfg, project)
    extra = (ROOT / "prompts" / "orchestrator-opencode.md").read_text()
    lines += ["---", "", body + extra]
    return "\n".join(lines)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    compat.replace(tmp, path)


def opencode_chat_config(cfg: Config, model: str | None = None) -> dict:
    """The opencode config for the chat: opencode.json and OPENCODE_CONFIG_CONTENT share it."""
    return {"default_agent": "aaagent-orchestrator", "model": model or cfg.planner_model}


def write_opencode_chat_config(project: Path, cfg: Config, model: str | None = None) -> Path:
    """Write opencode's config and agent file for the chat; returns their directory."""
    directory = opencode_chat_dir(project)
    data = opencode_chat_config(cfg, model)
    _write_atomic(directory / "opencode.json", json.dumps(data, indent=2) + "\n")
    _write_atomic(directory / "agents" / "aaagent-orchestrator.md",
                  opencode_agent_text(cfg, project))
    return directory


def new_opencode_session_id() -> str:
    return "ses_aaagent" + time.strftime("%Y%m%d%H%M%S") + "_" + secrets.token_hex(3)


def opencode_env(project: Path, cfg: Config, model: str | None = None) -> dict[str, str]:
    """The environment variables the opencode chat needs: its config dir and override content."""
    directory = write_opencode_chat_config(project, cfg, model)
    # A project's own opencode.json can set `default_agent` too, which wins over
    # OPENCODE_CONFIG_DIR. OPENCODE_CONFIG_CONTENT is applied last, so our agent wins while
    # the project's other settings (MCP servers etc.) still load.
    content = json.dumps(opencode_chat_config(cfg, model), separators=(",", ":"))
    return {"PWD": str(project), "OPENCODE_CONFIG_DIR": str(directory),
            "OPENCODE_CONFIG_CONTENT": content}


def opencode_command(project: Path, cfg: Config, first_prompt: str | None,
                     session_id: str, model: str | None = None) -> list[str]:
    env = opencode_env(project, cfg, model)
    cmd: list[str] = []
    if not compat.is_windows():
        cmd = ["env", *(f"{key}={value}" for key, value in env.items())]
    cmd += [cfg.opencode_bin, "--standalone", "-s", session_id]
    if first_prompt:
        cmd += ["--prompt", first_prompt]
    cmd.append(str(project))
    return cmd


def chat_env(project: Path, cfg: Config, env: dict, model: str | None = None) -> dict:
    """The chat's environment: `env`, plus what the backend needs on Windows."""
    out = dict(env)
    if not compat.is_windows():
        return out
    backend = infer_backend(model or cfg.planner_model)
    if backend == "opencode":
        out.update(opencode_env(project, cfg, model))
    elif backend == "claude":
        out["CLAUDE_CODE_USE_POWERSHELL_TOOL"] = "0"
    return out


# -- Antigravity chats --------------------------------------------------------

# agy gives a custom agent without `tools:` no edit or command tools.
ANTIGRAVITY_TOOLS = ("read_file", "write_file", "edit_file", "run_command", "search_web")


def gemini_dir() -> Path:
    """The Gemini user config dir where agy reads custom agents from."""
    override = os.environ.get("AAAGENT_GEMINI_DIR")
    return Path(override) if override else Path.home() / ".gemini"


def antigravity_agent_name(project: Path) -> str:
    """A per-project agent name: the prompt says which project this chat belongs to."""
    suffix = hashlib.sha1(str(project.resolve()).encode()).hexdigest()[:6]
    return ("aaagent-" + re.sub(r"[^A-Za-z0-9_-]", "-", project.name) + "-" + suffix)


def _agy_hook_command(event: str, project: Path) -> str:
    argv = [sys.executable, str(HOOKS / "agy_chat.py"), event, str(project)]
    return subprocess.list2cmdline(argv) if compat.is_windows() else shlex.join(argv)


def write_antigravity_agent(project: Path, cfg: Config) -> Path:
    """Write the project's agy custom agent and its hooks.json; returns the agent's directory."""
    name = antigravity_agent_name(project)
    directory = gemini_dir() / "config" / "agents" / name
    body = (orchestrator_prompt(cfg, project)
            + (ROOT / "prompts" / "orchestrator-antigravity.md").read_text())
    agent_md = "\n".join([
        "---",
        f"name: {name}",
        "description: aaagent orchestrator (plans and reviews; workers implement)",
        "mainAgent: true",
        "subagent: false",
        f"tools: [{', '.join(ANTIGRAVITY_TOOLS)}]",
        "hooks: [hooks.json]",
        "---",
        "",
        body,
    ])
    hooks = {"aaagent": {
        "PreToolUse": [{
            "matcher": "write_file|edit_file|run_command",
            "hooks": [{"type": "command", "command": _agy_hook_command("guard", project),
                       "timeout": 10}],
        }],
        "SessionStart": [{"type": "command", "command": _agy_hook_command("record", project)}],
        "PreInvocation": [{"type": "command", "command": _agy_hook_command("record", project)}],
        "Stop": [{"type": "command", "command": _agy_hook_command("stop", project)}],
    }}
    _write_atomic(directory / "agent.md", agent_md)
    _write_atomic(directory / "hooks.json", json.dumps(hooks, indent=2) + "\n")
    return directory


def antigravity_chat_settings(project: Path) -> dict:
    """The `--settings` for an interactive agy chat: only .aaagent/ is writable."""
    root = project.resolve()
    allow = ["command(aaagent)"]
    allow += [f"command(git {verb})" for verb in ("status", "diff", "log", "show")]
    allow += [f"read_file({root})", f"write_file({root / gitutil.AGENT_DIR})"]
    deny: list[str] = []
    for pattern in _denied_git(project):
        verb = pattern.split()[1].rstrip("*")
        deny.append(f"command(git {verb})")
        deny.append(f"command(regex:{_antigravity_git_subcommand_regex(verb)})")
    try:
        entries = list(project.iterdir())
    except OSError:
        entries = []
    # A second safety net, since hooks fail open: deny every existing top-level entry
    # except .aaagent. A symlink may also resolve elsewhere, so deny that target too
    # unless it is .aaagent, the project itself, inside .aaagent, or a parent of it.
    agent_dir = root / gitutil.AGENT_DIR
    for entry in entries:
        if entry.name == gitutil.AGENT_DIR:
            continue
        link = root / entry.name
        deny.append(f"write_file({link})")
        try:
            resolved = entry.resolve()
        except (OSError, RuntimeError):
            continue
        if (resolved == link or resolved == agent_dir or agent_dir in resolved.parents
                or resolved == root or resolved in root.parents):
            continue
        deny.append(f"write_file({resolved})")
    return {"permissions": {"allow": allow, "deny": deny}, "enableTerminalSandbox": False}


def antigravity_command(project: Path, cfg: Config, agy: str, first_prompt: str | None,
                        resume_id: str | None = None, model: str | None = None) -> list[str]:
    """The argv that opens the interactive Antigravity chat."""
    directory = write_antigravity_agent(project, cfg)
    settings = antigravity_chat_settings(project)
    cmd = [agy, "--model", antigravity_slug(model or cfg.planner_model),
           "--agent", directory.name, "--mode", "accept-edits",
           "--settings", json.dumps(settings)]
    if cfg.planner_thinking:
        cmd += ["--effort", cfg.planner_thinking]
    if resume_id:
        conv = resume_id[len("agy:"):] if resume_id.startswith("agy:") else resume_id
        cmd += ["--conversation", conv]
    if first_prompt:
        cmd += ["-i", first_prompt]
    return cmd


def record_chat(project: Path, session_id: str, first_prompt: str | None, backend: str,
                transcript: str | None = None) -> None:
    """chat.json and sessions.json for an opencode or Antigravity chat, mirroring record_session.py."""
    path = chat_file(project)
    try:
        old = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        old = {}
    if not isinstance(old, dict):
        old = {}

    previous = old.get("previous")
    if old.get("session_id") and old["session_id"] != session_id:
        # Only a chat that was really used becomes `previous`; opencode and Antigravity always were.
        old_transcript = old.get("transcript_path")
        if (old.get("backend") in ("opencode", "antigravity")
                or (old_transcript and Path(old_transcript).is_file())):
            previous = {k: old.get(k) for k in
                        ("session_id", "transcript_path", "at", "backend") if k in old}
    record = {
        "session_id": session_id,
        "transcript_path": transcript,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "backend": backend,
        "previous": previous,
    }
    _write_atomic(path, json.dumps(record, indent=2) + "\n")
    sessions.record_start(project, session_id, transcript, backend=backend)
    if first_prompt:
        sessions.record_prompt(project, session_id, first_prompt)


def chat_command(project: Path, cfg: Config, first_prompt: str | None,
                 resume_id: str | None = None, model: str | None = None) -> list[str]:
    """The command that opens the chat, on Claude Code, opencode or Antigravity."""
    backend = infer_backend(model or cfg.planner_model)
    if resume_id and not session_fits(backend, resume_id):
        # Never hand a Claude session id to opencode or the reverse.
        resume_id = None
    if backend == "claude":
        claude = find_claude(cfg)
        if not claude:
            raise RuntimeError("Claude Code CLI not found")
        return claude_command(project, cfg, claude, first_prompt, resume_id, model)
    if backend == "antigravity":
        agy = find_agy(cfg)
        if not agy:
            raise RuntimeError("Antigravity CLI (agy) not found; install it from "
                               "https://antigravity.google/docs/cli/ or set workers.agy_bin")
        if resume_id:
            # A resumed conversation already has an id; a new one is recorded by the hook.
            record_chat(project, resume_id, first_prompt, "antigravity")
        return antigravity_command(project, cfg, agy, first_prompt, resume_id, model)

    binary = shutil.which(cfg.opencode_bin) or (
        cfg.opencode_bin if Path(cfg.opencode_bin).is_file() else None)
    if not binary:
        if compat.is_windows():
            raise RuntimeError("opencode not found; run npm install -g @opencode/cli "
                               "or set workers.opencode_bin")
        raise RuntimeError("opencode not found; run install.sh or set workers.opencode_bin")
    session_id = resume_id or new_opencode_session_id()
    record_chat(project, session_id, first_prompt, "opencode")
    return opencode_command(project, cfg, first_prompt, session_id, model)


# -- the chat aaagent last opened (written by claude/hooks/record_session.py) ----

def chat_file(project: Path) -> Path:
    return project / ".aaagent" / "chat.json"


def _usable(entry, backend: str | None = None) -> str | None:
    """The entry's session id, if its conversation is still on disk.

    An opencode or Antigravity chat has no transcript file; its entry is usable as long as
    the backend matches the chat that is about to start.
    """
    if not isinstance(entry, dict) or not entry.get("session_id"):
        return None
    entry_backend = entry.get("backend") or "claude"
    if backend is not None and entry_backend != backend:
        return None
    if entry_backend in ("opencode", "antigravity"):
        return entry["session_id"]
    transcript = entry.get("transcript_path")
    return entry["session_id"] if transcript and Path(transcript).is_file() else None


def _chat_record(project: Path) -> dict:
    try:
        data = json.loads(chat_file(project).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def last_chat(project: Path, backend: str | None = None) -> str | None:
    """Session id of the most recent chat that was actually used, for `aaagent -c`."""
    if backend is None:
        backend = Config.load(project).planner_backend
    record = _chat_record(project)
    return _usable(record, backend) or _usable(record.get("previous"), backend)


def previous_chat(project: Path, backend: str | None = None) -> str | None:
    """Session id of the chat before the one that is open now."""
    if backend is None:
        backend = Config.load(project).planner_backend
    return _usable(_chat_record(project).get("previous"), backend)


def session_env(project: Path) -> dict:
    """The env for the chat: in No Git mode GIT_DIR/GIT_WORK_TREE point at the shadow."""
    env = gitutil.git_env(project)
    env["AAAGENT_PROJECT"] = str(project)
    env["PATH"] = f"{ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    return env


def ensure_repo(start: Path) -> Path | None:
    """The project for `start`: a No Git folder or repository root; else ask git init or No Git."""
    project = gitutil.find_project(start)
    if project:
        return project
    print(f"{start} is not a git repository.")
    print("  g  run `git init` here (aaagent commits each task; branches and pull requests work)")
    print("  n  No Git: work in this folder without git "
          "(aaagent keeps its own history in .aaagent/shadow.git)")
    if not sys.stdin.isatty():
        print("Start aaagent in a terminal to choose, or run `git init` first.")
        return None
    answer = input("Choose [g/n], anything else cancels: ").strip().lower()
    if answer in ("g", "git"):
        subprocess.run(["git", "init", "-q"], cwd=start, check=True)
        return start
    if answer in ("n", "no", "none"):
        (start / ".aaagent").mkdir(parents=True, exist_ok=True)
        set_toml_value(project_config_path(start), "git", "branch_mode", "none")
        gitutil.ensure_shadow(start)
        print("No Git mode: aaagent keeps its own history in .aaagent/shadow.git")
        return start
    return None


def _exclude_in_the_real_repository(project: Path) -> None:
    """Add .aaagent/ to the real repository's .git/info/exclude (No Git mode).

    `gitutil.ensure_excluded` cannot do this in No Git mode: its env points at the shadow.
    The file is local and never committed.
    """
    env = {k: v for k, v in os.environ.items() if k not in gitutil.GIT_ENV_KEYS}
    proc = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=project,
                          capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        return
    git_dir = Path(proc.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = project / git_dir
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    if f"/{gitutil.AGENT_DIR}/" not in text.split():
        with exclude.open("a") as fh:
            fh.write(("" if text.endswith("\n") or not text else "\n")
                     + f"/{gitutil.AGENT_DIR}/\n")


def init_project(project: Path, cfg: Config) -> None:
    for sub in ("tasks", "queue", "results", "workers", "attachments", "fetch"):
        (project / ".aaagent" / sub).mkdir(parents=True, exist_ok=True)
    if gitutil.no_git(project):
        gitutil.ensure_shadow(project)
        # The real repository, when there is one, must not list .aaagent/ as untracked.
        if not cfg.track_agent_dir and gitutil.find_root(project) == project.resolve():
            _exclude_in_the_real_repository(project)
    elif not cfg.track_agent_dir:
        gitutil.ensure_excluded(project)


def _run_chat(project: Path, cmd: list[str], env: dict) -> int:
    """Run the chat in this terminal; on Windows record its pid for `aaagent kill`."""
    if not compat.is_windows():
        return subprocess.call(cmd, cwd=project, env=env)
    pid_file = project / ".aaagent" / "chat.pid"
    pid = str(os.getpid())
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(pid)
    try:
        return subprocess.call(compat.resolve_argv(cmd), cwd=project, env=env)
    finally:
        try:
            if pid_file.read_text().strip() == pid:
                pid_file.unlink()
        except OSError:
            pass


def launch(start: Path, first_prompt: str | None = None, use_tmux: bool = True,
           manage_workers: bool = True, resume: bool = False, model: str | None = None,
           session_ref: str | None = None) -> int:
    """Open the orchestrator chat.

    manage_workers=False: only run the chat; something else (the VSCode extension's worker
    terminals) runs the workers.
    resume=True: reopen the last aaagent chat of this project instead of starting a new one.
    model: planner model for this chat only (default: the configured one).
    session_ref: reopen this chat session (an id or id prefix from `aaagent sessions`).
    """
    project = ensure_repo(start)
    if project is None:
        return 1
    cfg = Config.load(project)
    init_project(project, cfg)
    backend = infer_backend(model or cfg.planner_model)
    env = chat_env(project, cfg, session_env(project), model)
    resume_id = last_chat(project, backend) if resume else None
    if session_ref:
        match = sessions.find(project, session_ref)
        if (match.get("backend") or "claude") != backend:
            print(f"session {match['short']} is a {match.get('backend') or 'claude'} chat; "
                  f"this chat runs on {backend}.")
            print("no earlier aaagent chat for this project; starting a new one.")
        else:
            resume_id = match["id"]
    elif resume and not resume_id:
        print("no earlier aaagent chat for this project; starting a new one.")
    try:
        cmd = chat_command(project, cfg, first_prompt, resume_id, model)
    except RuntimeError as exc:
        if backend == "claude":
            install = "install.ps1" if compat.is_windows() else "install.sh"
            print(f"Claude Code CLI not found. Run {install}, or set orchestrator.claude_bin in "
                  "~/.config/aaagent/config.toml.")
        else:
            print(str(exc))
        return 1
    names = cfg.worker_names()

    if not manage_workers:
        return _run_chat(project, cmd, env)

    if use_tmux and shutil.which("tmux"):
        return _launch_tmux(project, cmd, names, env)

    for name in names:
        worker.start_background(project, name)
    print(f"Workers running in the background ({', '.join(names)}). "
          f"Follow tasks and workers from another terminal with `aaagent ui`.")
    try:
        return _run_chat(project, cmd, env)
    finally:
        # Closing the chat must not kill a worker in the middle of a job.
        _stopped, left = worker.stop_idle(project, [*names, REVIEWER])
        if left:
            print(f"still working in the background: {', '.join(left)}")


def _write_chat_script(project: Path, claude_cmd: list[str], env: dict, close: str) -> Path:
    """The chat pane's command. It carries the whole system prompt, so it lives in a file to stay
    clear of tmux's argument limits. Replaced atomically: a running copy keeps reading the old one.
    """
    py, aaagent = shlex.quote(sys.executable), shlex.quote(str(AAAGENT_BIN))
    script = project / ".aaagent" / "run-orchestrator.sh"
    tmp = script.with_name(f"{script.name}.{os.getpid()}.tmp")
    tmp.write_text(f"#!/bin/sh\n{_exports(project, env, AAAGENT_TMUX_CLOSE=close)}\n"
                   f"{shlex.join(claude_cmd)}\n"
                   f"{py} {aaagent} stop --idle >/dev/null 2>&1\n"
                   f"{close}\n")
    tmp.chmod(0o700)
    tmp.replace(script)
    return script


def _exports(project: Path, env: dict, **extra: str) -> str:
    pairs = {"AAAGENT_PROJECT": str(project), "PATH": env["PATH"]}
    for key in ("GIT_DIR", "GIT_WORK_TREE"):
        if key in env:
            pairs[key] = env[key]
    # tmux panes inherit the tmux server's environment, not the launcher's; keep aaagent's
    # configuration variables so a pre-existing server does not lose them.
    for key in FORWARDED_ENV:
        if key in env:
            pairs[key] = env[key]
    pairs.update(extra)
    script = "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in pairs.items()) + "; "
    if "GIT_DIR" not in env and "GIT_WORK_TREE" not in env:
        # tmux starts the pane from a shell that may have them set: never leak a stale value.
        script = "unset GIT_DIR GIT_WORK_TREE; " + script
    return script


def tmux_session_name(project: Path) -> str:
    """The tmux session for a project: its folder name plus a hash of the resolved path.

    Two projects whose folders share a name must not join one tmux session.
    """
    return ("aaagent-" + re.sub(r"[^A-Za-z0-9_-]", "-", project.name) + "-"
            + hashlib.sha1(str(project.resolve()).encode()).hexdigest()[:6])


def _launch_tmux(project: Path, claude_cmd: list[str], names: list[str], env: dict) -> int:
    """One window: the chat on the left, the dashboard (`aaagent ui`) on the right."""
    session = tmux_session_name(project)
    py, aaagent = shlex.quote(sys.executable), shlex.quote(str(AAAGENT_BIN))

    inside = bool(os.environ.get("TMUX"))
    if not inside and subprocess.run(["tmux", "has-session", "-t", session],
                                     capture_output=True).returncode == 0:
        return subprocess.call(["tmux", "attach", "-t", session])

    # Workers run in the background and log to .aaagent/workers/; the dashboard shows the log.
    for name in names:
        worker.start_background(project, name)

    close = "tmux kill-window" if inside else f"tmux kill-session -t {shlex.quote(session)}"
    main = f"sh {shlex.quote(str(_write_chat_script(project, claude_cmd, env, close)))}"
    if inside:
        new = ["new-window", "-P", "-F", "#{pane_id}", "-n", "aaagent", "-c", str(project), main]
    else:
        new = ["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", session, "-n", "aaagent",
               "-x", "220", "-y", "50", "-c", str(project), main]
    chat_pane = subprocess.run(["tmux", *new], capture_output=True, text=True, check=True).stdout.strip()
    attach.chat_pane_file(project).write_text(chat_pane + "\n")
    attach.tag_chat_pane(chat_pane, project)
    subprocess.run(["tmux", "set-option", "-w", "-t", chat_pane, "remain-on-exit", "off"],
                   capture_output=True)
    if not inside:
        # Our own session: let a click move between the chat and the dashboard.
        subprocess.run(["tmux", "set-option", "-t", session, "mouse", "on"], capture_output=True)

    ui_cmd = (_exports(project, env, AAAGENT_CHAT_PANE=chat_pane, AAAGENT_TMUX_CLOSE=close)
              + f"{py} {aaagent} ui; exec $SHELL")
    subprocess.run(["tmux", "split-window", "-h", "-l", "40%", "-t", chat_pane, "-c", str(project),
                    ui_cmd], check=True)
    subprocess.run(["tmux", "select-pane", "-t", chat_pane], check=True)
    if inside:
        return 0
    return subprocess.call(["tmux", "attach", "-t", session])


def respawn_chat(project: Path, chat_pane: str, resume_id: str | None, close: str,
                 first_prompt: str | None = None) -> None:
    """Restart the chat pane on an earlier conversation (the dashboard's `R` key), or on a
    fresh chat when resume_id is None (the `N` key, and `aaagent pr`'s new chat). A first
    prompt is passed to the chat command, so the fresh chat answers it."""
    cfg = Config.load(project)
    env = session_env(project)
    cmd = chat_command(project, cfg, first_prompt, resume_id)
    script = _write_chat_script(project, cmd, env, close)
    proc = subprocess.run(["tmux", "respawn-pane", "-k", "-t", chat_pane, "-c", str(project),
                           f"sh {shlex.quote(str(script))}"], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "tmux could not restart the chat pane")


def restart_pending_chat(project: Path, delay: float = 1.0) -> bool:
    """Start a fresh chat when `aaagent pr` left `.aaagent/new-chat-pending.json` behind.

    Runs detached from the chat's Stop hook, a moment after the final reply, so the reply is
    on screen before the pane is replaced. The marker is claimed with `compat.replace` first, so
    two stops that race start at most one new chat. True when a new chat was started.
    """
    if delay > 0:
        time.sleep(delay)
    pending = project / ".aaagent" / "new-chat-pending.json"
    claimed = pending.with_name(f"new-chat-claimed.{os.getpid()}.json")
    try:
        compat.replace(pending, claimed)    # another restart may have claimed it first
    except OSError:
        return False
    try:
        text = claimed.read_text()
    except OSError:
        return False
    finally:
        try:
            claimed.unlink()
        except OSError:
            pass
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        prompt = None

    pane = attach.owned_chat_pane(project)
    if pane is None:
        return False
    close = os.environ.get("AAAGENT_TMUX_CLOSE") or "tmux kill-window"
    respawn_chat(project, pane, None, close, first_prompt=prompt)
    return True
