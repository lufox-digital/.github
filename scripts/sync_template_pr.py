#!/usr/bin/env python3
"""Commit a template sync through the GitHub API and open an auto-merging PR.

Usage:
  sync_template_pr.py <owner/repo> <template> <checkout> [--dry-run]

<checkout> is a checkout of the default branch of <owner/repo> in which
scripts/sync-template.sh --apply-to has copied the template. This script reads
what changed there (git status), refuses any change outside .github/, and:

  1. reads the branch sync/template-<template>. When a commit on it was not
     made by the sync bot, it stops and changes nothing. When the branch and
     its open pull request already carry this change, it stops too,
  2. otherwise closes the open sync pull request, deletes the branch, and
     creates it again at the head of the default branch,
  3. commits the changed files to it with the GraphQL createCommitOnBranch
     mutation, so GitHub signs the commit,
  4. opens a pull request for the branch and enables auto-merge.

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
from pathlib import Path

TEMPLATES = {"skill", "go-app", "go-lib", "php-module", "typo3-extension"}
BOT_LOGIN = "netresearch-project-bot[bot]"
REPO_RE = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")

TITLE = "ci: sync with lufox-digital/.github templates/{template}"
BODY = (
    "Opened by the scheduled template sync of lufox-digital/.github "
    "(.github/workflows/template-sync.yml). It brings the files the "
    "{template} template governs back in line with templates/{template}/.github/ "
    "and merges by itself once the required checks pass.\n\n"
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


def wanted_files(changes: dict, checkout: Path) -> set[tuple[str, str]]:
    """Return (path, blob SHA or "removed") for each change in the checkout."""
    out = {(d["path"], "removed") for d in changes.get("deletions", [])}
    for a in changes.get("additions", []):
        out.add((a["path"], blob_sha(base64.b64decode(a["contents"]))))
    return out


def own_open_prs(repo: str, branch: str) -> list[dict]:
    """Open PRs from branch in repo itself; a fork's branch of the same name is not ours."""
    owner = repo.split("/")[0].lower()
    prs = json.loads(gh("pr", "list", "-R", repo, "--head", branch, "--state", "open",
                        "--json", "number,url,id,isCrossRepository,headRepositoryOwner"))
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
    exists = subprocess.run(
        ["gh", "api", f"repos/{repo}/git/ref/heads/{branch}"],
        check=False, capture_output=True, text=True).returncode == 0
    prs = own_open_prs(repo, branch) if exists else []
    branch_files: set[tuple[str, str]] = set()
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
    if exists and branch_files == wanted_files(changes, checkout) and prs:
        print(f"[{repo}] {prs[0]['url']} already carries this change")
        return 0
    if dry_run:
        print(f"[{repo}] dry run: nothing committed")
        return 0

    if exists:
        retire(repo, branch, prs, "Superseded by a newer template sync.")
    base_sha = gh("api", f"repos/{repo}/git/ref/heads/{base}", "--jq", ".object.sha").strip()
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
    pr = json.loads(gh("pr", "view", url, "--json", "number,url,id"))
    print(f"[{repo}] opened {pr['url']}")

    graphql(
        "mutation($id: ID!) { enablePullRequestAutoMerge("
        "input: {pullRequestId: $id, mergeMethod: MERGE}) { clientMutationId } }",
        {"id": pr["id"]},
    )
    print(f"[{repo}] auto-merge enabled for {pr['url']}")
    return 0


def retire(repo: str, branch: str, prs: list[dict], reason: str) -> None:
    """Close the open sync pull requests and delete the sync branch."""
    for p in prs:
        gh("pr", "close", p["url"], "-R", repo, "--comment", reason)
        print(f"[{repo}] closed {p['url']}")
    gh("api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
