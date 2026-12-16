#!/usr/bin/env python3
"""Remove only the branches, worktrees and empty folders that are fully merged.

Dry run by default; --apply deletes. Whatever the script cannot prove safe, it keeps.
Needs git, lsof and, for GitHub repositories, an authenticated gh. Standard library only.
"""

import argparse
import datetime
import fnmatch
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

PROTECTED_BRANCHES = ("main", "master", "default", "develop", "stage", "staging",
                      "prod", "production", "gh-pages", "release/*")

# A folder with one of these names holds local data: its worktree is never removed.
DATA_DIRS = {".local", ".wrangler", ".mf", ".data", "terraform.tfstate.d"}

# Uncommitted files with these names are secrets or databases: their worktree is kept.
DATA_FILES = (".env", ".env.*", ".dev.vars", ".dev.vars.*", "*.sqlite", "*.sqlite3",
              "*.sqlite-wal", "*.db", "*.tfstate", "*.tfstate.*", "*.tfvars", "*.pem",
              "*.p8", "*.p12", "*.jks", "*.keystore", "Local.private.xcconfig",
              "sentry.properties", "keystore.properties")

# The only ignored files a removal may take with it: a build or an install recreates them.
# Anything ignored that is not listed here keeps the worktree.
DISPOSABLE_NAMES = {
    "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".venv",
    "dist", "build", ".next", ".turbo", ".vite", ".astro", ".output", ".svelte-kit",
    "coverage", "DerivedData", ".build", ".gradle", ".kotlin", ".tanstack", ".terraform",
    "test-results", "playwright-report", ".eslintcache", ".DS_Store",
    "worker-configuration.d.ts",
}
DISPOSABLE_SUFFIXES = (".pyc", ".tsbuildinfo")
# Generated or delivered source folders, matched at any depth.
DISPOSABLE_PATHS = ("scripts/kit", "scripts/stack-kit", "src/health", "test/health",
                    "src/paraglide", "terraform/kit.*.tf")
# .cloudflare/state holds local D1, R2 and KV data; only these two children are build output.
CLOUDFLARE_DISPOSABLE = {"output", "types"}

# Third-party and build caches: not searched for data files (they ship certificates and databases).
TOOL_CACHES = {".git", "node_modules", ".venv", "DerivedData", ".build", ".gradle"}

BUSY_RUNS = ("preparing", "queued", "starting", "running", "waiting")


class SweepError(Exception):
    pass


def run(args, cwd=None, timeout=300):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def git(cwd, *args):
    # --no-optional-locks: never refresh the index of a worktree another session is using.
    return run(["git", "--no-optional-locks", "-C", cwd] + list(args))


def out(cwd, *args):
    result = git(cwd, *args)
    if result.returncode:
        raise SweepError("git {}: {}".format(args[0], result.stderr.strip()))
    return result.stdout.strip("\n")


def matches(name, patterns):
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def inside(path, parent):
    return path == parent or path.startswith(parent + os.sep)


# --- What is in use -----------------------------------------------------------

def process_cwds():
    """Working directories of running processes, or None when they cannot be read."""
    result = run(["lsof", "-a", "-d", "cwd", "-Fn"])
    paths = {os.path.realpath(l[1:]) for l in result.stdout.splitlines() if l.startswith("n/")}
    return paths or None


def t3_in_use(db_path):
    """Paths and branches of T3 Code threads that are running or not settled."""
    if not os.path.exists(db_path):
        return set(), set()
    paths, branches = set(), set()
    try:
        db = sqlite3.connect("file:{}?mode=ro".format(db_path), uri=True, timeout=30)
        try:
            marks = ",".join("?" * len(BUSY_RUNS))
            rows = db.execute(
                "select t.payload_json, t.archived_at, exists(select 1 from "
                "orchestration_v2_projection_runs r where r.thread_id = t.thread_id and "
                "r.status in (" + marks + ")) from orchestration_v2_projection_threads t "
                "where t.deleted_at is null", BUSY_RUNS).fetchall()
        finally:
            db.close()
        for payload, archived, busy in rows:
            thread = json.loads(payload)
            settled = thread.get("settledAt") or thread.get("settledOverride") == "settled"
            if not busy and (archived or settled):
                continue
            if thread.get("worktreePath"):
                paths.add(os.path.realpath(thread["worktreePath"]))
            if thread.get("branch"):
                branches.add(thread["branch"])
    except (sqlite3.Error, ValueError) as exc:
        raise SweepError("cannot read the T3 Code database, so nothing is safe to delete: "
                         "{}".format(exc))
    return paths, branches


