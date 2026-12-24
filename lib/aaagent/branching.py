"""One session branch at a time: `[git] branch_mode = current | branch | pr | pr-auto | none`.

A working tree has one branch checked out, so a branch belongs to a chat session. It starts at
the first `aaagent dispatch` of a task while no batch is open, every task dispatched while it is
open joins it (also after a pause with no active task), and it ends only when `aaagent pr` or
`aaagent branch-done` finishes it — or by itself, without pushing and with the branch deleted,
when it goes idle with no commits at all. When its last active task is committed, the branch
stays open and the lines that dispatch prints tell the planner to ask the user what to do; in
`pr-auto` mode they tell the planner to run `aaagent pr` by itself. That pull request leaves
`.aaagent/new-chat-pending.json`, so the chat restarts with a summary of the pull request.

Files, inside `.aaagent/`:
    batch.json                                   the open batch (session branch)
    batches/<YYYYmmdd-HHMMSS>-<branch>.json      every finished branch
    new-chat-pending.json                        a pr-auto pull request: the chat restarts
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import compat, gitutil, tasks
from .config import BRANCH_MODES, Config, project_config_path, set_toml_value

# The first word of a task's slug picks the branch prefix; anything else is a feature.
PREFIXES = {"fix": "fix", "bug": "fix", "bugfix": "fix", "hotfix": "fix", "docs": "docs",
            "doc": "docs", "refactor": "refactor", "test": "test", "tests": "test",
            "chore": "chore", "feat": "feat", "feature": "feat"}
DEFAULT_PREFIX = "feat"

# The push and the pull request run without a terminal and never wait forever.
PUSH_TIMEOUT_SECONDS = 120
GH_TIMEOUT_SECONDS = 60

# The optional integration check (`[integration]`): how much output is kept, and how long
# it may run when `timeout_minutes` is missing or invalid.
INTEGRATION_TAIL = 30
INTEGRATION_TIMEOUT_MINUTES = 20
# A timed-out check gets SIGTERM, then SIGKILL this many seconds later.
INTEGRATION_KILL_GRACE = 5


# -- files ---------------------------------------------------------------------

def batch_file(project: Path) -> Path:
    return tasks.agent_dir(project) / "batch.json"


def batches_dir(project: Path) -> Path:
    return tasks.agent_dir(project) / "batches"


def new_chat_pending_file(project: Path) -> Path:
    """The marker that asks for a fresh chat after a `pr-auto` pull request."""
    return tasks.agent_dir(project) / "new-chat-pending.json"


def pr_lock_file(project: Path) -> Path:
    """The lock that keeps two `aaagent pr` / `aaagent merge` / `aaagent branch-done` runs apart."""
    return tasks.agent_dir(project) / "pr.lock"


_pr_lock_state = threading.local()


@contextmanager
def pr_lock(project: Path):
    """Serialise `aaagent pr`, `aaagent merge` and `aaagent branch-done`: `flock` across processes.

    Re-entrant in one thread (because `retry_pr` calls `finish`). Unlike a blocking lock, a
    second run is refused at once: waiting forever would hide the conflict from the user.
    """
    depth = getattr(_pr_lock_state, "depth", 0)
    if depth:
        _pr_lock_state.depth = depth + 1
        try:
            yield
        finally:
            _pr_lock_state.depth = depth
        return
    path = pr_lock_file(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        try:
            compat.try_lock(fh)
        except BlockingIOError:
            raise tasks.FlowError(
                "another `aaagent pr`, `aaagent merge` or `aaagent branch-done` is already "
                "running for this project; wait for it to finish") from None
        _pr_lock_state.depth = 1
        try:
            yield
        finally:
            _pr_lock_state.depth = 0
            compat.unlock(fh)


def _load_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    compat.replace(tmp, path)


def _closed_files(project: Path) -> list[Path]:
    """The closed batches' history files, oldest first.

    Ordered by each record's `closed` timestamp (then its name), so the `-2` suffix of a
    same-second file sorts after the original.
    """
    directory = batches_dir(project)
    if not directory.is_dir():
        return []
    found = []
    for path in directory.glob("*.json"):
        record = _load_json(path)
        found.append((str((record or {}).get("closed") or ""), path.name, path))
    found.sort()
    return [path for _, _, path in found]


def open_batch(project: Path) -> dict | None:
    """The batch that is open now, or None."""
    return _load_json(batch_file(project))


def last_closed(project: Path) -> dict | None:
    """The newest closed batch, or None."""
    files = _closed_files(project)
    return _load_json(files[-1]) if files else None


def _history_path(project: Path, record: dict) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"{stamp}-{str(record.get('branch') or 'branch').replace('/', '_')}"
    path = batches_dir(project) / f"{name}.json"
    n = 2
    while path.exists():
        path = batches_dir(project) / f"{name}-{n}.json"
        n += 1
    return path


# -- names ---------------------------------------------------------------------

def _number(task: tasks.Task) -> str:
    return task.id.split("-", 1)[0]


def _slug(task: tasks.Task) -> str:
    return task.id.split("-", 1)[1] if "-" in task.id else task.id


def _valid_branch(name: str) -> bool:
    if not name:
        return False
    proc = subprocess.run(["git", "check-ref-format", "--branch", name],
                          capture_output=True, text=True)
    return proc.returncode == 0


def _fit(task: tasks.Task, slug: str) -> str:
    """`feat/<slug>`, or `feat/<number>` when the slug would not make a valid branch."""
    for candidate in (f"{DEFAULT_PREFIX}/{slug}", f"{DEFAULT_PREFIX}/{_number(task)}"):
        if _valid_branch(candidate):
            return candidate
    return f"{DEFAULT_PREFIX}/task"


def _derived(task: tasks.Task) -> str:
    """`<prefix>/<slug>`: a conventional prefix from the slug's first word, and the rest."""
    slug = _slug(task)
    head, _, rest = slug.partition("-")
    prefix = PREFIXES.get(head.lower())
    if prefix:
        slug = rest or _number(task)
    else:
        prefix = DEFAULT_PREFIX
    return f"{prefix}/{slug}"


