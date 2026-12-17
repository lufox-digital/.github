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
    # Who armed the request: apply the shipped --jq program to the recorded
    # request, in the shape GraphQL returns it (#639).
    echo "$*" >> "$d/armed.calls"
    case " $* " in *" -F number=1 "*) ;; *) echo "armed read without the PR number" >&2; exit 2 ;; esac
    prog=""; prev=""
    for a in "$@"; do [ "$prev" = "--jq" ] && prog="$a"; prev="$a"; done
    [ -n "$prog" ] || { echo "armed read without --jq" >&2; exit 2; }
    [ ! -e "$d/armed.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    jq -r "$prog" <(jq '{data: {repository: {pullRequest: .}}}' "$d/armed.json") ;;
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
    # Whether a request is armed: until a --disable-auto call succeeds.
    if [ -e "$d/armed" ] && [ ! -e "$d/disabled" ]; then echo true; else echo false; fi ;;
  "pr merge --disable-auto "*)
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges"
    [ ! -e "$d/disable.fail" ] || exit 1
    touch "$d/disabled" ;;
  "pr merge --auto "*)
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges"
    [ ! -e "$d/arm.fail" ] || { echo "arm refused" >&2; exit 1; }
    touch "$d/armed"; rm -f "$d/disabled" ;;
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


