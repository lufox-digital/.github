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
pathlib.Path(args[args.index("--output") + 1]).write_text('{"runs": [{"results": []}]}')
"""


def workflow(name, query):
    return subprocess.run(["yq", "-o=json", query, str(WORKFLOWS / name)],
                          check=True, capture_output=True, text=True).stdout


def category(identifier):
    """The category that GitHub reads from automationDetails.id."""
    return identifier.rpartition("/")[0]


class BakeScanTest(unittest.TestCase):
    def scan(self, *refs):
        """Return the trivy calls and the automationDetails.id of each report."""
        with tempfile.TemporaryDirectory() as folder:
            tmp = pathlib.Path(folder)
            (tmp / "bin").mkdir()
            (tmp / "bin/trivy").write_text(TRIVY_STUB)
            (tmp / "bin/trivy").chmod(0o755)
            script = json.loads(workflow("build-container-bake.yml",
                                         '.jobs.bake.steps[] | select(.id == "trivy") | .run'))
            result = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", script], cwd=tmp, capture_output=True, text=True,
                env={**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "SCAN_REFS": "\n".join(refs),
                     "SEVERITY": "CRITICAL,HIGH", "TRIVY_LOG": str(tmp / "log"), "GITHUB_OUTPUT": str(tmp / "output")})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = [json.loads(line) for line in (tmp / "log").read_text().splitlines()]
            ids = [json.loads((tmp / f"trivy-results/scan-{number}.sarif").read_text())
                   ["runs"][0]["automationDetails"]["id"] for number in range(1, len(refs) + 1)]
            return calls, ids

    def test_each_image_is_scanned_for_what_an_update_can_repair(self):
        calls, _ = self.scan("acme/app:1", "acme/web:1")
        self.assertEqual([call[-1] for call in calls], ["acme/app:1", "acme/web:1"])
        for call in calls:
            self.assertIn("--ignore-unfixed", call)
            self.assertEqual(call[call.index("--severity") + 1], "CRITICAL,HIGH")

    def test_each_image_has_its_own_category_and_the_first_keeps_the_empty_one(self):
        _, ids = self.scan("acme/app:1", "acme/web:1", "acme/cron:1")
        self.assertEqual([category(identifier) for identifier in ids], ["", "container-scan-2", "container-scan-3"])


class ActionScanTest(unittest.TestCase):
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
