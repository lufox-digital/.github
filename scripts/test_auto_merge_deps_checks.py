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
LABELS_STEP = '.jobs.auto-merge.steps[] | select(.name == "Read hold labels")'

# The commit of the event, and one pushed while the job runs.
HEAD, PUSHED = "a" * 40, "b" * 40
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
  "api graphql "*dequeuePullRequest*)
    echo "dequeue" >> "$d/merges"
    [ ! -e "$d/dequeue.fail" ] || exit 1
    rm -f "$d/queued" ;;
  "api graphql "*"resource(url"*)
    [ ! -e "$d/queue.fail" ] || exit 1
    if [ -s "$d/queue.lag" ]; then sed -i 1d "$d/queue.lag"; echo; exit 0; fi
    [ -e "$d/queued" ] && echo PR_1 || echo ;;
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
    cat "$d/poll-$n.json"
    # A push that lands right after this read of the checks.
    [ ! -e "$d/push-$n" ] || cp "$d/push-$n" "$d/head" ;;
  "api repos/"*"/rules/branches/"*)
    [ ! -e "$d/rules.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    cat "$d/rules.json" 2>/dev/null || echo '[]' ;;
  "api repos/"*"/commits/$HEAD_SHA/status"*)
    # The statuses of the commit, through the shipped --jq program.
    [ ! -e "$d/age.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    prog=""; prev=""
    for a in "$@"; do [ "$prev" = "--jq" ] && prog="$a"; prev="$a"; done
    if [ -s "$d/age.lag" ]; then sed -i 1d "$d/age.lag"; jq -nr '{statuses: []} | '"$prog"; exit 0; fi
    jq -r "$prog" "$d/statuses.json" ;;
  "api repos/"*"/protection")
    # Needs admin rights, which no workflow token has.
    echo "Resource not accessible by integration (HTTP 403)" >&2; exit 1 ;;
  "api repos/"*"/branches/"*)
    [ ! -e "$d/branch.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    cat "$d/branch.json" 2>/dev/null || echo '{"name":"main","protected":false,"protection":{"enabled":false,"required_status_checks":{"enforcement_level":"off","contexts":[],"checks":[]}}}' ;;
  "api repos/"*) cat "$d/repo.json" 2>/dev/null || echo '{"allow_squash_merge":false,"allow_merge_commit":true,"allow_auto_merge":false}' ;;
  "pr view "*isInMergeQueue*)
    # The real gh refuses this field: `Unknown JSON field: "isInMergeQueue"`.
    echo 'Unknown JSON field: "isInMergeQueue"' >&2; exit 1 ;;
  "pr view "*" --json labels,autoMergeRequest,headRefOid")
    # "Read hold labels": it writes the file that the merge step sources.
    echo "{\"labels\": [], \"autoMergeRequest\": null, \"headRefOid\": \"$HEAD_SHA\"}" ;;
  "pr view "*" --json labels,autoMergeRequest,state")
    # The read after the merge call.
    echo "labels read" >> "$d/after"
    if [ -s "$d/late.fails" ]; then sed -i 1d "$d/late.fails"; echo "HTTP 502" >&2; exit 1; fi
    armed=null; [ ! -e "$d/armed" ] || armed='{"enabledAt": "x"}'
    jq --argjson armed "$armed" --slurpfile pr "$d/readback.json" \
      '. + {autoMergeRequest: $armed, state: $pr[0].state}' "$d/labels.json" ;;
  "pr view "*" --json labels "*)
    [ ! -e "$d/labels.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    prog=""; prev=""
    for a in "$@"; do [ "$prev" = "--jq" ] && prog="$a"; prev="$a"; done
    jq -r "$prog" "$d/labels.json" ;;
  "pr view "*" --json headRefOid "*)
    [ ! -e "$d/head.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    answer=$(head -n 1 "$d/head.reads"); sed -i 1d "$d/head.reads"
    [ "$answer" != fail ] || { echo "HTTP 502" >&2; exit 1; }
    echo "${answer:-$(cat "$d/head")}" ;;
  "pr view "*autoMergeRequest*)
    [ ! -e "$d/armed.fail" ] || exit 1
    [ -e "$d/armed" ] && echo true || echo false ;;
  "pr merge --disable-auto "*)
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges"
    [ ! -e "$d/disable.fail" ] || exit 1
    rm -f "$d/armed" ;;
  "pr merge "*)
    # GitHub refuses a merge, an armed request or a queue entry for another head.
    want=""; prev=""
    for a in "$@"; do [ "$prev" = "--match-head-commit" ] && want="$a"; prev="$a"; done
    if [ -n "$want" ] && [ "$want" != "$(cat "$d/head")" ]; then
      echo "Head branch was modified. Review and try the merge again." >&2; exit 1
    fi
    # What the call leaves behind, and a hold label that is set at the same moment.
    [ "$(jq '.autoMergeRequest != null' "$d/readback.json")" = false ] || touch "$d/armed"
    [ "$(jq .isInMergeQueue "$d/readback.json")" = false ] || touch "$d/queued"
    [ ! -e "$d/late.json" ] || cp "$d/late.json" "$d/labels.json"
    echo "$* after poll $(cat "$d/graphql.count" 2>/dev/null || echo 0)" >> "$d/merges" ;;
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


