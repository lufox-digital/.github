"""Run scripts/central_queue.py and central-merge-queue.yml against recorded check lists.

The script runs for real, with gh replaced by a stub that answers the search,
the pull request read, the check list and the two mutations from a scenario
file. yq and jq are the real ones: the check programs are read from
auto-merge-deps.yml, so the check lists recorded for scripts/
test_auto_merge_deps_checks.py (fixtures/auto-merge-deps/) decide here as they
decide there. The workflow is read with yq and its run step is executed with
python3 stubbed.
"""

import copy
import datetime
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/central_queue.py"
WORKFLOW = ROOT / ".github/workflows/central-merge-queue.yml"
FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures/auto-merge-deps"
ORG = "lufox-digital"
HEAD = "0123456789abcdef0123456789abcdef01234567"
OLD_HEAD = "f" * 40

GH_STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
d = pathlib.Path(os.environ["STUB_DIR"])
args = sys.argv[1:]
scenario = json.loads((d / "scenario.json").read_text())
query = next((a[len("query="):] for a in args if a.startswith("query=")), "")
fields = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in args if "=" in a and not a.startswith("query=")}


def log(kind, **kw):
    with (d / "calls.jsonl").open("a") as out:
        out.write(json.dumps({"kind": kind, **kw}) + "\n")


def count(key):
    path = d / f"count-{key}"
    n = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(n))
    return n


def fail(message, code=1):
    print(message, file=sys.stderr)
    sys.exit(code)


if args[0] == "api" and "/contents/.github/workflows" in args[1]:
    repo_name = args[1].split("/")[2]
    log("workflows", path=args[1])
    files = scenario.get("workflows_by_repo", {}).get(repo_name, scenario["workflows"])
    broken = scenario.get("workflows_fail")
    if broken == "missing":
        fail("gh: Not Found (HTTP 404)")
    if args[1].endswith("/workflows"):
        if broken == "list":
            fail("gh: Server Error (HTTP 500)")
        print(json.dumps([{"name": n, "type": "file"} for n in files]))
    else:
        if broken == "file":
            fail("gh: Server Error (HTTP 500)")
        import base64
        print(json.dumps({"content": base64.b64encode(files[args[1].rsplit("/", 1)[1]].encode()).decode()}))
    sys.exit(0)
assert args[:2] == ["api", "graphql"], args
if "search(" in query:
    assert "--paginate" in args and "--slurp" in args, args
    log("search", q=fields["q"])
    if scenario.get("search_fail"):
        fail("HTTP 502")
    print(json.dumps(scenario["search"]))
