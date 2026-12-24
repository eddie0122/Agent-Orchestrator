"""Command line entry point for `aaagent`."""

from __future__ import annotations

import argparse
import codecs
import importlib.util
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import (__version__, attach, backends, branching, compat, dispatch, driver, gitutil, killer,
               models, sandbox, session, sessions, status, tasks, tui, worker, worktrees)
from .config import (BRANCH_MODES, MAX_REVIEW_ROUNDS, MIN_REVIEW_ROUNDS, ROOT, USER_CONFIG, Config,
                     ConfigError, migrate_legacy_workers, project_config_path, set_toml_value,
                     user_config_path)
from .tasks import FlowError

COMMANDS = {"start", "ui", "worker", "workers", "new", "dispatch", "wait", "status", "diff", "logs",
            "stop", "kill", "abandon", "attach", "fetch-local", "doctor", "version", "help", "model",
            "thinking", "sessions", "reviewer", "review-rounds", "sandbox", "branch-mode", "pr",
            "merge", "branch-done"}
# Options of `start` that also work without the word: `aaagent -c`.
START_FLAGS = {"-c", "--continue", "--resume", "--no-tmux", "--no-workers", "--model", "--session"}


def project_root() -> Path:
    env = os.environ.get("AAAGENT_PROJECT")
    if env:
        return Path(env)
    root = gitutil.find_project(Path.cwd())
    if root is None:
        raise FlowError("not inside a git repository or a No Git aaagent folder. Run `aaagent` "
                        "from your project folder.")
    return root


# -- commands ----------------------------------------------------------------

def cmd_start(args) -> int:
    prompt = " ".join(args.prompt) if args.prompt else None
    return session.launch(Path.cwd(), prompt, use_tmux=not (args.no_tmux or args.no_workers),
                          manage_workers=not args.no_workers, resume=args.resume,
                          model=args.model, session_ref=args.session)


def cmd_model(args) -> int:
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        worker_choices = models.worker_choices(cfg)
        worker_choices += [name for name in models.claude_choices() if name not in worker_choices]
        print(json.dumps({
            "planner": {"model": cfg.planner_model, "choices": models.choices(cfg, models.PLANNER)},
            "reviewer": {"model": cfg.reviewer_model, "thinking": cfg.reviewer_thinking,
                         "backend": None if cfg.reviewer_is_planner else cfg.reviewer_backend,
                         "choices": models.choices(cfg, models.REVIEWER)},
            "workers": {name: {"model": cfg.worker_model(name),
                               "backend": cfg.worker_backend(name)}
                        for name in cfg.worker_names()},
            "worker_choices": worker_choices,
        }, indent=1))
        return 0
    if args.list:
        if not args.target:
            raise FlowError("--list needs a target: use `aaagent model --list planner|worker`")
        for name in models.choices(cfg, models.resolve_target(cfg, args.target)):
            print(name)
        return 0
    if args.target:
        return _set_or_pick(args, project, cfg, models.resolve_target(cfg, args.target))
    rows = [(models.PLANNER, cfg.planner_model), (models.REVIEWER, cfg.reviewer_model)]
    rows += [(name, cfg.worker_model(name)) for name in cfg.worker_names()]
    width = max(len(name) for name, _ in rows)
    for name, model in rows:
        print(f"{name:<{width}}  {model}")
    if sys.stdin.isatty():
        answer = input(f"change which? (planner/reviewer/{'/'.join(cfg.worker_names())}, "
                       "enter = none): ")
        if answer.strip():
            target = models.resolve_target(cfg, answer.strip())
            return _set_or_pick(args, project, cfg, target)
    return 0


def _set_or_pick(args, project: Path, cfg, target: str) -> int:
    """With a model, set it; otherwise pick one from a list on a terminal."""
    if args.model:
        print("\n".join(models.set_model(project, args.project, target, args.model)))
        return 0
    if not sys.stdin.isatty():
        raise FlowError("no model given; use `aaagent model <target> <model>`")
    chosen = models.pick_interactive(cfg, target)
    if chosen is None:
        print("unchanged")
        return 0
    print("\n".join(models.set_model(project, args.project, target, chosen)))
    return 0


def cmd_thinking(args) -> int:
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        print(json.dumps({
            "planner": {"model": cfg.planner_model, "thinking": cfg.planner_thinking,
                        "choices": models.thinking_choices(cfg, models.PLANNER)},
            "reviewer": {"model": cfg.reviewer_model, "thinking": cfg.reviewer_thinking,
                         "backend": None if cfg.reviewer_is_planner else cfg.reviewer_backend,
                         "choices": models.thinking_choices(cfg, models.REVIEWER)},
            "workers": {name: {"model": cfg.worker_model(name),
                               "thinking": cfg.worker_thinking(name),
                               "backend": cfg.worker_backend(name),
                               "choices": models.thinking_choices(cfg, name)}
                        for name in cfg.worker_names()},
        }, indent=1))
        return 0
    if args.list:
        if not args.target:
            raise FlowError("--list needs a target: use `aaagent thinking --list planner|worker`")
        for level in models.thinking_choices(cfg, models.resolve_target(cfg, args.target)):
            print(level)
        return 0
    if args.target:
        return _set_or_pick_thinking(args, project, cfg, models.resolve_target(cfg, args.target))
    rows = [("target", "model", "thinking"),
            (models.PLANNER, cfg.planner_model, cfg.planner_thinking or "default"),
            (models.REVIEWER, cfg.reviewer_model,
             (cfg.reviewer_thinking or "default") if not cfg.reviewer_is_planner else "-")]
    rows += [(name, cfg.worker_model(name), cfg.worker_thinking(name) or "default")
             for name in cfg.worker_names()]
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    for row in rows:
        print(f"{row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  {row[2]}")
    if sys.stdin.isatty():
        answer = input(f"change which? (planner/reviewer/{'/'.join(cfg.worker_names())}, "
                       "enter = none): ")
        if answer.strip():
            target = models.resolve_target(cfg, answer.strip())
            return _set_or_pick_thinking(args, project, cfg, target)
    return 0


def _set_or_pick_thinking(args, project: Path, cfg, target: str) -> int:
    """With a level, set it; otherwise pick one from a list on a terminal."""
    if args.level:
        print("\n".join(models.set_thinking(project, args.project, target, args.level)))
        return 0
    if not sys.stdin.isatty():
        raise FlowError("no thinking level given; use `aaagent thinking <target> <level>`")
    chosen = models.pick_thinking_interactive(cfg, target)
    if chosen is None:
        print("unchanged")
        return 0
    print("\n".join(models.set_thinking(project, args.project, target, chosen)))
    return 0


