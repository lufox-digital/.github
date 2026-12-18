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


def expression(path: str) -> str:
    return subprocess.run(["yq", "-r", path, str(WORKFLOW)], check=True,
                          capture_output=True, text=True).stdout.strip()


JOB_IF = expression('.jobs.auto-merge.if')
STEP_IF = expression('.jobs.auto-merge.steps[] | select(.name == "Enable auto-merge") | .if')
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
    # A payload without a pull request (workflow_run) has no labels, not an error.
    "label_names": lambda pr: [label["name"] for label in pr.get("labels", [])] if isinstance(pr, dict) else [],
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
            safe_only: bool = False, update_type: str = "", proceed=True) -> dict:
    labels_step = {} if proceed is None else {"outputs": {"proceed": "true" if proceed else "false"}}
    return {
        "github": {"repository": REPO, "actor": actor,
                   "event": {"pull_request": {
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
  "pr view "*" --json labels,autoMergeRequest")
    [ ! -e "$d/view.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    cat "$d/view.json" ;;
  "pr merge --disable-auto "*) [ ! -e "$d/disable.fail" ] || exit 1 ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""


class LabelStepTest(unittest.TestCase):
    """Run the shipped "Read hold labels" script with a stubbed `gh`."""

    URL = "https://github.com/lufox-digital/example/pull/1"

    def run_step(self, view=None, fail=False, disable_fails=False, url=None, event="pull_request_target"):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text(GH_STUB)
            gh.chmod(0o755)
            sleep = bin_dir / "sleep"
            sleep.write_text("#!/bin/sh\n")
            sleep.chmod(0o755)
            if fail:
                (tmp / "view.fail").touch()
            if disable_fails:
                (tmp / "disable.fail").touch()
            (tmp / "view.json").write_text(view if isinstance(view, str) else json.dumps(view))
            output = tmp / "output"
            output.touch()
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_DIR": str(tmp),
                   "GITHUB_OUTPUT": str(output), "EVENT_NAME": event,
                   "PR_URL": self.URL if url is None else url,
                   "HOLD_SELECT": expression(LABELS_STEP + " | .env.HOLD_SELECT")}
            script = expression(LABELS_STEP + " | .run")
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
            return result, output.read_text().splitlines(), calls

    @staticmethod
    def pr(*labels, armed=False):
        return {"labels": [{"id": "x", "name": n, "description": "", "color": "ededed"} for n in labels],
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
                self.assertEqual(calls, [f"pr view {self.URL} --json labels,autoMergeRequest"])

    def test_each_hold_label_stops_without_touching_an_unarmed_request(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                result, output, calls = self.run_step(self.pr("dependencies", label))
                self.assert_stopped(result, output)
                self.assertIn(f"::notice::Labelled {label} after the event was raised", result.stdout)
                self.assertEqual(len(calls), 1, calls)

    def test_hold_label_clears_an_armed_request(self):
        result, output, calls = self.run_step(self.pr("deps-no-automerge", armed=True))
        self.assert_stopped(result, output)
        self.assertEqual(calls[1:], [f"pr merge --disable-auto {self.URL}"])
        self.assertIn("The armed auto-merge request was cleared.", result.stdout)

    def test_failed_clearing_is_reported_and_still_stops(self):
        result, output, calls = self.run_step(self.pr("deps-major", armed=True), disable_fails=True)
        self.assert_stopped(result, output)
        self.assertIn("may still be armed", result.stdout)

    def test_no_url_stops_without_a_call(self):
        # A wake-up run whose pull request could not be resolved has none.
        result, output, calls = self.run_step(self.pr(), url="")
        self.assert_stopped(result, output)
        self.assertEqual(calls, [])

    def test_a_wake_up_reads_the_labels_again_and_then_fails(self):
        result, output, calls = self.run_step(self.pr(), fail=True, event="workflow_run")
        self.assertEqual((result.returncode, output), (1, []), result.stdout + result.stderr)
        self.assertIn("::error::Could not read the labels of the pull request after 5 attempts", result.stdout)
        self.assertEqual(len(calls), 5, calls)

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


def wakeup_context(**kw) -> dict:
    """A run started by a completed check run: the payload holds no pull request."""
    run = {"conclusion": "success", "event": "pull_request", "actor": {"login": "renovate[bot]"},
           "head_branch": "renovate/x", "head_repository": {"full_name": REPO}}
    run.update(kw)
    return {"github": {"repository": REPO, "event_name": "workflow_run", "actor": "someone",
                       "event": {"workflow_run": run}},
            "inputs": {"safe_updates_only": False},
            "steps": {"labels": {"outputs": {"proceed": "true"}}, "metadata": {"outputs": {}}}}


class WakeupConditionTest(unittest.TestCase):
    """Which completed check runs start the job, and what the later steps do with them."""

    def starts(self, **kw) -> bool:
        return evaluate(JOB_IF, wakeup_context(**kw))

    def test_a_green_pull_request_run_on_a_renovate_branch_starts_it(self):
        self.assertTrue(self.starts())

    def test_a_run_that_did_not_succeed_does_not(self):
        for conclusion in ("failure", "cancelled", "timed_out", "action_required", "stale", None):
            with self.subTest(conclusion=conclusion):
                self.assertFalse(self.starts(conclusion=conclusion))

    def test_a_skipped_or_neutral_run_starts_it_because_the_job_reads_everything_again(self):
        # The last workflow of an update can end skipped or neutral; nothing
        # else would start the job. It enqueues only after the same checks.
        for conclusion in ("skipped", "neutral"):
            with self.subTest(conclusion=conclusion):
                self.assertTrue(self.starts(conclusion=conclusion))

    def test_only_a_run_of_a_pull_request_event_does(self):
        for event in ("push", "merge_group", "pull_request_target", "schedule", "workflow_dispatch"):
            with self.subTest(event=event):
                self.assertFalse(self.starts(event=event))

    def test_a_run_a_person_started_does_not(self):
        # The actor of the run that tested the head commit pushed it.
        self.assertFalse(self.starts(actor={"login": "someone"}))

    def test_dependabot_is_not_part_of_the_wake_up(self):
        # Its safe-updates-only decision needs the metadata of the pull request event.
        self.assertFalse(self.starts(actor={"login": "dependabot[bot]"}, head_branch="dependabot/x"))

    def test_another_branch_does_not(self):
        for branch in ("main", "feature/renovate/x", "dependabot/x", "sync/template-skill"):
            with self.subTest(branch=branch):
                self.assertFalse(self.starts(head_branch=branch))

    def test_a_fork_does_not(self):
        self.assertFalse(self.starts(head_repository={"full_name": "someone/example-skill"}))

    def test_the_pull_request_event_condition_is_the_old_one(self):
        # With another event name the old clause is not reachable.
        ctx = context(author="renovate[bot]", actor="renovate[bot]", ref="renovate/x")
        self.assertTrue(evaluate(JOB_IF, ctx))
        ctx["github"]["event_name"] = "workflow_run"
        self.assertFalse(evaluate(JOB_IF, ctx))

    def test_the_approval_carries_the_marker_that_a_wake_up_requires(self):
        command = expression('.jobs.auto-merge.steps[] | select(.name == "Approve PR") | .run')
        self.assertIn('--body "Approved by the auto-merge-deps workflow. $APPROVAL_MARKER"', command)
        self.assertEqual(expression(".jobs.auto-merge.env.APPROVAL_MARKER"), "<!-- auto-merge-deps:approval -->")
        self.assertIn("contains($marker)", expression(
            '.jobs.auto-merge.steps[] | select(.name == "Enable auto-merge") | .env.WAKEUP_SELECT'))

    def test_the_wake_up_never_approves_and_the_event_run_still_does(self):
        approve_if = expression('.jobs.auto-merge.steps[] | select(.name == "Approve PR") | .if')
        self.assertFalse(evaluate(approve_if, wakeup_context()))
        ctx = context(author="renovate[bot]", actor="renovate[bot]", ref="renovate/x")
        ctx["github"]["event_name"] = "pull_request_target"
        self.assertTrue(evaluate(approve_if, ctx))

    def test_the_wake_up_reaches_the_merge_step_with_every_input_setting(self):
        for safe_only in (True, False):
            with self.subTest(safe_only=safe_only):
                ctx = wakeup_context()
                ctx["inputs"]["safe_updates_only"] = safe_only
                self.assertTrue(evaluate(STEP_IF, ctx))

    def test_a_hold_label_or_unread_labels_stop_the_wake_up(self):
        for proceed in ("false", None):
            with self.subTest(proceed=proceed):
                ctx = wakeup_context()
                ctx["steps"]["labels"] = {} if proceed is None else {"outputs": {"proceed": proceed}}
                self.assertFalse(evaluate(STEP_IF, ctx))

    def test_each_wake_up_head_commit_has_one_group_and_other_events_a_group_each(self):
        concurrency = json.loads(expression(".jobs.auto-merge.concurrency | to_json"))
        self.assertEqual(concurrency["group"],
                         "auto-merge-deps-" + "$" + "{{ github.event.pull_request.head.sha || "
                         "github.event.workflow_run.head_sha || github.run_id }}")
        self.assertIs(concurrency["cancel-in-progress"], False)


class SelfTriggerTest(unittest.TestCase):
    """This repository's own wake-up trigger, and what keeps it from starting itself."""

    def test_the_self_trigger_names_renovate_branches_only(self):
        trigger = json.loads(expression(".on.workflow_run | to_json"))
        self.assertEqual(trigger["types"], ["completed"])
        self.assertEqual(trigger["branches"], ["renovate/**"])

    def test_the_self_trigger_names_every_workflow_of_this_repository_that_runs_on_pull_request(self):
        # The glob ['**'] is documented but not measured; the names are read from
        # .github/workflows, so a new pull_request workflow fails here until listed.
        import yaml
        workflows = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
        expected = set()
        for path in workflows.glob("*.yml"):
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            triggers = document.get(True, document.get("on")) or {}
            if "pull_request" in (triggers if isinstance(triggers, (dict, list)) else [triggers]):
                expected.add(document["name"])
        self.assertTrue(expected)
        trigger = json.loads(expression(".on.workflow_run | to_json"))
        self.assertEqual(sorted(trigger["workflows"]), sorted(expected))
        self.assertNotIn("**", trigger["workflows"])

    def test_a_wake_up_run_does_not_match_its_own_trigger(self):
        # A run started by workflow_run has the default branch as head_branch.
        self.assertNotRegex("main", fnmatch_regex("renovate/**"))
        self.assertTrue(re.fullmatch(fnmatch_regex("renovate/**"), "renovate/npm-x"))

    def test_the_job_condition_does_not_accept_its_own_event(self):
        for event in ("workflow_run", "pull_request_target"):
            with self.subTest(event=event):
                self.assertFalse(evaluate(JOB_IF, wakeup_context(event=event)))

    def test_the_wake_up_needs_no_new_permission_input_or_secret(self):
        self.assertEqual(json.loads(expression(".jobs.auto-merge.permissions | to_json")),
                         {"contents": "write", "pull-requests": "write"})
        self.assertEqual(sorted(json.loads(expression(".on.workflow_call.inputs | keys | to_json"))),
                         ["checks-timeout-minutes", "merge-strategy", "safe-updates-only"])
        self.assertEqual(sorted(json.loads(expression(".on.workflow_call.secrets | keys | to_json"))),
                         ["merge-app-id", "merge-app-private-key"])


def fnmatch_regex(pattern: str) -> str:
    """The branch filter's glob: ** crosses a slash, * does not."""
    return re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")


RESOLVE_STEP = '.jobs.auto-merge.steps[] | select(.name == "Resolve pull request")'
RESOLVE_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
d="$STUB_DIR"
echo "$*" >> "$d/calls"
case "$*" in
  "api repos/"*"/pulls/"*)
    n=$(cat "$d/pr.count" 2>/dev/null || echo 0); echo $((n + 1)) > "$d/pr.count"
    [ ! -e "$d/pr.fail" ] || { echo "HTTP 502" >&2; exit 1; }
    if [ -e "$d/pr.failn" ] && [ "$n" -lt "$(cat "$d/pr.failn")" ]; then echo "HTTP 502" >&2; exit 1; fi
    cat "$d/pr.json" ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
"""
SHA = "0123456789abcdef0123456789abcdef01234567"


def open_pull_request(**kw):
    pr = {"state": "open", "number": 7, "html_url": "https://github.com/lufox-digital/example-skill/pull/7",
          "head": {"sha": SHA, "ref": "renovate/x", "repo": {"full_name": REPO}},
          "base": {"ref": "main", "repo": {"full_name": REPO}}, "user": {"login": "renovate[bot]"}}
    for key, value in kw.items():
        node = pr
        *path, last = key.split("__")
        for part in path:
            node = node[part]
        node[last] = value
    return pr


class ResolveStepTest(unittest.TestCase):
    """Run the shipped "Resolve pull request" script with a stubbed gh."""

    def run_step(self, prs=None, pr=None, fail=False, head_sha=SHA, branch="renovate/x", fail_first=0):
        prs = [{"number": 7}] if prs is None else prs
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "bin").mkdir()
            gh = tmp / "bin" / "gh"
            gh.write_text(RESOLVE_STUB)
            gh.chmod(0o755)
            sleep = tmp / "bin" / "sleep"
            sleep.write_text("#!/bin/sh\n")
            sleep.chmod(0o755)
            (tmp / "pr.json").write_text(json.dumps(pr or open_pull_request()))
            if fail:
                (tmp / "pr.fail").touch()
            if fail_first:
                (tmp / "pr.failn").write_text(str(fail_first))
            output = tmp / "output"
            output.touch()
            env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "STUB_DIR": str(tmp),
                   "GITHUB_OUTPUT": str(output), "GH_TOKEN": "stub", "REPO": REPO,
                   "RUN_PRS": prs if isinstance(prs, str) else json.dumps(prs),
                   "RUN_HEAD_SHA": head_sha, "RUN_HEAD_BRANCH": branch,
                   "PR_SELECT": expression(RESOLVE_STEP + " | .env.PR_SELECT")}
            result = subprocess.run(["bash", "-c", expression(RESOLVE_STEP + " | .run")], env=env,
                                    capture_output=True, text=True)
            return result, output.read_text().splitlines()

    def assert_failed(self, outcome, error):
        result, output = outcome
        self.assertEqual((result.returncode, output), (1, []), result.stdout + result.stderr)
        self.assertIn(f"::error::Could not read {error} after 5 attempts", result.stdout)

    def assert_nothing(self, outcome, notice):
        result, output = outcome
        self.assertEqual((result.returncode, output), (0, []), result.stdout + result.stderr)
        self.assertIn(notice, result.stdout)

    def test_the_pull_request_of_the_run_is_found(self):
        result, output = self.run_step()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, ["url=https://github.com/lufox-digital/example-skill/pull/7", "number=7",
                                  "base=main"])

    def test_no_pull_request_or_several_are_not_guessed(self):
        self.assert_nothing(self.run_step(prs=[]), "belongs to 0 pull requests")
        self.assert_nothing(self.run_step(prs=[{"number": 7}, {"number": 8}]), "belongs to 2 pull requests")

    def test_an_unreadable_list_fails_and_an_odd_number_stops(self):
        self.assert_failed(self.run_step(prs="not a list"), "the pull request list of the event")
        self.assert_nothing(self.run_step(prs=[{"number": "7; id"}]), "not a number")

    def test_a_branch_that_moved_on_stops(self):
        self.assert_nothing(self.run_step(head_sha="f" * 40), "not an open Renovate pull request")

    def test_a_pull_request_that_is_not_open_stops(self):
        self.assert_nothing(self.run_step(pr=open_pull_request(state="closed")), "not an open Renovate")

    def test_a_pull_request_of_someone_else_stops(self):
        self.assert_nothing(self.run_step(pr=open_pull_request(user__login="someone")), "not an open Renovate")

    def test_a_fork_stops(self):
        self.assert_nothing(self.run_step(pr=open_pull_request(head__repo__full_name="someone/example-skill")),
                            "not an open Renovate")

    def test_another_branch_name_stops(self):
        self.assert_nothing(self.run_step(branch="renovate/y"), "not an open Renovate")

    def test_a_read_that_works_again_is_used(self):
        result, output = self.run_step(fail_first=3)[:2]
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("number=7", "\n".join(output))

    def test_a_failed_read_fails_the_job_after_the_attempts(self):
        outcome = self.run_step(fail=True)
        self.assert_failed(outcome, "pull request #7")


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
