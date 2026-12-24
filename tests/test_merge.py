"""`aaagent merge`: merge the last pull request, sync the base and delete the branch.

It is safe to rerun after a partial failure, refuses red or running checks without `--force`,
never deletes a branch whose tip is not the pull request's head, and never overwrites a
diverged base branch.
"""

import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import branching, cli, session, tasks  # noqa: E402
from aaagent.tasks import FlowError  # noqa: E402
from test_branching import RepoCase  # noqa: E402

GH_URL = "https://github.com/example/repo/pull/1"


class MergeCase(RepoCase):
    def setUp(self):
        super().setUp()
        os.environ.update({
            "FAKE_GH_VIEW": "",
            "FAKE_GH_MERGE_CMD": "",
            "FAKE_GH_QUEUE": "",
            "AAAGENT_AGY_BIN": str(Path(self.tmp.name) / "no-agy"),
        })
        self.view = Path(self.tmp.name) / "pr-view.json"

    def write_view(self, *, state="OPEN", isDraft=False, head=None, branch="feat/x",
                   base="main", checks=[]):
        data = {
            "state": state,
            "isDraft": isDraft,
            "headRefOid": head,
            "headRefName": branch,
            "baseRefName": base,
            "statusCheckRollup": checks,
        }
        self.view.write_text(json.dumps(data, indent=2) + "\n")
        os.environ["FAKE_GH_VIEW"] = str(self.view)

    def write_closed(self, branch, base, start_head, head, pr_url=GH_URL, subject="feat: x"):
        record = {
            "branch": branch, "base": base, "start_head": start_head, "mode": "pr",
            "tasks": ["001-x"], "commits": [f"{head[:7]} {subject}"], "closed": tasks.now(),
            "pr_url": pr_url, "pr_error": None,
        }
        directory = branching.batches_dir(self.project)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"20260101-000000-{branch.replace('/', '_')}.json"
        path.write_text(json.dumps(record, indent=2) + "\n")
        return path

    def origin_merge_cmd(self, branch="feat/x", base="main", method="merge"):
        origin = shlex.quote(str(self.origin))
        base_ref = shlex.quote(f"refs/heads/{base}")
        head_ref = shlex.quote(f"refs/heads/{branch}")
        parents = "-p $base -p $src" if method == "merge" else "-p $base"
        return (
            f"base=$(git --git-dir={origin} rev-parse {base_ref}) && "
            f"src=$(git --git-dir={origin} rev-parse {head_ref}) && "
            f"new=$(git --git-dir={origin} commit-tree \"$src^{{tree}}\" {parents} "
            f"-m merged) && "
            f"git --git-dir={origin} update-ref {base_ref} \"$new\""
        )

    def merge_origin(self, branch="feat/x", base="main", method="merge"):
        subprocess.run(self.origin_merge_cmd(branch, base, method), shell=True, check=True)

    def prepare(self, branch="feat/x", filename="x.txt", subject="feat: x", pr_url=GH_URL):
        base_head = self.git("rev-parse", "HEAD").strip()
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-c", branch)
        (self.project / filename).write_text("work\n")
        self.git("add", filename)
        self.git("commit", "-q", "-m", subject)
        head = self.git("rev-parse", "HEAD").strip()
        self.git("push", "-q", "origin", branch)
        self.write_closed(branch, "main", base_head, head, pr_url=pr_url, subject=subject)
        os.environ["FAKE_GH_MERGE_CMD"] = self.origin_merge_cmd(branch)
        return base_head, head

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def local_branches(self):
        out = self.git("branch", "--list", "--format=%(refname:short)")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def origin_sha(self, ref="refs/heads/main"):
        proc = subprocess.run(
            ["git", "--git-dir", str(self.origin), "rev-parse", "--verify", "-q", ref],
            capture_output=True, text=True)
        return proc.stdout.strip() or None

    def merge_calls(self):
        return [call for call in self.calls(self.gh_log) if call[:2] == ["pr", "merge"]]

    def assert_refused(self, pattern, *, method="merge", force=False):
        with self.assertRaisesRegex(FlowError, pattern) as caught:
            branching.merge_pr(self.project, self.cfg, method=method, force=force)
        return str(caught.exception)

    def assert_untouched(self, base_head, branch="feat/x"):
        self.assertIn(branch, self.local_branches())
        self.assertIn(branch, self.origin_branches())
        self.assertEqual(self.git("rev-parse", "main").strip(), base_head)
        self.assertEqual(self.origin_sha(), base_head)
        self.assertEqual(self.merge_calls(), [])
        record = branching.last_closed(self.project)
        if record is not None:
            self.assertFalse(record.get("merged"))