def cmd_reviewer(args) -> int:
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        print(json.dumps({
            "reviewer": cfg.reviewer,
            "planner_reviews": cfg.reviewer_is_planner,
            "model": cfg.reviewer_model,
            "thinking": cfg.reviewer_thinking,
            "backend": None if cfg.reviewer_is_planner else cfg.reviewer_backend,
            "choices": models.choices(cfg, models.REVIEWER),
            "workers": {name: {"model": cfg.worker_model(name),
                               "backend": cfg.worker_backend(name)}
                        for name in cfg.worker_names()},
        }, indent=1))
        return 0
    if args.name:
        print("\n".join(models.set_reviewer(project, args.project, args.name)))
        if args.thinking:
            print("\n".join(models.set_thinking(project, args.project, models.REVIEWER,
                                                args.thinking)))
        return 0
    print(f"reviewer: {models.reviewer_label(cfg)}")
    raw = str(cfg.flow.get("reviewer") or "").strip()
    if raw and raw not in ("orchestrator", "planner", "chat") and raw not in cfg.worker_names():
        print(f'warning: flow.reviewer = "{raw}" is not a configured worker, so the chat reviews')
    if sys.stdin.isatty():
        answer = input(f"change to? (planner/{'/'.join(cfg.worker_names())}/<model>, "
                       "enter = none): ")
        if answer.strip():
            print("\n".join(models.set_reviewer(project, args.project, answer.strip())))
    return 0


def cmd_review_rounds(args) -> int:
    """`aaagent review-rounds [N]`: how many rounds a task gets before aaagent asks."""
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        print(json.dumps({
            "max_review_rounds": cfg.max_review_rounds,
            "min": MIN_REVIEW_ROUNDS,
            "max": MAX_REVIEW_ROUNDS,
            "choices": list(range(MIN_REVIEW_ROUNDS, 11)),
        }, indent=1))
        return 0
    if args.rounds is not None:
        print("\n".join(models.set_review_rounds(project, args.project, args.rounds)))
        return 0
    print(f"max review rounds: {cfg.max_review_rounds}")
    return 0


def cmd_sandbox(args) -> int:
    """`aaagent sandbox [on|off]`: whether worker jobs run in an OS sandbox."""
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        print(json.dumps({
            "mode": cfg.worker_sandbox,
            "bwrap": bool(shutil.which("bwrap")),
            "socat": bool(shutil.which("socat")),
        }, indent=1))
        return 0
    if args.mode is not None:
        print("\n".join(models.set_sandbox(project, args.project, args.mode)))
        return 0
    print(f"sandbox (workers and reviewer): {cfg.worker_sandbox}")
    if cfg.worker_sandbox == "on" and shutil.which("bwrap") is None:
        if sandbox.is_macos():
            print("  bwrap: not installed (" + sandbox.bwrap_install_hint() + ")")
        else:
            print("  bwrap: not installed (sudo apt-get install bubblewrap socat)")
    return 0


def cmd_branch_mode(args) -> int:
    """`aaagent branch-mode [current|branch|pr|pr-auto|none]`: where tasks commit."""
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        data = branching.git_status(project, cfg)
        data["choices"] = list(BRANCH_MODES)
        print(json.dumps(data, indent=1))
        return 0
    if args.mode:
        print("\n".join(branching.change_mode(project, args.mode)))
        return 0
    if cfg.branch_mode == "none":
        # The shadow repository's own branch (and any batch file) is not the user's git state.
        print("branch mode: none (no git; aaagent's own history in .aaagent/shadow.git)")
        return 0
    print(f"branch mode: {cfg.branch_mode}")
    branch = branching.current_branch(project)
    if branch:
        print(f"branch: {branch}")
    batch = branching.open_batch(project)
    if batch:
        print(f"open batch: {batch.get('branch')} from {batch.get('base')} "
              f"(tasks: {', '.join(batch.get('tasks') or []) or '-'})")
    return 0


def cmd_pr(args) -> int:
    """`aaagent pr`: push the open branch, open its pull request and switch back (or retry)."""
    project = project_root()
    cfg = Config.load(project)
    lines = branching.retry_pr(project, cfg)
    print("\n".join(lines))
    closed = branching.last_closed(project)
    return 0 if closed and closed.get("pr_url") else 1


def cmd_merge(args) -> int:
    """`aaagent merge`: merge the last pull request, sync the base and delete the branch."""
    project = project_root()
    cfg = Config.load(project)
    method = "squash" if args.squash else ("rebase" if args.rebase else "merge")
    lines, ok = branching.merge_pr(project, cfg, method=method, force=args.force)
    print("\n".join(lines))
    return 0 if ok else 1


def cmd_branch_done(args) -> int:
    """`aaagent branch-done`: finish the open branch without pushing and switch back."""
    project = project_root()
    cfg = Config.load(project)
    print("\n".join(branching.finish(project, cfg, push=False)))
    return 0


def cmd_workers(args) -> int:
    project = project_root()
    if args.action == "start":
        cfg = Config.load(project)
        names = [name for name in [args.name, *args.names] if name]
        known = [*cfg.worker_names(), *([models.REVIEWER] if not cfg.reviewer_is_planner else [])]
        for name in names:
            if name not in known:
                raise FlowError(f"unknown worker '{name}' (configured: {', '.join(known)})")
        for name in names or known:
            print(f"{name}: up (pid {worker.start_background(project, name)})")
        return 0
    if args.action == "add":
        cfg = Config.load(project)
        model = args.name
        if not model:
            if not sys.stdin.isatty():
                raise FlowError("no model given; use aaagent workers add <model>")
            model = _pick_model(models.new_worker_choices(cfg))
            if model is None:
                print("unchanged")
                return 0
        name, notes = models.add_worker(project, args.project, model, args.thinking)
        print("\n".join(notes))
        return 0
    if args.action in ("remove", "rm"):
        if not args.name:
            raise FlowError("name a worker to remove: aaagent workers remove <name>")
        print("\n".join(models.remove_worker(project, args.project, args.name)))
        return 0
    if args.action in ("default", "fallback"):
        return _set_flow_worker(args, project, args.action)
    cfg = Config.load(project)
    if args.json:
        print(json.dumps({
            "workers": [{"name": name, "model": cfg.worker_model(name),
                         "thinking": cfg.worker_thinking(name),
                         "backend": cfg.worker_backend(name),
                         "default": name == cfg.default_worker,
                         "fallback": name == cfg.fallback_worker}
                        for name in cfg.worker_names()],
            "default": cfg.default_worker, "fallback": cfg.fallback_worker,
        }, indent=1))
        return 0
    names = cfg.worker_names()
    rows = [("name", "model", "thinking", "backend", "role")]
    rows += [(name, cfg.worker_model(name), cfg.worker_thinking(name) or "default",
              cfg.worker_backend(name), _worker_role(cfg, name)) for name in names]
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    for row in rows:
        print("  ".join(row[i].ljust(widths[i]) for i in range(4)).rstrip() + "  " + row[4])
    return 0


