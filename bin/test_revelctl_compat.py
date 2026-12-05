"""Tests for the BE/FE compatibility ranges (infra#106). No ssh, docker or network.

    python3 -m unittest bin/test_revelctl_compat.py
"""
from __future__ import annotations

import sys
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import revelctl_lib as rb  # noqa: E402
import test_revelctl as base  # noqa: E402  (the fakes)
import test_revelctl_rollback as rbt  # noqa: E402

rc, FakeRegistry = base.rc, base.FakeRegistry
BEL, FEL = rb.BE_LABEL, rb.FE_LABEL
BE_RANGE, FE_RANGE = ">=2.44.0 <3.0.0", ">=3.6.0 <4.0.0"


def labels(be, fe, be_tag="3.2.0", fe_tag="2.41.0"):
    """A registry whose backend image declares `be` and whose frontend image declares `fe` (None = no label)."""
    return FakeRegistry(labels={("revel", be_tag): {BEL: be} if be else {},
                                ("revel-frontend", fe_tag): {FEL: fe} if fe else {}})


DEPLOY = ["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"]


class RangeTests(unittest.TestCase):
    def test_parse_good(self):
        self.assertEqual(rb.parse_range(">=2.44.0 <3.0.0"), [(">=", (2, 44, 0)), ("<", (3, 0, 0))])
        self.assertEqual(rb.parse_range("  ==1.2.3  "), [("==", (1, 2, 3))])
        self.assertEqual(len(rb.parse_range(">1.0.0   >=1.0.1 <=9.0.0 <10.0.0")), 4)
        self.assertEqual(rb.parse_range(">1.0.0 <=2.0.0"), [(">", (1, 0, 0)), ("<=", (2, 0, 0))])

    def test_parse_bad(self):
        for bad in ("", "   ", ">=2.44", "=>2.44.0", "=2.44.0", "2.44.0", ">=v3.0.0", ">=3.0.0-rc1", ">= 3.0.0",
                    ">=3.0.0\t<4.0.0", ">=3.0.0 <4.0.0\n", ">=1.0.0 >=1.0.1 <=9.0.0 <10.0.0 <11.0.0",
                    ">=٣.0.0", ">=3.0.0,<4.0.0", ">=3.0.0 ||", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                rb.parse_range(bad)

    def test_in_range(self):
        rng = rb.parse_range(">=2.44.0 <3.0.0")
        self.assertTrue(rb.in_range((2, 44, 0), rng))
        self.assertTrue(rb.in_range((2, 99, 9), rng))
        self.assertFalse(rb.in_range((2, 43, 9), rng))
        self.assertFalse(rb.in_range((3, 0, 0), rng))
        self.assertTrue(rb.in_range((1, 2, 3), rb.parse_range("==1.2.3")))
        self.assertFalse(rb.in_range((1, 2, 4), rb.parse_range("==1.2.3")))
        self.assertFalse(rb.in_range((2, 0, 0), rb.parse_range(">2.0.0")))

    def test_verdict(self):
        v = rb.compat_verdict
        self.assertEqual(v("3.5.0", "2.44.0", {BEL: BE_RANGE}, {FEL: ">=3.0.0"})[0], "ok")
        self.assertEqual(v("v3.5.0", "2.44.0-rc1", {BEL: BE_RANGE}, {})[0], "ok")
        status, lines = v("3.5.0", "2.43.0", {BEL: BE_RANGE}, {})
        self.assertEqual((status, lines), ("mismatch", [
            'backend 3.5.0 requires frontend ">=2.44.0 <3.0.0"; frontend 2.43.0 is outside it.']))
        status, lines = v("3.5.0", "2.44.0", {BEL: BE_RANGE}, {FEL: ">=3.6.0"})
        self.assertEqual(status, "mismatch")
        self.assertIn('frontend 2.44.0 requires backend ">=3.6.0"; backend 3.5.0 is outside it.', lines[0])
        status, lines = v("3.5.0", "2.44.0", {}, {})
        self.assertEqual((status, len(lines)), ("skipped", 2))
        self.assertEqual(v("3.5.0", "2.44.0", {BEL: "junk"}, {})[0], "skipped")
        self.assertEqual(v("3.5.0", "2.44.0", {BEL: "junk"}, {FEL: ">=3.0.0"})[0], "ok")
        self.assertEqual(v("3.5.0", None, {BEL: BE_RANGE}, {})[0], "skipped")
        self.assertEqual(v("main", "2.44.0", {BEL: BE_RANGE}, {})[0], "skipped")


class DeployTests(base.Base):
    def test_mismatch_refused_no_rollout(self):
        code, runner = self.go(DEPLOY, registry=labels(BE_RANGE, None, fe_tag="2.41.0"))
        self.assertEqual(code, 2)
        self.assertIn('backend 3.2.0 requires frontend ">=2.44.0 <3.0.0"; frontend 2.41.0 is outside it.', self.err)
        self.assertIn("Use --force to deploy anyway.", self.err)
        self.assertFalse(runner.find("deploy-rollout.sh deploy"))
        self.assertFalse(runner.find("pull"))

    def test_fe_side_mismatch_refused(self):
        code, runner = self.go(DEPLOY, registry=labels(None, ">=3.6.0"))
        self.assertEqual(code, 2)
        self.assertIn('frontend 2.41.0 requires backend ">=3.6.0"; backend 3.2.0 is outside it.', self.err)
        self.assertFalse(runner.find("deploy-rollout.sh deploy"))

    def test_mutually_exclusive_pair_names_both(self):
        reg = FakeRegistry(labels={("revel", "3.5.0"): {BEL: BE_RANGE}, ("revel-frontend", "2.43.0"): {FEL: ">=3.6.0"}})
        code, runner = self.go(["deploy", "--be", "3.5.0", "--fe", "2.43.0", "--yes"], registry=reg)
        self.assertEqual(code, 2)
        for text in ("backend 3.5.0", "frontend 2.43.0", BE_RANGE, ">=3.6.0"):
            self.assertIn(text, self.err)
        self.assertFalse(runner.find("deploy-rollout.sh deploy"))

    def test_matching_ranges_deploy(self):
        code, runner = self.go(DEPLOY, registry=labels(">=2.40.0 <3.0.0", ">=3.0.0 <4.0.0"))
        self.assertEqual(code, 0, self.err)
        self.assertIn("Compat:   ok", self.out)
        self.assertNotIn("\n\nTarget:", "\n" + self.out)  # no stray blank line from an empty warning list
        rec = self.history_record(runner)
        self.assertEqual((rec["compat"], rec["forced"]), ("ok", False))

    def test_unlabelled_warns_and_deploys(self):
        code, runner = self.go(DEPLOY)
        self.assertEqual(code, 0, self.err)
        self.assertIn(f"no {BEL} label", self.out)
        self.assertIn("Compat:   skipped (", self.out)
        self.assertEqual(self.history_record(runner)["compat"], "skipped")

    def test_one_side_labelled_decides(self):
        code, runner = self.go(DEPLOY, registry=labels(">=2.40.0", None))
        self.assertEqual(code, 0, self.err)
        self.assertIn(f"no {FEL} label", self.out)
        self.assertEqual(self.history_record(runner)["compat"], "ok")

    def test_unparseable_label_warns_and_deploys(self):
        code, runner = self.go(DEPLOY, registry=labels("^2.40", ">=3.0.0 ||"))
        self.assertEqual(code, 0, self.err)
        self.assertIn("unusable", self.out)
        self.assertEqual(self.history_record(runner)["compat"], "skipped")

    def test_force_deploys_and_records(self):
        code, runner = self.go(DEPLOY + ["--force"], registry=labels(BE_RANGE, None))
        self.assertEqual(code, 0, self.err)
        self.assertIn("WARNING: backend 3.2.0 requires frontend", self.out)
        self.assertIn("Compat:   FORCED (", self.out)
        rec = self.history_record(runner)
        self.assertEqual((rec["compat"], rec["forced"]), ("forced", True))

    def test_dry_run_mismatch_still_refused(self):
        code, runner = self.go(DEPLOY + ["--dry-run"], registry=labels(BE_RANGE, None))
        self.assertEqual(code, 2)

    def test_pinned_fe_used_without_fe_flag(self):
        reg = FakeRegistry(labels={("revel", "3.2.0"): {BEL: ">=2.50.0"}})  # pin in the env is 2.40.0
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], registry=reg)
        self.assertEqual(code, 2)
        self.assertIn("frontend 2.40.0 is outside it", self.err)
        self.assertIn(("revel-frontend", "2.40.0"), reg.label_calls)

    def test_latest_pin_skipped(self):
        rules = [("grep -E", base.R(0, "REVEL_TAG=3.1.0\n"))] + base.status_rules()[1:]
        reg = labels(BE_RANGE, None)
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], rules=rules, registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Compat:   skipped (frontend version unknown)", self.out)
        self.assertEqual(reg.label_calls, [])

    def test_demo_skipped(self):
        reg = labels(BE_RANGE, None)
        code, runner = self.go(["deploy", "--demo", "--be", "3.2.0", "--yes"], registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Compat:   skipped (frontend version unknown)", self.out)
        self.assertEqual(self.history_record(runner)["compat"], "skipped")

    def test_registry_error_warns_and_deploys(self):
        reg = FakeRegistry(labels_error=urllib.error.URLError("boom"))
        code, runner = self.go(DEPLOY, registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertIn("compatibility not checked", self.out)
        self.assertIn("Compat:   skipped (registry error)", self.out)

    def test_one_side_registry_error_keeps_the_other_range(self):
        reg = FakeRegistry(labels={("revel", "3.2.0"): {BEL: BE_RANGE}},
                           labels_error={"revel-frontend": urllib.error.URLError("boom")})
        code, runner = self.go(DEPLOY, registry=reg)
        self.assertEqual(code, 2)
        self.assertIn("cannot read the frontend image labels", self.out)
        self.assertIn('backend 3.2.0 requires frontend ">=2.44.0 <3.0.0"', self.err)

    def test_one_side_registry_error_with_range_held(self):
        reg = FakeRegistry(labels={("revel", "3.2.0"): {BEL: ">=2.40.0"}},
                           labels_error={"revel-frontend": urllib.error.URLError("boom")})
        code, runner = self.go(DEPLOY, registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertNotIn("has no io.letsrevel.requires.backend label", self.out)

    def test_one_side_registry_error_no_range_says_why(self):
        reg = FakeRegistry(labels_error={"revel": urllib.error.URLError("boom")})
        code, runner = self.go(DEPLOY, registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Compat:   skipped (registry error (backend))", self.out)

    def test_non_network_registry_error_also_warns(self):
        code, _ = self.go(DEPLOY, registry=FakeRegistry(labels_error=ValueError("no linux/amd64 image")))
        self.assertEqual(code, 0, self.err)


    def test_pin_moved_before_rollout_aborts(self):  # checked 3.2.0 + pin 2.40.0; the pin is 2.30.0 at the recheck
        env = [base.R(0, "REVEL_TAG=3.1.0\nREVEL_FRONTEND_TAG=2.40.0\n"),
               base.R(0, "REVEL_TAG=3.1.0\nREVEL_FRONTEND_TAG=2.30.0\n")]
        reg = FakeRegistry(labels={("revel", "3.2.0"): {BEL: ">=2.40.0"}})
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("grep -E", env)], registry=reg)
        self.assertEqual(code, 1)
        self.assertIn("The frontend pin in .env changed since the compatibility check", self.err)
        self.assertFalse(runner.find("deploy-rollout.sh deploy"))
        self.assertEqual(self.history_record(runner)["result"], "aborted: frontend pin changed")

    def test_pin_moved_ignored_when_not_checked(self):  # unlabelled: today's behaviour stays
        env = [base.R(0, "REVEL_TAG=3.1.0\nREVEL_FRONTEND_TAG=2.40.0\n"),
               base.R(0, "REVEL_TAG=3.1.0\nREVEL_FRONTEND_TAG=2.30.0\n")]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("grep -E", env)], registry=FakeRegistry())
        self.assertTrue(runner.find("deploy-rollout.sh deploy"))


