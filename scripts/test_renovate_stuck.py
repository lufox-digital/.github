"""Tests for renovate-stuck.py: what the search reads, what a pull request waits for, the issue bodies."""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import unittest
from datetime import UTC, datetime
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    "renovate_stuck", pathlib.Path(__file__).with_name("renovate-stuck.py")
)
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

NOW = datetime(2027, 1, 1, 22, 0, tzinfo=UTC)


def pull_request(
    number=643,
    created="2026-12-03T10:00:00Z",
    state="SUCCESS",
    contexts=(),
    labels=(),
    resolved=(),
    review="APPROVED",
    merge_state="BLOCKED",
    repo="lufox-digital/.github",
    archived=False,
):
    return {
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "title": "chore(deps): update softprops/action-gh-release action to v3.1.1",
        "createdAt": created,
        "reviewDecision": review,
        "mergeStateStatus": merge_state,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "reviewThreads": {"nodes": [{"isResolved": r} for r in resolved]},
        "repository": {"nameWithOwner": repo, "isArchived": archived},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "statusCheckRollup": state
                        and {"state": state, "contexts": {"nodes": list(contexts)}}
                    }
                }
            ]
        },
    }


def answer(nodes=(), count=None, cursor=None):
    return json.dumps(
        {
            "data": {
                "search": {
                    "issueCount": len(nodes) if count is None else count,
                    "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor},
                    "nodes": list(nodes),
                }
            }
        }
    )


class Search(unittest.TestCase):
    def read(self, *answers, **env):
        """open_renovate_prs() against recorded answers; the calls are kept in self.calls."""
        self.calls = []
        replies = list(answers)

        def run(argv, name, env=None):
            self.calls.append((argv, env))
            return replies.pop(0)

        with (
            mock.patch.object(rs.issue_sweep, "run", run),
            mock.patch.dict(os.environ, env, clear=True),
        ):
            return rs.open_renovate_prs()

    def query(self, call):
        return next(a for a in self.calls[call][0] if a.startswith("q="))

    def test_a_token_that_sees_no_renovate_pull_request_at_all_stops_the_run(self):
        # What GITHUB_TOKEN got on every run since 2026-10-19 (#638).
        with self.assertRaisesRegex(SystemExit, "cannot see them"):
            self.read(answer(), answer(count=0))
        self.assertNotIn("is:open", self.query(1))

    def test_no_open_pull_request_is_an_answer_when_closed_ones_are_found(self):
        self.assertEqual(self.read(answer(), answer(count=4000)), [])

    def test_every_page_is_read(self):
        first, second = pull_request(1), pull_request(2)
        got = self.read(answer([first], 2, "c1"), answer([second], 2))
        self.assertEqual([p["number"] for p in got], [1, 2])
        self.assertIn("after=c1", self.calls[1][0])

    def test_a_pull_request_that_two_pages_repeat_counts_once(self):
        one = pull_request(1)
        got = self.read(answer([one], 1, "c1"), answer([one], 1))
        self.assertEqual(len(got), 1)

    def test_a_pull_request_that_closes_between_two_pages_makes_the_run_read_again(
        self,
    ):
        # Number 1 closes after page 1: number 3 moves into the range already read,
        # and the count of page 2 falls to the number of pull requests found.
        one, two, three = pull_request(1), pull_request(2), pull_request(3)
        got = self.read(
            answer([one], 3, "c1"), answer([two], 2), answer([two, three], 2)
        )
        self.assertEqual([p["number"] for p in got], [2, 3])

    def test_a_search_that_stays_short_stops_the_run(self):
        short = [answer([pull_request(1)], 2)] * rs.READ_ATTEMPTS
        with self.assertRaisesRegex(SystemExit, "counted 2 .* returned 1"):
            self.read(*short)

    def test_the_search_is_limited_to_public_repositories(self):
        self.read(answer([pull_request()]))
        self.assertIn("is:public", self.query(0))

    def test_the_search_uses_the_search_token(self):
        self.read(answer([pull_request()]), GH_TOKEN="issues", SEARCH_TOKEN="app")
        self.assertEqual(self.calls[0][1]["GH_TOKEN"], "app")

    def test_without_a_search_token_the_search_uses_the_normal_one(self):
        self.read(answer([pull_request()]), GH_TOKEN="issues")
        self.assertEqual(self.calls[0][1]["GH_TOKEN"], "issues")