def _worker_role(cfg: Config, name: str) -> str:
    roles = []
    if name == cfg.default_worker:
        roles.append("default")
    if name == cfg.fallback_worker and name != cfg.default_worker:
        roles.append("fallback")
    if cfg.reviewer_worker == name:
        roles.append("reviewer")
    return ", ".join(roles)


def _pick_model(available: list[str]) -> str | None:
    """The numbered pick list of `aaagent workers add` on a terminal; None = cancel."""
    if not available:
        raise FlowError("no model given; use aaagent workers add <model>")
    for number, model in enumerate(available, 1):
        print(f"  {number}. {model}")
    for _ in range(3):
        answer = input("number or model name (enter = cancel): ").strip()
        if not answer:
            return None
        if answer.isdigit():
            index = int(answer)
            if 1 <= index <= len(available):
                return available[index - 1]
            print(f"error: pick a number from 1 to {len(available)}")
            continue
        return answer
    return None


def _set_flow_worker(args, project: Path, which: str) -> int:
    """`aaagent workers default|fallback <name>`: set flow.default_worker/fallback_worker."""
    cfg = Config.load(project)
    names = cfg.worker_names()
    if not args.name:
        raise FlowError(f"name a worker: aaagent workers {which} <name> ({', '.join(names)})")
    if args.name not in names:
        raise FlowError(f"unknown worker '{args.name}' (configured: {', '.join(names)})")
    path = project_config_path(project) if args.project else user_config_path()
    key = f"{which}_worker"
    try:
        set_toml_value(path, "flow", key, args.name)
    except ValueError as exc:
        raise FlowError(str(exc)) from exc
    cfg = Config.load(project)
    print(f"{which} worker: {args.name}  (saved to {path})")
    if getattr(cfg, key) != args.name:
        print(f"note: {project_config_path(project)} overrides this; "
              "use --project to change it there")
    print("applies from the next dispatch")
    return 0


def cmd_ui(args) -> int:
    project = project_root()
    session.init_project(project, Config.load(project))
    if args.snapshot:
        print(tui.snapshot(project, args.width))
        return 0
    return tui.run(project)


def cmd_worker(args) -> int:
    project = project_root()
    session.init_project(project, Config.load(project))
    return worker.serve(project, args.name, once=args.once, quiet_wait=args.quiet_wait)


def cmd_new(args) -> int:
    project = project_root()
    session.init_project(project, Config.load(project))
    task = tasks.create(project, " ".join(args.title))
    state = task.load()
    print(f"task: {task.id}")
    print(f"plan: {task.rel(task.plan)}")
    if state["preexisting_dirty"]:
        print("warning: these files already had uncommitted changes and will be kept out of the "
              f"task's commit: {', '.join(state['preexisting_dirty'])}")
    active = tasks.active_tasks(project)
    if active:
        who = active[0] if len(active) == 1 else ", ".join(active)
        noun = "task" if len(active) == 1 else "tasks"
        verb = "is" if len(active) == 1 else "are"
        print(f"note: {noun} {who} {verb} in progress. To run {task.id} at the same time, give "
              f"both plans a files: list that does not overlap; otherwise it waits until {who} "
              f"{verb} committed or abandoned.")
    return 0


def cmd_dispatch(args) -> int:
    project = project_root()
    driver_mode = os.environ.get("AAAGENT_DRIVER") == "1"
    foreground = (getattr(args, "foreground", False)
                  or os.environ.get("AAAGENT_FOREGROUND") == "1" or driver_mode)
    if not foreground:
        task = tasks.find(project, args.task)
        record, proc = driver.start(project, task, worker_override=args.worker, force=args.force)
        if proc is None:
            print(f"a dispatch of {args.task} is already running in the background "
                  f"(pid {record['pid']}); following it")
            if args.worker or args.force:
                print("note: --worker/--force are ignored; the running dispatch keeps its "
                      "own arguments")
        return driver.follow(task, record, proc, out=sys.stdout,
                             timeout=getattr(args, "timeout", None))
    if not driver_mode:
        return dispatch.dispatch(project, args.task, worker_override=args.worker, force=args.force)
    # The driver itself: main() cannot catch FlowError for us, because finish() must run.
    # The markers are for this process only: anything it starts (the check command, worker
    # and reviewer daemons, model jobs, nested dispatches) must never inherit them.
    os.environ.pop("AAAGENT_DRIVER", None)
    os.environ.pop("PYTHONUNBUFFERED", None)
    # PYTHONUNBUFFERED has already taken effect for us; keep the log live without leaking it.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:
        reconfigure(line_buffering=True)
    reconfigure = getattr(sys.stderr, "reconfigure", None)
    if reconfigure:
        reconfigure(line_buffering=True)
    try:
        task = tasks.find(project, args.task)
    except FlowError as exc:
        print(f"aaagent: {exc}", file=sys.stderr)
        return 2
    code = 2
    try:
        code = dispatch.dispatch(project, args.task, worker_override=args.worker, force=args.force)
    except FlowError as exc:
        print(f"aaagent: {exc}", file=sys.stderr)
    except BaseException:
        # Match the old in-process run: a traceback in the log and exit code 1, both
        # written before finish() lets a follower return.
        traceback.print_exc()
        code = 1
    finally:
        driver.finish(task, code)
    return code


def cmd_wait(args) -> int:
    project = project_root()
    task = tasks.find(project, args.task)
    record = driver.running(task)
    if record:
        return driver.follow(task, record, out=sys.stdout,
                             timeout=getattr(args, "timeout", None))
    return dispatch.wait(project, args.task)


