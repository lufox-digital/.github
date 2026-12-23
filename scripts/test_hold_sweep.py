"""Run scripts/hold_sweep.py for real, with gh replaced by a stub that keeps the pull requests' state.

The stub answers the search from a list of pull requests, applies the two mutations to that
state and answers the read-back from it, so a case asserts what is left on the pull request.
"""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/hold_sweep.py"
WORKFLOW = ROOT / ".github/workflows/central-merge-queue.yml"
ORG = "lufox-digital"

GH_STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
d = pathlib.Path(os.environ["STUB_DIR"])
args = sys.argv[1:]
assert args[:2] == ["api", "graphql"], args
query = next(a[len("query="):] for a in args if a.startswith("query="))
fields = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in args if "=" in a and not a.startswith("query=")}
state = json.loads((d / "state.json").read_text())


def save(kind):
    (d / "state.json").write_text(json.dumps(state))
    with (d / "calls").open("a") as out:
        out.write(f"{kind} {fields.get('id', fields.get('q', ''))}\n")


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


if "search(" in query:
    assert "--paginate" in args and "--slurp" in args, args
    save("search")
    if state.get("search_fail"):
        fail("HTTP 502")
    half = (len(state["prs"]) + 1) // 2
    pages = [state["prs"][:half], state["prs"][half:]]
    print(json.dumps([{"data": {"search": {"issueCount": state.get("count", len(state["prs"])), "nodes": p}}}
                      for p in pages]))
    sys.exit(0)
pr = next(p for p in state["prs"] if p["id"] == fields["id"])
if "disablePullRequestAutoMerge" in query or "dequeuePullRequest" in query:
    kind = "disable" if "disablePullRequestAutoMerge" in query else "dequeue"
    if pr.get("merges_first"):
        pr["state"] = "MERGED"
        save(kind)
        fail("gh: Pull request is closed")
    if pr.get(kind + "_fail"):
        save(kind)
        fail("gh: Resource not accessible by integration")
    if not pr.get("ignored"):
        if kind == "disable":
            pr["autoMergeRequest"] = None
        else:
            pr["isInMergeQueue"] = False
    save(kind)
    print(json.dumps({"data": {}}))
else:
    save("read")
    if pr.get("read_fail"):
        fail("HTTP 502")
    print(json.dumps({"data": {"node": pr}}))
