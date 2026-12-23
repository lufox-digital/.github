#!/usr/bin/env python3
"""Stop the automatic merge of every held pull request of an organisation.

A pull request with a hold label (deps-no-automerge or deps-major) waits for a person. The label
is only read by a workflow run, while an armed auto-merge request and a merge queue entry are
carried out by GitHub without looking at labels. So a label that is set after the request was
armed, or a request that is armed on a labelled pull request, would not stop the merge.

This script searches the organisation for open pull requests with a hold label, clears an armed
auto-merge request and removes a merge queue entry, whoever created them, and reads the pull
request back. It prints one line per pull request it acts on. central-merge-queue.yml runs it
before central_queue.py; the call helpers and the deadline are the ones of that script.

Exit status: 1 when the search failed, when a pull request is still armed or queued afterwards,
or when it merged before it could be held. 0 otherwise. A search that returned less than it
counted is a warning: a pull request that moved between two pages waits for the next run.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import central_queue
from central_queue import DISABLE_AUTO_MUTATION, SEARCH_LIMIT, OutOfTime, Unreadable, graphql, read_with_retries

HOLD_LABELS = ("deps-no-automerge", "deps-major")

FIELDS = """id number state isInMergeQueue
      repository { nameWithOwner } labels(first: 100) { nodes { name } }
      autoMergeRequest { enabledBy { login } }"""

SEARCH_QUERY = """
query($q: String!, $endCursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $endCursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { %s } }
  }
}
""" % FIELDS

READ_QUERY = "query($id: ID!) { node(id: $id) { ... on PullRequest { %s } } }" % FIELDS

DEQUEUE_MUTATION = """
mutation($id: ID!) {
  dequeuePullRequest(input: {id: $id}) { clientMutationId }
}
"""


def held_pull_requests(org: str) -> tuple[list[dict], int]:
    """The open pull requests that carry a hold label now, and how many the search missed."""
    query = f"org:{org} is:pr is:open archived:false label:{','.join(HOLD_LABELS)}"
    pages = [page["data"]["search"] for page in read_with_retries(SEARCH_QUERY, {"q": query}, paginate=True)]
    found = {node["id"]: node for page in pages for node in page["nodes"] if node}
    counted = min(page["issueCount"] for page in pages)
    if counted >= SEARCH_LIMIT:
        raise Unreadable(f"the search counted {counted} pull requests and reads at most {SEARCH_LIMIT}")
    # The labels in the answer are current, the search index can lag behind them.
    return [node for node in found.values() if hold_labels(node)], max(0, counted - len(found))


def hold_labels(pr: dict) -> list[str]:
    names = {node["name"] for node in pr["labels"]["nodes"]}
    return [label for label in HOLD_LABELS if label in names]


def hold(pr: dict, dry_run: bool) -> tuple[bool, str]:
    """Clear what would merge this pull request. Returns (whether it is held now, what happened)."""
    actions = []
    if pr["isInMergeQueue"]:
        actions.append((DEQUEUE_MUTATION, "remove", "removed", "it from the merge queue"))
    if pr["autoMergeRequest"]:
        login = (pr["autoMergeRequest"].get("enabledBy") or {}).get("login") or "an unknown account"
        actions.append((DISABLE_AUTO_MUTATION, "clear", "cleared", f"the auto-merge request of {login}"))
    why = " - hold label " + ", ".join(hold_labels(pr))
    if dry_run:
        return True, "would " + " and ".join(f"{verb} {what}" for _, verb, _, what in actions) + why

    errors = []
    for mutation, *_ in actions:
        try:
            graphql(mutation, {"id": pr["id"]})
        except Unreadable as error:
            errors.append(str(error))
    # The state afterwards decides, not the answer of the call.
    after = read_with_retries(READ_QUERY, {"id": pr["id"]})["data"]["node"]
    cause = f" ({'; '.join(errors)})" if errors else ""
    if after["state"] == "MERGED":
        return False, "merged before it could be held" + why + cause
    left = [text for text, still in (("armed", after["autoMergeRequest"]),
                                     ("in the merge queue", after["isInMergeQueue"])) if still]
    if left and after["state"] == "OPEN":
        return False, "still " + " and ".join(left) + why + cause
    return True, " and ".join(f"{done} {what}" for _, _, done, what in actions) + why


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--org", default=os.environ.get("CENTRAL_QUEUE_ORG", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-minutes", type=float, default=2)
    args = parser.parse_args(argv)
    if not args.org:
        print("::error::No organisation: pass --org or set CENTRAL_QUEUE_ORG.")
        return 1
    central_queue.DEADLINE = time.monotonic() + args.max_minutes * 60

    try:
        held, missed = held_pull_requests(args.org)
    except (Unreadable, OutOfTime) as error:
        print(f"::error::Could not list the held pull requests: {error}")
        return 1
    failed = False
    if missed:
        print(f"::warning::The search returned {missed} pull request(s) less than it counted; the next run searches again.")
    active = [pr for pr in held if pr["autoMergeRequest"] or pr["isInMergeQueue"]]
    print(f"{len(held)} held pull request(s), {len(active)} armed or queued" + (" (dry run)" if args.dry_run else ""))
    for pr in active:
        name = f"{pr['repository']['nameWithOwner']}#{pr['number']}"
        try:
            done, text = hold(pr, args.dry_run)
        except (Unreadable, OutOfTime) as error:
            done, text = False, f"could not be read back, so it may still merge: {error}"
        failed = failed or not done
        print(f"{'' if done else '::error::'}{name}: {text}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