def cmd_status(args) -> int:
    project = project_root()
    cfg = Config.load(project)
    if args.json:
        print(json.dumps(status.status_data(project, cfg), indent=1))
        return 0
    print("workers:")
    for name in cfg.worker_names():
        pid = worker.worker_pid(project, name)
        job = worker.running_job(project, name)
        queued = len(worker.pending_jobs(project, name)) if worker.queue_dir(project, name).is_dir() else 0
        doing = f"running {job['phase']} {job['task']} r{job['round']}" if job else ("idle" if pid else "-")
        label = cfg.worker_label(name)
        backend = cfg.worker_backend(name)
        if backend == "claude":
            label += " [claude]"
        elif backend == "antigravity":
            label += " [antigravity]"
        print(f"  {name:<9} {label:<36} {'up (pid %d)' % pid if pid else 'stopped':<15} "
              f"{doing}{f', {queued} queued' if queued else ''}")
    print(f"reviewer: {models.reviewer_label(cfg)}")
    if not cfg.reviewer_is_planner:
        pid = worker.worker_pid(project, models.REVIEWER)
        job = worker.running_job(project, models.REVIEWER)
        queued = (len(worker.pending_jobs(project, models.REVIEWER))
                  if worker.queue_dir(project, models.REVIEWER).is_dir() else 0)
        doing = (f"running {job['phase']} {job['task']} r{job['round']}" if job
                 else ("idle" if pid else "-"))
        label = cfg.worker_label(models.REVIEWER)
        if cfg.reviewer_backend == "claude":
            label += " [claude]"
        elif cfg.reviewer_backend == "antigravity":
            label += " [antigravity]"
        print(f"  {'reviewer':<9} {label:<36} {'up (pid %d)' % pid if pid else 'stopped':<15} "
              f"{doing}{f', {queued} queued' if queued else ''}")
    active = tasks.active_tasks(project)
    if len(active) > 1:
        print(f"active: {', '.join(active)}")
    all_tasks = tasks.all_tasks(project)
    if not args.all:
        all_tasks = [t for t in all_tasks if t.load().get("status") not in tasks.FINAL_STATUSES] or all_tasks[-3:]
    print("tasks:" if all_tasks else "tasks: none yet")
    for task in all_tasks:
        dispatch.print_status_line(task, cfg)
    return 0


def cmd_sessions(args) -> int:
    project = project_root()
    if args.action == "delete":
        return _delete_sessions(args, project)
    known = sessions.list_sessions(project, limit=None if args.all else 20)
    if args.json:
        print(json.dumps(known, indent=1))
        return 0
    if not known:
        print("no chat sessions yet; run `aaagent` to start one.")
        return 0
    for session in known:
        mark = "*" if session["current"] else " "
        when = (session["last_active"] or "")[:16].replace("T", " ")
        count = f"{len(session['tasks'])} tasks" if session["tasks"] else "no tasks"
        title = session["title"] or "(no messages yet)"
        if not session["available"]:
            title += " (gone)"
        print(f"{mark} {session['short']}  {when}  {count:<8}  {title}")
    print("\nreopen one with: aaagent --session <id>")
    print("delete one with: aaagent sessions delete <id>")
    return 0


def _delete_sessions(args, project: Path) -> int:
    if not args.refs and not args.gone:
        raise FlowError("name a session to delete: aaagent sessions delete <id> (ids are listed by "
                        "`aaagent sessions`), or use --gone")
    # Resolve every ref first: a wrong one aborts before anything is deleted.
    ids = list(dict.fromkeys(sessions.lookup(project, ref)["id"] for ref in args.refs))
    removed = [sessions.delete(project, session_id, keep_conversation=args.keep_conversation,
                               force=args.force)
               for session_id in ids]
    if args.gone:
        removed += sessions.delete_gone(project)
    if args.json:
        print(json.dumps(removed, indent=1))
        return 0
    if not removed:
        print("no gone sessions")
        return 0
    for entry in removed:
        line = f"deleted session {entry['short']}  {entry['title'] or '(no messages yet)'}"
        if entry["conversation_deleted"]:
            line += " (conversation file removed)"
        elif args.keep_conversation:
            line += " (conversation kept)"
        print(line)
    return 0


def cmd_diff(args) -> int:
    project = project_root()
    task = tasks.find(project, args.task)
    state = task.load()
    commit = state.get("commit")
    if state.get("status") == "committed" and commit:
        # A committed task's own commit: works in both modes, and in No Git it is the only
        # record of the change (the VSCode extension uses it too).
        if args.stat:
            text = gitutil.git(project, "show", "--stat",
                               "--format=commit %H%nDate:   %ad%n%n    %s%n%n%b", commit,
                               check=False)
        else:
            text = gitutil.show(project, commit)
    else:
        base = state.get("base_commit")
        paths = task.pathspecs()
        workdir = worktrees.workdir(project, task)
        text = (gitutil.diff_stat(workdir, base, paths) if args.stat
                else gitutil.full_diff(workdir, base, paths))
    print(text if text.strip() else "(no changes)")
    return 0


def cmd_logs(args) -> int:
    project = project_root()
    log = worker.log_file(project, args.worker)
    if not log.is_file():
        if args.follow:
            # A daemon started for the first time may not have written anything yet.
            log.parent.mkdir(parents=True, exist_ok=True)
            log.touch()
        else:
            print(f"no log for {args.worker} yet; it has not run in this project.")
            return 1
    if args.follow:
        if compat.is_windows():
            return _follow_log(log, args.lines)
        return subprocess.call(["tail", "-n", str(args.lines), "-f", str(log)])
    lines = log.read_text(errors="replace").splitlines()
    print("\n".join(lines[-args.lines:]))
    return 0


def _follow_log(log: Path, lines: int, out=None) -> int:
    """`tail -n N -f` in Python (Windows has no tail); returns 0 on Ctrl-C."""
    out = out if out is not None else sys.stdout
    try:
        with log.open("rb") as handle:
            raw = handle.read()
            text = raw.decode("utf-8", errors="replace")
            if lines > 0:
                tail = text.splitlines()[-lines:]
                if tail:
                    out.write("\n".join(tail) + "\n")
                    out.flush()
            pos = handle.tell()
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while True:
                time.sleep(0.5)
                try:
                    size = log.stat().st_size
                except OSError:
                    continue
                if size < pos:
                    handle.seek(0)
                    pos = 0
                    decoder.reset()
                handle.seek(pos)
                chunk = handle.read()
                if chunk:
                    pos += len(chunk)
                    appended = decoder.decode(chunk)
                    if appended:
                        out.write(appended)
                        out.flush()
    except KeyboardInterrupt:
        return 0


def _busy_label(project: Path, name: str) -> str:
    """`<phase> <task>` for a worker with a job, including a queued one."""
    job = worker.running_job(project, name)
    if job:
        return f"{job.get('phase', '?')} {job.get('task', '?')}"
    pending = worker.pending_jobs(project, name)
    if pending:
        try:
            data = json.loads(pending[0].read_text())
            return f"queued {data.get('phase', '?')} {data.get('task', '?')}"
        except (OSError, ValueError):
            return "queued job"
    return "idle"