def branch_name(task: tasks.Task) -> str:
    """The branch a task starts: its plan's `branch:`, else derived from its title slug."""
    wanted = str(tasks.frontmatter(task.plan).get("branch") or "").strip()
    if wanted:
        return wanted if _valid_branch(wanted) else _fit(task, _slug(task))
    derived = _derived(task)
    return derived if _valid_branch(derived) else _fit(task, _slug(task))


def _branch_exists(project: Path, name: str) -> bool:
    proc = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{name}"],
                          cwd=project, capture_output=True, text=True,
                          env=gitutil.git_env(project))
    return proc.returncode == 0


def unique_branch(project: Path, name: str) -> str:
    """`name`, or `name-2`, `name-3`, … when a local branch already has it."""
    if not _branch_exists(project, name):
        return name
    n = 2
    while _branch_exists(project, f"{name}-{n}"):
        n += 1
    return f"{name}-{n}"


def current_branch(project: Path) -> str | None:
    """The checked-out branch, or None when HEAD is detached."""
    out = gitutil.git(project, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    return out or None


# -- the batch lifecycle -------------------------------------------------------

def start_if_needed(project: Path, task: tasks.Task, cfg: Config) -> str | None:
    """Join or open the batch for this task's first dispatch; the line to print, or None."""
    if cfg.branch_mode == "none":
        return None
    with tasks.active_lock(project):
        batch = open_batch(project)
        if batch:
            branch = str(batch.get("branch") or "")
            ids = list(batch.get("tasks") or [])
            if task.id in ids:
                return None
            ids.append(task.id)
            batch["tasks"] = ids
            _save_json(batch_file(project), batch)
            wanted = str(tasks.frontmatter(task.plan).get("branch") or "").strip()
            if wanted and wanted != branch:
                return (f"{task.id} joins the open branch {branch} "
                        f"(its plan's branch: {wanted} is ignored)")
            return f"{task.id} works on {branch}"
        if cfg.branch_mode == "current":
            return None
        others = [task_id for task_id in tasks.active_tasks(project) if task_id != task.id]
        if others:  # a mode switched on mid-way: wait for a fresh batch
            return None
        head = gitutil.head(project)
        if head is None:
            raise tasks.FlowError(
                f"cannot create a branch for {task.id}: this repository has no commits yet. "
                f"Commit something first, or set [git] branch_mode = \"current\".")
        base = current_branch(project)
        if base is None:
            raise tasks.FlowError(
                f"cannot create a branch for {task.id}: HEAD is detached. Check out a branch "
                f"first (git switch <branch>), or set [git] branch_mode = \"current\".")
        name = unique_branch(project, branch_name(task))
        mode = cfg.branch_mode
        proc = subprocess.run(["git", "switch", "-c", name], cwd=project,
                              capture_output=True, text=True, env=gitutil.git_env(project))
        if proc.returncode != 0:
            detail = (proc.stderr.strip() or proc.stdout.strip()
                      or f"git switch exited {proc.returncode}")
            raise tasks.FlowError(f"could not create the branch {name}: {detail}")
        _save_json(batch_file(project), {
            "branch": name, "base": base, "start_head": head, "mode": mode,
            "started": tasks.now(), "tasks": [task.id],
        })
        task.log_event("created branch", branch=name, base=base, mode=mode)
        return f"created branch {name} from {base} (branch_mode = {mode})"


def _commits_since(project: Path, start: str) -> list[str]:
    """`<hash> <subject>` for every commit since the branch started; `[]` on a git error."""
    if not start:
        return []
    out = gitutil.git(project, "log", "--format=%h %s", f"{start}..HEAD", check=False)
    return [line.strip() for line in out.splitlines() if line.strip()]


def _close_record(project: Path, batch: dict, commits: list[str]) -> tuple[Path, dict]:
    """Remove batch.json and write the history file. Call under the active-task lock."""
    record = {**batch, "closed": tasks.now(), "commits": commits,
              "pr_url": None, "pr_error": None}
    path = _history_path(project, record)
    batch_file(project).unlink(missing_ok=True)
    _save_json(path, record)
    return path, record


# -- the integration check -----------------------------------------------------

def integration_command(cfg: Config) -> str:
    """`[integration] command`, stripped; "" = no check."""
    section = cfg.data.get("integration")
    if not isinstance(section, dict):
        return ""
    return str(section.get("command") or "").strip()


def _integration_timeout_minutes(cfg: Config) -> float:
    """`[integration] timeout_minutes` (int or float); the default when missing or invalid."""
    section = cfg.data.get("integration")
    value = section.get("timeout_minutes") if isinstance(section, dict) else None
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        return float(INTEGRATION_TIMEOUT_MINUTES)
    return minutes if minutes > 0 else float(INTEGRATION_TIMEOUT_MINUTES)


def _tail(output: str | bytes | None) -> list[str]:
    """The last INTEGRATION_TAIL lines of a command's output."""
    if not output:
        return []
    text = output.decode(errors="replace") if isinstance(output, bytes) else str(output)
    return [line.rstrip() for line in text.splitlines()][-INTEGRATION_TAIL:]


def _kill_group(pid: int, sig: int) -> None:
    """Signal an integration command's process group; a group that is already gone is fine."""
    compat.kill_tree(pid, force=sig != signal.SIGTERM)


def run_command(cwd: Path, cmd: str, timeout_minutes: float) -> dict:
    """Run a shell command in `cwd`; the result to record.

    The command runs without a terminal, in its own process group, and times out. On a timeout
    the whole group is killed, so a test runner it started (or `cmd1 && cmd2`, or background
    jobs) does not keep running as an orphan. A failing command or an OSError is a result,
    never an exception.
    """
    result = {"head": gitutil.head(cwd), "command": cmd, "ok": False, "code": None,
              "timed_out": False, "tail": [], "at": tasks.now()}
    try:
        proc = subprocess.Popen(cmd, shell=True, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, **compat.detached_kwargs())
    except OSError as exc:
        result["tail"] = [str(exc)]
        return result
    try:
        output, _ = proc.communicate(timeout=timeout_minutes * 60)
    except subprocess.TimeoutExpired as exc:
        result["timed_out"] = True
        _kill_group(proc.pid, signal.SIGTERM)
        try:
            output, _ = proc.communicate(timeout=INTEGRATION_KILL_GRACE)
        except subprocess.TimeoutExpired:
            _kill_group(proc.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            output, _ = proc.communicate()
        result["tail"] = _tail(output or exc.stdout)
        return result
    result["code"] = proc.returncode
    result["ok"] = proc.returncode == 0
    result["tail"] = _tail(output)
    return result


def run_integration(project: Path, cfg: Config) -> dict:
    """Run `[integration] command` in the project; the result to record on the batch."""
    return run_command(project, integration_command(cfg), _integration_timeout_minutes(cfg))


def _record_integration(project: Path, result: dict) -> None:
    """Store the result on the open batch, if it is still open. Call outside the lock."""
    with tasks.active_lock(project):
        batch = open_batch(project)
        if not batch:
            return
        batch["integration"] = result
        _save_json(batch_file(project), batch)


def _integration_reason(cfg: Config, result: dict) -> str:
    """`(exit N)` or `(timed out after N min)` for the lines and the FlowError."""
    if result.get("timed_out"):
        return f"(timed out after {_integration_timeout_minutes(cfg):g} min)"
    return f"(exit {result.get('code')})"


def integration_lines(cfg: Config, result: dict) -> list[str]:
    """The lines describing an integration result."""
    cmd = integration_command(cfg)
    if result.get("ok"):
        return [f"Integration check passed: `{cmd}`"]
    lines = [f"Integration check FAILED: `{cmd}` {_integration_reason(cfg, result)}",
             "Last lines of its output:"]
    lines.extend(f"  {line}" for line in result.get("tail") or [])
    return lines


def _integration_gate(project: Path, cfg: Config) -> None:
    """Refuse to finish while the check fails for the current commit; FlowError otherwise.

    A result recorded for the current HEAD and command is reused; anything else runs the
    check now, outside the lock, and records it. The batch stays open on failure.
    """
    cmd = integration_command(cfg)
    if not cmd:
        return
    with tasks.active_lock(project):
        batch = open_batch(project)
        if not batch or tasks.active_tasks(project):
            return  # finish reports the real problem instead
        commits = _commits_since(project, str(batch.get("start_head") or ""))
        stored = batch.get("integration")
        head = gitutil.head(project)
    if not commits:
        return
    if (isinstance(stored, dict) and stored.get("head") == head
            and str(stored.get("command", cmd)) == cmd):
        result = stored
    else:
        result = run_integration(project, cfg)
        _record_integration(project, result)
    if not result.get("ok"):
        raise tasks.FlowError(
            f"the integration check failed at the current commit: `{cmd}` "
            f"{_integration_reason(cfg, result)}. Fix it with another task first, or set "
            f"[integration] command = \"\" to skip the check.")


def on_idle(project: Path, cfg: Config) -> list[str]:
    """Called after a commit or an abandon; the lines to print.

    While the branch has commits it stays open, so the planner can ask the user before anything
    is pushed: the lines say which command finishes it. With no commits at all (for example the
    only task was abandoned) it closes itself, switches back to the base branch and deletes the
    empty branch. Everything that touches the checkout runs after the lock is released.
    """
    if cfg.branch_mode == "none":
        return []
    with tasks.active_lock(project):
        batch = open_batch(project)
        if not batch:
            return []
        if tasks.active_tasks(project):
            return []
        branch = str(batch.get("branch") or "")
        base = str(batch.get("base") or "main")
        commits = _commits_since(project, str(batch.get("start_head") or ""))
        mode = cfg.branch_mode
        path = record = None
        if not commits:
            path, record = _close_record(project, batch, commits)
    if commits:
        lines = [f"All tasks on branch {branch} are done "
                 f"({len(commits)} commit(s) since {base})."]
        result = None
        if integration_command(cfg):
            result = run_integration(project, cfg)
            _record_integration(project, result)
            lines += integration_lines(cfg, result)
        if result is not None and not result.get("ok"):
            lines.append(
                "Do not open a pull request or finish the branch yet. Plan a fix task for "
                "this failure (it joins this branch, and the check runs again after it is "
                "committed). If the failure looks unrelated to the work on this branch, tell "
                "the user and ask how to proceed.")
        elif mode == "pr":
            lines.append(
                f"Ask the user whether to open a pull request into {base} now. Yes → run "
                f"`aaagent pr` (it pushes, opens the pull request and switches back to {base}). "
                f"No → keep the branch: tasks dispatched later join it, so ask again when they "
                f"are done.")
        elif mode == "pr-auto":
            lines.append(
                f"branch_mode is pr-auto: do not ask the user. If every task you planned for "
                f"the user's current request is now committed, run `aaagent pr` yourself (it "
                f"pushes, opens the pull request into {base} and switches back to {base}). If "
                f"tasks of this request are still to be dispatched, dispatch them first: they "
                f"join this branch, and you run `aaagent pr` after the last one.")
        else:
            lines.append(
                f"Ask the user whether to finish the branch now. Yes → run `aaagent branch-done` "
                f"(it switches back to {base}; nothing is pushed). No → keep the branch: tasks "
                f"dispatched later join it, so ask again when they are done.")
        return lines
    # No commits: the branch is empty, so close it, go back to the base and drop the branch.
    lines = _switch_back(project, record)
    if current_branch(project) != branch:
        detail = _delete_branch(project, branch)
        if detail:
            lines.append(f"could not delete the empty branch {branch}: {detail}")
        elif record.get("switched_back"):
            lines = [f"branch {branch} had no commits; switched back to {base} and deleted it"]
        else:
            lines.append(f"deleted the empty branch {branch}")
    _save_json(path, record)
    return lines


def finish(project: Path, cfg: Config, push: bool) -> list[str]:
    """End the open branch (`aaagent pr` with push, `aaagent branch-done` without it)."""
    if cfg.branch_mode == "none":
        raise tasks.FlowError("this project runs without git (branch_mode = none): there is no "
                              "branch or pull request")
    with pr_lock(project):
        _integration_gate(project, cfg)
        with tasks.active_lock(project):
            batch = open_batch(project)
            if not batch:
                raise tasks.FlowError("no open branch to finish")
            branch = str(batch.get("branch") or "")
            active = tasks.active_tasks(project)
            if active:
                raise tasks.FlowError(
                    f"tasks are still active on {branch}: {', '.join(active)}; wait for them to "
                    f"be committed or abandon them first")
            commits = _commits_since(project, str(batch.get("start_head") or ""))
            path, record = _close_record(project, batch, commits)
        if push and commits:
            lines = open_pr(project, record)  # outside the lock: it may talk to the network
        elif push:
            lines = [f"branch {branch} has no commits; no pull request opened"]
        else:
            lines = [f"branch {branch} finished ({len(commits)} commit(s)); not pushed"]
        lines += _switch_back(project, record)
        _save_json(path, record)
        return lines


def _tracked_changes(project: Path) -> list[str]:
    """Changed tracked paths, excluding the agent folder.

    Untracked files do not stop `git switch`: it carries them over to the other branch.
    """
    return gitutil.changed_tracked_paths(project)


def _switch_back(project: Path, record: dict) -> list[str]:
    """Leave the branch for its base when the tree allows it; the lines to print. Never raises."""
    branch = str(record.get("branch") or "")
    base = str(record.get("base") or "main")
    record["switched_back"] = False
    current = current_branch(project)
    if current != branch:
        return [f"the checkout is on {current or 'a detached HEAD'}, not {branch}; "
                f"left as it is"]
    dirty = _tracked_changes(project)
    if dirty:
        return [f"stayed on {branch}: uncommitted changes in {', '.join(dirty)}; "
                f"run `git switch {base}` yourself"]
    proc = subprocess.run(["git", "switch", base], cwd=project, capture_output=True, text=True,
                          env=gitutil.git_env(project))
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip()
                  or f"git switch exited {proc.returncode}")
        return [f"could not switch back to {base}: {detail}"]
    record["switched_back"] = True
    return [f"switched back to {base}"]


def _delete_branch(project: Path, branch: str) -> str:
    """`git branch -d` the empty branch; "" on success, else git's error."""
    proc = subprocess.run(["git", "branch", "-d", branch], cwd=project,
                          capture_output=True, text=True, env=gitutil.git_env(project))
    if proc.returncode == 0:
        return ""
    return (proc.stderr.strip() or proc.stdout.strip() or f"git branch exited {proc.returncode}")


# -- pull requests -------------------------------------------------------------

def _commit_parts(commit: str) -> tuple[str, str]:
    """`<hash> <subject>` split into (hash, subject)."""
    sha, _, subject = commit.partition(" ")
    return sha, subject.strip()


def pr_title(record: dict) -> str:
    """The one commit's subject, else `<prefix>: <branch name without the prefix>`."""
    commits = list(record.get("commits") or [])
    if len(commits) == 1:
        return _commit_parts(commits[0])[1] or str(record.get("branch") or "")
    branch = str(record.get("branch") or "")
    prefix, sep, rest = branch.partition("/")
    if not sep:
        prefix, rest = DEFAULT_PREFIX, branch
    return f"{prefix}: {rest.replace('-', ' ') or branch}"


def pr_body(record: dict) -> str:
    lines = ["## Commits", ""]
    for commit in record.get("commits") or []:
        sha, subject = _commit_parts(str(commit))
        lines.append(f"- {subject} ({sha})")
    lines += ["", "## Tasks", ""]
    for task_id in record.get("tasks") or []:
        lines.append(f"- {task_id}")
    lines += ["", "Opened by aaagent."]
    return "\n".join(lines)


def _pr_env() -> dict:
    """The environment for the push and gh: never ask for a passphrase or a confirmation."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}


def open_pr(project: Path, record: dict) -> list[str]:
    """Push the record's branch and open its pull request; the lines to print. Never raises.

    `record` is updated with `pr_url` and `pr_error`; the caller saves it. Both commands run
    without a terminal and time out, so a credential prompt or a hung gh cannot block forever.
    """
    branch = str(record.get("branch") or "")
    base = str(record.get("base") or "main")
    record["pr_url"] = None
    record["pr_error"] = None

    def push_failed(detail: str) -> list[str]:
        return [
            f"could not push {branch} to origin: {detail}",
            f"the branch is closed but not pushed: its commits stay on {branch}, and new "
            f"tasks start from {base} without them until it is pushed",
            "run `aaagent pr` to retry",
        ]

    try:
        push_env = {**_pr_env(), **gitutil.git_env(project),
                    "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
        push = subprocess.run(["git", "push", "-u", "origin", branch], cwd=project,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=PUSH_TIMEOUT_SECONDS, env=push_env)
    except subprocess.TimeoutExpired:
        record["pr_error"] = f"git push timed out after {PUSH_TIMEOUT_SECONDS} s"
        return push_failed(record["pr_error"])
    except OSError as exc:
        record["pr_error"] = str(exc)
        return push_failed(str(exc))
    if push.returncode != 0:
        detail = (push.stderr or push.stdout).strip().splitlines()
        record["pr_error"] = detail[-1] if detail else f"git push exited {push.returncode}"
        return push_failed(record["pr_error"])
    # The branch is on origin; anything below only opens the pull request.
    gh = os.environ.get("AAAGENT_GH") or shutil.which("gh")
    if not gh:
        record["pr_error"] = "the GitHub CLI (gh) was not found"
        return [f"branch {branch} pushed, but the GitHub CLI (gh) was not found",
                "install it (https://cli.github.com), then run `aaagent pr` to retry"]
    command = [gh, "pr", "create", "--base", base, "--head", branch,
               "--title", pr_title(record), "--body", pr_body(record)]
    try:
        proc = subprocess.run(command, cwd=project, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=GH_TIMEOUT_SECONDS,
                              env=_pr_env())
    except subprocess.TimeoutExpired:
        record["pr_error"] = f"gh timed out after {GH_TIMEOUT_SECONDS} s"
        return [f"branch {branch} pushed, but {record['pr_error']}",
                "run `aaagent pr` to retry"]
    except OSError as exc:
        record["pr_error"] = str(exc)
        return [f"branch {branch} pushed, but gh could not run: {exc}",
                "run `aaagent pr` to retry"]
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        record["pr_error"] = detail or f"gh exited {proc.returncode}"
        return [f"branch {branch} pushed, but opening the pull request failed: "
                f"{record['pr_error']}", "run `aaagent pr` to retry"]
    url = ""
    for line in reversed(proc.stdout.splitlines()):
        if line.strip():
            url = line.strip()
            break
    if not url:
        record["pr_error"] = "gh printed no pull request URL"
        return [f"branch {branch} pushed, but gh printed no pull request URL",
                "run `aaagent pr` to retry"]
    record["pr_url"] = url
    return [f"pull request: {url}"]


def request_new_chat(project: Path, record: dict, lines: list[str]) -> Path:
    """Write the marker that restarts the chat; its path.

    `record` is the closed batch and `lines` what `finish` returned, so the new chat's first
    message can stand on its own: its planner has not seen the old chat.
    """
    branch = str(record.get("branch") or "")
    base = str(record.get("base") or "main")
    pr_url = record.get("pr_url")
    pr_error = record.get("pr_error")
    commits = list(record.get("commits") or [])
    switched = next((line for line in lines if line.startswith(
        ("switched back to ", "stayed on ", "could not switch back to ",
         "the checkout is on "))), "")
    prompt = ["aaagent started this chat automatically: the previous chat's request is "
              "finished (branch_mode = pr-auto)."]
    if pr_url:
        prompt.append(f"Branch {branch} was pushed and pull request {pr_url} was opened into "
                      f"{base}.")
        prompt.append("Commits:")
        for commit in commits:
            sha, subject = _commit_parts(str(commit))
            prompt.append(f"- {subject} ({sha})")
    else:
        error = pr_error or "the branch had no commits"
        prompt.append(f"Branch {branch} ({len(commits)} commit(s)) was finished, but the pull "
                      f"request could not be opened: {error}.")
    if switched:
        prompt.append(switched)
    if pr_url:
        prompt.append("Tell me this in two or three short lines, then wait for my next request.")
    else:
        prompt.append("Tell me this in two or three short lines and offer to retry with "
                      "`aaagent pr`, then wait for my next request.")
    path = new_chat_pending_file(project)
    _save_json(path, {"reason": "pull-request", "branch": branch, "base": base,
                      "pr_url": pr_url, "pr_error": pr_error,
                      "prompt": "\n".join(prompt), "at": tasks.now()})
    return path


def retry_pr(project: Path, cfg: Config) -> list[str]:
    """`aaagent pr`: finish the open branch, else open the newest closed batch's pull request."""
    if cfg.branch_mode == "none":
        raise tasks.FlowError("this project runs without git (branch_mode = none): there is no "
                              "branch or pull request")
    with pr_lock(project):
        if open_batch(project) is not None:
            lines = finish(project, cfg, push=True)
            if cfg.branch_mode == "pr-auto":
                request_new_chat(project, last_closed(project) or {}, lines)
                try:
                    from . import chat_idle
                    chat_idle.start_watcher(project)
                except Exception:  # noqa: BLE001 - a watcher problem must never break `aaagent pr`
                    pass
                lines += [
                    "This chat is replaced by a new one after your reply (in aaagent's tmux "
                    "layout and in VSCode); the new chat opens with a summary of this pull "
                    "request.",
                    "Give the user a short final report now: the pull request link and what it "
                    "contains.",
                ]
            return lines
        with tasks.active_lock(project):
            files = _closed_files(project)
            if not files:
                return ["no finished branch to open a pull request for"]
            path = files[-1]
            record = _load_json(path)
            if record is None:
                return ["no finished branch to open a pull request for"]
            if record.get("pr_url"):
                return [f"pull request: {record['pr_url']}"]
        lines = open_pr(project, record)  # outside the lock: it may talk to the network
        _save_json(path, record)
        return lines


# -- merging -------------------------------------------------------------------

def _git_net(project: Path, *args: str) -> tuple[bool, str]:
    """Run a git command with the push environment and a timeout; (ok, output or error)."""
    env = {**_pr_env(), **gitutil.git_env(project),
           "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    try:
        proc = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=PUSH_TIMEOUT_SECONDS, env=env)
    except subprocess.TimeoutExpired:
        return False, f"git {' '.join(args)} timed out after {PUSH_TIMEOUT_SECONDS} s"
    except OSError as exc:
        return False, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip()
                  or f"git {' '.join(args)} exited {proc.returncode}")
        return False, detail
    return True, proc.stdout


