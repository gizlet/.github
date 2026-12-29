# gizlet/.github

Organization defaults for gizlet repositories: workflow templates and the
reusable workflows they call (a Codex code reviewer, PR triage, and
slash-command gating for CI that runs pull-request code).

| Path | Role |
| --- | --- |
| `CONTRIBUTING.md`, `CONTRIBUTING.zh-CN.md` | Organization-wide default contribution policy (external PRs & Issues are screened with AI, may stay pending, and useful changes are fixed and re-submitted as internal PRs with `Co-authored-by` attribution; non-useful PRs are closed directly). |
| `profile/README.md` | Public organization profile shown on `github.com/gizlet`. |
| `workflow-templates/` | Callers offered under **Actions → New workflow** ("By gizlet"), with the Gizlet icon (`gizlet.svg`, a copy of `design/icon/mark.svg` in gizlet/gizlet). |
| `.github/workflows/codex-review.yml` | Reusable Codex code reviewer, requested with `/codex-review`. |
| `.github/workflows/pr-triage.yml` | Reusable PR triage: when a PR is opened or updated, gizlet-bot comments `/ci` and `/codex-review`, which starts CI and review. |
| `.github/workflows/pr-check-start.yml` | Reusable: authorizes a command comment (or a writer's dispatch) and starts a check on the PR head. |
| `.github/workflows/pr-check-finish.yml` | Reusable: completes that check from the CI job result. |
| `.github/workflows/store-channels.yml` | Reusable Gizlet Store publishing: a development release for every push to `main`, a stable release for each `v<version>` tag. |
| `.github/actions/version/` | Composite action that resolves a run's release version from `gizlet.toml`, for package jobs. |
| `.github/workflows/store-release.yml` | Older reusable Store publishing, for a changed `version` on `main`. |
| `.github/workflows/hosted-build.yml` | Reusable upload for a repository bound to a hosted gizlet (`gizlet.io/<owner>/<slug>`): every push to the default branch uploads a development build to gizlet.io. |
| `.github/workflows/triage.yml`, `pr-review.yml`, `test.yml` | This repository's own callers. |
| `.github/scripts/` | Implementation and unit tests. |
| `assets/gizlet-bot.png` | gizlet-bot's avatar. |

Templates are copied into a repository once. The logic stays here: callers
reference the reusable workflows through the moving `latest` tag, for example
`gizlet/.github/.github/workflows/codex-review.yml@latest`, so changes reach
every repository without editing its callers.

## Adding the workflows to a repository

In the repository, open **Actions → New workflow** and add the three gizlet
templates:

| Template | File | Required check |
| --- | --- | --- |
| Gizlet PR triage | `.github/workflows/triage.yml` | — |
| Gizlet Codex review | `.github/workflows/codex-review.yml` | `Codex Code Review` |
| Gizlet gated CI | `.github/workflows/ci.yml` | `CI` |

1. In `ci.yml`, replace the placeholder `Build and test` step with the
   repository's build and test commands. It fails until replaced. Rename the
   file freely; rename its `command` only together with `commands:` in
   `triage.yml`, and its `check-name` only together with the branch protection
   rule.
2. In `codex-review.yml`, describe the repository in `review-instructions`.
3. Merge to the default branch. Triggers run the default-branch copy, so the
   pull request that adds them cannot run them.
4. In branch protection, require `Codex Code Review` and `CI` (source: GitHub
   Actions).
5. Merge to the default branch; jobs run on the runners in the `RUNNERS`
   organization variable (see below).

gizlet-bot's `GIZLET_BOT_CLIENT_ID` organization variable and
`GIZLET_BOT_PRIVATE_KEY` organization secret are available to every repository.
gizlet-bot is a GitHub App owned by the organization and installed on all its
repositories, with issues and pull requests write access and no webhook; triage
comments as it because comments made with a workflow's `GITHUB_TOKEN` start no
other workflow.

## Runners

Triage, Codex review's `resolve` job and the check start/finish jobs (GitHub
API calls only) run on GitHub-hosted runners. Codex review's `review` job runs
on `gizlet-orbstack-arm64` using the runner's `CODEX_RESPONSES_API_ENDPOINT`
environment variable (no `OPENAI_API_KEY` secret is required). Every build,
test, package and release job runs on the self-hosted runner that the `RUNNERS`
organization variable names for its platform. `RUNNERS` is a JSON object whose
values are `runs-on` strings, normally ARC scale set names:

```json
{
  "default": "...",
  "linux-x64": "...",
  "linux-arm64": "...",
  "macos-x64": "...",
  "macos-arm64": "...",
  "windows-x64": "...",
  "windows-arm64": "..."
}
```

