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
    commits(last: 1) { nodes { commit { committedDate } } }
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


class Unreadable(Exception):
    """A call failed or answered something that is not the expected shape."""


class Refused(Unreadable):
    """GitHub refused the call for a reason that lies in the pull request's own
    state (see REFUSAL). Anything else that makes a call fail is a fault of the
    run: a missing permission, a rate limit, a bad credential, a server or
    transport error, or a message nobody classified."""


def run(command: list[str], stdin: str | None = None) -> str:
    try:
        result = subprocess.run(command, input=stdin, capture_output=True, text=True,
                                timeout=CALL_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise Unreadable(f"{command[0]}: {error}") from error
    if result.returncode != 0:
        message = f"{command[0]} exited {result.returncode}: {(result.stderr or result.stdout).strip()[:300]}"
        if WORKFLOWS.search(message):
            raise Unreadable("the App token lacks the workflows permission, which a pull request that "
                             "changes .github/workflows needs; grant it to the installation and request it "
                             "in the mint step: " + message)
        raise (Refused if REFUSAL.search(message) and not FAULT.search(message) else Unreadable)(message)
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


def candidates(org: str) -> list[dict]:
    """Open pull requests of Renovate in the organisation, all pages."""
    pages = read_with_retries(SEARCH_QUERY, {"q": f"org:{org} is:pr is:open author:app/{AUTHOR} archived:false"},
                              paginate=True)
    found = [node for page in pages for node in page["data"]["search"]["nodes"] if node]
    expected = pages[0]["data"]["search"]["issueCount"]
    if len(found) != expected:
        # The search reads at most 1000 results; fewer than counted means pages were lost.
        raise Unreadable(f"search counted {expected} pull requests and returned {len(found)}")
    return found


def stability_state(pages: list) -> str | None:
    for page in pages:
        pr = page["data"]["repository"]["pullRequest"]
        for context in pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]:
            if context.get("__typename") == "StatusContext" and context.get("context") == STABILITY_STATUS:
                return context.get("state")
    return None


def removed_from_queue(pr: dict) -> str | None:
    """Why the merge queue's earlier removal of this pull request holds it, if it does.

    A removal (failed or timed-out checks, a conflict) leaves the pull request open,
    and enqueueing it again every run only repeats it. The event's beforeCommit is not
    the pull request's head (measured on the open Renovate pull requests of the
    organisation on 2026-12-18: never equal), so the head cannot be compared with it.
    The head commit's date can: a head committed before the latest removal is the head
    the queue gave up on, and a rebased or updated branch has a newer one.
    """
    events = pr["timelineItems"]
    if not events["filteredCount"]:
        return None
    removed = max((e["createdAt"] for e in events["nodes"] if e.get("createdAt")), default=None)
    commits = pr["commits"]["nodes"]
    committed = commits[0]["commit"]["committedDate"] if commits and commits[0].get("commit") else None
    if removed is None or committed is None:
        return f"the merge queue removed it {events['filteredCount']} time(s) before and the head's age is unknown"
    if removed >= committed:
        reasons = ", ".join(sorted({e.get("reason") or "no reason" for e in events["nodes"]}))
        return f"the merge queue removed it on {removed} ({reasons}), after the current head was committed on {committed}"
    return None


