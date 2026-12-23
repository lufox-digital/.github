"""Run the shard steps of go-mutation-testing.yml with gremlins replaced by a stub.

The scripts are read from the workflow with yq and executed as shipped: the plan that splits the
mutants of a full run into jobs, the run of one shard, and the merge of the shard reports.
"""

import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/go-mutation-testing.yml"

# Mutants per file; the stub reports them for every file that no --exclude-files matches.
GREMLINS_STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, re, sys
args = sys.argv[1:]
assert args[0] == "unleash", args
pathlib.Path(os.environ["RUNNER_TEMP"], "gremlins-args").write_text(" ".join(args))
mutants = json.loads(os.environ["STUB_MUTANTS"])
skip = [re.compile(args[i + 1]) for i, a in enumerate(args) if a == "--exclude-files"]
dry = "--dry-run" in args
files = []
for name, (covered, uncovered) in sorted(mutants.items()):
    if any(s.search(name) for s in skip):
        continue
    states = (["RUNNABLE"] * covered if dry else ["KILLED"] * (covered - 1) + ["LIVED"]) if covered else []
    files.append({"file_name": name, "mutations": [
        {"line": i, "column": 1, "type": "ARITHMETIC_BASE", "status": s}
        for i, s in enumerate(states + ["NOT COVERED"] * uncovered)]})
if os.environ.get("STUB_FAIL"):
    print("ERROR: failed to gather coverage")
    sys.exit(1)
if not files:
    print("\nNo results to report.")
    sys.exit(0)
if "--output" in args:
    pathlib.Path(args[args.index("--output") + 1]).write_text(json.dumps({
        "go_module": "m", "files": files, "mutator_statistics": {"arithmetic_base": sum(len(f["mutations"]) for f in files)}}))
