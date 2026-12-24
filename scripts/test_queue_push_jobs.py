"""Which jobs of the shared Go and Node.js workflows run on a push of the merge queue.

The `if:` of each job is read from the workflow with yq and evaluated for an event, an actor and
the inputs, so the tests exercise the shipped expression.
"""

import json
import pathlib
import re
import subprocess
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parent.parent / ".github/workflows"
QUEUE = "github-merge-queue[bot]"
SKIPPED = {"govulncheck", "smoke-test", "fuzz", "license-check", "integration-tests", "e2e-tests"}
ALWAYS = {"build-test", "golangci-lint", "gosec"}
TOKEN = re.compile(r"\s*('[^']*'|==|&&|\|\||!|\(|\)|[A-Za-z_][\w.-]*)\s*")


def conditions(name):
    """The if: of every job, "true" where a job has none."""
    program = '.jobs | with_entries(.value = (.value.if // "true")) | to_json'
    return json.loads(subprocess.run(["yq", program, str(WORKFLOWS / name)], check=True,
                                     capture_output=True, text=True).stdout)


class Condition:
    """An expression of names, strings, ==, !, &&, || and parentheses, with the precedence GitHub uses."""

    def __init__(self, text, lookup):
        text = text.removeprefix("${{").removesuffix("}}")
        self.tokens, self.lookup = TOKEN.findall(text), lookup
        if TOKEN.sub("", text).strip():
            raise ValueError(f"cannot read {text!r}")

    def result(self):
        value = self.either()
        if self.tokens:
            raise ValueError(f"left over: {self.tokens}")
        return bool(value)

    def take(self, *wanted):
        return self.tokens.pop(0) if self.tokens and self.tokens[0] in wanted else None

    def either(self):
        value = self.both()
        while self.take("||"):
            other = self.both()
            value = value or other
        return value

    def both(self):
        value = self.equal()
        while self.take("&&"):
            other = self.equal()
            value = value and other
        return value

    def equal(self):
        value = self.single()
        return value == self.single() if self.take("==") else value

    def single(self):
        if self.take("!"):
            return not self.single()
        if self.take("("):
            value = self.either()
            if not self.take(")"):
                raise ValueError("a parenthesis is not closed")
            return value
        token = self.tokens.pop(0)
        return token[1:-1] if token.startswith("'") else self.lookup(token)


def running(name, event, actor, off=()):
    """The jobs that run with every input on except those in `off`."""
    def lookup(key):
        if key.startswith("inputs."):
            return key.removeprefix("inputs.") not in off
        return {"github.event_name": event, "github.actor": actor, "true": True}[key]
    return {job for job, text in conditions(name).items() if Condition(text, lookup).result()}


class QueuePushTest(unittest.TestCase):
    NO_CACHE = ("enable-tool-build-cache",)
    # Only the pair of a push and the queue as its actor skips a job.
    OTHERS = (("push", "octocat"), ("push", "renovate[bot]"), ("merge_group", QUEUE), ("merge_group", "octocat"),
              ("pull_request", "octocat"), ("schedule", "octocat"), ("workflow_dispatch", "octocat"))

    def test_the_go_jobs_the_merge_group_ran_do_not_run_again_on_its_push(self):
        self.assertEqual(running("go-check.yml", "push", QUEUE, self.NO_CACHE), ALWAYS)

    def test_the_license_scan_that_writes_the_tool_cache_runs_on_that_push(self):
        self.assertEqual(running("go-check.yml", "push", QUEUE), ALWAYS | {"license-check"})
        self.assertNotIn("license-check", running("go-check.yml", "push", QUEUE, ("enable-license-check",)))

    def test_every_go_job_runs_on_every_other_event(self):
        for event, actor in self.OTHERS:
            with self.subTest(event=event, actor=actor):
                self.assertEqual(running("go-check.yml", event, actor, self.NO_CACHE), ALWAYS | SKIPPED)

    def test_an_input_still_switches_its_job_off(self):
        for job, name in (("govulncheck", "enable-govulncheck"), ("smoke-test", "enable-smoke-fast-feedback"),
                          ("smoke-test", "enable-build-test"), ("fuzz", "enable-fuzz"),
                          ("license-check", "enable-license-check"),
                          ("integration-tests", "enable-integration-tests"), ("e2e-tests", "enable-e2e-tests")):
            with self.subTest(job=job, input=name):
                self.assertNotIn(job, running("go-check.yml", "pull_request", "octocat", (name,)))

    def test_the_node_tests_do_not_run_again_on_the_push_of_the_queue(self):
        self.assertEqual(running("node-test.yml", "push", QUEUE), set())
        for event, actor in self.OTHERS:
            with self.subTest(event=event, actor=actor):
                self.assertEqual(running("node-test.yml", event, actor), {"node-test"})


if __name__ == "__main__":
    unittest.main()
