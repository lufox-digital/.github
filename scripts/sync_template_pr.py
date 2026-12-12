#!/usr/bin/env python3
"""Commit a template sync through the GitHub API and open an auto-merging PR.

Usage:
  sync_template_pr.py <owner/repo> <template> <checkout> [--dry-run]

<checkout> is a checkout of the default branch of <owner/repo> in which
scripts/sync-template.sh --apply-to has copied the template. This script reads
what changed there (git status), refuses any change outside .github/, and:

  1. points branch sync/template-<template> at the head of the default branch
     (creating it, or resetting an earlier sync commit),
  2. commits the changed files to it with the GraphQL createCommitOnBranch
     mutation, so GitHub signs the commit and the bot author needs no DCO
     sign-off,
  3. opens a pull request for the branch, or keeps the open one,
  4. enables auto-merge, so the pull request merges (through the merge queue
     where the repository has one) once the required checks pass.

With no change it prints that the repository is in sync and exits 0. With
--dry-run it prints the files it would commit and changes nothing.

Needs gh and GH_TOKEN with contents, pull requests and workflows write access
to <owner/repo>. Workflow files can only be committed with the workflows
permission; without it step 2 fails and the script exits non-zero.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
from pathlib import Path

TEMPLATES = {"skill", "go-app", "go-lib", "php-module", "typo3-extension"}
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

    changes = file_changes(checkout)
    paths = [c["path"] for c in changes.get("additions", []) + changes.get("deletions", [])]
    if not paths:
        print(f"[{repo}] in sync with templates/{template}")
        return 0
    print(f"[{repo}] {len(paths)} file(s) differ from templates/{template}:")
    for p in paths:
        print(f"  {p}")
    if dry_run:
        print(f"[{repo}] dry run: nothing committed")
        return 0

    base = gh("api", f"repos/{repo}", "--jq", ".default_branch").strip()
    base_sha = gh("api", f"repos/{repo}/git/ref/heads/{base}", "--jq", ".object.sha").strip()
    exists = subprocess.run(
        ["gh", "api", f"repos/{repo}/git/ref/heads/{branch}"],
        check=False, capture_output=True, text=True).returncode == 0
    if exists:
        gh("api", "-X", "PATCH", f"repos/{repo}/git/refs/heads/{branch}",
           "-f", f"sha={base_sha}", "-F", "force=true")
    else:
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

    open_prs = json.loads(gh("pr", "list", "-R", repo, "--head", branch,
                             "--state", "open", "--json", "number,url,id"))
    if open_prs:
        pr = open_prs[0]
        print(f"[{repo}] updated {pr['url']}")
    else:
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


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
