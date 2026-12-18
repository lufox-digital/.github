"""Run the check gate of auto-merge-deps.yml against recorded check lists.

The step's own `run:` script and its CHECKS_SELECT program are read from the
workflow with yq and executed with `gh`, `date` and `sleep` replaced by stubs,
so the tests exercise the shipped text rather than a copy of it.

The fixtures under fixtures/auto-merge-deps/ are CHECKS_QUERY responses
recorded on 2026-10-31 from open pull requests:

- t3x-nr-vault-478: the pull request from #561, after its cancelled duplicate
  runs had been re-run by hand. CI ran twice (41155455079 and 41155455739).
- ldap-manager-717: one run whose "Companion browser checks" job was
  cancelled, with no run replacing it.
- t3x-contexts-221: two failing CI checks.
- t3x-nr-llm-1197: all checks green, commit status renovate/stability-days
  pending.

The state #561 describes no longer exists on GitHub, because the re-run
replaced it. The tests rebuild it from the t3x-nr-vault-478 recording.
"""

import copy
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/auto-merge-deps.yml"
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures/auto-merge-deps"
STEP = '.jobs.auto-merge.steps[] | select(.name == "Enable auto-merge")'

OLD_CI_RUN = 41155455079
NEW_CI_RUN = 41155455739
# Check names #561 lists for the cancelled run: jobs cancelled before their
# matrix was expanded. No later run produces a check with these names.
ORPHANS = [
    "ci / Tests (PHP ${{ matrix.php }}, TYPO3 ${{ matrix.typo3 }})",
    "codeql / Analyze (${{ matrix.language }})",
    "ci / inputs.lowest-deps && 'Lowest dependencies' || "
    "(inputs.pin-packages != '' && 'Pinned dependencies' || 'Lowest or pinned dependencies')",
]

GH_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
d="$STUB_DIR"
case "$*" in
  "api graphql "*headRefOid*)
    # The wake-up run's read of the pull request: state, queue entry, live
    # head commit and the approvals with the commit each was given for.
    n=$(cat "$d/wakeup.count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$d/wakeup.count"
    [ ! -e "$d/wakeup.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    if [ -e "$d/wakeup.failn" ] && [ "$n" -le "$(cat "$d/wakeup.failn")" ]; then echo "HTTP 502" >&2; exit 1; fi
    case " $* " in *" -F number=1 "*) ;; *) echo "wake-up read without the PR number" >&2; exit 2 ;; esac
    total=$(ls "$d"/wakeup-*.json | wc -l); m=$n; [ "$m" -le "$total" ] || m=$total
    cat "$d/wakeup-$m.json" ;;
  "api graphql "*isInMergeQueue*)
    # The read-back: apply the shipped --jq program to the recorded pull
    # request, in the shape GraphQL returns it.
    case " $* " in *" -F number=1 "*) ;; *) echo "read-back without the PR number" >&2; exit 2 ;; esac
    prog=""; prev=""
    for a in "$@"; do [ "$prev" = "--jq" ] && prog="$a"; prev="$a"; done
    [ -n "$prog" ] || { echo "read-back without --jq" >&2; exit 2; }
    [ -e "$d/readback.fail" ] && { echo "read-back refused" >&2; exit 1; }
    jq -r "$prog" <(jq '{data: {repository: {pullRequest: .}}}' "$d/readback.json") ;;
  "api graphql "*)
    # The flags the shipped call cannot do without: without --paginate only
    # the first 100 contexts are read, without --slurp the pages are not one
    # JSON array, and without the number nothing names the pull request.
    [ ! -e "$d/graphql.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    case " $* " in *" --paginate "*) ;; *) echo "graphql call without --paginate" >&2; exit 2 ;; esac
    case " $* " in *" --slurp "*) ;; *) echo "graphql call without --slurp" >&2; exit 2 ;; esac
    case " $* " in *" -F number=1 "*) ;; *) echo "graphql call without the PR number" >&2; exit 2 ;; esac
    n=$(cat "$d/graphql.count" 2>/dev/null || echo 0)
    n=$((n + 1)); echo "$n" > "$d/graphql.count"
    total=$(ls "$d"/poll-*.json | wc -l)
    [ "$n" -le "$total" ] || n=$total
    cat "$d/poll-$n.json" ;;
  "api repos/"*"/rules/branches/"*)
    n=$(cat "$d/rules.count" 2>/dev/null || echo 0); echo $((n + 1)) > "$d/rules.count"
    [ ! -e "$d/rules.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    cat "$d/rules.json" 2>/dev/null || echo '[]' ;;
  "api repos/"*) echo '{"allow_squash_merge":false,"allow_merge_commit":true,"allow_auto_merge":false}' ;;
  "pr view "*isInMergeQueue*)
    # The real gh refuses this field: `Unknown JSON field: "isInMergeQueue"`.
    echo 'Unknown JSON field: "isInMergeQueue"' >&2; exit 1 ;;
  "pr view "*)
    # An armed auto-merge request stays until it is disabled.
    if [ -e "$d/armed" ] && [ ! -e "$d/disabled" ]; then echo true; else echo false; fi ;;
  "pr merge --disable-auto "*)
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges"
    [ ! -e "$d/disable.fail" ] || exit 1
    touch "$d/disabled" ;;
  "pr merge "*) echo "$* after poll $(cat "$d/graphql.count")" >> "$d/merges" ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""

