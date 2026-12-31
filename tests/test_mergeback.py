import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bugpilot import mergeback, repair


def git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(cwd), *args],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(cwd),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.strip()


class MergebackTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-q", "-b", "develop")
        (self.source / "value.txt").write_text("base\n")
        (self.source / "other.txt").write_text("other\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "Baseline")
        self.base = git(self.source, "rev-parse", "HEAD")
        self.work = self.root / "repair"
        git(
            self.source,
            "worktree",
            "add",
            "-q",
            "-b",
            "bugpilot/bug-P0001-1",
            str(self.work),
            "develop",
        )
        (self.work / "value.txt").write_text("fixed\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", "Fix BugPilot ticket")
        self.fix = git(self.work, "rev-parse", "HEAD")
        self.repo = repair.Repo(
            name="alpha",
            source=self.source,
            worktree=self.work,
            branch="develop",
            stack="",
            checks=[],
            guides=[],
            work_branch="refs/heads/bugpilot/bug-P0001-1",
        )

    def test_merged_fixes_follows_all_parents_and_checks_older_commits(self):
        git(self.source, "commit", "--allow-empty", "-qm", "Developer change")
        git(self.source, "merge", "-q", "--no-edit", self.fix)
        tip = git(self.source, "rev-parse", "HEAD")
        self.repo.base = tip
        fixes = {tip, self.base, self.fix}
        self.assertEqual(mergeback.merged_fixes(self.repo, fixes), fixes)
        with patch.object(mergeback, "_RECENT_COMMITS", 1):
            self.assertEqual(mergeback.merged_fixes(self.repo, fixes), fixes)
        git(self.source, "branch", "other", tip)
        git(self.source, "symbolic-ref", "refs/heads/develop", "refs/heads/other")
        self.assertEqual(mergeback.merged_fixes(self.repo, fixes), set())

    def test_fast_forward_updates_clean_checkout_and_preserves_fix_branch(self):
        hook = self.source / ".git/hooks/post-merge"
        marker = self.root / "hook-ran"
        hook.write_text(f"#!/bin/sh\n/usr/bin/touch '{marker}'\n")
        hook.chmod(0o755)
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result, mergeback.MergeResult("merged", tip=self.fix))
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.fix)
        self.assertEqual((self.source / "value.txt").read_text(), "fixed\n")
        self.assertEqual(git(self.source, "rev-parse", self.repo.work_branch), self.fix)
        self.assertFalse(marker.exists())
        again = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(again, mergeback.MergeResult("merged", tip=self.fix))

    def test_drift_without_conflict_creates_merge_commit_with_original_fix_parent(self):
        (self.source / "other.txt").write_text("baseline advanced\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "Advance baseline")
        tip = git(self.source, "rev-parse", "HEAD")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertTrue(result.merged, result.error)
        self.assertNotEqual(result.tip, self.fix)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), result.tip)
        self.assertEqual(
            git(self.source, "show", "-s", "--format=%P", result.tip).split(),
            [tip, self.fix],
        )
        self.assertEqual((self.source / "value.txt").read_text(), "fixed\n")
        self.assertEqual((self.source / "other.txt").read_text(), "baseline advanced\n")
        self.assertEqual(git(self.source, "rev-parse", self.repo.work_branch), self.fix)

    def test_conflict_returns_manual_without_touching_baseline(self):
        (self.source / "value.txt").write_text("conflicting baseline\n")
        git(self.source, "add", ".")
        git(self.source, "commit", "-qm", "Conflicting baseline")
        tip = git(self.source, "rev-parse", "HEAD")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertIn("合并冲突", result.error)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), tip)
        self.assertEqual(
            (self.source / "value.txt").read_text(), "conflicting baseline\n"
        )
        self.assertFalse((self.source / ".git/MERGE_HEAD").exists())

    def test_only_content_conflicts_are_eligible_even_when_mixed(self):
        for kind in ("add", "delete", "binary", "rename"):
            with self.subTest(kind=kind):
                git(self.source, "reset", "--hard", self.base)
                git(self.work, "reset", "--hard", self.fix)
                (self.source / "value.txt").write_text("concurrent\n")
                other = self.source / "other.txt"
                if kind == "add":
                    (self.source / "new.txt").write_text("ours")
                    (self.work / "new.txt").write_text("theirs")
                else:
                    (self.work / "other.txt").write_text("modified")
                    if kind == "delete":
                        other.unlink()
                    elif kind == "binary":
                        other.write_bytes(b"other\0data")
                    else:
                        other.rename(self.source / "renamed.txt")
                        (self.work / "other.txt").unlink()
                        (self.work / "different.txt").write_text("other\n")
                for root in (self.source, self.work):
                    git(root, "add", "-A")
                    git(root, "commit", "-qm", "mixed conflict")
                tip = git(self.source, "rev-parse", "HEAD")
                fix = git(self.work, "rev-parse", "HEAD")
                result = mergeback.merge(self.repo, self.home, fix, "P0001 #1")
                self.assertFalse(result.conflict, result)
                self.assertEqual(result.result, "manual")
                self.assertEqual(git(self.source, "rev-parse", "HEAD"), tip)

    def test_dirty_overlapping_file_is_preserved(self):
        (self.source / "value.txt").write_text("developer draft\n")
        tip = git(self.source, "rev-parse", "HEAD")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertIn("未提交改动", result.error)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), tip)
        self.assertEqual((self.source / "value.txt").read_text(), "developer draft\n")

    def test_merge_does_not_restore_a_local_deletion(self):
        draft = self.source / "value.txt"
        draft.unlink()
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertIn("未提交的删除", result.error)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertFalse(draft.exists())

    def test_merge_does_not_overwrite_an_ignored_local_file(self):
        git(self.work, "checkout", "-qb", "bugpilot/bug-P0001-2", "develop")
        (self.work / "output.txt").write_text("incoming\n")
        git(self.work, "add", "output.txt")
        git(self.work, "commit", "-qm", "Add output")
        fix = git(self.work, "rev-parse", "HEAD")
        self.repo.work_branch = "bugpilot/bug-P0001-2"
        (self.source / ".git/info/exclude").write_text("output.txt\n")
        draft = self.source / "output.txt"
        draft.write_text("ignored local data\n")
        result = mergeback.merge(self.repo, self.home, fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertEqual(draft.read_text(), "ignored local data\n")

    def test_uncheckout_baseline_updates_only_ref(self):
        git(self.source, "checkout", "-qb", "feature")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result, mergeback.MergeResult("merged", tip=self.fix))
        self.assertEqual(git(self.source, "rev-parse", "develop"), self.fix)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.source, "branch", "--show-current"), "feature")
        self.assertEqual((self.source / "value.txt").read_text(), "base\n")

    def test_symbolic_baseline_cannot_redirect_an_authorized_merge(self):
        git(self.source, "checkout", "-qb", "feature")
        git(self.source, "branch", "other")
        git(self.source, "symbolic-ref", "refs/heads/develop", "refs/heads/other")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(git(self.source, "rev-parse", "other"), self.base)
        self.assertEqual(result.result, "manual")
        self.assertEqual(
            git(self.source, "symbolic-ref", "refs/heads/develop"), "refs/heads/other"
        )
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.base)

    def test_literal_branch_named_like_a_full_ref_cannot_redirect_a_merge(self):
        git(self.source, "branch", "refs/heads/release")
        self.repo.branch = "refs/heads/release"
        git(self.source, "branch", "release")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        for ref in ("refs/heads/release", "refs/heads/refs/heads/release"):
            self.assertEqual(
                git(self.source, "show-ref", "--verify", "--hash", ref), self.base
            )
        self.assertEqual(result.result, "manual")

    def test_unambiguous_full_baseline_ref_can_merge(self):
        self.repo.branch = "refs/heads/develop"
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result, mergeback.MergeResult("merged", tip=self.fix))
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.fix)

    def test_symbolic_fix_ref_is_not_the_confirmed_repair_branch(self):
        git(self.source, "branch", "other", self.fix)
        git(self.source, "symbolic-ref", self.repo.work_branch, "refs/heads/other")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(git(self.source, "rev-parse", "develop"), self.base)
        self.assertEqual(result.result, "manual")

    def test_baseline_in_other_worktree_returns_manual(self):
        git(self.source, "checkout", "-qb", "feature")
        other = self.root / "other-worktree"
        git(self.source, "worktree", "add", "-q", str(other), "develop")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertIn("其他 worktree", result.error)
        self.assertEqual(git(self.source, "rev-parse", "develop"), self.base)
        self.assertEqual((other / "value.txt").read_text(), "base\n")

    def test_unsafe_merge_config_and_changed_fix_ref_are_refused(self):
        git(self.source, "config", "merge.ff", "false")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertIn("本地 Git 配置", result.error)
        git(self.source, "config", "--unset", "merge.ff")
        (self.work / "value.txt").write_text("changed after acceptance\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", "Late change")
        result = mergeback.merge(self.repo, self.home, self.fix, "P0001 #1")
        self.assertEqual(result.result, "manual")
        self.assertIn("验收提交不一致", result.error)
        self.assertEqual(git(self.source, "rev-parse", "develop"), self.base)


if __name__ == "__main__":
    unittest.main()
