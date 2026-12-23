"""Evaluate the job and step conditions of auto-merge-deps.yml.

The two `if:` expressions are read from the workflow with yq and evaluated
with a small translation to Python, the same subset that
.github/actions/dependency-merge-controller/test_metadata_events.py evaluates
for its own workflow. The cases pin who may get a pull request approved and
merged: Renovate and Dependabot as before, and the netresearch-project-bot App
for its template-sync branches only.

The "Read hold labels" step is run from the workflow text with `gh` replaced
by a stub, as scripts/test_auto_merge_deps_checks.py runs the merge step. Its
cases pin that a hold label added after the event, or a label read that fails,
stops the approval and the merge.

MergeTokenTest pins which secrets the merge token is minted from: the
caller's merge-app-* secrets, or on this repository's own pull_request_target
run the org App's.
"""

import ast
import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/auto-merge-deps.yml"
REPO = "lufox-digital/example-skill"
SYNC_BOT = "netresearch-project-bot[bot]"
# The commit of the event, and one pushed after it.
HEAD, PUSHED = "a" * 40, "b" * 40


def expression(path: str) -> str:
    return subprocess.run(["yq", "-r", path, str(WORKFLOW)], check=True,
                          capture_output=True, text=True).stdout.strip()


JOB_IF = expression('.jobs.auto-merge.if')
STEP_IF = expression('.jobs.auto-merge.steps[] | select(.name == "Enable auto-merge") | .if')
APPROVE_STEP = '.jobs.auto-merge.steps[] | select(.name == "Approve PR")'
LABELS_STEP = '.jobs.auto-merge.steps[] | select(.name == "Read hold labels")'
PROCEED = "steps.labels.outputs.proceed == 'true'"
APP_CONFIGURED = expression('.jobs.auto-merge.env.MERGE_APP_CONFIGURED')
MINT_APP_ID = expression('.jobs.auto-merge.steps[] | select(.name == "Mint merge token") | .with.app-id')
MINT_KEY = expression('.jobs.auto-merge.steps[] | select(.name == "Mint merge token") | .with.private-key')



def evaluate(text: str, context: dict) -> bool:
    return bool(value(text, context))


def value(text: str, context: dict):
    """The value of an expression; `||` and `&&` return an operand, as in GitHub."""
    text = " ".join(text.split())
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    # labels.*.name, the one object filter the two expressions use.
    text = re.sub(r"([\w.]+)\.labels\.\*\.name", r"label_names(\1)", text)
    text = text.replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"!(?!=)", " not ", text)
    # Hyphenated names outside the quoted strings.
    for name in ("update-type", "package-ecosystem", "safe-updates-only",
                 "merge-app-id", "merge-app-private-key"):
        text = text.replace(f".{name}", "." + name.replace("-", "_"))
    return walk(ast.parse(text.strip(), mode="eval").body, context)


FUNCTIONS = {
    "contains": lambda seq, item: item in seq,
    "startsWith": lambda value, prefix: isinstance(value, str) and value.startswith(prefix),
    "label_names": lambda pr: [label["name"] for label in pr.get("labels", [])],
}


def walk(node: ast.AST, context: dict):
    """Evaluate the boolean subset GitHub expressions use here, nothing else."""
    if isinstance(node, ast.BoolOp):
        # The first operand that decides the result, like GitHub's && and ||.
        for operand in node.values:
            result = walk(operand, context)
            if bool(result) != isinstance(node.op, ast.And):
                return result
        return result
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not walk(node.operand, context)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = walk(node.left, context), walk(node.comparators[0], context)
        if isinstance(node.ops[0], ast.Eq):
            return left == right
        if isinstance(node.ops[0], ast.NotEq):
            return left != right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return FUNCTIONS[node.func.id](*(walk(a, context) for a in node.args))
    if isinstance(node, ast.Attribute):
        value = walk(node.value, context)
        return value.get(node.attr, "") if isinstance(value, dict) else ""
    if isinstance(node, ast.Name):
        return context.get(node.id, "")
    if isinstance(node, ast.Constant):
        return node.value
    raise ValueError(f"unsupported expression node: {ast.dump(node)}")