class RollbackTests(rbt.RB):
    def test_pin_moved_before_rollout_aborts(self):
        env = [base.R(0, "REVEL_TAG=3.2.0\nREVEL_FRONTEND_TAG=2.40.0\n"),
               base.R(0, "REVEL_TAG=3.2.0\nREVEL_FRONTEND_TAG=2.30.0\n")]
        reg = FakeRegistry(labels={("revel", "3.1.0"): {BEL: ">=2.40.0"}})
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], rules=[("grep -E", env)] + rbt.ok_rules(),
                               registry=reg)
        self.assertEqual(code, 1, self.err)
        self.assertIn("The frontend pin in .env changed since the compatibility check", self.err)
        self.assertFalse(runner.find("deploy-rollout.sh deploy"))

    def test_pair_refused(self):  # history gives 3.1.0 + 2.40.0
        reg = FakeRegistry(labels={("revel", "3.1.0"): {BEL: ">=2.44.0"}})
        code, runner = self.go(["rollback", "--yes"], registry=reg)
        self.assertEqual(code, 2)
        self.assertIn("backend 3.1.0 requires frontend", self.err)
        self.assertIn("Use --force to roll back anyway.", self.err)
        self.assert_untouched(runner)

    def test_pair_forced(self):
        reg = FakeRegistry(labels={("revel", "3.1.0"): {BEL: ">=2.44.0"}})
        code, runner = self.go(["rollback", "--yes", "--force"], registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Compat:   FORCED (", self.out)
        rec = self.history_record(runner)
        self.assertEqual((rec["compat"], rec["forced"]), ("forced", True))

    def test_pair_ok_recorded(self):
        reg = FakeRegistry(labels={("revel", "3.1.0"): {BEL: ">=2.40.0"}})
        code, runner = self.go(["rollback", "--yes"], registry=reg)
        self.assertEqual(code, 0, self.err)
        self.assertEqual(self.history_record(runner)["compat"], "ok")

    def test_demo_skipped(self):
        code, runner = self.go(["rollback", "--demo", "--yes"], fe=False)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Compat:   skipped (frontend version unknown)", self.out)
        self.assertEqual(self.history_record(runner)["compat"], "skipped")


class CannedRegistry(rc.Registry):
    """The real Registry.labels() over canned JSON: no token request, no network."""

    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def _token(self, repo):
        return "tok"

    def _json(self, repo, path, token, accept=None):
        self.calls.append((repo, path, accept))
        return self.responses[path]


ATT = {"digest": "sha256:att", "platform": {"os": "unknown", "architecture": "unknown"}}
ARM = {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}}
AMD = {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}}
LABELS = {"io.letsrevel.requires.frontend": ">=2.44.0 <3.0.0"}


