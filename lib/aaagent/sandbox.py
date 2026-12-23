"""Building blocks for the opt-in OS sandbox (worker and reviewer jobs).

With `[workers] sandbox = "on"`, `worker.run_job` wraps every worker and reviewer job
except the commit job in one of two sandboxes. Opencode jobs run under bubblewrap (`bwrap`):
`/` is bound read-only, the work tree, git metadata, opencode's own data and
`[workers] sandbox_writable` are bound read-write, and secrets (`.env` files by default)
plus the task's plan/review files are masked read-only or with `/dev/null`. Claude Code
jobs get the equivalent `sandbox` settings dict from `claude_sandbox`.

bubblewrap is Linux-only; on macOS only Claude jobs can be sandboxed (Claude Code's own
sandbox).

The functions here are pure: they build a command line or a dict and call neither the
worker nor the dispatch layer, so importing this module creates no import cycle.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import compat, gitutil

# Where opencode keeps the data it must be able to write while it runs.
OPENCODE_DATA = ("~/.local/share/opencode", "~/.local/state/opencode", "~/.cache/opencode")


def is_macos() -> bool:
    """Whether this process runs on macOS."""
    return sys.platform == "darwin"


def bwrap_install_hint() -> str:
    """How to get bubblewrap on this platform (or what to do instead on macOS/Windows)."""
    if compat.is_windows():
        return ("bubblewrap is Linux-only; no OS sandbox is available on native Windows "
                "for opencode or Claude jobs, so run `aaagent sandbox off` or use WSL2")
    if is_macos():
        return ("bubblewrap is Linux-only; on macOS use Claude workers "
                "(Claude Code's own sandbox) or turn the sandbox off: aaagent sandbox off")
    return "sudo apt-get install bubblewrap"


def socat_install_hint() -> str:
    """How to get socat on this platform (not needed on macOS or Windows)."""
    if compat.is_windows():
        return ("not needed on Windows: no OS sandbox is available on native Windows "
                "for opencode or Claude jobs; run `aaagent sandbox off` or use WSL2")
    if is_macos():
        return "not needed on macOS: Claude Code uses its own sandbox"
    return "sudo apt-get install socat"


def tmux_install_hint() -> str:
    """How to get tmux on this platform."""
    if compat.is_windows():
        return "tmux is not available on Windows: use VSCode, or `aaagent ui` in a second terminal"
    if is_macos():
        return "brew install tmux"
    return "sudo apt-get install tmux"


def git_common_dir(workdir: Path) -> Path | None:
    """The repository's common `.git` directory (absolute, resolved), or None.

    A linked worktree keeps its own `.git` file but git writes into the main
    repository's `.git`; that directory must stay writable or index refreshes fail.
    """
    try:
        env = gitutil.git_env(workdir)  # No Git mode runs `git init` here and may raise
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"], cwd=workdir,
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
            env=env)
    except Exception:
        # Any failure (not a repository, bad config, No Git shadow error, timeout) just
        # means "no extra common dir": building a sandbox must never fail a job.
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    if not out:
        return None
    path = Path(out)
    if not path.is_absolute():  # relative to the working directory
        path = workdir / path
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def _resolved(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def hidden_files(project: Path, workdir: Path, patterns: list[str]) -> list[Path]:
    """Existing top-level files (`folder.glob(pattern)`) that must be masked.

    `.env.example` is a template, not a secret, so it is skipped. Symlinks are
    masked at their resolved target; targets seen twice are returned once.
    """
    found: list[Path] = []
    seen: set[Path] = set()
    for folder in (project, workdir):
        for pattern in patterns:
            for path in folder.glob(pattern):
                if path.name == ".env.example":
                    continue
                target = _resolved(path)
                if target is None or not target.is_file() or target in seen:
                    continue
                seen.add(target)
                found.append(target)
    return found


def protected_files(project: Path, workdir: Path, task_id: str,
                    phase: str) -> list[Path]:
    """The task and agent files a job of `phase` must not change.

    Implement/fix jobs must not rewrite the plan, earlier reviews, the project config
    or the lessons; review jobs must not rewrite the plan or an earlier report. Both
    the project and the workdir are checked (a worktree has its own copies) and only
    existing files are returned, resolved and deduplicated.
    """
    roots: list[Path] = []
    for root in (project, workdir):
        resolved = _resolved(root)
        if resolved is not None and resolved not in roots:
            roots.append(resolved)
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        task_dir = root / ".aaagent" / "tasks" / task_id
        if phase in ("implement", "fix"):
            candidates = [task_dir / "plan.md", *task_dir.glob("review-*.md"),
                          root / ".aaagent" / "config.toml",
                          root / ".aaagent" / "lessons.md"]
        elif phase == "review":
            candidates = [task_dir / "plan.md", *task_dir.glob("report-*.md")]
        else:
            continue
        for path in candidates:
            target = _resolved(path)
            if target is None or not target.is_file() or target in seen:
                continue
            seen.add(target)
            found.append(target)
    return found


def writable_dirs(workdir: Path, cfg) -> list[Path]:
    """The directories a sandboxed worker may write, in bind order.

    The work tree first, then the repository's common git dir (when it is outside the
    work tree), opencode's data directories, and finally `cfg.sandbox_writable`.
    `~` is expanded; nonexistent directories are skipped; each is resolved and listed
    once.
    """
    candidates: list[Path] = [workdir]
    common = git_common_dir(workdir)
    if common is not None:
        work = _resolved(workdir)
        if work is not None and common != work and work not in common.parents:
            candidates.append(common)
    for value in (*OPENCODE_DATA, *cfg.sandbox_writable):
        candidates.append(Path(os.path.expanduser(str(value))))
    found: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        target = _resolved(path)
        if target is None or not target.is_dir() or target in seen:
            continue
        seen.add(target)
        found.append(target)
    return found


def bwrap_argv(cmd: list[str], *, project: Path, workdir: Path, task_id: str,
               phase: str, cfg) -> list[str]:
    """Wrap `cmd` in a bubblewrap command line for one worker job.

    `/` and `/dev` are read-only, `/proc` and `/tmp` are fresh mounts, the writable
    directories are bound over themselves, and the protected and hidden files are
    re-bound read-only (or as `/dev/null`) after them, because later mounts win. The
    network is left shared: opencode must reach its model API.
    """
    if compat.is_windows():
        raise FileNotFoundError(
            "[workers] sandbox = on, but bwrap is not available on Windows "
            f"({bwrap_install_hint()})")
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise FileNotFoundError(
            "[workers] sandbox = on, but bwrap is not installed "
            f"({bwrap_install_hint()})")
    argv = [bwrap, "--die-with-parent",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp"]
    for directory in writable_dirs(workdir, cfg):
        argv += ["--bind", str(directory), str(directory)]
    for path in protected_files(project, workdir, task_id, phase):
        argv += ["--ro-bind", str(path), str(path)]
    for path in hidden_files(project, workdir, cfg.sandbox_hide):
        argv += ["--ro-bind", "/dev/null", str(path)]
    argv += ["--chdir", str(workdir), "--", *cmd]
    return argv


def claude_sandbox(project: Path, workdir: Path, cfg) -> dict:
    """The `sandbox` settings dict for a Claude Code worker job."""
    work = _resolved(workdir)
    return {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "filesystem": {
            "allowWrite": [str(p) for p in writable_dirs(workdir, cfg) if p != work],
            "denyRead": [str(p) for p in hidden_files(project, workdir, cfg.sandbox_hide)],
        },
        "network": {"allowedDomains": list(cfg.sandbox_allowed_domains)},
    }
