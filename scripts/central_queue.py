#!/usr/bin/env python3
"""Enqueue approved, green Renovate pull requests of an organisation.

auto-merge-deps.yml approves a Renovate pull request on a merge-queue branch and
does not wait for its checks (#639). This script is what enqueues it: it runs on
a schedule, lists the open Renovate pull requests of the organisation whose base
branch has a merge queue, checks every condition auto-merge-deps.yml checks
before a merge and enqueues the ones that pass. It prints one line per pull
request with the decision.

The conditions come from auto-merge-deps.yml, not from a copy: the check query
and the program that reduces it (CHECKS_QUERY, CHECKS_SELECT) and the program
that reads the hold labels and an armed auto-merge request (HOLD_SELECT) are
read from that file with yq and run with jq, so a change there reaches this
script, and scripts/test_central_queue.py runs them on the same recordings.

Conditions, in the order they are evaluated; the first that fails is the
decision:

- the pull request is open, not a draft and authored by Renovate
- its base branch has a merge queue (isMergeQueueEnabled) and it is not queued
- none of the hold labels is set (read now, not from a payload)
- no review asks for changes (reviewDecision, and the latest review of each person)
- the current head commit carries an approval by github-actions, the account
  auto-merge-deps.yml approves with
- every check run and commit status of the head commit is green: none failed,
  none cancelled without a replacement, none pending, and at least one seen
- Renovate's commit status renovate/stability-days, when there is one, passed
- the repository calls auto-merge-deps.yml and no dependency-merge-controller that
  enqueues itself (read last, because it takes one call per workflow file)

An auto-merge request left on the pull request swallows the enqueue (the call
succeeds and nothing happens), so it is cleared first, as auto-merge-deps.yml
does; when it cannot be cleared the pull request is left alone. The enqueue is
bound to the head commit that was read (expectedHeadOid), so a push in between
is refused by GitHub.

Exit status: 0 when every pull request got a decision, 1 when a read, a clearing
or the enqueue failed for one, or the run ran out of time. A pull request GitHub
refuses to enqueue for a reason in its own state (not mergeable, conflicts,
review required, already queued) is a decision; a missing permission, a rate
limit, a bad credential, a server or transport error and any message not in
that list are failures.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import Any, NoReturn

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/auto-merge-deps.yml"
MERGE_STEP = '.jobs.auto-merge.steps[] | select(.name == "Enable auto-merge")'
LABEL_STEP = '.jobs.auto-merge.steps[] | select(.name == "Read hold labels")'

AUTHOR = "renovate"
APPROVER = "github-actions"
STABILITY_STATUS = "renovate/stability-days"
# GraphQL errors of enqueuePullRequest that describe the pull request: not mergeable,
# conflicts, a review that is required or asks for changes, already queued, draft,
# checks not passing. A message also matching FAULT is never one of them.
# The wordings are the ones GitHub was seen to use; test_central_queue.py names the source of each.
REFUSAL = re.compile(
    r"\bnot mergeable\b|\bmerge conflicts?\b|\bconflicts? with\b|\breview required\b|\brequired review\b|"
    r"\bapproving reviews? (is|are) required\b|\bwaiting on (code owner review|required approvals?|\d+ reapprovals?)|"
    r"\bstale because\b|\brule violations found\b|\brequired status check\b.*\bis expected\b|"
    r"\bbase branch policy\b|\bchanges requested\b|\bis a draft\b|"
    r"\balready (in the merge queue|queued|added to the (merge )?queue)\b|"
    r"\bstatus checks? (are|is) (failing|pending|expected|required)\b",
    re.IGNORECASE)
FAULT = re.compile(r"HTTP [45]\d\d|\brate limit|\babuse\b|\bnot accessible\b|\bbad credentials\b|\bforbidden\b|"
                   r"\bunauthorized\b|\btimed? ?out\b|\bcould not resolve\b|\bconnecting to\b|\bconnection\b|"
                   r"\b(ssl|tls)\b", re.IGNORECASE)
# Seen from enablePullRequestAutoMerge; the token lacks the workflows permission, which a
# pull request that changes .github/workflows needs. A fault of the App, never a decision.
WORKFLOWS = re.compile(r"refusing to allow an? (GitHub )?(App|OAuth App)\b|without .workflows. permission", re.IGNORECASE)
# GitHub's search returns at most 1000 results, however many it counts.
SEARCH_LIMIT = 1000
# Types of a GraphQL error that are about the caller, never about the pull request. Only NOT_FOUND
# was measured here (a read of a bad id); the names below are the ones GitHub is reported to use, and
# FAULT's wordings stay as the second net.
FAULT_TYPES = {"FORBIDDEN", "INSUFFICIENT_SCOPES", "RATE_LIMITED", "RATE_LIMIT", "UNAUTHORIZED",
               "SERVICE_UNAVAILABLE", "MAX_NODE_LIMIT_EXCEEDED", "TIMEOUT"}
AUTO_MERGE_WORKFLOW = "auto-merge-deps.yml"
# The `uses` of a job that calls the shared workflow, read from the parsed jobs.
AUTO_MERGE_USES = re.compile(r"/auto-merge-deps\.yml@")
CONTROLLER_REF = re.compile(r"/dependency-merge-controller(?:\.yml)?@")
AUTO_MERGE_CHECK = "Auto-merge dependency PRs"
YQ_JSON = "-o=json"
CALL_TIMEOUT_SECONDS = 90
READ_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = float(os.environ.get("CENTRAL_QUEUE_RETRY_PAUSE", "5"))

SEARCH_QUERY = """
query($q: String!, $endCursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $endCursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number baseRefName isMergeQueueEnabled
      repository { nameWithOwner } author { login } } }
  }
}
"""

PR_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) { pullRequest(number: $number) {
    id state isDraft headRefOid baseRefName isInMergeQueue isMergeQueueEnabled reviewDecision
    author { login }
    labels(first: 100) { nodes { name } }
    autoMergeRequest { enabledAt }
    reviews(states: APPROVED, last: 50) { nodes { author { login } commit { oid } } }
    latestReviews(first: 50) { nodes { state author { login } } }
    timelineItems(itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT], last: 20) {
      filteredCount nodes { ... on RemovedFromMergeQueueEvent { createdAt reason } } }
  } }
}
"""