def context(author: str, actor: str, ref: str, head_repo: str = REPO, labels=(),
            safe_only: bool = False, update_type: str = "", proceed=True,
            action: str = "synchronize", armed: bool = False) -> dict:
    labels_step = {} if proceed is None else {"outputs": {"proceed": "true" if proceed else "false"}}
    return {
        "null": None,
        "github": {"repository": REPO, "actor": actor,
                   "event": {"action": action, "pull_request": {
                       "auto_merge": {"merge_method": "merge"} if armed else None,
                       "user": {"login": author},
                       "head": {"ref": ref, "repo": {"full_name": head_repo}},
                       "labels": [{"name": n} for n in labels]}}},
        "inputs": {"safe_updates_only": safe_only},
        "steps": {"labels": labels_step,
                  "metadata": {"outputs": {"update_type": update_type,
                                           "package_ecosystem": ""}}},
    }


class JobConditionTest(unittest.TestCase):
    def runs(self, **kw) -> bool:
        return evaluate(JOB_IF, context(**kw))

    def test_renovate_still_qualifies(self):
        self.assertTrue(self.runs(author="renovate[bot]", actor="renovate[bot]", ref="renovate/x"))

    def test_human_actor_on_a_renovate_branch_does_not(self):
        self.assertFalse(self.runs(author="renovate[bot]", actor="someone", ref="renovate/x"))

    def test_sync_bot_on_its_sync_branch_qualifies(self):
        self.assertTrue(self.runs(author=SYNC_BOT, actor=SYNC_BOT, ref="sync/template-skill"))

    def test_sync_bot_on_another_branch_does_not(self):
        # The App also opens translation updates; those are not template syncs.
        self.assertFalse(self.runs(author=SYNC_BOT, actor=SYNC_BOT, ref="l10n_crowdin_translations"))

    def test_human_push_to_the_sync_branch_does_not(self):
        self.assertFalse(self.runs(author=SYNC_BOT, actor="someone", ref="sync/template-skill"))

    def test_human_pull_request_from_a_sync_named_branch_does_not(self):
        self.assertFalse(self.runs(author="someone", actor="someone", ref="sync/template-skill"))

    def test_bot_push_to_a_pull_request_a_person_opened_does_not(self):
        # A person opens a pull request from the bot's sync branch, and the
        # next sync pushes to it: the actor is the bot, the author is not.
        self.assertFalse(self.runs(author="someone", actor=SYNC_BOT, ref="sync/template-skill"))

    def test_sync_branch_from_another_repository_does_not(self):
        self.assertFalse(self.runs(author=SYNC_BOT, actor=SYNC_BOT, ref="sync/template-skill",
                                   head_repo="someone/example-skill"))

    def test_a_held_pull_request_runs_only_when_something_may_merge_it(self):
        # Whoever caused the event: the run can only clear (LabelStepTest).
        for label in ("deps-no-automerge", "deps-major"):
            for actor in ("renovate[bot]", "someone"):
                held = {"author": "renovate[bot]", "actor": actor, "ref": "renovate/x", "labels": [label]}
                with self.subTest(label=label, actor=actor):
                    self.assertTrue(self.runs(**held, armed=True))
                    self.assertTrue(self.runs(**held, armed=True, action="auto_merge_enabled"))
                    self.assertTrue(self.runs(**held, action="labeled"))
                    self.assertFalse(self.runs(**held))

    def test_a_label_or_an_armed_request_alone_starts_no_approval(self):
        for action in ("labeled", "auto_merge_enabled"):
            with self.subTest(action=action):
                self.assertFalse(self.runs(author="renovate[bot]", actor="renovate[bot]", ref="renovate/x",
                                           action=action, armed=True, labels=["dependencies"]))

    def test_the_self_trigger_covers_a_late_label_and_a_late_request(self):
        types = json.loads(subprocess.run(["yq", "-o=json", ".on.pull_request_target.types", str(WORKFLOW)],
                                          check=True, capture_output=True, text=True).stdout)
        self.assertEqual(types, ["opened", "synchronize", "reopened", "labeled", "auto_merge_enabled"])

    def test_no_automerge_label_stops_a_sync_pull_request(self):
        self.assertFalse(self.runs(author=SYNC_BOT, actor=SYNC_BOT, ref="sync/template-skill",
                                   labels=["deps-no-automerge"]))