def evaluate(programs: Programs, owner: str, repo: str, number: int, dry_run: bool) -> tuple[str, str]:
    """Return (decision, reason). Decisions: enqueue, would enqueue, skip, error."""
    pr = read_with_retries(PR_QUERY, {"owner": owner, "repo": repo, "number": number})["data"]["repository"]["pullRequest"]
    if not pr:
        return "skip", "the pull request is gone"
    if pr["state"] != "OPEN":
        return "skip", f"not open ({pr['state'].lower()})"
    if (pr["author"] or {}).get("login", "").removesuffix("[bot]") != AUTHOR:
        return "skip", "not a Renovate pull request"
    if pr["isDraft"]:
        return "skip", "draft"
    if not pr["isMergeQueueEnabled"]:
        return "skip", f"base branch {pr['baseRefName']} has no merge queue"
    if pr["isInMergeQueue"]:
        return "skip", "already in the merge queue"

    state = jq(programs.hold_select, {"labels": pr["labels"]["nodes"], "autoMergeRequest": pr["autoMergeRequest"]})
    if state["hold"]:
        return "skip", "hold label " + ", ".join(state["hold"])

    removal = removed_from_queue(pr)
    if removal:
        return "skip", removal

    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "skip", "changes requested"
    asking = [r["author"]["login"] for r in pr["latestReviews"]["nodes"]
              if r["state"] == "CHANGES_REQUESTED" and r.get("author")]
    if asking:
        return "skip", "changes requested by " + ", ".join(asking)

    head = pr["headRefOid"]
    approvals = [r for r in pr["reviews"]["nodes"]
                 if (r["author"] or {}).get("login", "").removesuffix("[bot]") == APPROVER
                 and (r["commit"] or {}).get("oid") == head]
    if not approvals:
        return "skip", f"no approval of {head[:7]} by {APPROVER}"

    pages = read_with_retries(programs.checks_query, {"owner": owner, "repo": repo, "number": number}, paginate=True)
    stability = stability_state(pages)
    if stability not in (None, "SUCCESS"):
        return "skip", f"{STABILITY_STATUS} is {stability.lower()}"
    summary = jq(programs.checks_select, pages)
    if summary["failed"]:
        return "skip", "failed: " + ", ".join(summary["failed"])
    if summary["cancelled"]:
        return "skip", "cancelled without a replacement: " + ", ".join(summary["cancelled"])
    if summary["seen"] == 0:
        return "skip", "no checks reported yet"
    if summary["pending"]:
        return "skip", f"{len(summary['pending'])} check(s) pending"
    green = f"{summary['total']} checks green, " + (
        f"{STABILITY_STATUS} passed" if stability else f"no {STABILITY_STATUS} status")

    if dry_run:
        armed = ", would clear an armed auto-merge request" if state["armed"] else ""
        return "would enqueue", f"{head[:7]} approved, {green}{armed}"

    if state["armed"]:
        graphql(DISABLE_AUTO_MUTATION, {"id": pr["id"]})
        again = read_with_retries(PR_QUERY, {"owner": owner, "repo": repo, "number": number})["data"]["repository"]["pullRequest"]
        if again["autoMergeRequest"] is not None:
            return "error", "an armed auto-merge request could not be cleared"
        head = again["headRefOid"]
        if head != pr["headRefOid"]:
            return "skip", "the branch moved while the auto-merge request was cleared"
    try:
        graphql(ENQUEUE_MUTATION, {"id": pr["id"], "oid": head})
    except Refused as error:
        # GitHub refusing the entry (conflict, missing review) is the pull
        # request's state, not a fault of this run; the next run asks again.
        return "skip", f"GitHub refused the enqueue: {str(error).split(': ', 1)[-1][:160]}"
    except Unreadable as error:
        return "error", f"enqueue failed: {error}"
    after = read_with_retries(PR_QUERY, {"owner": owner, "repo": repo, "number": number})["data"]["repository"]["pullRequest"]
    if after["state"] == "MERGED":
        # A queue with nothing ahead can merge the pull request before this read.
        return "enqueue", f"{head[:7]} approved, {green}, merged at once"
    if not after["isInMergeQueue"]:
        return "error", "the enqueue call succeeded but the pull request is not in the queue"
    return "enqueue", f"{head[:7]} approved, {green}"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--org", default=os.environ.get("CENTRAL_QUEUE_ORG", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-minutes", type=float, default=float(os.environ.get("CENTRAL_QUEUE_MAX_MINUTES", "15")))
    args = parser.parse_args(argv)
    if not args.org:
        print("::error::No organisation: pass --org or set CENTRAL_QUEUE_ORG.")
        return 1
    deadline = time.monotonic() + args.max_minutes * 60

    try:
        programs = Programs()
        found = candidates(args.org)
    except Unreadable as error:
        print(f"::error::Could not list the open Renovate pull requests: {error}")
        return 1
    print(f"{len(found)} open Renovate pull request(s) in {args.org}" + (" (dry run)" if args.dry_run else ""))

    counts: dict[str, int] = {}
    unfinished = 0
    for index, node in enumerate(sorted(found, key=lambda n: (n["repository"]["nameWithOwner"], n["number"]))):
        name = f"{node['repository']['nameWithOwner']}#{node['number']}"
        if time.monotonic() >= deadline:
            unfinished = len(found) - index
            break
        if not node["isMergeQueueEnabled"]:
            decision, reason = "skip", f"base branch {node['baseRefName']} has no merge queue"
        else:
            owner, repo = node["repository"]["nameWithOwner"].split("/", 1)
            try:
                decision, reason = evaluate(programs, owner, repo, node["number"], args.dry_run)
            except Unreadable as error:
                decision, reason = "error", f"unreadable: {error}"
        counts[decision] = counts.get(decision, 0) + 1
        print(f"{'::warning::' if decision == 'error' else ''}{name}: {decision} - {reason}")

    print("Summary: " + (", ".join(f"{n} {d}" for d, n in sorted(counts.items())) or "nothing to do"))
    if unfinished:
        print(f"::warning::The run ran out of time after {args.max_minutes:g} minutes; {unfinished} pull request(s) wait for the next run.")
    return 1 if counts.get("error") or unfinished else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
