"""End-to-end tests for install.sh's assistant selection and login flow.

Every run uses a fresh HOME, a scratch environment and fake CLIs: no network and
no real assistant is ever invoked. POSIX only (bash shebang scripts / pty).
"""

import os
import pty
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "install.sh"

URLS = {
    "https://claude.ai/install.sh": ("claude", ".local/bin"),
    "https://antigravity.google/cli/install.sh": ("agy", ".local/bin"),
    "https://opencode.ai/install": ("opencode", ".opencode/bin"),
}


def fake_binary(name: str, log: Path) -> str:
    """A tiny shell script that logs its arguments and answers CLI probes."""
    header = "#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + shlex.quote(str(log)) + "\n"
    if name == "claude":
        body = """case "$1" in
  --version) echo "claude 2.0.0 (fake)"; exit 0 ;;
  auth)
    case "$2" in
      status) if [ "${FAKE_CLAUDE_LOGGED_IN-0}" = 1 ]; then echo '{"loggedIn": true}'; else echo '{"loggedIn": false}'; fi; exit 0 ;;
      login) exit 0 ;;
    esac ;;
esac
exit 0
"""
    elif name == "agy":
        body = """case "$1" in
  --version) echo "agy 1.6.3 (fake)"; exit 0 ;;
  models) echo "gemini-4-neon-high  Gemini 4 Neon High"; exit 0 ;;
  login)
    case "$2" in
      --status) [ "${FAKE_AGY_LOGGED_IN-0}" = 1 ]; exit $? ;;
      *) exit 0 ;;
    esac ;;
esac
exit 0
"""
    else:  # opencode
        body = """case "$1" in
  --version) echo "1.2.3 (fake)"; exit 0 ;;
  models) echo "opencode-go/deepseek-v4.1-flash"; exit 0 ;;
  auth)
    case "$2" in
      list) if [ "${FAKE_OPENCODE_LOGGED_IN-0}" = 1 ]; then echo "OpenCode Go"; fi; exit 0 ;;
      login) exit 0 ;;
    esac ;;
  reload) exit 0 ;;
esac
exit 0
"""
    return header + body


