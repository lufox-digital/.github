#!/usr/bin/env python3
"""Commit a template sync through the GitHub API and open a pull request.

Usage:
  sync_template_pr.py <owner/repo> <template> <checkout> [--dry-run]

<checkout> is a checkout of the default branch of <owner/repo> in which
scripts/sync-template.sh --apply-to has copied the template. This script reads
what changed there (git status), refuses any change outside .github/, and:

  1. reads the branch sync/template-<template>. When a commit on it was not
     made by the sync bot, it stops and changes nothing. When the branch and
     its open pull request already carry this change, it goes to step 5,
     unless failed checks are all that keeps the pull request open and the
     branch is behind the default branch: then it goes on with step 2, because
     GitHub does not run the checks again for a repaired default branch. When
     an open sync pull request carries a hold label, it stops and exits
     non-zero, because the pull request that replaces it would carry no label,
  2. otherwise closes the open sync pull request, deletes the branch, and
     creates it again at the head of the default branch,
  3. commits the changed files to it with the GraphQL createCommitOnBranch
     mutation, so GitHub signs the commit,
  4. opens a pull request for the branch,
  5. waits until its checks pass and the consumer's auto-merge-deps.yml has
     approved the commit it pushed, then merges it, which on a branch with a
     merge queue adds it to the queue. auto-merge-deps.yml only approves a
     sync pull request and never merges it; its gate gives up after 15
     minutes, and the checks of many pull requests opened at once wait longer
     than that for runners. A later run lands a pull request an earlier run
     left open.

The script exits non-zero when the pull request does not land: a check
failed, a review asks for changes, a deps-no-automerge or deps-major label
holds it, the merge queue removed it before, nothing changed within
SYNC_WAIT_MINUTES (default 50, because the app token lasts an hour), or GitHub
did not merge or enqueue it.

A pull request from a fork whose branch has the same name is never taken as
the sync pull request. When the checkout has no change and a sync branch
exists, the script closes its pull request and deletes the branch, so an
outdated sync cannot merge later.

With --dry-run it prints what it would do and changes nothing.

Needs gh and GH_TOKEN with contents, pull requests and workflows write access
to <owner/repo>. Workflow files can only be committed with the workflows
permission; without it step 2 fails and the script exits non-zero.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

TEMPLATES = {"skill", "go-app", "go-lib", "php-module", "typo3-extension"}
BOT_LOGIN = "netresearch-project-bot[bot]"
REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
# The app token of template-sync.yml expires one hour after it is minted.
WAIT_MINUTES = float(os.environ.get("SYNC_WAIT_MINUTES", "50"))
HOLD_LABELS = {"deps-no-automerge", "deps-major"}
POLL_SECONDS = float(os.environ.get("SYNC_POLL_SECONDS", "30"))
# gh pr view has no isInMergeQueue field.
STATE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) { pullRequest(number: $number) {"
    " state isDraft headRefOid isInMergeQueue reviewDecision autoMergeRequest { enabledAt }"
    " latestReviews(first: 20) { nodes { state commit { oid } } }"
    " labels(first: 50) { nodes { name } }"
    # totalCount counts every timeline item whatever itemTypes says;
    # filteredCount counts the ones itemTypes selects.
    " timelineItems(itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) { filteredCount }"
    " commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } } }"
)

TITLE = "ci: sync with lufox-digital/.github templates/{template}"
BODY = (
    "Opened by the scheduled template sync of lufox-digital/.github "
    "(.github/workflows/template-sync.yml). It brings the files the "
    "{template} template governs back in line with templates/{template}/.github/ "
    "The repository's auto-merge workflow approves it, and the sync job merges it once "
    "its checks pass.\n\n"
    "To keep a file different from the template, add its path to "
    "intentional-drift in .github/template.yaml; the next sync then leaves it alone."
)


def file_changes(checkout: Path) -> dict:
    """Return createCommitOnBranch fileChanges for the checkout's changes."""
    out = subprocess.run(
        ["git", "-C", str(checkout), "status", "--porcelain=v1", "-z",
         "--untracked-files=all"],
        check=True, capture_output=True,
    ).stdout.decode()
    additions, deletions = [], []
    for entry in filter(None, out.split("\0")):
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            raise SystemExit(f"unexpected rename or copy in the checkout: {entry!r}")
        if not path.startswith(".github/"):
            # The template governs .github/ only; anything else changed in the
            # checkout did not come from the template and is not committed.
            raise SystemExit(f"change outside .github/ in the checkout: {path}")
        if "D" in status:
            deletions.append({"path": path})
        else:
            target = (checkout / path).resolve()
            if not target.is_relative_to(checkout.resolve()):
                raise SystemExit(f"path leaves the checkout: {path}")
            data = target.read_bytes()
            additions.append({"path": path,
                              "contents": base64.b64encode(data).decode()})
    changes = {}
    if additions:
        changes["additions"] = sorted(additions, key=lambda a: a["path"])
    if deletions:
        changes["deletions"] = sorted(deletions, key=lambda d: d["path"])
    return changes


