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
  "api graphql "*enabledBy*)
    # The pull request as PR_STATE_QUERY reads it (#639), from pr_state.json,
    # which the arm and clear calls below change as GitHub would.
    echo "$*" | head -1 >> "$d/state.calls"
    case " $* " in *" -F number=1 "*) ;; *) echo "state read without the PR number" >&2; exit 2 ;; esac
    [ ! -e "$d/state.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    if [ -e "$d/armed_once" ] && [ -e "$d/state_after_arm.fail" ]; then echo "HTTP 502" >&2; exit 1; fi
    jq '{data: {repository: {pullRequest: .}}}' "$d/pr_state.json" ;;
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
    case " $* " in *" --paginate "*) ;; *) echo "graphql call without --paginate" >&2; exit 2 ;; esac
    case " $* " in *" --slurp "*) ;; *) echo "graphql call without --slurp" >&2; exit 2 ;; esac
    case " $* " in *" -F number=1 "*) ;; *) echo "graphql call without the PR number" >&2; exit 2 ;; esac
    n=$(cat "$d/graphql.count" 2>/dev/null || echo 0)
    n=$((n + 1)); echo "$n" > "$d/graphql.count"
    total=$(ls "$d"/poll-*.json | wc -l)
    [ "$n" -le "$total" ] || n=$total
    cat "$d/poll-$n.json" ;;
  "api repos/"*"/rules/branches/"*)
    [ ! -e "$d/rules.fail" ] || { echo "HTTP 403" >&2; exit 1; }
    cat "$d/rules.json" 2>/dev/null || echo '[]' ;;
  "api repos/"*"/branches/"*"/protection")
    # Classic protection: readable only where a test provides it (403 otherwise).
    [ -e "$d/protection.json" ] || { echo "HTTP 403" >&2; exit 1; }
    cat "$d/protection.json" ;;
  "api repos/"*) echo '{"allow_squash_merge":false,"allow_merge_commit":true,"allow_auto_merge":false}' ;;
  "pr view "*isInMergeQueue*)
    # The real gh refuses this field: `Unknown JSON field: "isInMergeQueue"`.
    echo 'Unknown JSON field: "isInMergeQueue"' >&2; exit 1 ;;
  "pr view "*"--json labels "*)
    # The labels read again right before arming (#639).
    [ ! -e "$d/labels.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    prog=""; prev=""
    for a in "$@"; do [ "$prev" = "--jq" ] && prog="$a"; prev="$a"; done
    jq -r "$prog" "$d/labels.json" ;;
  "pr view "*)
    # Whether a request is armed, from pr_state.json.
    jq '.autoMergeRequest != null' "$d/pr_state.json" ;;
  "pr merge --disable-auto "*)
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges"
    [ ! -e "$d/disable.fail" ] || exit 1
    [ ! -e "$d/disable_noop.fail" ] || exit 0
    jq '.autoMergeRequest = null' "$d/pr_state.json" > "$d/pr_state.tmp"
    mv "$d/pr_state.tmp" "$d/pr_state.json" ;;
  "pr merge --auto "*)
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges"
    [ ! -e "$d/arm.fail" ] || { echo "arm refused" >&2; exit 1; }
    cp "$d/after_arm.json" "$d/pr_state.json"; touch "$d/armed_once" ;;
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


PR_STATE = {"state": "OPEN", "isInMergeQueue": False, "mergeStateStatus": "BLOCKED",
            "reviewDecision": "APPROVED", "autoMergeRequest": None,
            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "timelineItems": {"nodes": []}}
APP_ARMED = {"enabledAt": "2026-12-17T00:00:00Z",
             "enabledBy": {"__typename": "Bot", "login": "netresearch-project-bot"}}


