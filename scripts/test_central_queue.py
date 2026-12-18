"""Run scripts/central_queue.py and central-merge-queue.yml against recorded check lists.

The script runs for real, with gh replaced by a stub that answers the search,
the pull request read, the check list and the two mutations from a scenario
file. yq and jq are the real ones: the check programs are read from
auto-merge-deps.yml, so the check lists recorded for scripts/
test_auto_merge_deps_checks.py (fixtures/auto-merge-deps/) decide here as they
decide there. The workflow is read with yq and its run step is executed with
python3 stubbed.
"""

import copy
import datetime
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/central_queue.py"
WORKFLOW = ROOT / ".github/workflows/central-merge-queue.yml"
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures/auto-merge-deps"
ORG = "lufox-digital"
HEAD = "0123456789abcdef0123456789abcdef01234567"
OLD_HEAD = "f" * 40
HEAD_COMMITTED = "2026-12-10T10:00:00Z"

GH_STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
d = pathlib.Path(os.environ["STUB_DIR"])
args = sys.argv[1:]
scenario = json.loads((d / "scenario.json").read_text())
query = next(a[len("query="):] for a in args if a.startswith("query="))
fields = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in args if "=" in a and not a.startswith("query=")}


def log(kind, **kw):
    with (d / "calls.jsonl").open("a") as out:
        out.write(json.dumps({"kind": kind, **kw}) + "\n")


def count(key):
    path = d / f"count-{key}"
    n = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(n))
    return n


def fail(message, code=1):
    print(message, file=sys.stderr)
    sys.exit(code)


assert args[:2] == ["api", "graphql"], args
if "search(" in query:
    assert "--paginate" in args and "--slurp" in args, args
    log("search", q=fields["q"])
    if scenario.get("search_fail"):
        fail("HTTP 502")
    print(json.dumps(scenario["search"]))
elif "enqueuePullRequest" in query:
    assert "expectedHeadOid: $oid" in query, query
    log("enqueue", id=fields["id"], oid=fields["oid"])
    (d / "enqueue_attempted").write_text("1")
    if scenario.get("enqueue_fail"):
        fail(scenario["enqueue_fail"])
    (d / "queued").write_text("1")
    print(json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "e", "position": 1}}}}))
elif "disablePullRequestAutoMerge" in query:
    log("disable", id=fields["id"])
    if scenario.get("disable_fail"):
        fail("gh: cannot disable")
    (d / "disabled").write_text("1")
    print(json.dumps({"data": {"disablePullRequestAutoMerge": {"clientMutationId": None}}}))
elif "statusCheckRollup" in query:
    assert "--paginate" in args and "--slurp" in args, args
    assert "number" in fields, args
    log("checks", repo=fields["repo"], number=fields["number"])
    if scenario.get("checks_fail"):
        fail("HTTP 502")
    print(json.dumps(scenario["checks"]))
else:
    n = count("read")
    log("read", repo=fields["repo"], number=fields["number"])
    if n <= scenario.get("read_fail_first", 0):
        fail("HTTP 502")
    pr = json.loads(json.dumps(scenario.get("pr_by_number", {}).get(str(fields["number"]), scenario["pr"])))
    if scenario.get("moved_on_enqueue") and (d / "enqueue_attempted").exists():
        pr["headRefOid"] = "e" * 40
    if scenario.get("read_fail_after_enqueue") and (d / "enqueue_attempted").exists():
        fail("HTTP 502")
    if scenario.get("gone_after_enqueue") and (d / "queued").exists():
        print(json.dumps({"data": {"repository": {"pullRequest": None}}}))
        sys.exit(0)
    if scenario.get("gone_after_disable") and (d / "disabled").exists():
        print(json.dumps({"data": {"repository": {"pullRequest": None}}}))
        sys.exit(0)
    if scenario.get("moved_after_disable") and (d / "disabled").exists():
        pr["headRefOid"] = "e" * 40
    if (d / "disabled").exists() and not scenario.get("stays_armed"):
        pr["autoMergeRequest"] = None
    if (d / "queued").exists() and not scenario.get("not_queued_after_enqueue"):
        if scenario.get("merged_after_enqueue"):
            pr["state"] = "MERGED"
        else:
            pr["isInMergeQueue"] = True
    print(json.dumps({"data": {"repository": {"pullRequest": pr}}}))