def gh(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(["gh", *args], check=False, input=stdin,
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"gh {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result.stdout


def graphql(query: str, variables: dict) -> dict:
    payload = json.dumps({"query": query, "variables": variables})
    data = json.loads(gh("api", "graphql", "--input", "-", stdin=payload))
    if data.get("errors"):
        raise SystemExit(f"GraphQL error: {data['errors']}")
    return data["data"]


def blob_sha(data: bytes) -> str:
    """Return the git blob SHA of data, as GitHub's compare API reports it."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def wanted_files(changes: dict) -> set[tuple[str, str]]:
    """Return (path, blob SHA or "removed") for each change."""
    out = {(d["path"], "removed") for d in changes.get("deletions", [])}
    for a in changes.get("additions", []):
        out.add((a["path"], blob_sha(base64.b64decode(a["contents"]))))
    return out


def own_open_prs(repo: str, branch: str) -> list[dict]:
    """Open PRs from branch in repo itself; a fork's branch of the same name is not ours."""
    owner = repo.split("/")[0].lower()
    prs = json.loads(gh("pr", "list", "-R", repo, "--head", branch, "--state", "open",
                        "--json", "number,url,id,isCrossRepository,headRepositoryOwner,labels"))
    return [p for p in prs if not p["isCrossRepository"]
            and p["headRepositoryOwner"]["login"].lower() == owner]


def main(argv: list[str]) -> int:
    args = [a for a in argv if a != "--dry-run"]
    dry_run = len(args) != len(argv)
    if len(args) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    repo, template, checkout = args[0], args[1], Path(args[2])
    if not REPO_RE.fullmatch(repo):
        print(f"not an owner/name repository: {repo!r}", file=sys.stderr)
        return 2
    if template not in TEMPLATES:
        print(f"unknown template: {template!r}", file=sys.stderr)
        return 2
    branch = f"sync/template-{template}"
    bot = os.environ.get("SYNC_BOT_LOGIN", BOT_LOGIN)

    changes = file_changes(checkout)
    paths = [c["path"] for c in changes.get("additions", []) + changes.get("deletions", [])]

    # Read the state of the sync branch before anything is written.
    base = gh("api", f"repos/{repo}", "--jq", ".default_branch").strip()
    # The template was applied to the checkout. A commit to the default branch
    # since then is missing there, and a sync commit built on the newer head
    # would revert it.
    base_sha = gh("api", f"repos/{repo}/git/ref/heads/{base}", "--jq", ".object.sha").strip()
    checked_out = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                 check=True, capture_output=True, text=True).stdout.strip()
    if checked_out != base_sha:
        print(f"[{repo}] {base} moved to {base_sha} after the checkout of {checked_out}; "
              "nothing written, the next run syncs it", file=sys.stderr)
        return 1
    exists = subprocess.run(
        ["gh", "api", f"repos/{repo}/git/ref/heads/{branch}"],
        check=False, capture_output=True, text=True).returncode == 0
    prs = own_open_prs(repo, branch) if exists else []
    branch_files: set[tuple[str, str]] = set()
    branch_head = ""
    if exists:
        cmp = json.loads(gh("api", f"repos/{repo}/compare/{base}...{branch}"))
        foreign = sorted({(c.get("author") or {}).get("login") or c["commit"]["author"]["email"]
                          for c in cmp["commits"]
                          if (c.get("author") or {}).get("login") != bot})
        if foreign:
            # Someone else pushed to the sync branch, for example a fix for its
            # CI. Replacing the branch would destroy that work.
            raise SystemExit(f"[{repo}] {branch} carries commits by {', '.join(foreign)}, "
                             f"not only by {bot}; leaving it alone. Merge or close its "
                             "pull request, or delete the branch, and the next sync replaces it.")
        branch_files = {(f["filename"], "removed" if f["status"] == "removed" else f["sha"])
                        for f in cmp["files"]}
        # The commit whose authors were just checked; land() merges only this one.
        branch_head = cmp["commits"][-1]["sha"] if cmp["commits"] else ""

    if not paths:
        print(f"[{repo}] in sync with templates/{template}")
        if exists:
            # An older sync pull request would now bring back what the template dropped.
            print(f"[{repo}] {'would close' if dry_run else 'closing'} the outdated {branch}")
            if not dry_run:
                retire(repo, branch, prs, "The repository is in sync with the template now.")
        return 0
    print(f"[{repo}] {len(paths)} file(s) differ from templates/{template}:")
    for p in paths:
        print(f"  {p}")
    reason = "Superseded by a newer template sync."
    if exists and branch_head and branch_files == wanted_files(changes) and prs:
        url = prs[0]["url"]
        print(f"[{repo}] {url} already carries this change")
        if not (cmp["behind_by"] and only_checks_failed(repo, prs[0]["number"], branch_head)):
            return 0 if dry_run else land(repo, prs[0]["number"], url, branch_head)
        print(f"[{repo}] {'would replace' if dry_run else 'replacing'} {url}: its checks failed "
              f"and {branch} is behind {base}")
        reason = (f"The checks failed and this branch is behind {base}. A new pull request "
                  f"runs them on the current {base}.")
    for p in prs:
        held = HOLD_LABELS & {label["name"] for label in p.get("labels", [])}
        if held:
            # The pull request that replaces it would carry no label and merge.
            print(f"[{repo}] {p['url']} is held by label {', '.join(sorted(held))}; "
                  "left open, nothing written", file=sys.stderr)
            return 1
    if dry_run:
        print(f"[{repo}] dry run: nothing committed")
        return 0

    if exists:
        retire(repo, branch, prs, reason)
    gh("api", "-X", "POST", f"repos/{repo}/git/refs",
       "-f", f"ref=refs/heads/{branch}", "-f", f"sha={base_sha}")

    commit = graphql(
        "mutation($input: CreateCommitOnBranchInput!) {"
        " createCommitOnBranch(input: $input) { commit { oid url } } }",
        {"input": {
            "branch": {"repositoryNameWithOwner": repo, "branchName": branch},
            "expectedHeadOid": base_sha,
            "message": {"headline": TITLE.format(template=template),
                        "body": BODY.format(template=template)},
            "fileChanges": changes,
        }},
    )["createCommitOnBranch"]["commit"]
    print(f"[{repo}] committed {commit['oid']} to {branch}")

    url = gh("pr", "create", "-R", repo, "--head", branch, "--base", base,
             "--title", TITLE.format(template=template),
             "--body", BODY.format(template=template)).strip().splitlines()[-1]
    print(f"[{repo}] opened {url}")
    return land(repo, int(url.rstrip("/").rsplit("/", 1)[1]), url, commit["oid"])


def pr_state(repo: str, number: int) -> dict:
    owner, name = repo.split("/")
    return graphql(STATE_QUERY, {"owner": owner, "name": name, "number": number}
                   )["repository"]["pullRequest"]


def rollup_of(state: dict) -> str | None:
    """Return the combined state of the checks on the head commit."""
    nodes = state["commits"]["nodes"]
    return (nodes[0]["commit"]["statusCheckRollup"] or {}).get("state") if nodes else None


def only_checks_failed(repo: str, number: int, head: str) -> bool:
    """Return whether failed checks of <head> are all that keeps the pull request open.

    A draft, a hold label, a request for changes, a dismissed review and a
    removal from the merge queue can be a person's decision. A new pull request
    would not carry it and would merge, so each of them keeps the open one.
    """
    try:
        s = pr_state(repo, number)
    except SystemExit as e:
        print(f"[{repo}] could not read pull request {number}: {e}", file=sys.stderr)
        return False
    if (rollup_of(s) not in ("FAILURE", "ERROR") or s["state"] != "OPEN"
            or s["headRefOid"] != head or s["isInMergeQueue"]):
        return False
    reviews = {s["reviewDecision"], *(r["state"] for r in s["latestReviews"]["nodes"])}
    if (s["isDraft"] or s["timelineItems"]["filteredCount"]
            or HOLD_LABELS & {n["name"] for n in s["labels"]["nodes"]}
            or reviews & {"CHANGES_REQUESTED", "DISMISSED"}):
        print(f"[{repo}] pull request {number} is not replaced: a person may have stopped it",
              file=sys.stderr)
        return False
    return True


def land(repo: str, number: int, url: str, head: str) -> int:
    """Wait for the checks and the approval, then merge or enqueue the pull request.

    Only commit <head> is merged: it is the commit this run made, or the one
    whose authors it checked. A commit pushed to the branch while the script
    waits stops it, so the bot never merges work nobody reviewed.
    """
    deadline = time.monotonic() + WAIT_MINUTES * 60
    while True:
        try:
            s = pr_state(repo, number)
        except SystemExit as e:
            # A failed read says nothing about the pull request; read again.
            if time.monotonic() >= deadline:
                print(f"[{repo}] {url}: could not read its state: {e}; left open",
                      file=sys.stderr)
                return 1
            print(f"[{repo}] could not read {url}, retrying: {e}", file=sys.stderr)
            time.sleep(POLL_SECONDS)
            continue
        rollup = rollup_of(s)
        if s["state"] == "MERGED" or s["isInMergeQueue"]:
            print(f"[{repo}] {url} {'merged' if s['state'] == 'MERGED' else 'is in the merge queue'}")
            return 0
        if s["state"] == "CLOSED":
            print(f"[{repo}] {url} was closed", file=sys.stderr)
            return 1
        held = HOLD_LABELS & {n["name"] for n in s["labels"]["nodes"]}
        if held:
            print(f"[{repo}] {url}: held by label {', '.join(sorted(held))}; left open",
                  file=sys.stderr)
            return 1
        if s["timelineItems"]["filteredCount"]:
            # Enqueued by an earlier run and dropped, typically by a failed
            # merge_group check. Enqueueing again would report success weekly
            # while the pull request never lands.
            print(f"[{repo}] {url}: the merge queue removed it before; left open",
                  file=sys.stderr)
            return 1
        if s["headRefOid"] != head:
            print(f"[{repo}] {url}: the branch moved to {s['headRefOid']}, not the commit "
                  f"{head} this run checked; left open", file=sys.stderr)
            return 1
        if rollup in ("FAILURE", "ERROR"):
            print(f"[{repo}] {url}: a check failed; left open", file=sys.stderr)
            return 1
        if s["reviewDecision"] == "CHANGES_REQUESTED":
            print(f"[{repo}] {url}: a review asks for changes; left open", file=sys.stderr)
            return 1
        # The auto-merge workflow approves the pull request from a run of the
        # push that started the CI runs. Before that approval a fast status
        # alone can make the rollup SUCCESS while the CI runs do not exist yet.
        approved = any(r["state"] == "APPROVED" and (r["commit"] or {}).get("oid") == head
                       for r in s["latestReviews"]["nodes"])
        if rollup == "SUCCESS" and approved and s["reviewDecision"] in (None, "APPROVED"):
            break
        if time.monotonic() >= deadline:
            print(f"[{repo}] {url}: checks {rollup or 'not reported'}, "
                  f"{'approved' if approved else f'no approval of {head}'}, review "
                  f"{s['reviewDecision'] or 'none'} after {WAIT_MINUTES:g} minutes; left open",
                  file=sys.stderr)
            return 1
        time.sleep(POLL_SECONDS)

    gh("pr", "merge", url, "-R", repo, "--merge", "--match-head-commit", head)
    # gh pr merge also exits 0 when GitHub only armed auto-merge, for example
    # because an unresolved conversation holds the pull request, and on a
    # merge-queue branch such a request never becomes a queue entry.
    for _ in range(5):
        try:
            s = pr_state(repo, number)
            break
        except SystemExit as e:
            print(f"[{repo}] could not read {url} after the merge call, retrying: {e}",
                  file=sys.stderr)
            time.sleep(POLL_SECONDS)
    else:
        # The outcome is unknown. Clear a request GitHub may have armed; gh
        # refuses --disable-auto for a pull request in the merge queue, so an
        # entry that did reach the queue stays there.
        subprocess.run(["gh", "pr", "merge", url, "-R", repo, "--disable-auto"],
                       check=False, capture_output=True, text=True)
        print(f"[{repo}] {url}: could not read the result of the merge call; any armed "
              "auto-merge request was cleared, check the pull request", file=sys.stderr)
        return 1
    if s["state"] == "MERGED" or s["isInMergeQueue"]:
        print(f"[{repo}] {url} {'merged' if s['state'] == 'MERGED' else 'added to the merge queue'}")
        return 0
    if s["autoMergeRequest"]:
        gh("pr", "merge", url, "-R", repo, "--disable-auto")
        print(f"[{repo}] {url}: GitHub armed auto-merge instead of merging; request "
              "cleared, left open", file=sys.stderr)
        return 1
    print(f"[{repo}] {url}: the merge call succeeded but the pull request is still open",
          file=sys.stderr)
    return 1


def retire(repo: str, branch: str, prs: list[dict], reason: str) -> None:
    """Close the open sync pull requests and delete the sync branch."""
    for p in prs:
        gh("pr", "close", p["url"], "-R", repo, "--comment", reason)
        print(f"[{repo}] closed {p['url']}")
    gh("api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