"""


def pull_request(number, *labels, armed=False, queued=False, **kw):
    return {"id": f"PR_{number}", "number": number, "state": "OPEN", "repository": {"nameWithOwner": f"{ORG}/example"},
            "labels": {"nodes": [{"name": n} for n in labels]}, "isInMergeQueue": queued,
            "autoMergeRequest": {"enabledBy": {"login": "renovate"}} if armed else None, **kw}


class HoldSweepTest(unittest.TestCase):
    def sweep(self, *prs, dry_run=False, minutes="2", **state):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            gh = tmp / "gh"
            gh.write_text(GH_STUB)
            gh.chmod(0o755)
            (tmp / "state.json").write_text(json.dumps({"prs": list(prs), **state}))
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "STUB_DIR": str(tmp),
                   "CENTRAL_QUEUE_ORG": ORG, "CENTRAL_QUEUE_RETRY_PAUSE": "0"}
            result = subprocess.run(["python3", str(SCRIPT), "--max-minutes", minutes] + (["--dry-run"] if dry_run else []),
                                    env=env, capture_output=True, text=True)
            calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
            self.after = {p["number"]: p for p in json.loads((tmp / "state.json").read_text())["prs"]}
            return result, calls

    def test_each_hold_label_clears_an_armed_request(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                result, _ = self.sweep(pull_request(1, "dependencies", label, armed=True))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIsNone(self.after[1]["autoMergeRequest"])
                self.assertIn(f"{ORG}/example#1: cleared the auto-merge request of renovate - hold label {label}",
                              result.stdout)

    def test_a_queued_pull_request_leaves_the_queue(self):
        result, calls = self.sweep(pull_request(1, "deps-no-automerge", queued=True))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.after[1]["isInMergeQueue"])
        self.assertEqual([c for c in calls if c.startswith("disable")], [])
        self.assertIn("removed it from the merge queue", result.stdout)

    def test_a_pull_request_that_is_armed_and_queued_loses_both(self):
        result, calls = self.sweep(pull_request(1, "deps-no-automerge", armed=True, queued=True))
        self.assertEqual([c.split()[0] for c in calls], ["search", "dequeue", "disable", "read"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(self.after[1]["autoMergeRequest"])
        self.assertFalse(self.after[1]["isInMergeQueue"])

    def test_a_failed_read_back_fails_the_run_and_the_rest_is_still_cleared(self):
        result, _ = self.sweep(pull_request(1, "deps-major", armed=True, read_fail=True),
                               pull_request(2, "deps-major", armed=True))
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::lufox-digital/example#1: could not be read back", result.stdout)
        self.assertIsNone(self.after[2]["autoMergeRequest"])

    def test_no_call_starts_after_the_deadline(self):
        result, calls = self.sweep(pull_request(1, "deps-major", armed=True), minutes="0")
        self.assertEqual((result.returncode, calls), (1, []), result.stderr)
        self.assertIn("::error::Could not list the held pull requests", result.stdout)

    def test_a_held_pull_request_that_is_neither_armed_nor_queued_is_left_alone(self):
        result, calls = self.sweep(pull_request(1, "deps-no-automerge"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("1 held pull request(s), 0 armed or queued", result.stdout)

    def test_a_stale_search_hit_without_the_label_is_left_alone(self):
        # The search index can lag behind a label that a person removed.
        result, calls = self.sweep(pull_request(1, "dependencies", armed=True, queued=True))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1, calls)
        self.assertIsNotNone(self.after[1]["autoMergeRequest"])

    def test_the_search_covers_both_labels_and_every_author(self):
        _, calls = self.sweep()
        self.assertEqual(calls, [f"search org:{ORG} is:pr is:open archived:false label:deps-no-automerge,deps-major"])

    def test_dry_run_changes_nothing(self):
        result, calls = self.sweep(pull_request(1, "deps-major", armed=True), pull_request(2, "deps-major", queued=True),
                                   dry_run=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("#1: would clear", result.stdout)
        self.assertIn("#2: would remove", result.stdout)

    def test_a_refused_clearing_fails_the_run_and_the_rest_is_still_cleared(self):
        result, _ = self.sweep(pull_request(1, "deps-major", armed=True, disable_fail=True),
                               pull_request(2, "deps-major", queued=True, dequeue_fail=True),
                               pull_request(3, "deps-major", armed=True))
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::lufox-digital/example#1: still armed", result.stdout)
        self.assertIn("::error::lufox-digital/example#2: still in the merge queue", result.stdout)
        self.assertIsNone(self.after[3]["autoMergeRequest"])

    def test_a_clearing_that_changed_nothing_fails_the_run(self):
        result, _ = self.sweep(pull_request(1, "deps-major", armed=True, ignored=True))
        self.assertEqual(result.returncode, 1)
        self.assertIn("still armed", result.stdout)

    def test_a_pull_request_that_merged_first_is_reported(self):
        result, _ = self.sweep(pull_request(1, "deps-major", armed=True, merges_first=True))
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::lufox-digital/example#1: merged before it could be held", result.stdout)

    def test_a_failed_or_capped_search_fails_the_run(self):
        for state in ({"search_fail": True}, {"count": 1000}):
            with self.subTest(state=state):
                result, _ = self.sweep(pull_request(1, "deps-major", armed=True), **state)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("::error::", result.stdout)

    def test_a_short_search_warns_and_still_clears_what_it_found(self):
        result, _ = self.sweep(pull_request(1, "deps-major", armed=True), count=5)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("::warning::The search returned 4 pull request(s) less", result.stdout)
        self.assertIsNone(self.after[1]["autoMergeRequest"])


class WorkflowTest(unittest.TestCase):
    def steps(self):
        return json.loads(subprocess.run(["yq", "-o=json", ".jobs.enqueue.steps", str(WORKFLOW)],
                                         check=True, capture_output=True, text=True).stdout)

    def test_the_sweep_runs_before_the_enqueue_and_a_failure_of_it_does_not_stop_the_enqueue(self):
        steps = self.steps()
        names = [s.get("name") for s in steps]
        self.assertLess(names.index("Clear held pull requests"), names.index("Decide and enqueue"))
        enqueue = steps[names.index("Decide and enqueue")]
        self.assertEqual(enqueue["if"], "!cancelled() && steps.app-token.outcome == 'success'")

    def test_the_sweep_honours_the_dry_run_input(self):
        step = next(s for s in self.steps() if s.get("name") == "Clear held pull requests")
        for dry_run, expected in (("true", "scripts/hold_sweep.py --dry-run"), ("false", "scripts/hold_sweep.py")):
            with self.subTest(dry_run=dry_run), tempfile.TemporaryDirectory() as tmp:
                python = pathlib.Path(tmp) / "python3"
                python.write_text('#!/usr/bin/env bash\necho "$*"\n')
                python.chmod(0o755)
                result = subprocess.run(["bash", "-c", step["run"]], capture_output=True, text=True,
                                        env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "DRY_RUN": dry_run})
                self.assertEqual(result.stdout.strip(), expected, result.stderr)


if __name__ == "__main__":
    unittest.main()