class MergeSuccessTest(MergeCase):
    def test_merge_from_the_base_branch(self):
        base_head, head = self.prepare()
        self.git("switch", "-q", "main")
        self.write_view(head=head, checks=[
            {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED",
             "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": "docs", "status": "COMPLETED",
             "conclusion": "SKIPPED"},
            {"__typename": "StatusContext", "context": "lint", "state": "SUCCESS"},
        ])

        code, out, err = self.run_cli("merge")

        self.assertEqual(code, 0, out + err)
        self.assertIn(f"merged {GH_URL} into main", out)
        self.assertIn("main is up to date with origin/main", out)
        self.assertIn("deleted feat/x (local)", out)
        self.assertIn("deleted feat/x (origin)", out)
        self.assertEqual(self.git("rev-parse", "main").strip(), self.origin_sha())
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())
        call = self.merge_calls()[0]
        self.assertIn("--merge", call)
        self.assertEqual(call[call.index("--match-head-commit") + 1], head)
        self.assertNotIn("--delete-branch", call)
        self.assertNotIn("--admin", call)
        self.assertTrue(branching.last_closed(self.project)["merged"])

    def test_merge_from_the_feature_branch(self):
        base_head, head = self.prepare()
        self.write_view(head=head, checks=None)

        code, out, err = self.run_cli("merge")

        self.assertEqual(code, 0, out + err)
        self.assertIn(f"merged {GH_URL} into main", out)
        self.assertIn("switched back to main", out)
        self.assertIn("main is up to date with origin/main", out)
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")
        self.assertEqual(self.git("rev-parse", "main").strip(), self.origin_sha())
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())
        call = self.merge_calls()[0]
        self.assertIn("--merge", call)
        self.assertEqual(call[call.index("--match-head-commit") + 1], head)
        self.assertNotIn("--delete-branch", call)

    def test_squash_merge_deletes_the_branch_whose_tip_is_not_an_ancestor(self):
        base_head, head = self.prepare()
        tree = self.git("rev-parse", f"{head}^{{tree}}").strip()
        self.write_view(head=head)
        os.environ["FAKE_GH_MERGE_CMD"] = self.origin_merge_cmd(method="squash")

        code, out, err = self.run_cli("merge", "--squash")

        self.assertEqual(code, 0, out + err)
        self.assertIn("deleted feat/x (local)", out)
        self.assertIn("deleted feat/x (origin)", out)
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())
        self.assertEqual(self.git("rev-parse", "main^{tree}").strip(), tree)
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", head, "main"], cwd=self.project)
        self.assertNotEqual(ancestor.returncode, 0, "the branch tip is not an ancestor")
        call = self.merge_calls()[0]
        self.assertIn("--squash", call)
        self.assertNotIn("--merge", call)

    def test_rerun_with_state_merged_skips_the_merge_and_cleans_up(self):
        base_head, head = self.prepare()
        self.merge_origin()
        self.write_view(state="MERGED", head=head)

        code, out, err = self.run_cli("merge")

        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.merge_calls(), [], "no second pr merge call")
        self.assertIn(f"merged {GH_URL} into main", out)
        self.assertIn("main is up to date with origin/main", out)
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())
        self.assertEqual(self.git("rev-parse", "main").strip(), self.origin_sha())

    def test_rerun_when_the_remote_branch_is_already_gone(self):
        base_head, head = self.prepare()
        self.merge_origin()
        self.git("push", "-q", "origin", "--delete", "feat/x")
        self.git("update-ref", "refs/remotes/origin/feat/x", head)
        self.write_view(state="MERGED", head=head)

        code, out, err = self.run_cli("merge")

        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.merge_calls(), [])
        self.assertIn("deleted feat/x (local)", out)
        self.assertNotIn("deleted feat/x (origin)", out)
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())
        stale = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/remotes/origin/feat/x"],
            cwd=self.project)
        self.assertNotEqual(stale.returncode, 0, "the stale remote-tracking ref was dropped")