def cmd_stop(args) -> int:
    project = project_root()
    cfg = Config.load(project)
    known = [*cfg.worker_names(), models.REVIEWER]
    for name in args.workers or known:
        if name not in known:
            raise FlowError(f"unknown worker '{name}' (configured: "
                            f"{', '.join(cfg.worker_names())}; `reviewer` stops the review daemon)")
        if args.idle:
            stopped, left = worker.stop_idle(project, [name])
            if stopped:
                print(f"stopped {name}")
            elif left:
                print(f"left running: {name} ({_busy_label(project, name)})")
        elif worker.stop(project, name):
            print(f"stopped {name}")
    return 0


def cmd_kill(args) -> int:
    """Kill every aaagent process of this project, then its tmux window (last)."""
    project = project_root()
    result = killer.kill_project(project, dry_run=args.dry_run)
    for target in result.killed:
        if args.dry_run:
            print(f"would kill {target.role} (pid {target.pid}): {target.command}")
        else:
            print(f"killed {target.role} (pid {target.pid})")
    for target in result.spared:
        print(f"left alone {target.role} (pid {target.pid}): it runs this command; "
              "close it yourself")
    for target in result.survivors:
        print(f"could not kill {target.role} (pid {target.pid})")
    if result.window:
        print(f"would close tmux window {result.window}" if args.dry_run
              else f"closed tmux window {result.window}")
    if not result.killed and result.survivors:
        print(f"could not kill {len(result.survivors)} aaagent process(es)")
    elif not result.killed:
        print("no aaagent processes are running in this project")
    elif args.dry_run:
        print(f"would kill {len(result.killed)} aaagent process(es)")
    else:
        print(f"killed {len(result.killed)} aaagent process(es)")
    return 1 if result.survivors else 0


def cmd_abandon(args) -> int:
    print(dispatch.abandon(project_root(), args.task))
    return 0


def cmd_attach(args) -> int:
    project = project_root()
    session.init_project(project, Config.load(project))
    data = sys.stdin.buffer.read() if "-" in args.files else None
    paths = attach.attach_files(project, args.files, data, args.name)
    for path in paths:
        print(f"attached {Path(os.path.relpath(path, project)).as_posix()}")
    mentions = "".join(attach.mention(project, path) for path in paths)
    if not args.no_send and attach.type_into_chat(project, mentions):
        print(f"typed into the chat input: {mentions.strip()}")
    else:
        print(f"paste this into the chat: {mentions.strip()}")
    return 0


