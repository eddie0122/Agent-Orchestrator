"""Operating-system differences: file locks, detached processes, liveness and killing.

Linux and macOS use `fcntl`, process groups and `os.kill`; Windows uses `msvcrt`, the
Win32 API through `ctypes` and `taskkill`. Nothing here imports another aaagent module.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# One byte far past the end of the file: every process locks the same byte, and the
# rest of the file stays free for ordinary writes.
WIN_LOCK_OFFSET = 1 << 30

# Win32 constants, written as literals because `subprocess` lacks the names on POSIX.
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
PROCESS_SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WAIT_TIMEOUT = 0x00000102
ERROR_ACCESS_DENIED = 5

_WIN_REPLACE_TIMEOUT = 2.0
_WIN_REPLACE_SLEEP = 0.05
_WIN_LOCK_RETRY = 0.05

_KERNEL32 = None


def is_windows() -> bool:
    """True on Windows; looked up at call time so tests can patch it."""
    return sys.platform == "win32"


# -- file locks --------------------------------------------------------------------

def _win_lock_held(exc: OSError) -> bool:
    """Whether a `msvcrt.locking` error means another process holds the lock."""
    return exc.errno in (errno.EACCES, errno.EDEADLK)


def lock(fh) -> None:
    """Blocking exclusive lock on `fh`."""
    if not is_windows():
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return
    import msvcrt
    while True:
        os.lseek(fh.fileno(), WIN_LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if not _win_lock_held(exc):
                raise
        time.sleep(_WIN_LOCK_RETRY)


def try_lock(fh) -> None:
    """Exclusive lock on `fh`, raising `BlockingIOError` when another process holds it."""
    if not is_windows():
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    import msvcrt
    os.lseek(fh.fileno(), WIN_LOCK_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if _win_lock_held(exc):
            raise BlockingIOError(exc.errno, "the lock is already held") from None
        raise


def unlock(fh) -> None:
    """Release the lock held on `fh`."""
    if not is_windows():
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return
    import msvcrt
    os.lseek(fh.fileno(), WIN_LOCK_OFFSET, os.SEEK_SET)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def locked(fh):
    """Hold `lock(fh)` for the duration of the context."""
    lock(fh)
    try:
        yield fh
    finally:
        unlock(fh)


# -- child processes ---------------------------------------------------------------

def detached_kwargs() -> dict:
    """`subprocess.Popen` keyword arguments that detach a child from the caller."""
    if is_windows():
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
    return {"start_new_session": True}


# An npm `.cmd` shim quotes `"%dp0%\..."` or `"%~dp0\..."` for its real target.
_NPM_SHIM_TARGET = re.compile(r'"%~?dp0%?[\\/]([^"]+)"', re.IGNORECASE)


def resolve_argv(argv) -> list[str]:
    """The real argv of `argv` on Windows; unchanged on POSIX.

    `npm install -g @opencode/cli` installs an `opencode.cmd` shim. `subprocess` cannot find
    `opencode` without the extension, and a `.cmd` runs through cmd.exe, which cuts multi-line
    prompts at the first newline and expands `%`. Run the shim's real target directly instead.
    """
    args = list(argv)
    if not is_windows() or not args:
        return args
    resolved = shutil.which(args[0]) or args[0]
    rest = args[1:]
    if not resolved.lower().endswith((".cmd", ".bat")):
        return [resolved, *rest]
    shim = Path(resolved)
    try:
        text = shim.read_text(errors="replace")
    except OSError:
        return [resolved, *rest]
    target = None
    for match in _NPM_SHIM_TARGET.finditer(text):
        candidate = match.group(1)
        if os.path.basename(candidate.replace("\\", "/")).lower() == "node.exe":
            continue
        target = candidate
    if target is None:
        return [resolved, *rest]
    target = str(shim.parent / target.replace("\\", "/"))
    if target.lower().endswith(".exe"):
        return [target, *rest]
    node = shim.parent / "node.exe"
    if not node.is_file():
        found = shutil.which("node")
        node = Path(found) if found else None
    if node is None:
        return [resolved, *rest]
    return [str(node), target, *rest]


def under(path: str, folder: str) -> str | None:
    """The part of `path` below `folder`, or None when `path` is not below it.

    On Windows both `/` and `\\` count as separators and the comparison ignores case.
    """
    raw_path, raw_folder = str(path), str(folder)
    if is_windows():
        norm_path = raw_path.replace("\\", "/").lower()
        norm_folder = raw_folder.replace("\\", "/").lower()
    else:
        norm_path, norm_folder = raw_path, raw_folder
    norm_path, norm_folder = norm_path.rstrip("/"), norm_folder.rstrip("/")
    if not norm_folder:
        return raw_path.lstrip("/\\") if norm_path.startswith("/") else None
    if norm_path == norm_folder:
        return ""
    if not norm_path.startswith(norm_folder + "/"):
        return None
    return raw_path[len(raw_folder.rstrip("/\\")):].lstrip("/\\")


# -- liveness and killing ----------------------------------------------------------

def _last_error() -> int:
    import ctypes
    return ctypes.get_last_error()


def _win32_kernel32():
    """Lazily load the kernel32 functions with pointer-sized HANDLE signatures."""
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes
        lib = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = lib.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        wait = lib.WaitForSingleObject
        wait.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        wait.restype = ctypes.c_uint32
        close_handle = lib.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        _KERNEL32 = (open_process, wait, close_handle)
    return _KERNEL32


def pid_alive(pid: int) -> bool:
    """Whether `pid` names a live process."""
    if pid <= 0:
        return False
    if is_windows():
        open_process, wait, close_handle = _win32_kernel32()
        handle = open_process(
            PROCESS_SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            return _last_error() == ERROR_ACCESS_DENIED
        try:
            return wait(handle, 0) == WAIT_TIMEOUT
        finally:
            close_handle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int, force: bool = False) -> None:
    """Kill `pid` and its children; a process that is already gone is fine."""
    if is_windows():
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        # A process group whose leader was already reaped can raise EPERM on macOS.
        pass


def replace(src, dst) -> None:
    """`os.replace`; on Windows retry `PermissionError` for up to two seconds."""
    if not is_windows():
        os.replace(src, dst)
        return
    deadline = time.monotonic() + _WIN_REPLACE_TIMEOUT
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(_WIN_REPLACE_SLEEP)
