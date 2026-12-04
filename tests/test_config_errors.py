"""Bad user config and bad numeric flow values give friendly errors, not tracebacks."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import cli  # noqa: E402
from aaagent.config import Config, ConfigError  # noqa: E402


class PartialWorkerConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.user_config = Path(self.tmp.name) / "user.toml"
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(self.user_config),
            "AAAGENT_PROJECT": str(self.project),
        })
        self.user_config.write_text('[workers.worker1]\nthinking = "high"\n')

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def test_worker_without_model_raises_config_error(self):
        with self.assertRaises(ConfigError) as caught:
            Config.load(self.project).worker_model("worker1")
        message = str(caught.exception)
        self.assertIn("worker1", message)
        self.assertIn("model", message)

    def test_unknown_worker_still_raises_key_error(self):
        with self.assertRaises(KeyError):
            Config.load(self.project).worker_model("nope")

    def test_cli_reports_the_config_error_without_a_traceback(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["model"])
        self.assertEqual(code, 2)
        self.assertIn("aaagent: config:", err.getvalue())
        self.assertIn("worker1", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class BadFlowNumbersTest(unittest.TestCase):
    def fallback(self, value):
        return Config({"flow": {"fallback_after_failed_reviews": value}}).fallback_after_failed_reviews

    def timeout(self, value):
        return Config({"flow": {"job_timeout_minutes": value}}).job_timeout_seconds

    def test_fallback_bad_values_use_the_default(self):
        for value in ("abc", True, 0):
            with self.subTest(value=value):
                self.assertEqual(self.fallback(value), 2)

    def test_fallback_whole_number_is_honoured(self):
        self.assertEqual(self.fallback(3), 3)

    def test_job_timeout_bad_values_use_the_default(self):
        for value in ("abc", True, -5, 0):
            with self.subTest(value=value):
                self.assertEqual(self.timeout(value), 1800.0)

    def test_job_timeout_minutes_are_converted_to_seconds(self):
        self.assertEqual(self.timeout(10), 600.0)


if __name__ == "__main__":
    unittest.main()