def gate(polls, rules=None, readback=None, fail=(), armed_by=None, armed_reads=None, protection=None,
         app_token=False, labels=()):
    """Run the step script; return (exit code, output, merge calls, polls made).

    `rules` is the base branch's rule list, `readback` the pull request as
    the GraphQL read-back returns it after the merge call (default: merged).
    `armed_by` arms an auto-merge request before the run: the `enabledBy`
    object GraphQL returns for it ({} for an armed request whose actor is not
    readable). `fail` names stubbed calls that fail: "readback", "disable",
    "armed". `armed_reads`, a list, receives the calls that read who armed
    the request. `protection` is the classic branch protection; without it
    reading the protection fails, as it does for a token without admin rights.
    `app_token` says GH_TOKEN is the merge App's token; `labels` are the
    labels the read right before arming returns ("labels" in `fail` fails it,
    "arm" fails the arming call).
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
        armed = None
        if armed_by is not None:
            (stubs / "armed").write_text("")
            armed = {"enabledAt": "2026-12-17T00:00:00Z", "enabledBy": armed_by or None}
        (stubs / "armed.json").write_text(json.dumps({"autoMergeRequest": armed}))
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
            "CHECKS_QUERY": env_block["CHECKS_QUERY"],
            "CHECKS_SELECT": env_block["CHECKS_SELECT"],
            "READBACK_QUERY": env_block["READBACK_QUERY"],
            "ARMED_BY_QUERY": env_block.get("ARMED_BY_QUERY", ""),
            "APP_TOKEN": "true" if app_token else "false",
        }
        result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True,
                                timeout=60)
        merges = (stubs / "merges").read_text().splitlines() if (stubs / "merges").exists() else []
        count = int((stubs / "graphql.count").read_text()) if (stubs / "graphql.count").exists() else 0
        if armed_reads is not None and (stubs / "armed.calls").exists():
            armed_reads.extend((stubs / "armed.calls").read_text().splitlines())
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


class ArmedRequestTest(unittest.TestCase):
    """A live auto-merge request on a merge-queue branch (#639).

    A request that Renovate or the org App armed enters the queue by itself
    once the required checks pass, so it is kept and the job ends without
    polling. Any other request is cleared as before and the job gates on the
    checks: github-actions armed it (its requests never enter a queue, #411),
    someone else did, or who armed it could not be read.
    """

    def assert_kept(self, armed_by, name, rules=QUEUE, protection=None):
        reads = []
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=rules,
                                           armed_by=armed_by, armed_reads=reads,
                                           protection=protection)
        self.assertEqual((code, merges, polls), (0, [], 0), output)
        self.assertEqual(len(reads), 1, reads)
        self.assertIn(f"::notice::Kept the auto-merge request {name} armed", output)

    def assert_cleared_and_gated(self, armed_by, fail=()):
        # With the App token, so a request that is cleared is not armed anew.
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=QUEUE,
                                           armed_by=armed_by, fail=fail, app_token=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [f"pr merge --disable-auto {URL} after poll 0",
                                  f"pr merge --merge {URL} after poll 1"], output)
        self.assertIn("Clearing a pre-existing auto-merge request before merging directly.", output)
        self.assertNotIn("Kept the auto-merge request", output)

    def test_renovate_request_is_kept(self):
        self.assert_kept(RENOVATE, "renovate")

    def test_app_request_is_kept(self):
        self.assert_kept(APP, "netresearch-project-bot")

    def test_github_actions_request_is_cleared_as_before(self):
        self.assert_cleared_and_gated({"__typename": "Bot", "login": "github-actions"})

    def test_request_of_anyone_else_is_cleared_as_before(self):
        for armed_by in ({"__typename": "User", "login": "renovate"},
                         {"__typename": "User", "login": "netresearch-project-bot"},
                         {"__typename": "User", "login": "someone"},
                         {"__typename": "Bot", "login": "dependabot"},
                         {"__typename": "Bot", "login": "renovate-approve"},
                         {}):
            with self.subTest(armed_by=armed_by):
                self.assert_cleared_and_gated(armed_by)

    def test_unreadable_author_of_the_request_is_cleared_as_before(self):
        self.assert_cleared_and_gated(RENOVATE, fail=("armed",))

    def test_without_a_request_the_checks_are_gated_as_before(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=QUEUE)
        self.assertEqual((code, merges, polls), (0, [f"pr merge --merge {URL} after poll 1"], 1), output)
        self.assertNotIn("Kept the auto-merge request", output)

    def test_without_a_merge_queue_nothing_changes(self):
        # No queue on the base branch: a Renovate request is cleared and the
        # checks gated as before, and who armed it is not even read.
        for rules in (None, [{"type": "required_status_checks"}]):
            with self.subTest(rules=rules):
                reads = []
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=rules,
                                                   armed_by=RENOVATE, armed_reads=reads)
                self.assertEqual(code, 0, output)
                self.assertEqual(merges, [f"pr merge --disable-auto {URL} after poll 0",
                                          f"pr merge --merge {URL} after poll 1"], output)
                self.assertEqual(reads, [])

    def test_unreadable_branch_rules_change_nothing(self):
        # A queue that cannot be proven is not a queue to rely on.
        reads = []
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules="unreadable",
                                           armed_by=RENOVATE, armed_reads=reads)
        self.assertEqual(code, 0, output)
        self.assertEqual(merges[0], f"pr merge --disable-auto {URL} after poll 0", output)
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
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=QUEUE_ONLY,
                                                   armed_by=RENOVATE, armed_reads=reads,
                                                   protection=protection)
                self.assertEqual(code, 0, output)
                self.assertEqual(merges, [f"pr merge --disable-auto {URL} after poll 0",
                                          f"pr merge --merge {URL} after poll 1"], output)
                self.assertEqual(reads, [])

    def test_query_reads_who_armed_the_request(self):
        query = " ".join(json.loads(yq(STEP + " | .env | to_json")).get("ARMED_BY_QUERY", "").split())
        self.assertIn("autoMergeRequest { enabledBy { __typename login } }", query)


ARMED_STATE = {"state": "OPEN", "isInMergeQueue": False, "mergeStateStatus": "BLOCKED",
               "autoMergeRequest": {"enabledAt": "2026-12-17T00:00:00Z"}}
OPEN_STATE = dict(ARMED_STATE, autoMergeRequest=None)


class ArmWithAppTest(unittest.TestCase):
    """Nothing armed on a merge-queue branch with proven required checks (#639).

    With the App token the job arms a request itself, after the approval and
    a last read of the hold labels, reads it back and ends without polling.
    With only GITHUB_TOKEN (#411), or when a read, the arming or the
    read-back fails, it waits for the checks as before.
    """

    ARM = f"pr merge --auto --merge {URL} after poll 0"
    POLLED_MERGE = f"pr merge --merge {URL} after poll 1"

    def run_gate(self, **kw):
        kw.setdefault("rules", QUEUE)
        kw.setdefault("app_token", True)
        return gate([load("t3x-nr-vault-478")], **kw)

    def test_app_token_arms_and_ends(self):
        for readback, word in ((ARMED_STATE, "armed"),
                               (dict(OPEN_STATE, isInMergeQueue=True), "queued"),
                               (MERGED, "merged")):
            with self.subTest(word=word):
                code, output, merges, polls = self.run_gate(readback=readback)
                self.assertEqual((code, merges, polls), (0, [self.ARM], 0), output)
                self.assertIn(f"::notice::Auto-merge armed with the App token ({word})", output)

    def test_classic_required_checks_arm_too(self):
        code, output, merges, polls = self.run_gate(rules=QUEUE_ONLY, protection=CLASSIC_CHECKS,
                                                    readback=ARMED_STATE)
        self.assertEqual((code, merges, polls), (0, [self.ARM], 0), output)

    def test_github_token_only_waits_as_before(self):
        code, output, merges, polls = self.run_gate(app_token=False)
        self.assertEqual((code, merges, polls), (0, [self.POLLED_MERGE], 1), output)
        self.assertNotIn("Auto-merge armed", output)

    def test_hold_label_read_again_stops_before_arming(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                code, output, merges, polls = self.run_gate(labels=["dependencies", label],
                                                            readback=ARMED_STATE)
                self.assertEqual((code, merges, polls), (0, [], 0), output)
                self.assertIn(f"::notice::Labelled {label} before auto-merge was armed", output)

    def test_failed_label_read_waits_as_before(self):
        code, output, merges, polls = self.run_gate(fail=("labels",))
        self.assertEqual((code, merges, polls), (0, [self.POLLED_MERGE], 1), output)
        self.assertIn("Could not read the labels again", output)

    def test_refused_arming_waits_as_before(self):
        code, output, merges, polls = self.run_gate(fail=("arm",))
        self.assertEqual((code, merges, polls), (0, [self.ARM, self.POLLED_MERGE], 1), output)
        self.assertIn("did not take - gating on the checks here instead", output)
        self.assertIn("arm refused", output)

    def test_read_back_without_a_request_clears_and_waits(self):
        # The arm call reported success, but nothing is armed or queued: the
        # wait below clears whatever the call left and gates on the checks.
        code, output, merges, polls = self.run_gate(readback=OPEN_STATE)
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [self.ARM, f"pr merge --disable-auto {URL} after poll 0",
                                  self.POLLED_MERGE], output)
        self.assertIn("did not take", output)

    def test_failed_read_back_clears_and_waits(self):
        code, output, merges, polls = self.run_gate(fail=("readback",))
        self.assertEqual(code, 0, output)
        self.assertEqual(merges, [self.ARM, f"pr merge --disable-auto {URL} after poll 0",
                                  self.POLLED_MERGE], output)
        self.assertNotIn("Auto-merge armed", output)

    def test_no_arming_without_proven_required_checks_or_queue(self):
        for rules in (QUEUE_ONLY, None, [{"type": "required_status_checks"}], "unreadable"):
            with self.subTest(rules=rules):
                code, output, merges, polls = self.run_gate(rules=rules)
                self.assertEqual((code, merges, polls), (0, [self.POLLED_MERGE], 1), output)
                self.assertNotIn("Auto-merge armed", output)

    def test_request_of_someone_else_is_cleared_not_rearmed(self):
        code, output, merges, polls = self.run_gate(armed_by={"__typename": "Bot", "login": "github-actions"})
        self.assertEqual(merges, [f"pr merge --disable-auto {URL} after poll 0", self.POLLED_MERGE], output)


if __name__ == "__main__":
    unittest.main()