`default` runs platform-independent build jobs such as version checks and
publishing. A job looks its runner up with
`fromJSON(vars.RUNNERS || '{}')['<key>'] || '<github-hosted label>'`, so a
missing key falls back to the matching GitHub-hosted runner until that
platform's self-hosted runner exists.

Self-hosted runners must be in a runner group that allows public
repositories. Every public repository requires approval for workflows from
outside collaborators, and gated workflows never build fork pull requests.

## Organization defaults

`scripts/apply-repo-settings.sh` applies the pull-request defaults. It is
idempotent; run it with `--dry-run` first, and again after creating a
repository or adding the Codex review caller to one.

| Setting | Where |
| --- | --- |
| Squash merging only; commit message is the PR title and description; auto-merge allowed; merged branches are deleted | Repository settings, every non-archived repository |
| Workflows from outside collaborators' PRs need approval | Repository Actions settings, public repositories |
| Default branch requires `Codex Code Review`; administrators can bypass | Branch protection, public non-fork repositories that call the reviewer (private repositories need a paid plan) |
| The same, organization-wide | Organization rulesets in `rulesets/`, applied only on a paid plan |

Repository-specific checks, such as a build, stay in each repository's branch
protection; the script keeps them when it adds `Codex Code Review`.

## Triggers and commands

Every run starts from a PR comment. Opening, pushing to, reopening or marking
ready a pull request whose branch is in the repository makes triage comment as
gizlet-bot, one command per line, for the new head:

```text
/ci
/codex-review

<sub>Triage for `1a2b3c4`. Comment a command on its own line to run it again.</sub>
<!-- gizlet-triage head_sha=... -->
```

Drafts and fork pull requests get no comment. To run a workflow again, or for
a draft, post a new PR comment with the command on its own line (not quoted
and not in a code block); one comment can hold several commands.

| Command | Effect |
| --- | --- |
| `/ci` | Runs the repository's command-gated CI and reports its check. |
| `/codex-review` | Codex reviews the diff and reports `Codex Code Review`. |

Triage never dispatches a workflow. Each gated workflow listens to
`issue_comment` itself, and every new comment starts it; a job-level `if`
skips comments without its command, so these runs show as skipped. When a
comment holds the command, `pr-check-start.yml` (or the reviewer) accepts it
from a user with `write`, `maintain` or `admin` permission, or from
gizlet-bot, and checks that the PR is open and, for CI, from a branch in the
repository. A gizlet-bot comment applies only to the head in its marker: after
a newer push, the older comment runs nothing. Accepted comments receive 👀 and
then 👍 or 👎 with the result; refused ones receive 😕. Edited comments,
comments from other bots, and comments without a command are ignored.

Every check is attached to the head commit it ran for. A writer can also run a
workflow manually from the Actions tab with a PR number.

## Codex code review

The reviewer only reviews code. It does not evaluate PR titles, descriptions,
or linked Issues. It runs for a `/codex-review` comment, from gizlet-bot on PR
updates or from a writer; a writer can also dispatch it manually. A request for
a head that is no longer the PR head is skipped.

Each review creates a `Codex Code Review` check and posts a native PR review
with inline comments.

| Severity | Meaning | Default effect |
| --- | --- | --- |
| P0 | Must not merge: build/boot break, data loss, security hole | Fails the check |
| P1 | Real bug or regression likely to be hit | Fails the check |
| P2 | Edge-case bug or meaningful risk | Comment only |
| P3 | Minor issue with concrete benefit | Comment only |

The check also fails when the diff exceeds `max-diff-bytes`, the head moves
during the review, or Codex does not return a valid result.

- The workspace is the trusted base branch. The PR head is fetched as Git
  objects only to produce a diff and is never checked out or executed, so fork
  PRs can be reviewed.
- Codex runs on `gizlet-orbstack-arm64` through `openai/codex-action` against
  the runner-provided `CODEX_RESPONSES_API_ENDPOINT` with the `:read-only`
  permission profile and without sudo. The diff is treated as untrusted input.
- Mentions in model output are neutralized before publishing.

| Input | Default | Purpose |
| --- | --- | --- |
| `model` | `gpt-6.1-sol` | Codex model |
| `effort` | `medium` | Reasoning effort |
| `codex-version` | `0.163.0` | Exact Codex CLI version |
| `max-diff-bytes` | `2000000` | Largest reviewed diff |
| `blocking-severities` | `P0,P1` | Severities that fail the check |
| `review-instructions` | empty | Repository-specific review guidance |
| `command` | `/codex-review` | Comment command |
| `pull_request_number` | empty | PR number for `workflow_dispatch` |
| `head_sha` | empty | Expected head for `workflow_dispatch` |

Codex also follows `AGENTS.md` and `CLAUDE.md` files on the base branch.

## Command-gated CI

CI that executes pull-request code runs in a workflow with three jobs:

1. `start` calls `pr-check-start.yml` for a new PR comment whose body contains
   the command, or for a writer's `workflow_dispatch` with
   `pull_request_number` (and optionally `head_sha`). It authorizes the
   request, refuses fork PRs unless `allow-forks` is true, then creates the
   named check on the PR head.
2. The caller's own job checks out `needs.start.outputs.head_sha` with a
   read-only token and no secrets, and builds or tests it. It runs when
   `start` accepted a request, or for pushes and branch dispatches, where
   `start` is skipped; never for a comment that `start` skipped.
3. `finish` calls `pr-check-finish.yml` with the job result to complete the
   check.

Grant `start` and `finish` `checks: write` and `pull-requests: write` (their
API calls need it), give triage `contents: read` and `pull-requests: read`
(it comments with gizlet-bot's token), and the review caller `checks`,
`issues`, and `pull-requests` write, as in the templates.

Gated workflows have no `pull_request` trigger. Comment and dispatch events
always run the workflow file from the default branch, so a PR cannot weaken its
own required check by editing the workflow. Push builds of the default branch
run the job directly and may save caches; PR builds should only restore them.

## Releasing to Gizlet Store

`version` in `gizlet.toml` is the plain version the developer maintains, such
as `0.2.0`, or an upstream version plus a packaging revision for a port, such
as `1.20.4.5`. It never has a `-` or `+` suffix; CI adds one.

| Run | Version | Store channel | Publishes |
| --- | --- | --- | --- |
| Pull request | `0.2.1-dev.<run number>` | — | Nothing: tests and packages only |
| Push to `main` | `0.2.1-dev.<run number>` | dev | A GitHub pre-release tagged `v0.2.1-dev.<run number>` on the pushed commit, indexed on the Store; then older development releases and their tags are deleted |
| Tag `v0.2.1` pushed on `main` | `0.2.1` | stable | A GitHub Release, indexed on the Store. Fails when the tag is not `v<version>` or its commit is not in `main`'s history |
| Rerun of the latest run on `main` | The same version | dev | Reuses the tag when it points to the same commit; retries a failed release |
| Dispatch on an existing `v*` tag | The tag's version | The tag's | Checks the Release's files, then indexes it again. A development tag must already have a published Release: only `main` creates them |

Every push to `main` publishes, documentation-only merges included, and adds
no commit. Only the latest development release is kept; stable releases are
never deleted. To release a stable version, tag a commit on `main`, then open a
pull request that raises `version`:

```bash
git tag v0.2.1 COMMIT && git push origin v0.2.1
```

Until `version` is raised, `main` keeps publishing `0.2.1-dev.N`. That sorts
below `0.2.1` in semver, so devices do not offer it as an update.

### Adding it to a repository

Choose **Release to Gizlet Store (channels)** under **Actions → New
workflow**. Replace the package step with the repository's test and build
commands. Upload the packages as a same-run artifact with the `.gzl` files (and
any versionless `<id>-assets-<name>.gzla` shared asset packs declared by
`[[assets]]` in `gizlet.toml`) at its root. The default artifact name is
`gizlet-packages`. The
[package format](https://github.com/gizlet/gizlet/blob/main/docs/gizlet-toml.md)
defines the release asset names and the package contents.

- Every job that builds packages, on any platform, runs
  `gizlet/.github/.github/actions/version@latest` right after checkout. It
  reads `version`, fails on a suffix, and outside a `v<version>` tag writes
  `<version>-dev.<run number>` into the runner's copy of `gizlet.toml`, never
  committed, so `manifest.json` and the package names carry the full version.
  Steps that need the version read the action's `version`, `tag` and `channel`
  outputs instead of `gizlet.toml`.
- The template's `concurrency` (`store-ci-${{ github.ref }}`,
  `cancel-in-progress: true`) makes a newer push to the same branch or pull
  request cancel the whole older run, including a release in progress. A
  cancelled run leaves at most one draft Release, which the next run on `main`
  deletes before it publishes. Tag runs have their own ref and are not
  cancelled by `main`.
- Do not set `paths` or `paths-ignore` on the `push` trigger.
- For a game with standalone desktop downloads, put its tested `.dmg`, Windows
  installer `.exe`, and `.gzl` files at the artifact root and pass
  `desktop-installers: true`. Both channels' Releases carry them.
- Grant the `release` job `contents: write` and `id-token: write`. Private
  repositories also need the
  [gizlet-bot GitHub App](https://github.com/apps/gizlet-bot) installed so the
  Store can read the release. Indexed private releases are distributed through
  the Store.

`store-channels.yml` runs four jobs on GitHub-hosted runners with `gh`, `curl`,
and `jq`:

| Job | Does |
| --- | --- |
| `verify` | Resolves the version, tag and channel with the version action. On `main` it requires the run's commit to still be `main`'s head, so an older run cannot replace a newer development release; on a tag it requires the commit to be in `main`'s history. Other refs release nothing. |
| `release` | Validates `[[assets]]`, any hosted `.gzla` shared asset packs (`asset.json`, `CHECKSUMS`), and Schema 4/5 `.gzl` manifests (including `download = false` local slots) against `gizlet.toml`. On `main`, first deletes development drafts left by cancelled runs. A published Release only has its files checked (a rerun). Otherwise it creates a draft (a development one with `--prerelease --target <commit>`), uploads every `.gzl` and `.gzla` file once and publishes it; GitHub then creates the development tag on that commit. An existing tag must point to the same commit. |
| `publish` | Submits the tag to `POST https://gizlet.io/api/v1/publish` with GitHub Actions OIDC and waits for the Store checks to reach `ready`. |
| `prune` | After a development release from `main` is `ready`, deletes every other `v*-dev.*` Release with `gh release delete TAG --cleanup-tag --yes`. |

The Store puts a version with a pre-release suffix in the dev channel and the
rest in stable. A `ready` release is installable by link; add `?channel=dev` to
the install API for development releases. Store warnings, including a missing
icon, can leave a gizlet unlisted. The workflow's `version`, `tag` and
`channel` outputs let a later job, such as one uploading source archives,
attach files to the published Release.

### store-release.yml

Repositories that have not moved to channels, and outside developers, keep
calling `store-release.yml` from the **Release to Gizlet Store** template. It
publishes only when a push to `main` changes `version`, creating `v<version>`
at the built commit; an unchanged version skips publishing. A matching tag, or
dispatching the workflow on it, retries a release. It takes the same inputs and
permissions as `store-channels.yml`.

## Uploading to a hosted gizlet

A hosted gizlet (`gizlet.io/<owner>/<slug>`) is published by uploading
packages to gizlet.io rather than through GitHub Releases; Gizlet keeps its
version numbers. Once its owner binds a GitHub repository to it in the
publish console at gizlet.io/publish, that repository's Actions can upload
development builds. The
[hosted publish API](https://github.com/gizlet/gizlet/blob/main/docs/hosted-publish.md)
describes keys, builds and the endpoints.

Choose **Upload to Gizlet (hosted gizlet)** under **Actions → New workflow**,
replace the package step with the repository's test and build commands, and
add the gizlet's key to `gizlet.toml`:

```toml
hosted = "gizlet.io/idy/rocket-snail"
```

`hosted-build.yml` runs one job on GitHub-hosted `ubuntu-24.04` with
`contents: read` and `id-token: write`. It fails unless the run is a push to
the default branch and the commit is still its head, then sends
`gizlet.toml` to `POST /api/v1/hosted/inspect`, hashes the store art files and
any local `.gzla` shared asset packs, opens a build with GitHub Actions OIDC
(audience `https://gizlet.io/api`) to obtain build `#N`, resolved asset hashes,
and a per-build `upload_token`, stamps `<version>-dev.N` (and Schema 4/5
`manifest.assets` when declared, preserving `download = false` local slots) into each `.gzl`'s `manifest.json` and
`CHECKSUMS` locally (zero-copy over unchanged ZIP entries), registers the final
package digests, uploads only missing blobs concurrently in 16 MiB parts
(skipping unchanged `.gzla` blobs already stored in R2), submits the build, and
waits for the Store's read-only checks. The step summary shows the build's tag
(`v<version>-dev.<build>`), uploaded vs. reused asset packs, its share link and
any error. Only development builds come from Actions: switching the stable
pointer stays in the publish console or `gizlet-publish.py`.

| Input | Default | Purpose |
| --- | --- | --- |
| `artifact` | `gizlet-packages` | Same-run artifact with the `.gzl` (and any `.gzla`) files at its root |
| `reuse-assets` | `false` | Reuse hosted `[[assets]]` (`download = true`) `.gzla` packs absent from the artifact from the latest ready release (`0 B` uploaded) |
| `site` | `https://gizlet.io` | Site to upload to |
| `timeout-minutes` | `10` | Minutes to wait for the checks after submitting |

Its outputs are `build`, `tag`, `version` and `share-url`. Package version
numbers do not matter: `upload.py` patches the assigned `<version>-dev.<build>`
into each `.gzl` before uploading, so the version action is not needed.

## Development

```bash
node --test .github/scripts/pr-command/test.mjs .github/scripts/codex-review/test.mjs .github/scripts/version/test.mjs
python3 -m unittest discover -s .github/scripts/hosted-build -p 'test_*.py'
python3 -m unittest discover -s .github/scripts/store-release -p 'test_*.py'
```

After merging a change to `main`, move the tag:

```bash
git tag -f latest origin/main && git push -f origin latest
```