def cmd_fetch_local(args) -> int:
    project = project_root()
    session.init_project(project, Config.load(project))
    spec = importlib.util.spec_from_file_location(
        "local_images", ROOT / "claude" / "hooks" / "local_images.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    text = " ".join(args.text)
    paragraphs = mod.context_paragraphs(text, project, os.environ.get("AAAGENT_VSCODE") == "1")
    if not paragraphs:
        print("no file from the user's computer found in that text")
    else:
        print("\n\n".join(paragraphs))
    return 0


def _check(ok: bool, label: str, hint: str = "", optional: bool = False) -> bool:
    mark = "ok  " if ok else ("warn" if optional else "FAIL")
    print(f"  {mark}  {label}" + ("" if ok or not hint else f"\n        → {hint}"))
    return ok


def _opencode_version(text: str) -> tuple[int, int, int] | None:
    """The version in `opencode --version` output, or None when it cannot be parsed."""
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", text or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _run_quiet(argv: list[str], timeout: float) -> str:
    """stdout of a short opencode probe, or "" when it times out or cannot run."""
    try:
        return subprocess.run(compat.resolve_argv(argv), capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL).stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _run_ok(argv: list[str], timeout: float) -> bool:
    """Whether a short probe exits 0; False when it times out or cannot run."""
    try:
        return subprocess.run(compat.resolve_argv(argv), capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _git_bash() -> str | None:
    """Git Bash for Claude Code hooks: CLAUDE_CODE_GIT_BASH_PATH or <git root>/bin/bash.exe."""
    env_path = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if env_path and Path(env_path).is_file():
        return env_path
    git = shutil.which("git")
    if not git:
        return None
    # git is `<git root>\cmd\git.exe` or `<git root>\bin\git.exe`.
    root = ntpath.dirname(ntpath.dirname(git.replace("/", "\\")))
    bash = ntpath.join(root, "bin", "bash.exe").replace("\\", "/")
    return bash if Path(bash).is_file() else None


def _has_curses() -> bool:
    try:
        import curses  # noqa: F401
    except ImportError:
        return False
    return True


def _sandbox_backends(cfg) -> tuple[bool, bool]:
    """(claude_workers, opencode_workers) among the sandboxed worker/reviewer jobs."""
    claude_workers = False
    opencode_workers = False
    try:
        if not cfg.reviewer_is_planner:
            if cfg.reviewer_backend == "claude":
                claude_workers = True
            elif cfg.reviewer_backend == "opencode":
                opencode_workers = True
    except ConfigError:
        pass
    try:
        for name in cfg.worker_names():
            backend = cfg.worker_backend(name)
            if backend == "claude":
                claude_workers = True
            elif backend == "opencode":
                opencode_workers = True
    except ConfigError:
        pass
    return claude_workers, opencode_workers


def _backend_needed(cfg, backend: str) -> bool:
    """Whether the planner, the reviewer or any worker uses `backend`."""
    if cfg.planner_backend == backend:
        return True
    try:
        if not cfg.reviewer_is_planner and cfg.reviewer_backend == backend:
            return True
    except ConfigError:
        pass
    for name in cfg.worker_names():
        try:
            if cfg.worker_backend(name) == backend:
                return True
        except ConfigError:
            pass
    return False


def cmd_doctor(args) -> int:
    root = gitutil.find_project(Path.cwd())
    cfg = Config.load(root)
    good = True
    print(f"aaagent {__version__} at {ROOT}")
    good &= _check(sys.version_info >= (3, 11), f"python {sys.version.split()[0]} (needs 3.11+)")
    good &= _check(bool(shutil.which("git")), "git")
    opencode_needed = _backend_needed(cfg, "opencode")
    opencode_planner = cfg.planner_backend == "opencode"
    oc = shutil.which(cfg.opencode_bin) or (cfg.opencode_bin if Path(cfg.opencode_bin).is_file() else None)
    install_hint = ("install: npm install -g @opencode/cli" if compat.is_windows()
                    else "install: curl -fsSL https://opencode.ai/install | bash")
    install_script = "install.ps1" if compat.is_windows() else "install.sh"
    if opencode_planner:
        ok = _check(bool(oc), "opencode (needed by the planner chat)", install_hint,
                    optional=not opencode_needed)
        good &= ok or not opencode_needed
    else:
        ok = _check(bool(oc), f"opencode ({oc or cfg.opencode_bin})", install_hint,
                    optional=not opencode_needed)
        good &= ok or not opencode_needed
    model_list = []
    if oc:
        auth = _run_quiet([oc, "auth", "list"], 30)
        ok = _check("OpenCode Go" in auth or "opencode" in auth.lower(), "opencode logged in to OpenCode Go",
                    "run: opencode auth login", optional=not opencode_needed)
        good &= ok or not opencode_needed
        if opencode_needed:
            model_list = _run_quiet([oc, "models"], 60).split()
        if opencode_planner:
            planner_model = cfg.planner_model
            good &= _check(planner_model in model_list, f"planner: {planner_model} (opencode)",
                           "check `opencode models` and [orchestrator] model")
            help_text = _run_quiet([oc, "--help"], 30)
            flags = ("--standalone", "--session", "--prompt")
            good &= _check(all(flag in help_text for flag in flags),
                           "opencode supports the planner chat (--standalone, --session, --prompt)",
                           "update opencode: opencode upgrade")
            version_text = _run_quiet([oc, "--version"], 30)
            version = _opencode_version(version_text)
            ok = version is not None and version >= (2, 2, 7)
            shown = f"v{'.'.join(map(str, version))}" if version else "version unknown"
            _check(ok, f"opencode {shown} (planner chat verified on v2.2.7)",
                   "update opencode: opencode upgrade", optional=True)
            if ok and version > (2, 2, 7):
                print("  info  opencode planner chat was verified on v2.2.7; "
                      "newer versions are expected to work")
    agy_uses: list[tuple[str, str]] = []
    if cfg.planner_backend == "antigravity":
        agy_uses.append(("planner", cfg.planner_model))
    for name in cfg.worker_names():
        try:
            model = cfg.worker_model(name)
            backend = cfg.worker_backend(name)
        except ConfigError as exc:
            good &= _check(False, f"worker {name}: no model", str(exc))
            continue
        if backend == "claude":
            good &= _check(bool(backends.worker_claude(cfg)), f"worker {name}: {model} (claude)",
                           "install Claude Code or set workers.claude_bin")
        elif backend == "antigravity":
            agy_uses.append((f"worker {name}", model))
        elif oc:
            good &= _check(model in model_list, f"worker {name}: {model}", "check `opencode models` and your config")
    try:
        reviewer_is_planner = cfg.reviewer_is_planner
    except ConfigError as exc:
        good &= _check(False, "reviewer: no model", str(exc))
        reviewer_is_planner = True
    if not reviewer_is_planner:
        try:
            model = cfg.reviewer_model
            backend = cfg.reviewer_backend
        except ConfigError as exc:
            good &= _check(False, "reviewer: no model", str(exc))
        else:
            if backend == "claude":
                good &= _check(bool(backends.worker_claude(cfg)), f"reviewer: {model} (claude)",
                               "install Claude Code or set workers.claude_bin")
            elif backend == "antigravity":
                agy_uses.append(("reviewer", model))
            elif oc:
                good &= _check(model in model_list, f"reviewer: {model}",
                               "check `opencode models` and your config")
    if agy_uses:
        agy = backends.find_agy(cfg)
        good &= _check(bool(agy), "Antigravity CLI (agy)",
                       "install from https://antigravity.google/docs/cli/ or set workers.agy_bin")
        if agy:
            login_ok = _run_ok([agy, "login", "--status"], 30)
            good &= _check(login_ok, "agy logged in", "run: agy login")
            agy_model_list = [line.split()[0] for line in _run_quiet([agy, "models"], 30).splitlines()
                              if line.split()]
            for label, model in agy_uses:
                slug = backends.antigravity_slug(model)
                good &= _check(slug in agy_model_list, f"{label}: {model} (antigravity)",
                               "check `agy models` and your config")
    if oc:
        agents_dir = Path.home() / ".config" / "opencode" / "agents"
        for agent in (cfg.implement_agent, cfg.commit_agent, cfg.review_agent):
            ok = _check((agents_dir / f"{agent}.md").is_file(), f"opencode agent {agent}",
                        f"re-run {install_script}", optional=not opencode_needed)
            good &= ok or not opencode_needed
    claude_needed = _backend_needed(cfg, "claude")
    if compat.is_windows():
        bash = _git_bash()
        label = "Git Bash (Claude Code hooks)" + (f" ({bash})" if bash else "")
        bash_ok = _check(bool(bash), label, "install Git for Windows",
                         optional=not claude_needed)
        good &= bash_ok or not claude_needed
    claude = session.find_claude(cfg)
    claude_ok = _check(bool(claude), f"claude CLI ({claude or 'not found'})",
                       f"re-run {install_script}", optional=not claude_needed)
    good &= claude_ok or not claude_needed
    if claude:
        try:
            st = json.loads(subprocess.run(compat.resolve_argv([claude, "auth", "status"]),
                                           capture_output=True, text=True, timeout=30).stdout
                            or "{}")
        except (json.JSONDecodeError, subprocess.TimeoutExpired):
            st = {}
        login_ok = _check(bool(st.get("loggedIn")), f"claude logged in ({st.get('authMethod', '?')})",
                          f"run: {claude} auth login", optional=not claude_needed)
        good &= login_ok or not claude_needed
    if cfg.worker_sandbox == "on":
        if compat.is_windows():
            good &= _check(False, "OS sandbox (workers and reviewer)",
                           "no OS sandbox is available on native Windows; run "
                           "`aaagent sandbox off` or use WSL2")
        else:
            macos = sandbox.is_macos()
            claude_workers, opencode_workers = _sandbox_backends(cfg)
            if opencode_workers or (claude_workers and not macos):
                bwrap = shutil.which("bwrap")
                good &= _check(bool(bwrap), "bwrap (sandbox)", sandbox.bwrap_install_hint())
                if bwrap:
                    good &= _check(
                        _run_ok([bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                                 "true"], 10),
                        "bwrap can create a sandbox",
                        "unprivileged user namespaces may be disabled "
                        "(sysctl kernel.unprivileged_userns_clone=1) or blocked by AppArmor")
            elif macos and claude_workers:
                _check(True, "Claude Code sandbox (macOS: no bubblewrap or socat needed)")
            if claude_workers and not macos:
                good &= _check(bool(shutil.which("socat")), "socat (Claude Code sandbox)",
                               sandbox.socat_install_hint())
    if compat.is_windows():
        print("  info  tmux is not available on Windows: workers run in the background")
        _check(_has_curses(), "curses (dashboard)", "python -m pip install windows-curses",
               optional=True)
    else:
        has_tmux = bool(shutil.which("tmux"))
        _check(has_tmux, "tmux (optional: shows workers in side panes)",
               sandbox.tmux_install_hint(), optional=True)
    print(f"  info  user config: {USER_CONFIG}{'' if USER_CONFIG.is_file() else ' (not created; defaults in use)'}")
    print("all good." if good else "some checks failed.")
    return 0 if good else 1


# -- parser -------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aaagent", description=(
        "aaagent: chat with Claude (planner/reviewer); opencode workers implement and commit.\n"
        "Run `aaagent` in a project folder to start, `aaagent \"<request>\"` to start with a request,\n"
        "or `aaagent -c` to reopen the last chat."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command")

    s = sub.add_parser("start", help="open the chat and start workers (default)")
    s.add_argument("prompt", nargs="*")
    s.add_argument("--no-tmux", action="store_true", help="run workers in the background instead of panes")
    s.add_argument("--no-workers", action="store_true",
                   help="only open the chat; workers run elsewhere (used by the VSCode extension)")
    s.add_argument("-c", "--continue", "--resume", dest="resume", action="store_true",
                   help="reopen this project's last aaagent chat instead of starting a new one")
    s.add_argument("--session", metavar="ref",
                   help="reopen the chat session <ref> (an id or id prefix from `aaagent sessions`)")
    s.add_argument("--model", help="planner model for this chat only")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("ui", help="dashboard: workers, tasks and live worker output")
    s.add_argument("--snapshot", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--width", type=int, default=80, help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_ui)

    s = sub.add_parser("worker", help="run a worker that waits for jobs")
    s.add_argument("name")
    s.add_argument("--once", action="store_true", help="exit when the queue is empty")
    s.add_argument("--quiet-wait", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_worker)

    s = sub.add_parser("new", help="create a task folder and an empty plan")
    s.add_argument("title", nargs="+")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("dispatch", help="send a task's next phase (implement/fix/review/commit) to a worker and wait")
    s.add_argument("task")
    s.add_argument("--worker", help="use this worker")
    s.add_argument("--force", action="store_true", help="allow a round beyond max_review_rounds")
    s.add_argument("--foreground", action="store_true",
                   help="run the loop in this process instead of a background driver")
    s.add_argument("--timeout", type=float, default=None,
                   help="stop following after SECONDS; the dispatch keeps running (exit code 124)")
    s.set_defaults(func=cmd_dispatch)

    s = sub.add_parser("wait", help="wait for a task's running job and record the result")
    s.add_argument("task")
    s.add_argument("--timeout", type=float, default=None,
                   help="stop following after SECONDS; the dispatch keeps running (exit code 124)")
    s.set_defaults(func=cmd_wait)

    s = sub.add_parser("status", help="workers and tasks")
    s.add_argument("--all", action="store_true", help="include committed and abandoned tasks")
    s.add_argument("--json", action="store_true", help="machine-readable output with every task")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("sessions", help="this project's chat sessions, newest first; "
                                        "`sessions delete <id>…` removes some")
    s.add_argument("action", nargs="?", choices=["delete"],
                   help="`delete` to remove sessions: `aaagent sessions delete <id>…`")
    s.add_argument("refs", nargs="*", metavar="id",
                   help="sessions to delete (ids or id prefixes from `aaagent sessions`)")
    s.add_argument("--all", action="store_true", help="show every session, not just the latest 20")
    s.add_argument("--json", action="store_true", help="machine-readable list")
    s.add_argument("--gone", action="store_true",
                   help="delete every session whose conversation is gone")
    s.add_argument("--keep-conversation", action="store_true",
                   help="only forget the session; keep Claude's conversation file")
    s.add_argument("--force", action="store_true", help="also delete the current chat's session")
    s.set_defaults(func=cmd_sessions)

    s = sub.add_parser("diff", help="all changes since the task started")
    s.add_argument("task")
    s.add_argument("--stat", action="store_true")
    s.set_defaults(func=cmd_diff)

    s = sub.add_parser("logs", help="background worker output")
    s.add_argument("worker")
    s.add_argument("-f", "--follow", action="store_true")
    s.add_argument("-n", "--lines", type=int, default=60)
    s.set_defaults(func=cmd_logs)

    s = sub.add_parser("stop", help="stop this project's workers (all, or the ones named)")
    s.add_argument("workers", nargs="*")
    s.add_argument("--idle", action="store_true",
                   help="only stop workers with no running or queued job")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("kill", help="kill every aaagent process of this project: the chat, "
                                    "workers, reviewer, running jobs and dispatches")
    s.add_argument("--dry-run", action="store_true",
                   help="only list the processes that would be killed")
    s.set_defaults(func=cmd_kill)

    s = sub.add_parser("abandon", help="drop a task (keeps its uncommitted changes)")
    s.add_argument("task")
    s.set_defaults(func=cmd_abandon)

    s = sub.add_parser(
        "attach",
        help="copy images into .aaagent/attachments/ and mention them in the chat",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=("copy images (PNG, JPEG, GIF, WebP; up to 5 MB) into .aaagent/attachments/ "
                     "and add them to the chat"),
        epilog=("-          read one image from stdin, e.g. "
                "Linux: `xclip -selection clipboard -t image/png -o | aaagent attach -`; "
                "macOS: `screencapture -i shot.png && aaagent attach shot.png`\n"
                "--name     file name for stdin data (default pasted.png)\n"
                "--no-send  only print the @-mentions; do not type them into the chat pane"))
    s.add_argument("files", nargs="+", metavar="file", help="an image file, or - for stdin")
    s.add_argument("--name", help="file name for stdin data (default pasted.png)")
    s.add_argument("--no-send", action="store_true",
                   help="only print the @-mentions; do not type them into the chat pane")
    s.set_defaults(func=cmd_attach)

    s = sub.add_parser(
        "fetch-local",
        help="copy files the message mentions from the user's computer (VS Code) into "
             ".aaagent/attachments/")
    s.add_argument("text", nargs="+", metavar="text", help="the user's message")
    s.set_defaults(func=cmd_fetch_local)

    s = sub.add_parser("doctor", help="check the installation")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("model", help="show or change the planner, reviewer and worker models")
    s.add_argument("target", nargs="?", help="planner, reviewer or a worker name")
    s.add_argument("model", nargs="?", help="model name (any name; not checked)")
    s.add_argument("--list", action="store_true", help="print the choices for <target>")
    s.add_argument("--json", action="store_true", help="machine-readable models and choices")
    s.add_argument("--project", action="store_true",
                   help="write <project>/.aaagent/config.toml instead of the user config")
    s.set_defaults(func=cmd_model)

    s = sub.add_parser("thinking", help="show or change the planner, reviewer and worker thinking levels")
    s.add_argument("target", nargs="?", help="planner, reviewer or a worker name")
    s.add_argument("level", nargs="?", help="thinking level, or default to clear it")
    s.add_argument("--list", action="store_true", help="print the choices for <target>")
    s.add_argument("--json", action="store_true", help="machine-readable thinking levels and choices")
    s.add_argument("--project", action="store_true",
                   help="write <project>/.aaagent/config.toml instead of the user config")
    s.set_defaults(func=cmd_thinking)

    s = sub.add_parser("reviewer", help="show or change who reviews each round "
                                        "(the planner, or a model with its own job)")
    s.add_argument("name", nargs="?", help="a model (Claude name or provider/model), a worker "
                                           "name to copy its model, or planner")
    s.add_argument("--thinking", default="", help="thinking level for the reviewer "
                                                  "(claude --effort or the opencode variant)")
    s.add_argument("--json", action="store_true", help="machine-readable reviewer and choices")
    s.add_argument("--project", action="store_true",
                   help="write <project>/.aaagent/config.toml instead of the user config")
    s.set_defaults(func=cmd_reviewer)

    s = sub.add_parser("review-rounds", help="show or change how many implement/fix rounds a task "
                                             "gets without approval before aaagent stops and asks you")
    s.add_argument("rounds", nargs="?", metavar="N", help="new maximum (1-50)")
    s.add_argument("--json", action="store_true", help="machine-readable limit and choices")
    s.add_argument("--project", action="store_true",
                   help="write <project>/.aaagent/config.toml instead of the user config")
    s.set_defaults(func=cmd_review_rounds)

    s = sub.add_parser("sandbox", help="show or turn the OS sandbox for worker and reviewer "
                                       "jobs on or off")
    s.add_argument("mode", nargs="?", type=str.lower, metavar="on|off",
                   help="on = run worker and reviewer jobs in an OS sandbox (needs bubblewrap); "
                        "off = permission rules only")
    s.add_argument("--json", action="store_true",
                   help="machine-readable mode and tool availability")
    s.add_argument("--project", action="store_true",
                   help="write <project>/.aaagent/config.toml instead of the user config")
    s.set_defaults(func=cmd_sandbox)

    s = sub.add_parser("workers", help="show the workers, or add and remove them",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       description=("show the workers (name, model, role), or manage them:\n"
                                    "  aaagent workers add [<model>] [--thinking LEVEL]  add a worker\n"
                                    "  aaagent workers remove <name>                    remove a worker\n"
                                    "  aaagent workers default <name>                   who implements by default\n"
                                    "  aaagent workers fallback <name>                  who takes over on failure\n"
                                    "  aaagent workers start [<name> ...]               start worker daemons"),
                       epilog="--project writes <project>/.aaagent/config.toml instead of "
                              "the user config; --json prints the list machine-readably")
    s.add_argument("action", nargs="?",
                   choices=["add", "remove", "rm", "default", "fallback", "start"])
    s.add_argument("name", nargs="?", metavar="model-or-name",
                   help="a model for add; a worker name for remove, default and fallback, "
                        "or the first name for start")
    s.add_argument("names", nargs="*", metavar="name", help="more names for `workers start`")
    s.add_argument("--thinking", default="", help="thinking level for `workers add` "
                                                  "(opencode variant or claude --effort)")
    s.add_argument("--json", action="store_true", help="machine-readable worker list")
    s.add_argument("--project", action="store_true",
                   help="write <project>/.aaagent/config.toml instead of the user config")
    s.set_defaults(func=cmd_workers)

    s = sub.add_parser("branch-mode", help="show or change where tasks commit: "
                                            "current, branch, pr, pr-auto or none")
    s.add_argument("mode", nargs="?", type=str.lower, choices=BRANCH_MODES,
                   help="current = the checked-out branch; branch = a new branch per chat "
                        "session; pr = that, then push it and open a pull request; "
                        "pr-auto = like pr, but the planner opens the pull request without "
                        "asking and the chat restarts afterwards; "
                        "none = no git: aaagent keeps its own history in .aaagent/shadow.git")
    s.add_argument("--json", action="store_true",
                   help="machine-readable mode, branch, open batch and last pull request")
    s.set_defaults(func=cmd_branch_mode)

    s = sub.add_parser("pr", help="finish the open branch: push it, open its pull request and "
                                  "switch back to the base branch (or retry the last failed one)")
    s.set_defaults(func=cmd_pr)

    s = sub.add_parser("merge", help="merge the last pull request, fast-forward the base branch "
                                     "and delete the branch locally and on origin "
                                     "(default: a merge commit)")
    group = s.add_mutually_exclusive_group()
    group.add_argument("--squash", action="store_true", help="squash the commits into one")
    group.add_argument("--rebase", action="store_true", help="rebase the commits onto the base "
                                                             "branch")
    s.add_argument("--force", action="store_true",
                   help="merge although checks fail or are still running")
    s.set_defaults(func=cmd_merge)

    s = sub.add_parser("branch-done", help="finish the open branch without pushing and switch "
                                           "back to the base branch")
    s.set_defaults(func=cmd_branch_done)

    s = sub.add_parser("version")
    s.set_defaults(func=lambda a: print(__version__) or 0)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "help":
        argv = ["--help"]
    if not argv or (argv[0] not in COMMANDS and not argv[0].startswith("-")) or argv[0] in START_FLAGS:
        argv = ["start", *argv]
    args = build_parser().parse_args(argv)
    if args.command not in ("worker", "version"):  # the daemon and --help skip the migration
        _migrate()
    try:
        return args.func(args) or 0
    except ConfigError as exc:
        print(f"aaagent: config: {exc}", file=sys.stderr)
        return 2
    except FlowError as exc:
        print(f"aaagent: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def _migrate() -> None:
    """Rename legacy model-named workers once; never fails a command."""
    try:
        found = os.environ.get("AAAGENT_PROJECT") or gitutil.find_project(Path.cwd())
        project = Path(found) if found else None
        for line in migrate_legacy_workers(project):
            print(line, file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - a broken migration must not block a command
        print(f"aaagent: worker migration skipped ({exc})", file=sys.stderr)
