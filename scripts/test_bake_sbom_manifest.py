"""Run the two steps of build-container-bake.yml that choose the composer manifest of an SBOM.

The scripts are read from the workflow with yq and executed as shipped: the step that lists the
pushed images, and the step that writes the declared SBOM, with composer replaced by a stub.
"""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/build-container-bake.yml"

# Writes the manifest it was called for in place of an SBOM.
COMPOSER_STUB = r"""#!/usr/bin/env python3
import os, pathlib, sys
for arg in sys.argv[1:]:
    if arg.startswith("--output-file="):
        pathlib.Path(arg.split("=", 1)[1]).write_text(str(pathlib.Path.cwd() / os.environ["COMPOSER"]))
"""

IMAGE = "ghcr.io/acme/app"
PER_TARGET = "\n  small=app/composer.json\n\n  large = app/full/composer.json  \n"


def workflow(query):
    return subprocess.run(["yq", "-r", query, str(WORKFLOW)], check=True, capture_output=True, text=True).stdout


def digest(char):
    return "sha256:" + char * 64


def built(char, tags=IMAGE + ":1"):
    return {"containerimage.digest": digest(char), "image.name": tags}


def subject(char, **extra):
    return {"name": IMAGE, "digest": digest(char), "hex": char * 64, **extra}


class SbomManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        (self.tmp / "bin").mkdir()
        (self.tmp / "bin/composer").write_text(COMPOSER_STUB)
        (self.tmp / "bin/composer").chmod(0o755)
        self.repo = self.tmp / "repo"
        for folder in (".", "app", "app/full"):
            (self.repo / folder).mkdir(parents=True, exist_ok=True)
            (self.repo / folder / "composer.lock").write_text("{}")
        for folder in ("app", "app/full"):
            (self.repo / folder / "composer.json").write_text("{}")

    def run_step(self, job, name, **env):
        output = self.tmp / "output"
        output.write_text("")
        script = workflow(f'.jobs.{job}.steps[] | select(.name == "{name}") | .run')
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": str(self.tmp),
                 "GITHUB_OUTPUT": str(output), **env})
        return result, dict(line.split("=", 1) for line in output.read_text().splitlines())

    def subjects(self, metadata, files="composer.json"):
        result, output = self.run_step("bake", "Collect SBOM subjects", BAKE_METADATA=json.dumps(metadata),
                                       COMPOSER_FILES=files)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(output["subjects"])

    def declare(self, files, *targets):
        """Return the result, the present output and the manifest that composer got."""
        bom = self.tmp / "sbom/sbom-app.cdx.json"
        bom.unlink(missing_ok=True)
        result, output = self.run_step("sbom", "Generate declared Composer SBOM (cyclonedx-php-composer)",
                                       COMPOSER_FILE=files, TARGETS=" ".join(targets), CDX_PHP_COMPOSER_VERSION="1")
        used = str(pathlib.Path(bom.read_text()).relative_to(self.repo)) if bom.exists() else None
        return result, output.get("present"), used

    def test_a_single_path_lists_the_images_without_their_targets(self):
        metadata = {"small": built("b"), "large": built("a", f"{IMAGE}:1-full,{IMAGE}:full"),
                    "alias": built("b"), "copy": built("b", "ghcr.io/acme/copy:1"),
                    "buildx.build.warnings": [{"detail": "x"}], "unpushed": {"image.name": IMAGE}}
        self.assertEqual(self.subjects(metadata),
                         [subject("a"), subject("b"), {**subject("b"), "name": "ghcr.io/acme/copy"}])

    def test_a_single_path_serves_every_image(self):
        result, present, used = self.declare("app/composer.json")
        self.assertEqual((result.returncode, present, used), (0, "true", "app/composer.json"), result.stderr)

    def test_a_single_path_may_contain_an_equals_sign(self):
        (self.repo / "a=b").mkdir()
        for name in ("composer.json", "composer.lock"):
            (self.repo / "a=b" / name).write_text("{}")
        result, present, used = self.declare("a=b/composer.json")
        self.assertEqual((result.returncode, present, used), (0, "true", "a=b/composer.json"), result.stdout)

    def test_a_single_path_without_a_file_leaves_the_scan_alone(self):
        result, present, used = self.declare("composer.json")
        self.assertEqual((result.returncode, present, used), (0, "false", None), result.stderr)
        self.assertIn("::notice::No composer manifest at composer.json", result.stdout)

    def test_lines_per_target_add_the_targets_of_each_image(self):
        metadata = {"small": built("b"), "large": built("a"), "alias": built("b")}
        self.assertEqual(self.subjects(metadata, PER_TARGET),
                         [subject("a", targets=["large"]), subject("b", targets=["small", "alias"])])

    def test_each_image_gets_the_manifest_of_its_target(self):
        for targets, manifest in ((["small"], "app/composer.json"), (["large"], "app/full/composer.json"),
                                  (["alias", "large"], "app/full/composer.json")):
            with self.subTest(targets=targets):
                result, present, used = self.declare(PER_TARGET, *targets)
                self.assertEqual((result.returncode, present, used), (0, "true", manifest), result.stdout)

    def test_a_target_without_a_line_fails(self):
        # "large" alone has no "=", so it is no line for the target.
        for files in ("small=app/composer.json", "small=app/composer.json\nlarge", "xlarge=app/composer.json",
                      "larg=app/composer.json"):
            with self.subTest(files=files):
                result, present, used = self.declare(files, "large")
                self.assertEqual((result.returncode, present, used), (1, None, None), result.stdout)
                self.assertRegex(result.stdout, r"(?m)^::error::.*no line for .*large")

    def test_two_lines_with_different_manifests_for_one_image_fail(self):
        for files in ("small=app/composer.json\nalias=app/full/composer.json", "small=\nalias=app/composer.json",
                      "small=app/composer.json\nsmall=app/full/composer.json"):
            with self.subTest(files=files):
                result, present, used = self.declare(files, "small", "alias")
                self.assertEqual((result.returncode, present, used), (1, None, None), result.stdout)
                self.assertRegex(result.stdout, r"(?m)^::error::.*two different manifests")
        result, _, used = self.declare("small=app/composer.json\nalias=app/composer.json", "small", "alias")
        self.assertEqual((result.returncode, used), (0, "app/composer.json"), result.stdout)

    def test_a_line_that_names_a_missing_file_fails(self):
        result, present, used = self.declare("large=app/ful/composer.json", "large")
        self.assertEqual((result.returncode, present, used), (1, None, None), result.stdout)
        self.assertRegex(result.stdout, r"(?m)^::error::.*app/ful/composer\.json")

    def test_a_line_without_a_path_leaves_the_scan_alone(self):
        result, present, used = self.declare("small=app/composer.json\nlarge=", "large")
        self.assertEqual((result.returncode, present, used), (0, "false", None), result.stderr)
        self.assertIn("::notice::", result.stdout)

    def test_the_steps_get_the_input_and_the_targets(self):
        env = '.jobs.{}.steps[] | select(.name == "{}") | .env.{}'
        declared = "Generate declared Composer SBOM (cyclonedx-php-composer)"
        for query, value in ((env.format("bake", "Collect SBOM subjects", "COMPOSER_FILES"), "$" + "{{ inputs.sbom-composer-file }}"),
                             (env.format("sbom", declared, "COMPOSER_FILE"), "$" + "{{ inputs.sbom-composer-file }}"),
                             (env.format("sbom", declared, "TARGETS"), "$" + "{{ join(matrix.subject.targets, ' ') }}")):
            self.assertEqual(workflow(query).strip(), value)


if __name__ == "__main__":
    unittest.main()
