"""Project status as data, and the pure view logic the terminal dashboard draws from.

`status_data` is what `aaagent status --json` prints (the VSCode extension reads it too).
The helpers below mirror vscode/src/model.js so both UIs describe a task the same way.
Nothing here touches the terminal, so it can be unit-tested directly.
"""

from __future__ import annotations

import shutil
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import __version__, branching, driver, sessions, tasks, worker
from .config import REVIEWER, Config
from .tasks import FINAL_STATUSES, FlowError

PHASE_VERB = {"implement": "implementing", "fix": "fixing", "review": "reviewing", "commit": "committing"}
QUIET_WARN_SECONDS = 180


def duration(seconds) -> str:
    """A relative time like `45s`, `4m12s` or `1h05m` (rounded down; negative is `0s`)."""
    try:
        secs = max(0.0, float(seconds or 0))
    except (TypeError, ValueError):
        return "0s"
    if secs < 60:
        return f"{int(secs)}s"
    mins = int(secs // 60)
    if mins < 60:
        return f"{mins}m{int(secs % 60):02d}s"
    return f"{mins // 60}h{mins % 60:02d}m"


def quiet_duration(seconds) -> str:
    """The coarse age used in the `quiet 4m` warning."""
    try:
        mins = int(max(0.0, float(seconds or 0)) // 60)
    except (TypeError, ValueError):
        mins = 0
    return f"{mins // 60}h{mins % 60:02d}m" if mins >= 60 else f"{mins}m"


def _task_title(task_id) -> str:
    text = str(task_id or "")
    return text.split("-", 1)[1].replace("-", " ") if "-" in text else text


def _running_activity(project: Path, name: str, job: dict | None, max_rounds: int,
                      now: float | None = None) -> dict | None:
    """A claimed job's live activity, enriched for both UIs. Missing files are harmless."""
    if not job:
        return None
    now = time.time() if now is None else now
    rec = worker.read_activity(project, name, job.get("id"))
    if not isinstance(rec, dict):
        try:
            claimed = worker.queue_dir(project, name) / f"{job['id']}.running.json"
            started = claimed.stat().st_mtime
        except (OSError, KeyError, TypeError):
            started = now
        rec = {"started": started, "last_event": None, "steps": None, "last_action": None,
               "tokens": None}
    out = dict(rec)
    try:
        started = max(0.0, float(rec.get("started") or 0))
    except (TypeError, ValueError):
        started = now
    out["started"] = started
    out["elapsed"] = max(0.0, now - started)
    last_event = rec.get("last_event")
    try:
        out["quiet"] = None if last_event is None else max(0.0, now - float(last_event))
    except (TypeError, ValueError):
        out["quiet"] = None
    out["max_rounds"] = max_rounds
    out["task_title"] = _task_title(job.get("task"))
    return out


def _review_entry(project: Path, cfg: Config) -> dict:
    """The `review` entry of status_data: the reviewer as it would appear among the workers."""
    if cfg.reviewer_is_planner:
        return {"planner_reviews": True, "model": "planner", "thinking": "", "backend": None,
                "pid": None, "state": "stopped", "job": None, "queued": 0,
                "activity": None, "running": 0,
                "log": str(worker.log_file(project, REVIEWER))}
    pid = worker.worker_pid(project, REVIEWER)
    jobs = worker.running_jobs(project, REVIEWER)
    job = jobs[0] if jobs else None
    queued = (len(worker.pending_jobs(project, REVIEWER))
              if worker.queue_dir(project, REVIEWER).is_dir() else 0)
    return {"planner_reviews": False, "model": cfg.reviewer_model,
            "thinking": cfg.reviewer_thinking, "backend": cfg.reviewer_backend,
            "pid": pid,
            "state": "running" if job else ("idle" if pid else "stopped"),
            "job": {k: job[k] for k in ("task", "phase", "round", "created")} if job else None,
            "queued": queued, "log": str(worker.log_file(project, REVIEWER)),
            "activity": _running_activity(project, REVIEWER, job, cfg.max_review_rounds),
            "running": len(jobs)}


def status_data(project: Path, cfg: Config) -> dict:
    """Machine-readable status, used by the VSCode extension and the dashboard."""
    workers = []
    default, fallback = cfg.default_worker, cfg.fallback_worker
    for name in cfg.worker_names():
        pid = worker.worker_pid(project, name)
        job = worker.running_job(project, name)
        queued = len(worker.pending_jobs(project, name)) if worker.queue_dir(project, name).is_dir() else 0
        workers.append({
            "name": name, "model": cfg.worker_model(name), "backend": cfg.worker_backend(name),
            "thinking": cfg.worker_thinking(name),
            "pid": pid,
            "state": "running" if job else ("idle" if pid else "stopped"),
            "job": {k: job[k] for k in ("task", "phase", "round", "created")} if job else None,
            "queued": queued, "log": str(worker.log_file(project, name)),
            "default": name == default,
            "fallback": name == fallback and fallback != default,
            "activity": _running_activity(project, name, job, cfg.max_review_rounds),
        })
    out_tasks = []
    task_jobs = {}       # task id -> (job id, worker) of its current_job
    job_tasks = {}       # claimed/pending job id -> task id
    for task in tasks.all_tasks(project):
        state = task.load()
        status = state.get("status", "planning")
        record = driver.running(task)
        background = ({"pid": record["pid"], "started": record["started"]}
                      if record and record.get("pid") is not None else None)
        nxt, blocked = None, None
        try:
            step = tasks.next_step(task, cfg)
            nxt = {"phase": step.phase, "round": step.round, "worker": step.worker}
        except FlowError as exc:
            blocked = str(exc)
        reviews = task.reviews()
        files = [{"name": "plan.md", "path": str(task.plan), "kind": "plan"}]
        for n in sorted(set(task.reports()) | set(reviews)):
            if task.report(n).is_file():
                files.append({"name": task.report(n).name, "path": str(task.report(n)), "kind": "report",
                              "status": tasks.frontmatter(task.report(n)).get("status")})
            if task.review(n).is_file():
                files.append({"name": task.review(n).name, "path": str(task.review(n)), "kind": "review",
                              "verdict": task.verdict(n)})
        latest_review = max(reviews, default=0)
        attention = None
        if status == "failed":
            attention = "failed"
        elif status == "plan_problem":
            attention = "plan problem"
        elif blocked and "max_review_rounds" in blocked:
            attention = "review limit reached"
        job = state.get("current_job")
        if job and job.get("id"):
            job_tasks[job["id"]] = task.id
            task_jobs[task.id] = (job["id"], job.get("worker") or state.get("worker"))
        out_tasks.append({
            "id": task.id, "number": int(task.id.split("-", 1)[0]),
            "title": task.id.split("-", 1)[1].replace("-", " ") if "-" in task.id else task.id,
            "status": status, "round": task.latest_report(), "worker": state.get("worker"),
            "verdict": task.verdict(latest_review) if latest_review else None,
            "plan_written": tasks.plan_is_written(task),
            "job": {k: job.get(k) for k in ("phase", "round", "worker")} if job else None,
            "next": nxt, "blocked": blocked, "attention": attention,
            "commit": state.get("commit"), "created": state.get("created"),
            "session": state.get("chat_session"),
            "worktree": state.get("worktree"),
            "updated": task.state_file.stat().st_mtime if task.state_file.exists() else None,
            "path": str(task.path), "files": files, "scope": task.scope(),
            "max_rounds": cfg.max_review_rounds, "waiting": None, "activity": None,
            "background": background,
        })

    # A running task is either executing its claimed job or still queued behind another
    # task's job on the same worker. Both cases are derived from the queue files.
    claimed = {}
    pending = {}
    for name in cfg.worker_names() + [REVIEWER]:
        claimed[name] = worker.running_jobs(project, name)
        pending[name] = {p.name[:-5] for p in worker.pending_jobs(project, name)}
    for t in out_tasks:
        if not is_running(t) or t["id"] not in task_jobs:
            continue
        job_id, w = task_jobs[t["id"]]
        if not w or not job_id:
            continue
        running = {j.get("id"): j for j in claimed.get(w) or []}
        if job_id in running:
            t["activity"] = _running_activity(project, w, running[job_id], cfg.max_review_rounds)
        elif job_id in pending.get(w, set()):
            first = (claimed.get(w) or [None])[0]
            t["waiting"] = {"worker": w,
                            "behind": job_tasks.get(first.get("id")) if first else None}

    active = tasks.active_tasks(project)
    try:
        git_info = branching.git_status(project, cfg)
    except Exception:  # noqa: BLE001 - a git problem must never break status
        git_info = {"mode": cfg.branch_mode, "branch": None, "batch": None, "last_pr": None}
    return {"version": __version__, "project": str(project),
            "planner": {"model": cfg.planner_model, "thinking": cfg.planner_thinking,
                        "backend": cfg.planner_backend},
            "reviewer": cfg.reviewer,
            "review": _review_entry(project, cfg),
            "flow": {"max_review_rounds": cfg.max_review_rounds},
            "sandbox": {"mode": cfg.worker_sandbox, "bwrap": bool(shutil.which("bwrap"))},
            "workers": workers,
            "git": git_info,
            "tasks": out_tasks, "active_task": active[0] if active else None,
            "active_tasks": active,
            "sessions": sessions.list_sessions(project, limit=30),
            "current_session": sessions.current_session(project)}


# -- what to say about a task or worker ----------------------------------------

def is_final(task: dict) -> bool:
    return task.get("status") in FINAL_STATUSES


def is_running(task: dict) -> bool:
    return task.get("status") in ("running", "retrying")


def task_label(task: dict) -> str:
    return f"{task['number']:03d} {task['title']}"


def visible_tasks(all_tasks: list[dict], keep_finished: int = 10) -> list[dict]:
    """All unfinished tasks plus the most recent finished ones, newest first."""
    out, finished = [], 0
    for task in sorted(all_tasks or [], key=lambda t: -t["number"]):
        if is_final(task):
            finished += 1
            if finished > keep_finished:
                continue
        out.append(task)
    return out


def task_summary(task: dict) -> str:
    """What a task is doing right now, in a few words."""
    text = _task_summary(task)
    if task.get("background"):
        # A live driver is worth showing even between jobs (e.g. while a check runs).
        text += " · bg" if is_running(task) else " · in background"
    return text


def _task_summary(task: dict) -> str:
    status = task.get("status")
    if is_running(task):
        waiting = task.get("waiting")
        if waiting:
            text = f"queued for {waiting.get('worker') or '?'}"
            behind = waiting.get("behind")
            if behind:
                text += f" (busy with {str(behind).split('-', 1)[0]})"
            return text
        job = task.get("job") or {}
        text = PHASE_VERB.get(job.get("phase"), "working")
        if job.get("round") is not None and task.get("max_rounds"):
            text += f" r{job['round']}/{task['max_rounds']}"
        parts = [text, str(job.get("worker") or task.get("worker") or "?")]
        activity = task.get("activity")
        elapsed = activity.get("elapsed") if isinstance(activity, dict) else None
        if elapsed is not None:
            parts.append(duration(elapsed))
        return " · ".join(parts)
    if task.get("attention"):
        return f"{task['attention']}: needs you"
    if status == "committed":
        return f"committed {task['commit'][:7]}" if task.get("commit") else "committed"
    if status == "abandoned":
        return "abandoned"
    if status == "planning":
        return "plan ready" if task.get("plan_written") else "planning"
    if status == "awaiting_review":
        return f"in review (round {task.get('round')})"
    nxt = task.get("next")
    if nxt:
        if nxt["phase"] == "commit":
            return "approved, ready to commit"
        if nxt["phase"] == "fix":
            return f"changes requested (round {task.get('round')})"
        return f"ready: {nxt['phase']}"
    return str(status)


def task_style(task: dict) -> str:
    if is_running(task):
        return "running"
    if task.get("attention"):
        return "warn"
    if task.get("status") == "committed":
        return "ok"
    if task.get("status") == "abandoned":
        return "dim"
    return "normal"


def quiet_age(w: dict) -> float | None:
    """How long a worker has been quiet, but only once it is worth warning about."""
    activity = w.get("activity")
    quiet = activity.get("quiet") if isinstance(activity, dict) else None
    try:
        quiet = None if quiet is None else float(quiet)
    except (TypeError, ValueError):
        return None
    return quiet if quiet is not None and quiet >= QUIET_WARN_SECONDS else None


def worker_running_text(w: dict) -> str:
    """The short, activity-aware part of worker_summary; empty when nothing is running."""
    job = w.get("job")
    if w.get("state") != "running" or not job:
        return ""
    text = f"{PHASE_VERB.get(job['phase'], job['phase'])} {job['task'].split('-')[0]} r{job['round']}"
    activity = w.get("activity")
    if isinstance(activity, dict):
        if activity.get("max_rounds"):
            text += f"/{activity['max_rounds']}"
        if activity.get("elapsed") is not None:
            text += f" · {duration(activity['elapsed'])}"
        if activity.get("steps") is not None:
            text += f" · {activity['steps']} steps"
    return text


def worker_summary(w: dict) -> str:
    text = worker_running_text(w)
    if not text:
        text = "waiting for a plan" if w.get("state") == "idle" else "stopped"
    model = str(w.get("model") or "")
    if model:
        text += f" · {model.rsplit('/', 1)[-1]}"
    if w.get("thinking"):
        text += f" · {w['thinking']}"
    if w.get("queued"):
        text += f" · {w['queued']} queued"
    if w.get("default"):
        text += " · default"
    elif w.get("fallback"):
        text += " · fallback"
    quiet = quiet_age(w)
    if quiet is not None:
        text += f" · quiet {quiet_duration(quiet)}"
    return text


def planner_summary(p: dict) -> str:
    """The planner's model, with its backend and thinking level when they apply."""
    text = str(p.get("model") or "?")
    backend = p.get("backend")
    if not backend:
        # Old status data has no backend: opencode model ids contain a slash.
        backend = "opencode" if "/" in text else "claude"
    if backend == "opencode":
        return f"{text} · opencode"
    if backend == "antigravity":
        text += " · antigravity"
        if p.get("thinking"):
            text += f" · {p['thinking']}"
        return text
    if p.get("thinking"):
        text += f" · {p['thinking']}"
    return text


def reviewer_summary(data: dict) -> str:
    """Who reviews each round: `planner (the chat)`, or the reviewer's state like a worker's."""
    name = str(data.get("reviewer") or "orchestrator")
    if name == "orchestrator":
        return "planner (the chat)"
    review = data.get("review")
    if isinstance(review, dict) and review.get("model") and not review.get("planner_reviews"):
        return worker_summary(review)
    # Old status data without a review entry: say what the worker it names would run.
    worker = next((w for w in data.get("workers") or [] if w.get("name") == name), None)
    model = str((worker or {}).get("model") or "")
    return f"{name} · {model.rsplit('/', 1)[-1]}" if model else name


def file_summary(task: dict, f: dict) -> str:
    if f["kind"] == "plan":
        return "" if task.get("plan_written") else "being written"
    if f["kind"] == "report":
        return f.get("status") or ""
    if f["kind"] == "review":
        return (f.get("verdict") or "no verdict").replace("_", " ")
    return ""


# -- what to say about a chat session -------------------------------------------

def _timestamp(iso) -> float | None:
    """A `2026-11-13T21:43:50+0900` timestamp as seconds since the epoch, or None."""
    text = str(iso or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def ago(iso, now: float | None = None) -> str:
    """How long ago a timestamp was, as the VSCode extension says it: "just now",
    "5 min ago", "3 h ago", "2 days ago", else the date. Unreadable timestamps say nothing."""
    when = _timestamp(iso)
    if when is None:
        return ""
    secs = max(0.0, (time.time() if now is None else now) - when)
    if secs < 60:
        return "just now"
    mins = round(secs / 60)
    if mins < 60:
        return f"{mins} min ago"
    hours = round(mins / 60)
    if hours < 24:
        return f"{hours} h ago"
    days = round(hours / 24)
    if days < 7:
        return f"{days} day{'s' if days > 1 else ''} ago"
    return datetime.fromtimestamp(when).strftime("%Y-%m-%d")


def session_label(session: dict) -> str:
    """A chat session's name: the first prompt of its conversation."""
    return session.get("title") or "(no messages yet)"


def session_summary(session: dict, open_now: bool = False) -> str:
    """When a chat session was last used, how many tasks it made, and whether it is gone."""
    count = len(session.get("tasks") or [])
    parts = ["open" if open_now else ago(session.get("last_active"))]
    if count:
        parts.append(f"{count} task" if count == 1 else f"{count} tasks")
    if not session.get("available", True):
        parts.append("gone")
    return " · ".join(part for part in parts if part)


def is_busy(data: dict | None) -> bool:
    """Whether to poll quickly: something is (or may soon be) moving."""
    if not data:
        return False
    return (any(is_running(t) for t in data.get("tasks") or [])
            or any(w.get("state") == "running" or w.get("queued") for w in data.get("workers") or []))


def transitions(prev: dict | None, new: dict | None) -> list[dict]:
    """Events worth telling the user about between two snapshots. The first snapshot is silent."""
    if not prev or not new:
        return []
    before = {t["id"]: t for t in prev.get("tasks") or []}
    out = []
    for t in new.get("tasks") or []:
        old = before.get(t["id"])
        if not old:
            continue
        label = task_label(t)
        if t["status"] == "committed" and old["status"] != "committed":
            commit = f" ({t['commit'][:7]})" if t.get("commit") else ""
            out.append({"level": "info", "task": t["id"], "message": f"{label} committed{commit}"})
        elif t.get("attention") and t["attention"] != old.get("attention"):
            why = {
                "failed": "stopped after both workers failed",
                "review limit reached": "reached the review round limit",
                "plan problem": "needs a plan revision (the reviewer found a problem in the plan)",
            }.get(t["attention"], "reached the review round limit")
            out.append({"level": "warning", "task": t["id"],
                        "message": f"{label} {why}; the planner is waiting for you in the chat"})
        elif t["status"] == "approved" and old["status"] != "approved":
            out.append({"level": "status", "task": t["id"],
                        "message": f"{label}: approved by the reviewer in round {t.get('round')}; "
                                   "the planner commits next"})
        elif (t["status"] == "awaiting_review" and old["status"] != "awaiting_review"
              and (new.get("reviewer", "orchestrator") == "orchestrator")):
            out.append({"level": "status", "task": t["id"],
                        "message": f"{label}: round {t.get('round')} finished; the planner is reviewing"})
    return out


# -- rows the dashboard draws ---------------------------------------------------

@dataclass
class Row:
    id: str
    kind: str                 # header | worker | activity | session | stask | task | file | note
    text: str
    detail: str = ""
    style: str = "normal"     # normal | header | running | ok | warn | dim
    indent: int = 0
    ref: dict = field(default_factory=dict)
    task: str | None = None   # task id for session task, task and file rows

    @property
    def selectable(self) -> bool:
        return self.kind in ("planner", "reviewer", "review_rounds", "sandbox", "worker",
                             "add_worker", "session", "stask", "task", "file")


def _activity_row(name: str, activity: dict | None) -> Row | None:
    """The non-selectable `↳ last action` line under a running worker (and the reviewer)."""
    if not isinstance(activity, dict) or not activity.get("last_action"):
        return None
    quiet = activity.get("quiet")
    try:
        quiet = max(0.0, float(quiet or 0))
    except (TypeError, ValueError):
        quiet = 0.0
    style = "warn" if quiet >= QUIET_WARN_SECONDS else "dim"
    return Row(f"activity:{name}", "activity", f"↳ {activity['last_action']}",
               f"{duration(quiet)} ago", style, 3)


def visible_sessions(all_sessions: list[dict], keep: int = 5) -> tuple[list[dict], int]:
    """The newest `keep` chat sessions plus the one that is open now, and how many are left out."""
    known = list(all_sessions or [])
    shown = known[:max(0, keep)]
    current = next((s for s in known if s.get("current")), None)
    if current and all(s is not current for s in shown):
        shown.append(current)
    return shown, max(0, len(known) - len(shown))


def rows(data: dict | None, expanded: set[str] | frozenset = frozenset(), keep_finished: int = 10,
         keep_sessions: int = 5) -> list[Row]:
    """The flat list shown in the dashboard: the planner, the reviewer and the workers, then
    chat sessions, then tasks (with the files and the tasks of the expanded ones)."""
    if not data:
        return []
    out = [Row("header:planner", "header", "PLANNER", style="header")]
    planner = data.get("planner") or {}
    out.append(Row("planner", "planner", "planner", planner_summary(planner), "normal", 1, planner))

    review = data.get("review") if isinstance(data.get("review"), dict) else {}
    review_ref = dict(review)
    review_ref["reviewer"] = data.get("reviewer") or "orchestrator"
    review_ref.setdefault("planner_reviews", review_ref["reviewer"] == "orchestrator")
    style = "normal"
    if not review_ref["planner_reviews"]:
        state = review_ref.get("state")
        style = "running" if state == "running" else ("dim" if state == "stopped" else "normal")
        if quiet_age(review_ref) is not None:
            style = "warn"
    out.append(Row("header:reviewer", "header", "REVIEWER", style="header"))
    out.append(Row("reviewer", "reviewer", "reviewer", reviewer_summary(data), style, 1, review_ref))
    extra = _activity_row("reviewer", review_ref.get("activity"))
    if extra:
        out.append(extra)
    rounds = data.get("flow", {}).get("max_review_rounds", 3)
    out.append(Row("review_rounds", "review_rounds", "review rounds", f"max {rounds} per task",
                   "normal", 1, {"max_review_rounds": rounds}))

    out.append(Row("header:workers", "header", "WORKERS", style="header"))
    for w in data.get("workers") or []:
        style = "running" if w.get("state") == "running" else ("dim" if w.get("state") == "stopped" else "normal")
        if quiet_age(w) is not None:
            style = "warn"
        out.append(Row(f"worker:{w['name']}", "worker", w["name"], worker_summary(w), style, 1, w))
        extra = _activity_row(w["name"], w.get("activity"))
        if extra:
            out.append(extra)
    sandbox = data.get("sandbox") or {}
    mode = sandbox.get("mode", "off")
    if mode == "on":
        if sandbox.get("bwrap"):
            summary, style = "on", "normal"
        else:
            summary, style = "on · bwrap missing", "warn"
    else:
        summary, style = "off", "dim"
    out.append(Row("sandbox", "sandbox", "sandbox", summary, style, 1, sandbox))
    out.append(Row("add_worker", "add_worker", "+ add worker", style="dim", indent=1))

    out.append(Row("header:sessions", "header", "SESSIONS", style="header"))
    all_sessions = data.get("sessions") or []
    if not all_sessions:
        out.append(Row("note:sessions", "note", "none yet: start the chat with aaagent",
                       style="dim", indent=1))
    sessions_shown, more = visible_sessions(all_sessions, keep_sessions)
    tasks_by_id = {t["id"]: t for t in data.get("tasks") or []}
    for s in sessions_shown:
        sid = s["id"]
        key = f"session:{sid}"
        ids = s.get("tasks") or []
        if ids:
            mark = "▾" if key in expanded else "▸"
        else:
            mark = "·"
        style = "ok" if s.get("current") else ("dim" if not s.get("available", True) else "normal")
        out.append(Row(key, "session", f"{mark} {session_label(s)}",
                       session_summary(s, bool(s.get("current"))), style, 1, s))
        if ids and key in expanded:
            for tid in ids:
                t = tasks_by_id.get(tid)
                if t:
                    out.append(Row(f"stask:{sid}:{tid}", "stask", task_label(t), task_summary(t),
                                   task_style(t), 3, t, tid))
    if more:
        out.append(Row("note:sessions-more", "note", f"… {more} more: aaagent sessions",
                       style="dim", indent=1))
    out.append(Row("header:tasks", "header", "TASKS", style="header"))
    shown = visible_tasks(data.get("tasks") or [], keep_finished)
    if not shown:
        out.append(Row("note:empty", "note", "none yet: ask for a change in the chat", style="dim", indent=1))
    for t in shown:
        mark = "▾" if t["id"] in expanded else "▸"
        out.append(Row(f"task:{t['id']}", "task", f"{mark} {task_label(t)}", task_summary(t),
                       task_style(t), 1, t, t["id"]))
        if t["id"] in expanded:
            for f in t.get("files") or []:
                out.append(Row(f"file:{t['id']}:{f['name']}", "file", f["name"], file_summary(t, f),
                               "dim" if f["kind"] == "plan" and not t.get("plan_written") else "normal",
                               3, f, t["id"]))
    return out


# -- text that fits a terminal cell grid ----------------------------------------

def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def clip(text: str, width: int) -> str:
    """Cut text to at most `width` terminal cells, ending in … when something was dropped."""
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        w = char_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def wrap(text: str, width: int) -> list[str]:
    """Break one line into pieces of at most `width` cells, at a space when there is one nearby."""
    if width <= 0:
        return [""]
    pieces = []
    while text_width(text) > width:
        used, cut = 0, 0
        for i, ch in enumerate(text):
            used += char_width(ch)
            if used > width:
                break
            cut = i + 1
        cut = max(cut, 1)
        space = text.rfind(" ", cut // 2, cut + 1)
        if space > 0:
            pieces.append(text[:space])
            text = text[space + 1:]
        else:
            pieces.append(text[:cut])
            text = text[cut:]
    pieces.append(text)
    return pieces


def format_row(row: Row, width: int) -> str:
    """One row as plain text: name on the left, what it is doing on the right."""
    left = " " * row.indent + row.text
    if not row.detail:
        return clip(left, width)
    detail = clip(row.detail, max(8, width // 2))
    room = width - text_width(detail) - 2
    if room < row.indent + 6:
        return clip(left, width)
    left = clip(left, room)
    return left + " " * (width - text_width(left) - text_width(detail)) + detail
