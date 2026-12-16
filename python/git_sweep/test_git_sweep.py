"""Each test builds a real repository with a local origin and runs the sweep on it."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

import git_sweep

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for patcher in (mock.patch.dict(os.environ, GIT_ENV),
                        mock.patch.object(git_sweep, "process_cwds", lambda: self.cwds)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cwds = {"/"}
        self.origin = os.path.join(self.tmp, "origin.git")
        self.root = os.path.join(self.tmp, "repos")
        self.repo = os.path.join(self.root, "app")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", self.origin)
        self.git(self.tmp, "clone", "-q", self.origin, self.repo)
        self.write(self.repo, ".gitignore", ".local/\n.cloudflare/\n.env*\nnode_modules/\n"
                                            "cache.bin\ndist/\n")
        self.commit(self.repo, "first")
        self.git(self.repo, "push", "-q", "origin", "main")

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", cwd] + list(args), check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, base, name, text="x"):
        path = os.path.join(base, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)

    def commit(self, cwd, message):
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-q", "--allow-empty", "-m", message)

    def worktree(self, branch):
        path = os.path.join(self.tmp, "wt", branch)
        self.git(self.repo, "worktree", "add", "-q", "-b", branch, path)
        return path

    def branches(self):
        return set(self.git(self.repo, "branch", "--format=%(refname:short)").split())

    def remote_branches(self):
        return set(self.git(self.origin, "branch", "--format=%(refname:short)").split())

    def sweep(self, *extra, apply=True, age="0"):
        output = io.StringIO()
        args = ["--root", self.root, "--worktree-dir", os.path.join(self.tmp, "wt"),
                "--t3-db", os.path.join(self.tmp, "t3.sqlite"),
                "--log", os.path.join(self.tmp, "sweep.log"), "--owner", "t",
                "--min-age-hours", age] + list(extra)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.code = git_sweep.main(args + (["--apply"] if apply else []))
        return output.getvalue()

    def assert_kept(self, path, reason, **kwargs):
        output = self.sweep(**kwargs)
        self.assertTrue(os.path.isdir(path), output)
        self.assertIn(reason, output)

    # Deletions

    def test_merged_worktree_and_branches_are_removed_and_logged(self):
        path = self.worktree("done")
        self.git(path, "push", "-q", "origin", "done")
        self.write(path, "node_modules/pkg/index.js")
        self.write(path, ".cloudflare/output/config.json")
        self.sweep()
        self.assertEqual(self.code, 0)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.branches(), {"main"})
        self.assertEqual(self.remote_branches(), {"main"})
        with open(os.path.join(self.tmp, "sweep.log")) as log:
            self.assertIn("remote branch origin/done", log.read())

    def test_dry_run_changes_nothing(self):
        path = self.worktree("done")
        self.git(path, "push", "-q", "origin", "done")
        output = self.sweep(apply=False)
        self.assertIn("would delete", output)
        self.assertTrue(os.path.isdir(path))
        self.assertIn("done", self.branches())
        self.assertIn("done", self.remote_branches())

    def test_nested_worktree_goes_before_its_parent(self):
        parent = self.worktree("parent")
        child = os.path.join(parent, "node_modules", "child")
        self.git(self.repo, "worktree", "add", "-q", "-b", "child", child)
        self.sweep()
        self.assertFalse(os.path.exists(parent))

    def test_empty_folders_are_removed_but_never_data_folders(self):
        empty = os.path.join(self.tmp, "wt", "repo", "leftover")
        data = os.path.join(self.tmp, "wt", "other", ".local")
        os.makedirs(empty)
        os.makedirs(data)
        self.sweep()
        self.assertFalse(os.path.exists(os.path.dirname(empty)))
        self.assertTrue(os.path.isdir(data))

    # Protections

    def test_unmerged_work_is_kept(self):
        path = self.worktree("wip")
        self.write(path, "new.txt")
        self.commit(path, "wip")
        self.git(path, "push", "-q", "origin", "wip")
        self.sweep()
        self.assertTrue(os.path.isdir(path))
        self.assertIn("wip", self.branches())
        self.assertIn("wip", self.remote_branches())

    def test_squash_merged_branch_is_kept(self):
        path = self.worktree("squashed")
        self.write(path, "new.txt")
        self.commit(path, "change")
        self.write(self.repo, "new.txt")
        self.commit(self.repo, "same content, other commit")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.sweep()
        self.assertIn("squashed", self.branches())

    def test_uncommitted_and_untracked_files_keep_the_worktree(self):
        path = self.worktree("dirty")
        self.write(path, "note.txt")
        self.assert_kept(path, "uncommitted or untracked")

    def test_local_data_keeps_the_worktree(self):
        names = (".local/logs/a.log", ".local/import/big.csv", ".wrangler/state/d1/x",
                 ".cloudflare/state/v3/r2/blob", ".env.local", "cache.bin",
                 "dist/.local/a", "dist/dev.sqlite")
        for index, name in enumerate(names):
            with self.subTest(name=name):
                path = self.worktree("data{}".format(index))
                self.write(path, name)
                self.assert_kept(path, "data{}".format(index))
                self.assertTrue(os.path.exists(os.path.join(path, name)))

    def test_recent_work_is_kept(self):
        path = self.worktree("fresh")
        self.assert_kept(path, "used in the last", age="24")
        self.assertIn("fresh", self.branches())

    def test_running_process_keeps_the_worktree(self):
        path = self.worktree("busy")
        self.cwds = {os.path.join(path, "src")}
        self.assert_kept(path, "a process is running")

    def test_unknown_processes_keep_every_worktree(self):
        path = self.worktree("unknown")
        self.cwds = None
        self.assert_kept(path, "cannot check running processes")

    def test_locked_and_detached_worktrees_are_kept(self):
        locked = self.worktree("locked")
        self.git(self.repo, "worktree", "lock", locked)
        detached = os.path.join(self.tmp, "wt", "detached")
        self.git(self.repo, "worktree", "add", "-q", "--detach", detached)
        output = self.sweep()
        self.assertTrue(os.path.isdir(locked) and os.path.isdir(detached), output)
        self.sweep("--include-detached")
        self.assertFalse(os.path.exists(detached))

    def t3_thread(self, payload, status=None):
        db = sqlite3.connect(os.path.join(self.tmp, "t3.sqlite"))
        db.execute("create table orchestration_v2_projection_threads "
                   "(thread_id, payload_json, archived_at, deleted_at)")
        db.execute("create table orchestration_v2_projection_runs (thread_id, status)")
        db.execute("insert into orchestration_v2_projection_threads values ('1', ?, null, null)",
                   (json.dumps(payload),))
        if status:
            db.execute("insert into orchestration_v2_projection_runs values ('1', ?)", (status,))
        db.commit()
        db.close()

    def test_open_thread_keeps_its_worktree(self):
        path = self.worktree("thread")
        self.t3_thread({"worktreePath": path, "branch": "thread", "settledAt": None})
        self.assert_kept(path, "open T3 Code thread")

    def test_running_settled_thread_keeps_its_branch(self):
        self.git(self.repo, "branch", "running")
        self.t3_thread({"branch": "running", "settledAt": "2026-01-01"}, status="running")
        self.sweep()
        self.assertIn("running", self.branches())

    def test_unreadable_thread_database_stops_everything(self):
        path = self.worktree("done")
        self.write(self.tmp, "t3.sqlite", "not a database")
        self.sweep()
        self.assertEqual(self.code, 2)
        self.assertTrue(os.path.isdir(path))

    def test_failed_fetch_skips_the_repository(self):
        path = self.worktree("done")
        shutil.rmtree(self.origin)
        output = self.sweep()
        self.assertIn("SKIPPED", output)
        self.assertTrue(os.path.isdir(path))

    def test_open_pull_request_branch_is_kept(self):
        self.git(self.repo, "branch", "review")
        self.git(self.repo, "push", "-q", "origin", "review")
        with mock.patch.object(git_sweep, "github_slug", lambda url: "t/app"), \
                mock.patch.object(git_sweep, "open_pr_branches", lambda slug: {"review"}):
            self.sweep()
        self.assertIn("review", self.branches())
        self.assertIn("review", self.remote_branches())

    def test_remote_branches_of_another_owner_are_kept(self):
        self.git(self.repo, "push", "-q", "origin", "main:theirs")
        with mock.patch.object(git_sweep, "github_slug", lambda url: "someone/app"), \
                mock.patch.object(git_sweep, "open_pr_branches", lambda slug: set()):
            self.sweep()
        self.assertIn("theirs", self.remote_branches())


if __name__ == "__main__":
    unittest.main()
