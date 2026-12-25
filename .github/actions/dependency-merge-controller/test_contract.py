"""Freeze the legacy entrypoint while introducing the separate opt-in contract."""

import hashlib
from pathlib import Path
import re
import unittest

# A pinned action reference, `uses: owner/repo@<40-hex sha> # vX.Y.Z`. Renovate
# rewrites these lines on every action release, which is not a change to the
# legacy gate this test freezes.
ACTION_PIN = re.compile(rb"^([ \t]*(?:- )?uses: [\w.-]+/[\w./-]+@)[0-9a-f]{40}(?: # v\d+(?:\.\d+){0,2})?$", re.MULTILINE)


def hash_frame(hasher, tag, payload):
    """Hash one typed record whose fixed-width length protects literal input bytes."""
    hasher.update(tag + len(payload).to_bytes(8, "big") + payload)


def fingerprint(text):
    """Exclude pins through framed prefixes while preserving every unmatched byte."""
    hasher = hashlib.sha256()
    cursor = 0
    for match in ACTION_PIN.finditer(text):
        hash_frame(hasher, b"U", text[cursor:match.start()])
        hash_frame(hasher, b"P", match.group(1))
        cursor = match.end()
    hash_frame(hasher, b"U", text[cursor:])
    return hasher.hexdigest()


class ContractTest(unittest.TestCase):
    # Pins auto-merge-deps.yml, so a change to it is a deliberate one. The
    # gate content was last updated for the read-back after the merge call
    # (#585) and for the "Read hold labels" step, which reads the hold labels
    # from the API before the approval because Renovate adds them after the
    # event payload is built, and the example caller in its header comment
    # for the organisation rename to lufox-digital, the self trigger for
    # pull_request_target (the org Actions policy allows only that event for
    # this file), and the template-sync pull requests of
    # netresearch-project-bot[bot] it approves, and the org App secrets
    # the self trigger mints its merge token from (#679), and the hold labels
    # of #686: a run on a held pull request clears it, and the labels are read
    # again before and after each merge call, and the head of the event, to
    # which the approval, the merge and an armed request are bound, and the end
    # of the wait for Renovate on a merge-queue branch, which
    # central-merge-queue.yml enqueues, and the read of the checks that classic
    # branch protection requires, from the branch itself, and the wait for a release age that has
    # not passed, which GitHub's own auto-merge does not see; action pin bumps
    # are left out of it. The caller permission contract is
    # checked by test-permissions.sh.
    def test_legacy_reusable_is_unchanged(self):
        root = Path(__file__).resolve().parents[3]
        legacy = root / ".github/workflows/auto-merge-deps.yml"
        self.assertEqual(fingerprint(legacy.read_bytes()),
                         "5cec331a5a2e9d1a8b5df4eeae51672067fbc082a6ca51a5035537c81f5c9b21",
                         msg=".github/workflows/auto-merge-deps.yml changed beyond an action pin or "
                             "version bump. The file is frozen on purpose: revert the edit, or make it "
                             "a deliberate contract change and update this fingerprint in the same PR.")

    def test_fingerprint_ignores_only_action_pins(self):
        line = b"        uses: step-security/harden-runner@" + b"a" * 40 + b" # v2.22.2\n"
        bumped = b"        uses: step-security/harden-runner@" + b"b" * 40 + b" # v2.22.3\n"
        self.assertEqual(fingerprint(line), fingerprint(bumped))
        self.assertNotEqual(fingerprint(line), fingerprint(line.replace(b"harden-runner", b"other-action")))
        self.assertNotEqual(fingerprint(b"run: echo 1\n"), fingerprint(b"run: echo 2\n"))
        step = b"      - uses: actions/checkout@" + b"c" * 40 + b" # v7.0.1\n"
        self.assertEqual(fingerprint(step), fingerprint(step.replace(b"c" * 40, b"d" * 40)))


if __name__ == "__main__":
    unittest.main()
