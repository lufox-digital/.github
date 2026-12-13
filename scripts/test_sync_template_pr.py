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
    if args[0] == "api" and "--jq" in args and args[-1] == ".default_branch":
        out("main")
    if args[0] == "api" and args[1].endswith("/git/ref/heads/main"):
        out("basesha")
    if args[0] == "api" and "/git/ref/heads/sync/" in args[1]:
        sys.exit(0 if os.environ.get("GH_BRANCH_EXISTS") == "1" else 1)
    if args[0] == "api" and args[1] in ("-X",):
        out("{}")
    if args[:2] == ["pr", "list"]:
        out(json.dumps([{"number": 7, "url": "https://x/pull/7", "id": "PR_7"}] if os.environ.get("GH_OPEN_PR") == "1" else []))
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


class MainTest(Base):
    def test_in_sync_makes_no_call(self) -> None:
        r = self._run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("in sync", r.stdout)
        self.assertEqual(self._calls(), [])

    def test_dry_run_lists_files_and_makes_no_call(self) -> None:
        (self.repo / ".github" / "labeler.yml").write_text("a: c\n")
        r = self._run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(".github/labeler.yml", r.stdout)
        self.assertEqual(self._calls(), [])

    def test_new_branch_new_pr_auto_merge(self) -> None:
        (self.repo / ".github" / "labeler.yml").write_text("a: c\n")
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
        self.assertEqual(inp["branch"]["branchName"], "sync/template-skill")
        self.assertEqual([a["path"] for a in inp["fileChanges"]["additions"]],
                         [".github/labeler.yml"])
        self.assertTrue(any(c["args"][:2] == ["pr", "create"] for c in calls))
        merge = [json.loads(c["stdin"]) for c in calls
                 if c["stdin"] and "enablePullRequestAutoMerge" in c["stdin"]]
        self.assertEqual([m["variables"]["id"] for m in merge], ["PR_8"])

    def test_existing_branch_is_reset_and_open_pr_reused(self) -> None:
        (self.repo / ".github" / "labeler.yml").write_text("a: c\n")
        r = self._run_script(GH_BRANCH_EXISTS="1", GH_OPEN_PR="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self._calls()
        reset = [c for c in calls if c["args"][:3] == ["api", "-X", "PATCH"]]
        self.assertEqual(len(reset), 1)
        self.assertIn("sha=basesha", reset[0]["args"])
        self.assertIn("force=true", reset[0]["args"])
        self.assertFalse(any(c["args"][:2] == ["pr", "create"] for c in calls))
        merge = [json.loads(c["stdin"]) for c in calls
                 if c["stdin"] and "enablePullRequestAutoMerge" in c["stdin"]]
        self.assertEqual([m["variables"]["id"] for m in merge], ["PR_7"])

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
