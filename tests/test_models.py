"""`aaagent model`: writing model choices to the config files, and the CLI around it."""

import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import models, status  # noqa: E402
from aaagent.config import (CLAUDE_ALIASES, PLANNER_CHOICES, Config,  # noqa: E402
                            project_config_path, set_toml_value)

FAKE = ROOT / "tests" / "fake_opencode.py"


class TomlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.toml"

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_file(self):
        set_toml_value(self.path, "orchestrator", "model", "sonnet")
        self.assertEqual(self.path.read_text(), '[orchestrator]\nmodel = "sonnet"\n')

    def test_existing_section_replaces_the_key_and_keeps_the_rest(self):
        self.path.write_text('# top\n[orchestrator]\n# the model\nmodel = "opus"  # current\n'
                             'extra_args = []\n\n[flow]\ndefault_worker = "worker1"\n')
        set_toml_value(self.path, "orchestrator", "model", "sonnet")
        text = self.path.read_text()
        data = tomllib.loads(text)
        self.assertEqual(data["orchestrator"]["model"], "sonnet")
        self.assertEqual(data["orchestrator"]["extra_args"], [])
        self.assertEqual(data["flow"]["default_worker"], "worker1")
        self.assertIn("# top", text)
        self.assertIn("# the model", text)
        self.assertIn('model = "sonnet"', text)

    def test_existing_section_without_the_key_inserts_after_it(self):
        self.path.write_text('[orchestrator]\nextra_args = ["--effort", "high"]\n\n'
                             '[flow]\ndefault_worker = "worker1"\n')
        set_toml_value(self.path, "orchestrator", "model", "sonnet")
        data = tomllib.loads(self.path.read_text())
        self.assertEqual(data["orchestrator"]["model"], "sonnet")
        self.assertEqual(data["orchestrator"]["extra_args"], ["--effort", "high"])
        self.assertEqual(data["flow"]["default_worker"], "worker1")
        self.assertLess(self.path.read_text().index('model = "sonnet"'),
                        self.path.read_text().index("[flow]"))

    def test_existing_section_gets_a_new_key(self):
        self.path.write_text('[orchestrator]\nmodel = "opus"\n\n[flow]\ndefault_worker = "x"\n')
        set_toml_value(self.path, "orchestrator", "claude_bin", "/opt/claude")
        data = tomllib.loads(self.path.read_text())
        self.assertEqual(data["orchestrator"], {"model": "opus", "claude_bin": "/opt/claude"})
        self.assertEqual(data["flow"]["default_worker"], "x")

    def test_inline_table_cannot_be_updated(self):
        original = 'workers = { worker1 = { model = "x" } }\n'
        self.path.write_text(original)
        with self.assertRaises(ValueError):
            set_toml_value(self.path, "workers.worker1", "model", "y")
        self.assertEqual(self.path.read_text(), original)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.user_config = Path(self.tmp.name) / "user.toml"
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_OPENCODE_BIN": str(FAKE),
            "AAAGENT_AGY_BIN": str(Path(self.tmp.name) / "no-agy"),  # never a real agy
            "AAAGENT_USER_CONFIG": str(self.user_config),
            "AAAGENT_PROJECT": str(self.project),
            "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        (self.project / "README.md").write_text("hi\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.project, check=True)
        from aaagent import session
        session.init_project(self.project, Config.load(self.project))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def cli(self, *argv) -> tuple[int, str]:
        from aaagent import cli
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue()

    # -- planner -------------------------------------------------------------

    def test_set_planner_in_the_user_config(self):
        code, out = self.cli("model", "planner", "sonnet")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.user_config.is_file())
        self.assertEqual(tomllib.loads(self.user_config.read_text())["orchestrator"]["model"], "sonnet")
        self.assertEqual(Config.load(self.project).planner_model, "sonnet")
        self.assertIn("saved to", out)
        self.assertIn("/model sonnet", out)

    def test_set_planner_in_the_project_config(self):
        code, out = self.cli("model", "planner", "haiku", "--project")
        self.assertEqual(code, 0, out)
        path = project_config_path(self.project)
        self.assertEqual(tomllib.loads(path.read_text())["orchestrator"]["model"], "haiku")
        self.assertFalse(self.user_config.exists())
        self.assertEqual(Config.load(self.project).planner_model, "haiku")

    def test_set_antigravity_planner_and_warn_when_agy_is_missing(self):
        from unittest import mock
        from aaagent import backends
        code, out = self.cli("model", "planner", "antigravity/gemini-4-neon-high")
        self.assertEqual(code, 0, out)
        self.assertIn("applies when the next chat starts", out)
        self.assertNotIn("/model", out)
        self.assertIn("warning", out, "agy is not installed in this test")
        self.assertEqual(Config.load(self.project).planner_backend, "antigravity")
        fake_agy = ROOT / "tests" / "fake_agy.py"
        os.environ["AAAGENT_AGY_BIN"] = str(fake_agy)
        notes = models.set_model(self.project, True, models.PLANNER, "antigravity/gemini-4-neon-high")
        self.assertFalse(any("warning" in n for n in notes))
        self.assertIn("antigravity/gemini-4-neon-high", models.choices(
            Config.load(self.project), models.PLANNER))
        os.environ["AAAGENT_AGY_BIN"] = str(Path(self.tmp.name) / "no-agy")
        with mock.patch.object(backends, "find_agy", return_value=None):
            notes = models.set_model(self.project, True, models.PLANNER,
                                     "antigravity/gemini-4-neon-high")
        self.assertTrue(any("not found" in n for n in notes))

    def test_project_config_overrides_the_user_config(self):
        path = project_config_path(self.project)
        path.write_text('[orchestrator]\nmodel = "haiku"\n')
        code, out = self.cli("model", "planner", "sonnet")
        self.assertEqual(code, 0, out)
        self.assertIn("overrides this", out)
        self.assertEqual(Config.load(self.project).planner_model, "haiku")

    # -- workers -------------------------------------------------------------

    def test_set_worker_model(self):
        code, out = self.cli("model", "worker1", "opencode-go/kimi-k3")
        self.assertEqual(code, 0, out)
        cfg = Config.load(self.project)
        self.assertEqual(cfg.worker_model("worker1"), "opencode-go/kimi-k3")
        self.assertEqual(cfg.worker_model("worker2"), "opencode-go/glm-5.3-flash")
        self.assertIn("next dispatch", out)
        self.assertNotIn("warning", out)

    def test_unknown_target_exits_2(self):
        self.assertEqual(self.cli("model", "nope", "x")[0], 2)

    def test_unknown_model_warns_but_is_saved(self):
        code, out = self.cli("model", "worker1", "opencode-go/nope")
        self.assertEqual(code, 0, out)
        self.assertIn("warning", out)
        self.assertEqual(Config.load(self.project).worker_model("worker1"), "opencode-go/nope")

    # -- listing -------------------------------------------------------------

    def test_json_has_planner_workers_and_choices(self):
        code, out = self.cli("model", "--json")
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data["planner"]["model"], "opus")
        self.assertIn("opus", data["planner"]["choices"])
        self.assertEqual(sorted(data["workers"]), ["worker1", "worker2"])
        self.assertEqual(data["workers"]["worker1"]["model"], "opencode-go/deepseek-v4.1-flash")
        self.assertIn("opencode-go/kimi-k3", data["worker_choices"])

    def test_list_prints_the_choices(self):
        code, out = self.cli("model", "--list", "planner")
        self.assertEqual(code, 0, out)
        opencode = models.worker_choices(Config.load(self.project))
        self.assertIn("opencode-go/deepseek-v4.1-flash", opencode)
        expected = PLANNER_CHOICES + [name for name in opencode if name not in PLANNER_CHOICES]
        self.assertEqual(out.splitlines(), expected)

    def test_planner_choices_include_opencode_models_for_a_claude_planner(self):
        from unittest import mock
        cfg = Config.load(self.project)
        self.assertEqual(cfg.planner_model, "opus")
        with mock.patch.object(models, "worker_choices", return_value=["opencode-go/x"]):
            self.assertEqual(models.choices(cfg, models.PLANNER),
                             PLANNER_CHOICES + ["opencode-go/x"])

    def test_pick_interactive(self):
        cfg = Config.load(self.project)
        printed = []

        def ok_input(answer):
            return lambda prompt: answer

        self.assertEqual(models.pick_interactive(cfg, models.PLANNER, ok_input("2"), printed.append),
                         PLANNER_CHOICES[1])
        self.assertIn(f"  1. {PLANNER_CHOICES[0]}  (current)", printed)
        self.assertEqual(models.pick_interactive(cfg, models.PLANNER, ok_input("claude-opus-5-5"),
                                                 printed.append), "claude-opus-5-5")
        self.assertIsNone(models.pick_interactive(cfg, models.PLANNER, ok_input(""), printed.append))

        answers = iter(["99", "100", "3"])
        self.assertEqual(models.pick_interactive(cfg, models.PLANNER, lambda prompt: next(answers),
                                                 printed.append), PLANNER_CHOICES[2])
        self.assertTrue(any(line.startswith("error:") for line in printed))
        self.assertIsNone(models.pick_interactive(cfg, models.PLANNER,
                                                  lambda prompt: "99", printed.append))

    # -- Claude Code's cached catalog ----------------------------------------

    def catalog_dir(self) -> Path:
        return Path(os.environ["CLAUDE_CONFIG_DIR"]) / "cache" / "model-catalog"

    def write_catalog(self, entries, name="account-hash-cc.json", fetched_at=1000) -> Path:
        self.catalog_dir().mkdir(parents=True, exist_ok=True)
        data = {"version": 2, "fetchedAt": fetched_at, "staleAt": 1,
                "catalog": {"surface": "cc", "config": {"id": "cc", "models": entries}}}
        path = self.catalog_dir() / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    @staticmethod
    def entry(mid, **extra) -> dict:
        return {"id": mid, "name": mid, "section": "main", **extra}

    def test_catalog_models_appear_in_planner_reviewer_and_worker_choices(self):
        self.write_catalog([self.entry("claude-opus-9-9"), self.entry("claude-sonnet-9-9")])
        cfg = Config.load(self.project)
        expected = [*CLAUDE_ALIASES, "claude-opus-9-9", "claude-sonnet-9-9"]
        self.assertEqual(models.claude_choices(), expected)
        self.assertEqual(models.choices(cfg, models.PLANNER)[:len(expected)], expected)
        reviewer = models.choices(cfg, models.REVIEWER)
        self.assertEqual(reviewer[reviewer.index("opus"):], expected)
        worker1 = models.choices(cfg, "worker1")
        self.assertEqual(worker1[worker1.index("opus"):], expected)
        code, out = self.cli("model", "--list", "planner")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.splitlines()[:len(expected)], expected)

    def test_catalog_filters_deprecated_disabled_duplicates_and_bad_ids(self):
        self.write_catalog([
            self.entry("claude-opus-9-9"),
            self.entry("claude-old-1", section="deprecated"),
            self.entry("claude-off-1", disabled=True),
            self.entry("claude-off-2", disabled={}),
            self.entry("claude-on-1", disabled=None),
            self.entry("claude-on-2", disabled=False),
            self.entry("claude-opus-9-9"),
            self.entry(42),
            self.entry("claude-a/b"),
            self.entry("claude-a b"),
            self.entry("-claude-a"),
            self.entry("claude-"),
            {"section": "main"},
            "claude-not-a-dict",
        ])
        self.assertEqual(models.catalog_models(),
                         ["claude-opus-9-9", "claude-on-1", "claude-on-2"])

    def test_catalog_with_highest_fetched_at_wins_regardless_of_name(self):
        self.write_catalog([self.entry("claude-opus-8-8")], name="a-cc.json", fetched_at=2000)
        self.write_catalog([self.entry("claude-opus-9-9")], name="z-cc.json", fetched_at=1000)
        self.assertEqual(models.catalog_models(), ["claude-opus-8-8"])

    def test_missing_non_numeric_or_boolean_fetched_at_counts_as_zero(self):
        self.write_catalog([self.entry("claude-opus-8-8")], name="a-cc.json", fetched_at=1)
        for name, bad in (("b-cc.json", None), ("c-cc.json", "99999"),
                          ("d-cc.json", True), ("e-cc.json", {})):
            self.write_catalog([self.entry("claude-opus-9-9")], name=name, fetched_at=bad)
        path = self.catalog_dir() / "f-cc.json"
        path.write_text(json.dumps({"catalog": {"config": {"models": [
            self.entry("claude-opus-7-7")]}}}), encoding="utf-8")
        self.assertEqual(models.catalog_models(), ["claude-opus-8-8"])

    def test_newer_broken_catalog_does_not_hide_an_older_good_one(self):
        self.write_catalog([self.entry("claude-opus-8-8")], name="a-cc.json", fetched_at=1000)
        bad = self.write_catalog([self.entry("claude-opus-9-9")], name="z-cc.json",
                                 fetched_at=9000)
        bad.write_text("{not json", encoding="utf-8")
        self.assertEqual(models.catalog_models(), ["claude-opus-8-8"])
        empty = self.write_catalog([], name="y-cc.json", fetched_at=8000)
        self.assertEqual(models.catalog_models(), ["claude-opus-8-8"])
        empty.write_text(json.dumps({"catalog": {"config": {"models": [
            "claude-not-a-dict"]}}}), encoding="utf-8")
        self.assertEqual(models.catalog_models(), ["claude-opus-8-8"])

    def test_badges_and_published_files_are_ignored(self):
        self.write_catalog([self.entry("claude-opus-9-9")])
        directory = self.catalog_dir()
        for name in ("account-hash-cc.badges.json", "published-abc.json", "published-floor.json"):
            (directory / name).write_text(json.dumps({
                "fetchedAt": 99999,
                "catalog": {"config": {"models": [self.entry("claude-fake-1-1")]}},
            }), encoding="utf-8")
        self.assertEqual(models.catalog_models(), ["claude-opus-9-9"])

    def test_unusable_catalogs_fall_back_to_planner_choices(self):
        cfg = Config.load(self.project)
        broken = {
            "invalid json": "{not json",
            "not utf-8": b"\xff\xfe",
            "top level list": "[]",
            "bad catalog": json.dumps({"catalog": []}),
            "bad config": json.dumps({"catalog": {"config": "nope"}}),
            "bad models": json.dumps({"catalog": {"config": {"models": {}}}}),
            "only non-dict models": json.dumps({"catalog": {"config": {"models": [1, "x"]}}}),
        }
        for label, content in broken.items():
            with self.subTest(label):
                path = self.write_catalog([self.entry("claude-opus-9-9")])
                if isinstance(content, bytes):
                    path.write_bytes(content)
                else:
                    path.write_text(content, encoding="utf-8")
                self.assertEqual(models.catalog_models(), [])
                self.assertEqual(models.claude_choices(), PLANNER_CHOICES)
                self.assertEqual(models.choices(cfg, models.PLANNER)[:len(PLANNER_CHOICES)],
                                 PLANNER_CHOICES)
                path.unlink()
        with self.subTest("missing directory"):
            self.catalog_dir().rmdir()
            self.assertEqual(models.catalog_models(), [])
            self.assertEqual(models.claude_choices(), PLANNER_CHOICES)

    def test_home_directory_is_used_when_claude_config_dir_is_unset_or_empty(self):
        from unittest import mock
        home = Path(self.tmp.name) / "home"
        directory = home / ".claude" / "cache" / "model-catalog"
        directory.mkdir(parents=True)
        (directory / "acct-cc.json").write_text(json.dumps({
            "fetchedAt": 1000,
            "catalog": {"config": {"models": [self.entry("claude-opus-9-9")]}},
        }), encoding="utf-8")
        for value in (None, ""):
            with self.subTest(claude_config_dir=value):
                if value is None:
                    os.environ.pop("CLAUDE_CONFIG_DIR", None)
                else:
                    os.environ["CLAUDE_CONFIG_DIR"] = value
                with mock.patch.object(Path, "home", return_value=home):
                    self.assertEqual(models.catalog_models(), ["claude-opus-9-9"])

    # -- one chat and status -------------------------------------------------

    def test_model_flag_routes_to_start(self):
        from unittest import mock
        from aaagent import cli, session
        with mock.patch.object(session, "launch", return_value=0) as launch:
            self.assertEqual(cli.main(["--model", "sonnet"]), 0)
        self.assertEqual(launch.call_args.kwargs["model"], "sonnet")

    def test_claude_command_uses_the_chat_model(self):
        from aaagent import session
        cfg = Config.load(self.project)
        cmd = session.claude_command(self.project, cfg, "claude", None, model="haiku")
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")
        cmd = session.claude_command(self.project, cfg, "claude", None)
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")

    def test_status_data_has_the_planner_model(self):
        cfg = Config.load(self.project)
        self.assertEqual(status.status_data(self.project, cfg)["planner"]["model"], "opus")


if __name__ == "__main__":
    unittest.main()