class MergeStepConditionTest(unittest.TestCase):
    def merges(self, **kw) -> bool:
        return evaluate(STEP_IF, context(**kw))

    def test_sync_pull_request_is_never_merged_here(self):
        # The job approves it; the sync job merges it after reading its labels
        # and head again.
        for safe_only in (True, False):
            self.assertFalse(self.merges(author=SYNC_BOT, actor=SYNC_BOT,
                                         ref="sync/template-skill", safe_only=safe_only))

    def test_renovate_still_merges_without_safe_updates_only(self):
        self.assertTrue(self.merges(author="renovate[bot]", actor="renovate[bot]",
                                    ref="renovate/x", safe_only=False))

    def test_dependabot_major_is_still_left_under_safe_updates_only(self):
        self.assertFalse(self.merges(author="dependabot[bot]", actor="dependabot[bot]",
                                     ref="dependabot/x", safe_only=True,
                                     update_type="version-update:semver-major"))

    def test_dependabot_minor_still_merges_under_safe_updates_only(self):
        self.assertTrue(self.merges(author="dependabot[bot]", actor="dependabot[bot]",
                                    ref="dependabot/x", safe_only=True,
                                    update_type="version-update:semver-minor"))

    def test_live_hold_label_or_unread_labels_stop_the_merge(self):
        # "false" is a hold label or a failed read; None is a run of the
        # label step that wrote nothing. Both must stop it.
        for proceed in (False, None):
            with self.subTest(proceed=proceed):
                self.assertFalse(self.merges(author="renovate[bot]", actor="renovate[bot]",
                                             ref="renovate/x", proceed=proceed))


def top_level_or(text: str) -> bool:
    """Whether `||` occurs outside parentheses, where it would bypass a leading conjunct."""
    depth = 0
    for i, char in enumerate(text):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0 and text.startswith("||", i):
            return True
    return False


class LabelGateTest(unittest.TestCase):
    def test_every_step_after_the_label_read_requires_it(self):
        names = json.loads(subprocess.run(
            ["yq", "-o=json", "[.jobs.auto-merge.steps[].name]", str(WORKFLOW)],
            check=True, capture_output=True, text=True).stdout)
        later = names[names.index("Read hold labels") + 1:]
        self.assertIn("Approve PR", later)
        self.assertIn("Enable auto-merge", later)
        for name in later:
            condition = " ".join(expression(
                f'.jobs.auto-merge.steps[] | select(.name == "{name}") | .if').split())
            with self.subTest(step=name):
                self.assertTrue(condition.startswith(PROCEED + " &&") or condition == PROCEED,
                                condition)
                self.assertFalse(top_level_or(condition), condition)

    def test_label_step_runs_before_the_approval(self):
        names = expression("[.jobs.auto-merge.steps[].name] | join(\"\\n\")").splitlines()
        self.assertLess(names.index("Read hold labels"), names.index("Approve PR"))
        self.assertEqual(expression(LABELS_STEP + " | .id"), "labels")
        self.assertEqual(expression(LABELS_STEP + " | .if"), "null")