DISABLE_AUTO_MUTATION = """
mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId }
}
"""

ENQUEUE_MUTATION = """
mutation($id: ID!, $oid: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $oid}) {
    mergeQueueEntry { id position }
  }
}
"""


class OutOfTime(Exception):
    """The run's deadline is too near to start another call."""


# Set by main(): the time.monotonic() value at which the run must be over, and the least time a new
# call needs. A call that could not finish in the remaining time is not started.
DEADLINE: float | None = None
MINIMUM_REMAINING_SECONDS = 30


class Unreadable(Exception):
    """A call failed or answered something that is not the expected shape."""


class Refused(Unreadable):
    """GitHub refused the call for a reason that lies in this pull request: an error of type
    UNPROCESSABLE or a message that matches REFUSAL. Every other error is a fault of the run,
    INTERNAL, NOT_FOUND and untyped ones included, as are a missing permission, a rate limit,
    a bad credential and a server or transport error."""


def graphql_errors(output: str) -> list[dict]:
    try:
        errors = json.loads(output).get("errors")
    except (json.JSONDecodeError, AttributeError):
        return []
    return [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []


def call_timeout() -> float:
    """The timeout of the next call: the usual one, capped at the time left to the deadline."""
    if DEADLINE is None:
        return CALL_TIMEOUT_SECONDS
    remaining = DEADLINE - time.monotonic()
    if remaining < MINIMUM_REMAINING_SECONDS:
        raise OutOfTime(f"{remaining:.0f} seconds left before the deadline")
    return min(CALL_TIMEOUT_SECONDS, remaining)


def raise_failure(command: list[str], result: subprocess.CompletedProcess) -> NoReturn:
    message = f"{command[0]} exited {result.returncode}: {(result.stderr or result.stdout).strip()[:300]}"
    if WORKFLOWS.search(message):
        raise Unreadable("the App token lacks the workflows permission, which a pull request that "
                         "changes .github/workflows needs; grant it to the installation and request it "
                         "in the mint step: " + message)
    errors = graphql_errors(result.stdout)
    if FAULT.search(message) or any(e.get("type") in FAULT_TYPES for e in errors):
        raise Unreadable(message)
    # gh prints the whole answer on stdout when GraphQL returned errors. Only type UNPROCESSABLE
    # or a wording of REFUSAL is this pull request's state, whatever the rest of the text says;
    # the next run asks again. INTERNAL, NOT_FOUND and untyped errors stay errors.
    if any(e.get("type") == "UNPROCESSABLE" for e in errors) or REFUSAL.search(message):
        texts = [e["message"] for e in errors if isinstance(e.get("message"), str)]
        raise Refused("; ".join(texts) if texts else message.split(": ", 1)[-1].removeprefix("gh: "))
    raise Unreadable(message)


def run(command: list[str], stdin: str | None = None) -> str:
    timeout = call_timeout()
    try:
        result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise Unreadable(f"{command[0]}: {error}") from error
    if result.returncode != 0:
        raise_failure(command, result)
    return result.stdout


def graphql(query: str, fields: dict[str, object], paginate: bool = False) -> Any:
    command = ["gh", "api", "graphql"] + (["--paginate", "--slurp"] if paginate else [])
    for key, value in fields.items():
        command += ["-F" if isinstance(value, int) else "-f", f"{key}={value}"]
    command += ["-f", f"query={query}"]
    try:
        body = json.loads(run(command))
    except json.JSONDecodeError as error:
        raise Unreadable(f"graphql answered no JSON: {error}") from error
    answers = body if paginate else [body]
    if not isinstance(answers, list) or any(
            not isinstance(a, dict) or a.get("errors") or not isinstance(a.get("data"), dict)
            for a in answers):
        raise Unreadable("graphql answered errors or no data")
    return body


def read_with_retries(query: str, fields: dict[str, object], paginate: bool = False) -> Any:
    """A read that failed three times in a row is unreadable; one that did not is not."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return graphql(query, fields, paginate)
        except Unreadable:
            if attempt == READ_ATTEMPTS:
                raise
            time.sleep(RETRY_PAUSE_SECONDS)
    raise AssertionError("unreachable")


def yq(expression: str) -> str:
    return run(["yq", expression, str(WORKFLOW)]).rstrip("\n")


def jq(program: str, document: object) -> Any:
    try:
        return json.loads(run(["jq", "-c", program], stdin=json.dumps(document)))
    except json.JSONDecodeError as error:
        raise Unreadable(f"jq answered no JSON: {error}") from error


class Programs:
    """The queries and programs of auto-merge-deps.yml, read once."""

    def __init__(self) -> None:
        self.checks_query = yq(MERGE_STEP + " | .env.CHECKS_QUERY")
        self.checks_select = yq(MERGE_STEP + " | .env.CHECKS_SELECT")
        self.hold_select = yq(LABEL_STEP + " | .env.HOLD_SELECT")
        if not (self.checks_query and self.checks_select and self.hold_select) or "null" in (
                self.checks_query, self.checks_select, self.hold_select):
            raise Unreadable(f"{WORKFLOW.name} no longer carries CHECKS_QUERY, CHECKS_SELECT and HOLD_SELECT")
        self.repositories: dict[tuple[str, str], str | Unreadable | None] = {}

    def repository_skip(self, owner: str, repo: str) -> str | None:
        """Why this repository's pull requests are not this job's business, read at most once per run,
        when the first of them is otherwise ready.

        The job acts only where auto-merge-deps.yml is the active path: some workflow of the default
        branch calls it, and none calls dependency-merge-controller, whose prepare phase approves
        as github-actions too and which enqueues itself. A failed read is an error for each ready pull
        request of the repository.
        """
        key = (owner, repo)
        if key not in self.repositories:
            try:
                self.repositories[key] = repository_skip_reason(owner, repo)
            except Unreadable as error:
                self.repositories[key] = error
        outcome = self.repositories[key]
        if isinstance(outcome, Unreadable):
            raise outcome
        return outcome


def is_reusable_definition(document: Any) -> bool:
    """A workflow whose parsed on: holds only workflow_call defines a reusable workflow and calls nothing."""
    triggers = document.get("on") if isinstance(document, dict) else None
    return triggers == "workflow_call" or triggers == ["workflow_call"] or (
        isinstance(triggers, dict) and set(triggers) == {"workflow_call"})


def is_acting_controller_call(node: dict) -> bool:
    """A step or job that uses the controller without observe-only: true (boolean or string)."""
    if not CONTROLLER_REF.search(str(node.get("uses", ""))):
        return False
    settings = node.get("with")
    observe = settings.get("observe-only") if isinstance(settings, dict) else None
    return observe is not True and observe != "true"


def walk_for_controller_call(node: Any) -> bool:
    if isinstance(node, dict):
        return is_acting_controller_call(node) or any(walk_for_controller_call(v) for v in node.values())
    if isinstance(node, list):
        return any(walk_for_controller_call(v) for v in node)
    return False


def calls_controller(text: str) -> bool:
    """Whether a workflow calls dependency-merge-controller (the workflow or its action) in a way that
    approves and enqueues. A call with observe-only: true makes no pull request or queue mutation
    (runner.py: the approval POST sits under "if not api.observe_only", and the API wrapper raises on
    every mutation in observe mode), so auto-merge-deps stays the active path there. An observe-only
    value from an expression, or anything but true or "true", counts as a call: fail closed."""
    try:
        document = json.loads(run(["yq", YQ_JSON, ".", "-"], stdin=text))
    except json.JSONDecodeError as error:
        raise Unreadable(f"a workflow that names the controller is no JSON after yq: {error}") from error
    if is_reusable_definition(document):
        return False  # such as the controller's own workflow: it calls nothing
    return walk_for_controller_call(document)


def calls_auto_merge_deps(text: str) -> bool:
    """Whether a job of the workflow has a parsed `uses` that names auto-merge-deps.yml: a quoted key
    counts, a line of a run: block or a comment does not."""
    try:
        document = json.loads(run(["yq", YQ_JSON, ".", "-"], stdin=text))
    except json.JSONDecodeError as error:
        raise Unreadable(f"a workflow that names {AUTO_MERGE_WORKFLOW} is no JSON after yq: {error}") from error
    jobs = document.get("jobs") if isinstance(document, dict) else None
    return isinstance(jobs, dict) and any(
        isinstance(job, dict) and AUTO_MERGE_USES.search(str(job.get("uses", ""))) for job in jobs.values())


def has_self_trigger(text: str) -> bool:
    """Whether a copy of auto-merge-deps.yml runs on pull_request_target itself (the repository that
    hosts the workflow handles its own pull requests that way). Decided from the parsed `on:` key."""
    try:
        triggers = json.loads(run(["yq", YQ_JSON, ".on", "-"], stdin=text))
    except json.JSONDecodeError as error:
        raise Unreadable(f"the on: key of {AUTO_MERGE_WORKFLOW} is no JSON: {error}") from error
    if isinstance(triggers, dict):
        return "pull_request_target" in triggers
    if isinstance(triggers, list):
        return "pull_request_target" in triggers
    return triggers == "pull_request_target"


def workflow_listing(folder: str, owner: str, repo: str) -> list | None:
    """The entries of the workflows folder, or None when the repository has none."""
    try:
        listing = json.loads(run(["gh", "api", folder]))
    except Unreadable as error:
        if "HTTP 404" in str(error):
            return None
        raise Unreadable(f"could not read the workflows of {owner}/{repo}: {error}") from error
    except json.JSONDecodeError as error:
        raise Unreadable(f"the workflow list of {owner}/{repo} is no JSON: {error}") from error
    if not isinstance(listing, list):
        raise Unreadable(f"the workflow list of {owner}/{repo} is no list")
    return listing


def workflow_file_name(entry: Any) -> str | None:
    """The name of a .yml or .yaml file entry, None for anything else."""
    name = entry.get("name", "") if isinstance(entry, dict) else ""
    if entry.get("type") != "file" or not name.endswith((".yml", ".yaml")):
        return None
    return name


def read_workflow(folder: str, name: str, owner: str, repo: str) -> str:
    try:
        body = json.loads(run(["gh", "api", f"{folder}/{name}"]))
        return base64.b64decode(body["content"]).decode("utf-8", "replace")
    except (Unreadable, KeyError, TypeError, ValueError) as error:  # ValueError covers json.JSONDecodeError
        raise Unreadable(f"could not read {name} of {owner}/{repo}: {error}") from error


def repository_skip_reason(owner: str, repo: str) -> str | None:
    folder = f"repos/{owner}/{repo}/contents/.github/workflows"
    no_caller = f"repository has no workflow calling {AUTO_MERGE_WORKFLOW}"
    listing = workflow_listing(folder, owner, repo)
    if listing is None:
        return no_caller
    calls_auto_merge = False
    for entry in listing:
        name = workflow_file_name(entry)
        if name is None:
            continue
        text = read_workflow(folder, name, owner, repo)
        if "dependency-merge-controller" in text and calls_controller(text):
            return "repository uses dependency-merge-controller; it enqueues itself"
        calls_auto_merge = calls_auto_merge or (AUTO_MERGE_WORKFLOW in text and calls_auto_merge_deps(text)) or (
            name == AUTO_MERGE_WORKFLOW and has_self_trigger(text))
    return None if calls_auto_merge else no_caller


def candidates(org: str) -> list[dict]:
    """Open pull requests of Renovate in the organisation, all pages."""
    pages = read_with_retries(SEARCH_QUERY, {"q": f"org:{org} is:pr is:open author:app/{AUTHOR} archived:false"},
                              paginate=True)
    # A pull request that Renovate opens or closes between two pages moves the later ones, so a
    # page can repeat or miss one: take each pull request once.
    by_key = {(n["repository"]["nameWithOwner"], n["number"]): n
              for page in pages for n in page["data"]["search"]["nodes"] if n}
    found = list(by_key.values())
    first, last = pages[0]["data"]["search"]["issueCount"], pages[-1]["data"]["search"]["issueCount"]
    if max(first, last) >= SEARCH_LIMIT or len(found) >= SEARCH_LIMIT:
        raise Unreadable(f"the search counted {max(first, last)} pull requests and reads at most {SEARCH_LIMIT}")
    if len(found) > max(first, last):
        # More than the counts of the first and the last page allow: not a shifted page.
        raise Unreadable(f"the search counted {first} pull requests on its first page and {last} on its "
                         f"last and returned {len(found)}")
    if len(found) < min(first, last):
        # A pull request that moved between two pages was missed; the next run, 15 minutes later, finds it.
        print(f"::warning::The search counted {first} pull requests on its first page and {last} on its "
              f"last and returned {len(found)}; the pull requests it missed wait for the next run.")
    return found


def head_contexts(pages: Any):
    """The check runs and statuses of the head commit, page by page. A head without any check has
    statusCheckRollup: null."""
    for page in pages:
        pr = page["data"]["repository"]["pullRequest"] or {}
        for commit in (pr.get("commits") or {}).get("nodes") or []:
            rollup = ((commit or {}).get("commit") or {}).get("statusCheckRollup") or {}
            yield from (rollup.get("contexts") or {}).get("nodes") or []


def checked_commit(pages: Any) -> str | None:
    """The commit the check pages describe (the last commit of the pull request when they were read)."""
    for page in pages:
        pr = page["data"]["repository"]["pullRequest"] or {}
        for commit in (pr.get("commits") or {}).get("nodes") or []:
            return ((commit or {}).get("commit") or {}).get("oid")
    return None


def auto_merge_check_passed(pages: Any) -> bool:
    """Whether the auto-merge-deps job finished successfully on this head. Measured on four open Renovate
    pull requests (2026-12-19): the job leaves a check run "<caller job> / Auto-merge dependency PRs"
    on the head commit, not on the base, with conclusion success; CHECKS_SELECT drops it from the count."""
    return any(context.get("__typename") == "CheckRun" and context.get("status") == "COMPLETED"
               and context.get("conclusion") == "SUCCESS"
               and (context.get("name") or "").endswith(AUTO_MERGE_CHECK)
               for context in head_contexts(pages))


def stability_state(pages: Any) -> str | None:
    for context in head_contexts(pages):
        if context.get("__typename") == "StatusContext" and context.get("context") == STABILITY_STATUS:
            return context.get("state")
    return None


# What the merge queue's removal events carry (measured on the Renovate pull requests of the
# organisation on 2026-12-18: merged 754, checks_timed_out 159, failed_checks 27, manual 3,
# merge_conflict 3): a createdAt and a reason, not the pull request's head.
RETRY_AFTER = datetime.timedelta(hours=24)
# A merge group whose checks did not finish in time says nothing about the update: with 20 jobs
# for the whole organisation the checks may not even have got a runner.
RETRY_AFTER_TIMEOUT = datetime.timedelta(hours=2)


def utc(stamp: str) -> datetime.datetime:
    """A GitHub timestamp as an aware datetime; the offset, if there is one, counts."""
    parsed = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def removed_from_queue(pr: dict, now: datetime.datetime | None = None) -> str | None:
    """Why the merge queue's latest removal of this pull request holds it, if it does.

    The latest removal decides. A removal by a person (reason "manual") holds the pull request:
    this job does not enqueue it, a person enqueues it by hand or closes it, and the event carries
    no head, so a newer head that Renovate pushes is left to a person too. A later removal with
    another reason (the queue's own, after a person requeued it) ends that hold and counts as
    any other removal: it holds until 24 hours after it, or 2 hours for checks_timed_out, and then
    the pull request is tried again; a new head pushed after it waits as long.
    """
    events = pr["timelineItems"]
    if not events["filteredCount"]:
        return None
    dated = [(utc(e["createdAt"]), e) for e in events["nodes"] if e.get("createdAt")]
    if not dated:
        return f"the merge queue removed it {events['filteredCount']} time(s) before and the date is unknown"
    removed, latest = max(dated, key=lambda pair: pair[0])
    if latest.get("reason") == "manual":
        return "removed from the queue by a person; enqueue it by hand or close it"
    hold = RETRY_AFTER_TIMEOUT if latest.get("reason") == "checks_timed_out" else RETRY_AFTER
    retry = removed + hold
    if (now or datetime.datetime.now(datetime.timezone.utc)) < retry:
        return (f"the merge queue removed it on {removed.strftime('%Y-%m-%dT%H:%M:%SZ')} "
                f"({latest.get('reason') or 'no reason'}); "
                f"it is tried again at most once per {hold // datetime.timedelta(hours=1)} hours, next after {retry.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return None


def read_pull_request(owner: str, repo: str, number: int) -> dict | None:
    answer = read_with_retries(PR_QUERY, {"owner": owner, "repo": repo, "number": number})
    return ((answer.get("data") or {}).get("repository") or {}).get("pullRequest")


def skip_for_state(pr: dict) -> str | None:
    """The reasons that lie in the pull request's own state, before any label or review is read."""
    if pr["state"] != "OPEN":
        return f"not open ({pr['state'].lower()})"
    if (pr["author"] or {}).get("login", "").removesuffix("[bot]") != AUTHOR:
        return "not a Renovate pull request"
    if pr["isDraft"]:
        return "draft"
    if not pr["isMergeQueueEnabled"]:
        return f"base branch {pr['baseRefName']} has no merge queue"
    if pr["isInMergeQueue"]:
        return "already in the merge queue"
    return None


def skip_for_reviews(pr: dict) -> str | None:
    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "changes requested"
    asking = [r["author"]["login"] for r in pr["latestReviews"]["nodes"]
              if r["state"] == "CHANGES_REQUESTED" and r.get("author")]
    if asking:
        return "changes requested by " + ", ".join(asking)
    head = pr["headRefOid"]
    approvals = [r for r in pr["reviews"]["nodes"]
                 if (r["author"] or {}).get("login", "").removesuffix("[bot]") == APPROVER
                 and (r["commit"] or {}).get("oid") == head]
    if not approvals:
        return f"no approval of {head[:7]} by {APPROVER}"
    return None


def check_verdict(programs: Programs, owner: str, repo: str, number: int, head: str) -> tuple[str | None, str]:
    """(the reason to skip, "") or (None, the summary of the green checks)."""
    pages = read_with_retries(programs.checks_query, {"owner": owner, "repo": repo, "number": number}, paginate=True)
    checked = checked_commit(pages)
    if checked != head:
        return f"the checks describe {(checked or 'no commit')[:7]}, not the head {head[:7]}", ""
    stability = stability_state(pages)
    if stability not in (None, "SUCCESS"):
        return f"{STABILITY_STATUS} is {stability.lower()}", ""
    summary = jq(programs.checks_select, pages)
    if summary["failed"]:
        return "failed: " + ", ".join(summary["failed"]), ""
    if summary["cancelled"]:
        return "cancelled without a replacement: " + ", ".join(summary["cancelled"]), ""
    if summary["total"] == 0:  # the job's own check run is not counted in total
        return "no checks reported yet", ""
    if summary["pending"]:
        return f"{len(summary['pending'])} check(s) pending", ""
    if not auto_merge_check_passed(pages):
        return f"no successful {AUTO_MERGE_CHECK} check run on {head[:7]}", ""
    return None, f"{summary['total']} checks green, " + (
        f"{STABILITY_STATUS} passed" if stability else f"no {STABILITY_STATUS} status")


def judge(programs: Programs, owner: str, repo: str, number: int, pr: dict) -> tuple[str, str, Any]:
    """The eligibility decision for one read of a pull request, used for the first read and again
    for the read just before the enqueue. Returns ("skip", reason, None), or ("ready", the
    summary of the green checks, the hold-label state)."""
    reason = skip_for_state(pr)
    if reason:
        return "skip", reason, None

    state = jq(programs.hold_select, {"labels": pr["labels"]["nodes"], "autoMergeRequest": pr["autoMergeRequest"]})
    if state["hold"]:
        return "skip", "hold label " + ", ".join(state["hold"]), None

    reason = skip_for_reviews(pr)
    if reason:
        return "skip", reason, None
    removal = removed_from_queue(pr)
    if removal:
        return "skip", removal, None

    reason, green = check_verdict(programs, owner, repo, number, pr["headRefOid"])
    if reason:
        return "skip", reason, None
    return "ready", green, state


def recheck_before_enqueue(programs: Programs, owner: str, repo: str, number: int, pr: dict,
                           state: Any) -> tuple[str, str] | None:
    """Read once more right before the enqueue and decide again with the same function: whatever
    changed since the first read (a label, a push, a request armed, a close, a draft, a queue
    entry, a check) counts, and the later decision is the one that holds. None: go on."""
    again = read_pull_request(owner, repo, number)
    if not again:
        return "error", "the pull request could not be read again before the enqueue"
    verdict, detail, _ = judge(programs, owner, repo, number, again)
    if verdict == "skip":
        return "skip", f"{detail}; the first read said it was eligible, the decision changed while it was checked"
    if again["autoMergeRequest"] is not None:
        if state["armed"]:
            return "error", "an armed auto-merge request could not be cleared"
        return "skip", "an auto-merge request was armed while it was checked"
    if again["headRefOid"] != pr["headRefOid"]:
        return "skip", "the branch moved while it was checked"
    return None


def enqueue_failed(owner: str, repo: str, number: int, head: str, green: str, error: Unreadable) -> tuple[str, str]:
    # A push between the read and the enqueue is refused for the stale expectedHeadOid, in
    # wording nobody has recorded: ask the pull request instead of the message.
    try:
        moved = read_pull_request(owner, repo, number)
    except Unreadable:
        moved = None
    if moved and moved["headRefOid"] != head:
        return "skip", f"head moved from {head[:7]} to {moved['headRefOid'][:7]} while it was enqueued"
    if moved and moved["headRefOid"] == head and (moved["isInMergeQueue"] or moved["state"] == "MERGED"):
        # The entry was made and only the answer was lost.
        return "enqueue", f"{head[:7]} approved, {green}" + (", merged at once" if moved["state"] == "MERGED" else "")
    if isinstance(error, Refused):
        # GitHub refusing the entry (conflict, missing review) is the pull
        # request's state, not a fault of this run; the next run asks again.
        return "skip", f"enqueue refused: {str(error)[:200]}"
    return "error", f"enqueue failed: {error}"


def read_back(owner: str, repo: str, number: int, head: str, green: str) -> tuple[str, str]:
    """No entry in the answer: ask the pull request, twice more after a pause."""
    for attempt in range(3):
        after = read_pull_request(owner, repo, number)
        if after and after["headRefOid"] != head:
            return "skip", f"head moved from {head[:7]} to {after['headRefOid'][:7]} after the enqueue call"
        if after and after["state"] == "MERGED":
            # A queue with nothing ahead can merge the pull request before this read.
            return "enqueue", f"{head[:7]} approved, {green}, merged at once"
        if after and after["isInMergeQueue"]:
            return "enqueue", f"{head[:7]} approved, {green}"
        if attempt < 2:
            time.sleep(RETRY_PAUSE_SECONDS)
    if not after:
        return "error", "the enqueue call succeeded but the pull request could not be read back"
    return "error", "the enqueue call succeeded but the pull request is not in the queue"


def after_enqueue(answer: Any, owner: str, repo: str, number: int, head: str, green: str) -> tuple[str, str]:
    # The entry the mutation returned is the proof; the read-back may lag behind it.
    entry = (((answer.get("data") or {}).get("enqueuePullRequest") or {}).get("mergeQueueEntry") or {})
    if entry.get("id"):
        position = f", queue position {entry['position']}" if entry.get("position") is not None else ""
        return "enqueue", f"{head[:7]} approved, {green}{position}"
    return read_back(owner, repo, number, head, green)


def evaluate(programs: Programs, owner: str, repo: str, number: int, dry_run: bool) -> tuple[str, str]:
    """Return (decision, reason). Decisions: enqueue, would enqueue, skip, error."""
    pr = read_pull_request(owner, repo, number)
    if not pr:
        return "skip", "the pull request is gone"
    verdict, green, state = judge(programs, owner, repo, number, pr)
    if verdict == "skip":
        return "skip", green
    # One call per workflow file, so only for a pull request that is otherwise ready; before anything
    # is cleared or enqueued.
    why_not_here = programs.repository_skip(owner, repo)
    if why_not_here:
        return "skip", why_not_here
    head = pr["headRefOid"]
    if dry_run:
        armed = ", would clear an armed auto-merge request" if state["armed"] else ""
        return "would enqueue", f"{head[:7]} approved, {green}{armed}"

    if state["armed"]:
        graphql(DISABLE_AUTO_MUTATION, {"id": pr["id"]})
    stop = recheck_before_enqueue(programs, owner, repo, number, pr, state)
    if stop:
        return stop
    try:
        answer = graphql(ENQUEUE_MUTATION, {"id": pr["id"], "oid": head})
    except Unreadable as error:
        return enqueue_failed(owner, repo, number, head, green, error)
    return after_enqueue(answer, owner, repo, number, head, green)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--org", default=os.environ.get("CENTRAL_QUEUE_ORG", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-minutes", type=float, default=float(os.environ.get("CENTRAL_QUEUE_MAX_MINUTES", "15")))
    return parser.parse_args(argv)


def rotated(found: list[dict]) -> tuple[list[dict], int, str]:
    """The pull requests in alphabetical order, rotated by the run number; the start index and the run number."""
    ordered = sorted(found, key=lambda n: (n["repository"]["nameWithOwner"], n["number"]))
    run_number = os.environ.get("GITHUB_RUN_NUMBER", "")
    start = (int(run_number) % len(ordered)) if run_number.isdigit() and ordered else 0
    return ordered[start:] + ordered[:start], start, run_number


def decide(programs: Programs, node: dict, dry_run: bool) -> tuple[str, str]:
    if not node["isMergeQueueEnabled"]:
        return "skip", f"base branch {node['baseRefName']} has no merge queue"
    owner, repo = node["repository"]["nameWithOwner"].split("/", 1)
    try:
        return evaluate(programs, owner, repo, node["number"], dry_run)
    except OutOfTime:
        raise
    except Unreadable as error:
        return "error", f"unreadable: {error}"
    except Exception as error:  # noqa: BLE001 - one pull request must not end the run for the rest
        return "error", f"unexpected {type(error).__name__}: {error}"


def finish(counts: dict[str, int], unfinished: int, max_minutes: float) -> int:
    print("Summary: " + (", ".join(f"{n} {d}" for d, n in sorted(counts.items())) or "nothing to do"))
    if unfinished:
        print(f"::warning::The run ran out of time ({max_minutes:g} minutes, the last 30 seconds kept free); {unfinished} pull request(s) wait for the next run.")
    return 1 if counts.get("error") or unfinished else 0


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if not args.org:
        print("::error::No organisation: pass --org or set CENTRAL_QUEUE_ORG.")
        return 1
    global DEADLINE
    DEADLINE = time.monotonic() + args.max_minutes * 60

    try:
        programs = Programs()
        found = candidates(args.org)
    except Unreadable as error:
        print(f"::error::Could not list the open Renovate pull requests: {error}")
        return 1
    except OutOfTime as error:
        print(f"::warning::The run ran out of time before the search finished ({error}); the next run starts again.")
        return 1
    print(f"{len(found)} open Renovate pull request(s) in {args.org}" + (" (dry run)" if args.dry_run else ""))

    # A deadline cut drops the tail of the order, so the start moves with every run.
    ordered, start, run_number = rotated(found)
    print(f"Starting at index {start} of {len(ordered)}" + (f" (run {run_number})" if run_number else ""))

    counts: dict[str, int] = {}
    unfinished = 0
    for index, node in enumerate(ordered):
        try:
            decision, reason = decide(programs, node, args.dry_run)
        except OutOfTime:
            unfinished = len(ordered) - index
            break
        counts[decision] = counts.get(decision, 0) + 1
        print(f"{'::warning::' if decision == 'error' else ''}{node['repository']['nameWithOwner']}#{node['number']}: {decision} - {reason}")
    return finish(counts, unfinished, args.max_minutes)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
