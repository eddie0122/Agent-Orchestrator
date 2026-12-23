"""Worker daemon and the file queue it reads.

    .aaagent/queue/<worker>/<job>.json          pending job
    .aaagent/queue/<worker>/<job>.running.json  claimed by the daemon
    .aaagent/results/<job>.json                 finished job
    .aaagent/workers/<worker>.pid               daemon pid
"""

from __future__ import annotations

import _thread
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import backends, compat, gitutil, sandbox
from .backends import BOLD, DIM, GREEN, RED, RESET, color_enabled, paint
from .config import REVIEWER, Config, infer_backend

POLL_SECONDS = 1.0


def poll_seconds(default: float | None = None) -> float:
    """How long a polling loop sleeps: `default` (POLL_SECONDS when None).

    AAAGENT_POLL_SECONDS, a positive number, overrides it (the tests set it low). Anything
    else (unset, empty, not a number, 0 or negative) means the default.
    """
    fallback = POLL_SECONDS if default is None else default
    raw = os.environ.get("AAAGENT_POLL_SECONDS", "")
    try:
        value = float(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


# How often an idle daemon looks whether aaagent's own code changed (it then restarts itself).
RELOAD_CHECK_SECONDS = 5.0
# How often an idle daemon looks whether its project's .aaagent folder still exists (it then
# stops: nothing is left to poll or clean up).
PROJECT_CHECK_SECONDS = 5.0


def project_check_seconds() -> float:
    """How often an idle daemon checks that its project still has a .aaagent folder.

    PROJECT_CHECK_SECONDS, but never more than four polls apart and at least 0.05 s. A test
    that sets AAAGENT_POLL_SECONDS low therefore gets a fast check without another setting.
    """
    return min(PROJECT_CHECK_SECONDS, max(poll_seconds() * 4, 0.05))


# The most review jobs one daemon runs at once ([reviewer] parallel).
MAX_PARALLEL = 8
# One colour per worker, picked by its position in the configured worker list.
COLOR_PALETTE = ["\033[36m", "\033[35m", "\033[33m", "\033[34m", "\033[32m", "\033[91m"]
# The reviewer is not a slot in that list: it keeps a fixed bright yellow.
REVIEWER_COLOR = "\033[93m"


def worker_color(cfg: Config, name: str) -> str:
    """The ANSI colour of a worker's `[name]` tag: its index in the worker list."""
    if name == REVIEWER:
        return REVIEWER_COLOR
    names = cfg.worker_names()
    if name in names:
        return COLOR_PALETTE[names.index(name) % len(COLOR_PALETTE)]
    return COLOR_PALETTE[0]


def slots(cfg: Config, worker: str) -> int:
    """How many jobs this queue runs at once: [reviewer] parallel for the reviewer (1..MAX_PARALLEL,
    default 1; invalid values count as 1), always 1 for workers."""
    if worker != REVIEWER:
        return 1
    section = cfg.data.get("reviewer", {})
    raw = section.get("parallel", 1) if isinstance(section, dict) else 1
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 1
    return min(max(n, 1), MAX_PARALLEL)


# -- paths ------------------------------------------------------------------

def queue_dir(project: Path, worker: str) -> Path:
    return project / ".aaagent" / "queue" / worker


def results_dir(project: Path) -> Path:
    return project / ".aaagent" / "results"


def workers_dir(project: Path) -> Path:
    return project / ".aaagent" / "workers"


def pid_file(project: Path, worker: str) -> Path:
    return workers_dir(project) / f"{worker}.pid"


def stop_file(project: Path, worker: str) -> Path:
    """Where `stop()` asks a Windows daemon to shut itself down cleanly."""
    return workers_dir(project) / f"{worker}.stop"


def log_file(project: Path, worker: str) -> Path:
    return workers_dir(project) / f"{worker}.log"


def result_path(project: Path, job_id: str) -> Path:
    return results_dir(project) / f"{job_id}.json"


def activity_dir(project: Path) -> Path:
    """Where live activity records live (never in a queue dir: pending_jobs globs it)."""
    return workers_dir(project) / "activity"


def activity_file(project: Path, worker: str, job_id: str) -> Path:
    return activity_dir(project) / f"{worker}--{job_id}.json"


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    compat.replace(tmp, path)


# -- liveness ---------------------------------------------------------------

def pid_alive(pid: int) -> bool:
    """Kept as an alias: other modules and tests call `worker.pid_alive`."""
    return compat.pid_alive(pid)


def worker_pid(project: Path, worker: str) -> int | None:
    f = pid_file(project, worker)
    try:
        pid = int(f.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_alive(pid) else None


def start_background(project: Path, worker: str) -> int:
    """Start `aaagent worker <name>` detached, logging to .aaagent/workers/<name>.log.

    The check and the spawn share a lock: two dispatches that start the same worker at
    once must not leave two daemons competing for one pid file.
    """
    workers_dir(project).mkdir(parents=True, exist_ok=True)
    with (workers_dir(project) / f"{worker}.lock").open("a+") as lock:
        with compat.locked(lock):
            existing = worker_pid(project, worker)
            if existing:
                return existing
            aaagent_bin = Path(__file__).resolve().parents[2] / "bin" / "aaagent"
            with log_file(project, worker).open("a") as log:
                proc = subprocess.Popen(
                    [sys.executable, str(aaagent_bin), "worker", worker, "--quiet-wait"],
                    cwd=project, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, **compat.detached_kwargs())
            for _ in range(50):
                if worker_pid(project, worker):
                    break
                time.sleep(0.1)
            return proc.pid


def stop(project: Path, worker: str) -> bool:
    pid = worker_pid(project, worker)
    if not pid:
        return False
    if compat.is_windows():
        # On Windows SIGTERM would TerminateProcess without cleanup: ask the daemon to stop.
        try:
            stop_file(project, worker).write_text(f"{pid}\n")
        except OSError:
            return False
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    return True


def stop_idle(project: Path, names: list[str]) -> tuple[list[str], list[str]]:
    """Stop the daemons with no running or queued job; return (stopped, left running)."""
    stopped, left = [], []
    for name in names:
        if running_job(project, name) or pending_jobs(project, name):
            left.append(name)
        elif stop(project, name):
            stopped.append(name)
    return stopped, left


# -- queue ------------------------------------------------------------------

def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]


def enqueue(project: Path, job: dict) -> dict:
    job = dict(job)
    job.setdefault("id", new_job_id())
    job.setdefault("created", time.time())
    write_json(queue_dir(project, job["worker"]) / f"{job['id']}.json", job)
    return job


def running_job(project: Path, worker: str) -> dict | None:
    jobs = running_jobs(project, worker)
    return jobs[0] if jobs else None


def running_jobs(project: Path, worker: str) -> list[dict]:
    """Every claimed job of a worker: several at once for the parallel reviewer pool."""
    out = []
    for p in queue_dir(project, worker).glob("*.running.json"):
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def read_activity(project: Path, worker: str, job_id: str) -> dict | None:
    """The live activity record of a job, or None when it is missing or half-written."""
    try:
        data = json.loads(activity_file(project, worker, job_id).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pending_jobs(project: Path, worker: str) -> list[Path]:
    q = queue_dir(project, worker)
    return sorted(p for p in q.glob("*.json") if not p.name.endswith(".running.json"))


def claim(project: Path, worker: str) -> tuple[dict, Path] | None:
    for p in pending_jobs(project, worker):
        claimed = p.with_name(p.name[:-5] + ".running.json")
        try:
            p.rename(claimed)
        except FileNotFoundError:
            continue
        return json.loads(claimed.read_text()), claimed
    return None


# -- running one job -------------------------------------------------------

# Backends currently running, so a stopping daemon can kill all of them: job id -> process.
_procs: dict[str, subprocess.Popen] = {}
_procs_lock = threading.Lock()
# Serializes the event lines of concurrent jobs onto stdout.
_out_lock = threading.Lock()


def _register_proc(job_id: str, proc: subprocess.Popen) -> None:
    with _procs_lock:
        _procs[job_id] = proc


def _unregister_proc(job_id: str) -> None:
    with _procs_lock:
        _procs.pop(job_id, None)


def _kill_all() -> None:
    """Kill the process group of every backend still running."""
    with _procs_lock:
        procs = list(_procs.values())
    for proc in procs:
        compat.kill_tree(proc.pid)


class _Prefixed:
    """A file-like view of `out` that prefixes every line with `prefix`.

    Used when several jobs run at once, so their event lines stay readable. Only `write` and
    `flush` are needed: `print(..., file=...)` uses nothing else.
    """

    def __init__(self, out, prefix: str):
        self.out = out
        self.prefix = prefix
        self._at_start = True

    def write(self, text: str) -> int:
        with _out_lock:
            for line in text.splitlines(keepends=True):
                if self._at_start and line.strip("\n"):
                    self.out.write(self.prefix)
                self.out.write(line)
                self._at_start = line.endswith("\n")
        return len(text)

    def flush(self) -> None:
        with _out_lock:
            self.out.flush()


def describe(event: dict, project: Path) -> str | None:
    """One readable line for a JSON event from `opencode run --format json`."""
    return backends.describe("opencode", event, project)


def clean(line: str) -> str:
    """One short action for the live activity record, from a (possibly painted) describe line."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", str(line or ""))
    lines = [part.strip() for part in text.splitlines() if part.strip()]
    if not lines:
        return ""
    action = " ".join(lines[-1].split())
    if action.startswith("» "):
        action = "says: " + action[2:]
    elif action == "»":
        action = "says:"
    return action[:160]


def _current_config(project: Path, cfg: Config) -> Config:
    """The config as it is on disk now; `cfg` when it cannot be read.

    A daemon loads its config once, but sandbox settings must apply from the next job on.
    """
    try:
        return Config.load(project)
    except Exception:  # noqa: BLE001 - a broken config file must not stop a running daemon
        return cfg


def _standalone(cmd: list[str]) -> list[str]:
    """A copy of `cmd` that runs `opencode run --standalone`.

    Without it, `opencode run` hands its tool calls to opencode's shared background
    service, which runs outside bwrap; `--standalone` gives the job a private server
    inside the sandbox. A `--server` command already points at its own server.
    """
    out = list(cmd)
    if "--standalone" in out or "--server" in out:
        return out
    try:
        index = out.index("run")
    except ValueError:
        return out
    out.insert(index + 1, "--standalone")
    return out


def run_job(project: Path, job: dict, cfg: Config, out=sys.stdout) -> dict:
    backend = job.get("backend") or infer_backend(job["model"])
    # A task with its own worktree runs the backend there; its job dict names the directory.
    workdir = Path(job["cwd"]) if job.get("cwd") else project
    # The setting may have changed on disk since the daemon loaded its config, so read it
    # fresh for this job; the rest of the job still runs with the daemon's config.
    sandbox_cfg = _current_config(project, cfg)
    # The commit job runs repository hooks and is already restricted by its permissions,
    # so it is not sandboxed. Antigravity enforces its own sandbox through --settings.
    sandboxed = sandbox_cfg.worker_sandbox == "on" and job.get("phase") != "commit"
    cmd = backends.command(job, cfg, project=project, sandboxed=sandboxed)
    if sandboxed:
        if backend == "claude":
            cmd = backends.with_settings(
                cmd, {"sandbox": sandbox.claude_sandbox(project, workdir, sandbox_cfg)})
        elif backend == "opencode":
            # The background service would run this job's tools outside the sandbox.
            cmd = sandbox.bwrap_argv(
                _standalone(cmd), project=project, workdir=workdir,
                task_id=str(job.get("task") or ""), phase=str(job.get("phase") or ""),
                cfg=sandbox_cfg)
    env = gitutil.git_env(project)
    if job.get("cwd"):
        # The Claude guard hook decides what a worker may edit from AAAGENT_PROJECT.
        env["AAAGENT_PROJECT"] = str(workdir)
    # opencode trusts $PWD over the real cwd, so a worktree job would work in the
    # directory aaagent dispatch was started in.
    env["PWD"] = str(workdir)
    if backend == "claude" and compat.is_windows():
        # Claude Code's PowerShell tool bypasses our Bash(...) deny rules.
        env["CLAUDE_CODE_USE_POWERSHELL_TOOL"] = "0"

    log_path = Path(job["log"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    session, errors, tokens = job.get("session"), [], {"input": 0, "output": 0}
    timed_out = threading.Event()

    with log_path.open("w") as log, open(log_path.with_suffix(".stderr"), "w") as err_log:
        proc = subprocess.Popen(compat.resolve_argv(cmd), cwd=workdir,
                                stdout=subprocess.PIPE, stderr=err_log,
                                stdin=subprocess.DEVNULL, text=True,
                                **compat.detached_kwargs(), env=env)
        _register_proc(job["id"], proc)

        activity_path = activity_file(project, job["worker"], job["id"])
        activity = {"job": job["id"], "worker": job["worker"], "task": job.get("task"),
                    "phase": job.get("phase"), "round": job.get("round"), "started": started,
                    "last_event": started, "last_action": "starting", "steps": 0,
                    "tokens": {"input": 0, "output": 0}}
        # Both the event loop and the trailing-edge flusher touch the record and the file.
        # One lock per job keeps them from racing (and write_json's temp name is pid-only).
        activity_lock = threading.Lock()
        last_write = None
        dirty = False
        flush_timer = None
        stopped = False

        def write_activity() -> None:
            """Never let a write error break the job."""
            try:
                write_json(activity_path, activity)
            except OSError:
                pass

        def flush_activity() -> None:
            """Publish the newest record about a second after the last write, even if the
            backend goes quiet, so the UIs never show a stale action or a missing step."""
            nonlocal flush_timer, last_write, dirty
            with activity_lock:
                if stopped or flush_timer is None:
                    return                      # cancelled by a later write or by the cleanup
                flush_timer = None
                if not dirty:
                    return
                last_write = time.time()
                dirty = False
                write_activity()

        def schedule_flush_locked(now: float) -> None:
            """Call with `activity_lock` held."""
            nonlocal flush_timer
            if stopped or flush_timer is not None:
                return
            previous = last_write if last_write is not None else now
            delay = min(1.0, max(0.05, 1.0 - (now - previous)))
            flush_timer = threading.Timer(delay, flush_activity)
            flush_timer.daemon = True
            flush_timer.start()

        def save_activity_locked(now: float, force: bool = False) -> None:
            """At most one write a second; the first is immediate, the last is guaranteed by
            the trailing-edge flush. Call with `activity_lock` held."""
            nonlocal last_write, dirty, flush_timer
            if stopped:
                return
            if not force and last_write is not None and now - last_write < 1.0:
                dirty = True
                schedule_flush_locked(now)
                return
            last_write = now
            dirty = False
            if flush_timer is not None:
                flush_timer.cancel()
                flush_timer = None
            write_activity()

        def update_activity(now: float, line: str | None) -> None:
            """Change the record and decide on a write as one locked operation."""
            with activity_lock:
                activity["last_event"] = now
                activity["tokens"] = dict(tokens)
                if line:
                    activity["steps"] += 1
                    activity["last_action"] = clean(line)
                    activity["last_event"] = now
                save_activity_locked(now)

        with activity_lock:
            save_activity_locked(started, force=True)

        def kill():
            timed_out.set()
            compat.kill_tree(proc.pid)
            if compat.is_windows():
                return  # taskkill /F already killed the tree
            time.sleep(5)
            compat.kill_tree(proc.pid, force=True)

        timer = threading.Timer(float(job.get("timeout", cfg.job_timeout_seconds)), kill)
        timer.daemon = True
        timer.start()
        try:
            for raw in proc.stdout:
                log.write(raw)
                log.flush()
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                now = time.time()
                seen = backends.read_event(backend, event)
                if seen["session"]:
                    session = seen["session"]
                if seen["error"]:
                    errors.append(seen["error"])
                tokens["input"] += seen["input"]
                tokens["output"] += seen["output"]
                line = backends.describe(backend, event, workdir)
                update_activity(now, line)
                if line:
                    print(line, file=out, flush=True)
            code = proc.wait()
        except BaseException:
            try:
                compat.kill_tree(proc.pid)
            except OSError:
                pass  # never mask the original KeyboardInterrupt or exception
            raise
        finally:
            timer.cancel()
            _unregister_proc(job["id"])
            if proc.stdout is not None:
                proc.stdout.close()
            with activity_lock:
                stopped = True
                if flush_timer is not None:
                    flush_timer.cancel()
                    flush_timer = None
                try:
                    activity_path.unlink(missing_ok=True)
                except OSError:
                    pass

    if timed_out.is_set():
        status, error = "timeout", f"killed after {job.get('timeout', cfg.job_timeout_seconds) / 60:.0f} minutes"
    elif code != 0 or errors:
        status, error = "error", "; ".join(errors) or f"{backend} exited with code {code}"
    else:
        status, error = "ok", None
    return {
        "id": job["id"], "task": job["task"], "phase": job["phase"], "round": job["round"],
        "worker": job["worker"], "model": job["model"], "status": status, "error": error,
        "exit_code": code, "session": session, "tokens": tokens, "backend": backend,
        "started": started, "finished": time.time(), "log": job["log"],
    }


# -- daemon -----------------------------------------------------------------

def _run_claimed(project: Path, cfg: Config, worker: str, job: dict, claimed_path: Path,
                 tag: str, out=None, stopping: threading.Event | None = None,
                 result_lock: threading.Lock | None = None) -> dict | None:
    """Run one claimed job: its event lines, its result file, its done line.

    Returns the result, or None when the daemon stopped the job first: with `stopping` set the
    stop handler owns the result file and the claimed file, so the helper writes neither.
    """
    out = sys.stdout if out is None else out
    if stopping is not None and stopping.is_set():
        return None  # the daemon stopped before this job's backend even started
    print(f"{tag} {paint(BOLD, job['phase'])} {job['task']} round {job['round']}"
          f"  ({time.strftime('%H:%M:%S')})", file=out, flush=True)
    try:
        result = run_job(project, job, cfg, out=out)
    except Exception as exc:  # noqa: BLE001 - report any launch failure to the waiter
        result = {"id": job["id"], "task": job["task"], "phase": job["phase"],
                  "round": job["round"], "worker": worker, "model": job["model"],
                  "status": "error", "error": f"could not run {job.get('backend') or 'opencode'}: {exc}",
                  "session": job.get("session"), "started": time.time(),
                  "finished": time.time(), "log": job["log"]}
    lock = result_lock if result_lock is not None else threading.Lock()
    with lock:
        if stopping is not None and stopping.is_set():
            return None
        write_json(result_path(project, job["id"]), result)
        claimed_path.unlink(missing_ok=True)
    mins = (result["finished"] - result["started"]) / 60
    mark = paint(GREEN, "done") if result["status"] == "ok" else paint(RED, result["status"])
    print(f"{tag} {mark} in {mins:.1f} min"
          + (f": {result['error']}" if result.get("error") else ""), file=out, flush=True)
    return result


def _stopped_result(job: dict, worker: str) -> dict:
    """The result of a job the daemon killed while it was running."""
    return {"id": job["id"], "task": job["task"], "phase": job["phase"], "round": job["round"],
            "worker": worker, "model": job["model"], "status": "error",
            "error": "worker was stopped during the job", "session": job.get("session"),
            "started": time.time(), "finished": time.time(), "log": job["log"]}


# -- restarting after a code update -----------------------------------------

def code_fingerprint() -> float:
    """The newest modification time of aaagent's Python files (0.0 when none can be read)."""
    newest = 0.0
    for path in Path(__file__).resolve().parent.glob("*.py"):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def _code_imports() -> bool:
    """Whether aaagent's current code imports cleanly: it may be half-written while it changes."""
    pythonpath = str(Path(__file__).resolve().parents[1])
    existing = os.environ.get("PYTHONPATH")
    if existing:
        pythonpath += os.pathsep + existing
    try:
        done = subprocess.run(
            [sys.executable, "-c", "import aaagent.cli, aaagent.worker"],
            env={**os.environ, "PYTHONPATH": pythonpath},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _restart_if_code_changed(started_with: float, tag: str, last_check: list,
                             project: Path | None = None) -> None:
    """Re-exec the daemon when aaagent's code is newer than `started_with` and imports cleanly.

    `last_check` holds the monotonic time of the last check in element 0, so the files are
    looked at at most once every RELOAD_CHECK_SECONDS, and the newest fingerprint that failed
    the import check in element 1, so a half-written update is reported once. Call this only
    while idle.
    """
    now = time.monotonic()
    if now - last_check[0] < RELOAD_CHECK_SECONDS:
        return
    last_check[0] = now
    fingerprint = code_fingerprint()
    if fingerprint <= started_with:
        return
    if len(last_check) < 2:
        last_check.append(None)
    if last_check[1] == fingerprint:
        return  # this version was already found broken while it was being written
    if not _code_imports():
        last_check[1] = fingerprint
        print(f"{tag} aaagent's code changed but does not import cleanly yet; "
              "staying on the running version", flush=True)
        return
    last_check[1] = None
    print(f"{tag} aaagent was updated; restarting with the new code", flush=True)
    if compat.is_windows():
        # os.execv mangles arguments with spaces and keeps the pid; spawn a replacement instead.
        root = Path(project) if project is not None else Path.cwd()
        own_pid_files: list[Path] = []
        for path in (root / ".aaagent" / "workers").glob("*.pid"):
            try:
                if path.read_text().strip() == str(os.getpid()):
                    own_pid_files.append(path)
                    path.unlink()
            except OSError:
                pass
        try:
            subprocess.Popen(
                [sys.executable, *sys.argv],
                stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.STDOUT,
                **compat.detached_kwargs())
        except OSError as exc:
            for path in own_pid_files:
                try:
                    path.write_text(f"{os.getpid()}\n")
                except OSError:
                    pass
            print(f"{tag} could not restart: {exc}", flush=True)
            return
        raise SystemExit(0)
    try:
        os.execv(sys.executable, [sys.executable, *sys.argv])
    except OSError as exc:
        print(f"{tag} could not restart: {exc}", flush=True)


def _watch_stop_file(project: Path, worker: str) -> None:
    """On Windows, look for our `.stop` file every half second and interrupt the main thread."""
    path = stop_file(project, worker)
    me = str(os.getpid())
    while True:
        time.sleep(0.5)
        try:
            if not path.is_file() or path.read_text().strip() != me:
                continue
            path.unlink(missing_ok=True)
            # interrupt_main FIRST: the main thread may be blocked reading a job's pipe,
            # which only ends when _kill_all() terminates that job.
            _thread.interrupt_main()
            _kill_all()
        except OSError:
            pass


def _project_gone(project: Path, last: list) -> bool:
    """Whether the project's .aaagent folder has disappeared.

    Checked at most once every project_check_seconds(); `last[0]` holds the monotonic time
    of the last check, so a missing folder is noticed within a few polls. A folder that
    cannot be read counts as gone (the daemon has nothing left to do).
    """
    now = time.monotonic()
    if now - last[0] < project_check_seconds():
        return False
    last[0] = now
    try:
        return not (project / ".aaagent").is_dir()
    except OSError:
        return True


def _serve_pool(project: Path, worker: str, cfg: Config, tag: str, n: int,
                once: bool, quiet_wait: bool, started_with: float,
                last_check: list) -> int:
    """The daemon loop for a queue with several slots: up to `n` jobs run at the same time."""
    running: dict[str, tuple[dict, Path, threading.Thread]] = {}
    stopping = threading.Event()
    result_lock = threading.Lock()
    waiting_shown = False
    # When this loop last checked that the project still exists (the 0 marks "check now").
    project_check = [0.0]

    def start(job: dict, claimed_path: Path) -> None:
        prefix = f"  [{str(job.get('task') or '').split('-', 1)[0]}] "
        thread = threading.Thread(
            target=_run_claimed,
            args=(project, cfg, worker, job, claimed_path, tag),
            kwargs={"out": _Prefixed(sys.stdout, prefix), "stopping": stopping,
                    "result_lock": result_lock},
            name=f"{worker}-{job['id']}", daemon=True)
        running[job["id"]] = (job, claimed_path, thread)
        thread.start()

    try:
        while True:
            for job_id, (_, _, thread) in list(running.items()):
                if not thread.is_alive():
                    thread.join()  # already finished: collect it
                    del running[job_id]
            while len(running) < n:
                claimed = claim(project, worker)
                if not claimed:
                    break
                start(*claimed)
            if not running:
                if once:
                    return 0
                if _project_gone(project, project_check):
                    print(f"{tag} the project folder is gone; stopping.", flush=True)
                    return 0
                _restart_if_code_changed(started_with, tag, last_check, project)
                if not waiting_shown and not quiet_wait:
                    print(f"{tag} waiting for a plan…", flush=True)
                waiting_shown = True
            else:
                waiting_shown = False
            # A short sleep: a finished job frees its slot promptly.
            time.sleep(min(0.2, poll_seconds()))
    except KeyboardInterrupt:
        stopping.set()
        _kill_all()
        with result_lock:
            for job, claimed_path, _ in list(running.values()):
                if result_path(project, job["id"]).exists():
                    continue  # the thread finished just before the stop: keep its result
                write_json(result_path(project, job["id"]), _stopped_result(job, worker))
                claimed_path.unlink(missing_ok=True)
        deadline = time.time() + 5
        for _, _, thread in running.values():
            try:
                thread.join(timeout=max(0.0, deadline - time.time()))
            except RuntimeError:  # never started: the interrupt came between claim and start
                pass
        _kill_all()  # a thread that launched its backend just after the first kill
        print(f"\n{tag} stopped.", flush=True)
        return 0


def serve(project: Path, worker: str, once: bool = False, quiet_wait: bool = False) -> int:
    cfg = Config.load(project)
    model = cfg.worker_label(worker)
    other = worker_pid(project, worker)
    if other and other != os.getpid():
        print(f"[{worker}] already running (pid {other}).")
        return 0
    workers_dir(project).mkdir(parents=True, exist_ok=True)
    queue_dir(project, worker).mkdir(parents=True, exist_ok=True)
    pid_file(project, worker).write_text(f"{os.getpid()}\n")

    if compat.is_windows():
        signal.signal(signal.SIGINT, signal.default_int_handler)
        path = stop_file(project, worker)
        try:
            if path.is_file() and path.read_text().strip() != str(os.getpid()):
                path.unlink()
        except OSError:
            pass
        threading.Thread(target=_watch_stop_file, args=(project, worker),
                         name=f"{worker}-stop", daemon=True).start()
    else:
        def on_term(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, on_term)

    # A job left as .running by a crashed daemon is put back in the queue.
    for stale in queue_dir(project, worker).glob("*.running.json"):
        stale.rename(stale.with_name(stale.name.replace(".running.json", ".json")))
    # Activity files of jobs this daemon ran before it died no longer describe live work.
    for stale in activity_dir(project).glob(f"{worker}--*.json"):
        try:
            stale.unlink()
        except OSError:
            pass

    tag = paint(BOLD + worker_color(cfg, worker), f"[{worker}]")
    n = slots(cfg, worker)
    print(f"{tag} {model}" + (f" ({n} at a time)" if n > 1 else ""), flush=True)
    waiting_shown = False
    started_with = code_fingerprint()
    last_check = [time.monotonic(), None]
    # When this loop last checked that the project still exists (the 0 marks "check now").
    project_check = [0.0]
    job = claimed_path = None
    try:
        if n > 1:
            return _serve_pool(project, worker, cfg, tag, n, once, quiet_wait,
                               started_with, last_check)
        while True:
            claimed = claim(project, worker)
            if not claimed:
                if once:
                    return 0
                if _project_gone(project, project_check):
                    print(f"{tag} the project folder is gone; stopping.", flush=True)
                    return 0
                _restart_if_code_changed(started_with, tag, last_check, project)
                if not waiting_shown and not quiet_wait:
                    print(f"{tag} waiting for a plan…", flush=True)
                waiting_shown = True
                time.sleep(poll_seconds())
                continue
            waiting_shown = False
            job, claimed_path = claimed
            _run_claimed(project, cfg, worker, job, claimed_path, tag)
            job = claimed_path = None
    except KeyboardInterrupt:
        if job is not None:
            write_json(result_path(project, job["id"]), _stopped_result(job, worker))
            claimed_path.unlink(missing_ok=True)
        print(f"\n{tag} stopped.")
        return 0
    finally:
        f = pid_file(project, worker)
        if f.is_file() and f.read_text().strip() == str(os.getpid()):
            f.unlink()
        if compat.is_windows():
            s = stop_file(project, worker)
            try:
                if s.is_file() and s.read_text().strip() == str(os.getpid()):
                    s.unlink()
            except OSError:
                pass
