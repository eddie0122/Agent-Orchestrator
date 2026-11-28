"""`[flow] max_review_rounds`: the CLI, the config writer and the safety checks."""

import io
import json
import os
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import cli, models  # noqa: E402
from aaagent.config import (Config, MAX_REVIEW_ROUNDS, MIN_REVIEW_ROUNDS,  # noqa: E402
                            project_config_path, set_toml_value, user_config_path)
from aaagent.tasks import FlowError  # noqa: E402


class ReviewRoundsTest(unittest.TestCase):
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

    def read_flow(self, path: Path) -> dict:
        with path.open("rb") as fh:
            return tomllib.load(fh).get("flow", {})

    # -- config ---------------------------------------------------------------

    def test_set_toml_value_round_trips_an_int(self):
        set_toml_value(self.user_config, "flow", "max_review_rounds", 5)
        self.assertIn("max_review_rounds = 5\n", self.user_config.read_text())
        self.assertEqual(self.read_flow(self.user_config)["max_review_rounds"], 5)
        self.assertEqual(Config.load(self.project).max_review_rounds, 5)

    def test_config_falls_back_to_three_on_bad_values(self):
        # Written directly: `set_toml_value` cannot write TOML floats such as `inf`.
        for text in ('"abc"', "0", "-1", "inf", "-inf", "nan", "2.5", "true"):
            with self.subTest(text=text):
                self.user_config.write_text(f"[flow]\nmax_review_rounds = {text}\n")
                self.assertEqual(Config.load(self.project).max_review_rounds, 3)

    def test_config_honours_any_whole_number_above_one(self):
        for value in (1, 3, 51, 100):
            with self.subTest(value=value):
                set_toml_value(self.user_config, "flow", "max_review_rounds", value)
                self.assertEqual(Config.load(self.project).max_review_rounds, value)

    # -- models.set_review_rounds ---------------------------------------------

    def test_set_review_rounds_writes_the_user_config(self):
        notes = models.set_review_rounds(self.project, False, "7")
        self.assertEqual(notes[0], f"max review rounds: 7  (saved to {user_config_path()})")
        self.assertEqual(self.read_flow(user_config_path())["max_review_rounds"], 7)
        self.assertEqual(Config.load(self.project).max_review_rounds, 7)
        self.assertEqual(notes[-1], "applies to the next dispatch of every task")

    def test_set_review_rounds_writes_the_project_config_as_an_int(self):
        notes = models.set_review_rounds(self.project, True, 4)
        path = project_config_path(self.project)
        self.assertEqual(notes[0], f"max review rounds: 4  (saved to {path})")
        self.assertEqual(self.read_flow(path)["max_review_rounds"], 4)
        self.assertEqual(Config.load(self.project).max_review_rounds, 4)

    def test_set_review_rounds_rejects_bad_values_without_writing(self):
        for value in ("0", "51", "abc"):
            with self.subTest(value=value):
                with self.assertRaises(FlowError) as caught:
                    models.set_review_rounds(self.project, False, value)
                self.assertIn("whole number from 1 to 50", str(caught.exception))
        self.assertFalse(user_config_path().exists())

    def test_a_project_override_adds_a_note(self):
        models.set_review_rounds(self.project, True, 9)
        notes = models.set_review_rounds(self.project, False, 2)
        self.assertEqual(notes[1], f"note: {project_config_path(self.project)} overrides this; "
                                   "use --project to change it there")
        self.assertEqual(Config.load(self.project).max_review_rounds, 9)

    # -- the CLI --------------------------------------------------------------

    def test_cli_shows_the_current_limit(self):
        code, out, _ = self.run_cli("review-rounds")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "max review rounds: 3")

    def test_cli_sets_the_limit(self):
        code, out, _ = self.run_cli("review-rounds", "5")
        self.assertEqual(code, 0)
        self.assertIn("max review rounds: 5  (saved to", out)
        self.assertEqual(Config.load(self.project).max_review_rounds, 5)

    def test_cli_can_write_the_project_config(self):
        code, _, _ = self.run_cli("review-rounds", "6", "--project")
        self.assertEqual(code, 0)
        self.assertEqual(self.read_flow(project_config_path(self.project))["max_review_rounds"], 6)
        self.assertEqual(Config.load(self.project).max_review_rounds, 6)

    def test_cli_json_reports_the_limit_and_choices(self):
        code, out, _ = self.run_cli("review-rounds", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {
            "max_review_rounds": 3, "min": MIN_REVIEW_ROUNDS, "max": MAX_REVIEW_ROUNDS,
            "choices": list(range(1, 11)),
        })

    def test_cli_rejects_an_out_of_range_limit(self):
        code, out, err = self.run_cli("review-rounds", "0")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("whole number from 1 to 50", err)

    def test_cli_rejects_an_empty_limit(self):
        code, out, err = self.run_cli("review-rounds", "")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("whole number from 1 to 50", err)


if __name__ == "__main__":
    unittest.main()