class MergeRefusalTest(MergeCase):
    def test_refuses_a_failing_check(self):
        base_head, head = self.prepare()
        self.write_view(head=head, checks=[
            {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED",
             "conclusion": "FAILURE"},
            {"__typename": "StatusContext", "context": "lint", "state": "ERROR"},
        ])

        message = self.assert_refused("not green")

        self.assertIn("tests", message)
        self.assertIn("lint", message)
        self.assertIn("ask the user", message)
        self.assertIn("aaagent merge --force", message)
        self.assert_untouched(base_head)

    def test_refuses_a_running_check(self):
        base_head, head = self.prepare()
        self.write_view(head=head, checks=[
            {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS",
             "conclusion": None},
            {"__typename": "StatusContext", "context": "ci/check", "state": "PENDING"},
            {"__typename": "StatusContext", "context": "expected", "state": "EXPECTED"},
        ])

        message = self.assert_refused("not green")

        for name in ("build", "ci/check", "expected"):
            self.assertIn(name, message)
        self.assert_untouched(base_head)

    def test_force_passes_failing_checks(self):
        base_head, head = self.prepare()
        self.write_view(head=head, checks=[
            {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED",
             "conclusion": "FAILURE"},
        ])

        code, out, err = self.run_cli("merge", "--force")

        self.assertEqual(code, 0, out + err)
        self.assertIn(f"merged {GH_URL} into main", out)
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())
        call = self.merge_calls()[0]
        self.assertNotIn("--admin", call)

    def test_refuses_a_draft_even_with_force(self):
        base_head, head = self.prepare()
        self.write_view(head=head, isDraft=True)
        for force in (False, True):
            with self.subTest(force=force):
                self.assert_refused("draft", force=force)
        self.assert_untouched(base_head)

    def test_refuses_a_closed_pull_request_even_with_force(self):
        base_head, head = self.prepare()
        self.write_view(state="CLOSED", head=head)
        for force in (False, True):
            with self.subTest(force=force):
                self.assert_refused("closed without being merged", force=force)
        self.assert_untouched(base_head)

    def test_refuses_an_unpushed_local_commit_even_with_force(self):
        base_head, head = self.prepare()
        (self.project / "local.txt").write_text("local\n")
        self.git("add", "local.txt")
        self.git("commit", "-q", "-m", "local only")
        local_head = self.git("rev-parse", "HEAD").strip()
        self.write_view(head=head)
        for force in (False, True):
            with self.subTest(force=force):
                message = self.assert_refused("not in the pull request", force=force)
                self.assertIn(local_head[:7], message)
                self.assertIn(head[:7], message)
        self.assert_untouched(base_head)

    def test_refuses_an_open_batch_even_with_force(self):
        base_head, head = self.prepare()
        batch_path = branching.batch_file(self.project)
        batch_path.parent.mkdir(parents=True, exist_ok=True)
        batch_path.write_text(json.dumps({
            "branch": "feat/x", "base": "main", "tasks": ["001-x"],
        }) + "\n")
        self.write_view(head=head)
        for force in (False, True):
            with self.subTest(force=force):
                self.assert_refused("run `aaagent pr` first", force=force)
        self.assert_untouched(base_head)

    def test_refuses_an_active_task_even_with_force(self):
        base_head, head = self.prepare()
        task = self.new_task("active work", "x.txt")
        tasks.claim_active(self.project, task)
        self.write_view(head=head)
        try:
            for force in (False, True):
                with self.subTest(force=force):
                    message = self.assert_refused(task.id, force=force)
                    self.assertIn(task.id, message)
        finally:
            tasks.release_active(self.project, task)
        self.assert_untouched(base_head)

    def test_refuses_a_closed_batch_without_a_pull_request_url(self):
        base_head, head = self.prepare(pr_url=None)
        for force in (False, True):
            with self.subTest(force=force):
                self.assert_refused("run `aaagent pr` first", force=force)
        self.assert_untouched(base_head)

    def test_refuses_when_there_is_no_closed_batch(self):
        with self.assertRaisesRegex(FlowError, "no finished branch"):
            branching.merge_pr(self.project, self.cfg)
        self.assertEqual(self.calls(self.gh_log), [])

    def test_refuses_in_no_git_mode(self):
        self.write_mode("none")
        with self.assertRaisesRegex(FlowError, "runs without git"):
            branching.merge_pr(self.project, self.cfg)

    def test_refuses_when_gh_is_missing(self):
        base_head, head = self.prepare()
        self.write_view(head=head)
        os.environ["AAAGENT_GH"] = ""
        with mock.patch.object(branching.shutil, "which", return_value=None):
            self.assert_refused("GitHub CLI")
        self.assert_untouched(base_head)


