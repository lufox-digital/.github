"""Check what the container image scans report and under which code scanning category.

The scan step of build-container-bake.yml is read from the workflow with yq and executed as
shipped, with trivy replaced by a stub. The other scans are action calls, so their inputs are read.
"""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github/workflows"

# Writes an empty report to --output and appends its arguments to the log.
TRIVY_STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["TRIVY_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
report = {"runs": [{"results": []}]} if "sarif" in args else {
    "Metadata": {"ImageConfig": {"history": [{"created_by": "ARG TOKEN=x"}]}}, "Results": []}
if "json" in args and os.environ.get("FAIL_FULL_REPORT"):
    sys.exit("database not reachable")
pathlib.Path(args[args.index("--output") + 1]).write_text(json.dumps(report))
"""


def workflow(name, query):
    return subprocess.run(["yq", "-o=json", query, str(WORKFLOWS / name)],
                          check=True, capture_output=True, text=True).stdout


def category(identifier):
    """The category that GitHub reads from automationDetails.id."""
    return identifier.rpartition("/")[0]


class ScanStep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        (self.tmp / "bin").mkdir()
        (self.tmp / "runner").mkdir()
        (self.tmp / "bin/trivy").write_text(TRIVY_STUB)
        (self.tmp / "bin/trivy").chmod(0o755)

    def run_step(self, name, step, **env):
        """Run the step with this id and return the trivy calls and the outputs."""
        script = json.loads(workflow(name, f'.jobs[].steps[]? | select(.id == "{step}") | .run'))
        (self.tmp / "log").write_text("")
        (self.tmp / "output").write_text("")
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=self.tmp, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
                 "TRIVY_LOG": str(self.tmp / "log"), "RUNNER_TEMP": str(self.tmp / "runner"), "GITHUB_OUTPUT": str(self.tmp / "output"), **env})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.stdout = result.stdout
        return ([json.loads(line) for line in (self.tmp / "log").read_text().splitlines()],
                dict(line.split("=", 1) for line in (self.tmp / "output").read_text().splitlines()))

    def assert_kept(self, path):
        """The kept report has its findings, but not the configuration of the image."""
        self.assertEqual(json.loads((self.tmp / path).read_text()), {"Metadata": {}, "Results": []})

    def assert_lists_every_finding(self, call):
        self.assertEqual(call[call.index("--format") + 1], "json")
        # Named, because a trivy.yaml of the caller can set both filters.
        self.assertIn("--ignore-unfixed=false", call)
        self.assertEqual(call[call.index("--severity") + 1], "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL")


class BakeScanTest(ScanStep):
    def scan(self, *refs, **env):
        """Return the trivy calls and the automationDetails.id of each report."""
        calls, self.outputs = self.run_step("build-container-bake.yml", "trivy", SCAN_REFS="\n".join(refs),
                                            SEVERITY="CRITICAL,HIGH", **env)
        return calls, [json.loads((self.tmp / f"trivy-results/scan-{number}.sarif").read_text())
                       ["runs"][0]["automationDetails"]["id"] for number in range(1, len(refs) + 1)]

    def test_each_image_is_scanned_for_what_an_update_can_repair(self):
        calls, _ = self.scan("acme/app:1", "acme/web:1")
        sarif = [call for call in calls if "sarif" in call]
        self.assertEqual([call[-1] for call in sarif], ["acme/app:1", "acme/web:1"])
        for call in sarif:
            self.assertIn("--ignore-unfixed", call)
            self.assertEqual(call[call.index("--severity") + 1], "CRITICAL,HIGH")

    def test_each_image_has_a_report_with_every_finding(self):
        calls, _ = self.scan("acme/app:1", "acme/web:1")
        full = [call for call in calls if "sarif" not in call]
        self.assertEqual([call[-1] for call in full], ["acme/app:1", "acme/web:1"])
        for call in full:
            self.assert_lists_every_finding(call)
        self.assertEqual(sorted(path.name for path in (self.tmp / "trivy-all-findings").iterdir()),
                         ["1-acme-app-1.json", "2-acme-web-1.json"])
        self.assert_kept("trivy-all-findings/1-acme-app-1.json")
        self.assert_kept("trivy-all-findings/2-acme-web-1.json")
        self.assertRegex(self.outputs["all_findings"], "^trivy-all-findings-[0-9a-f]{8}$")

    def test_two_references_that_differ_in_a_separator_only_keep_both_reports(self):
        self.scan("acme/api:v1", "acme/api-v1")
        self.assertEqual(len(list((self.tmp / "trivy-all-findings").iterdir())), 2)

    def test_a_long_reference_has_a_report_and_the_next_image_is_scanned(self):
        # 269 bytes as a file name, a Linux file system takes 255.
        _, ids = self.scan(f"ghcr.io/acme/{'a' * 120}:{'b' * 128}", "acme/web:1")
        self.assertEqual([category(identifier) for identifier in ids], ["", "container-scan-2"])
        self.assertEqual(sorted(path.name[:2] for path in (self.tmp / "trivy-all-findings").iterdir()), ["1-", "2-"])
        self.assertNotIn("::warning", self.stdout)

    def test_each_image_has_its_own_category_and_the_first_keeps_the_empty_one(self):
        _, ids = self.scan("acme/app:1", "acme/web:1", "acme/cron:1")
        self.assertEqual([category(identifier) for identifier in ids], ["", "container-scan-2", "container-scan-3"])


    def test_a_failure_of_the_full_report_leaves_the_step_and_the_normal_reports_alone(self):
        _, ids = self.scan("acme/app:1", "acme/web:1", FAIL_FULL_REPORT="1")
        self.assertEqual([category(identifier) for identifier in ids], ["", "container-scan-2"])
        self.assertEqual(self.outputs["count"], "2")
        self.assertEqual(list((self.tmp / "trivy-all-findings").iterdir()), [])
        self.assertEqual(self.stdout.count("::warning title=No full Trivy report::"), 2)


class ActionScanTest(ScanStep):
    def test_every_action_scan_is_followed_by_a_report_with_every_finding(self):
        for name in ("build-container.yml", "release-go-app.yml", "security-container.yml"):
            with self.subTest(name):
                calls, outputs = self.run_step(name, "all_findings", SCAN_REF="ghcr.io/acme/app@sha256:0")
                self.assertEqual([call[-1] for call in calls], ["ghcr.io/acme/app@sha256:0"])
                self.assert_lists_every_finding(calls[0])
                self.assert_kept("trivy-all-findings.json")
                self.assertRegex(outputs["name"], "^trivy-all-findings-app-[0-9a-f]{8}$")

    def test_no_step_of_the_full_report_can_stop_a_build_or_a_release(self):
        for name, steps in (("build-container-bake.yml", 1), ("build-container.yml", 2),
                            ("release-go-app.yml", 2), ("security-container.yml", 2)):
            with self.subTest(name):
                found = json.loads(workflow(name, '[.jobs[].steps[]? | select(.name == "*report with every finding")]'))
                self.assertEqual([step.get("continue-on-error") for step in found], [True] * steps)

    def test_every_report_with_every_finding_is_kept_for_30_days(self):
        for name in ("build-container-bake.yml", "build-container.yml", "release-go-app.yml", "security-container.yml"):
            with self.subTest(name):
                kept = json.loads(workflow(name, '[.jobs[].steps[]? | select(.name == "Keep the report with every finding")]'))
                self.assertEqual([step["with"]["retention-days"] for step in kept], [30])

    def test_every_action_scan_reports_the_chosen_severities_that_an_update_can_repair(self):
        found = {}
        for path in sorted(WORKFLOWS.glob("*.yml")):
            steps = json.loads(workflow(path.name, '[.jobs[].steps[]? | select(.uses == "aquasecurity/trivy-action@*")]'))
            for step in steps:
                found[path.name] = (str(step["with"].get("limit-severities-for-sarif")).lower(),
                                    str(step["with"].get("ignore-unfixed")).lower())
        self.assertEqual(found, {
            "build-container.yml": ("true", "true"),
            "release-go-app.yml": ("true", "true"),
            "security-container.yml": ("true", "${{ inputs.ignore-unfixed }}"),
        })


if __name__ == "__main__":
    unittest.main()