def _gh_call(gh: str, project: Path, args: list[str]) -> tuple[bool, str, str]:
    """Run gh without a terminal; (ok, stdout, error message). stderr never mixes into stdout."""
    try:
        proc = subprocess.run([gh, *args], cwd=project, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=GH_TIMEOUT_SECONDS,
                              env=_pr_env())
    except subprocess.TimeoutExpired:
        return False, "", f"gh timed out after {GH_TIMEOUT_SECONDS} s"
    except OSError as exc:
        return False, "", str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip()
                  or f"gh exited {proc.returncode}")
        return False, proc.stdout, detail
    return True, proc.stdout, ""


def _pr_view(gh: str, project: Path, pr_url: str) -> dict:
    """The pull request's fields from `gh pr view`; FlowError on any failure."""
    ok, out, detail = _gh_call(
        gh, project,
        ["pr", "view", pr_url, "--json",
         "state,isDraft,headRefOid,headRefName,baseRefName,statusCheckRollup"])
    if not ok:
        raise tasks.FlowError(f"could not read pull request {pr_url}: {detail}")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        message = out.strip() or "gh printed nothing"
        raise tasks.FlowError(
            f"could not read pull request {pr_url}: gh printed invalid JSON: {message}") from None
    if not isinstance(data, dict):
        raise tasks.FlowError(f"could not read pull request {pr_url}: gh printed invalid JSON")
    return data