# --- Repositories ---------------------------------------------------------------

def discover(roots, depth=4):
    """One main checkout per repository under the roots. Hidden folders are skipped."""
    found = {}
    for root in roots:
        root = os.path.realpath(os.path.expanduser(root))
        for path, dirs, files in os.walk(root):
            if ".git" in dirs or ".git" in files:
                common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
                if not common.returncode:
                    found.setdefault(os.path.realpath(common.stdout.strip()), path)
            level = path[len(root):].count(os.sep)
            dirs[:] = sorted(d for d in dirs if level < depth and not d.startswith(".")
                             and d != "node_modules")
    return sorted(found.values())


def list_worktrees(path):
    entries = []
    for block in out(path, "worktree", "list", "--porcelain").split("\n\n"):
        entry = dict(line.partition(" ")[::2] for line in block.split("\n") if line)
        if "worktree" in entry:
            entry["path"] = os.path.realpath(entry["worktree"])
            entry["branch"] = entry.get("branch", "").replace("refs/heads/", "", 1) or None
            entries.append(entry)
    return entries


def github_slug(url):
    found = re.search(r"github\.com[:/](.+?)(?:\.git)?/?$", url)
    return found.group(1) if found else None


def open_pr_branches(slug):
    result = run(["gh", "pr", "list", "-R", slug, "--state", "open", "--limit", "500",
                  "--json", "headRefName,baseRefName"])
    if result.returncode:
        raise SweepError("cannot list open pull requests: " + result.stderr.strip())
    return {pr[key] for pr in json.loads(result.stdout) for key in ("headRefName", "baseRefName")}


