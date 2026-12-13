"""Tests for scripts/sync_template_pr.py.

Run: python3 -m unittest discover -s scripts -p 'test_sync_template_pr.py' -v
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sync_template_pr

SCRIPT = HERE / "sync_template_pr.py"

# A stand-in for gh: logs each call as one JSON line and answers the calls
# the script makes with canned output. GH_BRANCH_EXISTS=1 makes the branch
# lookup succeed; GH_OPEN_PR=1 makes "pr list" return an open pull request.
FAKE_GH = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    args = sys.argv[1:]
    stdin = sys.stdin.read() if "--input" in args else None
    with open(os.environ["GH_LOG"], "a") as f:
        f.write(json.dumps({"args": args, "stdin": stdin}) + "\\n")
    def out(s):
        print(s)
        sys.exit(0)
    if args[:2] == ["api", "graphql"]:
        q = json.loads(stdin)["query"]
        if "createCommitOnBranch" in q:
            out(json.dumps({"data": {"createCommitOnBranch": {"commit": {"oid": "c0ffee", "url": "u"}}}}))
        out(json.dumps({"data": {"enablePullRequestAutoMerge": {"clientMutationId": None}}}))
    if args[0] == "api" and args[1] == "-X":
        out("{}")
    if args[0] == "api" and args[-1] == ".default_branch":
        out("main")
    if args[0] == "api" and args[1].endswith("/git/ref/heads/main"):
        out("basesha")
    if args[0] == "api" and "/git/ref/heads/sync/" in args[1]:
        sys.exit(0 if os.environ.get("GH_BRANCH_EXISTS") == "1" else 1)
    if args[0] == "api" and "/compare/" in args[1]:
        out(open(os.environ["GH_COMPARE"]).read())
    if args[:2] == ["pr", "list"]:
        out(os.environ.get("GH_OPEN_PRS", "[]"))
    if args[:2] == ["pr", "close"]:
        out("")
    if args[:2] == ["pr", "create"]:
        out("https://x/pull/8")
    if args[:2] == ["pr", "view"]:
        out(json.dumps({"number": 8, "url": "https://x/pull/8", "id": "PR_8"}))
    sys.stderr.write("unexpected gh call: %r\\n" % args)
    sys.exit(99)
''')


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "consumer"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.org")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github" / "workflows" / "lint.yml").write_text("name: lint\n")
        (self.repo / ".github" / "labeler.yml").write_text("a: b\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        self.log = self.tmp / "gh.log"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "GH_LOG": str(self.log)}

    def _run_script(self, *extra: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "lufox-digital/demo-skill", "skill",
             str(self.repo), *extra],
            capture_output=True, text=True, env={**self.env, **env}, check=False)

    def _calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class FileChangesTest(Base):
    def test_modified_new_and_deleted_files(self) -> None:
        (self.repo / ".github" / "workflows" / "lint.yml").write_text("name: lint2\n")
        (self.repo / ".github" / "workflows" / "new").mkdir()
        (self.repo / ".github" / "workflows" / "new" / "x.yml").write_bytes(b"\x00bin\n")
        (self.repo / ".github" / "labeler.yml").unlink()
        changes = sync_template_pr.file_changes(self.repo)
        self.assertEqual(
            [a["path"] for a in changes["additions"]],
            [".github/workflows/lint.yml", ".github/workflows/new/x.yml"])
        self.assertEqual(
            base64.b64decode(changes["additions"][1]["contents"]), b"\x00bin\n")
        self.assertEqual(changes["deletions"], [{"path": ".github/labeler.yml"}])

    def test_change_outside_github_dir_is_refused(self) -> None:
        (self.repo / "yaml.py").write_text("x = 1\n")
        with self.assertRaises(SystemExit) as cm:
            sync_template_pr.file_changes(self.repo)
        self.assertIn("yaml.py", str(cm.exception))

    def test_symlink_leaving_the_checkout_is_refused(self) -> None:
        outside = self.tmp / "outside.txt"
        outside.write_text("secret\n")
        (self.repo / ".github" / "evil.yml").symlink_to(outside)
        with self.assertRaises(SystemExit) as cm:
            sync_template_pr.file_changes(self.repo)
        self.assertIn("leaves the checkout", str(cm.exception))

    def test_clean_checkout_has_no_changes(self) -> None:
        self.assertEqual(sync_template_pr.file_changes(self.repo), {})


BOT = "netresearch-project-bot[bot]"
OWN_PR = {"number": 7, "url": "https://x/pull/7", "id": "PR_7",
          "isCrossRepository": False, "headRepositoryOwner": {"login": "lufox-digital"}}
FORK_PR = {"number": 9, "url": "https://x/pull/9", "id": "PR_9",
           "isCrossRepository": True, "headRepositoryOwner": {"login": "stranger"}}


def is_write(call: dict) -> bool:
    a = call["args"]
    return (a[:2] == ["api", "-X"] or a[:2] in (["pr", "create"], ["pr", "close"])
            or (a[:2] == ["api", "graphql"] and "mutation" in (call["stdin"] or "")))


class MainTest(Base):
    def setUp(self) -> None:
        super().setUp()
        self.compare = self.tmp / "compare.json"
        self.env["GH_COMPARE"] = str(self.compare)

    def branch(self, files: list[dict], authors: tuple[str, ...] = (BOT,),
               prs: tuple[dict, ...] = (OWN_PR,)) -> None:
        self.env["GH_BRANCH_EXISTS"] = "1"
        self.env["GH_OPEN_PRS"] = json.dumps(list(prs))
        commits = [{"author": {"login": a}, "commit": {"author": {"email": a}}} for a in authors]
        self.compare.write_text(json.dumps({"commits": commits, "files": files}))

    def change_labeler(self) -> list[dict]:
        data = b"a: c\n"
        (self.repo / ".github" / "labeler.yml").write_bytes(data)
        return [{"filename": ".github/labeler.yml", "status": "modified",
                 "sha": sync_template_pr.blob_sha(data)}]

    def writes(self) -> list[dict]:
        return [c for c in self._calls() if is_write(c)]

    def test_blob_sha_matches_git(self) -> None:
        f = self.tmp / "b"
        f.write_bytes(b"a: c\n")
        out = subprocess.run(["git", "hash-object", str(f)], capture_output=True,
                             text=True, check=True).stdout.strip()
        self.assertEqual(sync_template_pr.blob_sha(b"a: c\n"), out)

    def test_in_sync_without_branch_writes_nothing(self) -> None:
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("in sync", r.stdout)
        self.assertEqual(self.writes(), [])

    def test_dry_run_lists_files_and_writes_nothing(self) -> None:
        self.change_labeler()
        r = self._run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(".github/labeler.yml", r.stdout)
        self.assertEqual(self.writes(), [])

    def test_new_branch_new_pr_auto_merge(self) -> None:
        self.change_labeler()
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self._calls()
        create_ref = [c for c in calls if c["args"][:3] == ["api", "-X", "POST"]]
        self.assertEqual(len(create_ref), 1)
        self.assertIn("ref=refs/heads/sync/template-skill", create_ref[0]["args"])
        commit = [json.loads(c["stdin"]) for c in calls
                  if c["stdin"] and "createCommitOnBranch" in c["stdin"]]
        self.assertEqual(len(commit), 1)
        inp = commit[0]["variables"]["input"]
        self.assertEqual(inp["expectedHeadOid"], "basesha")
        self.assertEqual([a["path"] for a in inp["fileChanges"]["additions"]],
                         [".github/labeler.yml"])
        merge = [json.loads(c["stdin"]) for c in calls
                 if c["stdin"] and "enablePullRequestAutoMerge" in c["stdin"]]
        self.assertEqual([m["variables"]["id"] for m in merge], ["PR_8"])

    def test_outdated_bot_branch_is_replaced(self) -> None:
        self.change_labeler()
        self.branch([{"filename": ".github/other.yml", "status": "added", "sha": "abc"}])
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        writes = [c["args"][:3] for c in self.writes()]
        self.assertIn(["pr", "close", "https://x/pull/7"], writes)
        self.assertIn(["api", "-X", "DELETE"], writes)
        self.assertLess(writes.index(["api", "-X", "DELETE"]), writes.index(["api", "-X", "POST"]))
        self.assertTrue(any(c["args"][:2] == ["pr", "create"] for c in self.writes()))

    def test_branch_already_carrying_the_change_is_left_alone(self) -> None:
        self.branch(self.change_labeler())
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already carries", r.stdout)
        self.assertEqual(self.writes(), [])

    def test_branch_with_a_human_commit_is_not_touched(self) -> None:
        self.change_labeler()
        self.branch([], authors=(BOT, "maintainer"))
        r = self._run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("maintainer", r.stderr)
        self.assertEqual(self.writes(), [])

    def test_fork_pr_with_the_same_branch_name_is_ignored(self) -> None:
        self.change_labeler()
        self.branch([{"filename": ".github/other.yml", "status": "added", "sha": "abc"}],
                    prs=(FORK_PR,))
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(any(c["args"][:2] == ["pr", "close"] for c in self.writes()))
        merge = [json.loads(c["stdin"]) for c in self._calls()
                 if c["stdin"] and "enablePullRequestAutoMerge" in c["stdin"]]
        self.assertEqual([m["variables"]["id"] for m in merge], ["PR_8"])

    def test_in_sync_closes_an_outdated_sync_pr(self) -> None:
        self.branch([{"filename": ".github/labeler.yml", "status": "modified", "sha": "abc"}])
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        writes = [c["args"][:3] for c in self.writes()]
        self.assertEqual(writes, [["pr", "close", "https://x/pull/7"], ["api", "-X", "DELETE"]])

    def test_in_sync_dry_run_closes_nothing(self) -> None:
        self.branch([{"filename": ".github/labeler.yml", "status": "modified", "sha": "abc"}])
        r = self._run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would close", r.stdout)
        self.assertEqual(self.writes(), [])

    def test_invalid_repository_is_refused_before_any_call(self) -> None:
        (self.repo / ".github" / "labeler.yml").write_text("a: c\n")
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "lufox-digital/demo;rm", "skill", str(self.repo)],
            capture_output=True, text=True, env=self.env, check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("owner/name", r.stderr)
        self.assertEqual(self._calls(), [])

    def test_unknown_template_is_refused_before_any_call(self) -> None:
        (self.repo / ".github" / "labeler.yml").write_text("a: c\n")
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "lufox-digital/demo-skill", "../x", str(self.repo)],
            capture_output=True, text=True, env=self.env, check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown template", r.stderr)
        self.assertEqual(self._calls(), [])

    def test_failing_gh_call_exits_non_zero(self) -> None:
        (self.repo / ".github" / "labeler.yml").write_text("a: c\n")
        bad = self.tmp / "badbin"
        bad.mkdir()
        (bad / "gh").write_text("#!/bin/sh\necho denied >&2\nexit 1\n")
        (bad / "gh").chmod(0o755)
        r = subprocess.run(
            [sys.executable, str(SCRIPT), "lufox-digital/demo-skill", "skill", str(self.repo)],
            capture_output=True, text=True, check=False,
            env={**os.environ, "PATH": f"{bad}:{os.environ['PATH']}"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("denied", r.stderr)


if __name__ == "__main__":
    unittest.main()