def at(oid, pages):
    """The recorded pages as checks of the commit oid."""
    pages = copy.deepcopy(pages)
    for page in pages:
        page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["oid"] = oid
    return pages


def merge_call(poll, flags="--merge"):
    return f"pr merge {flags} --match-head-commit {HEAD} https://github.com/lufox-digital/example/pull/1 after poll {poll}"


def gate(polls, rules=None, readback=None, fail=(), labels=(), repo=None, head=HEAD, armed=False,
         head_after=None, head_reads=(), late=(), late_fails=0, queue_lag=0, author="dependabot[bot]",
         owner="lufox-digital", branch=None, age=None, age_lag=0):
    """Run the step script; return (exit code, output, merge calls, polls made).

    `rules` is the base branch's rule list, `readback` the pull request as
    the GraphQL read-back returns it after the merge call (default: merged).
    `fail` names stubbed calls that fail: "readback", "disable", "labels", "head",
    "dequeue", "queue", "rules", "branch", "age", "armed" (reading the auto-merge request). `late` are hold labels set after the last read and before
    the merge call; the first `late_fails` reads after that call fail, and the
    first `queue_lag` reads of the queue do not show the entry yet.
    `labels` are the labels right before the merge, `repo` the repository settings.
    `head` is the pull request's head while the step runs, `armed` whether an
    auto-merge request exists. `head_after` = (n, oid) moves the head once the
    checks were read n times. `head_reads` are the answers of the first reads of
    the head, "" for a failed one. Polls without a commit describe HEAD. `author`
    opened the pull request, in a repository of `owner`. `branch` is the answer
    for the base branch itself, which lists the checks classic protection requires.
    `age` is the state of renovate/stability-days, None for a commit without it;
    the first `age_lag` reads do not show it yet.
    """
    script = yq(STEP + " | .run")
    env_block = json.loads(yq(STEP + " | .env | to_json"))
    with tempfile.TemporaryDirectory() as stub_dir:
        stubs = pathlib.Path(stub_dir)
        for name, body in (("gh", GH_STUB), ("date", DATE_STUB), ("sleep", "#!/bin/sh\n")):
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        for index, pages in enumerate(polls, start=1):
            commit = pages[0]["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]
            (stubs / f"poll-{index}.json").write_text(json.dumps(pages if "oid" in commit else at(HEAD, pages)))
        (stubs / "head").write_text(head + "\n")
        if armed:
            (stubs / "armed").touch()
        (stubs / "head.reads").write_text("".join(f"{oid or 'fail'}\n" for oid in head_reads))
        if head_after:
            (stubs / f"push-{head_after[0]}").write_text(head_after[1] + "\n")
        if rules is not None:
            (stubs / "rules.json").write_text(json.dumps(rules))
        (stubs / "readback.json").write_text(json.dumps(readback or MERGED))
        (stubs / "labels.json").write_text(json.dumps({"labels": [{"name": n} for n in labels]}))
        statuses = [{"context": "CodeRabbit", "state": "pending"}]
        if age:
            statuses.append({"context": "renovate/stability-days", "state": age})
        (stubs / "age.lag").write_text("lag\n" * age_lag)
        (stubs / "statuses.json").write_text(json.dumps({"state": "pending", "statuses": statuses}))
        if branch is not None:
            (stubs / "branch.json").write_text(json.dumps(branch))
        if repo is not None:
            (stubs / "repo.json").write_text(json.dumps(repo))
        if late:
            (stubs / "late.json").write_text(json.dumps({"labels": [{"name": n} for n in late]}))
        (stubs / "late.fails").write_text("fail\n" * late_fails)
        (stubs / "queue.lag").write_text("lag\n" * queue_lag)
        for name in fail:
            (stubs / f"{name}.fail").write_text("")
        env = {
            "PATH": f"{stub_dir}:{os.environ['PATH']}",
            "STUB_DIR": stub_dir,
            "RUNNER_TEMP": stub_dir,
            "PR_URL": "https://github.com/lufox-digital/example/pull/1",
            "GH_TOKEN": "stub",
            "REPO": f"{owner}/example",
            "PR_AUTHOR": author,
            "BASE_REF": "main",
            "STRATEGY_OVERRIDE": "",
            "CHECKS_TIMEOUT_MINUTES": "1",
            "PR_NUMBER": "1",
            "HEAD_SHA": HEAD,
            "CHECKS_QUERY": env_block["CHECKS_QUERY"],
            "CHECKS_SELECT": env_block["CHECKS_SELECT"],
            "READBACK_QUERY": env_block["READBACK_QUERY"],
        }
        labels_env = json.loads(yq(LABELS_STEP + " | .env | to_json"))
        labels_env = {name: labels_env[name] for name in ("QUEUE_QUERY", "DEQUEUE_MUTATION", "HOLD_SELECT")}
        subprocess.run(["bash", "-c", yq(LABELS_STEP + " | .run")], check=True, capture_output=True, timeout=60,
                       env={**env, **labels_env, "HELD_IN_EVENT": "false", "GITHUB_OUTPUT": f"{stub_dir}/output"})
        result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True,
                                timeout=60)
        merges = (stubs / "merges").read_text().splitlines() if (stubs / "merges").exists() else []
        count = int((stubs / "graphql.count").read_text()) if (stubs / "graphql.count").exists() else 0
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
        self.assertEqual(merges, [merge_call(3)], output)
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

    QUEUED = {"state": "OPEN", "isInMergeQueue": True, "mergeStateStatus": "CLEAN", "autoMergeRequest": None}

    def test_a_hold_label_set_right_before_the_enqueue_takes_the_entry_back(self):
        # The run of that label can look at the queue before the entry exists.
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=[{"type": "merge_queue"}],
                                                   readback=self.QUEUED, late=("dependencies", label))
                self.assertEqual((code, merges), (0, [merge_call(1), "dequeue"]), output)
                self.assertIn(f"::notice::Held by {label}, set while this job ran. It was removed from the merge "
                              "queue.", output)
                self.assertNotIn("was found to take back", output)

    def test_a_hold_label_set_right_before_the_request_is_armed_clears_it(self):
        disable = "pr merge --disable-auto https://github.com/lufox-digital/example/pull/1 after poll "
        # Armed on purpose, or by a direct merge call that GitHub holds for something else.
        for settings, calls in ((self.NATIVE, [merge_call(0, "--auto --merge"), disable + "0"]),
                                ({}, [merge_call(1), disable + "1"])):
            with self.subTest(calls=calls):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], late=("deps-major",),
                                                   readback=PR_585, **settings)
                self.assertEqual((code, merges), (0, calls), output)
                self.assertIn("::notice::Held by deps-major, set while this job ran. The armed auto-merge request "
                              "was cleared.", output)
                self.assertNotIn("was found to take back", output)

    def test_an_entry_that_is_visible_only_later_is_taken_back(self):
        settings = {"rules": [{"type": "merge_queue"}], "readback": self.QUEUED, "late": ("deps-major",)}
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], queue_lag=3, **settings)
        self.assertEqual((code, merges), (0, [merge_call(1), "dequeue"]), output)
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], queue_lag=4, **settings)
        self.assertEqual((code, merges), (0, [merge_call(1)]), output)
        self.assertIn("::warning::Held by deps-major, set while this job ran. No queue entry and no auto-merge "
                      "request was found to take back", output)

    def test_a_late_label_on_a_pull_request_that_merged_is_a_warning(self):
        # gh merges directly when nothing is left to wait for, also with --auto.
        for settings, calls in (({}, [merge_call(1)]), (self.NATIVE, [merge_call(0, "--auto --merge")])):
            with self.subTest(calls=calls):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], late=("deps-major",), **settings)
                self.assertEqual((code, merges), (0, calls), output)
                self.assertIn("::warning::Held by deps-major, set while this job ran, but the pull request has "
                              "merged already.", output)

    def test_an_entry_that_cannot_be_taken_back_is_a_warning(self):
        for fail, text in (("dequeue", "Removing it from the merge queue failed, so it may still be queued."),
                           ("queue", "The merge queue could not be read, so it may still be queued.")):
            with self.subTest(fail=fail):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=[{"type": "merge_queue"}],
                                                   readback=self.QUEUED, late=("deps-major",), fail=(fail,))
                self.assertEqual(code, 0, output)
                self.assertIn(f"::warning::Held by deps-major, set while this job ran. {text}", output)

    def test_labels_that_cannot_be_read_after_the_merge_call_are_reported(self):
        settings = {"rules": [{"type": "merge_queue"}], "readback": self.QUEUED, "late": ("deps-major",)}
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], late_fails=4, **settings)
        self.assertEqual((code, merges), (0, [merge_call(1)]), output)
        self.assertIn("::warning::Could not read the labels after the merge call.", output)
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], late_fails=3, **settings)
        self.assertEqual((code, merges), (0, [merge_call(1), "dequeue"]), output)

    def test_a_failed_read_back_does_not_skip_the_labels(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=[{"type": "merge_queue"}],
                                           readback=self.QUEUED, fail=("readback",), late=("deps-major",))
        self.assertEqual((code, merges), (0, [merge_call(1), "dequeue"]), output)

    def test_without_a_late_label_nothing_is_taken_back(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], rules=[{"type": "merge_queue"}],
                                           readback=self.QUEUED, late=("dependencies",))
        self.assertEqual((code, merges), (0, [merge_call(1)]), output)
        self.assertNotIn("Held by", output)

    def test_a_hold_label_set_during_the_wait_stops_the_merge(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], labels=("dependencies", label))
                self.assertEqual((code, merges, polls), (0, [], 1), output)
                self.assertIn("A hold label was set while this job ran", output)

    def test_unreadable_labels_stop_the_merge(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], fail=("labels",))
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("::warning::Could not read the labels before the merge", output)

    def test_a_hold_label_stops_the_native_request_too(self):
        native = {"rules": [{"type": "required_status_checks"}],
                  "repo": {"allow_merge_commit": True, "allow_auto_merge": True}}
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], **native)
        self.assertEqual((code, polls), (0, 0), output)
        self.assertEqual(merges, [merge_call(0, "--auto --merge")])
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], labels=("deps-major",), **native)
        self.assertEqual((code, merges, polls), (0, [], 0), output)

    NATIVE = {"rules": [{"type": "required_status_checks"}],
              "repo": {"allow_merge_commit": True, "allow_auto_merge": True}}

    def assert_moved(self, output):
        self.assertIn(f"::notice::The pull request moved from {HEAD} to {PUSHED}", output)

    def test_a_commit_pushed_during_the_wait_is_not_merged(self):
        # The checks of the pushed commit are green too, but this run approved another one.
        for rules in (None, [{"type": "merge_queue"}]):
            with self.subTest(rules=rules):
                code, output, merges, polls = gate(
                    [at(HEAD, load("t3x-nr-llm-1197")), at(PUSHED, load("t3x-nr-vault-478"))],
                    rules=rules, head_after=(1, PUSHED))
                self.assertEqual((code, merges), (0, []), output)
                self.assert_moved(output)

    def test_a_push_after_the_last_check_read_is_refused_by_the_merge_call(self):
        # The head is readable as the old one until the merge call: only --match-head-commit stops it.
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], head=PUSHED, fail=("head",))
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("Merge was refused", output)

    def test_a_request_is_armed_only_for_the_head_of_the_event(self):
        # The refusal leads to the check loop, which must not merge the pushed commit either.
        code, output, merges, polls = gate([at(PUSHED, load("t3x-nr-vault-478"))], head=PUSHED,
                                           fail=("head",), **self.NATIVE)
        self.assertEqual((code, merges), (0, []), output)
        self.assertIn("Native auto-merge was refused", output)

    def test_a_moved_head_keeps_the_request_the_newer_run_armed(self):
        for settings in ({}, self.NATIVE, {"rules": [{"type": "merge_queue"}]}):
            with self.subTest(settings=settings):
                code, output, merges, polls = gate([at(PUSHED, load("t3x-nr-vault-478"))], head=PUSHED,
                                                   armed=True, **settings)
                self.assertEqual((code, merges, polls), (0, [], 0), output)
                self.assert_moved(output)

    def test_a_request_armed_for_the_same_head_is_still_cleared(self):
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], armed=True)
        self.assertEqual(merges, ["pr merge --disable-auto https://github.com/lufox-digital/example/pull/1 after poll 0", merge_call(1)], output)

    def test_checks_of_another_commit_are_read_again(self):
        # The check list can lag behind a push; the head itself is the one of the event.
        green = load("t3x-nr-vault-478")
        for first in (at(PUSHED, green), at(HEAD, green) + at(PUSHED, green), at(None, green)):
            with self.subTest(pages=len(first)):
                code, output, merges, polls = gate([first, at(HEAD, green)])
                self.assertEqual((code, merges), (0, [merge_call(2)]), output)

    def test_an_unreadable_head_does_not_stop_a_merge_that_names_it(self):
        # It does stop the clearing, which names no commit and could hit the request of a newer run.
        for armed in (False, True):
            with self.subTest(armed=armed):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], fail=("head",), armed=armed)
                self.assertEqual((code, merges), (0, [merge_call(1)]), output)
        code, output, merges, polls = gate([load("t3x-nr-vault-478")], fail=("head",), armed=True, **self.NATIVE)
        self.assertEqual((code, merges), (0, [merge_call(0, "--auto --merge")]), output)

    def test_a_head_that_is_read_late_is_not_taken_for_a_moved_one(self):
        for reads in (["", PUSHED, "", HEAD], [PUSHED, PUSHED, PUSHED, HEAD]):
            with self.subTest(reads=reads):
                code, output, merges, polls = gate([load("t3x-nr-vault-478")], head_reads=reads)
                self.assertEqual((code, merges), (0, [merge_call(1)]), output)

    QUEUE = [{"type": "merge_queue"}, {"type": "required_status_checks"}]
    DISABLE = "pr merge --disable-auto https://github.com/lufox-digital/example/pull/1 after poll 0"

    def test_a_renovate_pull_request_on_a_merge_queue_is_left_to_the_central_job(self):
        # Pending, failed or green: nothing is polled, enqueued or armed.
        self.assertEqual(yq(STEP + " | .env.PR_AUTHOR").strip(), "${{ github.event.pull_request.user.login }}")
        for checks in ("t3x-nr-llm-1197", "t3x-contexts-221", "t3x-nr-vault-478"):
            for repo in (None, self.NATIVE["repo"]):
                with self.subTest(checks=checks, repo=repo):
                    code, output, merges, polls = gate([load(checks)], rules=self.QUEUE, repo=repo,
                                                       author="renovate[bot]")
                    self.assertEqual((code, merges, polls), (0, [], 0), output)
                    self.assertIn("::notice::Approved. central-merge-queue.yml of lufox-digital/.github enqueues it "
                                  "once every check is green.", output)

    def test_the_request_renovate_armed_is_cleared_before_the_run_ends(self):
        # GitHub would enqueue it on the required checks alone.
        code, output, merges, polls = gate([load("t3x-contexts-221")], rules=self.QUEUE, armed=True,
                                           author="renovate[bot]")
        self.assertEqual((code, merges, polls), (0, [self.DISABLE], 0), output)
        self.assertIn("::notice::Approved. central-merge-queue.yml", output)
        code, output, merges, polls = gate([load("t3x-contexts-221")], rules=self.QUEUE, armed=True,
                                           author="renovate[bot]", fail=("disable",))
        self.assertEqual((code, merges, polls), (0, [self.DISABLE], 0), output)
        self.assertIn("Auto-merge request could not be cleared", output)
        self.assertNotIn("central-merge-queue.yml", output)

    def test_what_the_central_job_does_not_enqueue_is_still_waited_for(self):
        renovate = {"author": "renovate[bot]", "rules": self.QUEUE}
        for name, settings in (
                ("Dependabot", {**renovate, "author": "dependabot[bot]"}),
                ("another organisation", {**renovate, "owner": "example"}),
                ("no merge queue", {**renovate, "rules": [{"type": "required_status_checks"}]}),
                ("unreadable rules", {**renovate, "fail": ("rules",)}),
                ("unreadable head", {**renovate, "fail": ("head",)}),
                ("unreadable auto-merge request", {**renovate, "fail": ("armed",)})):
            with self.subTest(name):
                code, output, merges, polls = gate([load("t3x-nr-llm-1197"), load("t3x-nr-vault-478")], **settings)
                self.assertEqual((code, merges, polls), (0, [merge_call(2)], 2), output)
                self.assertNotIn("central-merge-queue.yml", output)

    # GET repos/lufox-digital/t3x-lf-be-email-confirm/branches/main without a
    # token on 2026-12-25, reduced to the keys around the required checks.
    CLASSIC = {"name": "main", "protected": True, "protection": {
        "enabled": True, "required_status_checks": {
            "enforcement_level": "non_admins", "contexts": ["ci / All CI checks"],
            "checks": [{"context": "ci / All CI checks", "app_id": 15368}]}}}

    def test_checks_required_by_classic_protection_leave_the_wait_to_github(self):
        code, output, merges, polls = gate([load("t3x-nr-llm-1197")], repo=self.NATIVE["repo"],
                                           branch=self.CLASSIC)
        self.assertEqual((code, merges, polls), (0, [merge_call(0, "--auto --merge")], 0), output)
        self.assertIn("has required status checks - letting GitHub hold the merge", output)

    def test_a_release_age_that_passed_or_does_not_apply_is_left_to_github(self):
        for age in ("success", None):
            with self.subTest(age=age):
                code, output, merges, polls = gate([load("t3x-nr-llm-1197")], age=age, **self.NATIVE)
                self.assertEqual((code, merges, polls), (0, [merge_call(0, "--auto --merge")], 0), output)

    def test_a_release_age_not_known_to_have_passed_is_waited_for(self):
        # lufox-digital/maint#111 merged three seconds after it was opened,
        # with this status pending: GitHub waits for required checks only.
        # t3x-nr-llm-1197 is all green but for the same pending status.
        waiting, green = load("t3x-nr-llm-1197"), load("t3x-nr-vault-478")
        for name, settings in (("pending", {"age": "pending"}), ("failure", {"age": "failure"}),
                               ("unreadable", {"fail": ("age",)})):
            for branch in (None, self.CLASSIC):
                native = self.NATIVE if branch is None else {"repo": self.NATIVE["repo"], "branch": branch}
                with self.subTest(name, classic=branch is not None):
                    code, output, merges, polls = gate([waiting, green], **native, **settings)
                    self.assertEqual((code, merges, polls), (0, [merge_call(2)], 2), output)
                    self.assertIn("::notice::renovate/stability-days is", output)
                    self.assertNotIn("No required status checks", output)
                    code, output, merges, polls = gate([waiting], **native, **settings)
                    self.assertEqual((code, merges), (0, []), output)
                    self.assertIn("approved, not merged", output)

    def test_a_release_age_that_renovate_reports_late_is_seen(self):
        code, output, merges, polls = gate([load("t3x-nr-llm-1197")], age="pending", age_lag=1,
                                           author="renovate[bot]", **self.NATIVE)
        self.assertEqual((code, merges), (0, []), output)
        code, output, merges, polls = gate([load("t3x-nr-llm-1197")], author="renovate[bot]", **self.NATIVE)
        self.assertEqual((code, merges, polls), (0, [merge_call(0, "--auto --merge")], 0), output)

    def test_a_request_renovate_armed_is_cleared_while_the_release_age_is_pending(self):
        code, output, merges, polls = gate([load("t3x-nr-llm-1197")], armed=True, age="pending", **self.NATIVE)
        self.assertEqual((code, merges), (0, [self.DISABLE]), output)

    def test_without_a_provable_classic_check_the_job_waits_itself(self):
        # Pending first, green second: only the second list may merge.
        polls_in = [load("t3x-nr-llm-1197"), load("t3x-nr-vault-478")]
        for name, settings in (
                ("no protection", {}),
                ("protection without checks", {"branch": {"protection": {"enabled": True}}}),
                ("unreadable branch", {"branch": self.CLASSIC, "fail": ("branch",)}),
                ("unreadable rules", {"branch": self.CLASSIC, "fail": ("rules",)}),
                ("auto-merge off", {"branch": self.CLASSIC, "repo": None}),
                ("merge queue", {"branch": self.CLASSIC, "rules": [{"type": "merge_queue"}]})):
            with self.subTest(name):
                code, output, merges, polls = gate(polls_in, **{"repo": self.NATIVE["repo"], **settings})
                self.assertEqual((code, merges[0], polls), (0, merge_call(2), 2), output)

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
        self.assertEqual(merges, [merge_call(1),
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


if __name__ == "__main__":
    unittest.main()
