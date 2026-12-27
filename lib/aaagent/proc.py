"""Portable process discovery.

Linux exposes `/proc`; macOS has no `/proc`, so the process table and per-pid state come
from `ps`, while exact argv and environment come from `KERN_PROCARGS2` via `sysctl`.
Windows uses PowerShell and `Get-CimInstance Win32_Process`. Other systems use `ps` with
no environment.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import compat

_MAX_PROCARGS = 4 * 1024 * 1024
_SYSCTL = None
_SYSCTL_LOADED = False


@dataclass
class Proc:
    pid: int
    ppid: int
    state: str
    argv: list[str]
    environ: dict[str, str]


def _has_proc() -> bool:
    return Path("/proc/self/stat").exists()


# -- Windows command lines ---------------------------------------------------------

def split_windows_command(text: str) -> list[str]:
    """Split a Windows command line as `CommandLineToArgvW` does.

    Whitespace separates arguments outside double quotes. A backslash is literal unless
    it comes immediately before a double quote: `2n` backslashes and a quote give `n`
    backslashes and a quote delimiter; `2n+1` backslashes and a quote give `n`
    backslashes and a literal quote. Inside quotes, a doubled quote is a literal quote.
    """
    args: list[str] = []
    if not text:
        return args
    current: list[str] = []
    in_quotes = False
    have_arg = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t" and not in_quotes:
            if have_arg:
                args.append("".join(current))
                current = []
                have_arg = False
            i += 1
            continue
        if ch == '"':
            if in_quotes and i + 1 < n and text[i + 1] == '"':
                current.append('"')
                i += 2
                have_arg = True
                continue
            in_quotes = not in_quotes
            have_arg = True
            i += 1
            continue
        if ch == "\\":
            start = i
            while i < n and text[i] == "\\":
                i += 1
            count = i - start
            if i < n and text[i] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    i += 1
                else:
                    if in_quotes and i + 1 < n and text[i + 1] == '"':
                        current.append('"')
                        i += 2
                    else:
                        in_quotes = not in_quotes
                        i += 1
            else:
                current.append("\\" * count)
            have_arg = True
            continue
        current.append(ch)
        have_arg = True
        i += 1
    if have_arg:
        args.append("".join(current))
    return args


# -- Windows Win32_Process queries -------------------------------------------------

def _windows_query(filter_pid: int | None = None) -> list[dict] | None:
    """Rows from `Get-CimInstance Win32_Process`, or None on any failure."""
    query = ("[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; "
             + "Get-CimInstance Win32_Process"
             + (f' -Filter "ProcessId={int(filter_pid)}"' if filter_pid is not None else "")
             + " | Select-Object ProcessId,ParentProcessId,CommandLine,Name"
             + " | ConvertTo-Json -Compress")
    try:
        # CREATE_NO_WINDOW gives PowerShell its own hidden console, so setting
        # its output encoding does not change the code page of the user's terminal.
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", query],
            capture_output=True, encoding="utf-8", errors="replace",
            creationflags=compat.CREATE_NO_WINDOW, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    text = (done.stdout or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return None
    return [row for row in data if isinstance(row, dict)]


def _windows_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _windows_argv(row: dict) -> list[str]:
    command = row.get("CommandLine")
    if command:
        return split_windows_command(str(command))
    name = row.get("Name")
    return [str(name)] if name else []


def _windows_proc(row: dict) -> Proc | None:
    pid = _windows_int(row.get("ProcessId"))
    ppid = _windows_int(row.get("ParentProcessId"))
    if pid is None or ppid is None:
        return None
    return Proc(pid, ppid, "R", _windows_argv(row), {})


# -- Linux /proc reads -------------------------------------------------------------

def _proc_stat(pid: int) -> tuple[int, str] | None:
    """(ppid, state) of a pid, or None when it is gone. The comm field may hold spaces and
    parentheses, so the fields start after the LAST `)`."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    end = text.rfind(")")
    if end < 0:
        return None
    parts = text[end + 1:].split()
    if len(parts) < 2:
        return None
    try:
        return int(parts[1]), parts[0]
    except ValueError:
        return None


def _proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _proc_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for part in raw.split(b"\0"):
        if not part:
            continue
        key, sep, value = part.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


# -- ps reads ----------------------------------------------------------------------

def _ps_rows() -> list[tuple[int, int, str, str]] | None:
    try:
        done = subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,stat=,command="],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    rows: list[tuple[int, int, str, str]] = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        state = parts[2][:1]
        command = parts[3] if len(parts) > 3 else ""
        rows.append((pid, ppid, state, command))
    return rows


def _ps_stat(pid: int) -> tuple[int, str] | None:
    try:
        done = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid=,stat="],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[1]:
            continue
        try:
            ppid = int(parts[0])
        except ValueError:
            continue
        return ppid, parts[1][0]
    return None


def _ps_command(pid: int) -> str:
    try:
        done = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    for line in done.stdout.splitlines():
        command = line.strip()
        if command:
            return command
    return ""


def _split_command(command: str) -> list[str]:
    if not command:
        return []
    try:
        return shlex.split(command)
    except ValueError:
        return [command]


