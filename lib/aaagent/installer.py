"""Installer helpers: pick coding assistants and write a first user config.

Run by `install.sh` / `install.ps1` as
`PYTHONPATH=<repo>/lib python3 -m aaagent.installer <command>`.
Standard library only; POSIX- and Windows-only modules are imported lazily inside
the functions that use them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from . import compat, config, models

ASSISTANTS = ("claude", "google", "opencode")
LABELS = {"claude": "Claude", "google": "Google", "opencode": "Opencode"}
DESCRIPTIONS = {"claude": "Claude Code", "google": "Antigravity CLI (agy)",
                "opencode": "OpenCode"}

TITLE = "Select the coding assistants aaagent should set up:"
HELP = "Up/Down move, Space toggle, a all, n none, Enter confirm, q cancel"

AGY_FALLBACK = "antigravity/gemini-4-neon-high"
OPENCODE_FALLBACK = "opencode-go/deepseek-v4.1-flash"

TEMPLATE = (
    "# aaagent user config. Only put overrides here; every option and its default\n"
    "# is listed in config.default.toml in the aaagent folder.\n"
    "#\n"
    "# [orchestrator]\n"
    '# model = "opus"\n'
    "#\n"
    "# [workers.worker1]\n"
    '# model = "opencode-go/deepseek-v4.1-flash"\n'
    "#\n"
    "# [workers.worker2]\n"
    '# model = "opencode-go/glm-5.3-flash"\n'
    "#\n"
    "# [flow]\n"
    '# default_worker = "worker1"\n'
    '# fallback_worker = "worker2"\n'
    "# max_review_rounds = 3\n"
    "# Workers are generic slots; add and remove them with `aaagent workers add|remove`.\n"
)
INSTALLER_NOTE = ("# The installer chose these models for the selected assistants; "
                  "`aaagent model` changes them.")


# -- assistant lists -----------------------------------------------------------

def parse_assistants(text: str | None) -> list[str]:
    """Parse a comma-separated list of assistant names, in the fixed order.

    `all` and `none` are accepted on their own; an empty text is the empty list.
    Raises ValueError naming the first unknown item.
    """
    raw = [item.strip().lower() for item in str(text or "").split(",")]
    items = [item for item in raw if item]
    if not items:
        return []
    if len(items) == 1 and items[0] in ("all", "none"):
        return list(ASSISTANTS) if items[0] == "all" else []
    chosen: set[str] = set()
    for item in items:
        if item not in LABELS:
            raise ValueError(item)
        chosen.add(item)
    return [name for name in ASSISTANTS if name in chosen]


# -- interactive selection -----------------------------------------------------

class Selection:
    """The checkbox state and key handling, independent of any terminal."""

    def __init__(self, installed: list[str]):
        self.installed = [name for name in ASSISTANTS if name in set(installed)]
        self.cursor = 0
        self.checked: set[str] = set(self.installed) if self.installed else {"claude", "opencode"}

    def key(self, name: str) -> str | None:
        """Apply one key name; returns "done", "cancel" or None."""
        count = len(ASSISTANTS)
        if name in ("up", "left", "k", "h"):
            self.cursor = (self.cursor - 1) % count
            return None
        if name in ("down", "right", "j", "l"):
            self.cursor = (self.cursor + 1) % count
            return None
        if name == "space":
            self._toggle(ASSISTANTS[self.cursor])
            return None
        if name in ("1", "2", "3"):
            self._toggle(ASSISTANTS[int(name) - 1])
            return None
        if name == "a":
            self.checked = set(ASSISTANTS)
            return None
        if name == "n":
            self.checked = set()
            return None
        if name == "enter":
            return "done"
        if name in ("q", "ctrl-c"):
            return "cancel"
        return None

    def _toggle(self, name: str) -> None:
        if name in self.checked:
            self.checked.discard(name)
        else:
            self.checked.add(name)

    def result(self) -> list[str]:
        return [name for name in ASSISTANTS if name in self.checked]


def _screen_lines(selection: Selection) -> list[str]:
    lines = [TITLE]
    for index, name in enumerate(ASSISTANTS):
        mark = ">" if index == selection.cursor else " "
        box = "x" if name in selection.checked else " "
        suffix = ", installed" if name in selection.installed else ""
        lines.append(f"{mark} [{box}] {LABELS[name]:<10}{DESCRIPTIONS[name]}{suffix}")
    lines.append(HELP)
    return lines


def _draw(stderr, selection: Selection, first: bool) -> None:
    lines = _screen_lines(selection)
    if not first:
        stderr.write(f"\x1b[{len(lines)}A")
    for line in lines:
        stderr.write("\x1b[2K" + line + "\n")
    stderr.flush()


def _posix_keys(fd):
    """Yield key names read from a raw POSIX terminal file descriptor."""
    import select

    def more(timeout: float) -> bytes:
        try:
            ready, _, _ = select.select([fd], [], [], timeout)
        except (OSError, ValueError):
            return b""
        if not ready:
            return b""
        try:
            return os.read(fd, 64)
        except OSError:
            return b""

    arrows = {b"A": "up", b"B": "down", b"C": "right", b"D": "left"}
    buf = b""
    while True:
        if not buf:
            data = more(None)
            if not data:
                return
            buf = data
        byte = buf[:1]
        if byte == b"\x1b":
            while len(buf) < 3 and buf[1:2] in (b"", b"[", b"O"):
                extra = more(0.05)
                if not extra:
                    break
                buf += extra
            if len(buf) >= 3 and buf[1:2] in (b"[", b"O"):
                key = arrows.get(buf[2:3])
                buf = buf[3:]
                if key:
                    yield key
                continue
            buf = buf[1:]
            continue
        buf = buf[1:]
        if byte in (b"\r", b"\n"):
            yield "enter"
        elif byte == b" ":
            yield "space"
        elif byte == b"\x03":
            yield "ctrl-c"
        else:
            yield byte.decode("latin-1")


def _win_keys():
    """Yield key names using the Windows console (`msvcrt.getwch`)."""
    import msvcrt

    arrows = {"H": "up", "P": "down", "K": "left", "M": "right"}
    while True:
        char = msvcrt.getwch()
        if char in ("\x00", "\xe0"):
            code = msvcrt.getwch()
            key = arrows.get(code)
            if key:
                yield key
            continue
        if char == "\x03":
            yield "ctrl-c"
        elif char in ("\r", "\n"):
            yield "enter"
        elif char == " ":
            yield "space"
        else:
            yield char


def _enable_windows_ansi() -> bool:
    """Turn on ANSI escape processing for the stderr console."""
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.GetStdHandle(-12)
    mode = ctypes.c_uint32()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    if not kernel32.SetConsoleMode(handle, mode.value | 0x4):
        return False
    return True


def _run_keys(selection: Selection, stderr, keys):
    """Run the checkbox loop on a key stream; returns (exit_code, result|None)."""
    try:
        _draw(stderr, selection, first=True)
        for key in keys:
            state = selection.key(key)
            if state == "cancel":
                return 130, None
            if state == "done":
                return 0, selection.result()
            _draw(stderr, selection, first=False)
    except KeyboardInterrupt:
        return 130, None
    return 130, None


def _line_selection(selection: Selection, stdin, stderr):
    """Fallback prompt when raw terminal mode or ANSI is unavailable."""
    installed = set(selection.installed)
    prechecked = selection.result()
    print(TITLE, file=stderr)
    for number, name in enumerate(ASSISTANTS, 1):
        suffix = ", installed" if name in installed else ""
        print(f"  {number}. {LABELS[name]} ({DESCRIPTIONS[name]}){suffix}", file=stderr)
    for _ in range(3):
        print("names or numbers separated by commas or spaces "
              "(enter = pre-checked, none = nothing, q = cancel): ",
              end="", file=stderr, flush=True)
        line = stdin.readline()
        if line == "":
            return 130, None
        answer = line.strip().lower()
        if answer == "q":
            return 130, None
        if not answer:
            return 0, prechecked
        if answer == "none":
            return 0, []
        chosen: set[str] = set()
        bad = None
        for token in re.split(r"[,\s]+", answer):
            if not token:
                continue
            if token.isdigit():
                index = int(token)
                if 1 <= index <= len(ASSISTANTS):
                    chosen.add(ASSISTANTS[index - 1])
                else:
                    bad = token
                    break
            elif token in LABELS:
                chosen.add(token)
            else:
                bad = token
                break
        if bad is not None:
            print(f"unknown choice '{bad}'; use 1-{len(ASSISTANTS)} or "
                  f"{', '.join(ASSISTANTS)}", file=stderr)
            continue
        return 0, [name for name in ASSISTANTS if name in chosen]
    return 2, None


def _is_interactive() -> bool:
    """True when stdin and stderr are terminals (stdout is captured by the installer)."""
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except Exception:
        return False


def _interactive_selection(installed: list[str], stdin, stderr):
    """Show the checkboxes (or the line fallback); returns (exit_code, result|None)."""
    selection = Selection(installed)
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return _line_selection(selection, stdin, stderr)
    if compat.is_windows():
        try:
            if not _enable_windows_ansi():
                return _line_selection(selection, stdin, stderr)
            return _run_keys(selection, stderr, _win_keys())
        except Exception:
            return _line_selection(selection, stdin, stderr)
    try:
        import termios
        import tty

        fd = stdin.fileno()
        old = termios.tcgetattr(fd)
    except Exception:
        return _line_selection(selection, stdin, stderr)
    try:
        tty.setcbreak(fd)
    except Exception:
        return _line_selection(selection, stdin, stderr)
    try:
        return _run_keys(selection, stderr, _posix_keys(fd))
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except Exception:
            pass


# -- first user config ---------------------------------------------------------

def choose_antigravity_model(choices: list[str]) -> str:
    if AGY_FALLBACK in choices:
        return AGY_FALLBACK
    highs = [name for name in choices
             if name.startswith("antigravity/gemini-") and name.endswith("-high")]
    if highs:
        return highs[0]
    if choices:
        return choices[0]
    return AGY_FALLBACK


def choose_opencode_model(choices: list[str]) -> str:
    if OPENCODE_FALLBACK in choices:
        return OPENCODE_FALLBACK
    preferred = [name for name in choices if name.startswith("opencode-go/")]
    if preferred:
        return preferred[0]
    return OPENCODE_FALLBACK


def discover_antigravity_model() -> str:
    try:
        choices = list(models.antigravity_choices(config.Config.load(None)))
    except Exception:
        choices = []
    return choose_antigravity_model(choices)


def discover_opencode_model() -> str:
    try:
        choices = list(models.worker_choices(config.Config.load(None)))
    except Exception:
        choices = []
    return choose_opencode_model(choices)


def build_config(assistants: list[str]) -> str:
    """The user config content for the chosen assistants."""
    selected = set(assistants)
    if not selected or ("claude" in selected and "opencode" in selected):
        return TEMPLATE
    orchestrator = None
    workers: list[tuple[str, str]] = []
    if "claude" in selected and "google" in selected:
        workers = [("worker1", discover_antigravity_model()), ("worker2", "sonnet")]
    elif "claude" in selected:
        workers = [("worker1", "sonnet")]
    elif "google" in selected and "opencode" in selected:
        orchestrator = discover_antigravity_model()
    elif "google" in selected:
        agy = discover_antigravity_model()
        orchestrator = agy
        workers = [("worker1", agy)]
    elif "opencode" in selected:
        orchestrator = discover_opencode_model()
    return _render_config(orchestrator, workers)


def _render_config(orchestrator: str | None, workers: list[tuple[str, str]]) -> str:
    lines = [
        "# aaagent user config. Only put overrides here; every option and its default",
        "# is listed in config.default.toml in the aaagent folder.",
        INSTALLER_NOTE,
    ]
    if orchestrator is not None:
        lines += ["", "[orchestrator]", f"model = {json.dumps(orchestrator)}"]
    for name, model in workers:
        lines += ["", f"[workers.{name}]", f"model = {json.dumps(model)}"]
    return "\n".join(lines) + "\n"


def write_config(path: Path, assistants: list[str]) -> None:
    """Write `path` atomically as UTF-8 with `\\n` endings."""
    content = build_config(assistants)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# -- commands ------------------------------------------------------------------

def _parse_list(text: str) -> tuple[list[str] | None, str | None]:
    try:
        return parse_assistants(text), None
    except ValueError as exc:
        return None, f"unknown assistant '{exc}'; choose from " \
                     f"{', '.join(ASSISTANTS)} (or all, none)"


def cmd_select(args) -> int:
    installed, error = _parse_list(args.installed)
    if error:
        print(error, file=sys.stderr)
        return 2
    chosen = None
    if args.assistants is not None:
        chosen, error = _parse_list(args.assistants)
        if error:
            print(error, file=sys.stderr)
            return 2
    if chosen is not None:
        print(",".join(chosen))
        return 0
    if not _is_interactive():
        result = installed if installed else ["claude", "opencode"]
        print(",".join(result))
        return 0
    code, result = _interactive_selection(installed, sys.stdin, sys.stderr)
    if code != 0:
        return code
    print(",".join(result or []))
    return 0


def cmd_init_config(args) -> int:
    path = Path(args.config)
    if os.path.lexists(path):
        print(f"kept existing {path}")
        return 0
    selected = None
    if args.selected and args.selected.strip():
        selected, error = _parse_list(args.selected)
        if error:
            print(error, file=sys.stderr)
            return 2
    installed, error = _parse_list(args.installed)
    if error:
        print(error, file=sys.stderr)
        return 2
    effective = selected if selected is not None else installed
    write_config(path, effective)
    print(f"created {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aaagent.installer")
    sub = parser.add_subparsers(dest="command", required=True)
    select_parser = sub.add_parser("select")
    select_parser.add_argument("--assistants", default=None)
    select_parser.add_argument("--installed", default="")
    init_parser = sub.add_parser("init-config")
    init_parser.add_argument("--config", required=True)
    init_parser.add_argument("--selected", default="")
    init_parser.add_argument("--installed", default="")
    args = parser.parse_args(argv)
    if args.command == "select":
        return cmd_select(args)
    if args.command == "init-config":
        return cmd_init_config(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
