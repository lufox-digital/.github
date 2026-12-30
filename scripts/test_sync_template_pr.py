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
        if "isInMergeQueue" in q:
            # One state per call from GH_STATES, the last one repeated;
            # merged when the test names none.
            states = json.loads(os.environ.get("GH_STATES", '[{"state": "MERGED"}]'))
            n = len(open(os.environ["GH_LOG"]).read().split("isInMergeQueue")) - 2
            fails = os.environ.get("GH_STATE_FAILS_AT", "").split(",")
            if str(n) in fails or "all" in fails:
                print("HTTP 502", file=sys.stderr)
                sys.exit(1)
            s = {"state": "OPEN", "isDraft": False, "headRefOid": "c0ffee", "isInMergeQueue": False, "reviewDecision": None,
                 "autoMergeRequest": None, "checks": "SUCCESS", "labels": [], "dequeued": 0,
                 "approvedOn": "c0ffee", "reviewState": "APPROVED",
                 **states[min(n, len(states) - 1)]}
            approved, review_state = s.pop("approvedOn"), s.pop("reviewState")
            s["latestReviews"] = {"nodes": [{"state": review_state, "commit": {"oid": approved}}]
                                  if approved else []}
            s["labels"] = {"nodes": [{"name": x} for x in s["labels"]]}
            # As GitHub answers: totalCount counts every timeline item, also
            # with an itemTypes filter (11 on lufox-digital/.github#661 with no
            # removal from the queue, measured 2026-12-13).
            s["timelineItems"] = {"totalCount": 11, "filteredCount": s.pop("dequeued")}
            rollup = {"state": s.pop("checks")} if s["checks"] else None
            s["commits"] = {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}
            out(json.dumps({"data": {"repository": {"pullRequest": s}}}))
        sys.exit(99)  # any other mutation, enablePullRequestAutoMerge among them
    if args[0] == "api" and args[1] == "-X":
        out("{}")
    if args[0] == "api" and args[-1] == ".default_branch":
        out("main")
    if args[0] == "api" and args[1].endswith("/git/ref/heads/main"):
        out(os.environ.get("GH_BASE_SHA", "basesha"))
    if args[0] == "api" and "/git/ref/heads/sync/" in args[1]:
        sys.exit(0 if os.environ.get("GH_BRANCH_EXISTS") == "1" else 1)
    if args[0] == "api" and "/compare/" in args[1]:
        out(open(os.environ["GH_COMPARE"]).read())
    if args[:2] == ["pr", "list"]:
        out(os.environ.get("GH_OPEN_PRS", "[]"))
    if args[:2] == ["pr", "close"]:
        out("")
    if args[:2] == ["pr", "merge"]:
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
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        self.log = self.tmp / "gh.log"
        # A short deadline, so a waiting loop that misses its stop condition
        # ends in the timeout branch instead of hanging the suite.
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "GH_LOG": str(self.log), "SYNC_POLL_SECONDS": "0",
                    "SYNC_WAIT_MINUTES": "0.02", "GH_BASE_SHA": head}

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
    return (a[:2] == ["api", "-X"] or a[:2] in (["pr", "create"], ["pr", "close"], ["pr", "merge"])
            or (a[:2] == ["api", "graphql"] and "mutation" in (call["stdin"] or "")))


