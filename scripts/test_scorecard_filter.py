"""Run the filter step of scorecard.yml on a recorded Scorecard result and on single changes of it.

The script is read from the workflow with yq and executed as shipped. The fixture is the result file
of a real run, without the descriptions of the rules.
"""

import copy
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/scorecard.yml"
FIXTURE = json.loads((ROOT / "scripts/fixtures/scorecard-sarif/github.json").read_text())["sarif"]
STEP = "Leave out results that are no alerts"
OWN_CALLS = 27
OWN = "lufox-digital/ci/.github/workflows/a.yml@main"
WORKFLOW_FILE = ".github/workflows/ci.yml"


def workflow(query):
    return subprocess.run(["yq", "-r", query, str(WORKFLOW)], check=True, capture_output=True, text=True).stdout


def place(called, path=WORKFLOW_FILE):
    return {"physicalLocation": {"artifactLocation": {"uri": path, "uriBaseId": "%SRCROOT%"},
                                 "region": {"startLine": 1, "endLine": 1, "snippet": {"text": called}}}}


def called(result):
    return result["locations"][0]["physicalLocation"]["region"].get("snippet", {}).get("text", "")


class ScorecardFilterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

    def filter(self, sarif):
        target = self.tmp / "results.sarif"
        target.write_text(json.dumps(sarif))
        script = workflow(f'.jobs.analysis.steps[] | select(.name == "{STEP}") | .run')
        self.assertIn("SCORE_ONLY", script)
        done = subprocess.run(["bash", "-e", "-c", script], check=False, cwd=self.tmp, capture_output=True,
                              text=True, env={**os.environ, "SARIF": str(target)})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(target.read_text())

    def kept(self, *places, rule="PinnedDependenciesID"):
        result = {"ruleId": rule, "message": {"text": "x"}, "locations": list(places)}
        report = self.filter({"runs": [{"results": [result]}]})
        self.assertIn(report["runs"][0]["results"], ([], [result]))
        return bool(report["runs"][0]["results"])

    def test_the_recorded_run_loses_own_calls_and_the_fuzzing_mark_only(self):
        before = FIXTURE["runs"][0]
        self.assertEqual(len(before["results"]), 80)
        after = self.filter(FIXTURE)["runs"][0]
        lost = [r for r in before["results"] if r not in after["results"]]
        self.assertEqual([r for r in before["results"] if r in after["results"]], after["results"])
        self.assertEqual([r["ruleId"] for r in lost].count("FuzzingID"), 1)
        pins = [called(r) for r in lost if r["ruleId"] != "FuzzingID"]
        self.assertEqual(len(pins), OWN_CALLS)
        self.assertTrue(all(p.startswith("lufox-digital/") and p.endswith("@main") for p in pins), pins)
        self.assertFalse([r for r in after["results"] if called(r).startswith("lufox-digital/")])
        for part in ("automationDetails", "tool"):
            self.assertEqual(before[part], after[part])

    def test_a_third_party_call_in_the_recorded_run_stays(self):
        changed = copy.deepcopy(FIXTURE)
        first = next(r for r in changed["runs"][0]["results"] if called(r).startswith("lufox-digital/"))
        snippet = first["locations"][0]["physicalLocation"]["region"]["snippet"]
        snippet["text"] = snippet["text"].replace("lufox-digital/", "someone-else/", 1)
        self.assertIn(first, self.filter(changed)["runs"][0]["results"])

    def test_calls_of_the_organisation_at_main_are_left_out(self):
        for call in (OWN, "lufox-digital/.github/.github/actions/go-tool-build-cache@main", "lufox-digital/ci@main"):
            with self.subTest(call):
                self.assertFalse(self.kept(place(call)))

    def test_every_other_call_stays(self):
        for call in ("actions/checkout@main", "lufox-digital-fork/ci/.github/workflows/a.yml@main",
                     "someone/lufox-digital/ci@main", "lufox-digital/ci/.github/workflows/a.yml@v1",
                     OWN + "-old", "lufox-digital/ci/.github/workflows/a.yml@feature/main", OWN + "\n",
                     "docker://lufox-digital/image@main", "npm install " + OWN, "npm install x\n" + OWN, ""):
            with self.subTest(call):
                self.assertTrue(self.kept(place(call)))

    def test_an_own_call_outside_the_workflows_stays(self):
        for path in ("Dockerfile", "scripts/.github/workflows/ci.yml", "no file associated with this alert"):
            with self.subTest(path):
                self.assertTrue(self.kept(place(OWN, path)))

    def test_a_result_without_the_called_value_stays(self):
        bare = place(OWN)
        del bare["physicalLocation"]["region"]["snippet"]
        no_region = place(OWN)
        del no_region["physicalLocation"]["region"]
        for places in ([bare], [no_region], [], [place(OWN), place("someone/ci@main")]):
            with self.subTest(places):
                self.assertTrue(self.kept(*places))

    def test_a_run_without_results_is_accepted(self):
        report = self.filter({"runs": [{}, {"results": None}, {"results": []}]})
        self.assertEqual([run["results"] for run in report["runs"]], [[], [], []])

    def test_only_the_checks_without_a_defect_are_left_out_by_name(self):
        for rule in ("CIIBestPracticesID", "CodeReviewID", "FuzzingID", "MaintainedID"):
            with self.subTest(rule):
                self.assertFalse(self.kept(place(""), rule=rule))
        for rule in ("BinaryArtifactsID", "BranchProtectionID", "DangerousWorkflowID", "LicenseID", "SASTID",
                     "SecurityPolicyID", "TokenPermissionsID", "VulnerabilitiesID", "NewCheckID"):
            with self.subTest(rule):
                self.assertTrue(self.kept(place(OWN), rule=rule))

    def test_a_module_in_the_checkout_is_not_loaded(self):
        for name in ("json", "re", "pathlib", "os"):
            (self.tmp / f"{name}.py").write_text("raise SystemExit('module of the checkout')\n")
        self.assertFalse(self.kept(place(OWN)))

    def test_the_jobs_keep_what_github_and_the_scorecard_api_rely_on(self):
        self.assertEqual(workflow('.jobs.analysis.steps[-1].uses | sub("@.*", "")').strip(),
                         "github/codeql-action/upload-sarif")
        self.assertEqual(workflow('.jobs.scan.steps[] | select(has("run")) | .name').strip(), "")
        self.assertEqual(workflow('.jobs.scan.steps[].uses | sub("@.*", "")').split(),
                         ["step-security/harden-runner", "actions/checkout", "ossf/scorecard-action",
                          "actions/upload-artifact"])


if __name__ == "__main__":
    unittest.main()
