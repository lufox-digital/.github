# Agent Guide — lufox-digital/.github

Organization-level community health files, reusable GitHub Actions workflows,
and the repository templates under `templates/` that consumer repos are kept in
sync with: `go-app`, `go-lib`, `php-module`, `skill` and `typo3-extension`.

## Template-drift sync

Each template's `templates/<template>/.github/` tree is the source of truth for
the `.github/` tree of the repositories that consume it. A repository declares
itself a consumer by carrying `.github/template.yaml` (`template: <name>`);
`scripts/list-consumers.py` discovers the consumers from the organisation, so
there is no hand-written consumer list. Drift between a consumer and its
template is detected and reconciled by dedicated tooling:

- **Enforce:** each consumer runs `check-template-drift.yml` on its pull
  requests and pushes; it fails when a governed file differs from the template.
  YAML files are compared as parsed documents (`scripts/drift_compare.py`), so a
  change that only touches comments is reported as cosmetic, not as drift. A
  workflow file that differs only in the full commit SHA of the same action, in
  a job-level or step-level `uses:`, gets its own notice and does not fail
  either. Tags, branches, short SHAs and any further difference still fail.
  That SHA is checked online (`scripts/pin_reachability.py`) with the job's
  token, because GitHub serves a fork's commit through the parent repository: a
  commit in no branch or tag of the action's repository fails the check, and a
  pin that could not be checked gets a `was not verified` warning instead of the
  notice. The check is a treeless clone of the action and a listing of its
  commits; do not replace it with the compare API or a lookup of the SHA, for the
  reasons in that file. `scripts/check-drift.sh` checks only with `GITHUB_TOKEN`
  or `GH_TOKEN` set; without one it fetches nothing and warns the same way.
- **Detect:** `.github/workflows/drift-scan.yml` runs weekly (Mon 06:00 UTC) and
  on `workflow_dispatch` (with an optional `template:` input that limits the
  scan to one template's consumers). It auto-opens
  `Template drift: <repo> vs <template>` issues and auto-closes them once drift
  is gone — so after merging fixes, dispatch the scan to close immediately
  instead of waiting for the next schedule.
- **Fix:** `scripts/sync-template.sh <template> lufox-digital/<repo>`
  SSH-clones the consumer, copies the template `.github/` tree, commits with
  `-S --signoff`, pushes a `sync/...` branch, and opens a draft PR
  (`--no-draft` for a ready one; `--trailer "Key: Value"`, repeatable, adds
  commit trailers). Only drifting
  files change. `.github/template.yaml` is created on first sync only and never
  overwritten — it carries each repo's `intentional-drift:` state.
  `scripts/sync-all-consumers.sh [--template <name>] [--dry-run]` runs it for
  every consumer.
- **Fix automatically:** `.github/workflows/template-sync.yml` runs weekly
  (Mon 07:00 UTC, skill template) and on `workflow_dispatch` (`template:`,
  `dry-run:`, default on; `repository:` limits a run to one consumer). Per
  consumer it runs `sync-template.sh --apply-to` on a checkout, then
  `scripts/sync_template_pr.py` commits the change through the GraphQL API
  (signed by GitHub) to `sync/template-<template>`, opens or reuses the pull
  request, waits up to 50 minutes for its checks and for the approval of the
  consumer's `auto-merge-deps.yml`, and merges it (on a merge-queue branch:
  enqueues it). `auto-merge-deps.yml` only approves sync pull requests of the
  app; it never merges them. `template-sync.yml` runs as the
  netresearch-project-bot app, which needs Contents, Pull requests and
  Workflows write.
- **Failed checks on a sync pull request of the app** (branch
  `sync/template-<template>`; a run never touches one that
  `scripts/sync-template.sh` opened): it stays open. When a later
  `template-sync.yml` run finds that it still carries the same change and that
  the consumer's default branch has commits the sync branch lacks, the run
  closes it and opens a new one on the current default branch, because GitHub
  does not repeat the checks when that branch is repaired. The run leaves it
  open when a person may have stopped it: a draft, a hold label, a request for
  changes, a dismissed review, a removal from the merge queue or a commit by
  somebody else. After a change of the template, only the hold label and the
  foreign commit still protect it. So to stop a sync pull request, set
  `deps-no-automerge`. When a reusable workflow of another repository caused the
  failure and the consumer's default branch has no newer commit, re-run all jobs
  by hand after the repair.
