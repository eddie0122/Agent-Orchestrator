"""`[workers] sandbox`: turning the worker OS sandbox on and off from the CLI and dashboard."""

import io
import json
import os
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import cli, models, sandbox, status, tui  # noqa: E402
from aaagent.config import (Config, project_config_path, set_toml_value,  # noqa: E402
                            user_config_path)
from aaagent.tasks import FlowError  # noqa: E402


class SandboxToggleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        (self.project / ".aaagent").mkdir(parents=True)
        self.user_config = Path(self.tmp.name) / "user.toml"
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(self.user_config),
            "AAAGENT_PROJECT": str(self.project),
        })

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def run_cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def workers(self, path: Path) -> dict:
        with path.open("rb") as fh:
            return tomllib.load(fh).get("workers", {})

    # -- models.set_sandbox ---------------------------------------------------

    def test_set_sandbox_writes_the_user_config(self):
        notes = models.set_sandbox(self.project, False, "on")
        self.assertEqual(notes[0], f"sandbox (workers and reviewer): on  (saved to {user_config_path()})")
        self.assertEqual(self.workers(user_config_path())["sandbox"], "on")
        self.assertEqual(Config.load(self.project).worker_sandbox, "on")
        self.assertEqual(notes[-1], "applies from each worker's and the reviewer's next job")

    def test_set_sandbox_can_write_the_project_config(self):
        notes = models.set_sandbox(self.project, True, "on")
        path = project_config_path(self.project)
        self.assertEqual(notes[0], f"sandbox (workers and reviewer): on  (saved to {path})")
        self.assertEqual(self.workers(path)["sandbox"], "on")
        self.assertEqual(Config.load(self.project).worker_sandbox, "on")

    def test_values_are_normalized(self):
        for value, mode in (("OFF", "off"), ("true", "on"), (" TRUE ", "on"),
                            ("false", "off"), ("off", "off")):
            with self.subTest(value=value):
                models.set_sandbox(self.project, False, value)
                self.assertEqual(Config.load(self.project).worker_sandbox, mode)

    def test_a_bad_value_is_rejected_without_writing(self):
        with self.assertRaises(FlowError) as caught:
            models.set_sandbox(self.project, False, "maybe")
        self.assertIn(models.SANDBOX_ERROR, str(caught.exception))
        self.assertFalse(user_config_path().exists())

    def test_a_project_override_adds_a_note(self):
        models.set_sandbox(self.project, True, "off")
        notes = models.set_sandbox(self.project, False, "on")
        self.assertIn(f"note: {project_config_path(self.project)} overrides this; "
                      "use --project to change it there", notes)
        self.assertEqual(Config.load(self.project).worker_sandbox, "off")

    def test_turning_on_without_bwrap_warns_on_linux(self):
        with mock.patch.object(sandbox, "is_macos", return_value=False), \
                mock.patch.object(models.shutil, "which", return_value=None):
            notes = models.set_sandbox(self.project, False, "on")
        warning = next(note for note in notes if note.startswith("warning:"))
        self.assertEqual(warning, "warning: bwrap is not installed, so sandboxed jobs will fail: "
                                  "sudo apt-get install bubblewrap socat")

    def test_turning_on_without_bwrap_warns_on_macos(self):
        with mock.patch.object(sandbox, "is_macos", return_value=True), \
                mock.patch.object(models.shutil, "which", return_value=None):
            notes = models.set_sandbox(self.project, False, "on")
        warning = next(note for note in notes if note.startswith("warning:"))
        self.assertIn("warning: bwrap is not installed", warning)
        self.assertIn("Linux-only", warning)
        self.assertIn("aaagent sandbox off", warning)
        self.assertNotIn("apt-get", warning)

    def test_turning_off_does_not_warn_about_bwrap(self):
        with mock.patch.object(models.shutil, "which", return_value=None):
            notes = models.set_sandbox(self.project, False, "off")
        self.assertFalse(any(note.startswith("warning:") for note in notes))

    def test_existing_worker_tables_are_kept(self):
        self.user_config.write_text('[workers.worker1]\nmodel = "sonnet"\n\n'
                                    '[workers.worker2]\nmodel = "opus"\n')
        models.set_sandbox(self.project, False, "on")
        data = tomllib.loads(self.user_config.read_text())
        self.assertEqual(data["workers"]["worker1"]["model"], "sonnet")
        self.assertEqual(data["workers"]["worker2"]["model"], "opus")
        self.assertEqual(data["workers"]["sandbox"], "on")
        self.assertEqual(Config.load(self.project).worker_model("worker1"), "sonnet")

    # -- the CLI --------------------------------------------------------------

    def test_cli_json_reports_the_mode_and_tools(self):
        with mock.patch.object(cli.shutil, "which", return_value="/usr/bin/tool"):
            code, out, _ = self.run_cli("sandbox", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(set(data), {"mode", "bwrap", "socat"})
        self.assertEqual(data["mode"], "off")
        self.assertTrue(data["bwrap"])
        self.assertTrue(data["socat"])

    def test_cli_sets_the_project_config(self):
        with mock.patch.object(models.shutil, "which", return_value="/usr/bin/bwrap"):
            code, out, _ = self.run_cli("sandbox", "on", "--project")
        self.assertEqual(code, 0)
        self.assertIn("sandbox (workers and reviewer): on", out)
        self.assertEqual(self.workers(project_config_path(self.project))["sandbox"], "on")
        self.assertEqual(Config.load(self.project).worker_sandbox, "on")

    def test_cli_shows_the_current_mode(self):
        set_toml_value(user_config_path(), "workers", "sandbox", "on")
        code, out, _ = self.run_cli("sandbox")
        self.assertEqual(code, 0)
        self.assertIn("sandbox (workers and reviewer): on", out)

    def test_cli_text_shows_the_missing_bwrap_hint_on_linux(self):
        set_toml_value(user_config_path(), "workers", "sandbox", "on")
        with mock.patch.object(sandbox, "is_macos", return_value=False), \
                mock.patch.object(cli.shutil, "which", return_value=None):
            code, out, _ = self.run_cli("sandbox")
        self.assertEqual(code, 0)
        self.assertIn("  bwrap: not installed (sudo apt-get install bubblewrap socat)",
                      out.splitlines())

    def test_cli_text_shows_the_missing_bwrap_hint_on_macos(self):
        set_toml_value(user_config_path(), "workers", "sandbox", "on")
        with mock.patch.object(sandbox, "is_macos", return_value=True), \
                mock.patch.object(cli.shutil, "which", return_value=None):
            code, out, _ = self.run_cli("sandbox")
        self.assertEqual(code, 0)
        self.assertIn("bwrap: not installed", out)
        self.assertIn("Linux-only", out)
        self.assertIn("aaagent sandbox off", out)
        self.assertNotIn("apt-get", out)

    # -- status and the dashboard ---------------------------------------------

    def test_status_data_reports_the_sandbox(self):
        cfg = Config({"workers": {"sandbox": "on"}})
        with mock.patch.object(status.shutil, "which", return_value="/usr/bin/bwrap"):
            data = status.status_data(self.project, cfg)
        self.assertEqual(data["sandbox"], {"mode": "on", "bwrap": True})

    def test_the_sandbox_row_sits_right_before_add_worker(self):
        data = {"workers": [], "sandbox": {"mode": "on", "bwrap": False}}
        rows = status.rows(data)
        ids = [row.id for row in rows]
        self.assertEqual(ids[ids.index("sandbox") + 1], "add_worker")
        row = next(row for row in rows if row.id == "sandbox")
        self.assertEqual(row.kind, "sandbox")
        self.assertEqual(row.text, "sandbox")
        self.assertEqual(row.detail, "on · bwrap missing")
        self.assertEqual(row.style, "warn")
        self.assertEqual(row.indent, 1)
        self.assertTrue(row.selectable)

    def test_old_status_data_without_the_key_shows_off(self):
        row = next(row for row in status.rows({"workers": []}) if row.id == "sandbox")
        self.assertEqual(row.detail, "off")
        self.assertEqual(row.style, "dim")
        self.assertEqual(row.ref, {})

    def test_sandbox_key_and_row(self):
        ui = tui.UI()
        rows = status.rows({"workers": [], "sandbox": {"mode": "on", "bwrap": True}})
        self.assertEqual(tui.handle_key(ui, ord("S"), rows), ("sandbox",))
        ui.selected = "sandbox"
        self.assertEqual(tui.handle_key(ui, 10, rows), ("sandbox",))
        self.assertEqual(tui.handle_key(ui, ord("S"), rows), ("sandbox",))


class SandboxActTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.user = Path(self.tmp.name) / "user.toml"
        env = mock.patch.dict(os.environ, {"AAAGENT_USER_CONFIG": str(self.user)})
        env.start()
        self.addCleanup(env.stop)
        self.dash = tui.Dashboard(object(), self.project)
        self.dash.draw = lambda: None

    def test_sandbox_picker_saves_the_chosen_scope(self):
        self.assertTrue(self.dash.act(("sandbox",)))
        picker = self.dash.ui.picker
        self.assertEqual(picker.title, "sandbox (workers and reviewer)")
        self.assertEqual([item[1] for item in picker.items], ["on", "off"])
        self.assertEqual(picker.items[1][2], "current")
        self.assertEqual(picker.action, ("sandbox_pick",))

        self.dash.act(("sandbox_pick", "on"))
        self.assertEqual([item[1] for item in self.dash.ui.picker.items], ["user", "project"])

        with mock.patch.object(models.shutil, "which", return_value="/usr/bin/bwrap"):
            self.dash.act(("sandbox_save", "on", "user"))
        self.assertIn("sandbox (workers and reviewer): on", self.dash.ui.message)
        self.assertEqual(self.dash.data["sandbox"]["mode"], "on")


if __name__ == "__main__":
    unittest.main()