class Repo:
    def __init__(self, path, owners):
        self.worktrees = list_worktrees(path)
        self.path = self.worktrees[0]["path"]
        self.common = os.path.realpath(
            out(self.path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        url = git(self.path, "remote", "get-url", "origin").stdout.strip()
        self.has_origin = bool(url)
        self.open_prs = set()
        self.remote_block = None
        if not url:
            for name in ("main", "master"):
                if not git(self.path, "rev-parse", "-q", "--verify", "refs/heads/" + name).returncode:
                    self.base = "refs/heads/" + name
                    return
            raise SweepError("no origin and no main branch")
        fetch = git(self.path, "fetch", "--prune", "origin")
        if fetch.returncode:
            raise SweepError("fetch failed: " + fetch.stderr.strip())
        head = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$",
                         out(self.path, "ls-remote", "--symref", "origin", "HEAD"), re.M)
        if not head:
            raise SweepError("cannot tell the default branch of origin")
        self.base = "refs/remotes/origin/" + head.group(1)
        out(self.path, "rev-parse", "-q", "--verify", self.base)
        slug = github_slug(url)
        if slug:
            self.open_prs = open_pr_branches(slug)
            if slug.split("/")[0].lower() not in owners:
                self.remote_block = "repository owned by someone else"
        elif not (url.startswith("/") or url.startswith("file://")):
            self.remote_block = "cannot check pull requests on this host"

    def merged(self, commit):
        return git(self.path, "merge-base", "--is-ancestor", commit, self.base).returncode == 0

    def last_touched(self, ref):
        """Newest of the ref's reflog and its tip commit: a new branch at main is recent."""
        times = [int(out(self.path, "log", "-1", "--format=%ct", ref))]
        log = os.path.join(self.common, "logs", ref)
        if os.path.exists(log):
            times.append(os.path.getmtime(log))
        return max(times)


# --- Is a worktree disposable? --------------------------------------------------

def disposable(path, rel, gone):
    """True when deleting this ignored path loses nothing."""
    name = os.path.basename(rel)
    if os.path.islink(path) or path in gone:
        return True
    if name in DISPOSABLE_NAMES or name.endswith(DISPOSABLE_SUFFIXES):
        return True
    if any(fnmatch.fnmatchcase(rel, p) or fnmatch.fnmatchcase(rel, "*/" + p)
           for p in DISPOSABLE_PATHS):
        return True
    if not os.path.isdir(path):
        return False
    children = os.listdir(path)
    if name == ".cloudflare":
        return set(children) <= CLOUDFLARE_DISPOSABLE
    return all(disposable(os.path.join(path, c), rel + "/" + c, gone) for c in children)


def local_data(worktree, gone):
    """The first thing in a worktree that only exists there, or None."""
    listing = lambda *a: [p for p in out(worktree, "ls-files", "-z", *a).split("\0") if p]
    tracked = set(listing())

    def unreadable(error):
        raise SweepError("cannot read " + str(error.filename))

    for path, dirs, files in os.walk(worktree, onerror=unreadable):
        dirs[:] = [d for d in dirs if os.path.join(path, d) not in gone]
        rel = os.path.relpath(path, worktree)
        for d in dirs:
            child = os.path.normpath(os.path.join(rel, d))
            if d in DATA_DIRS or (d == "state" and os.path.basename(path) == ".cloudflare"):
                return "local data in " + child
        if path != worktree and (".git" in dirs or ".git" in files):
            return "holds another checkout: " + rel
        for f in files:
            child = os.path.normpath(os.path.join(rel, f))
            if matches(f, DATA_FILES) and child not in tracked:
                return "local file " + child
        dirs[:] = [d for d in dirs if d not in TOOL_CACHES]

    for entry in listing("-o", "-i", "--exclude-standard", "--directory"):
        rel = entry.rstrip("/")
        if not disposable(os.path.join(worktree, rel), rel, gone):
            return "ignored files that may hold data: " + entry
    return None


def worktree_block(repo, entry, ctx, gone):
    """Why this merged worktree must stay, or None when it may be removed."""
    path, branch = entry["path"], entry["branch"]
    if "locked" in entry:
        return "locked"
    if not branch and not ctx.include_detached:
        return "detached HEAD (--include-detached)"
    if branch and matches(branch, PROTECTED_BRANCHES):
        return "holds a protected branch"
    if branch in repo.open_prs:
        return "open pull request"
    if ctx.cwds is None:
        return "cannot check running processes"
    if any(inside(cwd, path) for cwd in ctx.cwds):
        return "a process is running in it"
    if branch in ctx.thread_branches or any(
            inside(t, path) or inside(path, t) for t in ctx.thread_paths):
        return "an open T3 Code thread uses it"
    admin = out(path, "rev-parse", "--path-format=absolute", "--git-dir")
    stamps = [os.path.getmtime(os.path.join(admin, f))
              for f in ("gitdir", "HEAD", "logs/HEAD") if os.path.exists(os.path.join(admin, f))]
    if ctx.too_recent(max(stamps) if stamps else time.time()):
        return "used in the last {:g} hours".format(ctx.min_age_hours)
    if any(os.path.exists(os.path.join(admin, f)) for f in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge",
            "rebase-apply")):
        return "a Git operation is in progress"
    if out(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        return "uncommitted or untracked files"
    if any(line[0].islower() or line[0] == "S"
           for line in out(path, "ls-files", "-v").splitlines()):
        return "files hidden from git status"
    return local_data(path, gone)


def branch_block(repo, ref, name, ctx):
    if name in repo.open_prs:
        return "open pull request"
    if name in ctx.thread_branches:
        return "an open T3 Code thread uses it"
    if ctx.too_recent(repo.last_touched(ref)):
        return "used in the last {:g} hours".format(ctx.min_age_hours)
    return None


# --- Sweep ----------------------------------------------------------------------

class Context:
    def __init__(self, options, cwds, thread_paths, thread_branches):
        self.apply = options.apply
        self.verbose = options.verbose
        self.include_detached = options.include_detached
        self.min_age_hours = options.min_age_hours
        self.log_path = os.path.expanduser(options.log)
        self.cwds = cwds
        self.thread_paths = thread_paths
        self.thread_branches = thread_branches
        self.deleted = self.kept = self.unmerged = self.failed = 0

    def too_recent(self, stamp):
        return time.time() - stamp < self.min_age_hours * 3600

    def keep(self, what, reason):
        self.kept += 1
        print("  keep    {}: {}".format(what, reason))

    def skip_unmerged(self, what):
        self.unmerged += 1
        if self.verbose:
            print("  keep    {}: not merged".format(what))

    def delete(self, what, detail, action):
        """Print the deletion and, with --apply, run it. True when it is (or would be) gone."""
        if self.apply:
            try:
                result = action()
                error = result.stderr.strip() if result and result.returncode else None
            except OSError as exc:
                error = str(exc)
            if error is not None:
                self.failed += 1
                print("  FAILED  {}: {}".format(what, error))
                return False
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            with open(self.log_path, "a") as log:
                log.write("{} deleted {} {}\n".format(
                    datetime.datetime.now().isoformat(timespec="seconds"), what, detail))
        self.deleted += 1
        print("  {}  {} {}".format("delete" if self.apply else "would delete", what, detail))
        return True


def sweep_worktrees(repos, ctx):
    """Deepest first, so a worktree nested in another one is decided before its parent."""
    items = [(repo, e) for repo in repos for e in repo.worktrees[1:] if "prunable" not in e]
    items.sort(key=lambda item: item[1]["path"].count(os.sep), reverse=True)
    gone = set()
    if items:
        print("\n== worktrees")
    for repo, entry in items:
        path = entry["path"]
        try:
            if not repo.merged(entry["HEAD"]):
                ctx.skip_unmerged("worktree " + path)
                continue
            reason = worktree_block(repo, entry, ctx, gone)
        except (SweepError, OSError) as exc:
            reason = str(exc)
        if reason:
            ctx.keep("worktree " + path, reason)
        elif ctx.delete("worktree " + path, entry["HEAD"],
                        lambda: git(repo.path, "worktree", "remove", path)):
            gone.add(path)
    return gone


def sweep_branches(repo, ctx, gone, remote):
    print("\n== " + repo.path)
    prunable = [e for e in repo.worktrees if "prunable" in e]
    if prunable and all(repo.merged(e["HEAD"]) for e in prunable):
        ctx.delete("records of missing worktrees", "", lambda: git(repo.path, "worktree", "prune"))
    checked_out = {e["branch"] for e in list_worktrees(repo.path) if e["path"] not in gone}

    for name in out(repo.path, "for-each-ref", "--format=%(refname:lstrip=2)",
                    "refs/heads").split("\n"):
        if not name or matches(name, PROTECTED_BRANCHES):
            continue
        ref, what = "refs/heads/" + name, "branch " + name
        sha = out(repo.path, "rev-parse", ref)
        if not repo.merged(sha):
            ctx.skip_unmerged(what)
            continue
        reason = "checked out" if name in checked_out else branch_block(repo, ref, name, ctx)
        if reason:
            ctx.keep(what, reason)
        else:
            ctx.delete(what, sha, lambda: git(repo.path, "branch", "-D", name))

    if not remote or not repo.has_origin:
        return
    for line in out(repo.path, "for-each-ref", "--format=%(refname:lstrip=3) %(symref)",
                    "refs/remotes/origin").split("\n"):
        name, _, symref = line.partition(" ")
        if not name or symref or matches(name, PROTECTED_BRANCHES):
            continue
        ref, what = "refs/remotes/origin/" + name, "remote branch origin/" + name
        if ref == repo.base:
            continue
        sha = out(repo.path, "rev-parse", ref)
        if not repo.merged(sha):
            ctx.skip_unmerged(what)
            continue
        reason = (repo.remote_block or ("checked out" if name in checked_out else None)
                  or branch_block(repo, ref, name, ctx))
        if reason:
            ctx.keep(what, reason)
        else:
            # The lease makes origin refuse the deletion if the branch moved since the fetch.
            ctx.delete(what, sha, lambda: git(
                repo.path, "push", "--force-with-lease=refs/heads/{}:{}".format(name, sha),
                "origin", ":refs/heads/" + name))


def sweep_empty_dirs(bases, ctx):
    """Empty folders left in the worktree directories. rmdir only, never recursive."""
    if ctx.cwds is None:
        return
    printed = False
    for base in bases:
        base = os.path.realpath(os.path.expanduser(base))
        found = []
        for path, dirs, _ in os.walk(base):
            found.extend(os.path.join(path, d) for d in dirs)
            level = path[len(base):].count(os.sep)
            dirs[:] = [d for d in dirs if level < 1
                       and not os.path.exists(os.path.join(path, d, ".git"))]
        emptied = set()
        for path in sorted(found, key=lambda p: p.count(os.sep), reverse=True):
            name = os.path.basename(path)
            if os.path.islink(path) or name in DATA_DIRS:
                continue
            if not emptied.issuperset(os.path.join(path, c) for c in os.listdir(path)):
                continue
            used = any(inside(c, path) for c in ctx.cwds) or any(
                inside(t, path) or inside(path, t) for t in ctx.thread_paths)
            # Removing a child just touched its parent, so age only counts for untouched ones.
            had_child = any(os.path.dirname(e) == path for e in emptied)
            if used or (not had_child and ctx.too_recent(os.path.getmtime(path))):
                continue
            if not printed:
                print("\n== empty folders")
                printed = True
            if ctx.delete("empty folder " + path, "", lambda: os.rmdir(path)):
                emptied.add(path)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="delete; without it only report")
    parser.add_argument("--root", action="append",
                        help="folder to search for repositories (default: ~/dev/repos)")
    parser.add_argument("--worktree-dir", action="append", help="folder to clear of empty "
                        "folders (default: ~/.t3/worktrees and <root>/.worktrees)")
    parser.add_argument("--min-age-hours", type=float, default=24,
                        help="keep anything used more recently (default: 24)")
    parser.add_argument("--no-remote", action="store_true", help="leave branches on origin")
    parser.add_argument("--include-detached", action="store_true",
                        help="also remove worktrees that have no branch")
    parser.add_argument("--owner", action="append", default=[],
                        help="GitHub owner whose remote branches may be deleted "
                             "(default: the gh user)")
    parser.add_argument("--t3-db", default="~/.t3/userdata/statev2.sqlite",
                        help="T3 Code database that says which threads are open")
    parser.add_argument("--log", default="~/.local/state/git-sweep/sweep.log",
                        help="where --apply records what it deleted, with commit ids")
    parser.add_argument("-v", "--verbose", action="store_true", help="also list unmerged work")
    return parser.parse_args(argv)


