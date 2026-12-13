"""Evaluate the job and step conditions of auto-merge-deps.yml.

The two `if:` expressions are read from the workflow with yq and evaluated
with a small translation to Python, the same subset that
.github/actions/dependency-merge-controller/test_metadata_events.py evaluates
for its own workflow. The cases pin who may get a pull request approved and
merged: Renovate and Dependabot as before, and the netresearch-project-bot App
for its template-sync branches only.
"""

import ast
import pathlib
import re
import subprocess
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



def evaluate(text: str, context: dict) -> bool:
    text = " ".join(text.split())
    # labels.*.name, the one object filter the two expressions use.
    text = re.sub(r"([\w.]+)\.labels\.\*\.name", r"label_names(\1)", text)
    text = text.replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"!(?!=)", " not ", text)
    # Hyphenated names outside the quoted strings.
    for name in ("update-type", "package-ecosystem", "safe-updates-only"):
        text = text.replace(f".{name}", "." + name.replace("-", "_"))
    return bool(walk(ast.parse(text.strip(), mode="eval").body, context))


FUNCTIONS = {
    "contains": lambda seq, item: item in seq,
    "startsWith": lambda value, prefix: isinstance(value, str) and value.startswith(prefix),
    "label_names": lambda pr: [label["name"] for label in pr.get("labels", [])],
}


def walk(node: ast.AST, context: dict):
    """Evaluate the boolean subset GitHub expressions use here, nothing else."""
    if isinstance(node, ast.BoolOp):
        values = (walk(v, context) for v in node.values)
        return all(values) if isinstance(node.op, ast.And) else any(values)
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
            safe_only: bool = False, update_type: str = "") -> dict:
    return {
        "github": {"repository": REPO, "actor": actor,
                   "event": {"pull_request": {
                       "user": {"login": author},
                       "head": {"ref": ref, "repo": {"full_name": head_repo}},
                       "labels": [{"name": n} for n in labels]}}},
        "inputs": {"safe_updates_only": safe_only},
        "steps": {"metadata": {"outputs": {"update_type": update_type,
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


if __name__ == "__main__":
    unittest.main()