elif "enqueuePullRequest" in query:
    assert "expectedHeadOid: $oid" in query, query
    log("enqueue", id=fields["id"], oid=fields["oid"])
    (d / "enqueue_attempted").write_text("1")
    if scenario.get("enqueue_fail"):
        if scenario.get("queued_despite_failure"):
            (d / "queued").write_text("1")  # the entry was made, only the answer was lost
        fail(scenario["enqueue_fail"])
    if scenario.get("enqueue_error"):
        # What gh does for GraphQL errors: the whole answer on stdout, the first message on stderr.
        print(json.dumps({"data": {"enqueuePullRequest": None}, "errors": scenario["enqueue_error"]}))
        fail("gh: " + scenario["enqueue_error"][0]["message"])
    (d / "queued").write_text("1")
    entry = None if scenario.get("no_entry") else {"id": "e", "position": 1}
    print(json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": entry}}}))
elif "disablePullRequestAutoMerge" in query:
    log("disable", id=fields["id"])
    if scenario.get("disable_fail"):
        fail("gh: cannot disable")
    (d / "disabled").write_text("1")
    print(json.dumps({"data": {"disablePullRequestAutoMerge": {"clientMutationId": None}}}))
elif "updatePullRequest(" in query:
    # -F body=@- : gh reads the new description from stdin.
    assert fields["body"] == "@-" and args[args.index("body=@-") - 1] == "-F", args
    log("request_rebase", id=fields["id"], body=sys.stdin.read())
    if scenario.get("rebase_fail"):
        fail(scenario["rebase_fail"])
    sent = json.loads((d / "calls.jsonl").read_text().splitlines()[-1])["body"]
    print(json.dumps({"data": {"updatePullRequest": {"pullRequest": {
        "body": scenario.get("body_after_rebase_request", sent)}}}}))
elif "userContentEdits(" in query:
    assert "--paginate" in args and "--slurp" in args, args
    log("history", number=fields["number"])
    print(json.dumps([{"data": {"repository": {"pullRequest": {"userContentEdits": {"nodes": nodes}}}}}
                      for nodes in scenario["edits"]]))
elif "parents(" in query:
    assert "--paginate" in args and "--slurp" in args, args
    log("base_commit", repo=fields["repo"], oid=fields["oid"])
    commit = scenario["base_commits"][fields["oid"]]
    print(json.dumps([{"data": {"repository": {"object": {
        "parents": {"nodes": [{"oid": commit["parent"]}] if commit.get("parent") else []},
        "statusCheckRollup": {"contexts": {"nodes": nodes}} if nodes else None}}}}
        for nodes in commit["pages"]]))
elif "compare(" in query:
    assert "--paginate" in args and "--slurp" in args, args
    n = count("facts-" + fields["number"])
    log("facts", number=fields["number"], oid=fields["oid"])
    facts = {**scenario["facts"], **scenario.get("facts_by_number", {}).get(fields["number"], {}),
             **(scenario.get("facts_second", {}) if n >= 2 else {}),
             **(scenario.get("facts_second_by_number", {}).get(fields["number"], {}) if n >= 2 else {})}
    required = facts.pop("required")
    print(json.dumps([{"data": {"repository": {"pullRequest": {**facts, "head": {"nodes": [{"commit": {
        "statusCheckRollup": {"contexts": {"nodes": nodes}}}}]}}}}} for nodes in required]))
elif "statusCheckRollup" in query:
    assert "--paginate" in args and "--slurp" in args, args
    assert "number" in fields, args
    log("checks", repo=fields["repo"], number=fields["number"])
    if scenario.get("checks_fail"):
        fail("HTTP 502")
    later = scenario.get("checks_second")
    n = count("checks")
    pages = json.loads(json.dumps(later if later and n >= 2 else scenario["checks"]))
    # The real query selects the oid of the commit the checks belong to: the pull request's head.
    oid = scenario.get("checks_oid") or (scenario.get("second_read", {}).get("headRefOid") if n >= 2 else None) \
        or scenario["pr"]["headRefOid"]
    for page in pages:
        pull = ((page.get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        for node in (pull.get("commits") or {}).get("nodes") or []:
            if node and node.get("commit") is not None:
                node["commit"]["oid"] = oid
    print(json.dumps(pages))
else:
    n = count("read")
    log("read", repo=fields["repo"], number=fields["number"])
    if n <= scenario.get("read_fail_first", 0):
        fail("HTTP 502")
    pr = json.loads(json.dumps(scenario.get("pr_by_number", {}).get(str(fields["number"]), scenario["pr"])))
    if scenario.get("gone_second") and n >= 2:
        print(json.dumps({"data": {"repository": {"pullRequest": None}}}))
        sys.exit(0)
    if scenario.get("late_label") and n >= 2:
        pr["labels"]["nodes"].append({"name": scenario["late_label"]})
    if n >= 2:
        pr.update(scenario.get("second_read", {}))
    if scenario.get("moved_on_enqueue") and (d / "enqueue_attempted").exists():
        pr["headRefOid"] = "e" * 40
    if scenario.get("read_fail_after_enqueue") and (d / "enqueue_attempted").exists():
        fail("HTTP 502")
    if scenario.get("gone_after_enqueue") and (d / "queued").exists():
        print(json.dumps({"data": {"repository": {"pullRequest": None}}}))
        sys.exit(0)
    if scenario.get("gone_after_disable") and (d / "disabled").exists():
        print(json.dumps({"data": {"repository": {"pullRequest": None}}}))
        sys.exit(0)
    if scenario.get("moved_after_disable") and (d / "disabled").exists():
        pr["headRefOid"] = "e" * 40
    if (d / "disabled").exists() and not scenario.get("stays_armed"):
        pr["autoMergeRequest"] = None
    if (d / "queued").exists() and not scenario.get("not_queued_after_enqueue") \
            and count("after_enqueue") > scenario.get("hidden_reads", 0):
        if scenario.get("merged_after_enqueue"):
            pr["state"] = "MERGED"
        else:
            pr["isInMergeQueue"] = True
    print(json.dumps({"data": {"repository": {"pullRequest": pr}}}))
"""


def ago(hours, offset=None):
    """A timestamp the given number of hours before now, as UTC ("Z") or written in an offset."""
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    if offset is None:
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    sign, hh, mm = offset[0], int(offset[1:3]), int(offset[4:6])
    zone = datetime.timezone(datetime.timedelta(hours=hh, minutes=mm) * (1 if sign == "+" else -1))
    return moment.astimezone(zone).strftime("%Y-%m-%dT%H:%M:%S") + offset


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def contexts(pages):
    for page in pages:
        yield page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
            "statusCheckRollup"]["contexts"]["nodes"]


def with_status(pages, state):
    """The pages with renovate/stability-days in the given state, replacing a recorded one."""
    pages = copy.deepcopy(pages)
    for nodes in contexts(pages):
        nodes[:] = [n for n in nodes if n.get("context") != "renovate/stability-days"]
    next(contexts(pages)).append({"__typename": "StatusContext", "context": "renovate/stability-days",
                                  "state": state})
    return pages


def without_checks(pages):
    pages = copy.deepcopy(pages)
    for nodes in contexts(pages):
        nodes[:] = []
    return pages


def pull_request(**kw):
    pr = {"id": "PR_1", "state": "OPEN", "isDraft": False, "headRefOid": HEAD, "baseRefName": "main",
          "isInMergeQueue": False, "isMergeQueueEnabled": True, "author": {"login": "renovate"},
          "labels": {"nodes": []}, "autoMergeRequest": None, "reviewDecision": None,
          "latestReviews": {"nodes": []},
          "timelineItems": {"filteredCount": 0, "nodes": []},
          "reviews": {"nodes": [{"author": {"login": "github-actions"}, "commit": {"oid": HEAD}}]}}
    pr.update(kw)
    return pr


def candidate(number=1, repo="example", queue=True):
    return {"number": number, "baseRefName": "main", "isMergeQueueEnabled": queue,
            "repository": {"nameWithOwner": f"{ORG}/{repo}"}, "author": {"login": "renovate"}}


def search_pages(*nodes, per_page=50):
    chunks = [list(nodes[i:i + per_page]) for i in range(0, len(nodes), per_page)] or [[]]
    return [{"data": {"search": {"issueCount": len(nodes), "pageInfo": {"hasNextPage": False},
                                 "nodes": chunk}}} for chunk in chunks]


GREEN = load("t3x-nr-vault-478")
CALLER = """name: Auto-merge
on: pull_request_target
jobs:
  auto-merge:
    uses: lufox-digital/.github/.github/workflows/auto-merge-deps.yml@main
"""
CONTROLLER = """jobs:
  evaluate:
    uses: lufox-digital/.github/.github/workflows/dependency-merge-controller.yml@main
"""


BASE = "ba5e" * 10
BASE_PARENT = "ba5d" * 10
RENOVATE = {"name": "renovate[bot]", "email": "29139614+renovate[bot]@users.noreply.github.com"}
GITHUB = {"name": "GitHub", "email": "noreply@github.com"}
PERSON = {"name": "Some One", "email": "someone@example.org"}
# A description as Renovate 45.60.2 writes it: the release notes are text of the dependency, and the
# section Configuration, the box and the debug comment that follow them are Renovate's.
NOTES = "Fixed a crash."
BODY = """This PR contains the following updates:

| Package | Change |
|---|---|
| [example](https://redirect.github.com/example/example) | `1.0.0` → `1.1.0` |

---

### Release Notes

<details>
<summary>example/example (example)</summary>

Fixed a crash.

</details>

---

### Configuration

📅 **Schedule**: (UTC)

- Branch creation
  - At any time (no schedule defined)
- Automerge
  - At any time (no schedule defined)

🚦 **Automerge**: Enabled.

♻ **Rebasing**: Whenever PR becomes conflicted, or you tick the rebase/retry checkbox.

🔕 **Ignore**: Close this PR and you won't be reminded about this update again.

---

 - [ ] <!-- rebase-check -->If you want to rebase/retry this PR, check this box

---

This PR was generated by [Mend Renovate](https://mend.io/renovate/).
<!--renovate-debug:eyJ0YXJnZXRCcmFuY2giOiJtYWluIn0=-->
"""
HELD_BODY = BODY.replace("**Automerge**: Enabled.", "**Automerge**: Disabled by config. Please merge this manually once you are satisfied.")
TICKED = "- [x] <!-- rebase-check -->"


def commit(hours, author=RENOVATE, committer=GITHUB):
    return {"commit": {"committedDate": ago(hours), "author": author, "committer": committer}}


def check(name, conclusion="SUCCESS", event="merge_group", hours=3, workflow=1, status="COMPLETED"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "completedAt": ago(hours), "checkSuite": {"workflowRun": {"event": event, "workflow": {"databaseId": workflow}}}}


def status(name, state="SUCCESS", hours=3):
    return {"__typename": "StatusContext", "context": name, "state": state, "createdAt": ago(hours)}


def required(*names):
    return [{"__typename": "CheckRun", "name": n, "isRequired": True} for n in names]


def failure(name="audit", hours=24.5):
    """A failed run as the head of the pull request reports it."""
    return {**check(name, "FAILURE", "pull_request", hours), "isRequired": False}


def rebase_facts(**kw):
    facts = {"state": "OPEN", "isDraft": False, "isInMergeQueue": False, "headRefOid": HEAD, "body": BODY,
             "labels": {"nodes": []}, "baseRef": {"target": {"oid": BASE}, "compare": {"behindBy": 2}},
             "all": {"totalCount": 1, "nodes": [commit(25)]},
             "required": [required("build") + [failure()]]}
    facts.update(kw)
    return facts


def base_commits(*runs, parent=None, parent_runs=()):
    """The newest base commit with these runs and, when named, its first parent."""
    commits = {BASE: {"parent": parent, "pages": [list(runs)]}}
    if parent:
        commits[parent] = {"parent": None, "pages": [list(parent_runs)]}
    return commits


def scenario(**kw):
    # A pull request whose head already contains the base commit: no rebase, unless a test says so.
    base = {"search": search_pages(candidate()), "pr": pull_request(), "checks": GREEN, "workflows": {"auto-merge.yml": CALLER},
            "facts": rebase_facts(baseRef={"target": {"oid": BASE}, "compare": {"behindBy": 0}}),
            "edits": [[]], "base_commits": base_commits(check("build"))}
    base.update(kw)
    return base


def run_script(scn, *args, env=None):
    """Run the script; return (exit code, stdout, the calls gh got, as dicts)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        (tmp / "bin").mkdir()
        gh = tmp / "bin" / "gh"
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        (tmp / "scenario.json").write_text(json.dumps(scn))
        environment = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "STUB_DIR": str(tmp),
                       "CENTRAL_QUEUE_ORG": ORG, "CENTRAL_QUEUE_RETRY_PAUSE": "0", "PYTHONDONTWRITEBYTECODE": "1",
                       "GITHUB_RUN_NUMBER": "",  # the runner's own number would rotate the order
                       **(env or {})}
        result = subprocess.run(["python3", "-I", str(SCRIPT), *args], env=environment,
                                capture_output=True, text=True)
        calls_file = tmp / "calls.jsonl"
        calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
        return result.returncode, result.stdout + result.stderr, calls


def kinds(calls):
    return [c["kind"] for c in calls]


def changes(calls):
    return [k for k in kinds(calls) if k in ("enqueue", "disable", "request_rebase")]


class DecisionTest(unittest.TestCase):
    """Which pull requests get enqueued, and that every other one is left alone."""

    def assert_skipped(self, scn, reason, args=()):
        code, output, calls = run_script(scn, *args)
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: skip - ", output)
        self.assertIn(reason, output)
        self.assertEqual(changes(calls), [], output)

    def test_an_approved_green_pull_request_is_enqueued_at_the_head_that_was_read(self):
        code, output, calls = run_script(scenario())
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: enqueue - 0123456 approved, ", output)
        self.assertEqual([c for c in calls if c["kind"] == "enqueue"],
                         [{"kind": "enqueue", "id": "PR_1", "oid": HEAD}])
        self.assertIn("Summary: 1 enqueue", output)

    def test_the_search_asks_for_open_renovate_pull_requests_of_the_organisation(self):
        _, _, calls = run_script(scenario())
        query = next(c["q"] for c in calls if c["kind"] == "search")
        for part in (f"org:{ORG}", "is:pr", "is:open", "author:app/renovate", "archived:false"):
            self.assertIn(part, query)

    def test_a_dry_run_names_the_decision_and_changes_nothing(self):
        code, output, calls = run_script(scenario(), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: would enqueue - ", output)
        self.assertIn("(dry run)", output)
        self.assertEqual(changes(calls), [])

    def test_a_pull_request_that_is_not_open_is_left_alone(self):
        for state in ("CLOSED", "MERGED"):
            with self.subTest(state=state):
                self.assert_skipped(scenario(pr=pull_request(state=state)), "not open")

    def test_a_draft_is_left_alone(self):
        self.assert_skipped(scenario(pr=pull_request(isDraft=True)), "draft")

    def test_a_pull_request_of_someone_else_is_left_alone(self):
        for login in ("dependabot", "someone", "renovate-fork"):
            with self.subTest(login=login):
                self.assert_skipped(scenario(pr=pull_request(author={"login": login})), "not a Renovate")

    def test_a_base_branch_without_a_merge_queue_is_left_alone_even_when_the_search_said_otherwise(self):
        self.assert_skipped(scenario(pr=pull_request(isMergeQueueEnabled=False)), "has no merge queue")

    def test_a_queued_pull_request_is_left_alone(self):
        self.assert_skipped(scenario(pr=pull_request(isInMergeQueue=True)), "already in the merge queue")

    def test_a_repository_that_uses_the_dependency_merge_controller_is_left_to_it(self):
        for name, files in (
                ("the controller workflow beside the caller", {"auto-merge.yml": CALLER, "controller.yml": CONTROLLER}),
                ("the controller alone", {"controller.yml": CONTROLLER}),
                ("its action called directly", {"auto-merge.yml": CALLER, "x.yaml": "jobs:\n  j:\n    steps:\n      - uses: lufox-digital/.github/.github/actions/dependency-merge-controller@main\n        with:\n          observe-only: false\n"})):
            with self.subTest(name):
                code, output, calls = run_script(scenario(workflows=files))
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: skip - repository uses dependency-merge-controller; it enqueues itself", output)
                self.assertEqual(changes(calls), [], output)

    def test_a_controller_call_counts_unless_it_only_observes(self):
        # runner.py makes no approval or mutation under observe-only: true, so auto-merge-deps stays the
        # active path there (t3x-nr-vault and t3x-nr-llm call the controller that way).
        def call(setting):
            return CONTROLLER + ("    with:\n      observe-only: " + setting + "\n" if setting is not None else "")
        for name, setting, left_alone in (
                ("observe-only true", "true", False),
                ("observe-only the string true", '"true"', False),
                ("observe-only false", "false", True),
                ("observe-only the string false", '"false"', True),
                ("observe-only missing", None, True),
                ("observe-only from an expression", "${{ inputs.observe }}", True),
                ("observe-only from an expression naming true", "${{ 'true' }}", True),
                ("observe-only capitalised, not exactly true", '"True"', True)):
            with self.subTest(name):
                files = {"auto-merge.yml": CALLER, "c.yml": call(setting)}
                code, output, calls = run_script(scenario(workflows=files), "--dry-run")
                self.assertEqual(code, 0, output)
                if left_alone:
                    self.assertIn("skip - repository uses dependency-merge-controller; it enqueues itself", output)
                else:
                    self.assertIn(f"{ORG}/example#1: would enqueue - ", output)
        with self.subTest("an observing call beside a calling one"):
            files = {"auto-merge.yml": CALLER, "a.yml": call("true"), "b.yml": call("false")}
            code, output, calls = run_script(scenario(workflows=files), "--dry-run")
            self.assertIn("skip - repository uses dependency-merge-controller; it enqueues itself", output)
        with self.subTest("the action in a step, observing"):
            step = ("jobs:\n  j:\n    steps:\n      - uses: lufox-digital/.github/.github/actions/"
                    "dependency-merge-controller@main\n        with:\n          observe-only: true\n")
            code, output, calls = run_script(scenario(workflows={"auto-merge.yml": CALLER, "s.yml": step}), "--dry-run")
            self.assertIn(f"{ORG}/example#1: would enqueue - ", output)

    def test_a_workflow_that_names_the_controller_but_cannot_be_parsed_is_an_error(self):
        files = {"auto-merge.yml": CALLER, "broken.yml": "jobs: [unclosed\n  uses: x/dependency-merge-controller.yml@main\n"}
        code, output, calls = run_script(scenario(workflows=files), "--dry-run")
        self.assertEqual(code, 1, output)
        self.assertIn("example#1: error - unreadable: ", output)

    def test_the_real_workflows_of_this_repository_are_not_skipped(self):
        # dependency-merge-controller.yml here is the reusable definition (on: workflow_call only) and
        # passes observe-only through from its inputs: it is no call. Fed through the script as the
        # workflows of lufox-digital/.github, the whole directory of this checkout gives no skip.
        folder = pathlib.Path(__file__).resolve().parent.parent / ".github/workflows"
        files = {p.name: p.read_text() for p in folder.iterdir() if p.suffix in (".yml", ".yaml")}
        self.assertIn("dependency-merge-controller.yml", files)
        search = search_pages(candidate(1, repo=".github"))
        code, output, calls = run_script(scenario(search=search, workflows=files), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/.github#1: would enqueue - ", output)

    def test_a_reusable_workflow_that_only_has_workflow_call_is_no_controller_call(self):
        definition = (CONTROLLER + "").replace("jobs:", "on:\n  workflow_call:\njobs:", 1)
        with_push = definition.replace("  workflow_call:\n", "  workflow_call:\n  push:\n")
        for name, text, skipped in (("workflow_call only", definition, False),
                                    ("workflow_call and push", with_push, True)):
            with self.subTest(name):
                code, output, calls = run_script(scenario(workflows={"auto-merge.yml": CALLER, "c.yml": text}), "--dry-run")
                self.assertEqual(code, 0, output)
                self.assertEqual("repository uses dependency-merge-controller" in output, skipped, output)

    def test_the_start_rotates_and_the_repository_decision_follows_the_rotated_order(self):
        search = search_pages(candidate(1), candidate(2), candidate(3), candidate(4, repo="other"))
        code, output, calls = run_script(scenario(search=search), "--dry-run", env={"GITHUB_RUN_NUMBER": "6"})
        self.assertEqual(code, 0, output)
        # sorted: example#1, example#2, example#3, other#4; run 6 of 4 starts at index 2
        self.assertIn("Starting at index 2 of 4 (run 6)", output)
        order = [line.split(":")[0] for line in output.splitlines() if ": would enqueue" in line]
        self.assertEqual(order, [f"{ORG}/example#3", f"{ORG}/other#4", f"{ORG}/example#1", f"{ORG}/example#2"])
        # The repository decision is made for its first ready pull request, so it follows the
        # rotated order: run 3 starts at other#4, and that repository's workflows are read first.
        code, output, calls = run_script(scenario(search=search), "--dry-run", env={"GITHUB_RUN_NUMBER": "3"})
        workflow_reads = [c["path"] for c in calls if c["kind"] == "workflows"]
        self.assertIn("/other/", workflow_reads[0], workflow_reads)
        self.assertEqual(len({p.split("/")[2] for p in workflow_reads}), 2, workflow_reads)
        # without a run number the order is the sorted one
        code, output, calls = run_script(scenario(search=search), "--dry-run", env={"GITHUB_RUN_NUMBER": ""})
        self.assertIn("Starting at index 0 of 4", output)
        order = [line.split(":")[0] for line in output.splitlines() if ": would enqueue" in line]
        self.assertEqual(order[0], f"{ORG}/example#1")

    def load_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("central_queue_deadline", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_a_call_is_capped_at_the_time_left_and_not_started_under_thirty_seconds(self):
        import unittest.mock
        module = self.load_module()
        seen = []

        class Done:
            returncode, stdout, stderr = 0, "ok", ""

        def fake(command, **kwargs):
            seen.append(kwargs["timeout"])
            return Done()

        with unittest.mock.patch.object(module.subprocess, "run", fake):
            module.DEADLINE = None
            self.assertEqual(module.run(["gh"]), "ok")
            self.assertEqual(seen[-1], module.CALL_TIMEOUT_SECONDS)
            module.DEADLINE = module.time.monotonic() + 1000
            module.run(["gh"])
            self.assertEqual(seen[-1], module.CALL_TIMEOUT_SECONDS)
            module.DEADLINE = module.time.monotonic() + 45
            module.run(["gh"])
            self.assertLessEqual(seen[-1], 45)
            self.assertGreater(seen[-1], 40)
            before = len(seen)
            module.DEADLINE = module.time.monotonic() + 29
            with self.assertRaises(module.OutOfTime):
                module.run(["gh"])
            self.assertEqual(len(seen), before, "a call was started with under 30 seconds left")

    def test_a_pull_request_that_runs_out_of_time_mid_decision_ends_the_run_with_unfinished(self):
        import unittest.mock
        module = self.load_module()
        search = search_pages(candidate(1), candidate(2), candidate(3))
        calls = []

        def evaluate(programs, owner, repo, number, dry_run):
            calls.append(number)
            if number == 2:
                raise module.OutOfTime("12 seconds left")
            return "skip", "x"

        module.candidates = lambda org: [n for page in search for n in page["data"]["search"]["nodes"]]
        module.Programs = lambda: type("P", (), {"repository_skip": lambda self, o, r: None})()
        module.evaluate = evaluate
        import contextlib, io
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict(os.environ, {"GITHUB_RUN_NUMBER": ""}):
            code = module.main(["--org", ORG, "--dry-run"])
        self.assertEqual(code, 1)
        self.assertEqual(calls, [1, 2])
        self.assertIn("2 pull request(s) wait for the next run", out.getvalue())
        self.assertIn(f"{ORG}/example#1: skip - x", out.getvalue())

    def test_a_repository_without_a_caller_of_auto_merge_deps_is_skipped(self):
        for name, files in (
                ("no workflows with a call", {"ci.yml": "jobs:\n  t:\n    uses: lufox-digital/.github/.github/workflows/node-ci.yml@main\n"}),
                ("only a comment mentioning it", {"a.yml": "# uses: lufox-digital/.github/.github/workflows/auto-merge-deps.yml@main\njobs: {}\n"}),
                ("no workflow files", {})):
            with self.subTest(name):
                code, output, calls = run_script(scenario(workflows=files))
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: skip - repository has no workflow calling auto-merge-deps.yml", output)
                self.assertEqual(changes(calls), [], output)
        code, output, calls = run_script(scenario(workflows_fail="missing"))
        self.assertEqual(code, 0, output)
        self.assertIn("skip - repository has no workflow calling auto-merge-deps.yml", output)

    def test_the_repository_that_hosts_auto_merge_deps_counts_through_its_self_trigger(self):
        own = (pathlib.Path(__file__).resolve().parent.parent / ".github/workflows/auto-merge-deps.yml").read_text()
        for name, files, skipped in (
                ("the real file with its pull_request_target trigger", {"auto-merge-deps.yml": own}, False),
                ("a list of triggers", {"auto-merge-deps.yml": "on: [push, pull_request_target]\njobs: {}\n"}, False),
                ("a single trigger", {"auto-merge-deps.yml": "on: pull_request_target\njobs: {}\n"}, False),
                ("the trigger removed", {"auto-merge-deps.yml": own.replace("pull_request_target: # zizmor: ignore[dangerous-triggers]", "pull_request:")}, True),
                ("only workflow_call", {"auto-merge-deps.yml": "on:\n  workflow_call:\njobs: {}\n"}, True),
                ("the trigger named in a comment only", {"auto-merge-deps.yml": "# on: pull_request_target\non: push\njobs: {}\n"}, True),
                ("the trigger in another file", {"other.yml": "on: pull_request_target\njobs: {}\n"}, True)):
            with self.subTest(name):
                self.assertEqual(own.count("pull_request_target: # zizmor"), 1)
                code, output, calls = run_script(scenario(workflows=files), "--dry-run")
                self.assertEqual(code, 0, output)
                if skipped:
                    self.assertIn("skip - repository has no workflow calling auto-merge-deps.yml", output)
                else:
                    self.assertIn(f"{ORG}/example#1: would enqueue - ", output)

    def test_the_caller_is_read_from_the_parsed_jobs(self):
        printed = ("jobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n"
                   "          uses: lufox-digital/.github/.github/workflows/auto-merge-deps.yml@main\n")
        quoted = 'jobs:\n  a:\n    "uses": lufox-digital/.github/.github/workflows/auto-merge-deps.yml@main\n'
        for name, text, skipped in (("a quoted uses key", quoted, False),
                                    ("a run block that only prints the line", printed, True)):
            with self.subTest(name):
                code, output, calls = run_script(scenario(workflows={"a.yml": text}), "--dry-run")
                self.assertEqual(code, 0, output)
                self.assertEqual("repository has no workflow calling auto-merge-deps.yml" in output, skipped, output)

    def test_checks_that_describe_another_commit_than_the_head_stop_it(self):
        self.assert_skipped(scenario(checks_oid="d" * 40), f"the checks describe ddddddd, not the head {HEAD[:7]}")

    def test_a_pull_request_that_moved_after_the_enqueue_call_is_no_success(self):
        # The answer carried no entry; the read-back finds the queue flag on a newer head.
        code, output, calls = run_script(scenario(no_entry=True, moved_on_enqueue=True))
        self.assertEqual(code, 0, output)
        self.assertIn("skip - head moved from 0123456 to eeeeeee after the enqueue call", output)
        self.assertNotIn(": enqueue - ", output)

    def test_a_failed_workflow_read_is_an_error_for_each_pull_request_of_the_repository(self):
        for broken in ("list", "file"):
            with self.subTest(broken):
                search = search_pages(candidate(1), candidate(2), candidate(3, repo="other"))
                code, output, calls = run_script(scenario(search=search, workflows_fail=broken,
                                                          pr_by_number={"3": pull_request()}))
                self.assertEqual(code, 1, output)
                self.assertIn("example#1: error - unreadable: could not read the workflows of", output) if broken == "list" \
                    else self.assertIn("example#1: error - unreadable: could not read auto-merge.yml of", output)
                self.assertIn("example#2: error - ", output)
                self.assertEqual(changes(calls), [], output)

    def test_the_workflows_of_a_repository_are_read_once_per_run(self):
        search = search_pages(candidate(1), candidate(2), candidate(3))
        code, output, calls = run_script(scenario(search=search), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(len([c for c in calls if c["kind"] == "workflows"]), 2, output)

    def test_no_workflow_is_read_for_a_pull_request_that_is_not_ready(self):
        for name, scn in (
                ("held", scenario(pr=pull_request(labels={"nodes": [{"name": "deps-major"}]}))),
                ("not approved", scenario(pr=pull_request(reviews={"nodes": []}))),
                ("a failed check", scenario(checks=load("t3x-contexts-221"))),
                ("a pending check", scenario(checks=load("t3x-nr-llm-1197")))):
            for broken in (None, "list"):
                with self.subTest(name, broken=broken):
                    code, output, calls = run_script({**scn, "workflows_fail": broken})
                    self.assertEqual(code, 0, output)
                    self.assertIn("example#1: skip - ", output)
                    self.assertNotIn("workflows", kinds(calls), output)

    def test_the_repository_is_decided_before_an_armed_request_is_cleared(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18T07:00:00Z"})
        for name, change, code_wanted, line in (
                ("the controller", {"workflows": {"a.yml": CALLER, "c.yml": CONTROLLER}}, 0,
                 "example#1: skip - repository uses dependency-merge-controller; it enqueues itself"),
                ("no caller", {"workflows": {}}, 0, "example#1: skip - repository has no workflow calling"),
                ("unreadable workflows", {"workflows_fail": "file"}, 1, "example#1: error - unreadable: ")):
            for args in ((), ("--dry-run",)):
                with self.subTest(name, args=args):
                    code, output, calls = run_script(scenario(pr=armed, **change), *args)
                    self.assertEqual(code, code_wanted, output)
                    self.assertIn(line, output)
                    self.assertEqual(changes(calls), [], output)

    def test_the_auto_merge_deps_job_must_have_succeeded_on_the_head(self):
        def without(pages, keep):
            pages = copy.deepcopy(pages)
            for page in pages:
                for commit in page["data"]["repository"]["pullRequest"]["commits"]["nodes"]:
                    nodes = commit["commit"]["statusCheckRollup"]["contexts"]["nodes"]
                    nodes[:] = [n for n in nodes if not (n.get("name") or "").endswith("Auto-merge dependency PRs")
                                or keep(n)]
            return pages
        def other_state(status, conclusion):
            def keep(node):
                node["status"], node["conclusion"] = status, conclusion
                return True
            return keep
        for name, pages in (
                ("no such check run", without(GREEN, lambda n: False)),
                ("it skipped", without(GREEN, other_state("COMPLETED", "SKIPPED"))),
                ("it failed", without(GREEN, other_state("COMPLETED", "FAILURE"))),
                ("it is still running", without(GREEN, other_state("IN_PROGRESS", None)))):
            with self.subTest(name):
                code, output, calls = run_script(scenario(checks=pages))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - ", output)
                self.assertEqual(changes(calls), [], output)
        # the recorded green list carries the job's check run and is enqueued
        code, output, calls = run_script(scenario())
        self.assertEqual(changes(calls), ["enqueue"], output)

    def test_each_hold_label_stops_it(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label=label):
                labels = {"nodes": [{"name": "dependencies"}, {"name": label}]}
                self.assert_skipped(scenario(pr=pull_request(labels=labels)), f"hold label {label}")

    def test_an_approval_of_another_commit_does_not_count(self):
        reviews = {"nodes": [{"author": {"login": "github-actions"}, "commit": {"oid": OLD_HEAD}}]}
        self.assert_skipped(scenario(pr=pull_request(reviews=reviews)), "no approval of 0123456")

    def test_an_approval_by_someone_else_does_not_count(self):
        reviews = {"nodes": [{"author": {"login": "someone"}, "commit": {"oid": HEAD}}]}
        self.assert_skipped(scenario(pr=pull_request(reviews=reviews)), "no approval of 0123456")

    def test_a_pull_request_without_any_approval_is_left_alone(self):
        self.assert_skipped(scenario(pr=pull_request(reviews={"nodes": []})), "no approval of 0123456")

    def test_a_failed_check_stops_it(self):
        self.assert_skipped(scenario(checks=load("t3x-contexts-221")), "failed: ")

    def test_a_cancelled_check_without_a_replacement_stops_it(self):
        self.assert_skipped(scenario(checks=load("ldap-manager-717")), "cancelled without a replacement")

    def test_a_pending_check_stops_it(self):
        pages = copy.deepcopy(GREEN)
        node = next(n for nodes in contexts(pages) for n in nodes if n.get("status") == "COMPLETED")
        node["status"], node["conclusion"] = "IN_PROGRESS", None
        self.assert_skipped(scenario(checks=pages), "check(s) pending")

    def test_a_list_with_only_the_auto_merge_check_stops_it(self):
        pages = copy.deepcopy(GREEN)
        for nodes in contexts(pages):
            nodes[:] = [n for n in nodes if (n.get("name") or "").endswith("Auto-merge dependency PRs")]
        self.assertTrue(any(n for nodes in contexts(pages) for n in nodes), "the fixture keeps the job's check run")
        self.assert_skipped(scenario(checks=pages), "no checks reported yet")

    def test_an_empty_check_list_stops_it(self):
        self.assert_skipped(scenario(checks=without_checks(GREEN)), "no checks reported yet")

    def test_a_stability_status_that_has_not_passed_stops_it(self):
        for state in ("PENDING", "FAILURE", "ERROR"):
            with self.subTest(state=state):
                self.assert_skipped(scenario(checks=with_status(GREEN, state)),
                                    f"renovate/stability-days is {state.lower()}")

    def test_a_passed_stability_status_is_named_and_a_missing_one_is_said_to_be_missing(self):
        _, output, _ = run_script(scenario(checks=with_status(GREEN, "SUCCESS")))
        self.assertIn("renovate/stability-days passed", output)
        _, output, _ = run_script(scenario())
        self.assertIn("no renovate/stability-days status", output)

    def test_a_review_asking_for_changes_after_the_approval_stops_it(self):
        # The bot's approval of the head commit stays; a person's later review does not erase it.
        for pr in (pull_request(reviewDecision="CHANGES_REQUESTED"),
                   pull_request(latestReviews={"nodes": [{"state": "CHANGES_REQUESTED", "author": {"login": "someone"}}]}),
                   pull_request(reviewDecision="APPROVED", latestReviews={"nodes": [
                       {"state": "APPROVED", "author": {"login": "github-actions"}},
                       {"state": "CHANGES_REQUESTED", "author": {"login": "someone"}}]})):
            with self.subTest(pr=pr["reviewDecision"], reviews=len(pr["latestReviews"]["nodes"])):
                self.assert_skipped(scenario(pr=pr), "changes requested")

    def test_an_approving_or_commenting_review_does_not_stop_it(self):
        pr = pull_request(reviewDecision="APPROVED", latestReviews={"nodes": [
            {"state": "APPROVED", "author": {"login": "github-actions"}},
            {"state": "COMMENTED", "author": {"login": "someone"}}]})
        code, output, calls = run_script(scenario(pr=pr))
        self.assertEqual(code, 0, output)
        self.assertEqual(changes(calls), ["enqueue"])

    def test_an_armed_auto_merge_request_is_cleared_before_the_enqueue(self):
        code, output, calls = run_script(scenario(pr=pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})))
        self.assertEqual(code, 0, output)
        self.assertEqual(changes(calls), ["disable", "enqueue"])
        self.assertIn(": enqueue - ", output)

    def test_an_armed_request_that_cannot_be_cleared_is_an_error_and_nothing_is_enqueued(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed, stays_armed=True))
        self.assertEqual(code, 1, output)
        self.assertIn("could not be cleared", output)
        self.assertNotIn("enqueue", kinds(calls))
        code, output, calls = run_script(scenario(pr=armed, disable_fail=True))
        self.assertEqual(code, 1, output)
        self.assertNotIn("enqueue", kinds(calls))

    def test_a_dry_run_clears_nothing_and_says_it_would(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertIn("would clear an armed auto-merge request", output)
        self.assertEqual(changes(calls), [])

    def test_a_branch_that_moved_while_the_request_was_cleared_is_not_enqueued(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed, moved_after_disable=True))
        self.assertEqual(code, 0, output)
        # The new head has no approval of the bot, so the decision itself changed.
        self.assertIn("no approval of eeeeee", output)
        self.assertIn("the decision changed while it was checked", output)
        self.assertNotIn("enqueue", kinds(calls))

    def test_a_branch_that_moved_to_an_approved_head_is_not_enqueued_on_the_old_checks(self):
        new = "e" * 40
        approved = {"nodes": [{"author": {"login": "github-actions"}, "commit": {"oid": new}}]}
        code, output, calls = run_script(scenario(second_read={"headRefOid": new, "reviews": approved}))
        self.assertEqual(code, 0, output)
        self.assertIn("skip - the branch moved while it was checked", output)
        self.assertEqual(changes(calls), [], output)

    # Each string is a wording GitHub was seen to use; the comment names where.
    STATE_REFUSALS = (
        # github/gh-stack#323 (event log of a refused merge)
        "gh: Pull Request is not mergeable",
        # RapierCraftStudios/ForgeDock#4158 (raw GraphQL error, mutation name appended)
        "gh: GraphQL: Pull request is not mergeable: the base branch policy prohibits the merge (mergePullRequest)",
        # cli/cli#9145 (what gh pr merge prints, also with Require conversation resolution on)
        "gh: X Pull request #84 is not mergeable: the base branch policy prohibits the merge.",
        # github/gh-stack#323
        "gh: At least 1 approving review is required by reviewers with write access.",
        "gh: At least 2 approving reviews are required by reviewers with write access.",
        # github/gh-stack#323 and cli/cli#8971 (debug log of gh pr merge --admin)
        "gh: Waiting on code owner review from org/team.",
        "gh: Changes must be made through the merge queue Waiting on code owner review from xxxx/yyyy.",
        # github/gh-stack#323
        "gh: Waiting on required approvals from org/team.",
        "gh: Waiting on 1 reapproval from someone other than the last pusher.",
        "gh: Review from someone is stale because it was submitted before the merge base changed.",
        # RapierCraftStudios/ForgeDock#4158 (a ruleset block; the check name is made up)
        'gh: Repository rule violations found Required status check "build" is expected.',
        # RapierCraftStudios/ForgeDock#4158 (the second half alone; the check name is made up)
        'gh: Required status check "build" is expected.',
        # github/gh-stack#323 (the line alone, as gh stack merge prints it)
        "gh: merge failed: Repository rule violations found",
        # The same sentence as cli/cli#9145 without its first half, so only the policy words match.
        "gh: the base branch policy prohibits the merge (mergePullRequest)",
        # No raw GitHub string for an enqueue of a queued pull request was found (searched
        # 2026-12-18); these are the wordings the review of this change named, with and
        # without a character after the last word.
        "gh: Pull request is already queued.",
        "gh: Pull request is already queued",
        "gh: Pull request is already in the merge queue",
        # Kept from the first version of this test, source not recorded.
        "gh: Merge conflict between base and head",
        "gh: Changes requested",
    )

    def test_a_refusal_about_the_pull_requests_own_state_is_a_decision(self):
        for message in self.STATE_REFUSALS:
            with self.subTest(message=message):
                code, output, calls = run_script(scenario(enqueue_fail=message))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - enqueue refused", output)

    def test_everything_else_that_makes_the_enqueue_fail_is_an_error(self):
        # A missing permission, a rate limit, a bad credential, a server or transport fault and
        # a message nobody classified are not decisions about the pull request.
        for message in ("HTTP 502", "gh: Resource not accessible by integration",
                        "gh: Resource not accessible by integration (HTTP 403)", "gh: Bad credentials (HTTP 401)",
                        "gh: You have exceeded a secondary rate limit (HTTP 403)", "gh: API rate limit exceeded (HTTP 429)",
                        "error connecting to api.github.com", "gh: Something went wrong while executing your query",
                        "gh: boom", "gh: Pull request is not mergeable (HTTP 403)",
                        "gh: Pull request is not mergeable (HTTP 429)",
                        "gh: Pull request is not mergeable: API rate limit exceeded",
                        "gh: Pull request is not mergeable: abuse detection triggered",
                        "gh: Resource not accessible by integration: pull request is not mergeable",
                        # A word that merely contains a pattern word is no state refusal.
                        "gh: Your queued request is unalready queuedness", "gh: unalready queued.",
                        "gh: nothing is not mergeables here"):
            with self.subTest(message=message):
                code, output, calls = run_script(scenario(enqueue_fail=message))
                self.assertEqual(code, 1, output)
                self.assertIn(f"::warning::{ORG}/example#1: error - enqueue failed", output)

    def test_a_refusal_for_the_missing_workflows_permission_is_an_error_that_says_so(self):
        # auto-merge-deps.yml quotes it (comment above its gh pr merge --auto): a pull request that
        # changes .github/workflows is refused for a token without the workflows permission.
        message = "gh: refusing to allow a GitHub App to create or update workflow ... without `workflows` permission"
        code, output, calls = run_script(scenario(enqueue_fail=message))
        self.assertEqual(code, 1, output)
        self.assertIn("error - enqueue failed: the App token lacks the workflows permission", output)
        self.assertEqual(changes(calls), ["enqueue"])

    def test_an_enqueue_whose_answer_was_lost_is_a_success_when_the_pull_request_shows_it(self):
        # The mutation raised, but the re-read shows the expected head in the queue or merged.
        for name, extra in (("in the queue", {}), ("merged", {"merged_after_enqueue": True})):
            with self.subTest(name):
                code, output, calls = run_script(scenario(enqueue_fail="HTTP 502", queued_despite_failure=True, **extra))
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: enqueue - ", output)
        # The same failure with a pull request that is not in the queue stays an error.
        code, output, calls = run_script(scenario(enqueue_fail="HTTP 502"))
        self.assertEqual(code, 1, output)
        self.assertIn("error - enqueue failed", output)

    def test_a_pull_request_that_merged_at_once_is_a_success(self):
        # A queue with nothing ahead can merge it before the read-back (state MERGED, not queued).
        code, output, calls = run_script(scenario(merged_after_enqueue=True, no_entry=True))
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: enqueue - ", output)
        self.assertIn("merged at once", output)

    def removed(self, *events):
        """Run with these removal events, given as (created, reason) pairs."""
        nodes = [{"createdAt": created, "reason": reason} for created, reason in events]
        return run_script(scenario(pr=pull_request(timelineItems={"filteredCount": len(nodes), "nodes": nodes})))

    # Reasons of the removal events of the Renovate pull requests of the organisation, measured
    # 2026-12-18 (1000 results, open and merged): merged 754, checks_timed_out 159, failed_checks 27,
    # manual 3, merge_conflict 3. The open ones carried checks_timed_out (5) and merge_conflict (1).

    def test_a_removal_for_checks_that_timed_out_waits_only_2_hours(self):
        code, output, calls = self.removed((ago(1.9), "checks_timed_out"))
        self.assertEqual(code, 0, output)
        self.assertIn("(checks_timed_out); it is tried again at most once per 2 hours, next after ", output)
        self.assertEqual(changes(calls), [], output)
        code, output, calls = self.removed((ago(2.1), "checks_timed_out"))
        self.assertEqual((code, changes(calls)), (0, ["enqueue"]), output)

    def test_any_other_removal_waits_24_hours_and_is_then_tried_once_more(self):
        for reason in ("failed_checks", "merge_conflict", "merged", "a_reason_nobody_recorded", None):
            with self.subTest(f"{reason} 23 hours ago"):
                code, output, calls = self.removed((ago(23), reason))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - the merge queue removed it on ", output)
                self.assertIn(f"({reason or 'no reason'}); it is tried again at most once per 24 hours, next after ", output)
                self.assertEqual(changes(calls), [], output)
            with self.subTest(f"{reason} 25 hours ago"):
                code, output, calls = self.removed((ago(25), reason))
                self.assertEqual(code, 0, output)
                self.assertEqual(changes(calls), ["enqueue"], output)

    def test_the_latest_removal_decides(self):
        for name, events, outcome in (
                ("a fresh timeout after an old one", [(ago(40), "checks_timed_out"), (ago(1), "checks_timed_out")], []),
                ("a fresh failure after an old person", [(ago(90), "manual"), (ago(1), "failed_checks")], []),
                ("a failure after a timeout", [(ago(5), "checks_timed_out"), (ago(3), "failed_checks")], []),
                ("a timeout after a failure", [(ago(5), "failed_checks"), (ago(3), "checks_timed_out")], ["enqueue"]),
                ("a timeout after a person", [(ago(5), "manual"), (ago(1), "checks_timed_out")], []),
                ("a person after a timeout", [(ago(90), "checks_timed_out"), (ago(80), "manual")], []),
                ("the latest listed first", [(ago(1), "failed_checks"), (ago(40), "failed_checks")], []),
                ("two old removals", [(ago(90), "failed_checks"), (ago(40), "merge_conflict")], ["enqueue"]),
                ("a person long ago, then a failure a day ago", [(ago(90), "manual"), (ago(25), "failed_checks")], ["enqueue"])):
            with self.subTest(name):
                code, output, calls = self.removed(*events)
                self.assertEqual(code, 0, output)
                self.assertEqual(changes(calls), outcome, output)

    def labelled(self, *events, **kw):
        nodes = [{"createdAt": created, "reason": reason} for created, reason in events]
        return pull_request(timelineItems={"filteredCount": len(nodes), "nodes": nodes}, **kw)

    def test_a_removal_by_a_person_is_never_enqueued_by_this_job(self):
        message = "skip - removed from the queue by a person; enqueue it by hand or close it"
        for args in ((), ("--dry-run",)):
            for age in (1, 25, 24 * 90):
                with self.subTest(hours=age, args=args):
                    code, output, calls = run_script(scenario(pr=self.labelled((ago(age), "manual"))), *args)
                    self.assertEqual(code, 0, output)
                    self.assertIn(message, output)
                    self.assertEqual(changes(calls), [], output)
                    self.assertEqual(kinds(calls).count("label"), 0, output)

    def test_a_removal_by_a_person_leaves_a_newer_head_to_a_person_too(self):
        # No approval, head or date of a newer head is compared: the latest removal decides.
        code, output, calls = run_script(scenario(pr=self.labelled((ago(24 * 30), "manual"), (ago(24 * 60), "failed_checks"))))
        self.assertIn("skip - removed from the queue by a person", output)
        self.assertEqual(changes(calls), [], output)

    def test_no_other_removal_is_held_for_a_person(self):
        for reason in ("checks_timed_out", "failed_checks", "merge_conflict", None):
            with self.subTest(reason):
                code, output, calls = run_script(scenario(pr=self.labelled((ago(1), reason))))
                self.assertEqual(code, 0, output)
                self.assertNotIn("by a person", output)

    def test_a_hold_label_set_after_the_first_read_stops_the_enqueue(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label):
                code, output, calls = run_script(scenario(late_label=label))
                self.assertEqual(code, 0, output)
                self.assertIn(f"skip - hold label {label}; the first read said it was eligible, the decision "
                              "changed while it was checked", output)
                self.assertEqual(changes(calls), [], output)

    def test_every_condition_is_decided_again_on_the_read_before_the_enqueue(self):
        for name, change, reason in (
                ("closed", {"state": "CLOSED"}, "not open (closed)"),
                ("merged", {"state": "MERGED"}, "not open (merged)"),
                ("draft", {"isDraft": True}, "draft"),
                ("queued", {"isInMergeQueue": True}, "already in the merge queue"),
                ("changes requested", {"reviewDecision": "CHANGES_REQUESTED"}, "changes requested"),
                ("queue switched off", {"isMergeQueueEnabled": False}, "has no merge queue")):
            with self.subTest(name):
                code, output, calls = run_script(scenario(second_read=change))
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: skip - ", output)
                self.assertIn(reason, output)
                self.assertIn("the decision changed while it was checked", output)
                self.assertEqual(changes(calls), [], output)

    def test_an_auto_merge_request_armed_between_the_reads_is_not_enqueued_over(self):
        code, output, calls = run_script(scenario(second_read={"autoMergeRequest": {"enabledAt": "2026-12-18"}}))
        self.assertEqual(code, 0, output)
        self.assertIn("skip - an auto-merge request was armed while it was checked", output)
        self.assertEqual(changes(calls), [], output)

    def test_a_check_that_turned_red_between_the_reads_stops_the_enqueue(self):
        # The checks are read again with the second read.
        code, output, calls = run_script(scenario(checks_second=load("t3x-contexts-221")))
        self.assertEqual(code, 0, output)
        self.assertIn("skip - failed: ", output)
        self.assertIn("the decision changed while it was checked", output)
        self.assertEqual(changes(calls), [], output)

    def test_removal_times_are_compared_as_instants_whatever_offset_they_are_written_in(self):
        # createdAt is parsed with its offset: written as text, "-12:00" makes a later instant look
        # earlier than a UTC one, and a text comparison would pick the wrong latest removal.
        # Latest is the one 20 hours ago (skip); the text comparison would take the one 25 hours ago.
        code, output, calls = self.removed((ago(25), "failed_checks"), (ago(20, "-12:00"), "failed_checks"))
        self.assertEqual(code, 0, output)
        self.assertEqual(changes(calls), [], output)
        # A lone removal 20 hours ago in -12:00 is read as an instant 20 hours ago, not 32.
        code, output, calls = self.removed((ago(20, "-12:00"), "failed_checks"))
        self.assertEqual(changes(calls), [], output)
        # And one 26 hours ago in +14:00 is old enough, though its text reads as 12 hours ago.
        code, output, calls = self.removed((ago(26, "+14:00"), "failed_checks"))
        self.assertEqual(changes(calls), ["enqueue"], output)

    def test_a_removal_without_a_date_holds_the_pull_request(self):
        items = {"filteredCount": 1, "nodes": [{"reason": "checks_timed_out"}]}
        code, output, calls = run_script(scenario(pr=pull_request(timelineItems=items)))
        self.assertEqual(code, 0, output)
        self.assertIn("skip - the merge queue removed it 1 time(s) before and the date is unknown", output)
        self.assertEqual(changes(calls), [], output)

    def test_a_head_without_any_check_is_a_skip_and_not_a_crash(self):
        # GitHub answers statusCheckRollup: null for a head no check has reported on.
        for name, mutate in (("rollup null", lambda c: c.update(statusCheckRollup=None)),
                             ("no contexts", lambda c: c.update(statusCheckRollup={"contexts": None}))):
            with self.subTest(name):
                pages = copy.deepcopy(GREEN)
                for page in pages:
                    mutate(page["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"])
                code, output, calls = run_script(scenario(checks=pages))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - no checks reported yet", output)
                self.assertEqual(changes(calls), [], output)
        for nodes in ([], None):
            with self.subTest(commits=nodes):
                pages = copy.deepcopy(GREEN)
                for page in pages:
                    page["data"]["repository"]["pullRequest"]["commits"]["nodes"] = nodes
                code, output, calls = run_script(scenario(checks=pages))
                self.assertEqual(code, 0, output)
                self.assertEqual(changes(calls), [], output)

    def test_an_unexpected_failure_on_one_pull_request_is_its_error_and_the_next_one_is_decided(self):
        scn = scenario(search=search_pages(candidate(1), candidate(2)),
                       pr_by_number={"1": pull_request(labels=None)})
        code, output, calls = run_script(scn, "--dry-run")
        self.assertEqual(code, 1, output)
        self.assertIn(f"::warning::{ORG}/example#1: error - unexpected TypeError", output)
        self.assertIn(f"{ORG}/example#2: would enqueue - ", output)
        self.assertIn("Summary: 1 error, 1 would enqueue", output)

    def test_a_pull_request_that_is_gone_after_the_request_was_cleared_is_an_error(self):
        armed = pull_request(autoMergeRequest={"enabledAt": "2026-12-18"})
        code, output, calls = run_script(scenario(pr=armed, gone_after_disable=True))
        self.assertEqual(code, 1, output)
        self.assertIn("error - the pull request could not be read again", output)
        self.assertNotIn("enqueue", kinds(calls))

    def test_the_entry_the_mutation_returned_is_the_success_and_its_position_is_logged(self):
        # The read-back may lag behind the mutation, so an entry with an id is enough: after the two
        # reads before the enqueue (the decision and the last look at labels and head) no read follows.
        code, output, calls = run_script(scenario(not_queued_after_enqueue=True))
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: enqueue - 0123456 approved, ", output)
        self.assertIn("queue position 1", output)
        self.assertEqual(kinds(calls).count("read"), 2, output)

    def test_without_an_entry_the_read_back_is_tried_three_times_before_it_is_an_error(self):
        for hidden, code_expected, reads in ((0, 0, 3), (2, 0, 5), (3, 1, 5)):
            with self.subTest(hidden_reads=hidden):
                code, output, calls = run_script(scenario(no_entry=True, hidden_reads=hidden))
                self.assertEqual(code, code_expected, output)
                self.assertEqual(kinds(calls).count("read"), reads, output)
                if code_expected:
                    self.assertIn("error - the enqueue call succeeded but the pull request is not in the queue", output)

    def test_an_unprocessable_error_or_a_known_wording_is_a_skip(self):
        enqueue = ["enqueuePullRequest"]
        for source, errors in (
                ("Spoken-Margins/spoken-margins-native#5162 (type and text as the reporter quoted them)",
                 [{"type": "UNPROCESSABLE", "path": enqueue,
                   "message": 'Pull request Required status check "merge policy" is expected.'}]),
                ("an unknown wording of the type UNPROCESSABLE, as for unresolved conversations",
                 [{"type": "UNPROCESSABLE", "message": "Something GitHub has not worded this way before."}]),
                ("a known wording without a type",
                 [{"path": enqueue, "message": "Pull request is not mergeable"}])):
            with self.subTest(source):
                code, output, calls = run_script(scenario(enqueue_error=errors))
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: skip - enqueue refused: " + errors[0]["message"][:40], output)
                self.assertEqual(changes(calls), ["enqueue"], output)

    def test_any_other_error_stays_an_error_even_on_the_mutation_path(self):
        enqueue = ["enqueuePullRequest"]
        for errors in ([{"type": "INTERNAL", "path": enqueue, "message": "Something went wrong"}],
                       [{"path": enqueue, "message": "Quite another sentence."}],
                       [{"type": "NOT_FOUND", "path": enqueue, "message": "Quite another sentence."}],
                       # Aiden-HQ/AidenHQ#3187 quoted this text without a type: unknown, so an error.
                       [{"path": enqueue, "message": "This pull request is part of a stack and must be enqueued "
                                                     "using the asynchronous merge REST API."}],
                       [{"type": "FORBIDDEN", "path": enqueue, "message": "Quite another sentence."}],
                       [{"type": "INSUFFICIENT_SCOPES", "path": enqueue, "message": "Quite another sentence."}],
                       [{"type": "RATE_LIMITED", "path": enqueue, "message": "Quite another sentence."}],
                       [{"type": "UNAUTHORIZED", "message": "Quite another sentence."}],
                       # A fault type wins over a wording that alone would be a refusal.
                       [{"type": "FORBIDDEN", "path": enqueue, "message": "Pull request is not mergeable"}],
                       [{"type": "UNPROCESSABLE", "path": enqueue, "message": "Resource not accessible by integration"}],
                       [{"path": enqueue, "message": "You have exceeded a secondary rate limit"}]):
            with self.subTest(errors[0]):
                code, output, calls = run_script(scenario(enqueue_error=errors))
                self.assertEqual(code, 1, output)
                self.assertIn("error - enqueue failed", output)

    def test_a_pull_request_that_cannot_be_read_back_after_the_enqueue_is_an_error(self):
        code, output, calls = run_script(scenario(gone_after_enqueue=True, no_entry=True))
        self.assertEqual(code, 1, output)
        self.assertIn("error - the enqueue call succeeded but the pull request could not be read back", output)

    def test_a_head_that_moved_during_a_refused_enqueue_is_a_skip_whatever_the_message_says(self):
        # The wording of the stale expectedHeadOid refusal is not recorded anywhere, so none is assumed.
        for message in ("gh: a wording nobody has seen", "HTTP 502", "gh: Pull request is not mergeable",
                        "gh: Resource not accessible by integration"):
            with self.subTest(message):
                code, output, calls = run_script(scenario(enqueue_fail=message, moved_on_enqueue=True))
                self.assertEqual(code, 0, output)
                self.assertIn("skip - head moved from 0123456 to eeeeeee while it was enqueued", output)
        # Control: the same refusals with the head where it was keep their classification.
        code, output, calls = run_script(scenario(enqueue_fail="gh: a wording nobody has seen"))
        self.assertEqual(code, 1, output)
        self.assertIn("error - enqueue failed", output)

    def test_a_refused_enqueue_that_cannot_be_checked_for_a_moved_head_keeps_its_classification(self):
        for message, code_expected, text in (("gh: a wording nobody has seen", 1, "error - enqueue failed"),
                                             ("gh: Pull request is not mergeable", 0, "skip - enqueue refused")):
            with self.subTest(message):
                code, output, calls = run_script(scenario(enqueue_fail=message, read_fail_after_enqueue=True))
                self.assertEqual(code, code_expected, output)
                self.assertIn(text, output)


        code, output, _ = run_script(scenario(not_queued_after_enqueue=True, no_entry=True))
        self.assertEqual(code, 1, output)
        self.assertIn("not in the queue", output)


def red(name="audit"):
    """The green list with one failed check."""
    pages = copy.deepcopy(GREEN)
    next(contexts(pages)).append({"__typename": "CheckRun", "databaseId": 1, "name": name, "status": "COMPLETED",
                                  "conclusion": "FAILURE", "checkSuite": {"workflowRun": {
                                      "databaseId": 1, "event": "pull_request", "workflow": {"databaseId": 1}}}})
    return pages


def red_scenario(**kw):
    """Red on "audit" behind a base branch on which "audit" and the required "build" are green."""
    return scenario(**{"checks": red(), "facts": rebase_facts(),
                       "base_commits": base_commits(check("build"), check("audit")), **kw})


class RebaseTest(unittest.TestCase):
    """Which red pull requests get Renovate's rebase box ticked, and that it happens once."""

    def assert_requested(self, scn):
        code, output, calls = run_script(scn)
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: request rebase - ", output)
        self.assertEqual(changes(calls), ["request_rebase"], output)
        return output, next(c for c in calls if c["kind"] == "request_rebase")

    def assert_not_requested(self, scn, reason, code_wanted=0):
        code, output, calls = run_script(scn)
        self.assertEqual(code, code_wanted, output)
        self.assertIn(reason, output)
        self.assertEqual(changes(calls), [], output)
        return output, calls

    def test_a_red_pull_request_behind_a_green_base_gets_the_box_ticked_and_nothing_else_changed(self):
        output, call = self.assert_requested(red_scenario())
        self.assertIn(f"failed: audit; behind main {BASE[:7]} by 2 commit(s)", output)
        self.assertEqual(call["id"], "PR_1")
        self.assertIn(TICKED, call["body"])
        mark = f"<!-- central-queue rebase-base:{BASE} -->"
        self.assertEqual(call["body"].replace(TICKED + mark, "- [ ] <!-- rebase-check -->"), BODY)
        with self.subTest("a description edited in the browser, with CRLF, tabs and trailing spaces"):
            odd = BODY.replace("Fixed a crash.", "Fixed a\tcrash.  \n\n- [ ] another box\n- [ ] <!-- other -->x").replace("\n", "\r\n")
            _, call = self.assert_requested(red_scenario(facts=rebase_facts(body=odd)))
            self.assertEqual(call["body"].replace(TICKED + mark, "- [ ] <!-- rebase-check -->"), odd)

    def test_the_ticked_line_is_what_renovate_reads_as_a_request(self):
        # prCheckboxRe of lib/modules/platform/pr-body.ts, Renovate 45.60.2; only "[x]" is a request.
        import re
        _, call = self.assert_requested(red_scenario())
        found = re.search(r"- (?P<checkbox>\[[\sx]\]) <!-- rebase-check -->", call["body"])
        self.assertEqual(found.group("checkbox"), "[x]")

    def test_a_dry_run_names_the_request_and_changes_nothing(self):
        held = pull_request(labels={"nodes": [{"name": "deps-major"}]})
        for name, scn in (("red", red_scenario()), ("held", red_scenario(pr=held, facts=rebase_facts(body=HELD_BODY)))):
            with self.subTest(name):
                code, output, calls = run_script(scn, "--dry-run")
                self.assertEqual(code, 0, output)
                self.assertIn(f"{ORG}/example#1: would request rebase - ", output)
                self.assertEqual(changes(calls), [], output)

    def test_only_a_failed_check_or_a_hold_leads_to_a_request(self):
        pending = copy.deepcopy(GREEN)
        node = next(n for nodes in contexts(pending) for n in nodes if n.get("status") == "COMPLETED")
        node["status"], node["conclusion"] = "IN_PROGRESS", None
        for name, change in (
                ("a pending check", {"checks": pending}),
                ("a cancelled check", {"checks": load("ldap-manager-717")}),
                ("a release age that has not passed", {"checks": with_status(red(), "PENDING")}),
                ("no approval", {"pr": pull_request(reviews={"nodes": []})}),
                ("changes requested", {"pr": pull_request(reviewDecision="CHANGES_REQUESTED")}),
                ("a draft", {"pr": pull_request(isDraft=True)}),
                ("no merge queue", {"pr": pull_request(isMergeQueueEnabled=False)})):
            with self.subTest(name):
                _, calls = self.assert_not_requested(red_scenario(**change), "example#1: skip - ")
                self.assertNotIn("facts", kinds(calls))

    def test_a_held_red_pull_request_is_rebased_and_a_held_green_one_is_not(self):
        held = pull_request(labels={"nodes": [{"name": "deps-no-automerge"}]}, reviews={"nodes": []})
        facts = rebase_facts(body=HELD_BODY)
        output, _ = self.assert_requested(red_scenario(pr=held, facts=facts))
        self.assertIn("hold label deps-no-automerge, failed: audit", output)
        output, _ = self.assert_not_requested(red_scenario(pr=held, facts=facts, checks=GREEN),
                                              "skip - hold label deps-no-automerge")
        self.assertNotIn("rebase", output)

    def test_a_held_pull_request_that_renovate_merges_itself_is_not_made_green(self):
        held = pull_request(labels={"nodes": [{"name": "deps-no-automerge"}]})
        for name, body in (("enabled", BODY), ("no such line", HELD_BODY.replace("**Automerge**", "Automerge"))):
            with self.subTest(name):
                self.assert_not_requested(red_scenario(pr=held, facts=rebase_facts(body=body)),
                                          "Renovate may merge it although it is held")

    def test_only_renovates_own_line_says_that_it_does_not_merge(self):
        # Everything but the section Configuration can hold text of the dependency.
        held = pull_request(labels={"nodes": [{"name": "deps-no-automerge"}]})
        disabled = "🚦 **Automerge**: Disabled by config. Please merge this manually once you are satisfied."
        own = "🚦 **Automerge**: Enabled."
        without_line = BODY.replace(own + "\n\n", "")
        foreign_section = HELD_BODY[HELD_BODY.index("### Configuration"):HELD_BODY.index(" - [ ] <!--")]
        no_section = BODY.replace(BODY[BODY.index("### Configuration"):BODY.index(" - [ ] <!--")], "")
        for name, body in (
                ("the words in the release notes", BODY.replace(NOTES, "**Automerge**: Disabled")),
                ("the whole line in the release notes", BODY.replace(NOTES, disabled)),
                ("a whole section in the release notes", BODY.replace(NOTES, foreign_section)),
                ("the line in the notes and none of Renovate's", without_line.replace(NOTES, disabled)),
                ("a section in the notes and none of Renovate's", no_section.replace(NOTES, foreign_section)),
                ("the line below the box", BODY.replace("This PR was generated", disabled + "\n\nThis PR was generated")),
                ("the line below the box and none in the section", without_line.replace("This PR was generated", disabled + "\n\nThis PR was generated")),
                ("both values in the section", BODY.replace(own, own + "\n\n" + disabled)),
                ("the value twice", HELD_BODY.replace(disabled, disabled + "\n\n" + disabled)),
                ("inside another line", BODY.replace(own, "See 🚦 **Automerge**: Disabled by config.")),
                ("another value", BODY.replace(own, "🚦 **Automerge**: Not Disabled."))):
            with self.subTest(name):
                self.assertNotEqual(body, BODY)
                self.assert_not_requested(red_scenario(pr=held, facts=rebase_facts(body=body)),
                                          "Renovate may merge it although it is held")
        for name, body in (("Renovate's own line", HELD_BODY),
                           ("beside the opposite in the release notes", HELD_BODY.replace(NOTES, own)),
                           ("below a heading of that name in the release notes", HELD_BODY.replace(NOTES, "### Configuration\n\nA new option.")),
                           ("merged before", HELD_BODY.replace(disabled, "🚦 **Automerge**: Disabled because a matching PR was automerged previously."))):
            with self.subTest(name):
                self.assert_requested(red_scenario(pr=held, facts=rebase_facts(body=body)))

    def test_a_second_rebase_box_in_the_description_stops_the_request(self):
        # Renovate reads the first box of the whole text, so a box in the release notes would be read
        # instead of its own.
        line = "- [ ] <!-- rebase-check -->"
        full = " - [ ] <!-- rebase-check -->If you want to rebase/retry this PR, check this box"
        for name, body in (
                ("an open one in the notes", BODY.replace(NOTES, line)),
                ("a ticked one in the notes", BODY.replace(NOTES, line.replace("[ ]", "[x]"))),
                ("the whole line in the notes", BODY.replace(NOTES, full)),
                ("one below Renovate's", BODY + full + "\n"),
                ("only one in the notes", BODY.replace(full, "").replace(NOTES, full)),
                ("only one inside a line of the section", BODY.replace(full, "Text" + full))):
            with self.subTest(name):
                self.assertNotEqual(body, BODY)
                self.assert_not_requested(red_scenario(facts=rebase_facts(body=body)), "no single rebase box of Renovate")

    def test_a_held_pull_request_with_changes_requested_is_left_to_the_reviewer(self):
        held = pull_request(labels={"nodes": [{"name": "deps-no-automerge"}]}, reviewDecision="CHANGES_REQUESTED")
        self.assert_not_requested(red_scenario(pr=held, facts=rebase_facts(body=HELD_BODY)), "changes requested")

    def test_the_label_that_stops_renovate_stops_the_request(self):
        # Renovate obeys the box although stop-updating is set (branch/index.ts), so the job must not tick it.
        self.assert_not_requested(red_scenario(facts=rebase_facts(labels={"nodes": [{"name": "stop-updating"}]})),
                                  "label stop-updating")

    def test_a_commit_of_a_person_stops_the_request(self):
        # Renovate rebuilds a branch on request even when it was modified, which would discard the commit.
        for name, commits in (
                ("a person's commit on top", [commit(30), commit(25, author=PERSON)]),
                ("a person's commit below", [commit(30, author=PERSON), commit(25)]),
                ("a commit a person amended", [commit(25, committer=PERSON)]),
                ("no author", [commit(25, author=None)])):
            with self.subTest(name):
                self.assert_not_requested(red_scenario(facts=rebase_facts(
                    all={"totalCount": len(commits), "nodes": commits})), "commit that is not Renovate's")
        with self.subTest("more commits than were read"):
            self.assert_not_requested(red_scenario(facts=rebase_facts(all={"totalCount": 101, "nodes": [commit(25)]})),
                                      "commit that is not Renovate's")
        with self.subTest("two commits of Renovate, one with its own committer"):
            self.assert_requested(red_scenario(facts=rebase_facts(
                all={"totalCount": 2, "nodes": [commit(30, committer=RENOVATE), commit(25)]})))

    def test_a_head_that_contains_the_base_is_not_rebased(self):
        self.assert_not_requested(
            red_scenario(facts=rebase_facts(baseRef={"target": {"oid": BASE}, "compare": {"behindBy": 0}})),
            f"skip - failed: audit; no rebase requested: the head contains main {BASE[:7]}")

    def test_the_head_must_be_older_than_24_hours(self):
        self.assert_not_requested(red_scenario(facts=rebase_facts(all={"totalCount": 1, "nodes": [commit(23.9)]})),
                                  "is younger than 24 hours")
        self.assert_requested(red_scenario(facts=rebase_facts(all={"totalCount": 1, "nodes": [commit(24.1)]})))

    def test_a_box_that_is_ticked_or_missing_is_left_alone(self):
        self.assert_not_requested(red_scenario(facts=rebase_facts(body=BODY.replace("- [ ]", "- [x]"))),
                                  "the box is ticked and Renovate has not acted yet")
        for body in (BODY.replace("<!-- rebase-check -->", ""), "", None):
            with self.subTest(body=body):
                self.assert_not_requested(red_scenario(facts=rebase_facts(body=body)), "no single rebase box of Renovate")

    def test_a_red_or_unknown_base_stops_the_request(self):
        for name, runs, reason in (
                ("a required check failed", [check("build", "FAILURE"), check("audit")], "build is red on main ba5eba5"),
                ("the check that failed here failed there too", [check("build"), check("audit", "TIMED_OUT")], "audit is red on main ba5eba5"),
                ("it failed and a later push run skipped", [check("build", "FAILURE"), check("build", "SKIPPED", "push", 1), check("audit")], "build is red"),
                ("the status failed", [status("build", "ERROR"), check("audit")], "build is red on main ba5eba5"),
                ("the newest run failed", [check("build"), check("audit", hours=5), check("audit", "FAILURE", "schedule", 1)], "audit is red"),
                ("one of two workflows with that name failed", [check("build"), check("audit", "FAILURE", hours=5), check("audit", workflow=2)], "audit is red"),
                ("the other workflow's newer run failed", [check("build"), check("audit", hours=5), check("audit", "FAILURE", hours=1, workflow=2)], "audit is red"),
                ("the required check never ran", [check("audit")], "no finished run of build"),
                ("it is still running", [check("build", None, status="IN_PROGRESS"), check("audit")], "no finished run of build"),
                ("it was cancelled", [check("build", "CANCELLED"), check("audit")], "no finished run of build"),
                ("it ran for a pull request only", [check("build", event="pull_request"), check("audit")], "no finished run of build"),
                ("it ran for a pull request target only", [check("build", event="pull_request_target"), check("audit")], "no finished run of build"),
                ("it could not start", [check("build", "STARTUP_FAILURE"), check("audit")], "build is red"),
                ("it waits for an action", [check("build", "ACTION_REQUIRED"), check("audit")], "build is red"),
                ("the failed check is still running there", [check("build"), check("audit", None, status="IN_PROGRESS")], "no finished run of audit"),
                ("the failed check was cancelled there", [check("build"), check("audit", "CANCELLED")], "no finished run of audit"),
                ("the failed check has a pending status there", [check("build"), status("audit", "PENDING")], "no finished run of audit"),
                ("it is still running beside a skipped run", [check("build"), check("audit", "SKIPPED", "push", 1), check("audit", None, status="IN_PROGRESS")], "no finished run of audit"),
                ("its green run is from before the failure", [check("build"), check("audit", hours=24.6)], "the green run of audit on main ba5eba5 is not newer than the failure"),
                ("one of two green runs is from before it", [check("build"), check("audit", workflow=2), check("audit", hours=24.6)], "not newer than the failure"),
                ("the green run has no end", [check("build"), {**check("audit"), "completedAt": None}], "not newer than the failure")):
            with self.subTest(name):
                self.assert_not_requested(red_scenario(base_commits=base_commits(*runs)), reason)
        with self.subTest("nothing is known at all"):
            self.assert_not_requested(red_scenario(facts=rebase_facts(required=[[]]), base_commits=base_commits()),
                                      "no finished run of audit")

    def test_a_base_whose_newest_finished_runs_are_green_allows_the_request(self):
        for name, runs in (
                ("a repaired failure", [check("build"), check("audit", "FAILURE", hours=5), check("audit", hours=1)]),
                ("a push run that skips beside the merge group's", [check("build"), check("build", "SKIPPED", "push", 1), check("audit")]),
                ("a required check that always skips", [check("build", "SKIPPED"), check("audit")]),
                ("a neutral result and a status", [check("build", "NEUTRAL"), status("audit")]),
                ("a failed check that only pull requests have", [check("build")]),
                ("a failed check that only pull requests have beside a skipped one", [check("build", "SKIPPED")]),
                ("a green run of the failed check just after the failure", [check("build"), check("audit", hours=24.4)]),
                ("an old green run of a check that did not fail", [check("build", hours=900), check("audit")]),
                ("a rerun beside a finished run", [check("build"), check("audit", hours=5), check("audit", None, status="IN_PROGRESS")]),
                ("a check of an app without a workflow", [{**check("build"), "checkSuite": None}, check("audit")])):
            with self.subTest(name):
                self.assert_requested(red_scenario(base_commits=base_commits(*runs)))

    def test_a_check_still_running_on_the_newest_base_commit_is_read_from_its_first_parent(self):
        running = check("audit", None, status="IN_PROGRESS")
        for result, asked in (("SUCCESS", True), ("FAILURE", False)):
            with self.subTest(result):
                scn = red_scenario(base_commits=base_commits(check("build"), running, parent=BASE_PARENT,
                                                             parent_runs=[check("build", "FAILURE"), check("audit", result)]))
                if asked:
                    self.assert_requested(scn)
                else:
                    self.assert_not_requested(scn, f"audit is red on main {BASE_PARENT[:7]}")

    def test_the_green_run_on_the_base_must_have_finished_after_the_latest_failure(self):
        stamp = ago(30)
        ended_with_it = {**check("audit"), "completedAt": stamp}
        as_status = {**status("audit", "FAILURE", 24.5), "isRequired": False}
        for name, head, base, asked in (
                ("a repair of days ago that nothing followed", [failure(hours=24 * 9)], check("audit", hours=60), True),
                ("no repair since the failure", [failure(hours=24 * 9)], check("audit", hours=24 * 10), False),
                ("two failures, green between them", [failure(hours=100), failure(hours=10)], check("audit", hours=50), False),
                ("the same, the other way round", [failure(hours=10), failure(hours=100)], check("audit", hours=50), False),
                ("both ended in the same second", [{**failure(), "completedAt": stamp}], ended_with_it, False),
                ("a later green run on the head", [failure(), check("audit", hours=1)], check("audit"), True),
                ("a failed status", [as_status], check("audit"), True),
                ("a failed status after the green run", [as_status], check("audit", hours=25), False),
                ("the end of the failure is unknown", [{**failure(), "completedAt": None}], check("audit"), False)):
            with self.subTest(name):
                scn = red_scenario(facts=rebase_facts(required=[required("build"), head]),
                                   base_commits=base_commits(check("build"), base))
                if asked:
                    self.assert_requested(scn)
                else:
                    self.assert_not_requested(scn, "is not newer than the failure")

    def chain(self, *runs):
        """Base commits from the newest to the oldest, each with these runs."""
        oids = [BASE] + [f"{n:040x}" for n in range(1, len(runs))]
        return {oid: {"parent": parent, "pages": [list(r)]} for oid, parent, r in zip(oids, oids[1:] + [None], runs)}

    def test_a_skipped_run_does_not_hide_a_red_one_on_an_older_commit(self):
        self.assert_not_requested(red_scenario(base_commits=self.chain(
            [check("build"), check("audit", "SKIPPED")], [check("audit", "FAILURE")])), "audit is red on main 0000000")

    def test_a_skipped_run_on_an_older_commit_does_not_replace_an_unfinished_one(self):
        self.assert_not_requested(red_scenario(base_commits=self.chain(
            [check("build"), check("audit", None, status="IN_PROGRESS")], [check("audit", "SKIPPED")])), "no finished run of audit")

    def test_five_commits_of_the_base_are_read(self):
        audit = [check("audit")]
        self.assert_requested(red_scenario(base_commits=self.chain(audit, audit, audit, audit, [check("build")])))
        self.assert_not_requested(red_scenario(base_commits=self.chain(audit, audit, audit, audit, audit, [check("build")])),
                                  "no finished run of build")

    def test_a_base_branch_that_is_gone_is_a_skip(self):
        self.assert_not_requested(red_scenario(facts=rebase_facts(baseRef=None)), "the base branch main is gone")

    def test_every_page_of_the_required_checks_and_of_the_base_is_read(self):
        facts = rebase_facts(required=[required("build") + [failure()], required("late")])
        pages = {BASE: {"parent": None, "pages": [[check("build"), check("audit")], [check("late", "FAILURE")]]}}
        self.assert_not_requested(red_scenario(facts=facts, base_commits=pages), "late is red")

    def test_the_base_is_read_once_for_all_pull_requests_of_a_repository(self):
        search = search_pages(candidate(1), candidate(2), candidate(3))
        code, output, calls = run_script(red_scenario(search=search), "--dry-run")
        self.assertEqual(output.count(": would request rebase - "), 3, output)
        self.assertEqual(kinds(calls).count("base_commit"), 1, output)

    def many(self, hours, **kw):
        """Red pull requests 1, 2, ... whose heads have these ages in hours; the id of number n is PR_n."""
        numbers = range(1, len(hours) + 1)
        return red_scenario(**{
            "search": search_pages(*(candidate(n) for n in numbers)),
            "pr_by_number": {str(n): pull_request(id=f"PR_{n}") for n in numbers},
            "facts_by_number": {str(n): {"all": {"totalCount": 1, "nodes": [commit(h)]}} for n, h in zip(numbers, hours)},
            **kw})

    def decisions(self, output, decision):
        return [line.split(":")[0] for line in output.splitlines() if f": {decision} - " in line]

    def test_a_run_asks_for_four_rebases_at_most_and_the_oldest_heads_come_first(self):
        scn = self.many([30, 90, 50, 70, 40, 80])
        first, later = [2, 6, 4, 3], [5, 1]
        for start in ("", "3"):  # the order of the run rotates, the order of the requests does not
            with self.subTest(run_number=start):
                code, output, calls = run_script(scn, env={"GITHUB_RUN_NUMBER": start})
                self.assertEqual(code, 0, output)
                self.assertEqual([c["id"] for c in calls if c["kind"] == "request_rebase"], [f"PR_{n}" for n in first])
                self.assertEqual(self.decisions(output, "request rebase"), [f"{ORG}/example#{n}" for n in first])
                self.assertEqual(self.decisions(output, "waits for a later run"), [f"{ORG}/example#{n}" for n in later])
                self.assertIn("Summary: 4 request rebase, 2 waits for a later run", output)
        with self.subTest("a dry run names the same ones"):
            code, output, calls = run_script(scn, "--dry-run")
            self.assertEqual(changes(calls), [], output)
            self.assertEqual(self.decisions(output, "would request rebase"), [f"{ORG}/example#{n}" for n in first])
            self.assertEqual(self.decisions(output, "waits for a later run"), [f"{ORG}/example#{n}" for n in later])

    def test_the_limit_counts_requests_and_not_pull_requests_that_changed_meanwhile(self):
        code, output, calls = run_script(self.many([90, 80, 70, 60, 50, 40],
                                                   facts_second_by_number={"1": {"headRefOid": "e" * 40}}))
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: skip - failed: audit; no rebase requested: the head or the base moved", output)
        self.assertEqual([c["id"] for c in calls if c["kind"] == "request_rebase"], ["PR_2", "PR_3", "PR_4", "PR_5"])
        self.assertEqual(self.decisions(output, "waits for a later run"), [f"{ORG}/example#6"])

    def test_a_request_that_failed_uses_up_a_place(self):
        # The answer can be lost although the box was ticked.
        code, output, calls = run_script(self.many([90, 80, 70, 60, 50], rebase_fail="HTTP 502"))
        self.assertEqual(code, 1, output)
        self.assertEqual(changes(calls), ["request_rebase"] * 4, output)
        self.assertEqual(self.decisions(output, "waits for a later run"), [f"{ORG}/example#5"])

    def test_requests_the_deadline_cuts_off_are_counted_as_unfinished(self):
        import contextlib, importlib.util, io, unittest.mock
        spec = importlib.util.spec_from_file_location("central_queue_limit", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        asked = []

        def request(programs, due):
            asked.append(due.number)
            if due.number == 2:
                raise module.OutOfTime("12 seconds left")
            return "request rebase", "x"

        def evaluate(programs, owner, repo, number, dry_run):
            return module.RebaseDue(owner, repo, number, "PR", HEAD, "main", BASE, ago(100 - number), "red", "line")

        module.candidates = lambda org: [candidate(n) for n in (1, 2, 3)]
        module.Programs, module.evaluate, module.request_rebase = (lambda: None), evaluate, request
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict(os.environ, {"GITHUB_RUN_NUMBER": ""}):
            code = module.main(["--org", ORG])
        self.assertEqual((code, asked), (1, [1, 2]), out.getvalue())
        self.assertIn("2 pull request(s) wait for the next run", out.getvalue())

    def after_request(self, *later, hours, **facts):
        """The scenario after a request made that many hours ago; its revision of the description is the
        one the script sent, and the later revisions follow it. The newest one is the description now."""
        _, call = self.assert_requested(red_scenario())
        edits = [{"editedAt": ago(hours), "diff": call["body"]}]
        edits += [{"editedAt": ago(hours / 2), "diff": body} for body in later]
        return red_scenario(facts=rebase_facts(**{"body": edits[-1]["diff"], **facts}),
                            edits=[[e] for e in reversed(edits)])

    def test_the_same_base_commit_is_asked_for_once_even_when_renovate_clears_the_box_without_a_new_head(self):
        # The description now is Renovate's own again. The mark is left in the edit history alone.
        for name, hours in (("15 minutes later", 0.25), ("a month later", 24 * 30)):
            with self.subTest(name):
                scn = self.after_request(BODY, hours=hours)
                self.assertNotIn("central-queue", scn["facts"]["body"])
                self.assert_not_requested(scn, f"a rebase for {BASE[:7]} was requested on ")

    def test_a_request_renovate_does_not_react_to_is_not_repeated(self):
        other = {"target": {"oid": "c" * 40}, "compare": {"behindBy": 5}}
        for name, facts in (("the same base", {}), ("a newer base", {"baseRef": other})):
            with self.subTest(name):
                self.assert_not_requested(self.after_request(hours=24 * 30, **facts),
                                          "the box is ticked and Renovate has not acted yet")

    def test_another_base_commit_is_asked_for_only_a_week_after_the_last_request(self):
        base = "c" * 40
        newer = {"baseRef": {"target": {"oid": base}, "compare": {"behindBy": 5}}}
        commits = {base: base_commits(check("build"), check("audit"))[BASE]}
        self.assert_not_requested({**self.after_request(BODY, hours=24 * 6.9, **newer), "base_commits": commits},
                                  "at most once per 7 days")
        _, call = self.assert_requested({**self.after_request(BODY, hours=24 * 7.1, **newer), "base_commits": commits})
        self.assertIn(f"rebase-base:{base} ", call["body"])

    def test_the_latest_of_several_requests_decides(self):
        def asked(hours, base):
            return {"editedAt": ago(hours), "diff": BODY.replace("- [ ] <!-- rebase-check -->", f"{TICKED}<!-- central-queue rebase-base:{base} -->")}
        old, recent, older = asked(24 * 30, "a" * 40), asked(24, "b" * 40), asked(24 * 8, "b" * 40)
        for edits in ([[recent, old]], [[old, recent]]):
            self.assert_not_requested(red_scenario(edits=edits), "at most once per 7 days")
        self.assert_requested(red_scenario(edits=[[older, old]]))

    def test_a_box_a_person_ticked_counts_as_a_request(self):
        ticked = {"editedAt": ago(48), "diff": BODY.replace("- [ ]", "- [x]")}
        self.assert_not_requested(red_scenario(edits=[[ticked]]), "at most once per 7 days")

    def test_a_revision_that_was_deleted_stops_the_request(self):
        self.assert_not_requested(red_scenario(edits=[[{"editedAt": ago(900), "diff": None}]]),
                                  "a revision of its description was deleted")

    def test_whatever_changed_before_the_request_stops_it(self):
        for name, change, reason in (
                ("a new head", {"headRefOid": "e" * 40}, "the head or the base moved"),
                ("a new base", {"baseRef": {"target": {"oid": "c" * 40}, "compare": {"behindBy": 3}}}, "the head or the base moved"),
                ("the box was ticked", {"body": BODY.replace("- [ ]", "- [x]")}, "the box is ticked"),
                ("a commit of a person", {"all": {"totalCount": 1, "nodes": [commit(25, author=PERSON)]}}, "not Renovate's"),
                ("the label", {"labels": {"nodes": [{"name": "stop-updating"}]}}, "label stop-updating"),
                ("merged", {"state": "MERGED"}, "no longer open"),
                ("a draft", {"isDraft": True}, "no longer open"),
                ("queued", {"isInMergeQueue": True}, "no longer open")):
            with self.subTest(name):
                self.assert_not_requested(red_scenario(facts_second=change), reason)

    def test_a_hold_or_a_review_that_appears_before_the_request_counts(self):
        for label in ("deps-no-automerge", "deps-major"):
            with self.subTest(label):
                self.assert_not_requested(red_scenario(late_label=label), "Renovate may merge it although it is held")
        with self.subTest("held, and Renovate does not merge it"):
            self.assert_requested(red_scenario(late_label="deps-major", facts=rebase_facts(body=HELD_BODY)))
        with self.subTest("changes requested"):
            self.assert_not_requested(red_scenario(second_read={"reviewDecision": "CHANGES_REQUESTED"}),
                                      "no rebase requested: changes requested")
        with self.subTest("gone"):
            self.assert_not_requested(red_scenario(gone_second=True), "no rebase requested: the pull request is gone")

    def test_the_description_that_is_written_is_the_one_read_last(self):
        newer = BODY.replace(NOTES, "Newer notes.")
        _, call = self.assert_requested(red_scenario(facts_second={"body": newer}))
        self.assertIn("Newer notes.", call["body"])

    def test_a_repository_that_is_not_this_jobs_business_is_not_asked(self):
        self.assert_not_requested(red_scenario(workflows={}), "repository has no workflow calling auto-merge-deps.yml")

    def test_a_request_that_failed_or_did_not_stick_is_an_error(self):
        for name, change in (("refused", {"rebase_fail": "gh: Resource not accessible by integration"}),
                             ("not stored", {"body_after_rebase_request": BODY}),
                             ("no description in the answer", {"body_after_rebase_request": None})):
            with self.subTest(name):
                code, output, _ = run_script(red_scenario(**change))
                self.assertEqual(code, 1, output)
                self.assertIn(f"::warning::{ORG}/example#1: error - ", output)


class ListingTest(unittest.TestCase):
    def test_every_page_of_the_search_is_decided(self):
        nodes = [candidate(number=n) for n in range(1, 121)]
        code, output, calls = run_script(scenario(search=search_pages(*nodes)), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count(": would enqueue - "), 120)

    def test_a_search_that_returned_fewer_pull_requests_than_it_counted_warns_and_goes_on(self):
        nodes = [candidate(number=n) for n in range(1, 121)]
        for first, last in ((125, 130), (121, 125), (130, 125), (125, 121)):
            with self.subTest(first=first, last=last):
                pages = search_pages(*nodes)
                pages[0]["data"]["search"]["issueCount"] = first
                pages[-1]["data"]["search"]["issueCount"] = last
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 0, output)
                self.assertIn(f"::warning::The search counted {first} pull requests on its first page and {last} "
                              "on its last and returned 120;", output)
                self.assertEqual(output.count(": would enqueue - "), 120)

    def test_a_count_that_moved_between_pages_is_accepted_inside_the_first_and_the_last_count(self):
        # Renovate opened or closed a pull request while the pages were read.
        nodes = [candidate(number=n) for n in range(1, 121)]
        for first, last in ((121, 119), (119, 121), (120, 122)):
            with self.subTest(first=first, last=last):
                pages = search_pages(*nodes)
                pages[0]["data"]["search"]["issueCount"] = first
                pages[-1]["data"]["search"]["issueCount"] = last
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 0, output)
                self.assertEqual(output.count(": would enqueue - "), 120)

    def test_a_set_larger_than_the_first_and_the_last_count_stops_the_run(self):
        nodes = [candidate(number=n) for n in range(1, 121)]
        for first, last in ((110, 115), (119, 100)):
            with self.subTest(first=first, last=last):
                pages = search_pages(*nodes)
                pages[0]["data"]["search"]["issueCount"] = first
                pages[-1]["data"]["search"]["issueCount"] = last
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 1, output)
                self.assertIn("::error::Could not list", output)
                self.assertEqual(output.count(": would enqueue - "), 0)

    def test_a_pull_request_a_page_repeats_is_decided_once(self):
        # A pull request closed ahead of the second page shifts the results, so one shows twice.
        one, two, three = candidate(1), candidate(2), candidate(3)
        pages = search_pages(one, two, three, per_page=2)
        pages[1]["data"]["search"]["nodes"].insert(0, two)
        for page in pages:
            page["data"]["search"]["issueCount"] = 3
        code, output, calls = run_script(scenario(search=pages), "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count(": would enqueue - "), 3)

    def test_a_search_that_reached_the_cap_of_1000_results_stops_the_run(self):
        for counted, returned in ((1000, 1000), (1500, 1000)):
            with self.subTest(counted=counted):
                pages = search_pages(*[candidate(number=n) for n in range(1, returned + 1)])
                for page in pages:
                    page["data"]["search"]["issueCount"] = counted
                code, output, calls = run_script(scenario(search=pages), "--dry-run")
                self.assertEqual(code, 1, output)
                self.assertIn("reads at most 1000", output)
                self.assertEqual([k for k in kinds(calls) if k != "search"], [])

    def test_an_unreadable_search_stops_the_run_before_anything_is_changed(self):
        code, output, calls = run_script(scenario(search_fail=True))
        self.assertEqual(code, 1, output)
        self.assertIn("::error::Could not list", output)
        self.assertEqual(kinds(calls), ["search"] * 3)

    def test_a_pull_request_the_search_shows_without_a_queue_is_not_read_again(self):
        code, output, calls = run_script(scenario(search=search_pages(candidate(1, queue=False))))
        self.assertEqual(code, 0, output)
        self.assertIn(f"{ORG}/example#1: skip - base branch main has no merge queue", output)
        self.assertEqual(kinds(calls), ["search"])

    def test_nothing_to_do_is_a_clean_run(self):
        code, output, _ = run_script(scenario(search=search_pages()))
        self.assertEqual(code, 0, output)
        self.assertIn("Summary: nothing to do", output)

    def test_one_unreadable_pull_request_is_reported_and_the_others_are_still_decided(self):
        scn = scenario(search=search_pages(candidate(1), candidate(2)), read_fail_first=3)
        code, output, calls = run_script(scn, "--dry-run")
        self.assertEqual(code, 1, output)
        self.assertIn(f"::warning::{ORG}/example#1: error - unreadable", output)
        self.assertIn(f"{ORG}/example#2: would enqueue - ", output)
        self.assertEqual(kinds(calls).count("read"), 4)

    def test_unreadable_checks_are_an_error_and_not_an_empty_list(self):
        code, output, calls = run_script(scenario(checks_fail=True))
        self.assertEqual(code, 1, output)
        self.assertIn("error - unreadable", output)
        self.assertEqual(changes(calls), [])

    def test_a_run_that_is_out_of_time_says_so_and_fails(self):
        scn = scenario(search=search_pages(candidate(1), candidate(2)))
        code, output, calls = run_script(scn, "--max-minutes", "0")
        self.assertEqual(code, 1, output)
        self.assertIn("ran out of time", output)
        self.assertEqual(kinds(calls), [], "no call is started with no time left")

    def test_a_missing_organisation_is_an_error(self):
        code, output, calls = run_script(scenario(), env={"CENTRAL_QUEUE_ORG": ""})
        self.assertEqual(code, 1, output)
        self.assertEqual(calls, [])

    def test_the_check_programs_are_the_ones_of_auto_merge_deps(self):
        # No copy: they are read from the workflow, so a change there reaches the job.
        import importlib.util
        spec = importlib.util.spec_from_file_location("central_queue", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        programs = module.Programs()
        self.assertIn("pending: [.[]", programs.checks_select)
        self.assertIn("statusCheckRollup", programs.checks_query)
        # The oid of the commit the checks belong to, which the job compares with the head.
        self.assertIn("commit { oid statusCheckRollup", programs.checks_query)
        self.assertIn("deps-no-automerge", programs.hold_select)


def workflow(expression):
    return subprocess.run(["yq", expression, str(WORKFLOW)], check=True, capture_output=True, text=True).stdout.rstrip("\n")


class WorkflowTest(unittest.TestCase):
    def test_it_runs_every_fifteen_minutes_and_on_demand(self):
        crons = json.loads(workflow(".on.schedule | map(.cron) | to_json"))
        self.assertEqual(crons, ["7,22,37,52 * * * *"])
        self.assertEqual(json.loads(workflow(".on | keys | to_json")), ["schedule", "workflow_dispatch"])

    def test_a_manual_run_is_a_dry_run_unless_it_says_otherwise(self):
        self.assertEqual(workflow('.on.workflow_dispatch.inputs."dry-run".default'), "true")
        self.assertEqual(workflow('.on.workflow_dispatch.inputs."dry-run".type'), "boolean")
        # A scheduled run has no inputs, so the expression falls through to false.
        self.assertEqual(workflow(".jobs.enqueue.env.DRY_RUN"), "${{ inputs.dry-run && 'true' || 'false' }}")

    def run_step(self, dry_run):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = pathlib.Path(tmp)
            (tmp / "bin").mkdir()
            python = tmp / "bin" / "python3"
            python.write_text('#!/bin/sh\necho "python3 $*"\n')
            python.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "DRY_RUN": dry_run}
            program = workflow('.jobs.enqueue.steps[] | select(.name == "Decide and enqueue") | .run')
            result = subprocess.run(["bash", "-c", program], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

    def test_the_dry_run_flag_reaches_the_script_and_only_then(self):
        self.assertEqual(self.run_step("true"), "python3 scripts/central_queue.py --dry-run")
        self.assertEqual(self.run_step("false"), "python3 scripts/central_queue.py")

    def test_a_failed_mint_fails_the_run(self):
        # Without the token the job reads and enqueues nothing, so no step may swallow a failure
        # and the script step may not be skipped when an earlier step failed: the sweep before it
        # may fail, only a missing token keeps the script from running.
        steps = json.loads(workflow(".jobs.enqueue.steps | to_json"))
        self.assertEqual([s["name"] for s in steps if "continue-on-error" in s], [])
        self.assertEqual({s["name"]: s["if"] for s in steps if "if" in s},
                         {"Decide and enqueue": "!cancelled() && steps.app-token.outcome == 'success'"})
        self.assertIsNone(json.loads(workflow(".jobs.enqueue | to_json")).get("continue-on-error"))
        self.assertEqual([s.get("id") for s in steps if "create-github-app-token" in s.get("uses", "")], ["app-token"])

    def test_two_runs_never_overlap(self):
        self.assertEqual(workflow(".jobs.enqueue.concurrency.group"), "central-merge-queue")
        self.assertEqual(workflow(".jobs.enqueue.concurrency.cancel-in-progress"), "false")

    def test_the_run_time_is_bounded_and_the_script_stops_before_the_job_does(self):
        timeout = int(workflow(".jobs.enqueue.timeout-minutes"))
        budget = float(workflow('.jobs.enqueue.steps[] | select(.name == "Decide and enqueue") | .env.CENTRAL_QUEUE_MAX_MINUTES'))
        self.assertLessEqual(timeout, 20)
        # The script starts no new pull request after its budget; the one running
        # may take up to a few calls of 90 seconds each, plus the setup steps.
        self.assertLess(budget + 4, timeout)

    def test_the_token_is_the_apps_with_exactly_the_five_permissions_and_no_repository_list(self):
        step = '.jobs.enqueue.steps[] | select(.id == "app-token")'
        self.assertEqual(sorted(json.loads(workflow(step + " | .with | keys | to_json"))),
                         ["client-id", "owner", "permission-checks", "permission-contents",
                          "permission-pull-requests", "permission-statuses", "permission-workflows", "private-key"])
        # A pull request that changes .github/workflows is refused for a token without this one; the
        # installation grants it and template-sync.yml requests it.
        self.assertEqual(workflow(step + ' | .with."permission-workflows"'), "write")
        self.assertEqual(workflow(step + ' | .with."permission-contents"'), "write")
        self.assertEqual(workflow(step + ' | .with."permission-pull-requests"'), "write")
        self.assertEqual(workflow(step + ' | .with."permission-checks"'), "read")
        self.assertEqual(workflow(step + ' | .with."permission-statuses"'), "read")
        self.assertEqual(workflow(step + " | .with.owner"), "${{ github.repository_owner }}")
        self.assertEqual(workflow(step + ' | .with."client-id"'), "${{ secrets.PROJECT_APP_ID }}")
        self.assertEqual(workflow(step + ' | .with."private-key"'), "${{ secrets.PROJECT_APP_PRIVATE_KEY }}")

    def test_the_script_runs_with_the_app_token_and_never_falls_back_to_github_token(self):
        env = json.loads(workflow('.jobs.enqueue.steps[] | select(.name == "Decide and enqueue") | .env | to_json'))
        self.assertEqual(env["GH_TOKEN"], "${{ steps.app-token.outputs.token }}")
        self.assertEqual(env["CENTRAL_QUEUE_ORG"], "${{ github.repository_owner }}")

    def test_the_job_has_no_permission_beyond_reading_its_own_checkout(self):
        self.assertEqual(json.loads(workflow(".permissions | to_json")), {})
        self.assertEqual(json.loads(workflow(".jobs.enqueue.permissions | to_json")), {"contents": "read"})

    def test_a_fork_does_not_run_it(self):
        self.assertEqual(workflow(".jobs.enqueue.if"), "github.repository == 'lufox-digital/.github'")


if __name__ == "__main__":
    unittest.main()
