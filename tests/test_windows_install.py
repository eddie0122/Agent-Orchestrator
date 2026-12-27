"""Windows installer scripts (install.ps1, uninstall.ps1): static checks.

The scripts are read statically so these tests run on any platform. When pwsh or
Windows PowerShell is available, both files are also parsed for syntax errors.
"""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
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
                    self.assertIn("Invoke-Native", line, f"{name}: {line}")

    def test_install_ps1_claude_install_runs_in_a_child_and_prepends_path_first(self):
        text = script("install.ps1")
        # The official installers run in their own powershell.exe, so `exit` cannot end ours.
        for url in ("https://claude.ai/install.ps1", "https://antigravity.google/cli/install.ps1"):
            self.assertIn(
                "Invoke-Native { & powershell -NoProfile -ExecutionPolicy Bypass -Command "
                f"'irm {url} | iex' }}",
                text,
            )
        self.assertNotIn("Invoke-RestMethod", text)
        choose = text.index('Step "choose coding assistants"')
        prepend = text.index("Prepend-ProcessPath $BinDir", choose)
        first_lookup = text.index("Get-Command claude", prepend)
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
        self.assertIn(
            "param(\n  [switch]$NoVscode,\n  [string[]]$Assistants = @(),\n  [switch]$SkipLogin\n)",
            text,
        )
        header = text.split("param(")[0]
        for flag in ("-NoVscode", "-Assistants", "-SkipLogin"):
            self.assertIn(flag, header, f"header documents {flag}")
        total = re.search(r'Bold "\$\(\$script:StepNo\)/(\d+) \$Text"', text)
        self.assertIsNotNone(total, "Step prints the total number of steps")
        self.assertEqual(len(re.findall(r'(?m)^Step "', text)), int(total.group(1)))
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

    def test_install_ps1_assistant_selection_and_login(self):
        text = script("install.ps1")
        # The Python helper does the checkbox selection and writes the first config.
        self.assertIn("function Invoke-Installer", text)
        self.assertIn("aaagent.installer", text)
        self.assertIn("'select'", text)
        self.assertIn("'init-config'", text)
        self.assertIn("$PSBoundParameters.ContainsKey('Assistants')", text)
        self.assertIn("-SkipLogin", text)
        self.assertRegex(text, r"finally\s*\{\s*\$env:PYTHONPATH\s*=\s*\$OldPythonPath")
        # Quoting '@opencode/cli' prevents PowerShell from treating @name as splatting.
        self.assertIn("'@opencode/cli'", text)
        self.assertIn('Step "choose coding assistants"', text)
        self.assertIn('Step "install the selected assistants"', text)
        self.assertIn('Step "log in to the selected assistants"', text)
        self.assertIn('Step "worker agents for opencode"', text)
        self.assertIn('Step "configuration"', text)
        self.assertIn("Read-Host", text)
        self.assertIn('"loggedIn"\\s*:\\s*true', text)
        self.assertIn("Invoke-Native { & agy login --status 2>$null | Out-Null }", text)
        self.assertIn("OpenCode Go", text)
        for message in (
            'Ok "nothing to install"',
            'Ok "claude found"',
            'Ok "agy found"',
            'Ok "opencode found"',
            "'opencode' is not on PATH yet; open a new terminal and run 'opencode auth login'",
        ):
            self.assertIn(message, text)
        for cmd in ("& claude auth login", "& agy login", "& opencode auth login"):
            self.assertRegex(text, rf"(?m)^\s*Invoke-Native \{{ {re.escape(cmd)} \}}\s*$", cmd)

    def test_install_ps1_invoke_installer_passes_one_array_argument(self):
        text = script("install.ps1")
        # Invoke-Installer has a single plain [string[]] parameter: splatting @Array
        # at a call site would bind only the first element and fail on the rest.
        self.assertRegex(text, r"function Invoke-Installer\(\s*\[string\[\]\]\$InstallerArgs\s*\)")
        self.assertNotRegex(text, r"\bInvoke-Installer\s+@")
        calls = re.findall(r"\bInvoke-Installer\s+([^\r\n|]+)", text)
        self.assertEqual(len(calls), 2, "select and init-config both call Invoke-Installer")
        for call in calls:
            self.assertRegex(call, r"^-InstallerArgs \$\w+\s*$", f"bad call: {call}")
        # Inside the function, the array is splatted to the native python command.
        self.assertIn("Invoke-Native { & $Python -X utf8 -m aaagent.installer @InstallerArgs }", text)

    def test_install_ps1_opencode_prepends_npm_dir_after_install(self):
        lines = script("install.ps1").splitlines()
        install = next(i for i, line in enumerate(lines) if "install -g '@opencode/cli'" in line)
        after = lines[install + 1:]
        prepend = next((i for i, line in enumerate(after) if "Prepend-ProcessPath $NpmDir" in line), None)
        self.assertIsNotNone(prepend, "prepend %APPDATA%\\npm after npm install")
        lookup = next((i for i, line in enumerate(after) if "Get-Command opencode" in line), None)
        self.assertIsNotNone(lookup, "look up opencode again after npm install")
        self.assertLess(prepend, lookup, "prepend npm dir before looking up opencode")
        self.assertIn("open a new terminal and run 'opencode auth login'", "\n".join(after))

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


def find_code_cmd(text: str) -> str:
    start = text.index("function Find-CodeCmd")
    end = text.index("\n}\n", start) + len("\n}\n")
    return text[start:end]


class VsixBuildRegressionTest(unittest.TestCase):
    def test_build_uses_explicit_utf8_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "test.vsix"
            result = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "warn_default_encoding",
                    "-W",
                    "error::EncodingWarning",
                    str(ROOT / "vscode" / "build_vsix.py"),
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with zipfile.ZipFile(out) as z:
                self.assertEqual(
                    z.read("extension/package.json"),
                    (ROOT / "vscode" / "package.json").read_bytes(),
                )


class FindCodeCmdRegistryTest(unittest.TestCase):
    def test_find_code_cmd_identical_and_uses_registry(self):
        bodies = {name: find_code_cmd(script(name)) for name in SCRIPTS}
        self.assertEqual(bodies["install.ps1"], bodies["uninstall.ps1"])
        for name, body in bodies.items():
            self.assertIn("CurrentVersion\\Uninstall", body, name)
            self.assertIn("InstallLocation", body, name)

    def test_build_line_does_not_suppress_stderr(self):
        for line in script("install.ps1").splitlines():
            if "$Python $BuildScript" in line:
                self.assertNotIn("2>$null", line)
                self.assertIn("2>&1", line)
                break
        else:
            self.fail("VSCode build line not found")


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