GH_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
d="$STUB_DIR"
echo "$*" >> "$d/calls"
case "$*" in
  "pr view "*" --json headRefOid --jq .headRefOid")
    [ ! -e "$d/head.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    answer=$(head -n 1 "$d/stale"); sed -i 1d "$d/stale"
    echo "${answer:-$(cat "$d/head")}" ;;
  "api --silent --method POST repos/"*"/pulls/1/reviews "*) ;;
  "pr view "*" --json labels,autoMergeRequest,headRefOid")
    [ ! -e "$d/view.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    cat "$d/view.json" ;;
  "pr merge --disable-auto "*)
    # gh refuses this for a pull request in the merge queue.
    ! grep -q '"isInMergeQueue": true' "$d/queue.json" || exit 1
    [ ! -e "$d/disable.fail" ] || exit 1 ;;
  "api graphql "*dequeuePullRequest*)
    [ ! -e "$d/dequeue.fail" ] || exit 1
    sed -i 's/"isInMergeQueue": true/"isInMergeQueue": false/' "$d/queue.json" ;;
  "api graphql "*isInMergeQueue*)
    [ ! -e "$d/queue.fail" ] || exit 1
    prog=""; prev=""
    for a in "$@"; do [ "$prev" = "--jq" ] && prog="$a"; prev="$a"; done
    jq -r "$prog" "$d/queue.json" ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""