class MergeQueueAndCleanupTest(MergeCase):
    def test_a_queued_merge_does_no_cleanup_and_exits_1(self):
        base_head, head = self.prepare()
        self.write_view(head=head)
        os.environ["FAKE_GH_QUEUE"] = "1"

        code, out, err = self.run_cli("merge")

        self.assertEqual(code, 1)
        self.assertIn("queued", out)
        self.assertIn("aaagent merge", out)
        self.assertIn("feat/x", self.local_branches())
        self.assertIn("feat/x", self.origin_branches())
        self.assertEqual(self.git("rev-parse", "main").strip(), base_head)
        self.assertFalse(branching.last_closed(self.project).get("merged"))

    def test_uncommitted_tracked_changes_merge_but_keep_both_branches(self):
        base_head, head = self.prepare()
        self.write_view(head=head)
        (self.project / "README.md").write_text("changed\n")

        lines, ok = branching.merge_pr(self.project, self.cfg)

        self.assertFalse(ok)
        self.assertEqual(lines[0], f"merged {GH_URL} into main")
        self.assertTrue(any("stayed on feat/x: uncommitted changes in README.md" in line
                            for line in lines), lines)
        self.assertTrue(any("kept feat/x (local and origin)" in line for line in lines), lines)
        self.assertEqual(self.git("branch", "--show-current").strip(), "feat/x")
        self.assertIn("feat/x", self.local_branches())
        self.assertIn("feat/x", self.origin_branches())
        self.assertTrue(branching.last_closed(self.project)["merged"])

    def test_a_diverged_local_main_is_reported_and_not_overwritten(self):
        base_head, head = self.prepare()
        self.git("switch", "-q", "main")
        (self.project / "local.txt").write_text("local\n")
        self.git("add", "local.txt")
        self.git("commit", "-q", "-m", "local main work")
        local_main = self.git("rev-parse", "main").strip()
        self.write_view(head=head)

        code, out, err = self.run_cli("merge")

        self.assertEqual(code, 1)
        self.assertIn(f"merged {GH_URL} into main", out)
        self.assertIn("could not update main to origin/main", out)
        self.assertEqual(self.git("rev-parse", "main").strip(), local_main)
        self.assertNotEqual(self.origin_sha(), local_main)
        self.assertNotIn("feat/x", self.local_branches())
        self.assertNotIn("feat/x", self.origin_branches())


class MergePromptTest(MergeCase):
    def test_the_orchestrator_prompt_mentions_aaagent_merge(self):
        prompt = session.orchestrator_prompt(self.cfg, self.project)
        self.assertIn("aaagent merge", prompt)
        self.assertIn("`aaagent pr` and `aaagent merge` do the pushing", prompt)
        self.assertIn("aaagent merge", (ROOT / "prompts" / "orchestrator-antigravity.md")
                      .read_text())
        self.assertIn("aaagent merge", (ROOT / "prompts" / "orchestrator-no-git.md")
                      .read_text())

    def test_the_merge_parser_options(self):
        parser = cli.build_parser()
        args = parser.parse_args(["merge", "--squash", "--force"])
        self.assertEqual(args.func, cli.cmd_merge)
        self.assertTrue(args.squash)
        self.assertFalse(args.rebase)
        self.assertTrue(args.force)
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["merge", "--squash", "--rebase"])


if __name__ == "__main__":
    unittest.main()