killed = sum(m["status"] == "KILLED" for f in files for m in f["mutations"])
lived = sum(m["status"] == "LIVED" for f in files for m in f["mutations"])
print(f"Killed: {killed}, Lived: {lived}, Not covered: 0")
print("Test efficacy: 50.00%")
"""


def step(job, name):
    query = f'.jobs.{job}.steps[] | select(.name == "{name}") | .run'
    return subprocess.run(["yq", "-r", query, str(WORKFLOW)], check=True, capture_output=True, text=True).stdout


class ShardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "gremlins").write_text(GREMLINS_STUB)
        (self.bin / "gremlins").chmod(0o755)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()

    def checkout(self, mutants):
        self.mutants = mutants
        for name in [*mutants, "a_test.go", "doc.go"]:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("package p\n")

    def run_step(self, job, name, cwd=None, **env):
        for output in ("output", "env", "summary"):
            (self.tmp / output).write_text("")
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step(job, name)], cwd=cwd or self.repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "STUB_MUTANTS": json.dumps(self.mutants),
                 "CONFIG_PATH": ".gremlins.yaml", "TIMEOUT_MINUTES": "120", "RUNNER_TEMP": str(self.tmp), "GITHUB_OUTPUT": str(self.tmp / "output"),
                 "GITHUB_ENV": str(self.tmp / "env"), "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"), **env})
        return result

    def plan(self, limit="10", **env):
        result = self.run_step("plan", "Plan the shards", MUTANTS_PER_JOB=limit, **env)
        output = dict(line.split("=", 1) for line in (self.tmp / "output").read_text().splitlines())
        return result, json.loads(output["shards"]) if "shards" in output else None, output

    def test_every_file_with_a_mutant_is_in_exactly_one_shard(self):
        self.checkout({"a.go": (9, 1), "b.go": (8, 0), "p/c.go": (7, 0), "p/d,1.go": (3, 0), "p/e-x.go": (0, 4)})
        result, shards, output = self.plan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(f for s in shards for f in s["files"]), sorted(self.mutants))
        self.assertEqual([(s["id"], s["of"]) for s in shards], [(1, 3), (2, 3), (3, 3)])
        self.assertLessEqual(max(sum(self.mutants[f][0] for f in s["files"]) for s in shards), 10)
        self.assertEqual(output["mutants"], "32")

    def test_a_small_module_stays_in_one_job_without_a_file_list(self):
        self.checkout({"a.go": (4, 0), "b.go": (6, 9)})
        _, shards, _ = self.plan()
        self.assertEqual(shards, [{"id": 1, "of": 1, "files": [], "timeout": 120}])

    def test_a_module_without_mutants_stays_in_one_job(self):
        self.checkout({})
        result, shards, _ = self.plan()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(shards, [{"id": 1, "of": 1, "files": [], "timeout": 120}])

    def test_a_job_gets_a_minute_per_covered_mutant_and_never_less_than_the_input(self):
        self.checkout({"huge.go": (500, 9), "big.go": (206, 90), "a.go": (30, 0)})
        result, shards, _ = self.plan("250")
        self.assertEqual({s["files"][0]: s["timeout"] for s in shards}, {"huge.go": 360, "big.go": 206, "a.go": 120})
        self.assertIn("its job may run 360 minutes", result.stderr)
        self.assertRegex(result.stderr, r"shard \d: 206 mutants, at most 206 minutes, big\.go")
        # A run in one job counts all of its mutants.
        self.assertEqual([s["timeout"] for s in self.plan("1000")[1]], [360])
        # The input is a lower bound, also above the limit of a hosted runner.
        self.assertEqual({s["timeout"] for s in self.plan("250", TIMEOUT_MINUTES="400")[1]}, {400})

    def test_a_file_above_the_limit_gets_its_own_job_and_a_notice(self):
        self.checkout({"big.go": (25, 0), "a.go": (2, 0), "b.go": (2, 0)})
        result, shards, _ = self.plan()
        self.assertEqual([s["files"] for s in shards if "big.go" in s["files"]], [["big.go"]])
        self.assertIn("::notice::big.go holds 25 mutants", result.stdout + result.stderr)
        self.assertIn("its job may run 120 minutes", result.stdout + result.stderr)

    def test_no_job_exceeds_the_limit_when_the_sizes_do_not_divide_evenly(self):
        self.checkout({f"{n}.go": (6, 0) for n in "abcde"})
        _, shards, _ = self.plan()
        self.assertEqual([len(s["files"]) for s in shards], [1] * 5)

    def test_more_shards_than_a_matrix_holds_fail_the_plan(self):
        self.checkout({f"f{n}.go": (1, 0) for n in range(257)})
        result, shards, _ = self.plan("1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("a matrix holds at most 256", result.stdout + result.stderr)
        self.assertIsNone(shards)

    def test_the_plan_reads_the_config_of_the_caller(self):
        self.checkout({"a.go": (4, 0)})
        (self.repo / ".gremlins.yaml").write_text("unleash: {}\n")
        self.plan()
        self.assertIn("--config=.gremlins.yaml", (self.tmp / "gremlins-args").read_text())

    def test_a_failed_dry_run_or_a_bad_limit_fails_the_plan(self):
        self.checkout({"a.go": (4, 0)})
        for env, limit in (({"STUB_FAIL": "1"}, "10"), ({}, "x"), ({}, "-1"), ({"CONFIG_PATH": "missing.yaml"}, "10")):
            with self.subTest(env=env, limit=limit):
                result, shards, _ = self.plan(limit, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIsNone(shards)

    def test_files_with_overlapping_names_stay_apart(self):
        # go-cron holds spec.go and human/spec.go.
        self.checkout({"spec.go": (9, 0), "human/spec.go": (8, 0), "spec.gox/b.go": (7, 0), "specxgo.go": (6, 0)})
        _, shards, output = self.plan()
        reports = self.run_shards(shards)
        ran = [f["file_name"] for r in reports.glob("*/*.json") for f in json.loads(r.read_text())["files"]]
        self.assertEqual(sorted(ran), sorted(self.mutants))
        self.assertEqual(self.score(shards, output["mutants"])[0].returncode, 0)

    def run_shards(self, shards):
        reports = self.tmp / "reports"
        for shard in shards:
            result = self.run_step("mutation", "Run mutation tests (full)", SHARD_FILES=json.dumps(shard["files"]),
                                   SHARD_LABEL="")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            target = reports / f"mutation-reports-{shard['id']}"
            target.mkdir(parents=True)
            (self.repo / "mutation-report.json").rename(target / "mutation-report.json")
        return reports

    def score(self, shards, mutants):
        result = self.run_step("score", "Merge the shard reports", cwd=self.tmp, SHARDS=json.dumps(shards),
                               MUTANTS=mutants)
        return result, (self.tmp / "summary").read_text()

    def test_the_shards_together_run_each_mutant_once_and_the_scores_add_up(self):
        self.checkout({"a.go": (9, 1), "b.go": (8, 0), "p/c.go": (7, 0), "p/d,1.go": (3, 0), "p/e-x.go": (0, 4)})
        _, shards, output = self.plan()
        reports = self.run_shards(shards)
        ran = [f["file_name"] for r in sorted(reports.glob("*/*.json")) for f in json.loads(r.read_text())["files"]]
        self.assertEqual(sorted(ran), sorted(self.mutants))
        result, summary = self.score(shards, output["mutants"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # 27 covered mutants in four files, one of them survives per file.
        self.assertIn("**Mutation Score:** 85.19%", summary)
        merged = json.loads((self.tmp / "mutation-report.json").read_text())
        self.assertEqual((merged["mutants_killed"], merged["mutants_lived"], merged["mutants_not_covered"]), (23, 4, 5))
        self.assertEqual(len(merged["files"]), 5)
        self.assertEqual(merged["mutator_statistics"], {"arithmetic_base": 32})

    def test_a_missing_shard_report_or_mutant_fails_the_score(self):
        self.checkout({"a.go": (9, 1), "b.go": (8, 0)})
        _, shards, output = self.plan()
        reports = self.run_shards(shards)
        result, _ = self.score(shards, str(int(output["mutants"]) + 1))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::", result.stdout)
        (reports / "mutation-reports-1/mutation-report.json").unlink()
        result, summary = self.score(shards, output["mutants"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::shard 1 of 2 left no report", result.stdout)
        self.assertNotIn("Mutation Score", summary)

    def test_a_single_uploaded_report_is_matched_to_its_shard(self):
        self.checkout({"a.go": (9, 1), "b.go": (8, 0)})
        _, shards, output = self.plan()
        reports = self.run_shards(shards)
        # What download-artifact leaves when only one artifact matches the pattern.
        (reports / "mutation-reports-2/mutation-report.json").rename(reports / "mutation-report.json")
        (reports / "mutation-reports-1/mutation-report.json").unlink()
        result, _ = self.score(shards, output["mutants"])
        self.assertIn("::error::shard 1 of 2 left no report", result.stdout)
        self.assertNotIn("shard 2 of 2", result.stdout)

    def test_a_run_in_one_job_excludes_nothing(self):
        self.checkout({"a.go": (4, 0), "b.go": (6, 0)})
        (self.repo / ".gremlins.yaml").write_text("unleash: {}\n")
        result = self.run_step("mutation", "Run mutation tests (full)", SHARD_FILES="[]", SHARD_LABEL="")
        self.assertIn("Killed: 8, Lived: 2", result.stdout)


class JobGraphTest(unittest.TestCase):
    """The pull request job keeps its name and needs no plan."""

    def job(self, name):
        return json.loads(subprocess.run(["yq", "-o=json", f".jobs.{name}", str(WORKFLOW)], check=True,
                                         capture_output=True, text=True).stdout)

    def test_the_diff_run_skips_the_plan_and_still_runs(self):
        self.assertEqual(self.job("plan")["if"], "${{ !inputs.diff-only && inputs.mutants-per-job != 0 }}")
        mutation = self.job("mutation")
        self.assertEqual(mutation["needs"], "plan")
        self.assertEqual(mutation["if"], "${{ !cancelled() && (needs.plan.result == 'success' || needs.plan.result == 'skipped') }}")
        self.assertIn("|| '[{\"id\":1,\"of\":1,\"files\":[]}]'", mutation["strategy"]["matrix"]["shard"])
        self.assertIs(mutation["strategy"]["fail-fast"], False)
        self.assertRegex(mutation["name"], re.escape("|| 'Mutation Testing' }}") + "$")

    def test_the_plan_reaches_the_shards_and_the_score(self):
        plan, mutation, score = self.job("plan"), self.job("mutation"), self.job("score")
        self.assertEqual(plan["outputs"], {k: "${{ steps.plan.outputs.%s }}" % k for k in ("shards", "count", "mutants")})
        self.assertTrue(mutation["strategy"]["matrix"]["shard"].startswith("${{ fromJSON(needs.plan.outputs.shards || "))
        # The shard of a diff run comes from the default and names no limit.
        self.assertEqual(mutation["timeout-minutes"], "${{ matrix.shard.timeout || inputs.timeout-minutes }}")
        planning = next(s for s in plan["steps"] if s["name"] == "Plan the shards")
        self.assertEqual(planning["env"]["TIMEOUT_MINUTES"], "${{ inputs.timeout-minutes }}")
        steps = {s["name"]: s for s in mutation["steps"] + score["steps"]}
        self.assertEqual(steps["Run mutation tests (full)"]["env"]["SHARD_FILES"], "${{ toJSON(matrix.shard.files) }}")
        self.assertIn("format('mutation-reports-{0}', matrix.shard.id)", steps["Upload mutation reports"]["with"]["name"])
        # A re-run of failed jobs uploads under the names of the first attempt.
        for upload in ("Upload mutation reports", "Upload the merged report"):
            self.assertIs(steps[upload]["with"].get("overwrite"), True, upload)
        self.assertEqual(steps["Download the shard reports"]["with"], {"pattern": "mutation-reports-*", "path": "reports"})
        self.assertEqual(steps["Merge the shard reports"]["env"], {
            "SHARDS": "${{ needs.plan.outputs.shards }}", "MUTANTS": "${{ needs.plan.outputs.mutants }}"})
        self.assertEqual(score["needs"], ["plan", "mutation"])
        self.assertEqual(score["if"], "${{ !cancelled() && needs.plan.result == 'success' && needs.plan.outputs.count != '1' }}")


if __name__ == "__main__":
    unittest.main()