# Each call advances the clock by one second; a one-minute deadline therefore
# allows about thirty polls, which no scenario below needs.
DATE_STUB = r"""#!/usr/bin/env bash
n=$(cat "$STUB_DIR/clock" 2>/dev/null || echo 0)
echo $((n + 1)) > "$STUB_DIR/clock"
echo "$n"
"""


def yq(expression):
    return subprocess.run(["yq", expression, str(WORKFLOW)], check=True,
                          capture_output=True, text=True).stdout


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def nodes(pages):
    for page in pages:
        yield from page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"]


def run_of(node):
    suite = node.get("checkSuite") or {}
    return ((suite.get("workflowRun") or {}).get("databaseId"))


def rewrite(pages, keep, change):
    """Copy recorded pages, dropping nodes `keep` rejects and editing the rest."""
    pages = copy.deepcopy(pages)
    for page in pages:
        contexts = page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]
        contexts["nodes"] = [change(node) or node for node in contexts["nodes"] if keep(node)]
    return pages


def cancel_old_run(node):
    if run_of(node) == OLD_CI_RUN:
        node["status"], node["conclusion"] = "COMPLETED", "CANCELLED"


def with_orphans(pages):
    template = next(node for node in nodes(pages) if run_of(node) == OLD_CI_RUN)
    for offset, name in enumerate(ORPHANS, start=1):
        orphan = copy.deepcopy(template)
        orphan.update(databaseId=template["databaseId"] - offset, name=name,
                      status="COMPLETED", conclusion="CANCELLED")
        pages[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"].append(orphan)
    return pages


def issue_561_states():
    """The three states of t3x-nr-vault#478 the gate polled through."""
    recorded = load("t3x-nr-vault-478")
    first = with_orphans(rewrite(recorded, lambda n: run_of(n) != NEW_CI_RUN, cancel_old_run))

    def queue_new(node):
        cancel_old_run(node)
        if run_of(node) == NEW_CI_RUN:
            node["status"], node["conclusion"] = "IN_PROGRESS", None

    running = with_orphans(rewrite(recorded, lambda n: True, queue_new))
    settled = with_orphans(rewrite(recorded, lambda n: True, cancel_old_run))
    return first, running, settled


def select(pages):
    program = yq(STEP + " | .env.CHECKS_SELECT")
    return json.loads(subprocess.run(["jq", "-c", program], input=json.dumps(pages),
                                     check=True, capture_output=True, text=True).stdout)


HEAD = "0123456789abcdef0123456789abcdef01234567"


MARKER = yq(".jobs.auto-merge.env.APPROVAL_MARKER").strip()
LAST = {}


def wakeup_read(state="OPEN", queued=False, head=HEAD, approvals=(("github-actions", HEAD),), labels=()):
    """The wake-up run's read of the pull request, as GraphQL returns it.

    An approval is (login, commit) or (login, commit, body); the body defaults
    to the one this workflow writes.
    """
    return {"data": {"repository": {"pullRequest": {
        "state": state, "isInMergeQueue": queued, "headRefOid": head,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "reviews": {"nodes": [{"author": {"login": a[0]}, "commit": {"oid": a[1]},
                               "body": a[2] if len(a) > 2 else "Approved. " + MARKER}
                              for a in approvals]}}}}}


def gate(polls, rules=None, readback=None, fail=(), event="pull_request_target", wakeup=None, armed=False,
         fail_first=None):
    """Run the step script; return (exit code, output, merge calls, polls made).

    `rules` is the base branch's rule list, `readback` the pull request as
    the GraphQL read-back returns it after the merge call (default: merged).
    "fail" names stubbed calls that fail: "readback", "disable", "wakeup".
    'event' is the event name the step runs under; 'wakeup' the pull request as
    a run started by a completed check run reads it (default: open, not queued,
    at HEAD and approved for it); 'armed' leaves an auto-merge request on the
    pull request until it is disabled.
    """
    script = yq(STEP + " | .run")
    env_block = json.loads(yq(STEP + " | .env | to_json"))
    with tempfile.TemporaryDirectory() as stub_dir:
        stubs = pathlib.Path(stub_dir)
        for name, body in (("gh", GH_STUB), ("date", DATE_STUB), ("sleep", "#!/bin/sh\n")):
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        for index, pages in enumerate(polls, start=1):
            (stubs / f"poll-{index}.json").write_text(json.dumps(pages))
        if rules is not None:
            (stubs / "rules.json").write_text(json.dumps(rules))
        (stubs / "readback.json").write_text(json.dumps(readback or MERGED))
        reads = wakeup if isinstance(wakeup, list) else [wakeup or wakeup_read()]
        for index, read in enumerate(reads, start=1):
            (stubs / f"wakeup-{index}.json").write_text(json.dumps(read))
        for name, count in (fail_first or {}).items():
            (stubs / f"{name}.failn").write_text(str(count))
        if armed:
            (stubs / "armed").write_text("")
        for name in fail:
            (stubs / f"{name}.fail").write_text("")
        env = {
            "PATH": f"{stub_dir}:{os.environ['PATH']}",
            "STUB_DIR": stub_dir,
            "RUNNER_TEMP": stub_dir,
            "PR_URL": "https://github.com/lufox-digital/example/pull/1",
            "GH_TOKEN": "stub",
            "REPO": "netresearch/example",
            "BASE_REF": "main",
            "STRATEGY_OVERRIDE": "",
            "CHECKS_TIMEOUT_MINUTES": "1",
            "APPROVAL_MARKER": MARKER,
            "WAKEUP_INERT_WAIT_MINUTES": "1",
            "PR_NUMBER": "1",
            "EVENT_NAME": event,
            "HEAD_SHA": HEAD if event == "workflow_run" else "",
            "WAKEUP_QUERY": env_block["WAKEUP_QUERY"],
            "WAKEUP_SELECT": env_block["WAKEUP_SELECT"],
            "CHECKS_QUERY": env_block["CHECKS_QUERY"],
            "CHECKS_SELECT": env_block["CHECKS_SELECT"],
            "READBACK_QUERY": env_block["READBACK_QUERY"],
        }
        result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True,
                                timeout=60)
        merges = (stubs / "merges").read_text().splitlines() if (stubs / "merges").exists() else []
        count = int((stubs / "graphql.count").read_text()) if (stubs / "graphql.count").exists() else 0
        LAST["wakeup_calls"] = int((stubs / "wakeup.count").read_text()) if (stubs / "wakeup.count").exists() else 0
        LAST["rules_calls"] = int((stubs / "rules.count").read_text()) if (stubs / "rules.count").exists() else 0
        return result.returncode, result.stdout + result.stderr, merges, count