class WaitsFor(unittest.TestCase):
    def test_an_open_review_thread_on_a_green_pull_request(self):
        # .github#643 on 2027-01-01: approved, green, three unresolved zizmor threads.
        pr = pull_request(resolved=[True, False, False, False])
        self.assertEqual(rs.waits_for(pr), "an open review thread")

    def test_a_pending_status_is_named(self):
        # phpbu-docker#212 on 2027-01-01.
        pr = pull_request(
            state="PENDING",
            contexts=[
                {"context": "renovate/stability-days", "state": "PENDING"},
                {"context": "DCO", "state": "SUCCESS"},
                {"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        self.assertEqual(rs.waits_for(pr), "a pending check: renovate/stability-days")

    def test_a_running_check_is_named(self):
        pr = pull_request(
            state="PENDING",
            contexts=[{"name": "build", "status": "QUEUED", "conclusion": None}],
        )
        self.assertEqual(rs.waits_for(pr), "a pending check: build")

    def test_a_hold_label_comes_before_everything_else(self):
        for label in ("deps-no-automerge", "deps-major"):
            pr = pull_request(labels=["ci", label], state="FAILURE")
            self.assertEqual(rs.waits_for(pr), "a decision of a person (hold label)")

    def test_the_other_reasons(self):
        for reason, changes in (
            ("the repair of a failing check", {"state": "FAILURE"}),
            ("checks that never started", {"state": None}),
            ("changes that a reviewer asked for", {"review": "CHANGES_REQUESTED"}),
            ("an approval", {"review": "REVIEW_REQUIRED"}),
            ("a rebase (merge conflict)", {"merge_state": "DIRTY"}),
            ("a merge rule that is not met", {"merge_state": "BLOCKED"}),
            (
                "a merge state that GitHub did not report",
                {"merge_state": "UNKNOWN"},
            ),
            (
                "the merge, all checks are green",
                {"merge_state": "CLEAN", "resolved": [True]},
            ),
        ):
            with self.subTest(reason):
                self.assertEqual(rs.waits_for(pull_request(**changes)), reason)


class FailingChecks(unittest.TestCase):
    def test_a_cancelled_check_is_named(self):
        # t3x-nr-repurpose#277 on 2027-01-01: red only through a cancelled run.
        name = "auto-merge / Auto-merge dependency PRs"
        pr = pull_request(
            state="FAILURE",
            contexts=[
                {"name": name, "status": "COMPLETED", "conclusion": "CANCELLED"},
                {"name": "DCO", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        self.assertEqual(rs.failing_checks(pr), [name])


class Waiting(unittest.TestCase):
    def test_only_pull_requests_older_than_the_limit_count(self):
        old = pull_request(1, created="2026-12-25T21:59:00Z")
        young = pull_request(2, created="2026-12-25T22:01:00Z")
        got = rs.waiting_by_reason([old, young], 7, NOW)
        self.assertEqual([p["number"] for v in got.values() for p in v], [1])

    def test_an_archived_repository_does_not_count(self):
        self.assertEqual(
            rs.waiting_by_reason([pull_request(archived=True)], 7, NOW), {}
        )

    def test_the_body_counts_by_reason_and_links_the_oldest_first(self):
        prs = [
            pull_request(5, created="2026-12-20T00:00:00Z", review="REVIEW_REQUIRED"),
            pull_request(4, created="2026-12-10T00:00:00Z", review="REVIEW_REQUIRED"),
            pull_request(3, labels=["deps-no-automerge"]),
        ]
        body = rs.waiting_body(rs.waiting_by_reason(prs, 7, NOW), 7, NOW)
        self.assertIn("3 Renovate pull requests are open for more than 7 days.", body)
        link = "[.github#{0}](https://github.com/lufox-digital/.github/pull/{0})"
        self.assertIn(
            f"| an approval | 2 | 22 days | {link.format(4)} {link.format(5)} |", body
        )


class PublicText(unittest.TestCase):
    def test_no_issue_body_names_the_title_of_a_pull_request(self):
        pr = pull_request(state="FAILURE")
        stuck = rs.stuck_by_repo([pr], 3, NOW)["lufox-digital/.github"]
        bodies = (
            rs.issue_body("lufox-digital/.github", stuck, 3, NOW),
            rs.waiting_body(rs.waiting_by_reason([pr], 7, NOW), 7, NOW),
        )
        for body in bodies:
            self.assertIn(pr["url"], body)
            self.assertNotIn("action-gh-release", body)


class Main(unittest.TestCase):
    def test_both_kinds_of_issue_are_synced(self):
        prs = [pull_request(1, state="FAILURE"), pull_request(2)]
        with (
            mock.patch.object(rs, "open_renovate_prs", return_value=prs),
            mock.patch.object(rs.issue_sweep, "open_issues", return_value={}),
            mock.patch.object(rs.issue_sweep, "sync") as sync,
            mock.patch("sys.argv", ["renovate-stuck.py"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rs.main()
        red, waiting = (call.args for call in sync.call_args_list)
        self.assertEqual(
            (red[1], list(red[3])), ("Renovate stuck: ", ["lufox-digital/.github"])
        )
        self.assertEqual(
            (waiting[1], list(waiting[3])), ("Renovate waiting: ", ["lufox-digital"])
        )


if __name__ == "__main__":
    unittest.main()