class InstallShBase(unittest.TestCase):
    TIMEOUT = 60

    def setUp(self):
        if os.name == "nt" or sys.platform == "win32":
            self.skipTest("install.sh needs bash and POSIX pty")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.shim = self.root / "shim"
        self.logs = self.root / "logs"
        for path in (self.home, self.work, self.shim, self.logs):
            path.mkdir()
        self.procs = []
        self.addCleanup(self._kill_procs)

        # The machine's own PATH is replaced, so these must never be real tools.
        self.make_shims()
        self.make_curl()
        self.make_shim("tmux", "#!/bin/sh\necho 'tmux 3.4 (fake)'\n")
        probe = self.shim / "claude-probe"
        probe.write_text(fake_binary("claude", self.logs / "claude-probe.log"))
        probe.chmod(0o755)

    def _kill_procs(self):
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

    def require_system_absent(self, *names):
        for name in names:
            for base in ("/usr/bin", "/bin"):
                if os.path.exists(os.path.join(base, name)):
                    self.skipTest(f"real {name} exists in {base}")

    def env(self, extra=None):
        # Built from scratch: no AAAGENT_* from the caller.
        env = {
            "HOME": str(self.home),
            "USER": "test",
            "LOGNAME": "test",
            "PATH": f"{self.shim}:/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
            "AAAGENT_INSTALL_BREW_DIRS": "",
            # Guard against real macOS fallbacks in library lookups done by
            # init-config and doctor; install.sh itself uses command -v.
            "AAAGENT_AGY_BIN": "/nonexistent/agy",
            "AAAGENT_OPENCODE_BIN": "/nonexistent/opencode",
            "AAAGENT_CLAUDE_BIN": str(self.shim / "claude-probe"),
        }
        if extra:
            env.update(extra)
        return env

    def make_shim(self, name: str, content: str):
        path = self.shim / name
        path.write_text(content)
        path.chmod(0o755)
        return path

    def make_shims(self):
        self.make_shim("python3",
                       f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
        git = shutil.which("git")
        self.assertIsNotNone(git, "git is required to run install.sh")
        self.make_shim("git", f"#!/bin/sh\nexec {shlex.quote(git)} \"$@\"\n")

    def install_fake(self, name: str):
        """Put a pre-installed fake assistant in the shim folder."""
        self.make_shim(name, fake_binary(name, self.logs / f"{name}.log"))

    def make_curl(self, fail_urls=()):
        log = shlex.quote(str(self.logs / "curl.log"))
        lines = [
            "#!/bin/sh",
            f"printf '%s\\n' \"$*\" >> {log}",
            'url=""',
            'for a in "$@"; do case "$a" in http*) url="$a" ;; esac; done',
        ]
        if fail_urls:
            pat = " | ".join(shlex.quote(u) for u in fail_urls)
            lines.append(f'case "$url" in {pat}) exit 1 ;; esac')
        lines.append('case "$url" in')
        for url, (name, subdir) in URLS.items():
            dest = f'"$HOME/{subdir}/{name}"'
            lines += [
                f"  {shlex.quote(url)})",
                f'    mkdir -p "$HOME/{subdir}"',
                "    cat > " + dest + " <<'AAAGENT_FAKE_BIN'",
                fake_binary(name, self.logs / f"{name}.log").rstrip("\n"),
                "AAAGENT_FAKE_BIN",
                f"    chmod +x {dest}",
                "    ;;",
            ]
        lines += [
            "  *) echo 'fake curl: unexpected URL' >&2; exit 1 ;;",
            "esac",
        ]
        self.make_shim("curl", "\n".join(lines) + "\n")

    def args(self, *extra):
        return [str(INSTALL_SH), "--no-tmux", "--no-vscode", *extra]

    def run_install(self, *extra, env_extra=None):
        proc = subprocess.Popen(
            self.args(*extra), cwd=str(self.work), env=self.env(env_extra),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        self.procs.append(proc)
        try:
            out, err = proc.communicate(timeout=self.TIMEOUT)
        except subprocess.TimeoutExpired:
            self.fail("install.sh timed out")
        return proc.returncode, out, err

    def run_install_pty(self, answers, *extra, env_extra=None):
        """Run with a pty for stdin/stdout/stderr; send each answer after its prompt."""
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            self.args(*extra), cwd=str(self.work), env=self.env(env_extra),
            stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True, close_fds=True,
        )
        self.procs.append(proc)
        os.close(slave)
        output = b""
        index = 0
        deadline = time.monotonic() + self.TIMEOUT
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail(f"install.sh timed out; output tail: {output[-2000:]!r}")
                ready, _, _ = select.select([master], [], [], min(0.2, remaining))
                if ready:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output += chunk
                while index < len(answers) and answers[index][0].encode() in output:
                    os.write(master, answers[index][1].encode())
                    index += 1
                if proc.poll() is not None and not ready:
                    break
            code = proc.wait(timeout=5)
        finally:
            os.close(master)
        return code, output.decode("utf-8", "replace"), index

    def log_lines(self, name: str) -> list[str]:
        path = self.logs / f"{name}.log"
        if not path.exists():
            return []
        return [line.strip() for line in path.read_text().splitlines() if line.strip()]

    def curl_urls(self) -> list[str]:
        return [line.split()[-1] for line in self.log_lines("curl") if line.startswith("-fsSL ")]

    def config_data(self) -> dict:
        return tomllib.loads((self.home / ".config/aaagent/config.toml").read_text())


class InstallShSelectionTest(InstallShBase):
    def test_only_selected_assistants_are_installed(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, err = self.run_install("--assistants", "google,opencode")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(set(self.curl_urls()), {
            "https://antigravity.google/cli/install.sh",
            "https://opencode.ai/install",
        })
        self.assertTrue((self.home / ".local/bin/agy").is_file())
        self.assertTrue((self.home / ".opencode/bin/opencode").is_file())
        self.assertFalse((self.home / ".local/bin/claude").exists())
        agents = self.home / ".config/opencode/agents"
        links = list(agents.glob("*.md"))
        self.assertTrue(links)
        self.assertTrue(all(link.is_symlink() and str(ROOT) in os.readlink(link) for link in links))
        self.assertEqual(self.config_data()["orchestrator"]["model"].split("/")[0],
                         "antigravity")

    def test_none_installs_nothing_but_aaagent(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, err = self.run_install("--assistants", "none")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.curl_urls(), [])
        agents = self.home / ".config/opencode/agents"
        self.assertEqual(list(agents.glob("*.md")), [])
        self.assertTrue((self.home / ".local/bin/aaagent").is_symlink())

    def test_equals_flag_and_claude_worker_config(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, err = self.run_install("--assistants=claude")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.curl_urls(), ["https://claude.ai/install.sh"])
        self.assertEqual(self.config_data()["workers"]["worker1"]["model"], "sonnet")

    def test_assistants_list_with_spaces(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, err = self.run_install("--assistants", "google, opencode")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(set(self.curl_urls()), {
            "https://antigravity.google/cli/install.sh",
            "https://opencode.ai/install",
        })
        self.assertFalse((self.home / ".local/bin/claude").exists())

    def test_empty_assistants_values_exit_before_creating_home(self):
        self.require_system_absent("claude", "agy", "opencode")
        for args in (("--assistants=",), ("--assistants", ""),
                     ("--assistants", "--no-login")):
            with self.subTest(args=args):
                code, out, err = self.run_install(*args)
                self.assertEqual(code, 2, out + err)
                self.assertIn("--assistants requires a value", err)
                self.assertEqual(self.curl_urls(), [])
                self.assertEqual(list(self.home.iterdir()), [])

    def test_unknown_assistant_exits_before_creating_home(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, err = self.run_install("--assistants", "bogus")
        self.assertEqual(code, 2, out + err)
        self.assertIn("unknown assistant 'bogus'", err)
        self.assertEqual(self.curl_urls(), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_one_failed_download_does_not_stop_the_others(self):
        self.require_system_absent("claude", "agy", "opencode")
        self.make_curl(fail_urls=("https://antigravity.google/cli/install.sh",))
        code, out, err = self.run_install("--assistants", "all")
        self.assertEqual(code, 0, out + err)
        self.assertIn("warn", out)
        self.assertIn("curl -fsSL https://antigravity.google/cli/install.sh | bash", out)
        self.assertEqual(set(self.curl_urls()), set(URLS))
        self.assertTrue((self.home / ".local/bin/claude").is_file())
        self.assertTrue((self.home / ".opencode/bin/opencode").is_file())
        self.assertFalse((self.home / ".local/bin/agy").exists())

    def test_existing_config_is_kept(self):
        path = self.home / ".config/aaagent/config.toml"
        path.parent.mkdir(parents=True)
        original = b'# my config\n[orchestrator]\nmodel = "opus"\n'
        path.write_bytes(original)
        code, out, err = self.run_install("--assistants", "google,opencode")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("kept existing", out)


class InstallShLoginTest(InstallShBase):
    def test_no_login_prints_manual_commands(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, err = self.run_install("--assistants", "all", "--no-login")
        self.assertEqual(code, 0, out + err)
        for cmd in ("claude auth login", "agy login", "opencode auth login"):
            self.assertIn(cmd, out)
        self.assertNotIn("auth login", self.log_lines("claude"))
        self.assertNotIn("login", self.log_lines("agy"))
        self.assertNotIn("auth login", self.log_lines("opencode"))

    def test_login_prompts_can_be_answered_one_by_one(self):
        self.require_system_absent("claude", "agy", "opencode")
        answers = [
            ("Log in to Claude now?", "n\n"),
            ("Log in to Google now?", "\n"),
            ("Log in to Opencode now?", "n\n"),
        ]
        code, out, sent = self.run_install_pty(answers, "--assistants", "all")
        self.assertEqual(sent, len(answers), out)
        self.assertEqual(code, 0, out)
        self.assertNotIn("auth login", self.log_lines("claude"))
        self.assertIn("login", self.log_lines("agy"))
        self.assertNotIn("auth login", self.log_lines("opencode"))


class InstallShCancellationTest(InstallShBase):
    def test_q_at_checkboxes_leaves_home_empty(self):
        self.require_system_absent("claude", "agy", "opencode")
        code, out, sent = self.run_install_pty([("Select the coding assistants", "q")])
        self.assertEqual(sent, 1, out)
        self.assertEqual(code, 130, out)
        self.assertIn("cancelled; nothing was installed", out)
        self.assertEqual(list(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
