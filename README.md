# Site Reliability Engineer Utils

CI: local only (owner's placement, 2026-12-04): no GitHub Actions run here; the pre-push hook runs the checks, and the merging agent publishes the release tag from the Mac.

This repository is a comprehensive resource hub designed to support Site Reliability Engineers (SREs) and system administrators across a variety of environments, including Linux, virtual machines (VMs), Kubernetes clusters, and more.

This repository houses a wide array of scripts, tools, and documentation that address common SRE tasks such as user and group management, monitoring, automation, and troubleshooting.

## Tools

- [`git-sweep`](python/git_sweep/README.md): removes only the branches, worktrees and empty folders that are fully merged, across all local repositories.