class RegistryLabelsTests(unittest.TestCase):
    def test_index_picks_linux_amd64(self):
        reg = CannedRegistry({
            "manifests/3.7.0": {"manifests": [ATT, ARM, AMD]},
            "manifests/sha256:amd": {"config": {"digest": "sha256:cfg"}},
            "blobs/sha256:cfg": {"config": {"Labels": LABELS}},
        })
        self.assertEqual(reg.labels("revel", "3.7.0"), LABELS)
        self.assertEqual(reg.calls, [
            ("revel", "manifests/3.7.0", None),
            ("revel", "manifests/sha256:amd", None),
            ("revel", "blobs/sha256:cfg", "*/*"),
        ])

    def test_plain_manifest_has_two_calls(self):
        reg = CannedRegistry({
            "manifests/3.7.0": {"config": {"digest": "sha256:cfg"}},
            "blobs/sha256:cfg": {"config": {"Labels": LABELS}},
        })
        self.assertEqual(reg.labels("revel", "3.7.0"), LABELS)
        self.assertEqual(len(reg.calls), 2)
        self.assertEqual(reg.calls[-1], ("revel", "blobs/sha256:cfg", "*/*"))

    def test_null_labels_and_missing_config_return_empty(self):
        reg = CannedRegistry({
            "manifests/3.7.0": {"config": {"digest": "sha256:cfg"}},
            "blobs/sha256:cfg": {"config": {"Labels": None}},
        })
        self.assertEqual(reg.labels("revel", "3.7.0"), {})
        reg = CannedRegistry({
            "manifests/3.7.0": {"config": {"digest": "sha256:cfg"}},
            "blobs/sha256:cfg": {"architecture": "amd64"},
        })
        self.assertEqual(reg.labels("revel", "3.7.0"), {})

    def test_index_without_amd64_raises(self):
        reg = CannedRegistry({"manifests/3.7.0": {"manifests": [ATT, ARM]}})
        with self.assertRaises(ValueError):
            reg.labels("revel", "3.7.0")

    def test_null_platform_entry_is_skipped(self):
        reg = CannedRegistry({
            "manifests/3.7.0": {"manifests": [ATT, {"digest": "sha256:x", "platform": None}, AMD]},
            "manifests/sha256:amd": {"config": {"digest": "sha256:cfg"}},
            "blobs/sha256:cfg": {"config": {"Labels": LABELS}},
        })
        self.assertEqual(reg.labels("revel", "3.7.0"), LABELS)

    def test_digest_token_error_is_not_a_missing_tag(self):
        err = urllib.error.HTTPError("https://ghcr.io/token", 404, "Not Found", None, None)
        self.addCleanup(err.close)

        class TokenFails(rc.Registry):
            def _token(self, repo):
                raise err

        with self.assertRaises(urllib.error.HTTPError):
            TokenFails().digest("revel", "3.7.0")


if __name__ == "__main__":
    unittest.main()