# -- macOS KERN_PROCARGS2 ----------------------------------------------------------

def _sysctl_fn():
    global _SYSCTL, _SYSCTL_LOADED
    if not _SYSCTL_LOADED:
        _SYSCTL_LOADED = True
        try:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
            fn = lib.sysctl
            fn.argtypes = [
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            fn.restype = ctypes.c_int
            _SYSCTL = fn
        except Exception:
            _SYSCTL = None
    return _SYSCTL


def _parse_procargs2(raw: bytes) -> tuple[list[str], dict[str, str]] | None:
    """Parse a KERN_PROCARGS2 buffer: argc, exec path, NUL padding, argv, envp."""
    if len(raw) < 4:
        return None
    argc = int.from_bytes(raw[:4], "little")
    if argc > 100000:
        return None
    rest = raw[4:]
    end = rest.find(b"\0")
    if end < 0:
        return [], {}
    rest = rest[end + 1:].lstrip(b"\0")

    argv: list[str] = []
    index = 0
    for _ in range(argc):
        end = rest.find(b"\0", index)
        if end < 0:
            if index < len(rest):
                argv.append(rest[index:].decode("utf-8", "replace"))
            break
        argv.append(rest[index:end].decode("utf-8", "replace"))
        index = end + 1

    env: dict[str, str] = {}
    for part in rest[index:].split(b"\0"):
        if not part:
            continue
        key, sep, value = part.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return argv, env


def _kern_procargs2(pid: int) -> tuple[list[str], dict[str, str]] | None:
    fn = _sysctl_fn()
    if fn is None:
        return None
    try:
        mib = (ctypes.c_int * 3)(1, 49, int(pid))     # CTL_KERN, KERN_PROCARGS2, pid
        size = ctypes.c_size_t(0)
        if fn(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            return None
        if size.value <= 0:
            return None
        for _ in range(5):
            if size.value > _MAX_PROCARGS:
                return None
            buf = ctypes.create_string_buffer(size.value)
            buf_size = ctypes.c_size_t(size.value)
            if fn(mib, 3, buf, ctypes.byref(buf_size), None, 0) == 0:
                return _parse_procargs2(buf.raw[:buf_size.value])
            if ctypes.get_errno() != errno.ENOMEM:
                return None
            size.value = min(size.value * 2, _MAX_PROCARGS + 1)
        return None
    except Exception:
        return None


# -- public reads ------------------------------------------------------------------

def read_stat(pid: int) -> tuple[int, str] | None:
    """(ppid, state first char) of a pid, or None when it is gone/unreadable."""
    if compat.is_windows():
        rows = _windows_query(pid)
        if not rows:
            return None
        for row in rows:
            if _windows_int(row.get("ProcessId")) != int(pid):
                continue
            ppid = _windows_int(row.get("ParentProcessId"))
            if ppid is not None:
                return ppid, "R"
        return None
    if _has_proc():
        return _proc_stat(pid)
    return _ps_stat(pid)


def read_cmdline(pid: int) -> list[str]:
    """The argv of a pid, or [] when it is gone/unreadable."""
    if compat.is_windows():
        rows = _windows_query(pid)
        if not rows:
            return []
        for row in rows:
            if _windows_int(row.get("ProcessId")) == int(pid):
                return _windows_argv(row)
        return []
    if _has_proc():
        return _proc_cmdline(pid)
    if sys.platform == "darwin":
        parsed = _kern_procargs2(pid)
        if parsed is not None and parsed[0]:
            return parsed[0]
    return _split_command(_ps_command(pid))


def read_environ(pid: int) -> dict[str, str]:
    """The environment of a pid, or {} when it is gone/unreadable/unsupported."""
    if compat.is_windows():
        return {}
    if _has_proc():
        return _proc_environ(pid)
    if sys.platform == "darwin":
        parsed = _kern_procargs2(pid)
        if parsed is not None:
            return parsed[1]
    return {}


def process_table() -> tuple[list[Proc], bool]:
    """The live (non-zombie) processes, and whether environ reading is supported."""
    if compat.is_windows():
        rows = _windows_query()
        if rows is None:
            return [], False
        procs: list[Proc] = []
        for row in rows:
            found = _windows_proc(row)
            if found is not None:
                procs.append(found)
        return procs, False
    if _has_proc():
        procs: list[Proc] = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return [], True
        for name in entries:
            if not name.isdigit():
                continue
            pid = int(name)
            stat = _proc_stat(pid)
            if stat is None or stat[1] == "Z":
                continue
            procs.append(Proc(pid, stat[0], stat[1], _proc_cmdline(pid),
                              _proc_environ(pid)))
        return procs, True

    rows = _ps_rows()
    if rows is None:
        return [], sys.platform == "darwin"

    procs = []
    for pid, ppid, state, command in rows:
        if state == "Z":
            continue
        argv = _split_command(command)
        environ: dict[str, str] = {}
        if sys.platform == "darwin":
            parsed = _kern_procargs2(pid)
            if parsed is not None:
                if parsed[0]:
                    argv = parsed[0]
                environ = parsed[1]
        procs.append(Proc(pid, ppid, state, argv, environ))
    return procs, sys.platform == "darwin"
