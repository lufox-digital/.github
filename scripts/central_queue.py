#!/usr/bin/env python3
"""Enqueue approved, green Renovate pull requests of an organisation.

#639: a pull request on a merge-queue branch whose checks take hours is
approved by auto-merge-deps.yml, which gives up waiting after 15 minutes and
leaves it "approved, not merged". This script runs on a schedule, lists the open
Renovate pull requests of the organisation whose base branch has a merge queue,
re-checks every condition auto-merge-deps.yml checks and enqueues the ones that
pass. It prints one line per pull request with the decision.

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
# A `uses:` line, not a comment, that calls the shared workflow (or, for the controller, its action).
AUTO_MERGE_CALL = re.compile(r"^\s*(?:-\s*)?uses:\s*\S*/auto-merge-deps\.yml@", re.M)
CONTROLLER_REF = re.compile(r"/dependency-merge-controller(?:\.yml)?@")
AUTO_MERGE_CHECK = "Auto-merge dependency PRs"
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


def run(command: list[str], stdin: str | None = None) -> str:
    timeout = CALL_TIMEOUT_SECONDS
    if DEADLINE is not None:
        remaining = DEADLINE - time.monotonic()
        if remaining < MINIMUM_REMAINING_SECONDS:
            raise OutOfTime(f"{remaining:.0f} seconds left before the deadline")
        timeout = min(timeout, remaining)
    try:
        result = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise Unreadable(f"{command[0]}: {error}") from error
    if result.returncode != 0:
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
    return result.stdout


def graphql(query: str, fields: dict[str, object], paginate: bool = False) -> object:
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


def read_with_retries(query: str, fields: dict[str, object], paginate: bool = False) -> object:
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


def jq(program: str, document: object) -> object:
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
        """Why this repository's pull requests are not this job's business, read once per run.

        The job acts only where auto-merge-deps.yml is the active path: some workflow of the default
        branch calls it, and none calls dependency-merge-controller, whose prepare phase approves
        as github-actions too and which enqueues itself. A failed read is an error for each pull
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


def calls_controller(text: str) -> bool:
    """Whether a workflow calls dependency-merge-controller (the workflow or its action) in a way that
    approves and enqueues. A call with observe-only: true makes no pull request or queue mutation
    (runner.py: the approval POST sits under "if not api.observe_only", and the API wrapper raises on
    every mutation in observe mode), so auto-merge-deps stays the active path there. An observe-only
    value from an expression, or anything but true or "true", counts as a call: fail closed."""
    try:
        document = json.loads(run(["yq", "-o=json", ".", "-"], stdin=text))
    except json.JSONDecodeError as error:
        raise Unreadable(f"a workflow that names the controller is no JSON after yq: {error}") from error

    triggers = document.get("on") if isinstance(document, dict) else None
    if triggers == "workflow_call" or triggers == ["workflow_call"] or (
            isinstance(triggers, dict) and set(triggers) == {"workflow_call"}):
        return False  # a reusable definition, such as the controller's own workflow, calls nothing

    def walk(node: object) -> bool:
        if isinstance(node, dict):
            if CONTROLLER_REF.search(str(node.get("uses", ""))):
                settings = node.get("with")
                observe = settings.get("observe-only") if isinstance(settings, dict) else None
                if observe is not True and observe != "true":
                    return True
            return any(walk(value) for value in node.values())
        if isinstance(node, list):
            return any(walk(value) for value in node)
        return False

    return walk(document)


def has_self_trigger(text: str) -> bool:
    """Whether a copy of auto-merge-deps.yml runs on pull_request_target itself (the repository that
    hosts the workflow handles its own pull requests that way). Decided from the parsed `on:` key."""
    try:
        triggers = json.loads(run(["yq", "-o=json", ".on", "-"], stdin=text))
    except json.JSONDecodeError as error:
        raise Unreadable(f"the on: key of {AUTO_MERGE_WORKFLOW} is no JSON: {error}") from error
    if isinstance(triggers, dict):
        return "pull_request_target" in triggers
    if isinstance(triggers, list):
        return "pull_request_target" in triggers
    return triggers == "pull_request_target"