class MainTest(Base):
    def setUp(self) -> None:
        super().setUp()
        self.compare = self.tmp / "compare.json"
        self.env["GH_COMPARE"] = str(self.compare)

    def branch(self, files: list[dict], authors: tuple[str, ...] = (BOT,),
               prs: tuple[dict, ...] = (OWN_PR,), behind: int = 0) -> None:
        self.env["GH_BRANCH_EXISTS"] = "1"
        self.env["GH_OPEN_PRS"] = json.dumps(list(prs))
        commits = [{"sha": "c0ffee", "author": {"login": a}, "commit": {"author": {"email": a}}}
                   for a in authors]
        self.compare.write_text(json.dumps({"commits": commits, "files": files,
                                            "behind_by": behind}))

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

    def test_new_branch_new_pr_without_merging(self) -> None:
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
        self.assertEqual(inp["expectedHeadOid"], self.env["GH_BASE_SHA"])
        self.assertEqual([a["path"] for a in inp["fileChanges"]["additions"]],
                         [".github/labeler.yml"])
        self.assertEqual([c["args"][:2] for c in self.writes()][-1], ["pr", "create"])
        self.assertIn("opened https://x/pull/8", r.stdout)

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

    def test_a_held_pull_request_is_not_replaced_by_one_without_the_label(self) -> None:
        self.change_labeler()
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                self.log.unlink(missing_ok=True)
                held = {**OWN_PR, "labels": [{"name": label}]}
                self.branch([{"filename": ".github/old.yml", "status": "added", "sha": "abc"}], prs=(held,))
                for extra in ((), ("--dry-run",)):
                    r = self._run_script(*extra)
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn(f"https://x/pull/7 is held by label {label}", r.stderr)
                self.assertEqual(self.writes(), [])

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

    def test_a_failed_branch_with_a_human_commit_is_not_replaced(self) -> None:
        self.branch(self.change_labeler(), authors=(BOT, "maintainer"), behind=2)
        r = self._run_script(GH_STATES=json.dumps([{"checks": "FAILURE"}]))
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
        self.assertFalse(any("pull/9" in " ".join(c["args"]) for c in self.writes()))
        self.assertTrue(any(c["args"][:2] == ["pr", "create"] for c in self.writes()))

    def merge_calls(self) -> list[list[str]]:
        return [c["args"] for c in self.writes() if c["args"][:2] == ["pr", "merge"]]

    def state_reads(self) -> int:
        return sum(1 for c in self._calls() if "isInMergeQueue" in (c["stdin"] or ""))

    def test_waits_for_checks_and_approval_then_enqueues(self) -> None:
        self.change_labeler()
        states = [{"checks": None}, {"checks": "PENDING"},
                  {"reviewDecision": "REVIEW_REQUIRED"}, {"reviewDecision": "APPROVED"},
                  {"isInMergeQueue": True}]
        r = self._run_script(GH_STATES=json.dumps(states), SYNC_POLL_SECONDS="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.merge_calls(),
                         [["pr", "merge", "https://x/pull/8", "-R", "lufox-digital/demo-skill",
                           "--merge", "--match-head-commit", "c0ffee"]])
        self.assertEqual(self.state_reads(), 5)
        self.assertIn("added to the merge queue", r.stdout)

    def test_pull_request_already_queued_by_auto_merge_deps_is_not_merged_again(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"isInMergeQueue": True}]),
                             SYNC_POLL_SECONDS="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_open_pull_request_carrying_the_change_is_landed(self) -> None:
        # The case a scheduled run repeats: an earlier run left the pull request open.
        self.branch(self.change_labeler())
        r = self._run_script(GH_STATES=json.dumps([{}, {"state": "MERGED"}]),
                             SYNC_POLL_SECONDS="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[:3] for c in self.merge_calls()],
                         [["pr", "merge", "https://x/pull/7"]])
        self.assertFalse(any(c["args"][:2] in (["pr", "create"], ["pr", "close"])
                             for c in self.writes()))

    def test_failed_pull_request_behind_the_default_branch_is_replaced(self) -> None:
        # 2026-12-28: a check was broken on main of four consumers and repaired
        # there. The next run would have read the old failure again.
        self.branch(self.change_labeler(), behind=2)
        for checks in ("FAILURE", "ERROR"):
            with self.subTest(checks=checks):
                self.log.unlink(missing_ok=True)
                r = self._run_script(GH_STATES=json.dumps([{"checks": checks}, {}, {"state": "MERGED"}]))
                self.assertEqual(r.returncode, 0, r.stderr)
                writes = [c["args"] for c in self.writes()]
                self.assertEqual([w[:3] for w in writes[:3]],
                                 [["pr", "close", "https://x/pull/7"], ["api", "-X", "DELETE"],
                                  ["api", "-X", "POST"]])
                self.assertIn("behind main", writes[0][-1])
                self.assertIn(f"sha={self.env['GH_BASE_SHA']}", writes[2])
                self.assertEqual([c[2] for c in self.merge_calls()], ["https://x/pull/8"])

    def test_dry_run_reports_the_replacement_and_writes_nothing(self) -> None:
        self.branch(self.change_labeler(), behind=2)
        r = self._run_script("--dry-run", GH_STATES=json.dumps([{"checks": "FAILURE"}]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would replace https://x/pull/7", r.stdout)
        self.assertEqual(self.writes(), [])

    def test_failed_pull_request_on_the_current_default_branch_stays(self) -> None:
        self.branch(self.change_labeler())
        r = self._run_script(GH_STATES=json.dumps([{"checks": "FAILURE"}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a check failed", r.stderr)
        self.assertEqual(self.writes(), [])

    def test_a_moved_default_branch_alone_replaces_nothing(self) -> None:
        self.branch(self.change_labeler(), behind=2)
        r = self._run_script(GH_STATES=json.dumps([{"checks": "PENDING"}, {}, {"state": "MERGED"}]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c["args"][:3] for c in self.writes()],
                         [["pr", "merge", "https://x/pull/7"]])

    def test_a_failed_pull_request_a_person_may_have_stopped_is_not_replaced(self) -> None:
        # The new pull request would not carry that decision and would merge.
        self.branch(self.change_labeler(), behind=2)
        for state in (
            {"isDraft": True},
            {"labels": ["deps-no-automerge"]},
            {"reviewDecision": "CHANGES_REQUESTED"},
            {"reviewState": "CHANGES_REQUESTED"},
            {"reviewState": "DISMISSED"},
            {"dequeued": 1},
        ):
            with self.subTest(state=state):
                self.log.unlink(missing_ok=True)
                r = self._run_script(GH_STATES=json.dumps([{"checks": "FAILURE", **state}]))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("not replaced: a person may have stopped it", r.stderr)
                self.assertEqual(self.writes(), [])

    def test_a_failed_pull_request_that_changed_meanwhile_is_not_replaced(self) -> None:
        self.branch(self.change_labeler(), behind=2)
        for state, message in (
            ({"headRefOid": "pushed-by-someone"}, "moved to pushed-by-someone"),
            ({"state": "CLOSED"}, "was closed"),
        ):
            with self.subTest(state=state):
                self.log.unlink(missing_ok=True)
                r = self._run_script(GH_STATES=json.dumps([{"checks": "FAILURE", **state}]))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(message, r.stderr)
                self.assertEqual(self.writes(), [])

    def test_a_queued_pull_request_with_a_failed_check_is_not_replaced(self) -> None:
        # A check the branch does not require can fail in a pull request that is queued.
        self.branch(self.change_labeler(), behind=2)
        r = self._run_script(GH_STATES=json.dumps([{"checks": "FAILURE", "isInMergeQueue": True}]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("is in the merge queue", r.stdout)
        self.assertEqual(self.writes(), [])

    def test_an_unreadable_state_replaces_nothing(self) -> None:
        self.branch(self.change_labeler(), behind=2)
        r = self._run_script(GH_STATES=json.dumps([{"checks": "FAILURE"}]), GH_STATE_FAILS_AT="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a check failed", r.stderr)
        self.assertEqual(self.writes(), [])

    def test_dry_run_does_not_land_an_open_pull_request(self) -> None:
        self.branch(self.change_labeler())
        r = self._run_script("--dry-run", GH_STATES=json.dumps([{}]), SYNC_POLL_SECONDS="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.writes(), [])

    def test_failed_check_leaves_the_pull_request_open(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"checks": "PENDING"}, {"checks": "FAILURE"}]),
                             SYNC_POLL_SECONDS="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a check failed", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_requested_changes_leave_the_pull_request_open(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"reviewDecision": "CHANGES_REQUESTED"}]),
                             SYNC_POLL_SECONDS="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("asks for changes", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_missing_approval_times_out_without_merging(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"reviewDecision": "REVIEW_REQUIRED"}]),
                             SYNC_POLL_SECONDS="0", SYNC_WAIT_MINUTES="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("REVIEW_REQUIRED after 0 minutes", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_armed_instead_of_merged_is_cleared_and_reported(self) -> None:
        self.change_labeler()
        states = [{}, {"autoMergeRequest": {"enabledAt": "t"}}]
        r = self._run_script(GH_STATES=json.dumps(states), SYNC_POLL_SECONDS="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual([c[5] for c in self.merge_calls()], ["--merge", "--disable-auto"])

    def test_push_to_the_branch_while_waiting_stops_the_merge(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"checks": "PENDING"},
                                                   {"headRefOid": "pushed-by-someone"}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("moved to pushed-by-someone", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_hold_label_stops_the_merge(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"labels": ["deps-no-automerge"]}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("held by label deps-no-automerge", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_pull_request_the_queue_removed_before_is_not_enqueued_again(self) -> None:
        self.branch(self.change_labeler())
        r = self._run_script(GH_STATES=json.dumps([{"dequeued": 1}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("removed it before", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_failed_state_read_is_retried(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{}, {}, {"isInMergeQueue": True}]),
                             GH_STATE_FAILS_AT="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("retrying", r.stderr)

    def test_passing_checks_without_an_approval_are_not_merged(self) -> None:
        # A fast status can make the rollup SUCCESS before the CI runs exist;
        # the approval of the auto-merge workflow is the floor.
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"approvedOn": None}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no approval of c0ffee", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_an_approval_of_an_older_commit_does_not_count(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"approvedOn": "0ld"}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.merge_calls(), [])

    def test_a_comment_review_is_no_approval(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"reviewState": "COMMENTED"}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no approval of c0ffee", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_a_late_approval_is_waited_for(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"approvedOn": None}, {}, {"isInMergeQueue": True}]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[5] for c in self.merge_calls()], ["--merge"])

    def test_state_that_stays_unreadable_ends_at_the_deadline(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATE_FAILS_AT="all")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not read its state", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_default_branch_moved_since_the_checkout_writes_nothing(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_BASE_SHA="moved")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("moved to moved", r.stderr)
        self.assertEqual(self.writes(), [])

    def test_failed_read_after_the_merge_call_is_retried(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{}, {"isInMergeQueue": True}]),
                             GH_STATE_FAILS_AT="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("after the merge call, retrying", r.stderr)
        self.assertEqual([c[5] for c in self.merge_calls()], ["--merge"])

    def test_unreadable_result_of_the_merge_call_clears_a_request(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{}]), GH_STATE_FAILS_AT="1,2,3,4,5")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not read the result of the merge call", r.stderr)
        self.assertEqual([c[5] for c in self.merge_calls()], ["--merge", "--disable-auto"])

    def test_closed_pull_request_is_not_merged(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"state": "CLOSED"}]))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("was closed", r.stderr)
        self.assertEqual(self.merge_calls(), [])

    def test_error_rollup_stops_without_waiting(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{"checks": "ERROR"}]),
                             SYNC_WAIT_MINUTES="0.05")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a check failed", r.stderr)

    def test_still_open_after_the_merge_call_is_reported(self) -> None:
        self.change_labeler()
        r = self._run_script(GH_STATES=json.dumps([{}]), SYNC_POLL_SECONDS="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("still open", r.stderr)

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