- **Scope:** templates carry only what every consumer of that template needs.
  Dependency updates come from Renovate; the templates ship no
  `dependabot.yml`. A consumer that needs a file to differ from its template
  lists the path under `intentional-drift`. Before adding a file to a
  template, check whether the tool that reads it can fetch it from a central
  place at run time: the `zizmor.yml` reusable installs this repository's
  `.github/zizmor.yml` in any consumer that has none, so that config left the
  templates. A file the tool can fetch does not belong in every consumer, and
  prose that has to be authoritative belongs in the reusable it documents,
  where it exists once.
- **Adding or changing a template file:** measure first. Run
  `sync-template.sh <template> <repo> --apply-to <checkout>` on every consumer
  and sort each into unchanged, overwritten and created. Land the consumers'
  `intentional-drift` entries before the template change, ahead of the Monday
  run, then dispatch `template-sync.yml` with `dry-run` and compare. A consumer
  workflow that the change removes or renames may be a required check in
  classic branch protection, which `rules/branches/main` does not show.
- **Order of a template rollout:** after the merge of a template change, a new
  run of `drift / Template drift` fails in every consumer that the change makes
  differ, on `main` and on pull requests, until that consumer is synced. Where
  the check is required (t3x-nr-vault), nothing merges until then. So:
  1. Open the consumers' sync pull requests before the merge, with
     `scripts/sync-template.sh <template> <owner/repo>` from a checkout of the
     template branch. `template-sync.yml` cannot do this: it is a dry run on
     any ref but `main`. Leave them as drafts and let their other checks run.
     Neither tool deletes a file that left the template: `git rm` it in each
     consumer.
  2. Merge the template change.
  3. Re-run the drift job of each sync pull request where it failed, mark the
     pull request ready and merge it. Start with the consumers that require the
     check or have waiting pull requests.
  4. Update every other open pull request whose drift check is red with the
     new base branch. A re-run alone tests the old merge ref.

  Without this order the rollout of #714 took almost six hours for 26
  consumers and held up pull requests in two of them.

## Stuck Renovate pull requests

Renovate merges only green pull requests; a red one stays open and notifies
no one. `.github/workflows/renovate-stuck.yml` runs daily (06:30 UTC) and on
`workflow_dispatch` (with an optional `days:` input, default 3). It runs
`scripts/renovate-stuck.py`, which opens one `Renovate stuck: <owner/repo>`
issue per repository whose Renovate pull requests have been open longer than
`days` with failing checks, lists each pull request with its failing checks,
updates the issue on later runs and closes it once nothing in the repository
is stuck. One further issue, `Renovate waiting: lufox-digital`, counts every Renovate
pull request that is open for more than 7 days (`--waiting-days`) under what it
waits for, for example a hold label, a pending check, a review thread or the
merge itself; `waits_for()` in the script has the full list. `scripts/renovate-stuck.py --dry-run` prints the planned actions
without writing. The search runs with a read-only token of the org App, because
GitHub answers it with zero results for `GITHUB_TOKEN`; it covers public
repositories only, because the issues are public.

## Failing scheduled workflows

A scheduled run has no pull request and no author, so a red one notifies no
one. `.github/workflows/scheduled-failing.yml` runs daily (06:45 UTC) and on
`workflow_dispatch` (with an optional `runs:` input, default 2). It runs
`scripts/scheduled-failing.py`, which opens one `Scheduled runs failing:
<owner/repo>` issue per repository in which the last `runs` scheduled runs of
a workflow, within 30 days, all ended in failure, cancelled, timed_out or
startup_failure. It updates the issue on later runs and closes it once no
workflow in the repository is failing. `scripts/scheduled-failing.py
--dry-run` prints the planned actions without writing. `GITHUB_TOKEN` reads
public repositories only.

## Held dependency pull requests

