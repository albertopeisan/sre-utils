# git-sweep

Removes only what is fully merged, across every repository under `~/dev/repos`: worktrees, local
branches, branches on `origin` and empty worktree folders. It is a dry run unless you pass `--apply`.

## Run

Needs `git`, `lsof` and, for GitHub repositories, an authenticated `gh`. No Python packages.

```zsh
python3 ~/dev/repos/sre-utils/python/git_sweep/git_sweep.py
python3 ~/dev/repos/sre-utils/python/git_sweep/git_sweep.py --apply
```

The first command lists what would go and why the rest stays. The second one deletes.

## What it deletes

Something is deleted only when its tip commit is an ancestor of the default branch, fetched just
before. A squash-merged or rebased branch is not, so it stays.

## What it keeps, even when merged

- A worktree with uncommitted, untracked or `git update-index` hidden files, a lock, or a Git
  operation in progress.
- **Local data:** a worktree holding `.local`, `.wrangler`, `.mf`, `.data` or `.cloudflare/state`
  (local D1, R2 and KV), an uncommitted environment file, key or database, or a nested clone.
- **Anything ignored that it does not recognise.** Only build output, dependencies, tool caches and
  generated code are disposable (`DISPOSABLE_NAMES` and `DISPOSABLE_PATHS` in the script).
- Anything used in the last 24 hours (`--min-age-hours`), so a new branch with no commits survives.
- A worktree with a process running in it, or used by a T3 Code thread that is running or not settled.
- Protected branches (`main`, `master`, `develop`, `stage`, `prod`, `release/*` and similar) and
  branches of open pull requests.
- Detached worktrees, unless you pass `--include-detached`.
- Branches on `origin` when the repository belongs to someone else (`--owner` adds owners).
- A whole repository when the fetch or the pull request lookup fails.

The main checkout of a repository is never touched, and nothing is removed with `--force` or
recursively: worktrees go through `git worktree remove`, folders through `rmdir`.

## Restore

`--apply` records each deletion and its commit id in `~/.local/state/git-sweep/sweep.log`:

```zsh
git -C "<repository>" branch "<name>" "<commit>"
```

## Options

`--root DIR` (repeatable), `--worktree-dir DIR`, `--no-remote`, `--verbose` (also list unmerged work).
`--help` lists all of them.

## Test

```zsh
cd ~/dev/repos/sre-utils/python/git_sweep && python3 -m unittest
```