class LabelStepTest(unittest.TestCase):
    """Run the shipped "Read hold labels" script with a stubbed `gh`."""

    URL = "https://github.com/lufox-digital/example/pull/1"

    def run_step(self, view=None, fail=False, disable_fails=False, held_in_event=False,
                 queued=False, dequeue_fails=False, queue_fails=False, head=HEAD, head_fails=False,
                 stale_reads=0, step=LABELS_STEP):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text(GH_STUB)
            gh.chmod(0o755)
            (bin_dir / "sleep").write_text("#!/bin/sh\n")
            (bin_dir / "sleep").chmod(0o755)
            (tmp / "head").write_text(head + "\n")
            (tmp / "stale").write_text(f"{PUSHED}\n" * stale_reads)
            if head_fails:
                (tmp / "head.fail").touch()
            if fail:
                (tmp / "view.fail").touch()
            if disable_fails:
                (tmp / "disable.fail").touch()
            if queue_fails:
                (tmp / "queue.fail").touch()
            if dequeue_fails:
                (tmp / "dequeue.fail").touch()
            (tmp / "queue.json").write_text(json.dumps(
                {"data": {"resource": {"id": "PR_1", "isInMergeQueue": queued}}}))
            (tmp / "view.json").write_text(view if isinstance(view, str) else json.dumps(view))
            output = tmp / "output"
            output.touch()
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_DIR": str(tmp),
                   "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(tmp), "PR_URL": self.URL,
                   "HEAD_SHA": HEAD, "REPO": "lufox-digital/example", "PR_NUMBER": "1",
                   "HELD_IN_EVENT": "true" if held_in_event else "false",
                   "QUEUE_QUERY": expression(LABELS_STEP + " | .env.QUEUE_QUERY"),
                   "DEQUEUE_MUTATION": expression(LABELS_STEP + " | .env.DEQUEUE_MUTATION"),
                   "HOLD_SELECT": expression(LABELS_STEP + " | .env.HOLD_SELECT")}
            script = expression(step + " | .run")
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
            return result, output.read_text().splitlines(), calls

    @staticmethod
    def pr(*labels, armed=False, head=HEAD):
        return {"headRefOid": head, "labels": [{"id": "x", "name": n, "description": "", "color": "ededed"} for n in labels],
                "autoMergeRequest": {"enabledAt": "2026-12-15T00:00:00Z"} if armed else None}

    def assert_stopped(self, result, output):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(output, ["proceed=false"])

    def test_no_label_proceeds(self):
        for view in (self.pr(), self.pr("dependencies", "renovate")):
            with self.subTest(view=view):
                result, output, calls = self.run_step(view)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, ["proceed=true"])
                self.assertEqual(calls, [f"pr view {self.URL} --json labels,autoMergeRequest,headRefOid"])

    def test_each_hold_label_stops_without_touching_an_unarmed_request(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                result, output, calls = self.run_step(self.pr("dependencies", label))
                self.assert_stopped(result, output)
                self.assertIn(f"::notice::Held by {label}", result.stdout)
                self.assertFalse([c for c in calls if "disable-auto" in c or "dequeue" in c], calls)

    def test_a_run_admitted_for_a_hold_label_never_approves(self):
        # Such a run has no check of the actor, so a label removed before this
        # step reads it must not turn the run into an approval.
        result, output, calls = self.run_step(self.pr("dependencies"), held_in_event=True)
        self.assert_stopped(result, output)
        self.assertIn("removed after the event", result.stdout)

    def test_the_event_labels_reach_the_step(self):
        held = expression(LABELS_STEP + " | .env.HELD_IN_EVENT")
        for labels, expected in ((["deps-major"], True), (["deps-no-automerge"], True), (["dependencies"], False)):
            with self.subTest(labels=labels):
                self.assertIs(value(held, context(author="x", actor="x", ref="x", labels=labels)), expected)

    def test_a_commit_pushed_after_the_event_is_not_approved(self):
        # A person can push to a bot's branch before this step runs; the actor check saw the bot's push.
        result, output, calls = self.run_step(self.pr(head=PUSHED), head=PUSHED)
        self.assert_stopped(result, output)
        self.assertIn(f"::notice::The head is {PUSHED} and not {HEAD} of the event", result.stdout)

    def test_a_head_that_lags_behind_the_event_is_read_again(self):
        for reads in (0, 1, 2):
            with self.subTest(reads=reads):
                result, output, calls = self.run_step(self.pr(head=PUSHED), stale_reads=reads)
                self.assertEqual((output, len(calls)), (["proceed=true"], 2 + reads), result.stdout)
        result, output, calls = self.run_step(self.pr(head=PUSHED), stale_reads=3)
        self.assert_stopped(result, output)

    def test_a_head_that_cannot_be_read_stops(self):
        for head in ("", None):
            with self.subTest(head=head):
                result, output, calls = self.run_step(self.pr(head=head), head_fails=True)
                self.assert_stopped(result, output)
                self.assertIn("The head is unreadable", result.stdout)

    def test_a_held_pull_request_is_cleared_whatever_its_head_is(self):
        result, output, calls = self.run_step(self.pr("deps-major", armed=True, head=PUSHED), head=PUSHED)
        self.assert_stopped(result, output)
        self.assertIn("The armed auto-merge request was cleared.", result.stdout)

    def test_the_approval_names_the_commit_of_the_event(self):
        result, output, calls = self.run_step(self.pr(), step=APPROVE_STEP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["api --silent --method POST repos/lufox-digital/example/pulls/1/reviews "
                                 f"-f event=APPROVE -f commit_id={HEAD}"])

    def test_every_step_takes_the_head_from_the_event(self):
        for name in ("Read hold labels", "Approve PR", "Enable auto-merge"):
            with self.subTest(step=name):
                self.assertEqual(expression(f'.jobs.auto-merge.steps[] | select(.name == "{name}") | .env.HEAD_SHA'),
                                 "${{ github.event.pull_request.head.sha }}")

    def test_a_held_pull_request_leaves_the_merge_queue(self):
        result, output, calls = self.run_step(self.pr("deps-major"), queued=True)
        self.assert_stopped(result, output)
        self.assertEqual(len([c for c in calls if "dequeuePullRequest" in c and "id=PR_1" in c]), 1, calls)
        self.assertIn("It was removed from the merge queue.", result.stdout)

    def test_a_pull_request_that_is_armed_and_queued_loses_both(self):
        result, output, calls = self.run_step(self.pr("deps-major", armed=True), queued=True)
        self.assert_stopped(result, output)
        self.assertIn("::notice::Held by deps-major - not approved, not merged. It was removed from the merge "
                      "queue. The armed auto-merge request was cleared.", result.stdout)

    def test_an_unreadable_queue_is_reported_and_the_request_still_cleared(self):
        result, output, calls = self.run_step(self.pr("deps-major", armed=True), queue_fails=True)
        self.assert_stopped(result, output)
        self.assertIn("::warning::Held by deps-major", result.stdout)
        self.assertIn("The merge queue could not be read, so it may still be queued. The armed auto-merge request "
                      "was cleared.", result.stdout)

    def test_a_failed_removal_from_the_queue_is_reported(self):
        result, output, calls = self.run_step(self.pr("deps-major"), queued=True, dequeue_fails=True)
        self.assert_stopped(result, output)
        self.assertIn("::warning::Held by deps-major", result.stdout)
        self.assertIn("may still be queued", result.stdout)

    def test_hold_label_clears_an_armed_request(self):
        result, output, calls = self.run_step(self.pr("deps-no-automerge", armed=True))
        self.assert_stopped(result, output)
        self.assertEqual([c for c in calls if c.startswith("pr merge")], [f"pr merge --disable-auto {self.URL}"])
        self.assertIn("The armed auto-merge request was cleared.", result.stdout)

    def test_failed_clearing_is_reported_and_still_stops(self):
        result, output, calls = self.run_step(self.pr("deps-major", armed=True), disable_fails=True)
        self.assert_stopped(result, output)
        self.assertIn("may still be armed", result.stdout)

    def test_failed_read_stops(self):
        result, output, calls = self.run_step(self.pr(), fail=True)
        self.assert_stopped(result, output)
        self.assertIn("::warning::Could not read the labels", result.stdout)
        self.assertEqual(len(calls), 1, calls)

    def test_answer_without_a_label_list_stops(self):
        for view in ("", "not json", "null", "{}", '{"labels": null}', '{"labels": "deps-major"}'):
            with self.subTest(view=view):
                result, output, calls = self.run_step(view)
                self.assert_stopped(result, output)
                self.assertIn("::warning::Could not read the labels", result.stdout)
                self.assertEqual(len(calls), 1, calls)


class MergeTokenTest(unittest.TestCase):
    """Which App the merge token comes from (#450, #679).

    Under workflow_call the caller passes merge-app-id and
    merge-app-private-key, and the org secrets are empty unless passed. On this
    repository's own pull_request_target run nobody passes anything, and the
    org secrets PROJECT_APP_ID and PROJECT_APP_PRIVATE_KEY are what is there.
    """

    def token(self, **secrets) -> tuple:
        ctx = {"secrets": secrets}
        return (value(APP_CONFIGURED, ctx), value(MINT_APP_ID, ctx), value(MINT_KEY, ctx))

    def test_self_trigger_mints_with_the_org_app(self):
        # A GITHUB_TOKEN queue entry starts no merge_group run, so lufox-digital/.github#679
        # sat AWAITING_CHECKS and held up everything behind it.
        self.assertEqual(self.token(PROJECT_APP_ID="org-id", PROJECT_APP_PRIVATE_KEY="org-key"),
                         (True, "org-id", "org-key"))

    def test_caller_secrets_win(self):
        self.assertEqual(self.token(merge_app_id="caller-id", merge_app_private_key="caller-key"),
                         (True, "caller-id", "caller-key"))

    def test_caller_secrets_win_over_inherited_org_secrets(self):
        self.assertEqual(self.token(merge_app_id="caller-id", merge_app_private_key="caller-key",
                                    PROJECT_APP_ID="org-id", PROJECT_APP_PRIVATE_KEY="org-key"),
                         (True, "caller-id", "caller-key"))

    def test_without_any_app_secret_the_merge_uses_github_token(self):
        self.assertIs(self.token()[0], False)

    def test_an_id_without_a_key_is_not_configured(self):
        self.assertIs(self.token(PROJECT_APP_ID="org-id")[0], False)
        self.assertIs(self.token(merge_app_id="caller-id")[0], False)


if __name__ == "__main__":
    unittest.main()