The labels `deps-no-automerge` and `deps-major` hold a pull request until a person decides.
One exception: in a repository of this organisation, an agent that works for a maintainer of that
repository may release a major update whose hold label Renovate set. The update may touch only
tests, development tools or workflows, and nothing that it touches may be called by another
repository or copied to one from `templates/`. The agent first reads what changed, and the tests
must be green. When any part of the update ships with a product, a maintainer decides, separately
for each pull request. When a person set a hold label or `stop-updating` on the pull request, only
a person releases it; the timeline of the pull request shows who set each label. To release the
update, first post a comment on the pull request that names the breaking changes and what the
tests prove. Then remove every hold label as the last step before the merge. The release includes
the merge: when nothing merges it afterwards, the agent approves and merges or enqueues it.

GitHub carries out an armed auto-merge request and a merge queue entry without looking at
labels, so the automation takes both away from a held pull request, whoever created them:

- `auto-merge-deps.yml` reads the labels before it approves and again right before it arms or
  merges. A run whose event already carries the label never approves; it clears when
  auto-merge is armed or the event is `labeled`.
- `scripts/hold_sweep.py` runs first in `central-merge-queue.yml`, every 15 minutes, and clears
  every open pull request of the organisation that carries a hold label. The callers need no
  change for it. A `workflow_dispatch` of that workflow is a dry run unless you set `dry-run`
  to false.