"""


def ago(hours):
    """A timestamp the given number of hours before now, in the form GitHub writes it."""
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def contexts(pages):
    for page in pages:
        yield page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"]


def with_status(pages, state):
    """The pages with renovate/stability-days in the given state, replacing a recorded one."""
    pages = copy.deepcopy(pages)
    for nodes in contexts(pages):
        nodes[:] = [n for n in nodes if n.get("context") != "renovate/stability-days"]
    next(contexts(pages)).append({"__typename": "StatusContext", "context": "renovate/stability-days",
                                  "state": state})
    return pages


def without_checks(pages):
    pages = copy.deepcopy(pages)
    for nodes in contexts(pages):
        nodes[:] = []
    return pages


def pull_request(**kw):
    pr = {"id": "PR_1", "state": "OPEN", "isDraft": False, "headRefOid": HEAD, "baseRefName": "main",
          "isInMergeQueue": False, "isMergeQueueEnabled": True, "author": {"login": "renovate"},
          "labels": {"nodes": []}, "autoMergeRequest": None, "reviewDecision": None,
          "latestReviews": {"nodes": []},
          "commits": {"nodes": [{"commit": {"committedDate": HEAD_COMMITTED}}]},
          "timelineItems": {"filteredCount": 0, "nodes": []},
          "reviews": {"nodes": [{"author": {"login": "github-actions"}, "commit": {"oid": HEAD}}]}}
    pr.update(kw)
    return pr


def candidate(number=1, repo="example", queue=True):
    return {"number": number, "baseRefName": "main", "isMergeQueueEnabled": queue,
            "repository": {"nameWithOwner": f"{ORG}/{repo}"}, "author": {"login": "renovate"}}


def search_pages(*nodes, per_page=50):
    chunks = [list(nodes[i:i + per_page]) for i in range(0, len(nodes), per_page)] or [[]]
    return [{"data": {"search": {"issueCount": len(nodes), "pageInfo": {"hasNextPage": False},
                                 "nodes": chunk}}} for chunk in chunks]


GREEN = load("t3x-nr-vault-478")


def scenario(**kw):
    base = {"search": search_pages(candidate()), "pr": pull_request(), "checks": GREEN}
    base.update(kw)
    return base


def run_script(scn, *args, env=None):
    """Run the script; return (exit code, stdout, the calls gh got, as dicts)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        (tmp / "bin").mkdir()
        gh = tmp / "bin" / "gh"
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        (tmp / "scenario.json").write_text(json.dumps(scn))
        environment = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "STUB_DIR": str(tmp),
                       "CENTRAL_QUEUE_ORG": ORG, "CENTRAL_QUEUE_RETRY_PAUSE": "0", "PYTHONDONTWRITEBYTECODE": "1",
                       **(env or {})}
        result = subprocess.run(["python3", "-I", str(SCRIPT), *args], env=environment,
                                capture_output=True, text=True)
        calls_file = tmp / "calls.jsonl"
        calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
        return result.returncode, result.stdout + result.stderr, calls


def kinds(calls):
    return [c["kind"] for c in calls]


def changes(calls):
    return [k for k in kinds(calls) if k in ("enqueue", "disable")]