def gate(polls, rules=None, readback=None, fail=(), armed_by=None, state_reads=None, protection=None,
         app_token=False, app_slug="", labels=(), pr_state=None, released_by=None, after_arm=None):
    """Run the step script; return (exit code, output, merge calls, polls made).

    rules is the base branch's rule list, readback the pull request as the
    GraphQL read-back returns it after the merge call (default: merged).
    armed_by arms an auto-merge request before the run: the enabledBy object
    GraphQL returns for it ({} for an armed request whose actor is not
    readable). pr_state overrides fields of PR_STATE, the pull request as
    PR_STATE_QUERY reads it; released_by is the __typename of the account that
    removed deps-no-automerge (none removed it when None); after_arm overrides
    fields of the state an arm call leaves (armed by the App, BLOCKED).
    fail names stubbed calls that fail: "readback", "disable", "state",
    "labels", "arm". state_reads, a list, receives the PR_STATE_QUERY calls.
    protection is the classic branch protection; without it reading the
    protection fails, as it does for a token without admin rights. app_token
    says GH_TOKEN is the merge App's token and app_slug is that App's slug;
    labels are the labels the read right before arming returns.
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
        if rules == "unreadable":
            (stubs / "rules.fail").write_text("")
        elif rules is not None:
            (stubs / "rules.json").write_text(json.dumps(rules))
        (stubs / "readback.json").write_text(json.dumps(readback or MERGED))
        if protection is not None:
            (stubs / "protection.json").write_text(json.dumps(protection))
        (stubs / "labels.json").write_text(json.dumps({"labels": [{"name": n} for n in labels]}))
        state = copy.deepcopy(PR_STATE)
        if armed_by is not None:
            state["autoMergeRequest"] = {"enabledAt": "2026-12-17T00:00:00Z", "enabledBy": armed_by or None}
        if released_by is not None:
            state["timelineItems"]["nodes"].append(
                {"label": {"name": "deps-no-automerge"}, "actor": {"__typename": released_by}})
        state.update(pr_state or {})
        (stubs / "pr_state.json").write_text(json.dumps(state))
        armed = dict(copy.deepcopy(state), autoMergeRequest=APP_ARMED, mergeStateStatus="BLOCKED")
        armed.update(after_arm or {})
        (stubs / "after_arm.json").write_text(json.dumps(armed))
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
            "PR_NUMBER": "1",
            "APP_TOKEN": "true" if app_token else "false",
            "APP_SLUG": app_slug,
        }
        for name in ("CHECKS_QUERY", "CHECKS_SELECT", "READBACK_QUERY", "PR_STATE_QUERY",
                     "ARMED_BY_SELECT", "RELEASED_SELECT", "STATE_SELECT"):
            env[name] = env_block.get(name, "")
        result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True,
                                timeout=60)
        merges = (stubs / "merges").read_text().splitlines() if (stubs / "merges").exists() else []
        count = int((stubs / "graphql.count").read_text()) if (stubs / "graphql.count").exists() else 0
        if state_reads is not None and (stubs / "state.calls").exists():
            state_reads.extend((stubs / "state.calls").read_text().splitlines())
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


URL = "https://github.com/lufox-digital/example/pull/1"
QUEUE = [{"type": "merge_queue"}, {"type": "required_status_checks"}]
QUEUE_ONLY = [{"type": "merge_queue"}]
CLASSIC_CHECKS = {"required_status_checks": {"contexts": ["ci / All CI checks"], "checks": []}}
RENOVATE = {"__typename": "Bot", "login": "renovate"}
APP = {"__typename": "Bot", "login": "netresearch-project-bot"}
ACTIONS = {"__typename": "Bot", "login": "github-actions"}
SLUG = "netresearch-project-bot"
CLEAR = f"pr merge --disable-auto {URL} after poll 0"
ARM = f"pr merge --auto --merge {URL} after poll 0"
POLLED_MERGE = f"pr merge --merge {URL} after poll 1"
# States in which an armed request does not leave by itself (#585).
HELD = {"CLEAN": {"mergeStateStatus": "CLEAN"},
        "UNSTABLE": {"mergeStateStatus": "UNSTABLE"},
        "BEHIND": {"mergeStateStatus": "BEHIND"},
        "DIRTY": {"mergeStateStatus": "DIRTY"},
        "UNKNOWN": {"mergeStateStatus": "UNKNOWN"},
        "review required": {"reviewDecision": "REVIEW_REQUIRED"},
        "changes requested": {"reviewDecision": "CHANGES_REQUESTED"},
        "unresolved conversation": {"reviewThreads": {"pageInfo": {"hasNextPage": False},
                                                      "nodes": [{"isResolved": True}, {"isResolved": False}]}},
        "more conversations than read": {"reviewThreads": {"pageInfo": {"hasNextPage": True},
                                                           "nodes": [{"isResolved": True}]}}}


def run(**kw):
    kw.setdefault("rules", QUEUE)
    return gate([load("t3x-nr-vault-478")], **kw)


class ArmedRequestTest(unittest.TestCase):
    """A live auto-merge request on a merge-queue branch (#639).

    A request that Renovate or the App that minted the job's token armed is
    kept while it waits for the checks or is queued, so the job ends without
    polling. Any other request, and one held by something other than checks,
    is cleared as before and the job gates on the checks.
    """

    def assert_kept(self, armed_by, name, word="waiting", **kw):
        reads = []
        code, output, merges, polls = run(armed_by=armed_by, state_reads=reads, **kw)
        self.assertEqual((code, merges, polls), (0, [], 0), output)
        self.assertGreaterEqual(len(reads), 1, reads)
        self.assertIn(f"::notice::Kept the auto-merge request {name} armed ({word})", output)

    def assert_cleared_and_gated(self, armed_by, **kw):
        # With the App token and a released update, so a request that is
        # cleared here is not armed anew unless the case says so.
        kw.setdefault("app_token", True)
        kw.setdefault("app_slug", SLUG)
        kw.setdefault("released_by", "User")
        code, output, merges, polls = run(armed_by=armed_by, **kw)
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [CLEAR, POLLED_MERGE], output)
        self.assertIn("Clearing a pre-existing auto-merge request before merging directly.", output)
        self.assertNotIn("Kept the auto-merge request", output)
        return output

    def test_renovate_request_is_kept(self):
        self.assert_kept(RENOVATE, "renovate")

    def test_queued_request_is_kept(self):
        self.assert_kept(RENOVATE, "renovate", word="queued", pr_state={"isInMergeQueue": True})

    def test_app_request_is_kept(self):
        self.assert_kept(APP, SLUG, app_slug=SLUG)

    def test_request_of_a_callers_own_app_is_kept(self):
        self.assert_kept({"__typename": "Bot", "login": "caller-app"}, "caller-app", app_slug="caller-app")

    def test_app_request_without_a_minted_slug_is_cleared(self):
        self.assert_cleared_and_gated(APP, app_slug="", app_token=False)

    def test_request_held_by_something_other_than_checks_is_cleared(self):
        for name, state in HELD.items():
            for armed_by in (RENOVATE, APP):
                with self.subTest(state=name, armed_by=armed_by["login"]):
                    output = self.assert_cleared_and_gated(armed_by, pr_state=state)
                    self.assertIn("is not waiting on the checks", output)

    def test_github_actions_request_is_cleared_as_before(self):
        self.assert_cleared_and_gated(ACTIONS, released_by=None)

    def test_request_of_anyone_else_is_cleared_as_before(self):
        for armed_by in ({"__typename": "User", "login": "renovate"},
                         {"__typename": "User", "login": SLUG},
                         {"__typename": "User", "login": "someone"},
                         {"__typename": "Bot", "login": "dependabot"},
                         {"__typename": "Bot", "login": "renovate-approve"},
                         {}):
            with self.subTest(armed_by=armed_by):
                self.assert_cleared_and_gated(armed_by)

    def test_unreadable_pull_request_is_cleared_as_before(self):
        self.assert_cleared_and_gated(RENOVATE, fail=("state",))

    def test_without_a_request_the_checks_are_gated_as_before(self):
        code, output, merges, polls = run()
        self.assertEqual((code, merges, polls), (0, [POLLED_MERGE], 1), output)
        self.assertNotIn("Kept the auto-merge request", output)

    def test_without_a_merge_queue_nothing_changes(self):
        # No queue on the base branch: a Renovate request is cleared and the
        # checks gated as before, and the pull request is not even read.
        for rules in (None, [{"type": "required_status_checks"}], "unreadable"):
            with self.subTest(rules=rules):
                reads = []
                code, output, merges, polls = run(rules=rules, armed_by=RENOVATE, state_reads=reads)
                self.assertEqual(code, 0, output)
                self.assertEqual(merges, [CLEAR, POLLED_MERGE], output)
                self.assertEqual(reads, [])

    def test_classic_required_checks_on_a_queue_keep_the_request(self):
        self.assert_kept(RENOVATE, "renovate", rules=QUEUE_ONLY, protection=CLASSIC_CHECKS)

    def test_queue_without_proven_required_checks_changes_nothing(self):
        # As on the native path: GitHub would enqueue at once with nothing
        # required, so without proof the request is cleared and the checks
        # gated here. Classic protection unreadable, or readable and empty.
        empty = {"required_status_checks": {"contexts": [], "checks": []}}
        for protection in (None, empty, {}):
            with self.subTest(protection=protection):
                reads = []
                code, output, merges, polls = run(rules=QUEUE_ONLY, armed_by=RENOVATE,
                                                  state_reads=reads, protection=protection)
                self.assertEqual(code, 0, output)
                self.assertEqual(merges, [CLEAR, POLLED_MERGE], output)
                self.assertEqual(reads, [])

    def test_query_reads_who_armed_and_who_released(self):
        query = " ".join(json.loads(yq(STEP + " | .env | to_json")).get("PR_STATE_QUERY", "").split())
        self.assertIn("autoMergeRequest { enabledBy { __typename login } }", query)
        self.assertIn("... on UnlabeledEvent { label { name } actor { __typename } }", query)
        self.assertIn("itemTypes: [UNLABELED_EVENT]", query)


class ArmWithAppTest(unittest.TestCase):
    """A person released the update on a merge-queue branch (#639).

    A user account removed deps-no-automerge or deps-major and nothing, or
    only a github-actions request (#411), is armed. With the App token the job
    arms a request itself after a last read of the hold labels, reads the pull
    request back and ends while the request waits for the checks. Every other
    update, and every failed read or call, waits for the checks as before.
    """

    def arm(self, **kw):
        kw.setdefault("app_token", True)
        kw.setdefault("app_slug", SLUG)
        kw.setdefault("released_by", "User")
        return run(**kw)

    def test_released_update_is_armed(self):
        for after, word in (({}, "waiting"), ({"isInMergeQueue": True}, "queued"),
                            ({"state": "MERGED"}, "merged")):
            with self.subTest(word=word):
                code, output, merges, polls = self.arm(after_arm=after)
                self.assertEqual((code, merges, polls), (0, [ARM], 0), output)
                self.assertIn(f"::notice::Auto-merge armed with the App token ({word})", output)

    def test_classic_required_checks_arm_too(self):
        code, output, merges, polls = self.arm(rules=QUEUE_ONLY, protection=CLASSIC_CHECKS)
        self.assertEqual((code, merges, polls), (0, [ARM], 0), output)

    def test_update_nobody_released_waits_as_before(self):
        # A minor or patch Renovate did not arm, a Dependabot update, or a
        # label a bot removed: the wait also holds it for checks that are
        # not required, such as renovate/stability-days.
        for released_by in (None, "Bot"):
            with self.subTest(released_by=released_by):
                code, output, merges, polls = self.arm(released_by=released_by)
                self.assertEqual((code, merges, polls), (0, [POLLED_MERGE], 1), output)
                self.assertNotIn("Auto-merge armed", output)

    def test_github_token_only_waits_as_before(self):
        code, output, merges, polls = self.arm(app_token=False, app_slug="")
        self.assertEqual((code, merges, polls), (0, [POLLED_MERGE], 1), output)

    def test_hold_label_read_again_stops_before_arming(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                code, output, merges, polls = self.arm(labels=["dependencies", label])
                self.assertEqual((code, merges, polls), (0, [], 0), output)
                self.assertIn(f"::notice::Labelled {label} before auto-merge was armed", output)

    def test_failed_label_read_waits_as_before(self):
        code, output, merges, polls = self.arm(fail=("labels",))
        self.assertEqual((code, merges, polls), (0, [POLLED_MERGE], 1), output)
        self.assertIn("Could not read the labels again", output)

    def test_refused_arming_waits_as_before(self):
        code, output, merges, polls = self.arm(fail=("arm",))
        self.assertEqual((code, merges, polls), (0, [ARM, POLLED_MERGE], 1), output)
        self.assertIn("Arming auto-merge with the App token was refused", output)
        self.assertIn("arm refused", output)

    def test_armed_request_held_by_something_else_is_cleared_and_waits(self):
        for name, state in HELD.items():
            with self.subTest(state=name):
                code, output, merges, polls = self.arm(after_arm=state)
                self.assertEqual(code, 0, output)
                self.assertEqual(merges, [ARM, CLEAR, POLLED_MERGE], output)
                self.assertIn("Auto-merge armed with the App token is not waiting on the checks", output)

    def test_failed_read_back_clears_and_waits(self):
        code, output, merges, polls = self.arm(fail=("state_after_arm",))
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [ARM, CLEAR, POLLED_MERGE], output)
        self.assertIn("not waiting on the checks (held: unreadable)", output)

    def test_github_actions_request_is_cleared_and_armed_anew(self):
        code, output, merges, polls = self.arm(armed_by=ACTIONS)
        self.assertEqual((code, merges, polls), (0, [CLEAR, ARM], 0), output)
        self.assertIn("::notice::Auto-merge armed with the App token (waiting)", output)

    def test_github_actions_request_that_cannot_be_cleared_is_not_armed(self):
        code, output, merges, polls = self.arm(armed_by=ACTIONS, fail=("disable",))
        self.assertEqual(code, 0, output)
        self.assertNotIn(ARM, merges, output)
        self.assertIn("Auto-merge request could not be cleared - approved, not merged.", output)

    def test_github_actions_request_that_stays_armed_is_not_armed_anew(self):
        # The clear call reports success but the request is still there.
        code, output, merges, polls = self.arm(armed_by=ACTIONS, fail=("disable_noop",))
        self.assertEqual(code, 0, output)
        self.assertNotIn(ARM, merges, output)
        self.assertIn("Auto-merge request could not be cleared - approved, not merged.", output)

    def test_no_arming_without_proven_required_checks_or_queue(self):
        for rules in (QUEUE_ONLY, None, [{"type": "required_status_checks"}], "unreadable"):
            with self.subTest(rules=rules):
                code, output, merges, polls = self.arm(rules=rules)
                self.assertEqual((code, merges, polls), (0, [POLLED_MERGE], 1), output)
                self.assertNotIn("Auto-merge armed", output)

    def test_unreadable_pull_request_is_not_armed(self):
        code, output, merges, polls = self.arm(fail=("state",))
        self.assertEqual((code, merges, polls), (0, [POLLED_MERGE], 1), output)


if __name__ == "__main__":
    unittest.main()
