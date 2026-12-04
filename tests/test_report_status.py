"""An implement/fix report must have a valid `status:` in its frontmatter."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import dispatch, tasks  # noqa: E402


class ReportStatusTest(unittest.TestCase):
    """`dispatch._report_error`: the missing-report and invalid-status checks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.task = tasks.Task(self.project, self.project / ".aaagent" / "tasks" / "001-x")
        self.task.path.mkdir(parents=True)

    def error(self, text, rnd=1):
        self.task.report(rnd).write_text(text)
        return dispatch._report_error(self.task, rnd)

    def test_a_missing_report_is_the_missing_report_error(self):
        error = dispatch._report_error(self.task, 1)
        self.assertIn("without writing", error)
        self.assertIn("report-1.md", error)

    def test_each_valid_status_is_accepted(self):
        for status in ("done", "partial", "blocked"):
            with self.subTest(status=status):
                self.assertIsNone(self.error(f"---\nstatus: {status}\n---\n## Summary\nx\n"))

    def test_a_status_is_case_insensitive(self):
        self.assertIsNone(self.error("---\nstatus: Done\n---\n## Summary\nx\n"))

    def test_a_report_without_frontmatter_is_refused(self):
        error = self.error("## Summary\nby worker1\n")
        self.assertIn("status:", error)

    def test_an_unknown_status_is_refused(self):
        error = self.error("---\nstatus: finished\n---\n## Summary\nx\n")
        self.assertIn("status:", error)


if __name__ == "__main__":
    unittest.main()