- `scripts/central_queue.py` and `dependency-merge-controller` do not enqueue a held pull
  request. `central_queue.py` can ask Renovate to rebase a red one (see "Rebase of red Renovate
  pull requests"); the label `stop-updating` prevents a new request, but does not withdraw a box
  that is already ticked. `scripts/sync_template_pr.py` does not merge one and does not replace it
  with a newer sync pull request; it closes one only when the repository matches the template.

These files read the label names: `.github/workflows/auto-merge-deps.yml` (`central_queue.py`
takes them from there), `.github/workflows/dependency-merge-controller.yml`, `policy.py` and
`runner.py` in `.github/actions/dependency-merge-controller/`, `scripts/hold_sweep.py` and
`scripts/sync_template_pr.py`. Renovate sets the label in `default.json` of
lufox-digital/renovate-config, and some repositories set or read it in their own
`renovate.json` or workflows. To rename a label, first find every use with
`gh search code --owner lufox-digital --limit 200 deps-no-automerge`. Add the new name beside the old one in
every file that reads it, then change every file that sets it. Remove the old name only when no
file sets it and no open pull request carries it.

Renovate does not read these labels. The body of its pull request says under "Automerge" whether
it may merge the update. When it says "Enabled", Renovate can merge or enqueue the pull request
on its own later run although the hold label is set. Unless the rebase box in the description is
ticked, it leaves a pull request alone that carries the label `stop-updating`, so set both
`deps-no-automerge` and `stop-updating` there. Either label can be missing in a repository; create
a missing one first with
`gh label create <label> -R <owner>/<repo>`. When it does not say "Enabled", Renovate does
not merge the pull request and does not need the second label.

A repository whose own workflow merges dependency updates without calling `auto-merge-deps.yml`
or `dependency-merge-controller` ignores the hold labels, and the sweep can come too late there.
Before you rely on a label in such a repository, replace its workflow with a caller of
`auto-merge-deps.yml`; `templates/go-lib/.github/workflows/auto-merge-deps.yml` is an example.

The label is not an immediate stop everywhere. In a repository whose caller of
`auto-merge-deps.yml` does not start on the `labeled` event, a pull request that is already
armed or queued can still merge until the next sweep, about 15 minutes or more when GitHub
delays the schedule. To stop it at once, set the labels and then: if it is in the merge queue,
remove it from the queue on its page; if auto-merge is armed, run
`gh pr merge --disable-auto <pull request URL>`.

A caller of `auto-merge-deps.yml` closes this gap with
`types: [opened, synchronize, reopened, labeled, auto_merge_enabled]` under
`pull_request_target`, as this repository's own trigger does. In a repository that follows a
template, change `templates/<template>/.github/workflows/auto-merge-deps.yml` here instead,
because a sync overwrites an edit in the consumer; the section "Template-drift sync" says how
the change reaches the consumers. A caller job whose own `if:` admits only bot actors
also has to admit `labeled` and `auto_merge_enabled` events caused by a person.

Removing the label releases the pull request: when its head commit is already approved and
green, automation can enqueue it without another step. So review a held pull request first and
remove the label (and `stop-updating`, if set) last. When nothing merges it afterwards, approve and merge or enqueue it by hand.

## Central merge queue

On a merge-queue branch `auto-merge-deps.yml` approves a Renovate update, clears an armed
auto-merge request (GitHub would enqueue on the required checks alone) and ends without waiting
for the checks (#639). It still waits, 15 minutes by default, for a Dependabot update, for a
branch whose rules it cannot read, for a pull request whose head or auto-merge request it cannot
read after approving it, and for a caller in another organisation. The central job is therefore what enqueues the Renovate updates this job does not
wait for; when it does not run those stay approved and open, unless Renovate itself arms
auto-merge again or enqueues them on a later run of its own.
`.github/workflows/central-merge-queue.yml` runs
every 15 minutes (minute 7, 22, 37 and 52) and on `workflow_dispatch` (the `dry-run`
input defaults to true). It runs `scripts/central_queue.py`, which searches the
organisation for open Renovate pull requests, keeps those whose base branch has
a merge queue (`isMergeQueueEnabled`), re-checks the conditions of
`auto-merge-deps.yml` and enqueues the ones that pass; it prints one line with
the decision per pull request. The check query and the programs that reduce it
are read from `auto-merge-deps.yml`, not copied. A pull request without a
`renovate/stability-days` status passes that one condition. It authenticates
with the org App behind `PROJECT_APP_ID`, which needs Contents, Pull
requests and Workflows write (a pull request that changes `.github/workflows`
is refused for a token without Workflows) and Checks and Statuses read on all
repositories; the mint step asks for exactly these five. A refused mint fails
the run, because without the token nothing is read or enqueued. Pull requests with a review
that asks for changes are skipped. So is one the merge queue removed: for any reason but a person's it waits
until 24 hours after the latest removal and is then tried once more, so a real failing
merge_group check costs one merge-group run per day. After `checks_timed_out` it waits only
2 hours, because a merge group that did not finish in time says nothing about the update. A new
head that Renovate pushes after a removal waits as long. After a removal by a person
(`manual`) the job does not enqueue it, a newer head included: a person enqueues
it by hand or closes it. The latest removal decides, so a later removal with another
reason (the queue's own, after a person requeued it) ends that hold and counts as any other removal. The job acts only where auto-merge-deps.yml is the active path. At most once per run and repository it
reads the default branch's `.github/workflows` files and skips the repository's pull requests
when any workflow calls `dependency-merge-controller` (its prepare phase approves as
github-actions too, and it enqueues itself; each workflow is parsed with yq and a call with `observe-only: true`, as boolean or string, does not count, since observe mode never approves or enqueues, while any other value or an expression does; a workflow file whose parsed `on:` holds only `workflow_call` is a reusable definition and calls nothing, such as this repository's own `dependency-merge-controller.yml`) or when none calls `auto-merge-deps.yml` (read from the parsed `jobs.<job>.uses`, so a quoted key counts and a line in a `run:` block does not); a failed
read is an error for each of its pull requests that is otherwise ready or due for a rebase request. The repository decision is made when the first pull request of the repository passes every other condition for the enqueue or for a rebase request, before anything is changed, and is cached: a repository without such a pull request costs no workflow read, and a pull request that is not ready is reported with its own reason. The order of the pull requests is alphabetical, rotated by `GITHUB_RUN_NUMBER` modulo their count (the start index is logged), so a run cut short by its deadline while it reads them does not always drop the same tail. The rebase requests come after this loop, so such a run makes none, and the pull requests due for one count as unfinished; a dry run needs no call for them and still lists those it found. Known limit: a repository that wraps `dependency-merge-controller` in its own reusable workflow (a file with only `workflow_call`) is not recognised as a controller user; none exists in lufox-digital (code search `dependency-merge-controller org:lufox-digital path:.github/workflows`, 2026-12-19: 6 files, the 4 outside lufox-digital/.github are triggered by `pull_request_target` or `workflow_run`). Before every gh call the script computes the time left to its deadline (`CENTRAL_QUEUE_MAX_MINUTES`), caps the call's timeout at it (90 seconds at most) and stops with the rest counted as unfinished when under 30 seconds are left. The head must also carry a completed, successful
check run named "… / Auto-merge dependency PRs" (the auto-merge-deps job leaves it on the head
commit, measured on four open Renovate pull requests on 2026-12-19). This repository's own pull requests count too: its `auto-merge-deps.yml` is a caller when its parsed `on:` key has `pull_request_target` (the self trigger); the check run there is named "Auto-merge dependency PRs" (measured on lufox-digital/.github#659). Right before the enqueue the pull request and its checks are read again and decided again with the same function as the first time (open, draft, queued, labels, reviews, removal, checks); the checks query selects the commit oid and a result that describes another commit than the head is a skip; a different decision is the one that holds and its line says so, and an auto-merge request armed in between or a moved head is a skip. The
search accepts a count that moved between its pages and fails only at its 1000-result
cap or when a page fails; a result shorter than the counts of its first and last page
is a `::warning::` naming all three numbers, and the pull requests found are decided
(a missed one waits for the next run); one pull request that raises an unexpected
exception is an error of its own and the rest are still decided. Only a refusal about the pull request's own
state is a skip at the enqueue: a GraphQL error of type UNPROCESSABLE, or an error
whose message matches a known wording. Every other error fails the run: INTERNAL,
NOT_FOUND and untyped errors, permission, authentication, rate-limit and transport errors,
the missing Workflows permission included. Tests: `scripts/test_central_queue.py`.

### Rebase of red Renovate pull requests

Renovate turns `rebaseWhen=auto` into `conflicted` when the base branch has a merge queue
(`determineRebaseWhenValue` in its `lib/workers/repository/update/branch/reuse.ts`). A pull request
that failed because the base branch was broken therefore stays red after the repair, and ten of them
use up `prConcurrentLimit`, which also holds back lock file maintenance. `scripts/central_queue.py`
closes this gap: for a pull request it skips because of a failed check, and for a held one with a
failed check, it ticks the rebase box in Renovate's description. The run prints `request rebase`, or
`would request rebase` in a dry run. When one of these conditions does not hold, the skip line ends
with `no rebase requested: <reason>`:

- The label `stop-updating` is not set, and every commit has Renovate as author and Renovate or
  GitHub as committer. On request Renovate rebuilds even a branch that somebody changed, and it obeys
  the box although `stop-updating` is set.
- The base branch has commits that the head lacks, and the head commit is older than 24 hours.
- On the base branch, no check that is required for the pull request and no check that failed on the
  pull request is red in its newest finished run that was not skipped. A skipped run decides only
  when the last five commits of the base branch have no other run of the check. Each required check
  that is reported on the head has a green or skipped run on these commits.
- On the base branch, the green run of a check that failed on the pull request finished after the
  latest failed run of that check on the pull request. An older green run proves no repair, because
  the result of an audit changes with the advisories. A required or failed
  check that has an unfinished or cancelled run there and no green one stops the request, also when
  another run of it was skipped. A failed check that is not required and has no run there at all is
  ignored, unless none of these checks has a green or skipped run there. Runs for a pull request do
  not count. The failed checks matter where only `dco / DCO` is required.
- No rebase was requested for this base commit before, and none for another one in the last 7 days.
  A box that a person ticked counts for the 7 days. Together with the 24 hours this bounds the runs
  that an update with a fault of its own costs.
- The description has exactly one rebase box, and it is not ticked. The description also holds the
  release notes of the dependency, so the script accepts the box only as the line Renovate writes
  under its last heading `### Configuration`.
- No review asks for changes. Without a hold label the first read already skips the pull request for
  this, and its line does not mention a rebase; the line of the second read does.
- Renovate does not merge a held pull request itself. The script reads that from exactly one line `**Automerge**: Disabled …` between that heading and the
  box. Renovate ignores the hold labels, so a held pull request that turned green could merge.
- The job acts in the repository (see "Central merge queue"), the pull request is still open, not a
  draft and not queued, and neither its head nor the base branch has moved when both are read again
  before the edit. The labels (`stop-updating` and the hold labels), the reviews and the description
  are read again there too.

One run asks for at most four rebases (`REBASES_PER_RUN`), because each one starts a whole CI run and
a repaired base branch can make many pull requests due at once. The run decides them after all other
pull requests, the oldest head commit first, and prints `waits for a later run` for the rest once the
four places are taken. When the deadline ends the run before that, the remaining ones get no line and
count as unfinished. A pull request that the second read rules out, because it changed or its base
branch moved, takes none of the four places. One that ends in an error does, also when only the
second read failed: after a failed edit the box can be ticked although the answer was lost.

A red pull request that is skipped for an earlier reason is not considered, and its line says nothing
about a rebase: no approval of the head, a review that asks for changes, a removal from the queue
that still holds it, or `renovate/stability-days` not passed. For a held one only the last of these
has that effect.

A held pull request is included because the hold stops the merge, not the update: it takes one of
the ten places too, and the person who decides needs a result that is about the update.

The state is the edit history of the description on GitHub (`userContentEdits`). The edit writes
`<!-- central-queue rebase-base:<commit> -->` beside the box. Renovate replaces the description on its
next run, but the revision stays readable, also when Renovate cleared the box without a new head. A
box that is still ticked is never ticked again. If a person deletes a revision, the script makes no
further request for that pull request.

The box is used and not the label `rebase`, which Renovate reads as well: the label cannot carry the
base commit, so the request and its record would be two writes, and one could fail.

Known limits:

- A commit that a person pushes between the request and Renovate's next run is discarded, as with a
  box ticked by hand.
- The script cannot tell a broken base branch from an update with a fault of its own. Such an update
  is rebased too, and each time costs one full CI run.
- An audit can turn red again on the base branch after its last green run there. Until a newer run on
  the base branch shows this, each pull request that is due gets one wasted request. Its next request
  needs a green run on the base branch that is newer than the new failure, and it waits 7 days.
- A pull request whose failed run finished after the last green run of that check on the base branch
  gets no request, also when the base branch was already repaired. It waits for the next green run of
  the check there.

## Release version check

`.github/workflows/release-version.yml` checks a release pull request: one whose
head branch starts with `release/v` or whose title starts with `chore(release)`.
The branch must be `release/vX.Y.Z`, the title `chore(release): X.Y.Z`, and that
version must equal what the newest git-cliff computes with `--bumped-version`
from the conventional commits since the last `vX.Y.Z` tag. Below 1.0.0 a
breaking change (`!` in the subject or a `BREAKING CHANGE:` footer) raises the
middle number, and features and fixes raise the last; a repository without a
release tag starts at 0.1.0. Other pull requests pass with a notice, so the
check can be required. On `merge_group` it runs again at the queue's commit,
with the branch and title of the queued pull request read from the API, so a
breaking change queued ahead of a release fails the release there. Callers grant
`contents: read` and `pull-requests: read`.

git-cliff is installed from PyPI at its newest release and called directly;
`ci.yml` installs it the same way for `scripts/test_release_version.py`, which
runs the workflow's step scripts and the real git-cliff on throwaway
repositories, so a git-cliff release that changes the result fails the tests.
The configuration is written into `$RUNNER_TEMP`, and the caller's `cliff.toml`
is not read. git-cliff layers a configuration over its embedded default, which
skips `chore(deps…)` commits, so the workflow sets its own `commit_parsers`. It
also removes `.cliffignore` and `.git-blame-ignore-revs` from the checkout,
because git-cliff drops the commits listed there. `split-commits` defaults to
false, because with it a `BREAKING CHANGE:` footer is dropped.

Below 1.0.0 a release that raises the middle number for features or fixes now
fails: features and fixes go into the last number, and only a breaking change
raises the middle one (decided 2026-11-27). The mismatch with earlier releases
is intended: of the last 17 netresearch/t3x-nr-llm releases (v0.44.0 to
v0.55.1), 12 raised the middle number without a breaking commit and would have
failed (11 of them carried features, v0.52.0 only fixes).

A second gap: when the commits and the changelog disagree, the check fails and
the release author aligns them: add a commit with a breaking marker to the
release branch, or set `skip-reason` together with `skip-version`. Below 1.0.0 a
breaking commit raises only the middle number, so 1.0.0 is released only through
the skip. The skip is logged as a warning and applies only to that version; the
next release pull request fails until both inputs are removed. The workflow
header names the cases from netresearch/t3x-nr-llm 0.35.0, 0.39.0 and 0.41.0.

## Reusable workflows

The reusable workflows under `.github/workflows/*.yml` are consumed across the org. Reference convention:

- **Intra-org callers reference these by `@main` (or a published `@vN` interface tag), never a full-length SHA.** These workflows live in this same org and are kept correct here; SHA-pinning freezes callers on a stale revision and creates per-repo Renovate churn for no security gain. Example: `uses: lufox-digital/.github/.github/workflows/go-check.yml@main` — note the doubled `.github/.github`, since the org repo is literally named `.github`.
- SonarCloud's "pin GitHub Actions to a full-length commit SHA" hotspot is **advisory and wrong for first-party intra-org reusables** — mark it *Safe* rather than SHA-pinning. (SHA-pinning is still correct for third-party, non-org actions.)
- **Third-party actions inside these workflows are SHA-pinned**, so foreign code is pinned where it actually enters: `step-security/harden-runner`, `actions/checkout`, `actions/setup-go`, `oven-sh/setup-bun`, `codecov/codecov-action`, `golangci/golangci-lint-action`, `github/codeql-action` — every one carries a full SHA plus a version comment. Go tools installed with `go install` (gotestsum, go-licenses, gosec) are pinned to a commit the same way. The `@main` above applies to first-party reusables only.
- **The distinction is enforced, not just documented**: `.github/zizmor.yml` sets `unpinned-uses` policies `lufox-digital/* -> ref-pin` and `* -> hash-pin`, and the shared `zizmor.yml` workflow installs that config in any consumer repo that carries none. An unpinned third-party `uses:` therefore still fails an audit.
- Scanners that cannot express that distinction produce first-party noise, and are handled centrally rather than per repo:
  - **CodeQL** `actions/unpinned-tag` — excluded via `query-filters` in the shared `codeql.yml`, with zizmor as the compensating control.
  - **OpenSSF Scorecard** — it has no option to exempt single calls, so the shared `scorecard.yml` leaves calls of `lufox-digital/*` at `@main` out of the alerts that it uploads, and with them four checks that only rate the project ([ADR](docs/design/sha-pinning-policy.md#openssf-scorecard)). The published score still counts them; that is the accepted cost. Its uploading job must keep the id `analysis`. Tests: `scripts/test_scorecard_filter.py`.
- **`auto-merge-deps.yml` is frozen by a test.** `.github/actions/dependency-merge-controller/test_contract.py` pins a byte fingerprint of `.github/workflows/auto-merge-deps.yml` (`test_legacy_reusable_is_unchanged`). The fingerprint ignores only action pins, and `test_contract_comments.py` asserts that pin and numeric version bumps are the only edits that keep it. Any other edit fails the "Dependency controller policy fixtures" check, even a one-word input rename. Change the file only together with the fingerprint, as a deliberate change of the contract. `dependency-merge-controller.yml` carries no fingerprint; tests such as `test_wiring.py` and `test_phases.py` parse its structure instead.

## CI capacity

The organisation is on the GitHub Free plan and stays there (decided
2026-12-09). Free allows 20 concurrent jobs across all repositories, so a
required check can sit queued for a long time while other repositories run CI;
on 2026-12-09 required checks waited up to 160 minutes for a runner. A queued
check is waiting for capacity, not failing: wait for it.

Jobs whose result the `merge_group` run already gave for the same commit skip
the push of the merge queue with
`!(github.event_name == 'push' && github.actor == 'github-merge-queue[bot]')`:
`node-test.yml` and six jobs of `go-check.yml`, listed in its header
(`license-check` still runs there with `enable-tool-build-cache`). Without
the `merge_group:` trigger such a caller on a merge-queue branch gets no run of
these jobs for its default branch. Do not add the condition to a job that
uploads code scanning results or writes a cache of the default branch, or to a
workflow whose push run a release check reads: a run in which every job is
skipped concludes `skipped`, not `success`, and lufox-digital/t3x-nr-vault
requires `success` of `check-template-drift.yml`.