class SelectTest(unittest.TestCase):
    def test_settled_recording_passes(self):
        summary = select(load("t3x-nr-vault-478"))
        self.assertEqual((summary["failed"], summary["cancelled"], summary["pending"]), ([], [], []))
        self.assertGreater(summary["total"], 0)

    def test_superseded_run_and_its_orphans_are_dropped(self):
        first, running, settled = issue_561_states()
        summary = select(settled)
        self.assertEqual((summary["failed"], summary["cancelled"], summary["pending"]), ([], [], []))
        summary = select(running)
        self.assertEqual(summary["cancelled"], [])
        self.assertIn("ci / All CI checks", summary["pending"])

    def test_cancelled_run_without_replacement_is_kept(self):
        first, _, _ = issue_561_states()
        summary = select(first)
        self.assertEqual(summary["failed"], [])
        for orphan in ORPHANS:
            self.assertIn(orphan, summary["cancelled"])
        self.assertEqual(select(load("ldap-manager-717"))["cancelled"], ["Companion browser checks"])

    def test_failing_checks_are_reported(self):
        self.assertEqual(select(load("t3x-contexts-221"))["failed"], ["ci / All CI checks", "ci / Rector"])

    def test_pending_commit_status_is_kept(self):
        summary = select(load("t3x-nr-llm-1197"))
        self.assertEqual((summary["failed"], summary["cancelled"]), ([], []))
        self.assertEqual(summary["pending"], ["renovate/stability-days"])

    def test_own_check_is_excluded(self):
        names = [node["name"] for node in nodes(load("t3x-nr-vault-478")) if "name" in node]
        self.assertIn("auto-merge / Auto-merge dependency PRs", names)
        summary = select(rewrite(load("t3x-nr-vault-478"), lambda n: True,
                                 lambda n: n.update(status="IN_PROGRESS", conclusion=None)
                                 if n.get("name", "").endswith("Auto-merge dependency PRs") else None))
        self.assertEqual(summary["pending"], [])

    def test_run_for_another_event_does_not_supersede(self):
        recorded = load("t3x-nr-vault-478")
        cancelled = next(node for node in nodes(recorded) if node.get("name") == "ci / All CI checks"
                         and run_of(node) == NEW_CI_RUN)
        cancelled["conclusion"] = "CANCELLED"
        other_event = copy.deepcopy(cancelled)
        other_event.update(databaseId=cancelled["databaseId"] + 1000, name="ci / Other event",
                           conclusion="SUCCESS")
        other_event["checkSuite"]["workflowRun"].update(databaseId=NEW_CI_RUN + 1000,
                                                        event="pull_request_target")
        recorded[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"].append(other_event)
        self.assertEqual(select(recorded)["cancelled"], ["ci / All CI checks"])

    def test_failure_of_superseded_run_counts_without_a_successor(self):
        # The newer run does not run the failing job at all (a job `if:` that
        # depends on the event action, say), so nothing replaces the failure.
        recorded = load("t3x-nr-vault-478")

        def change(node):
            if run_of(node) == OLD_CI_RUN and node.get("name") == "ci / All CI checks":
                node["conclusion"] = "FAILURE"

        def keep(node):
            return not (run_of(node) == NEW_CI_RUN and node.get("name") == "ci / All CI checks")

        self.assertEqual(select(rewrite(recorded, keep, change))["failed"], ["ci / All CI checks"])

    def test_failure_of_superseded_run_is_replaced_by_a_successor(self):
        recorded = rewrite(load("t3x-nr-vault-478"), lambda n: True,
                           lambda n: n.update(conclusion="FAILURE") if run_of(n) == OLD_CI_RUN
                           and n.get("conclusion") == "SUCCESS" else None)
        self.assertEqual(select(recorded)["failed"], [])

    def test_commit_status_and_check_of_same_name_both_count(self):
        recorded = load("t3x-nr-llm-1197")
        contexts = recorded[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"]
        contexts.append({"__typename": "StatusContext", "context": "shared", "state": "FAILURE"})
        contexts.append({"__typename": "CheckRun", "databaseId": 1, "name": "shared", "status": "COMPLETED",
                         "conclusion": "SUCCESS", "checkSuite": {"workflowRun": None}})
        self.assertEqual(select(recorded)["failed"], ["shared"])

    def test_rerun_attempt_replaces_earlier_check_of_same_run(self):
        recorded = load("t3x-nr-vault-478")
        target = next(node for node in nodes(recorded) if node.get("name") == "ci / All CI checks"
                      and run_of(node) == NEW_CI_RUN)
        earlier = copy.deepcopy(target)
        earlier.update(databaseId=target["databaseId"] - 1, conclusion="FAILURE")
        recorded[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"].append(earlier)
        self.assertEqual(select(recorded)["failed"], [])


MERGED = {"state": "MERGED", "isInMergeQueue": False, "autoMergeRequest": None,
          "mergeStateStatus": "UNKNOWN"}
# netresearch/.github#585 on 2026-11-29: checks green, held by unresolved
# conversations, with the auto-merge request `gh pr merge` armed on 2026-11-20.
PR_585 = {"state": "OPEN", "isInMergeQueue": False, "mergeStateStatus": "BLOCKED",
          "autoMergeRequest": {"enabledAt": "2026-11-20T23:32:08Z", "mergeMethod": "MERGE",
                               "enabledBy": {"login": "github-actions"}}}


class GateTest(unittest.TestCase):
    def test_issue_561_merges_once_the_replacing_run_is_green(self):
        first, running, settled = issue_561_states()
        code, output, merges, polls = gate([first, running, settled])
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, ["pr merge --merge https://github.com/lufox-digital/example/pull/1 after poll 3"],
                         output)
        self.assertIn("Waiting for a run to replace", output)

    def test_unreplaced_cancellation_is_not_merged(self):
        code, output, merges, polls = gate([load("ldap-manager-717")])
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("did not all pass within 1 minutes", output)
        self.assertGreater(polls, 1)

    def test_failure_stops_on_the_first_poll(self):
        code, output, merges, polls = gate([load("t3x-contexts-221")])
        self.assertEqual((code, merges, polls), (0, [], 1), output)
        self.assertIn("2 check(s) failed", output)

    def test_pending_status_is_not_merged(self):
        code, output, merges, polls = gate([load("t3x-nr-llm-1197")])
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("Waiting for 1 check(s)", output)

    def test_own_check_alone_is_merged(self):
        own = rewrite(load("ldap-manager-717"), lambda n: n.get("name", "").endswith(
            "Auto-merge dependency PRs"), lambda n: n.update(status="IN_PROGRESS", conclusion=None))
        self.assertEqual(len(list(nodes(own))), 1)
        code, output, merges, polls = gate([own])
        self.assertEqual((code, len(merges), polls), (0, 1, 1), output)

    def test_empty_check_list_is_not_merged(self):
        empty = rewrite(load("ldap-manager-717"), lambda n: False, lambda n: None)
        code, output, merges, polls = gate([empty])
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("No checks reported yet", output)

    def test_merge_is_read_back(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")])
        self.assertEqual((code, len(merges)), (0, 1), output)
        self.assertIn("Merged.", output)
        self.assertNotIn("::warning::", output)

    def test_auto_merge_armed_on_a_merge_queue_is_cleared_and_reported(self):
        # netresearch/.github#585: checks green, PR held by unresolved
        # conversations, `gh pr merge` armed auto-merge on a queued branch.
        code, output, merges, polls = gate([load("t3x-nr-vault-478")],
                                           rules=[{"type": "merge_queue"}], readback=PR_585)
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, ["pr merge --merge https://github.com/lufox-digital/example/pull/1 after poll 1",
                                  "pr merge --disable-auto https://github.com/lufox-digital/example/pull/1 after poll 1"],
                         output)
        self.assertIn("::warning::GitHub armed auto-merge instead of enqueueing (mergeStateStatus BLOCKED)", output)
        self.assertIn("the request was cleared.", output)

    def test_a_failed_clearing_is_not_reported_as_cleared(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=[{"type": "merge_queue"}],
                                           readback=PR_585, fail=("disable",))
        self.assertEqual(code, 0, output)
        self.assertIn("clearing the request failed, so it may still be armed.", output)
        self.assertNotIn("the request was cleared", output)

    def test_a_failed_read_back_is_reported(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], fail=("readback",))
        self.assertEqual((code, len(merges)), (0, 1), output)
        self.assertIn("::notice::Could not read the pull request back", output)
        self.assertNotIn("Merged.", output)

    def test_auto_merge_armed_without_a_merge_queue_is_kept(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], readback=PR_585)
        self.assertEqual((code, len(merges)), (0, 1), output)
        self.assertIn("::notice::GitHub armed auto-merge instead of merging (mergeStateStatus BLOCKED)", output)

    def test_open_after_the_merge_call_is_reported(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")],
                                           readback=dict(PR_585, autoMergeRequest=None))
        self.assertEqual((code, len(merges)), (0, 1), output)
        self.assertIn("::warning::The merge call succeeded but the pull request is still open "
                      "(mergeStateStatus BLOCKED)", output)

    def test_queue_entry_is_read_back(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=[{"type": "merge_queue"}],
                                           readback=dict(PR_585, autoMergeRequest=None, isInMergeQueue=True))
        self.assertEqual((code, len(merges)), (0, 1), output)
        self.assertIn("Added to the merge queue.", output)
        self.assertNotIn("::warning::", output)


