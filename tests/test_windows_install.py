"""Windows installer scripts (install.ps1, uninstall.ps1): static checks.

The scripts are read statically so these tests run on any platform. When pwsh or
Windows PowerShell is available, both files are also parsed for syntax errors.
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("install.ps1", "uninstall.ps1")


def script(name: str) -> str:
    return (ROOT / name).read_text(encoding="ascii")


def find_powershell():
    for name in ("pwsh", "powershell"):
        path = shutil.which(name)
        if path:
            return path
    return None


class WindowsScriptsStaticTest(unittest.TestCase):
    def test_ascii_only(self):
        # Windows PowerShell 5.1 reads a file without BOM as ANSI, so keep both scripts ASCII.
        for name in SCRIPTS:
            data = (ROOT / name).read_bytes()
            bad = [(i, data[i]) for i in range(len(data)) if data[i] >= 128]
            self.assertFalse(bad, f"{name} has non-ASCII bytes: {bad[:5]}")

    def test_no_setx(self):
        for name in SCRIPTS:
            self.assertIsNone(re.search(r"(?i)\bsetx\b", script(name)), name)

    def test_no_symlinks(self):
        for name in SCRIPTS:
            text = script(name)
            self.assertIsNone(re.search(r"(?i)\bmklink\b", text), name)
            self.assertIsNone(re.search(r"(?i)SymbolicLink", text), name)

    def test_balanced_braces(self):
        for name in SCRIPTS:
            text = script(name)
            self.assertEqual(text.count("{"), text.count("}"), name)

    def test_install_ps1_has_the_launcher_contract(self):
        text = script("install.ps1")
        self.assertIn("aaagent.cmd", text)
        self.assertIn("@echo off", text)
        self.assertIn("@echo off & chcp 65001 >nul", text)
        self.assertIn("-X utf8", text)
        self.assertIn("bin\\aaagent", text)
        self.assertIn("%*", text)
        self.assertIn('`r`n', text)
        self.assertRegex(text, r'"@echo off & chcp 65001 >nul`r`n`"')
        self.assertIn('"$Python`" -X utf8 `"$AaagentScript`" %*', text)

    def test_official_urls(self):
        text = script("install.ps1")
        for url in (
            "https://git-scm.com/download/win",
            "https://opencode.ai/docs/",
            "https://claude.ai/install.ps1",
            "https://antigravity.google/docs/cli/",
        ):
            self.assertIn(url, text)

    def test_native_commands_use_the_continue_helper(self):
        for name in SCRIPTS:
            text = script(name)
            self.assertRegex(text, r"(?i)function\s+Invoke-Native\s*\(\s*\[scriptblock\]\$Block\s*\)")
            self.assertIn("$ErrorActionPreference = 'Continue'", text)
            for line in text.splitlines():
                if "2>$null" in line:
                    self.assertIn("Invoke-Native", line, f"{name}: {line}")
                if "2>&1" in line:
                    self.fail(f"{name} redirects stderr into output: {line}")

    def test_install_ps1_claude_install_runs_in_a_child_and_prepends_path_first(self):
        text = script("install.ps1")
        # The official installer runs in its own powershell.exe, so `exit` cannot end ours.
        self.assertIn(
            "Invoke-Native { & powershell -NoProfile -ExecutionPolicy Bypass -Command "
            "'irm https://claude.ai/install.ps1 | iex' }",
            text,
        )
        self.assertNotIn("Invoke-RestMethod", text)
        claude_step = text.index('Step "Claude Code CLI (orchestrator)"')
        prepend = text.index("Prepend-ProcessPath $BinDir", claude_step)
        first_lookup = text.index("Get-Command claude", claude_step)
        self.assertLess(prepend, first_lookup, "prepend .local\\bin before looking for claude")

    def test_install_ps1_opencode_hint_and_doctor_visibility(self):
        text = script("install.ps1")
        self.assertIn("npm install -g @opencode/cli", text)
        doctor = [line for line in text.splitlines() if "doctor" in line and "Invoke-Native" in line]
        self.assertTrue(doctor, "doctor runs through Invoke-Native")
        for line in doctor:
            self.assertNotIn("2>$null", line)

    def test_python_probe_has_no_double_quotes(self):
        # PowerShell 5.1 does not escape embedded double quotes for native commands.
        text = script("install.ps1")
        match = re.search(r"\$Probe\s*=\s*@\('-c',\s*'([^']*)'\)", text)
        self.assertIsNotNone(match, "Find-Python probe not found")
        probe = match.group(1)
        self.assertNotIn('"', probe)
        self.assertIn("sys.executable", probe)
        self.assertIn("sys.version_info >= (3, 11)", probe)

    def test_install_ps1_covers_the_steps(self):
        text = script("install.ps1")
        self.assertIn("param([switch]$NoVscode)", text)
        self.assertRegex(text, r"(?i)sys\.version_info\s*>=\s*\(3,\s*11\)")
        self.assertIn("python3", text)
        self.assertIn("'py'", text)
        self.assertRegex(text, r"(?i)GetEnvironmentVariable\('Path',\s*'User'\)")
        self.assertRegex(text, r"(?i)SetEnvironmentVariable\('Path',.*'User'\)")
        self.assertIn("UTF8Encoding $false", text)
        self.assertIn("build_vsix.py", text)
        self.assertIn("--install-extension", text)
        self.assertIn("Get-Command code", text)
        self.assertIn("aaagent.cmd", text)
        self.assertRegex(text, r"(?i)doctor")
        self.assertRegex(text, r"(?i)open a new terminal")

    def test_uninstall_ps1_removes_only_its_own_files(self):
        text = script("uninstall.ps1")
        self.assertIn("aaagent.cmd", text)
        self.assertRegex(text, r"(?i)IndexOf\(")
        self.assertRegex(text, r"(?i)ReadAllBytes|ReadAllText")
        self.assertIn("local.aaagent", text)
        self.assertRegex(text, r"(?i)uninstall-extension")
        self.assertRegex(text, r"(?i)PATH")
        self.assertRegex(text, r"(?i)config")
        self.assertRegex(text, r"(?i)logins")


class PowerShellParseTest(unittest.TestCase):
    def test_parse_both_scripts(self):
        exe = find_powershell()
        if not exe:
            self.skipTest("pwsh or powershell is not on PATH")
        for name in SCRIPTS:
            path = str(ROOT / name).replace("'", "''")
            command = (
                "$tokens = $null; $errors = $null; "
                f"[System.Management.Automation.Language.Parser]::ParseFile('{path}', "
                "[ref]$tokens, [ref]$errors) | Out-Null; "
                "if ($errors.Count -gt 0) { "
                "  $errors | ForEach-Object { Write-Error $_.Message }; exit 1 "
                "}"
            )
            result = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, f"{name}: {result.stdout}\n{result.stderr}")


if __name__ == "__main__":
    unittest.main()