def _check_problems(checks) -> tuple[list[str], list[str]]:
    """(failed, running) check names from a pull request's statusCheckRollup."""
    failed: list[str] = []
    running: list[str] = []
    if not isinstance(checks, list):
        return failed, running
    for check in checks:
        if not isinstance(check, dict):
            continue
        if "name" in check or check.get("__typename") == "CheckRun":
            name = str(check.get("name") or "check")
            status = str(check.get("status") or "").upper()
            conclusion = str(check.get("conclusion") or "").upper()
            if status != "COMPLETED":
                running.append(name)
            elif conclusion not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                failed.append(name)
        else:
            name = str(check.get("context") or "check")
            state = str(check.get("state") or "").upper()
            if state == "SUCCESS":
                continue
            if state in ("PENDING", "EXPECTED"):
                running.append(name)
            else:
                failed.append(name)
    return failed, running


def _local_tip(project: Path, branch: str) -> str | None:
    """The local branch's commit, or None when the branch does not exist."""
    ok, out = _git_net(project, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    return out.strip() if ok else None


def merge_pr(project: Path, cfg: Config, method: str = "merge",
             force: bool = False) -> tuple[list[str], bool]:
    """`aaagent merge`: merge the last pull request, sync the base and delete the branch.

    Returns (lines, ok); ok is False when the merge is only queued or a cleanup step left
    something behind. Never forces a merge of local commits that are not in the pull request,
    never overwrites a diverged base branch, and never deletes a branch whose tip is not the
    pull request's head.
    """
    if cfg.branch_mode == "none":
        raise tasks.FlowError("this project runs without git (branch_mode = none): there is no "
                              "branch or pull request")
    if method not in ("merge", "squash", "rebase"):
        raise tasks.FlowError(f"unknown merge method '{method}'")
    with pr_lock(project):
        if open_batch(project) is not None:
            raise tasks.FlowError("a branch is still open: run `aaagent pr` first")
        active = tasks.active_tasks(project)
        if active:
            raise tasks.FlowError(
                f"tasks are still active: {', '.join(active)}; wait for them to be committed or "
                f"abandon them first")
        with tasks.active_lock(project):
            files = _closed_files(project)
            path = files[-1] if files else None
            record = _load_json(path) if path else None
        if path is None or record is None:
            raise tasks.FlowError("no finished branch to merge a pull request for")
        pr_url = str(record.get("pr_url") or "")
        if not pr_url:
            raise tasks.FlowError("the last branch has no pull request: run `aaagent pr` first")
        gh = os.environ.get("AAAGENT_GH") or shutil.which("gh")
        if not gh:
            raise tasks.FlowError("the GitHub CLI (gh) was not found")
        data = _pr_view(gh, project, pr_url)
        state = str(data.get("state") or "").upper()
        branch = str(data.get("headRefName") or record.get("branch") or "")
        base = str(data.get("baseRefName") or record.get("base") or "main")
        head = str(data.get("headRefOid") or "")
        if state == "CLOSED":
            raise tasks.FlowError(
                f"pull request {pr_url} is closed without being merged; nothing was deleted")
        if state == "OPEN":
            if data.get("isDraft"):
                raise tasks.FlowError(
                    f"pull request {pr_url} is a draft; mark it ready for review first")
            if not head:
                raise tasks.FlowError(f"gh did not report the head commit of {pr_url}")
            local = _local_tip(project, branch)
            if local is not None and local != head:
                raise tasks.FlowError(
                    f"local branch {branch} is at {local[:7]}, not at the pull request's "
                    f"{head[:7]}: its commits are not in the pull request")
            failed, running = _check_problems(data.get("statusCheckRollup"))
            if not force and (failed or running):
                problems = []
                if failed:
                    problems.append(f"failed: {', '.join(failed)}")
                if running:
                    problems.append(f"still running: {', '.join(running)}")
                raise tasks.FlowError(
                    f"the checks for {pr_url} are not green ({'; '.join(problems)}); ask the "
                    f"user, then run `aaagent merge --force` to merge anyway")
            merged_ok, _out, detail = _gh_call(
                gh, project,
                ["pr", "merge", pr_url, f"--{method}", "--match-head-commit", head])
            if not merged_ok:
                raise tasks.FlowError(f"could not merge {pr_url}: {detail}")
            data = _pr_view(gh, project, pr_url)
            state = str(data.get("state") or "").upper()
            if state != "MERGED":
                return ([f"the merge of {pr_url} into {base} is queued or pending; run "
                         f"`aaagent merge` again later"], False)
        elif state != "MERGED":
            raise tasks.FlowError(
                f"unexpected pull request state {state or 'unknown'} for {pr_url}")
        record["merged"] = True
        _save_json(path, record)
        lines = [f"merged {pr_url} into {base}"]
        ok = True
        fetched, detail = _git_net(project, "fetch", "origin", base)
        if not fetched:
            lines.append(f"could not fetch origin/{base}: {detail}; "
                         f"kept {branch} (local and origin)")
            return lines, False
        if branch != base and current_branch(project) == branch:
            switch_record = {"branch": branch, "base": base}
            lines += _switch_back(project, switch_record)
            if current_branch(project) == branch:
                lines.append(f"kept {branch} (local and origin): the checkout is still on "
                             f"{branch}")
                return lines, False
        if current_branch(project) == base:
            synced, detail = _git_net(project, "merge", "--ff-only",
                                      f"refs/remotes/origin/{base}")
        else:
            synced, detail = _git_net(project, "fetch", "origin", f"{base}:{base}")
        if synced:
            lines.append(f"{base} is up to date with origin/{base}")
        else:
            lines.append(f"could not update {base} to origin/{base}: {detail}")
            ok = False
        if branch == base:
            return lines, ok
        local = _local_tip(project, branch)
        if local is None:
            pass
        elif local == head:
            deleted, detail = _git_net(project, "branch", "-D", branch)
            if deleted:
                lines.append(f"deleted {branch} (local)")
            else:
                lines.append(f"could not delete local branch {branch}: {detail}")
                ok = False
        else:
            lines.append(f"kept {branch} (local): its tip {local[:7]} is not at the pull "
                         f"request's {head[:7]}")
            ok = False
        listed, out = _git_net(project, "ls-remote", "--heads", "origin",
                               f"refs/heads/{branch}")
        if not listed:
            lines.append(f"could not check origin for branch {branch}: {out}")
            ok = False
            return lines, ok
        remote_sha = ""
        for line_text in out.splitlines():
            parts = line_text.split()
            if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
                remote_sha = parts[0]
                break
        if not remote_sha:
            _git_net(project, "update-ref", "-d", f"refs/remotes/origin/{branch}")
        elif remote_sha == head:
            pushed, detail = _git_net(
                project, "push",
                f"--force-with-lease=refs/heads/{branch}:{head}", "origin",
                f":refs/heads/{branch}")
            if pushed:
                lines.append(f"deleted {branch} (origin)")
                _git_net(project, "update-ref", "-d", f"refs/remotes/origin/{branch}")
            else:
                lines.append(f"could not delete {branch} on origin: {detail}")
                ok = False
        else:
            lines.append(f"kept {branch} on origin: its tip {remote_sha[:7]} is not at the "
                         f"pull request's {head[:7]}")
            ok = False
        return lines, ok


# -- status --------------------------------------------------------------------

def git_status(project: Path, cfg: Config) -> dict:
    """The `git` entry of `aaagent status --json`."""
    if cfg.branch_mode == "none":
        return {"mode": "none", "branch": None, "batch": None, "last_pr": None}
    batch = open_batch(project)
    closed = last_closed(project)
    return {
        "mode": cfg.branch_mode,
        "branch": current_branch(project),
        "batch": {"branch": batch.get("branch"), "base": batch.get("base"),
                  "tasks": list(batch.get("tasks") or []),
                  "commits": len(_commits_since(project, str(batch.get("start_head") or ""))),
                  "idle": not tasks.active_tasks(project)} if batch else None,
        "last_pr": {"branch": closed.get("branch"), "url": closed.get("pr_url"),
                    "error": closed.get("pr_error")} if closed else None,
    }


# -- the mode ------------------------------------------------------------------

def change_mode(project: Path, value: str) -> list[str]:
    """Switch `[git] branch_mode`; the lines to print. FlowError when that is not allowed.

    Switching to or from No Git while tasks are active is refused: their `base_commit`
    belongs to the other repository.
    """
    value = str(value).strip().lower()
    if value not in BRANCH_MODES:
        raise tasks.FlowError(f"unknown branch mode '{value}' "
                              f"(choices: {', '.join(BRANCH_MODES)})")
    old = Config.load(project).branch_mode
    if old == value:
        return [f"branch mode: {value}"]
    if "none" in (old, value):
        active = tasks.active_tasks(project)
        if active:
            raise tasks.FlowError(
                f"finish or abandon the active tasks first: {', '.join(active)}")
    if value == "none" and open_batch(project) is not None:
        raise tasks.FlowError("finish the open branch first: `aaagent pr` or "
                              "`aaagent branch-done`")
    if old == "none" and gitutil.find_root(project) is None:
        raise tasks.FlowError("this folder is not a git repository; run `git init` first")
    try:
        set_toml_value(project_config_path(project), "git", "branch_mode", value)
    except ValueError as exc:
        raise tasks.FlowError(str(exc)) from exc
    lines = [f"branch mode: {value}"]
    batch = open_batch(project)
    if batch:
        lines.append(f"note: the open branch {batch.get('branch')} keeps going; the new mode "
                     "applies to its end (pr or not) and to the next batch")
    if value == "none":
        gitutil.ensure_shadow(project)
        lines.append("no git: aaagent keeps its own history in .aaagent/shadow.git; restart "
                     "the chat so its git commands use it")
    elif old == "none":
        lines.append("restart the chat so its git commands use the project's repository")
    return lines