QUEUE = [{"type": "merge_queue"}]
IN_QUEUE = dict(PR_585, autoMergeRequest=None, isInMergeQueue=True)
URL = "https://github.com/lufox-digital/example/pull/1"


class WakeupTest(unittest.TestCase):
    """A run started by a completed check run (workflow_run) on a queue branch.

    #639: the run of the pull request event gives up after
    checks-timeout-minutes, long before a slow CI is done. The run the last
    completed check starts re-reads everything and enqueues.
    """

    def wake(self, polls, **kw):
        kw.setdefault("rules", QUEUE)
        kw.setdefault("readback", IN_QUEUE)
        return gate(polls, event="workflow_run", **kw)

    def assert_not_enqueued(self, result, notice):
        code, output, merges, polls = result
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn(notice, output)

    def test_green_checks_enqueue_the_commit_that_was_read(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")])
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [f"pr merge --merge --match-head-commit {HEAD} {URL} after poll 1"], output)
        self.assertIn("Added to the merge queue.", output)

    def test_no_auto_merge_request_is_ever_armed(self):
        for readback in (IN_QUEUE, PR_585, MERGED):
            with self.subTest(readback=readback):
                code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], readback=readback)
                self.assertEqual(code, 0, output)
                self.assertTrue(merges)
                self.assertFalse([m for m in merges if " --auto" in m and "--disable-auto" not in m], merges)

    def test_an_armed_request_is_cleared_before_the_enqueue(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], armed=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [f"pr merge --disable-auto {URL} after poll 1",
                                  f"pr merge --merge --match-head-commit {HEAD} {URL} after poll 1"], output)

    def test_a_request_that_cannot_be_cleared_stops_the_run(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], armed=True, fail=("disable",))
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [f"pr merge --disable-auto {URL} after poll 1"], output)
        self.assertIn("could not be cleared", output)

    def test_a_running_workflow_check_ends_the_run_without_waiting(self):
        # Its completion starts the job again.
        result = self.wake([issue_561_states()[1]])
        self.assert_not_enqueued(result, "check(s)... - not enqueued by this run")
        self.assertEqual(result[3], 1)

    def test_a_pending_status_is_waited_for_a_bounded_time_and_then_named(self):
        # renovate/stability-days is a commit status: no completed run follows it.
        code, output, merges, polls = self.wake([load("t3x-nr-llm-1197")], armed=True)
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("::warning::Still pending after 1 minutes", output)
        self.assertIn("renovate/stability-days - not enqueued", output)
        self.assertGreater(polls, 10)

    def test_a_pending_check_of_a_run_that_cannot_wake_the_job_is_waited_for(self):
        # CodeQL default setup runs as event "dynamic", others as push or
        # pull_request_target: their completion never starts this job.
        for event in ("dynamic", "push", "pull_request_target", "merge_group", "schedule"):
            with self.subTest(event=event):
                states = copy.deepcopy(issue_561_states()[1])
                pending = [n for n in nodes(states) if n.get("status") in ("QUEUED", "IN_PROGRESS")]
                self.assertTrue(pending)
                # Every run of the state, so the cancelled old run still pairs with its replacement.
                for node in nodes(states):
                    if (node.get("checkSuite") or {}).get("workflowRun"):
                        node["checkSuite"]["workflowRun"]["event"] = event
                code, output, merges, polls = self.wake([states])
                self.assertEqual((code, merges), (0, []), output)
                self.assertIn("::warning::Still pending after 1 minutes", output)
                self.assertGreater(polls, 10)

    def test_a_pending_pull_request_run_beside_one_that_cannot_wake_the_job_ends_the_run(self):
        states = copy.deepcopy(issue_561_states()[1])
        pending = [n for n in nodes(states) if n.get("status") in ("QUEUED", "IN_PROGRESS")]
        self.assertGreater(len(pending), 1)
        for node in nodes(states):
            if (node.get("checkSuite") or {}).get("workflowRun") and node is not pending[1] and node["status"] != "COMPLETED":
                node["checkSuite"]["workflowRun"]["event"] = "dynamic"
        result = self.wake([states])
        self.assert_not_enqueued(result, "not enqueued by this run")
        self.assertEqual(result[3], 1)

    def test_a_pending_status_that_turns_green_is_enqueued(self):
        code, output, merges, polls = self.wake([load("t3x-nr-llm-1197"), load("t3x-nr-llm-1197"),
                                                 load("t3x-nr-vault-478")])
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [f"pr merge --merge --match-head-commit {HEAD} {URL} after poll 3"], output)

    def test_a_pending_status_beside_a_running_workflow_check_ends_the_run(self):
        mixed = copy.deepcopy(issue_561_states()[1])
        mixed[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"][
            "contexts"]["nodes"].append({"__typename": "StatusContext", "context": "codecov/patch", "state": "PENDING"})
        result = self.wake([mixed])
        self.assert_not_enqueued(result, "not enqueued by this run")
        self.assertEqual(result[3], 1)

    def test_a_check_of_an_app_without_a_workflow_run_is_inert(self):
        app = rewrite(load("t3x-nr-vault-478"), lambda n: True, lambda n: None)
        node = next(n for n in nodes(app) if n.get("name") == "ci / All CI checks" and run_of(n) == NEW_CI_RUN)
        node.update(status="IN_PROGRESS", conclusion=None, name="sonar", checkSuite={"workflowRun": None})
        code, output, merges, polls = self.wake([app])
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("::warning::Still pending after 1 minutes", output)
        self.assertIn("sonar - not enqueued", output)

    def test_a_failed_check_is_not_enqueued(self):
        self.assert_not_enqueued(self.wake([load("t3x-contexts-221")]), "2 check(s) failed")

    def test_a_cancelled_check_without_a_replacement_is_not_enqueued(self):
        self.assert_not_enqueued(self.wake([load("ldap-manager-717")]), "Waiting for a run to replace")

    def test_an_empty_check_list_is_not_enqueued(self):
        empty = rewrite(load("ldap-manager-717"), lambda n: False, lambda n: None)
        self.assert_not_enqueued(self.wake([empty]), "No checks reported yet")

    def test_an_approval_of_another_commit_is_not_enough(self):
        other = "f" * 40
        self.assert_not_enqueued(
            self.wake([load("t3x-nr-vault-478")], wakeup=wakeup_read(approvals=(("github-actions", other),))),
            f"No approval of commit {HEAD}")

    def test_an_approval_by_someone_else_is_not_enough(self):
        self.assert_not_enqueued(
            self.wake([load("t3x-nr-vault-478")], wakeup=wakeup_read(approvals=(("someone", HEAD),))),
            f"No approval of commit {HEAD}")

    def test_a_pull_request_without_any_approval_is_not_enqueued(self):
        self.assert_not_enqueued(self.wake([load("t3x-nr-vault-478")], wakeup=wakeup_read(approvals=())),
                                 f"No approval of commit {HEAD}")

    def test_a_branch_that_moved_on_is_not_enqueued(self):
        moved = "e" * 40
        self.assert_not_enqueued(
            self.wake([load("t3x-nr-vault-478")],
                      wakeup=wakeup_read(head=moved, approvals=(("github-actions", moved),))),
            "The branch moved on")

    def test_a_queued_pull_request_is_left_alone(self):
        self.assert_not_enqueued(self.wake([load("t3x-nr-vault-478")], wakeup=wakeup_read(queued=True)),
                                 "already in the merge queue")

    def test_a_closed_pull_request_is_left_alone(self):
        for state in ("CLOSED", "MERGED"):
            with self.subTest(state=state):
                self.assert_not_enqueued(self.wake([load("t3x-nr-vault-478")], wakeup=wakeup_read(state=state)),
                                         "no longer open")

    def test_a_request_is_cleared_only_for_a_pull_request_that_is_enqueued(self):
        for wakeup, polls in ((wakeup_read(queued=True), "t3x-nr-vault-478"), (wakeup_read(state="CLOSED"), "t3x-nr-vault-478"),
                              (wakeup_read(labels=("deps-major",)), "t3x-nr-vault-478"),
                              (wakeup_read(head="e" * 40), "t3x-nr-vault-478"), (wakeup_read(approvals=()), "t3x-nr-vault-478"),
                              (None, "t3x-contexts-221"), (None, "ldap-manager-717")):
            with self.subTest(wakeup=wakeup, polls=polls):
                code, output, merges, _ = self.wake([load(polls)], wakeup=wakeup, armed=True)
                self.assertEqual((code, merges), (0, []), output)
                self.assertNotIn("Clearing a pre-existing", output)

    def test_a_pull_request_queued_while_the_run_waited_is_not_touched(self):
        # Open and not queued at the start, queued at the second read.
        reads = [wakeup_read(), wakeup_read(queued=True)]
        code, output, merges, _ = self.wake([load("t3x-nr-vault-478")], wakeup=reads, armed=True)
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("already in the merge queue", output)
        self.assertEqual(LAST["wakeup_calls"], 2)

    def test_a_hold_label_added_while_the_run_waited_stops_it(self):
        reads = [wakeup_read(), wakeup_read(labels=("deps-no-automerge",))]
        code, output, merges, _ = self.wake([load("t3x-nr-vault-478")], wakeup=reads, armed=True)
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("Labelled deps-no-automerge", output)

    def test_an_approval_without_the_marker_of_this_workflow_is_not_enough(self):
        approved = wakeup_read(approvals=(("github-actions", HEAD, "LGTM"),))
        self.assert_not_enqueued(self.wake([load("t3x-nr-vault-478")], wakeup=approved),
                                 f"No approval of commit {HEAD}")

    def test_an_unreadable_pull_request_fails_the_job_after_the_attempts(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], fail=("wakeup",))
        self.assertEqual((code, merges), (1, []), output)
        self.assertIn("::error::Could not read the pull request after 5 attempts", output)
        self.assertEqual(LAST["wakeup_calls"], 5)

    def test_a_pull_request_read_that_works_again_is_enqueued(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], fail_first={"wakeup": 2})
        self.assertEqual(code, 0, output)
        self.assertEqual(len(merges), 1, output)
        self.assertEqual(LAST["wakeup_calls"], 4)

    def test_unreadable_branch_rules_fail_the_job_after_the_attempts(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], fail=("rules",))
        self.assertEqual((code, merges), (1, []), output)
        self.assertIn("::error::Could not read the branch rules of 'main' after 5 attempts", output)
        self.assertEqual(LAST["rules_calls"], 5)

    def test_an_unreadable_check_list_fails_the_job_and_is_not_called_a_timeout(self):
        code, output, merges, polls = self.wake([load("t3x-nr-vault-478")], fail=("graphql",))
        self.assertEqual((code, merges), (1, []), output)
        self.assertIn("::error::Could not read the check list after 5 attempts", output)
        self.assertNotIn("did not all pass", output)

    def test_the_pull_request_event_still_reads_each_answer_once(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], fail=("rules",))
        self.assertEqual(code, 0, output)
        self.assertIn("::notice::Could not read branch rules", output)
        self.assertEqual(LAST["rules_calls"], 1)

    def test_a_branch_without_a_merge_queue_is_left_to_the_event_run(self):
        for rules in ([], [{"type": "required_status_checks"}]):
            with self.subTest(rules=rules):
                result = self.wake([load("t3x-nr-vault-478")], rules=rules)
                self.assert_not_enqueued(result, "has no merge queue")
                self.assertEqual(result[3], 0)

    def test_the_pull_request_event_still_waits_and_enqueues_without_a_head_binding(self):
        # The path of every existing caller: it polls, and merges the URL alone.
        code, output, merges, polls = gate([load("t3x-nr-llm-1197")], rules=QUEUE)
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("did not all pass within 1 minutes", output)
        self.assertGreater(polls, 1)
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=QUEUE, readback=IN_QUEUE)
        self.assertEqual(merges, [f"pr merge --merge {URL} after poll 1"], output)


if __name__ == "__main__":
    unittest.main()