class DecisionTest(unittest.TestCase):
    """Which pull requests get enqueued, and that every other one is left alone."""

    def assert_skipped(self, scn, reason, args=()):
        code, output, calls = run_script(scn, *args)
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: skip - ", output)
        self.assertIn(reason, output)
        self.assertEqual(changes(calls), [], output)

    def test_an_approved_green_pull_request_is_enqueued_at_the_head_that_was_read(self):
        code, output, calls = run_script(scenario())
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: enqueue - 0123456 approved, ", output)
        self.assertEqual([c for c in calls if c["kind"] == "enqueue"],
                         [{"kind": "enqueue", "id": "PR_1", "oid": HEAD}])
        self.assertIn("Summary: 1 enqueue", output)

    def test_the_search_asks_for_open_renovate_pull_requests_of_the_organisation(self):
        _, _, calls = run_script(scenario())
        query = next(c["q"] for c in calls if c["kind"] == "search")
        for part in (f"org:{ORG}", "is:pr", "is:open", "author:app/renovate", "archived:false"):
            self.assertIn(part, query)

    def test_a_dry_run_names_the_decision_and_changes_nothing(self):
        code, output, calls = run_script(scenario(), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: would enqueue - ", output)
        self.assertIn("(dry run)", output)
        self.assertEqual(changes(calls), [])

    def test_a_pull_request_that_is_not_open_is_left_alone(self):
        for state in ("CLOSED", "MERGED"):
            with self.subTest(state=state):
                self.assert_skipped(scenario(pr=pull_request(state=state)), "not open")

    def test_a_draft_is_left_alone(self):
        self.assert_skipped(scenario(pr=pull_request(isDraft=True)), "draft")

    def test_a_pull_request_of_someone_else_is_left_alone(self):
        for login in ("dependabot", "someone", "renovate-fork"):
            with self.subTest(login=login):
                self.assert_skipped(scenario(pr=pull_request(author={"login": login})), "not a Renovate")

    def test_a_base_branch_without_a_merge_queue_is_left_alone_even_when_the_search_said_otherwise(self):
        self.assert_skipped(scenario(pr=pull_request(isMergeQueueEnabled=False)), "has no merge queue")

    def test_a_queued_pull_request_is_left_alone(self):
        self.assert_skipped(scenario(pr=pull_request(isInMergeQueue=True)), "already in the merge queue")

    def test_each_hold_label_stops_it(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                labels = {"nodes": [{"name": "dependencies"}, {"name": label}]}
                self.assert_skipped(scenario(pr=pull_request(labels=labels)), f"hold label {label}")

    def test_an_approval_of_another_commit_does_not_count(self):
        reviews = {"nodes": [{"author": {"login": "github-actions"}, "commit": {"oid": OLD_HEAD}}]}
        self.assert_skipped(scenario(pr=pull_request(reviews=reviews)), "no approval of 0123456")

    def test_an_approval_by_someone_else_does_not_count(self):
        reviews = {"nodes": [{"author": {"login": "someone"}, "commit": {"oid": HEAD}}]}
        self.assert_skipped(scenario(pr=pull_request(reviews=reviews)), "no approval of 0123456")

    def test_a_pull_request_without_any_approval_is_left_alone(self):
        self.assert_skipped(scenario(pr=pull_request(reviews={"nodes": []})), "no approval of 0123456")

    def test_a_failed_check_stops_it(self):
        self.assert_skipped(scenario(checks=load("t3x-contexts-221")), "failed: ")

    def test_a_cancelled_check_without_a_replacement_stops_it(self):
        self.assert_skipped(scenario(checks=load("ldap-manager-717")), "cancelled without a replacement")

    def test_a_pending_check_stops_it(self):
        pages = copy.deepcopy(GREEN)
        node = next(n for nodes in contexts(pages) for n in nodes if n.get("status") == "COMPLETED")
        node["status"], node["conclusion"] = "IN_PROGRESS", None
        self.assert_skipped(scenario(checks=pages), "check(s) pending")

    def test_an_empty_check_list_stops_it(self):
        self.assert_skipped(scenario(checks=without_checks(GREEN)), "no checks reported yet")

    def test_a_stability_status_that_has_not_passed_stops_it(self):
        for state in ("PENDING", "FAILURE", "ERROR"):
            with self.subTest(state=state):
                self.assert_skipped(scenario(checks=with_status(GREEN, state)),
                                    f"renovate/stability-days is {state.lower()}")

    def test_a_passed_stability_status_is_named_and_a_missing_one_is_said_to_be_missing(self):
        _, output, _ = run_script(scenario(checks=with_status(GREEN, "SUCCESS")))
        self.assertIn("renovate/stability-days passed", output)
        _, output, _ = run_script(scenario())
        self.assertIn("no renovate/stability-days status", output)

    def test_a_review_asking_for_changes_after_the_approval_stops_it(self):
        # The bot's approval of the head commit stays; a person's later review does not erase it.
        for pr in (pull_request(reviewDecision="CHANGES_REQUESTED"),
                   pull_request(latestReviews={"nodes": [{"state": "CHANGES_REQUESTED", "author": {"login": "someone"}}]}),
                   pull_request(reviewDecision="APPROVED", latestReviews={"nodes": [
                       {"state": "APPROVED", "author": {"login": "github-actions"}},
                       {"state": "CHANGES_REQUESTED", "author": {"login": "someone"}}]})):
            with self.subTest(pr=pr["reviewDecision"], reviews=len(pr["latestReviews"]["nodes"])):
                self.assert_skipped(scenario(pr=pr), "changes requested")

    def test_an_approving_or_commenting_review_does_not_stop_it(self):
        pr = pull_request(reviewDecision="APPROVED", latestReviews={"nodes": [
            {"state": "APPROVED", "author": {"login": "github-actions"}},
            {"state": "COMMENTED", "author": {"login": "someone"}}]})
        code, output, calls = run_script(scenario(pr=pr))
        self.assertEqual(code, 0, output)
        self.assertEqual(changes(calls), ["enqueue"])

    def test_an_armed_auto_merge_request_is_cleared_before_the_enqueue(self):
        code, output, calls = run_script(scenario(pr=pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})))
        self.assertEqual(code, 0, output)
        self.assertEqual(changes(calls), ["disable", "enqueue"])
        self.assertIn(": enqueue - ", output)

    def test_an_armed_request_that_cannot_be_cleared_is_an_error_and_nothing_is_enqueued(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed, stays_armed=True))
        self.assertEqual(code, 1, output)
        self.assertIn("could not be cleared", output)
        self.assertNotIn("enqueue", kinds(calls))
        code, output, calls = run_script(scenario(pr=armed, disable_fail=True))
        self.assertEqual(code, 1, output)
        self.assertNotIn("enqueue", kinds(calls))

    def test_a_dry_run_clears_nothing_and_says_it_would(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn("would clear an armed auto-merge request", output)
        self.assertEqual(changes(calls), [])

    def test_a_branch_that_moved_while_the_request_was_cleared_is_not_enqueued(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed, moved_after_disable=True))
        self.assertEqual(code, 0, output)
        self.assertIn("the branch moved", output)
        self.assertNotIn("enqueue", kinds(calls))

    # Each string is a wording GitHub was seen to use; the comment names where.
    STATE_REFUSALS = (
        # github/gh-stack#323 (event log of a refused merge)
        "gh: Pull Request is not mergeable",
        # RapierCraftStudios/ForgeDock#4158 (raw GraphQL error, mutation name appended)
        "gh: GraphQL: Pull request is not mergeable: the base branch policy prohibits the merge (mergePullRequest)",
        # cli/cli#9145 (what gh pr merge prints, also with Require conversation resolution on)
        "gh: X Pull request #84 is not mergeable: the base branch policy prohibits the merge.",
        # github/gh-stack#323
        "gh: At least 1 approving review is required by reviewers with write access.",
        "gh: At least 2 approving reviews are required by reviewers with write access.",
        # github/gh-stack#323 and cli/cli#8971 (debug log of gh pr merge --admin)
        "gh: Waiting on code owner review from org/team.",
        "gh: Changes must be made through the merge queue Waiting on code owner review from xxxx/yyyy.",
        # github/gh-stack#323
        "gh: Waiting on required approvals from org/team.",
        "gh: Waiting on 1 reapproval from someone other than the last pusher.",
        "gh: Review from someone is stale because it was submitted before the merge base changed.",
        # RapierCraftStudios/ForgeDock#4158 (a ruleset block; the check name is made up)
        'gh: Repository rule violations found Required status check "build" is expected.',
        # RapierCraftStudios/ForgeDock#4158 (the second half alone; the check name is made up)
        'gh: Required status check "build" is expected.',
        # github/gh-stack#323 (the line alone, as gh stack merge prints it)
        "gh: merge failed: Repository rule violations found",
        # The same sentence as cli/cli#9145 without its first half, so only the policy words match.
        "gh: the base branch policy prohibits the merge (mergePullRequest)",
        # No raw GitHub string for an enqueue of a queued pull request was found (searched
        # 2026-12-18); these are the wordings the review of this change named, with and
        # without a character after the last word.
        "gh: Pull request is already queued.",
        "gh: Pull request is already queued",
        "gh: Pull request is already in the merge queue",
        # Kept from the first version of this test, source not recorded.
        "gh: Merge conflict between base and head",
        "gh: Changes requested",
    )

    def test_a_refusal_about_the_pull_requests_own_state_is_a_decision(self):
        for message in self.STATE_REFUSALS:
            with self.subTest(message=message):
                code, output, calls = run_script(scenario(enqueue_fail=message))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - GitHub refused the enqueue", output)

    def test_everything_else_that_makes_the_enqueue_fail_is_an_error(self):
        # A missing permission, a rate limit, a bad credential, a server or transport fault and
        # a message nobody classified are not decisions about the pull request.
        for message in ("HTTP 502", "gh: Resource not accessible by integration",
                        "gh: Resource not accessible by integration (HTTP 403)", "gh: Bad credentials (HTTP 401)",
                        "gh: You have exceeded a secondary rate limit (HTTP 403)", "gh: API rate limit exceeded (HTTP 429)",
                        "error connecting to api.github.com", "gh: Something went wrong while executing your query",
                        "gh: boom", "gh: Pull request is not mergeable (HTTP 403)",
                        "gh: Pull request is not mergeable (HTTP 429)",
                        "gh: Pull request is not mergeable: API rate limit exceeded",
                        "gh: Pull request is not mergeable: abuse detection triggered",
                        "gh: Resource not accessible by integration: pull request is not mergeable",
                        # A word that merely contains a pattern word is no state refusal.
                        "gh: Your queued request is unalready queuedness", "gh: unalready queued.",
                        "gh: nothing is not mergeables here"):
            with self.subTest(message=message):
                code, output, calls = run_script(scenario(enqueue_fail=message))
                self.assertEqual(code, 1, output)
                self.assertIn(f"::warning::{ORG}/example#1: error - enqueue failed", output)

    def test_a_refusal_for_the_missing_workflows_permission_is_an_error_that_says_so(self):
        # auto-merge-deps.yml quotes it (comment above its gh pr merge --auto): a pull request that
        # changes .github/workflows is refused for a token without the workflows permission.
        message = "gh: refusing to allow a GitHub App to create or update workflow ... without `workflows` permission"
        code, output, calls = run_script(scenario(enqueue_fail=message))
        self.assertEqual(code, 1, output)
        self.assertIn("error - enqueue failed: the App token lacks the workflows permission", output)
        self.assertEqual(changes(calls), ["enqueue"])

    def test_a_pull_request_that_merged_at_once_is_a_success(self):
        # A queue with nothing ahead can merge it before the read-back (state MERGED, not queued).
        code, output, calls = run_script(scenario(merged_after_enqueue=True))
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: enqueue - ", output)
        self.assertIn("merged at once", output)

    def test_a_pull_request_the_queue_removed_since_its_head_was_committed_is_left_alone(self):
        # Measured on the open Renovate pull requests of the organisation on 2026-12-18: the event's
        # beforeCommit is never the pull request's head, so the dates decide. lufox-digital/.github#659:
        # head committed 2026-12-11T19:42:10Z, removed 2026-12-11T23:24:56Z (checks_timed_out).
        # The reason there was checks_timed_out, which is retried (below); failed_checks, merge_conflict
        # and manual hold for good, so the dates are tested with a reason that holds.
        removal = {"createdAt": "2026-12-11T23:24:56Z", "reason": "failed_checks"}
        head = {"nodes": [{"commit": {"committedDate": "2026-12-11T19:42:10Z"}}]}
        for name, items, commits in (
                ("removed after the head", {"filteredCount": 1, "nodes": [removal]}, head),
                ("removed in the second the head was committed",
                 {"filteredCount": 1, "nodes": [{**removal, "createdAt": "2026-12-11T19:42:10Z"}]}, head),
                ("one removal before and one after the head",
                 {"filteredCount": 2, "nodes": [{**removal, "createdAt": "2026-12-01T00:00:00Z"}, removal]}, head),
                ("more removals than the read returns, the latest after the head",
                 {"filteredCount": 25, "nodes": [removal]}, head),
                ("removed, head date unknown", {"filteredCount": 1, "nodes": [removal]}, {"nodes": []}),
                ("removed, event without a date", {"filteredCount": 1, "nodes": [{"reason": "x"}]}, head)):
            with self.subTest(name):
                scn = scenario(pr=pull_request(timelineItems=items, commits=commits))
                code, output, calls = run_script(scn)
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: skip - the merge queue removed it", output)
                self.assertEqual(changes(calls), [], output)

    def test_a_pull_request_with_a_newer_head_than_its_removal_is_enqueued_again(self):
        # lufox-digital/glpi-docker-compose-stack#61: removed 2026-11-28T04:20:10Z (checks_timed_out),
        # head committed 2026-12-08T15:21:22Z, so a rebase gave it a head the queue has not seen.
        items = {"filteredCount": 1, "nodes": [{"createdAt": "2026-11-28T04:20:10Z", "reason": "checks_timed_out"}]}
        commits = {"nodes": [{"commit": {"committedDate": "2026-12-08T15:21:22Z"}}]}
        code, output, calls = run_script(scenario(pr=pull_request(timelineItems=items, commits=commits)))
        self.assertEqual(code, 0, output)
        self.assertEqual(changes(calls), ["enqueue"], output)

    def removed(self, reason, created, head_committed=HEAD_COMMITTED):
        items = {"filteredCount": 1, "nodes": [{"createdAt": created, "reason": reason}]}
        commits = {"nodes": [{"commit": {"committedDate": head_committed}}]}
        return run_script(scenario(pr=pull_request(timelineItems=items, commits=commits)))

    def test_a_removal_for_a_reason_that_needs_a_new_head_or_a_person_holds_for_good(self):
        # Reasons of the removal events of the Renovate pull requests of the organisation, measured
        # 2026-12-18 (1000 results, open and merged): merged 754, checks_timed_out 159, failed_checks 27,
        # manual 3, merge_conflict 3. Open ones carried checks_timed_out (5) and merge_conflict (1).
        for reason in ("failed_checks", "merge_conflict", "manual"):
            with self.subTest(reason):
                code, output, calls = self.removed(reason, ago(24 * 30), head_committed=ago(24 * 90))
                self.assertEqual(code, 0, output)
                self.assertIn(f"skip - the merge queue removed it ({reason}) after the current head", output)
                self.assertIn("waits for a new head", output)
                self.assertEqual(changes(calls), [], output)

    def test_a_removal_for_any_other_reason_is_retried_once_per_24_hours(self):
        for reason in ("checks_timed_out", "merged", "a_reason_nobody_recorded", None):
            with self.subTest(f"{reason} an hour ago"):
                code, output, calls = self.removed(reason, ago(1))
                self.assertEqual(code, 0, output)
                self.assertIn(f"skip - the merge queue removed it on ", output)
                self.assertIn(f"({reason or 'no reason'}); it is tried again at most once per 24 hours", output)
                self.assertEqual(changes(calls), [], output)
            with self.subTest(f"{reason} 25 hours ago"):
                code, output, calls = self.removed(reason, ago(25))
                self.assertEqual(code, 0, output)
                self.assertEqual(changes(calls), ["enqueue"], output)

    def test_the_retry_window_runs_from_the_latest_removal_and_a_holding_reason_beats_a_timeout(self):
        newest = {"createdAt": ago(1), "reason": "checks_timed_out"}
        older = {"createdAt": ago(40), "reason": "checks_timed_out"}
        held = {"createdAt": ago(30), "reason": "failed_checks"}
        for name, nodes, outcome in (("an old and a fresh timeout", [older, newest], []),
                                     ("a timeout and an older failed check", [held, newest], []),
                                     ("two old timeouts", [{**older, "createdAt": ago(90)}, older], ["enqueue"])):
            with self.subTest(name):
                items = {"filteredCount": len(nodes), "nodes": nodes}
                code, output, calls = run_script(scenario(pr=pull_request(timelineItems=items)))
                self.assertEqual(code, 0, output)
                self.assertEqual(changes(calls), outcome, output)

    def test_a_removal_before_the_current_head_was_committed_does_not_count(self):
        for reason in ("failed_checks", "merge_conflict", "manual", "checks_timed_out"):
            with self.subTest(reason):
                code, output, calls = self.removed(reason, ago(24 * 30), head_committed=ago(24))
                self.assertEqual(changes(calls), ["enqueue"], output)

    def test_a_head_without_any_check_is_a_skip_and_not_a_crash(self):
        # GitHub answers statusCheckRollup: null for a head no check has reported on.
        for name, mutate in (("rollup null", lambda c: c.update(statusCheckRollup=None)),
                             ("no contexts", lambda c: c.update(statusCheckRollup={"contexts": None}))):
            with self.subTest(name):
                pages = copy.deepcopy(GREEN)
                for page in pages:
                    mutate(page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"])
                code, output, calls = run_script(scenario(checks=pages))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - no checks reported yet", output)
                self.assertEqual(changes(calls), [], output)
        for nodes in ([], None):
            with self.subTest(commits=nodes):
                pages = copy.deepcopy(GREEN)
                for page in pages:
                    page["data"]["repository"]["pullRequest"]["commits"]["nodes"] = nodes
                code, output, calls = run_script(scenario(checks=pages))
                self.assertEqual(code, 0, output)
                self.assertEqual(changes(calls), [], output)

    def test_an_unexpected_failure_on_one_pull_request_is_its_error_and_the_next_one_is_decided(self):
        scn = scenario(search=search_pages(candidate(1), candidate(2)),
                       pr_by_number={"1": pull_request(labels=None)})
        code, output, calls = run_script(scn, "--dry-run")
        self.assertEqual(code, 1, output)
        self.assertIn(f"::warning::{ORG}/example#1: error - unexpected TypeError", output)
        self.assertIn(f"{ORG}/example#2: would enqueue - ", output)
        self.assertIn("Summary: 1 error, 1 would enqueue", output)

    def test_a_pull_request_that_is_gone_after_the_request_was_cleared_is_an_error(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed, gone_after_disable=True))
        self.assertEqual(code, 1, output)
        self.assertIn("error - the pull request could not be read again", output)
        self.assertNotIn("enqueue", kinds(calls))

    def test_a_pull_request_that_cannot_be_read_back_after_the_enqueue_is_an_error(self):
        code, output, calls = run_script(scenario(gone_after_enqueue=True))
        self.assertEqual(code, 1, output)
        self.assertIn("error - the enqueue call succeeded but the pull request could not be read back", output)

    def test_a_head_that_moved_during_a_refused_enqueue_is_a_skip_whatever_the_message_says(self):
        # The wording of the stale expectedHeadOid refusal is not recorded anywhere, so none is assumed.
        for message in ("gh: a wording nobody has seen", "HTTP 502", "gh: Pull request is not mergeable",
                        "gh: Resource not accessible by integration"):
            with self.subTest(message):
                code, output, calls = run_script(scenario(enqueue_fail=message, moved_on_enqueue=True))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - head moved from 0123456 to eeeeeee while it was enqueued", output)
        # Control: the same refusals with the head where it was keep their classification.
        code, output, calls = run_script(scenario(enqueue_fail="gh: a wording nobody has seen"))
        self.assertEqual(code, 1, output)
        self.assertIn("error - enqueue failed", output)

    def test_a_refused_enqueue_that_cannot_be_checked_for_a_moved_head_keeps_its_classification(self):
        for message, code_expected, text in (("gh: a wording nobody has seen", 1, "error - enqueue failed"),
                                             ("gh: Pull request is not mergeable", 0, "skip - GitHub refused the enqueue")):
            with self.subTest(message):
                code, output, calls = run_script(scenario(enqueue_fail=message, read_fail_after_enqueue=True))
                self.assertEqual(code, code_expected, output)
                self.assertIn(text, output)


        code, output, _ = run_script(scenario(not_queued_after_enqueue=True))
        self.assertEqual(code, 1, output)
        self.assertIn("not in the queue", output)