def repository_skip_reason(owner: str, repo: str) -> str | None:
    folder = f"repos/{owner}/{repo}/contents/.github/workflows"
    try:
        listing = json.loads(run(["gh", "api", folder]))
    except Unreadable as error:
        if "HTTP 404" in str(error):
            return f"repository has no workflow calling {AUTO_MERGE_WORKFLOW}"
        raise Unreadable(f"could not read the workflows of {owner}/{repo}: {error}") from error
    except json.JSONDecodeError as error:
        raise Unreadable(f"the workflow list of {owner}/{repo} is no JSON: {error}") from error
    if not isinstance(listing, list):
        raise Unreadable(f"the workflow list of {owner}/{repo} is no list")
    calls_auto_merge = False
    for entry in listing:
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        if entry.get("type") != "file" or not name.endswith((".yml", ".yaml")):
            continue
        try:
            body = json.loads(run(["gh", "api", f"{folder}/{name}"]))
            text = base64.b64decode(body["content"]).decode("utf-8", "replace")
        except (Unreadable, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise Unreadable(f"could not read {name} of {owner}/{repo}: {error}") from error
        if "dependency-merge-controller" in text and calls_controller(text):
            return "repository uses dependency-merge-controller; it enqueues itself"
        calls_auto_merge = calls_auto_merge or bool(AUTO_MERGE_CALL.search(text)) or (
            name == AUTO_MERGE_WORKFLOW and has_self_trigger(text))
    if not calls_auto_merge:
        return f"repository has no workflow calling {AUTO_MERGE_WORKFLOW}"
    return None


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
        # A pull request that moved between two pages was missed; the next run, 30 minutes later, finds it.
        print(f"::warning::The search counted {first} pull requests on its first page and {last} on its "
              f"last and returned {len(found)}; the pull requests it missed wait for the next run.")
    return found


def auto_merge_check_passed(pages: list) -> bool:
    """Whether the auto-merge-deps job finished successfully on this head. Measured on four open Renovate
    pull requests (2026-12-19): the job leaves a check run "<caller job> / Auto-merge dependency PRs"
    on the head commit, not on the base, with conclusion success; CHECKS_SELECT drops it from the count."""
    for page in pages:
        pr = page["data"]["repository"]["pullRequest"] or {}
        for commit in (pr.get("commits") or {}).get("nodes") or []:
            rollup = ((commit or {}).get("commit") or {}).get("statusCheckRollup") or {}
            for context in (rollup.get("contexts") or {}).get("nodes") or []:
                if (context.get("__typename") == "CheckRun" and context.get("status") == "COMPLETED"
                        and context.get("conclusion") == "SUCCESS"
                        and (context.get("name") or "").endswith(AUTO_MERGE_CHECK)):
                    return True
    return False


def stability_state(pages: list) -> str | None:
    # A head without any check has statusCheckRollup: null.
    for page in pages:
        pr = page["data"]["repository"]["pullRequest"] or {}
        for commit in (pr.get("commits") or {}).get("nodes") or []:
            rollup = ((commit or {}).get("commit") or {}).get("statusCheckRollup") or {}
            for context in (rollup.get("contexts") or {}).get("nodes") or []:
                if context.get("__typename") == "StatusContext" and context.get("context") == STABILITY_STATUS:
                    return context.get("state")
    return None


# What the merge queue's removal events carry (measured on the Renovate pull requests of the
# organisation on 2026-12-18: merged 754, checks_timed_out 159, failed_checks 27, manual 3,
# merge_conflict 3): a createdAt and a reason, not the pull request's head.
RETRY_AFTER = datetime.timedelta(hours=24)


def utc(stamp: str) -> datetime.datetime:
    """A GitHub timestamp as an aware datetime; the offset, if there is one, counts."""
    parsed = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def removed_from_queue(pr: dict, now: datetime.datetime | None = None) -> str | None:
    """Why the merge queue's latest removal of this pull request holds it, if it does.

    A removal by a person (reason "manual") holds it for good: this job never enqueues it
    again, a person enqueues it by hand or closes it. The event carries no head, so after such a
    removal a newer head that Renovate pushes is left to a person too. Any other removal,
    whatever the reason, holds until 24 hours after the latest one and then the pull request is
    tried again; a new head pushed after it waits up to 24 hours.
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
    retry = removed + RETRY_AFTER
    if (now or datetime.datetime.now(datetime.timezone.utc)) < retry:
        return (f"the merge queue removed it on {removed.strftime('%Y-%m-%dT%H:%M:%SZ')} "
                f"({latest.get('reason') or 'no reason'}); "
                f"it is tried again at most once per 24 hours, next after {retry.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return None


def read_pull_request(owner: str, repo: str, number: int) -> dict | None:
    answer = read_with_retries(PR_QUERY, {"owner": owner, "repo": repo, "number": number})
    return ((answer.get("data") or {}).get("repository") or {}).get("pullRequest")


def judge(programs: Programs, owner: str, repo: str, number: int, pr: dict) -> tuple[str, str, dict | None]:
    """The eligibility decision for one read of a pull request, used for the first read and again
    for the read just before the enqueue. Returns ("skip", reason, None), or ("ready", the
    summary of the green checks, the hold-label state)."""
    if pr["state"] != "OPEN":
        return "skip", f"not open ({pr['state'].lower()})", None
    if (pr["author"] or {}).get("login", "").removesuffix("[bot]") != AUTHOR:
        return "skip", "not a Renovate pull request", None
    if pr["isDraft"]:
        return "skip", "draft", None
    if not pr["isMergeQueueEnabled"]:
        return "skip", f"base branch {pr['baseRefName']} has no merge queue", None
    if pr["isInMergeQueue"]:
        return "skip", "already in the merge queue", None

    state = jq(programs.hold_select, {"labels": pr["labels"]["nodes"], "autoMergeRequest": pr["autoMergeRequest"]})
    if state["hold"]:
        return "skip", "hold label " + ", ".join(state["hold"]), None

    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "skip", "changes requested", None
    asking = [r["author"]["login"] for r in pr["latestReviews"]["nodes"]
              if r["state"] == "CHANGES_REQUESTED" and r.get("author")]
    if asking:
        return "skip", "changes requested by " + ", ".join(asking), None

    head = pr["headRefOid"]
    approvals = [r for r in pr["reviews"]["nodes"]
                 if (r["author"] or {}).get("login", "").removesuffix("[bot]") == APPROVER
                 and (r["commit"] or {}).get("oid") == head]
    if not approvals:
        return "skip", f"no approval of {head[:7]} by {APPROVER}", None
    removal = removed_from_queue(pr)
    if removal:
        return "skip", removal, None

    pages = read_with_retries(programs.checks_query, {"owner": owner, "repo": repo, "number": number}, paginate=True)
    stability = stability_state(pages)
    if stability not in (None, "SUCCESS"):
        return "skip", f"{STABILITY_STATUS} is {stability.lower()}", None
    summary = jq(programs.checks_select, pages)
    if summary["failed"]:
        return "skip", "failed: " + ", ".join(summary["failed"]), None
    if summary["cancelled"]:
        return "skip", "cancelled without a replacement: " + ", ".join(summary["cancelled"]), None
    if summary["seen"] == 0:
        return "skip", "no checks reported yet", None
    if summary["pending"]:
        return "skip", f"{len(summary['pending'])} check(s) pending", None
    if not auto_merge_check_passed(pages):
        return "skip", f"no successful {AUTO_MERGE_CHECK} check run on {head[:7]}", None
    green = f"{summary['total']} checks green, " + (
        f"{STABILITY_STATUS} passed" if stability else f"no {STABILITY_STATUS} status")
    return "ready", green, state


def evaluate(programs: Programs, owner: str, repo: str, number: int, dry_run: bool) -> tuple[str, str]:
    """Return (decision, reason). Decisions: enqueue, would enqueue, skip, error."""
    why_not_here = programs.repository_skip(owner, repo)
    if why_not_here:
        return "skip", why_not_here
    pr = read_pull_request(owner, repo, number)
    if not pr:
        return "skip", "the pull request is gone"
    verdict, green, state = judge(programs, owner, repo, number, pr)
    if verdict == "skip":
        return "skip", green
    head = pr["headRefOid"]
    if dry_run:
        armed = ", would clear an armed auto-merge request" if state["armed"] else ""
        return "would enqueue", f"{head[:7]} approved, {green}{armed}"

    if state["armed"]:
        graphql(DISABLE_AUTO_MUTATION, {"id": pr["id"]})
    # Read once more right before the enqueue and decide again with the same function: whatever
    # changed since the first read (a label, a push, a request armed, a close, a draft, a queue
    # entry, a check) counts, and the later decision is the one that holds.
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
    if again["headRefOid"] != head:
        return "skip", "the branch moved while it was checked"
    try:
        answer = graphql(ENQUEUE_MUTATION, {"id": pr["id"], "oid": head})
    except Unreadable as error:
        # A push between the read and the enqueue is refused for the stale expectedHeadOid, in
        # wording nobody has recorded: ask the pull request instead of the message.
        try:
            moved = read_pull_request(owner, repo, number)
        except Unreadable:
            moved = None
        if moved and moved["headRefOid"] != head:
            return "skip", f"head moved from {head[:7]} to {moved['headRefOid'][:7]} while it was enqueued"
        if isinstance(error, Refused):
            # GitHub refusing the entry (conflict, missing review) is the pull
            # request's state, not a fault of this run; the next run asks again.
            return "skip", f"enqueue refused: {str(error)[:200]}"
        return "error", f"enqueue failed: {error}"
    # The entry the mutation returned is the proof; the read-back may lag behind it.
    entry = (((answer.get("data") or {}).get("enqueuePullRequest") or {}).get("mergeQueueEntry") or {})
    if entry.get("id"):
        position = f", queue position {entry['position']}" if entry.get("position") is not None else ""
        return "enqueue", f"{head[:7]} approved, {green}{position}"
    # No entry in the answer: ask the pull request, twice more after a pause.
    for attempt in range(3):
        after = read_pull_request(owner, repo, number)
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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--org", default=os.environ.get("CENTRAL_QUEUE_ORG", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-minutes", type=float, default=float(os.environ.get("CENTRAL_QUEUE_MAX_MINUTES", "15")))
    args = parser.parse_args(argv)
    if not args.org:
        print("::error::No organisation: pass --org or set CENTRAL_QUEUE_ORG.")
        return 1
    global DEADLINE
    DEADLINE = time.monotonic() + args.max_minutes * 60

    try:
        programs = Programs()
        found = candidates(args.org)
        # The repository-level decision comes before any read of a pull request; it is cached.
        for owner_repo in sorted({n["repository"]["nameWithOwner"] for n in found if n["isMergeQueueEnabled"]}):
            try:
                programs.repository_skip(*owner_repo.split("/", 1))
            except Unreadable:
                pass  # kept in the cache and reported for each of its pull requests below
    except Unreadable as error:
        print(f"::error::Could not list the open Renovate pull requests: {error}")
        return 1
    except OutOfTime as error:
        print(f"::warning::The run ran out of time before it listed anything ({error}); the next run starts again.")
        return 1
    print(f"{len(found)} open Renovate pull request(s) in {args.org}" + (" (dry run)" if args.dry_run else ""))

    # A deadline cut drops the tail of the order, so the start moves with every run.
    ordered = sorted(found, key=lambda n: (n["repository"]["nameWithOwner"], n["number"]))
    run_number = os.environ.get("GITHUB_RUN_NUMBER", "")
    start = (int(run_number) % len(ordered)) if run_number.isdigit() and ordered else 0
    ordered = ordered[start:] + ordered[:start]
    print(f"Starting at index {start} of {len(ordered)}" + (f" (run {run_number})" if run_number else ""))

    counts: dict[str, int] = {}
    unfinished = 0
    for index, node in enumerate(ordered):
        name = f"{node['repository']['nameWithOwner']}#{node['number']}"
        if not node["isMergeQueueEnabled"]:
            decision, reason = "skip", f"base branch {node['baseRefName']} has no merge queue"
        else:
            owner, repo = node["repository"]["nameWithOwner"].split("/", 1)
            try:
                decision, reason = evaluate(programs, owner, repo, node["number"], args.dry_run)
            except OutOfTime:
                unfinished = len(ordered) - index
                break
            except Unreadable as error:
                decision, reason = "error", f"unreadable: {error}"
            except Exception as error:  # noqa: BLE001 - one pull request must not end the run for the rest
                decision, reason = "error", f"unexpected {type(error).__name__}: {error}"
        counts[decision] = counts.get(decision, 0) + 1
        print(f"{'::warning::' if decision == 'error' else ''}{name}: {decision} - {reason}")

    print("Summary: " + (", ".join(f"{n} {d}" for d, n in sorted(counts.items())) or "nothing to do"))
    if unfinished:
        print(f"::warning::The run ran out of time ({args.max_minutes:g} minutes, the last 30 seconds kept free); {unfinished} pull request(s) wait for the next run.")
    return 1 if counts.get("error") or unfinished else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