def main(argv=None):
    options = parse(argv)
    roots = options.root or ["~/dev/repos"]
    try:
        thread_paths, thread_branches = t3_in_use(os.path.expanduser(options.t3_db))
    except SweepError as exc:
        print(exc, file=sys.stderr)
        return 2
    ctx = Context(options, process_cwds(), thread_paths, thread_branches)

    owners = {o.lower() for o in options.owner}
    if not owners:
        login = run(["gh", "api", "user", "--jq", ".login"])
        if not login.returncode:
            owners.add(login.stdout.strip().lower())

    def load(path):
        try:
            return Repo(path, owners), None
        except (SweepError, ValueError) as exc:
            return None, "{}: {}".format(path, exc)

    with ThreadPoolExecutor(6) as pool:  # fetching is the slow part
        loaded = list(pool.map(load, discover(roots)))
    repos = [repo for repo, _ in loaded if repo]
    skipped = [error for _, error in loaded if error]

    gone = sweep_worktrees(repos, ctx)
    for repo in repos:
        try:
            sweep_branches(repo, ctx, gone, not options.no_remote)
        except SweepError as exc:
            skipped.append("{}: {}".format(repo.path, exc))
    sweep_empty_dirs(options.worktree_dir or ["~/.t3/worktrees"]
                     + [os.path.join(r, ".worktrees") for r in roots], ctx)

    for line in skipped:
        print("SKIPPED " + line)
    print("\n{} repositories: {} {}, {} merged kept, {} unmerged kept, {} failed, {} skipped"
          .format(len(repos), ctx.deleted, "deleted" if ctx.apply else "to delete", ctx.kept,
                  ctx.unmerged, ctx.failed, len(skipped)))
    if not ctx.apply and ctx.deleted:
        print("Dry run: nothing changed except fetched refs. Add --apply to delete.")
    return 1 if ctx.failed or skipped else 0


if __name__ == "__main__":
    sys.exit(main())
