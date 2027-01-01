#!/usr/bin/env python3
"""Report the Renovate pull requests that are stuck red or that nobody decides about.

Usage:
    renovate-stuck.py [--days 3] [--waiting-days 7] [--dry-run]

A Renovate pull request is stuck when it has been open for more than --days
days and its head commit's combined check state is FAILURE or ERROR. For each
repository with at least one stuck pull request, an issue titled
"Renovate stuck: <repo>" is opened in lufox-digital/.github, or updated if one
is open.
An open issue whose repository has no stuck pull request any more is closed.

Every Renovate pull request that is open for more than --waiting-days days, red
or not, is counted in one further issue, "Renovate waiting: <organisation>",
under what it waits for, for example a hold label, a pending check, a review
thread or the merge itself. It is closed once no pull request is that old.

--dry-run prints the actions instead of performing them.

Why this exists: Renovate merges only green pull requests, and a red one stays
open without telling anyone. netresearch/ofelia#867, Renovate's update to Go
1.27.2, failed gosec for ten days without anyone noticing, while every other
pull request in the repository failed govulncheck on the twelve standard
library vulnerabilities that update would have fixed. The issues land where
drift-scan.yml already reports, so stuck updates are triaged in the same place.

Discovery is one GraphQL search per 25 pull requests. Any failed call stops
the run: a failed query must not read as "nothing is stuck", which would close
every open issue. An empty answer is checked too: GitHub answers this search
with zero results, and no error, for a token that cannot see the pull requests,
as it does for the GITHUB_TOKEN of a workflow (#638). So the run stops when the
same search without is:open finds nothing either.

The search uses the token in SEARCH_TOKEN when it is set, the issues are written
with GH_TOKEN. The search is limited to public repositories, because the issues
are public and the token of the App can read private ones.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime, timedelta

import issue_sweep

# The organisation this repository serves and the repository the issues are
# filed in. Deliberately not flags, as in list-consumers.py: a caller-supplied
# value would travel into the search query and the gh argument list, which is
# an argument-injection flow (S8705). A fork that needs another target edits
# these lines.
ORG = "lufox-digital"
TITLE_PREFIX = "Renovate stuck: "
LABEL = "renovate-stuck"
WAITING_PREFIX = "Renovate waiting: "
READ_ATTEMPTS = 3
HOLD_LABELS = {"deps-no-automerge", "deps-major"}
RED = {"FAILURE", "ERROR"}
# The conclusions of a check run that turn the combined state red.
RED_CONCLUSIONS = {
    "FAILURE",
    "TIMED_OUT",
    "STARTUP_FAILURE",
    "CANCELLED",
    "ACTION_REQUIRED",
}

QUERY = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 25, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number
        url
        createdAt
        reviewDecision
        mergeStateStatus
        labels(first: 50) { nodes { name } }
        reviewThreads(first: 100) { nodes { isResolved } }
        repository { nameWithOwner isArchived }
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup {
                state
                contexts(first: 100) {
                  nodes {
                    ... on CheckRun { name conclusion status }
                    ... on StatusContext { context state }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def search(query: str, after: str | None = None) -> dict:
    """One page of a pull request search, read with SEARCH_TOKEN when it is set."""
    argv = ["gh", "api", "graphql", "-f", f"query={QUERY}", "-f", f"q={query}"]
    if after:
        argv += ["-f", f"after={after}"]
    env = dict(os.environ)
    if env.get("SEARCH_TOKEN"):
        env["GH_TOKEN"] = env["SEARCH_TOKEN"]
    data = json.loads(issue_sweep.run(argv, "renovate-stuck", env))
    if data.get("errors"):
        raise SystemExit(f"renovate-stuck: GraphQL errors: {data['errors']}")
    return data["data"]["search"]


def read_once(query: str) -> tuple[dict[str, dict], int]:
    """The pull requests of all pages by address, and the highest count of a page."""
    found: dict[str, dict] = {}
    count = 0
    after: str | None = None
    while True:
        result = search(query, after)
        found |= {n["url"]: n for n in result["nodes"] if n}
        count = max(count, result["issueCount"])
        if not result["pageInfo"]["hasNextPage"]:
            return found, count
        after = result["pageInfo"]["endCursor"]


def open_renovate_prs() -> list[dict]:
    scope = f"org:{ORG} is:pr is:public author:app/renovate archived:false"
    # The cursor is an offset: a pull request that opens or closes during the read
    # moves the later ones, and a page can then repeat or miss one. A missed one
    # would close the issue of its repository, so a short result is read again.
    for _ in range(READ_ATTEMPTS):
        found, count = read_once(f"{scope} is:open")
        if len(found) >= count:
            break
    else:
        raise SystemExit(
            f"renovate-stuck: the search counted {count} pull requests and returned "
            f"{len(found)}, {READ_ATTEMPTS} times in a row; no issue was changed."
        )
    if not found and search(scope)["issueCount"] == 0:
        raise SystemExit(
            f"renovate-stuck: the search finds no Renovate pull request in {ORG} at all, "
            "open or closed. The token cannot see them; no issue was changed."
        )
    return list(found.values())


def failing_checks(pr: dict) -> list[str]:
    commits = pr["commits"]["nodes"]
    rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
    names = []
    for ctx in ((rollup or {}).get("contexts") or {}).get("nodes") or []:
        if ctx.get("conclusion") in RED_CONCLUSIONS:
            names.append(ctx["name"])
        elif ctx.get("state") in RED:
            names.append(ctx["context"])
    return sorted(set(names))


def stuck_by_repo(prs: list[dict], days: int, now: datetime) -> dict[str, list[dict]]:
    cutoff = now - timedelta(days=days)
    out: dict[str, list[dict]] = {}
    for pr in prs:
        if pr["repository"]["isArchived"]:
            continue
        commits = pr["commits"]["nodes"]
        rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
        if not rollup or rollup["state"] not in RED:
            continue
        created = datetime.fromisoformat(pr["createdAt"])
        if created > cutoff:
            continue
        pr["ageDays"] = (now - created).days
        pr["failing"] = failing_checks(pr)
        out.setdefault(pr["repository"]["nameWithOwner"], []).append(pr)
    return out


def waits_for(pr: dict) -> str:
    """What keeps a pull request open, as one reason; the first that applies."""
    if HOLD_LABELS & {label["name"] for label in pr["labels"]["nodes"]}:
        return "a decision of a person (hold label)"
    commits = pr["commits"]["nodes"]
    rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
    if not rollup:
        return "checks that never started"
    if rollup["state"] in RED:
        return "the repair of a failing check"
    if rollup["state"] != "SUCCESS":
        names = sorted(
            {
                ctx.get("name") or ctx["context"]
                for ctx in rollup["contexts"]["nodes"]
                if ctx.get("state") in {"PENDING", "EXPECTED"}
                or ctx.get("status") not in {None, "COMPLETED"}
            }
        )
        return "a pending check: " + (", ".join(names) or "(not named)")
    if any(not thread["isResolved"] for thread in pr["reviewThreads"]["nodes"]):
        return "an open review thread"
    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "changes that a reviewer asked for"
    if pr["reviewDecision"] == "REVIEW_REQUIRED":
        return "an approval"
    if pr["mergeStateStatus"] == "DIRTY":
        return "a rebase (merge conflict)"
    if pr["mergeStateStatus"] == "BLOCKED":
        return "a merge rule that is not met"
    if pr["mergeStateStatus"] == "UNKNOWN":
        return "a merge state that GitHub did not report"
    return "the merge, all checks are green"


def waiting_by_reason(
    prs: list[dict], days: int, now: datetime
) -> dict[str, list[dict]]:
    cutoff = now - timedelta(days=days)
    out: dict[str, list[dict]] = {}
    for pr in prs:
        created = datetime.fromisoformat(pr["createdAt"])
        if pr["repository"]["isArchived"] or created > cutoff:
            continue
        pr["ageDays"] = (now - created).days
        out.setdefault(waits_for(pr), []).append(pr)
    return out


def waiting_body(waiting: dict[str, list[dict]], days: int, now: datetime) -> str:
    total = sum(len(prs) for prs in waiting.values())
    lines = [
        f"{total} Renovate pull requests are open for more than {days} days.",
        "",
        f"Scan date: {now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        "| It waits for | Number | Oldest | Pull requests |",
        "| --- | --- | --- | --- |",
    ]
    for reason, prs in sorted(
        waiting.items(), key=lambda item: (-len(item[1]), item[0])
    ):
        oldest = max(pr["ageDays"] for pr in prs)
        links = " ".join(
            f"[{pr['repository']['nameWithOwner'].split('/')[1]}#{pr['number']}]({pr['url']})"
            for pr in sorted(prs, key=lambda p: p["createdAt"])
        )
        lines.append(
            f"| {reason.replace('|', chr(92) + '|')} | {len(prs)} | {oldest} days | {links} |"
        )
    lines += [
        "",
        (
            "Auto-opened by .github/workflows/renovate-stuck.yml. The scan updates "
            "this issue daily and closes it once no Renovate pull request is that old."
        ),
    ]
    return "\n".join(lines)


def issue_body(repo: str, prs: list[dict], days: int, now: datetime) -> str:
    # No titles: the issue is public, and a title names the version and can say that
    # an update repairs a weakness.
    lines = [
        "## Renovate pull requests with failing checks",
        "",
        f"Repo: `{repo}`",
        f"Scan date: {now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        (
            f"These Renovate pull requests have been open for more than {days} days "
            "and their latest commit has failing checks. Renovate merges only green "
            "pull requests, so each one stays open until someone fixes the cause."
        ),
        "",
        "| Pull request | Open for | Failing checks |",
        "| --- | --- | --- |",
    ]
    for pr in sorted(prs, key=lambda p: p["number"]):
        checks = ", ".join(f"`{c}`" for c in pr["failing"]) or "(none reported)"
        lines.append(
            f"| [#{pr['number']}]({pr['url']}) | {pr['ageDays']} days | {checks} |"
        )
    lines += [
        "",
        (
            "Auto-opened by `.github/workflows/renovate-stuck.yml`. The scan updates "
            "this issue daily and closes it once no Renovate pull request in the "
            "repository is stuck."
        ),
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--days",
        type=int,
        default=3,
        help="minimum age of a stuck pull request (default 3)",
    )
    ap.add_argument(
        "--waiting-days",
        type=int,
        default=7,
        help="minimum age of a pull request in the list of waiting ones (default 7)",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print the actions instead of performing them",
    )
    args = ap.parse_args()

    now = datetime.now(UTC)
    prs = open_renovate_prs()
    stuck = stuck_by_repo(prs, args.days, now)
    existing = issue_sweep.open_issues("renovate-stuck", TITLE_PREFIX)
    print(
        f"renovate-stuck: {len(prs)} open Renovate pull request(s), "
        f"{sum(len(v) for v in stuck.values())} stuck in {len(stuck)} repo(s), "
        f"{len(existing)} open issue(s)"
    )
    issue_sweep.sync(
        "renovate-stuck",
        TITLE_PREFIX,
        LABEL,
        {
            repo: (issue_body(repo, prs, args.days, now), f"{len(prs)} PR")
            for repo, prs in stuck.items()
        },
        existing,
        lambda repo: (
            f"No Renovate pull request in `{repo}` is stuck any more — closed by "
            f"renovate-stuck on {now.strftime('%Y-%m-%dT%H:%M:%SZ')}."
        ),
        args.dry_run,
    )

    waiting = waiting_by_reason(prs, args.waiting_days, now)
    count = sum(len(v) for v in waiting.values())
    issue_sweep.sync(
        "renovate-stuck",
        WAITING_PREFIX,
        LABEL,
        {ORG: (waiting_body(waiting, args.waiting_days, now), f"{count} PR")}
        if waiting
        else {},
        issue_sweep.open_issues("renovate-stuck", WAITING_PREFIX),
        lambda org: (
            f"No Renovate pull request in {org} is open for more than {args.waiting_days} "
            f"days — closed by renovate-stuck on {now.strftime('%Y-%m-%dT%H:%M:%SZ')}."
        ),
        args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
