# Contributing to Gizlet

[简体中文](CONTRIBUTING.zh-CN.md)

Thank you for your interest in contributing to **Gizlet** open-source projects!

This policy applies to **all open-source repositories under `github.com/gizlet`**. Repositories with specialized hardware or domain requirements (such as [`gizlet/os`](https://github.com/gizlet/os/blob/main/CONTRIBUTING.md)) add repository-specific guidelines on top of this policy.

---

## How External Contributions Work

We welcome both **Pull Requests** and **Issues** across Gizlet projects, and we handle external PRs in much the same way we handle Issues — as proposals and reference implementations rather than branches merged directly.

### Why external PRs are not merged directly

Gizlet repositories run automated builds, tests, and code reviews on **local / self-hosted runners**. For security and workflow consistency, pull requests from forks do not automatically trigger CI and are **not merged directly**.

### Expect PRs to stay pending

All external PRs **may remain pending** and will **not** be merged promptly or directly. Opening a PR puts it into our triage queue rather than an immediate merge path.

### Screening, internal re-submission, and `Co-authored-by`

1. **AI-assisted screening & re-review:** Maintainers use our internal AI workflow to screen and re-review incoming Pull Requests and Issues.
2. **Re-opening as an internal PR:** If your PR or Issue contains useful fixes, ideas, or implementations, we review it internally, fix any remaining issues, and **open a new internal PR** from a repository branch. That internal PR goes through our full internal review pipeline — including self-hosted CI, automated `Codex Code Review`, and maintainer checks.
3. **Co-author credit:** When our internal PR is merged, we credit the original contributor using a git **`Co-authored-by`** trailer (`Co-authored-by: Name <email>`) so GitHub attributes the contribution to your account, and we close the original PR with a reference to the internal PR / commit.
4. **Closing non-useful PRs:** If a PR contains nothing useful (for example, unverified guesswork, broken or low-value churn, spam, or changes that do not solve a real problem), we will **close it directly**.

---

## Making Your PR or Issue Most Useful

Because we re-review and re-submit useful work internally, clear context and verification matter much more than rebasing repeatedly:

- **Explain the problem and intent:** Describe what bug you hit or what capability you are adding, and why this approach makes sense.
- **Share how you verified it:** Include reproduction steps, local build/test output, logs, screenshots, or hardware details where applicable.
- **Keep changes focused:** Limit diffs to the specific issue or feature you are addressing, and check the repository's `AGENTS.md` (if present) for project invariants.
- **Repository-specific rules:** For handheld OS, board bring-up, or SoC porting in `gizlet/os`, also read [`gizlet/os/CONTRIBUTING.md`](https://github.com/gizlet/os/blob/main/CONTRIBUTING.md) ([简体中文](https://github.com/gizlet/os/blob/main/CONTRIBUTING.zh-CN.md)).

---

## Attribution & License

- **Co-author attribution:** When crediting you via `Co-authored-by`, we use the commit author name/email from your PR (or your GitHub noreply email if your address is private).
- **License:** By submitting a Pull Request, Issue patch, or code snippet to a Gizlet repository, you agree that your contribution — including when reviewed, fixed, and re-submitted as an internal PR with `Co-authored-by` attribution — may be included under that repository's open-source license.