class ListingTest(unittest.TestCase):
    def test_every_page_of_the_search_is_decided(self):
        nodes = [candidate(number=n) for n in range(1, 121)]
        code, output, calls = run_script(scenario(search=search_pages(*nodes)), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count(": would enqueue - "), 120)

    def test_a_search_that_returned_fewer_pull_requests_than_it_counted_stops_the_run(self):
        pages = search_pages(candidate(1), candidate(2))
        pages[0]["data"]["search"]["issueCount"] = 3
        code, output, calls = run_script(scenario(search=pages))
        self.assertEqual(code, 1, output)
        self.assertIn("::error::Could not list", output)
        self.assertEqual([k for k in kinds(calls) if k != "search"], [])

    def test_a_count_that_moved_between_pages_is_accepted_inside_the_first_and_the_last_count(self):
        # Renovate opened or closed a pull request while the pages were read.
        nodes = [candidate(number=n) for n in range(1, 121)]
        for first, last in ((121, 119), (119, 121), (120, 122)):
            with self.subTest(first=first, last=last):
                pages = search_pages(*nodes)
                pages[0]["data"]["search"]["issueCount"] = first
                pages[-1]["data"]["search"]["issueCount"] = last
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 0, output)
                self.assertEqual(output.count(": would enqueue - "), 120)

    def test_a_set_outside_the_first_and_the_last_count_stops_the_run(self):
        nodes = [candidate(number=n) for n in range(1, 121)]
        for first, last in ((125, 130), (110, 115), (121, 125)):
            with self.subTest(first=first, last=last):
                pages = search_pages(*nodes)
                pages[0]["data"]["search"]["issueCount"] = first
                pages[-1]["data"]["search"]["issueCount"] = last
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 1, output)
                self.assertIn("::error::Could not list", output)

    def test_a_pull_request_a_page_repeats_is_decided_once(self):
        # A pull request closed ahead of the second page shifts the results, so one shows twice.
        one, two, three = candidate(1), candidate(2), candidate(3)
        pages = search_pages(one, two, three, per_page=2)
        pages[1]["data"]["search"]["nodes"].insert(0, two)
        for page in pages:
            page["data"]["search"]["issueCount"] = 3
        code, output, calls = run_script(scenario(search=pages), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count(": would enqueue - "), 3)

    def test_a_search_that_reached_the_cap_of_1000_results_stops_the_run(self):
        for counted, returned in ((1000, 1000), (1500, 1000)):
            with self.subTest(counted=counted):
                pages = search_pages(*[candidate(number=n) for n in range(1, returned + 1)])
                for page in pages:
                    page["data"]["search"]["issueCount"] = counted
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 1, output)
                self.assertIn("reads at most 1000", output)
                self.assertEqual([k for k in kinds(calls) if k != "search"], [])

    def test_an_unreadable_search_stops_the_run_before_anything_is_changed(self):
        code, output, calls = run_script(scenario(search_fail=True))
        self.assertEqual(code, 1, output)
        self.assertIn("::error::Could not list", output)
        self.assertEqual(kinds(calls), ["search"] * 3)

    def test_a_pull_request_the_search_shows_without_a_queue_is_not_read_again(self):
        code, output, calls = run_script(scenario(search=search_pages(candidate(1, queue=False))))
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: skip - base branch main has no merge queue", output)
        self.assertEqual(kinds(calls), ["search"])

    def test_nothing_to_do_is_a_clean_run(self):
        code, output, _ = run_script(scenario(search=search_pages()))
        self.assertEqual(code, 0, output)
        self.assertIn("Summary: nothing to do", output)

    def test_one_unreadable_pull_request_is_reported_and_the_others_are_still_decided(self):
        scn = scenario(search=search_pages(candidate(1), candidate(2)), read_fail_first=3)
        code, output, calls = run_script(scn, "--dry-run")
        self.assertEqual(code, 1, output)
        self.assertIn(f"::warning::{ORG}/example#1: error - unreadable", output)
        self.assertIn(f"{ORG}/example#2: would enqueue - ", output)
        self.assertEqual(kinds(calls).count("read"), 4)

    def test_unreadable_checks_are_an_error_and_not_an_empty_list(self):
        code, output, calls = run_script(scenario(checks_fail=True))
        self.assertEqual(code, 1, output)
        self.assertIn("error - unreadable", output)
        self.assertEqual(changes(calls), [])

    def test_a_run_that_is_out_of_time_says_so_and_fails(self):
        scn = scenario(search=search_pages(candidate(1), candidate(2)))
        code, output, calls = run_script(scn, "--max-minutes", "0")
        self.assertEqual(code, 1, output)
        self.assertIn("ran out of time", output)
        self.assertIn("2 pull request(s) wait", output)
        self.assertEqual(kinds(calls), ["search"])

    def test_a_missing_organisation_is_an_error(self):
        code, output, calls = run_script(scenario(), env={"CENTRAL_QUEUE_ORG": ""})
        self.assertEqual(code, 1, output)
        self.assertEqual(calls, [])

    def test_the_check_programs_are_the_ones_of_auto_merge_deps(self):
        # No copy: they are read from the workflow, so a change there reaches the job.
        import importlib.util
        spec = importlib.util.spec_from_file_location("central_queue", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        programs = module.Programs()
        self.assertIn("pending: [.[]", programs.checks_select)
        self.assertIn("statusCheckRollup", programs.checks_query)
        self.assertIn("deps-no-automerge", programs.hold_select)


def workflow(expression):
    return subprocess.run(["yq", expression, str(WORKFLOW)], check=True, capture_output=True, text=True).stdout.rstrip("\n")


class WorkflowTest(unittest.TestCase):
    def test_it_runs_every_thirty_minutes_and_on_demand(self):
        crons = json.loads(workflow(".on.schedule | map(.cron) | to_json"))
        self.assertEqual(crons, ["7,37 * * * *"])
        self.assertEqual(json.loads(workflow(".on | keys | to_json")), ["schedule", "workflow_dispatch"])

    def test_a_manual_run_is_a_dry_run_unless_it_says_otherwise(self):
        self.assertEqual(workflow('.on.workflow_dispatch.inputs."dry-run".default'), "true")
        self.assertEqual(workflow('.on.workflow_dispatch.inputs."dry-run".type'), "boolean")
        # A scheduled run has no inputs, so the expression falls through to false.
        self.assertEqual(workflow(".jobs.enqueue.env.DRY_RUN"), "${{ inputs.dry-run && 'true' || 'false' }}")

    def run_step(self, dry_run):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "bin").mkdir()
            python = tmp / "bin" / "python3"
            python.write_text('#!/bin/sh\necho "python3 $*"\n')
            python.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "DRY_RUN": dry_run}
            program = workflow('.jobs.enqueue.steps[] | select(.name == "Decide and enqueue") | .run')
            result = subprocess.run(["bash", "-c", program], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

    def test_the_dry_run_flag_reaches_the_script_and_only_then(self):
        self.assertEqual(self.run_step("true"), "python3 scripts/central_queue.py --dry-run")
        self.assertEqual(self.run_step("false"), "python3 scripts/central_queue.py")

    def test_a_missing_read_permission_makes_a_run_warn_once_and_exit_green(self):
        steps = {s["name"]: s for s in json.loads(workflow(".jobs.enqueue.steps | to_json"))}
        mint = steps["Mint organisation token"]
        self.assertIs(mint["continue-on-error"], True)
        probe = steps["Check that the App can mint at all"]
        self.assertEqual(probe["if"], "steps.app-token.outcome != 'success'")
        self.assertIs(probe["continue-on-error"], True)
        # Only the two permissions the installation has: if this mint works, the refusal above was
        # about the read permissions and not about the key, the installation or GitHub.
        self.assertEqual(sorted(probe["with"]), ["client-id", "owner", "permission-contents",
                                                  "permission-pull-requests", "permission-workflows", "private-key"])
        self.assertEqual(probe["with"]["permission-workflows"], "write")
        report = steps["Report the missing App permissions"]
        self.assertEqual(report["if"], "steps.app-token.outcome != 'success' && steps.probe.outcome == 'success'")
        self.assertTrue(report["run"].startswith("echo \"::warning::"))
        for name in ("checks: read", "statuses: read"):
            self.assertIn(name, report["run"])
        self.assertNotIn("exit 1", report["run"])
        fail = steps["Fail when the App cannot mint at all"]
        self.assertEqual(fail["if"], "steps.app-token.outcome != 'success' && steps.probe.outcome != 'success'")
        self.assertIn("exit 1", fail["run"])
        self.assertEqual(steps["Decide and enqueue"]["if"], "steps.app-token.outcome == 'success'")

    def test_the_report_and_the_failure_steps_do_what_they_say(self):
        for name, code in (("Report the missing App permissions", 0), ("Fail when the App cannot mint at all", 1)):
            result = subprocess.run(["bash", "-c", workflow('.jobs.enqueue.steps[] | select(.name == "%s") | .run' % name)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            self.assertRegex(result.stdout, r"^::(warning|error)::")

    def test_two_runs_never_overlap(self):
        self.assertEqual(workflow(".jobs.enqueue.concurrency.group"), "central-merge-queue")
        self.assertEqual(workflow(".jobs.enqueue.concurrency.cancel-in-progress"), "false")

    def test_the_run_time_is_bounded_and_the_script_stops_before_the_job_does(self):
        timeout = int(workflow(".jobs.enqueue.timeout-minutes"))
        budget = float(workflow('.jobs.enqueue.steps[] | select(.name == "Decide and enqueue") | .env.CENTRAL_QUEUE_MAX_MINUTES'))
        self.assertLessEqual(timeout, 20)
        # The script starts no new pull request after its budget; the one running
        # may take up to a few calls of 90 seconds each, plus the setup steps.
        self.assertLess(budget + 4, timeout)

    def test_the_token_is_the_apps_with_exactly_the_five_permissions_and_no_repository_list(self):
        step = '.jobs.enqueue.steps[] | select(.id == "app-token")'
        self.assertEqual(sorted(json.loads(workflow(step + " | .with | keys | to_json"))),
                         ["client-id", "owner", "permission-checks", "permission-contents",
                          "permission-pull-requests", "permission-statuses", "permission-workflows", "private-key"])
        # A pull request that changes .github/workflows is refused for a token without this one; the
        # installation grants it and template-sync.yml requests it.
        self.assertEqual(workflow(step + ' | .with."permission-workflows"'), "write")
        self.assertEqual(workflow(step + ' | .with."permission-contents"'), "write")
        self.assertEqual(workflow(step + ' | .with."permission-pull-requests"'), "write")
        self.assertEqual(workflow(step + ' | .with."permission-checks"'), "read")
        self.assertEqual(workflow(step + ' | .with."permission-statuses"'), "read")
        self.assertEqual(workflow(step + " | .with.owner"), "${{ github.repository_owner }}")
        self.assertEqual(workflow(step + ' | .with."client-id"'), "${{ secrets.PROJECT_APP_ID }}")
        self.assertEqual(workflow(step + ' | .with."private-key"'), "${{ secrets.PROJECT_APP_PRIVATE_KEY }}")

    def test_the_script_runs_with_the_app_token_and_never_falls_back_to_github_token(self):
        env = json.loads(workflow('.jobs.enqueue.steps[] | select(.name == "Decide and enqueue") | .env | to_json'))
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(env["CENTRAL_QUEUE_ORG"], "${{ github.repository_owner }}")

    def test_the_job_has_no_permission_beyond_reading_its_own_checkout(self):
        self.assertEqual(json.loads(workflow(".permissions | to_json")), {})
        self.assertEqual(json.loads(workflow(".jobs.enqueue.permissions | to_json")), {"contents": "read"})

    def test_a_fork_does_not_run_it(self):
        self.assertEqual(workflow(".jobs.enqueue.if"), "github.repository == 'lufox-digital/.github'")


if __name__ == "__main__":
    unittest.main()
