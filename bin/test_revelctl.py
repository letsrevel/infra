"""Tests for revelctl. No ssh, docker or network: the runner and the registry are faked.

    python3 -m unittest bin/test_revelctl.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

rc = SourceFileLoader("revelctl", str(Path(__file__).resolve().parent / "revelctl")).load_module()

READ_ONLY = ("docker compose ps", "docker inspect", "docker image inspect", "grep", "tail")
OLD_ID = "sha256:" + "a" * 64
NEW_ID = "sha256:" + "b" * 64
FE_OLD = "sha256:" + "c" * 64
FE_NEW = "sha256:" + "d" * 64


def R(code=0, out="", err=""):
    return rc.Result(code, out, err)


class FakeRunner:
    """Records every call. Rules: (substring of the joined argv, Result | list of Result | callable)."""

    def __init__(self, rules=None):
        self.calls: list[list[str]] = []
        self.rules = list(rules or [])

    def run(self, argv, *, input_file=None, stdout_file=None, check=False, stream=False):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for sub, resp in self.rules:
            if sub in joined:
                if callable(resp):
                    return resp(argv, stdout_file)
                if isinstance(resp, list):
                    return resp.pop(0) if len(resp) > 1 else resp[0]
                return resp
        return R()

    def remote(self):
        """Remote command strings with the `cd <path> && ` prefix removed."""
        out = []
        for c in self.calls:
            if c[0] == "ssh":
                out.append(c[2].split(" && ", 1)[1] if " && " in c[2] else c[2])
        return out

    def find(self, sub):
        return [c for c in self.calls if sub in " ".join(c)]


class FakeRegistry:
    def __init__(self, missing=(), labels=None, labels_error=None):
        self.missing = set(missing)
        self.asked = []
        self.label_calls = []
        self.label_map = labels or {}  # {(repo, tag): {label: value}}; absent = an unlabelled image
        self.labels_error = labels_error

    def digest(self, repo, tag):
        self.asked.append((repo, tag))
        return None if tag in self.missing else f"sha256:reg-{repo}-{tag}"

    def labels(self, repo, tag):
        self.label_calls.append((repo, tag))
        if self.labels_error:
            raise self.labels_error
        return dict(self.label_map.get((repo, tag), {}))


def ps_json(fe=True):
    rows = [{"Service": "web", "ID": "cw", "State": "running"}]
    if fe:
        rows.append({"Service": "frontend", "ID": "cf", "State": "running"})
    return json.dumps(rows)


def dump_ok(argv, fh):
    fh.write(b"PGDMP\x01data")
    return R()


def status_rules(after=True, reads=2):
    """Scripted read-only answers: the first `reads` reads (plan and rechecks; 3 when a backup runs) give the
    old images, the next one the new ones."""
    old_ins = f"cw ghcr.io/letsrevel/revel:3.1.0 {OLD_ID}\ncf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_OLD}\n"
    old_img = f'{OLD_ID} ["ghcr.io/letsrevel/revel@sha256:oldbe"]\n{FE_OLD} ["ghcr.io/letsrevel/revel-frontend@sha256:oldfe"]\n'
    return [
        ("grep -E", R(0, "REVEL_TAG=3.1.0\nREVEL_FRONTEND_TAG=2.40.0\n")),
        ("docker compose ps", R(0, ps_json())),
        ("docker inspect", [
            *[R(0, old_ins)] * reads,
            R(0, f"cw ghcr.io/letsrevel/revel:3.2.0 {NEW_ID}\ncf ghcr.io/letsrevel/revel-frontend:2.41.0 {FE_NEW}\n")]),
        ("docker image inspect", [
            *[R(0, old_img)] * reads,
            R(0, f'{NEW_ID} ["ghcr.io/letsrevel/revel@sha256:newbe"]\n{FE_NEW} ["ghcr.io/letsrevel/revel-frontend@sha256:newfe"]\n')]),
    ]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def go(self, argv, rules=None, registry=None, tty=True, answer="y", which="/usr/bin/pg_restore", extra=(),
           reads=2):
        runner = FakeRunner(list(extra) + list(rules if rules is not None else status_rules(reads=reads)))
        reg = registry or FakeRegistry()
        with mock.patch.dict(os.environ, {"USER": "tester"}), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = rc.main(argv, runner=runner, registry=reg, backup_root=self.tmp.name,
                           input_fn=lambda _p: answer, is_tty=lambda: tty, which=lambda _n: which)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code, runner

    def history_record(self, runner):
        line = [c for c in runner.remote() if c.startswith("printf")][0]
        return json.loads([t for t in shlex.split(line) if t.startswith("{")][0])

    def dumps(self, target="prod"):
        return sorted(Path(self.tmp.name, target).glob("*.dump"))


class TagTests(unittest.TestCase):
    def test_bare_and_v_prefix(self):
        self.assertEqual(rc.parse_tag("3.2.0"), "3.2.0")
        self.assertEqual(rc.parse_tag("v3.2.0"), "3.2.0")
        self.assertEqual(rc.parse_tag("v3.2.0-rc1"), "3.2.0-rc1")

    def test_latest_and_garbage_refused(self):
        for bad in ("latest", "vv3.2.0", "3.2", "main", "3.2.0; rm -rf /", "3.2.0 x", ""):
            with self.assertRaises(rc.CtlError, msg=bad) as cm:
                rc.parse_tag(bad)
            self.assertEqual(cm.exception.code, 2)
        with self.assertRaisesRegex(rc.CtlError, "latest"):
            rc.parse_tag("latest")

    def test_trailing_newline_and_non_ascii_digits_refused(self):
        for bad in ("3.2.0\n", "v3.2.0\n", "\u0663.2.0", "3.\uff12.0", "3.2.0-rc1\n"):
            with self.assertRaises(rc.CtlError, msg=repr(bad)):
                rc.parse_tag(bad)
            self.assertIsNone(rc._version(bad.removeprefix("v")), msg=repr(bad))


class QuotingTests(unittest.TestCase):
    def test_hostile_value_round_trips(self):
        hostile = "1.0'; rm -rf / #$(id) `x`"
        self.assertEqual(shlex.split(shlex.quote(hostile)), [hostile])
        argv = rc.remote_argv(rc.PROD, f"{rc.tag_env(hostile)} docker compose pull web")
        self.assertEqual(argv[:2], ["ssh", "revel"])
        self.assertTrue(argv[2].startswith("cd infra && "))
        tokens = shlex.split(argv[2])
        self.assertIn("REVEL_TAG=" + hostile, tokens)
        self.assertNotIn("rm", tokens)

    def test_demo_target(self):
        argv = rc.remote_argv(rc.DEMO, "true")
        self.assertEqual(argv, ["ssh", "personal", "cd infra/revel && true"])


class PreflightTests(Base):
    def test_missing_registry_tag_exit_2_no_host_contact(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"],
                               registry=FakeRegistry(missing={"2.41.0"}))
        self.assertEqual(code, 2)
        self.assertEqual(runner.calls, [])
        self.assertIn("Tag not found", self.err)

    def test_demo_with_fe_refused(self):
        reg = FakeRegistry()
        code, runner = self.go(["deploy", "--demo", "--be", "3.2.0", "--fe", "2.41.0", "--yes"], registry=reg)
        self.assertEqual(code, 2)
        self.assertEqual(runner.calls, [])
        self.assertEqual(reg.asked, [])
        self.assertIn("cannot pin the frontend", self.err)

    def test_no_tty_without_yes_exit_2(self):
        code, runner = self.go(["deploy", "--be", "3.2.0"], tty=False)
        self.assertEqual(code, 2)
        self.assertFalse(runner.find("pull"))

    def test_confirm_no_aborts_before_pull(self):
        code, runner = self.go(["deploy", "--be", "3.2.0"], answer="n")
        self.assertEqual(code, 1)
        self.assertIn("Aborted.", self.err)
        self.assertFalse(runner.find("pull"))
        self.assertFalse(runner.find("deploy-rollout"))


class FePinProbeTests(Base):
    def test_old_host_script_refuses_fe_before_any_change(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"],
                               extra=[("grep -qF 'frontend_tag'", R(1))])
        self.assertEqual(code, 2)
        self.assertIn("cannot pin the frontend", self.err)
        for bad in ("pull", "pg_dump", "deploy-rollout.sh deploy", "printf", "migrate"):
            self.assertFalse(runner.find(bad), bad)

    def test_be_only_skips_probe(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"],
                               extra=[("grep -qF 'frontend_tag'", R(1)), ("migrate --check", R(0)),
                                      ("docker image ls", R(0, ""))])
        self.assertEqual(code, 0)
        self.assertFalse(runner.find("frontend_tag"))

    def test_probe_matches_this_repo_script(self):
        script = (Path(__file__).resolve().parent.parent / "deploy-rollout.sh").read_text()
        self.assertIn("frontend_tag", script)


class DryRunTests(Base):
    def test_only_read_only_remote_commands(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("Dry run: nothing changed.", self.out)
        self.assertTrue(runner.remote())
        for cmd in runner.remote():
            self.assertTrue(cmd.startswith(READ_ONLY), cmd)
        for bad in ("pull", "pg_dump", "./deploy-rollout.sh deploy", "printf", "migrate"):
            self.assertFalse(runner.find(bad), bad)
        self.assertIn("3.1.0 -> 3.2.0", self.out)
        self.assertIn("2.40.0 -> 2.41.0", self.out)

    def test_be_only_says_frontend_unchanged(self):
        self.go(["deploy", "--be", "v3.2.0", "--dry-run"])
        self.assertIn("Frontend: stays on 2.40.0 (not changed)", self.out)
        self.assertNotIn("unchanged (not pinned)", self.out)

    def test_unset_or_latest_frontend_follows_latest(self):
        for env in ("REVEL_TAG=3.1.0\n", "REVEL_TAG=3.1.0\nREVEL_FRONTEND_TAG=latest\n"):
            self.go(["deploy", "--be", "3.2.0", "--dry-run"], extra=[("grep -E", R(0, env))])
            self.assertIn("Frontend: follows latest: the rollout ships a newer image if one was published",
                          self.out)


class DeployTests(Base):
    def test_success_history_and_rollout_argv(self):
        rules = [("migrate --check", R(0)), ("docker image ls", R(0, ""))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"], extra=rules)
        self.assertEqual(code, 0)
        self.assertTrue(runner.remote().index("./deploy-rollout.sh deploy 3.2.0 2.41.0") >= 0)
        self.assertFalse(runner.find("pg_dump"))
        rec = self.history_record(runner)
        self.assertEqual((rec["be"], rec["fe"], rec["previous_be"], rec["previous_fe"]),
                         ("3.2.0", "2.41.0", "3.1.0", "2.40.0"))
        self.assertEqual((rec["be_digest"], rec["fe_digest"]), ("sha256:newbe", "sha256:newfe"))
        self.assertEqual((rec["result"], rec["migrations"], rec["backup"], rec["who"], rec["target"]),
                         ("ok", "none", None, "tester", "prod"))
        self.assertIn("REVEL_TAG=3.2.0 docker compose pull web", runner.remote())

    def test_be_only_rollout_has_no_trailing_arg(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("migrate --check", R(0))])
        self.assertEqual(code, 0)
        self.assertIn("./deploy-rollout.sh deploy 3.2.0", runner.remote())
        self.assertEqual(self.history_record(runner)["fe"], None)

    def test_rollout_failure_recorded_and_exit_code_kept_no_prune(self):
        rules = [("migrate --check", R(0)), ("deploy-rollout", R(7))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 7)
        self.assertEqual(self.history_record(runner)["result"], "rollout failed (exit 7)")
        self.assertFalse(runner.find("docker image ls"))

    def test_failed_rollout_keeps_target_digest_and_records_running_one(self):
        rules = [("migrate --check", R(0)), ("deploy-rollout", R(7))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 7)
        rec = self.history_record(runner)
        self.assertEqual(rec["be_digest"], "sha256:reg-revel-3.2.0")
        self.assertEqual(rec["running_be_digest"], "sha256:newbe")

    def test_interrupted_rollout_records_and_hints(self):
        def interrupt(argv, fh):
            raise KeyboardInterrupt
        rules = [("migrate --check", R(0)), ("./deploy-rollout.sh deploy", interrupt)]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"], extra=rules)
        self.assertEqual(code, 130)
        self.assertEqual(self.history_record(runner)["result"], "interrupted")
        self.assertIn("revelctl status", self.err)
        self.assertIn("./deploy-rollout.sh deploy 3.2.0 2.41.0", self.err)
        self.assertFalse(runner.find("docker image ls"))

    def test_ssh_drop_during_rollout_is_interrupted(self):
        rules = [("migrate --check", R(0)), ("deploy-rollout", R(255))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 255)
        self.assertEqual(self.history_record(runner)["result"], "interrupted")
        self.assertIn("The rollout was interrupted", self.err)
        self.assertFalse(runner.find("docker image ls"))

    def test_pull_failure_no_rollout(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("docker compose pull", R(1))])
        self.assertEqual(code, 1)
        self.assertFalse(runner.find("deploy-rollout"))

    def test_post_rollout_read_failure_warns_records_and_skips_prune(self):
        rules = [("migrate --check", R(0)), ("docker image ls", R(0, "")),
                 ("docker compose ps", [R(0, ps_json()), R(0, ps_json()), R(255, "", "ssh: connection reset")])]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 0)
        self.assertIn("connection reset", self.err)
        self.assertIn("prune skipped", self.err)
        rec = self.history_record(runner)
        self.assertEqual((rec["result"], rec["be_digest"]), ("ok", "sha256:reg-revel-3.2.0"))
        self.assertFalse(runner.find("docker image ls"))

    def test_prune_skipped_when_before_snapshot_lacks_web(self):
        no_web = R(0, f"cf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_OLD}\n")
        inspect = [no_web, no_web, no_web,
                   R(0, f"cw ghcr.io/letsrevel/revel:3.2.0 {NEW_ID}\ncf ghcr.io/letsrevel/revel-frontend:2.41.0 {FE_NEW}\n")]
        rules = [("migrate --check", R(0)), ("docker image ls", R(0, "")), ("docker inspect", inspect),
                 ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 0)
        self.assertIn("image prune skipped: the running images are unknown", self.err)
        self.assertFalse(runner.find("docker image ls"))
        self.assertFalse(runner.find("docker image rm"))

    def test_prune_skipped_when_frontend_set_differs(self):
        rules = [("migrate --check", R(0)), ("docker image ls", R(0, "")),
                 ("docker compose ps", [R(0, ps_json()), R(0, ps_json(fe=False))])]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertIn("image prune skipped", self.err)
        self.assertFalse(runner.find("docker image ls"))

    def test_concurrent_change_before_backup_aborts(self):
        newer = f"cw ghcr.io/letsrevel/revel:3.3.0 {NEW_ID}\ncf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_OLD}\n"
        rules = [("migrate --check", R(1)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc")),
                 ("docker inspect", [R(0, f"cw ghcr.io/letsrevel/revel:3.1.0 {OLD_ID}\n"), R(0, newer)])]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 1)
        self.assertIn("The running backend changed since the plan", self.err)
        self.assertFalse(runner.find("pg_dump"))
        self.assertFalse(runner.find("deploy-rollout"))
        self.assertEqual(self.history_record(runner)["result"], "aborted: backend changed")

    def test_concurrent_change_during_backup_aborts_before_rollout(self):
        old = R(0, f"cw ghcr.io/letsrevel/revel:3.1.0 {OLD_ID}\n")
        newer = R(0, f"cw ghcr.io/letsrevel/revel:3.3.0 {NEW_ID}\n")
        rules = [("migrate --check", R(1)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc")),
                 ("docker inspect", [old, old, newer])]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 1)
        self.assertTrue(runner.find("pg_dump"))
        self.assertFalse(runner.find("deploy-rollout"))
        rec = self.history_record(runner)
        self.assertEqual(rec["result"], "aborted: backend changed")
        self.assertEqual(rec["backup"], str(self.dumps()[0]))

    def test_failed_recheck_aborts_and_records(self):
        rules = [("migrate --check", R(0)), ("docker compose ps", [R(0, ps_json()), R(1, "", "ssh reset")])]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 1)
        self.assertFalse(runner.find("deploy-rollout"))
        self.assertEqual(self.history_record(runner)["result"], "aborted: recheck failed")

    def test_dry_run_has_no_recheck(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.find("docker compose ps")), 1)

    def test_history_write_failure_only_warns(self):
        code, _ = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("migrate --check", R(0)), ("printf", R(1))])
        self.assertEqual(code, 0)
        self.assertIn("Warning", self.err)


class BackupGateTests(Base):
    def deploy_pending(self, dump, **kw):
        rules = [("migrate --check", R(1)), ("migrate --plan", R(0, "Planned operations:\n app.0001\n")),
                 ("pg_dump", dump), ("pg_restore -l", R(0, "toc"))]
        return self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules, reads=3, **kw)

    def assert_aborted(self, code, runner):
        self.assertEqual(code, 1)
        self.assertFalse(runner.find("deploy-rollout"))
        self.assertEqual(self.history_record(runner)["result"], "aborted: backup failed")
        self.assertEqual(self.dumps(), [])

    def test_dump_nonzero_exit_aborts(self):
        code, runner = self.deploy_pending(lambda a, fh: (fh.write(b"PGDMP"), R(1))[1])
        self.assert_aborted(code, runner)

    def test_dump_without_magic_aborts_and_removes_file(self):
        code, runner = self.deploy_pending(lambda a, fh: (fh.write(b"garbage-not-a-dump"), R(0))[1])
        self.assert_aborted(code, runner)

    def test_empty_dump_aborts(self):
        code, runner = self.deploy_pending(lambda a, fh: R(0))
        self.assert_aborted(code, runner)

    def test_toc_failure_local_pg_restore(self):
        code, runner = self.go(
            ["deploy", "--be", "3.2.0", "--yes"],
            extra=[("migrate --check", R(1)), ("migrate --plan", R(0, "x")), ("pg_dump", dump_ok),
                   ("pg_restore -l", R(1, "", "bad"))], which="/usr/bin/pg_restore")
        self.assert_aborted(code, runner)
        self.assertTrue(any(c[0] == "pg_restore" for c in runner.calls))

    def test_toc_failure_ssh_fallback(self):
        code, runner = self.go(
            ["deploy", "--be", "3.2.0", "--yes"],
            extra=[("migrate --check", R(1)), ("migrate --plan", R(0, "x")), ("pg_dump", dump_ok),
                   ("pg_restore -l", R(0, ""))], which=None)
        self.assert_aborted(code, runner)
        self.assertFalse(any(c[0] == "pg_restore" for c in runner.calls))
        self.assertTrue(runner.find("docker exec -i revel_postgres pg_restore -l"))

    def test_pending_with_good_dump_backs_up_then_rolls_out(self):
        code, runner = self.deploy_pending(dump_ok)
        self.assertEqual(code, 0)
        (dump,) = self.dumps()
        self.assertIn("prod_pre_3.2.0_", dump.name)
        rec = self.history_record(runner)
        self.assertEqual((rec["migrations"], rec["backup"]), ("pending", str(dump)))
        calls = [" ".join(c) for c in runner.calls]
        dump_i = next(i for i, c in enumerate(calls) if "pg_dump" in c)
        roll_i = next(i for i, c in enumerate(calls) if "deploy-rollout" in c)
        self.assertLess(dump_i, roll_i)
        self.assertIn("app.0001", self.out)

    def test_unknown_migration_state_still_backs_up(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"],
                               extra=[("migrate --check", R(125)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))], reads=3)
        self.assertEqual(code, 0)
        self.assertTrue(runner.find("pg_dump"))
        self.assertEqual(self.history_record(runner)["migrations"], "unknown")

    def test_no_pending_migrations_no_dump(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("migrate --check", R(0))])
        self.assertEqual(code, 0)
        self.assertFalse(runner.find("pg_dump"))
        self.assertEqual(self.dumps(), [])

    def test_dump_command_expands_vars_inside_container(self):
        _, runner = self.deploy_pending(dump_ok)
        (call,) = runner.find("pg_dump")
        self.assertEqual(call[:2], ["ssh", "revel"])
        self.assertEqual(shlex.split(call[2]), ["docker", "exec", "revel_postgres", "sh", "-c",
                                                'pg_dump -Fc --exclude-extension=postgis_tiger_geocoder '
                                                '-N tiger -N tiger_data -U "$POSTGRES_USER" "$POSTGRES_DB"'])

    def test_dump_leaves_out_the_tiger_geocoder(self):
        # infra#109: the PG17/PostGIS 3.7 image has no postgis_tiger_geocoder, so a dump that holds it
        # cannot be restored there.
        _, runner = self.deploy_pending(dump_ok)
        (call,) = runner.find("pg_dump")
        inner = shlex.split(shlex.split(call[2])[-1])
        self.assertIn("--exclude-extension=postgis_tiger_geocoder", inner)
        for schema in ("tiger", "tiger_data"):
            self.assertIn(["-N", schema], [inner[i:i + 2] for i in range(len(inner) - 1)])


class TocFallbackTests(Base):
    def run_deploy(self, local, remote, which="/usr/bin/pg_restore"):
        rules = [("migrate --check", R(1)), ("migrate --plan", R(0, "x")), ("pg_dump", dump_ok),
                 ("ssh revel docker exec -i revel_postgres pg_restore -l", remote)]
        if which:
            rules.insert(0, ("pg_restore -l /", local))
        return self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules, which=which, reads=3)

    def test_local_fails_remote_ok_passes(self):
        code, runner = self.run_deploy(R(1, "", "version mismatch"), R(0, "toc"))
        self.assertEqual(code, 0)
        self.assertTrue(runner.find("docker exec -i revel_postgres pg_restore -l"))
        self.assertEqual(len(self.dumps()), 1)

    def test_both_fail_aborts_with_reason(self):
        code, runner = self.run_deploy(R(1, "", "local boom"), R(2, "", "earlier\nremote boom " + "x" * 300))
        self.assertEqual(code, 1)
        self.assertEqual(self.dumps(), [])
        self.assertIn("remote boom", self.err)
        self.assertNotIn("x" * 201, self.err)
        self.assertFalse(runner.find("deploy-rollout"))

    def test_partial_toc_with_nonzero_exit_aborts_local_and_remote(self):
        code, _ = self.run_deploy(R(1, "partial toc", "err"), R(1, "partial toc", "err2"))
        self.assertEqual(code, 1)
        self.assertEqual(self.dumps(), [])
        code, _ = self.run_deploy(None, R(1, "partial toc", "err"), which=None)
        self.assertEqual(code, 1)
        self.assertEqual(self.dumps(), [])


class RollbackTests(Base):
    def test_older_target_forces_backup_even_if_check_clean(self):
        rules = [("migrate --check", R(0)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))]
        code, runner = self.go(["deploy", "--be", "3.0.9", "--yes", "--force"], extra=rules, reads=3)
        self.assertEqual(code, 0)
        self.assertTrue(runner.find("pg_dump"))
        self.assertIn("Target is older than the running backend", self.out)
        rec = self.history_record(runner)
        self.assertEqual((rec["migrations"], rec["rollback"]), ("none", True))

    def test_numeric_compare_not_string(self):
        self.assertIs(rc.is_rollback("3.10.0", "3.9.0"), True)
        self.assertIs(rc.is_rollback("3.9.0", "3.10.0"), False)
        self.assertIs(rc.is_rollback("3.1.0", "3.1.0"), False)
        self.assertIs(rc.is_rollback("3.1.0-rc1", "3.1.0-rc1"), False)

    def test_v_prefix_is_stripped(self):
        self.assertIs(rc.is_rollback("v3.2.0", "3.2.0"), False)
        self.assertIs(rc.is_rollback("v3.2.0", "v3.1.0"), True)
        self.assertIs(rc.is_rollback("3.1.0", "v3.2.0"), False)

    def test_env_tag_parser_whitespace_and_last_wins(self):
        env = "  REVEL_TAG\t=3.1.0\nexport\tREVEL_FRONTEND_TAG = 2.40.0\nREVEL_TAG=3.0.0\nexport  REVEL_TAG = '3.5.0' # c\n"
        self.go(["status"], extra=[("grep -E", R(0, env))])
        self.assertIn("REVEL_TAG=3.5.0", self.out)
        self.assertIn("REVEL_FRONTEND_TAG=2.40.0", self.out)

    def test_env_and_running_image_differ_is_unknown(self):
        ps = [("grep -E", R(0, "REVEL_TAG=3.2.0\n")),
              ("docker inspect", R(0, f"cw ghcr.io/letsrevel/revel:3.3.0 {OLD_ID}\ncf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_OLD}\n")),
              ("migrate --check", R(0)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))]
        self.go(["deploy", "--be", "3.2.0", "--dry-run"], extra=ps)
        self.assertIn("Version order unknown (.env: 3.2.0, running image: ghcr.io/letsrevel/revel:3.3.0); a backup runs first.", self.out)
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=ps)
        self.assertEqual(code, 0)
        self.assertTrue(runner.find("pg_dump"))
        self.assertIn("(.env: 3.2.0, running image: ghcr.io/letsrevel/revel:3.3.0)", self.out)
        rec = self.history_record(runner)
        self.assertEqual((rec["rollback"], rec["previous_be"]), ("unknown", "3.2.0"))

    def test_env_unset_uses_running_image(self):
        ps = [("grep -E", R(0, "")),
              ("docker inspect", R(0, f"cw ghcr.io/letsrevel/revel:3.3.0 {OLD_ID}\ncf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_OLD}\n")),
              ("migrate --check", R(0)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes", "--force"], extra=ps)
        self.assertEqual(code, 0)
        rec = self.history_record(runner)
        self.assertEqual((rec["rollback"], rec["previous_be"]), (True, None))
        self.assertTrue(runner.find("pg_dump"))
        self.assertEqual(rc.image_tag("ghcr.io/letsrevel/revel@sha256:abc"), None)
        self.assertEqual(rc.image_tag("localhost:5000/revel"), None)

    def unknown_with(self, env, inspect_out, text):
        rules = [("grep -E", R(0, env)), ("docker inspect", R(0, inspect_out)), ("migrate --check", R(0)),
                 ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules)
        self.assertEqual(code, 0)
        self.assertTrue(runner.find("pg_dump"))
        self.assertIn(text, self.out)
        self.assertEqual(self.history_record(runner)["rollback"], "unknown")

    def test_untagged_latest_image_is_unknown(self):
        self.unknown_with("REVEL_TAG=3.1.0\n", f"cw ghcr.io/letsrevel/revel:latest {OLD_ID}\n",
                          "(.env: 3.1.0, running image: ghcr.io/letsrevel/revel:latest)")

    def test_digest_only_image_is_unknown(self):
        self.unknown_with("REVEL_TAG=3.1.0\n", f"cw ghcr.io/letsrevel/revel@sha256:abc {OLD_ID}\n",
                          "running image: ghcr.io/letsrevel/revel@sha256:abc")

    def test_web_missing_is_unknown(self):
        self.unknown_with("REVEL_TAG=3.1.0\n", f"cf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_OLD}\n",
                          "running image: unknown")

    def test_running_be_function(self):
        web = lambda i: {"web": {"image": i}}
        self.assertEqual(rc.running_be({"REVEL_TAG": "3.1.0"}, web("x/revel:v3.1.0")), ("3.1.0", None))
        self.assertEqual(rc.running_be({}, web("x/revel:3.1.0")), ("3.1.0", None))
        self.assertEqual(rc.running_be({}, web("x/revel:latest"))[1], ".env: not set, running image: x/revel:latest")
        self.assertIsNotNone(rc.running_be({"REVEL_TAG": "3.1.0"}, {})[1])

    def test_env_and_image_agree_no_backup(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("migrate --check", R(0))])
        self.assertEqual(code, 0)
        self.assertIs(self.history_record(runner)["rollback"], False)
        self.assertFalse(runner.find("pg_dump"))

    def test_unknown_order(self):
        for prev, new in (("latest", "3.0.0"), (None, "3.0.0"), ("", "3.0.0"), ("main", "3.0.0"),
                          ("3.1.0", "3.1.0-rc1"), ("3.1.0-rc1", "3.1.0"), ("3.1.0-rc1", "3.1.0-rc2")):
            self.assertEqual(rc.is_rollback(prev, new), "unknown", (prev, new))
        self.assertEqual(rc.is_rollback("3.1.0", "weird"), "unknown")

    def test_unknown_order_backs_up_and_records(self):
        rules = [("migrate --check", R(0)), ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))]
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=rules + [("grep -E", R(0, "REVEL_TAG=latest\n"))], reads=3)
        self.assertEqual(code, 0)
        self.assertTrue(runner.find("pg_dump"))
        self.assertIn("Cannot tell if the target is older than the running backend (.env: latest, running image: ghcr.io/letsrevel/revel:3.1.0); a backup runs first.", self.out)
        rec = self.history_record(runner)
        self.assertEqual((rec["migrations"], rec["rollback"]), ("none", "unknown"))

    def test_newer_target_records_rollback_false(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"], extra=[("migrate --check", R(0))])
        self.assertIs(self.history_record(runner)["rollback"], False)
        self.assertFalse(runner.find("pg_dump"))

    def test_dry_run_plan_mentions_rollback(self):
        self.go(["deploy", "--be", "3.0.9", "--dry-run", "--force"])
        self.assertIn("Rollback: target is older than the running backend; a backup runs first.", self.out)
        self.go(["deploy", "--be", "3.2.0", "--dry-run"], extra=[("grep -E", R(0, "REVEL_TAG=latest\n"))])
        self.assertIn("Version order unknown (.env: latest, running image: ghcr.io/letsrevel/revel:3.1.0); a backup runs first.", self.out)
        self.go(["deploy", "--be", "3.2.0", "--dry-run"])
        self.assertNotIn("Rollback", self.out)
        self.assertNotIn("order unknown", self.out)


class HistoryRecordTests(Base):
    def test_previous_digests_recorded(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"],
                               extra=[("migrate --check", R(0))])
        rec = self.history_record(runner)
        self.assertEqual((rec["previous_be_digest"], rec["previous_fe_digest"]), ("sha256:oldbe", "sha256:oldfe"))
        self.assertEqual(rec["previous_be_image"], "3.1.0")


class BackupFileTests(Base):
    def test_existing_name_is_a_clear_error(self):
        import datetime as dt
        fixed = dt.datetime(2026, 12, 3, 10, 0, 0, tzinfo=dt.timezone.utc)
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                code = rc.main(["backup"], runner=FakeRunner([("pg_dump", dump_ok), ("pg_restore -l", R(0, "t"))]),
                               registry=FakeRegistry(), backup_root=self.tmp.name, now=lambda: fixed,
                               which=lambda _n: "/x")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err.getvalue())
        self.assertEqual(len(self.dumps()), 1)

    def test_modes_and_retention(self):
        d = Path(self.tmp.name, "prod")
        d.mkdir()
        old = []
        for i in range(5):
            p = d / f"prod_pre_x_{i}.dump"
            p.write_bytes(b"x")
            os.utime(p, (1000 + i, 1000 + i))
            old.append(p)
        code, runner = self.go(["backup", "--keep", "3"],
                               extra=[("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))])
        self.assertEqual(code, 0)
        left = self.dumps()
        self.assertEqual(len(left), 3)
        self.assertFalse(old[0].exists() or old[1].exists() or old[2].exists())
        self.assertTrue(old[4].exists())
        new = [p for p in left if p not in old][0]
        self.assertIn("prod_pre_manual_", new.name)
        self.assertEqual(stat.S_IMODE(new.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertIn(str(new), self.out)

    def test_retention_orders_by_name_time_not_mtime(self):
        d = Path(self.tmp.name, "prod")
        d.mkdir()
        stale = d / "prod_pre_3.0.0_20200101T000000Z.dump"
        recent = d / "prod_pre_3.1.0_20261201T000000Z.dump"
        for p in (stale, recent):
            p.write_bytes(b"x")
        os.utime(stale, (4_000_000_000, 4_000_000_000))
        os.utime(recent, (1000, 1000))
        code, _ = self.go(["backup", "--keep", "2"],
                          extra=[("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))])
        self.assertEqual(code, 0)
        self.assertTrue(recent.exists())
        self.assertFalse(stale.exists())

    def test_retention_keeps_new_dump_when_older_file_has_future_mtime(self):
        d = Path(self.tmp.name, "prod")
        d.mkdir()
        future = d / "prod_pre_x_future.dump"
        future.write_bytes(b"x")
        os.utime(future, (4_000_000_000, 4_000_000_000))
        code, _ = self.go(["backup", "--keep", "1"],
                          extra=[("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc"))])
        self.assertEqual(code, 0)
        (left,) = self.dumps()
        self.assertIn("prod_pre_manual_", left.name)
        self.assertFalse(future.exists())

    def test_demo_uses_own_dir_and_host(self):
        code, runner = self.go(["backup", "--demo"], extra=[("pg_dump", dump_ok), ("pg_restore -l", R(0, "t"))])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.dumps("demo")), 1)
        self.assertEqual(runner.find("pg_dump")[0][1], "personal")


class PruneTests(Base):
    def test_previous_running_image_never_removed(self):
        ls = "\n".join([
            "ghcr.io/letsrevel/revel 3.2.0 bbbbbbbbbbbb 2026-12-03 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel 3.1.5 e1e1e1e1e1e1 2026-12-02 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel 3.1.4 e2e2e2e2e2e2 2026-12-01 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel 3.1.3 e3e3e3e3e3e3 2026-11-30 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel 3.1.0 aaaaaaaaaaaa 2026-11-01 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel 3.0.0 e4e4e4e4e4e4 2026-10-01 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel-frontend 2.41.0 dddddddddddd 2026-12-03 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel-frontend 2.40.0 cccccccccccc 2026-09-01 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel-frontend 2.39.0 f3f3f3f3f3f3 2026-09-15 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel-frontend 2.31.0 f2f2f2f2f2f2 2026-10-15 10:00:00 +0000 UTC",
            "ghcr.io/letsrevel/revel-frontend 2.30.0 f1f1f1f1f1f1 2026-10-01 10:00:00 +0000 UTC",
            "postgres 16 999999999999 2020-01-01 00:00:00 +0000 UTC",
        ])
        code, runner = self.go(["deploy", "--be", "3.2.0", "--fe", "2.41.0", "--yes"],
                               extra=[("migrate --check", R(0)), ("docker image ls", R(0, ls))])
        self.assertEqual(code, 0)
        removed = {c[2].rsplit(" ", 1)[1] for c in runner.find("docker image rm")}
        self.assertEqual(removed, {"e3e3e3e3e3e3", "e4e4e4e4e4e4", "f3f3f3f3f3f3"})
        self.assertNotIn("aaaaaaaaaaaa", removed)
        self.assertNotIn("cccccccccccc", removed)
        self.assertNotIn("999999999999", removed)
        for c in runner.remote():
            self.assertNotIn("volume prune", c)
            self.assertNotIn("image prune", c)
            self.assertNotIn(" -f", c)


    def test_rm_failure_warning_has_docker_message(self):
        ls = "\n".join(f"ghcr.io/letsrevel/revel 1.0.{i} {i:x}{i:x}{i:x}{i:x}{i:x}{i:x}{i:x}{i:x}{i:x}{i:x}{i:x}{i:x} 2026-01-0{i} 10:00:00 +0000 UTC" for i in range(1, 6))
        code, _ = self.go(["deploy", "--be", "3.2.0", "--yes"],
                          extra=[("migrate --check", R(0)), ("docker image ls", R(0, ls)),
                                 ("docker image rm", R(1, "", "Error: image is being used\nsecond"))])
        self.assertEqual(code, 0)
        self.assertIn("image is being used", self.err)
        self.assertNotIn("second", self.err)


class StatusTests(Base):
    def test_inspect_matched_by_id_and_running_preferred(self):
        ps = json.dumps([{"Service": "web", "ID": "dead", "State": "exited"},
                         {"Service": "web", "ID": "live", "State": "running"},
                         {"Service": "frontend", "ID": "gone", "State": "running"}])
        inspect = (f"live00ff ghcr.io/letsrevel/revel:3.2.0 {NEW_ID}\n"
                   f"dead11ee ghcr.io/letsrevel/revel:3.0.0 {OLD_ID}\n")
        rules = [("docker compose ps", R(0, ps)), ("docker inspect", R(0, inspect)),
                 ("docker image inspect", R(0, f'{NEW_ID} ["ghcr.io/letsrevel/revel@sha256:newbe"]\n'))]
        ctx = rc.Ctx(FakeRunner(rules), FakeRegistry(), rc.PROD, self.tmp.name)
        info = rc.collect_services(ctx)
        self.assertEqual(info["web"]["image"], "ghcr.io/letsrevel/revel:3.2.0")
        self.assertEqual(info["web"]["state"], "running")
        self.assertEqual(info["web"]["digest"], "sha256:newbe")
        self.assertNotIn("frontend", info)  # no inspect line: skipped, not mis-paired

    def test_ps_failure_raises(self):
        ctx = rc.Ctx(FakeRunner([("docker compose ps", R(255, "", "ssh: no route"))]), FakeRegistry(),
                     rc.PROD, self.tmp.name)
        with self.assertRaisesRegex(rc.CtlError, "no route"):
            rc.collect_services(ctx)

    def test_env_read_ssh_failure_raises_and_stops_deploy(self):
        code, runner = self.go(["deploy", "--be", "3.2.0", "--yes"],
                               extra=[("grep -E", R(255, "", "Connection refused"))])
        self.assertEqual(code, 1)
        self.assertIn("Connection refused", self.err)
        self.assertFalse(runner.find("pull"))

    def test_env_spaces_and_export_are_parsed(self):
        env = "REVEL_TAG = 3.3.0\nexport REVEL_FRONTEND_TAG = '2.5.0'  # pin\n"
        self.go(["status", "--no-migrations"], extra=[("grep -E", R(0, env))])
        self.assertIn("REVEL_TAG=3.3.0", self.out)
        self.assertIn("REVEL_FRONTEND_TAG=2.5.0", self.out)

    def test_env_grep_no_match_is_fine(self):
        code, _ = self.go(["status", "--no-migrations"], extra=[("grep -E", R(1))])
        self.assertEqual(code, 0)
        self.assertIn("(not set)", self.out)

    def test_never_reads_whole_env(self):
        code, runner = self.go(["status"], extra=[("migrate --check", R(1))])
        self.assertEqual(code, 0)
        for cmd in runner.remote():
            self.assertNotIn("cat", cmd.split())
            self.assertNotIn("cat .env", cmd)
        greps = [c for c in runner.remote() if ".env" in c]
        self.assertEqual(greps, ["grep -E '^[[:space:]]*(export[[:space:]]+)?REVEL_(FRONTEND_)?TAG[[:space:]]*=' .env"])
        self.assertIn("REVEL_TAG=3.1.0", self.out)
        self.assertIn("Pending migrations (running web image): pending", self.out)
        self.assertIn("sha256:oldbe", self.out)
        self.assertIn(("REVEL_TAG=3.1.0 docker compose run --rm --no-deps -T post_deploy python manage.py "
                       "migrate --check"), runner.remote())

    def test_migration_check_uses_running_image_not_env(self):
        code, runner = self.go(["status"], extra=[("grep -E", R(0, "REVEL_TAG=3.3.0\n")), ("migrate --check", R(0))])
        self.assertEqual(code, 0)
        checks = [c for c in runner.remote() if "migrate --check" in c]
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0].startswith("REVEL_TAG=3.1.0 "))
        self.assertIn("Pending migrations (running web image): none", self.out)

    def test_migration_check_unknown_for_untagged_image(self):
        latest = R(0, f"cw ghcr.io/letsrevel/revel:latest {OLD_ID}\n")
        code, runner = self.go(["status"], extra=[("docker inspect", latest)])
        self.assertEqual(code, 0)
        self.assertFalse(runner.find("migrate --check"))
        self.assertIn("Pending migrations (running web image): unknown", self.out)

    def test_migration_check_unknown_when_web_not_running(self):
        exited = R(0, json.dumps([{"Service": "web", "ID": "cw", "State": "exited"}]))
        code, runner = self.go(["status"], extra=[("docker compose ps", exited)])
        self.assertEqual(code, 0)
        self.assertFalse(runner.find("migrate --check"))
        self.assertIn("Pending migrations (running web image): unknown", self.out)

    def test_no_migrations_flag_and_ndjson_ps(self):
        ndjson = '{"Service":"web","ID":"cw","State":"running"}\n{"Service":"frontend","ID":"cf","State":"exited"}\n'
        rules = [("docker compose ps", R(0, ndjson))] + status_rules()
        code, runner = self.go(["status", "--no-migrations"], rules=rules)
        self.assertEqual(code, 0)
        self.assertFalse(runner.find("migrate"))
        self.assertIn("exited", self.out)

    def test_parse_ps_array_and_lines(self):
        self.assertEqual(len(rc.parse_ps('[{"a":1},{"a":2}]')), 2)
        self.assertEqual(len(rc.parse_ps('{"a":1}\n{"a":2}\n')), 2)
        self.assertEqual(rc.parse_ps(""), [])


class HistoryTests(Base):
    def test_ssh_failure_is_an_error(self):
        code, _ = self.go(["history"], rules=[("tail", R(255, "", "ssh: timeout"))])
        self.assertEqual(code, 1)
        self.assertNotIn("No deploys recorded yet", self.out)
        self.assertIn("timeout", self.err)

    def test_cd_failure_is_an_error(self):
        code, _ = self.go(["history"], rules=[("tail", R(1, "", "cd: no such directory"))])
        self.assertEqual(code, 1)
        self.assertNotIn("No deploys recorded yet", self.out)
        self.assertIn("no such directory", self.err)

    def test_columns_include_previous(self):
        line = json.dumps({"time": "t", "who": "me", "be": "3.2.0", "previous_be": "3.1.0",
                           "previous_fe": "2.40.0", "result": "ok"})
        self.go(["history"], rules=[("tail", R(0, line))])
        header = self.out.splitlines()[0].split()
        self.assertEqual(header, ["time", "who", "kind", "be", "fe", "previous_be", "previous_fe", "migrations",
                                  "rollback", "backup", "result"])

    def test_table(self):
        line = json.dumps({"time": "2026-12-03T10:00:00Z", "who": "me", "be": "3.2.0", "fe": None,
                           "migrations": "none", "backup": None, "result": "ok"})
        code, runner = self.go(["history", "-n", "5"], rules=[("tail", R(0, line + "\n"))])
        self.assertEqual(code, 0)
        self.assertIn("{ test -f deploy-history.jsonl || exit 3; tail -n 5 deploy-history.jsonl; }", runner.remote())
        self.assertIn("3.2.0", self.out)
        self.assertIn("result", self.out)

    def test_n_must_be_positive(self):
        with self.assertRaises(SystemExit) as cm:
            self.go(["history", "-n", "0"])
        self.assertEqual(cm.exception.code, 2)

    def test_missing_file(self):
        code, _ = self.go(["history"], rules=[("tail", R(3))])
        self.assertEqual(code, 0)
        self.assertIn("No deploys recorded yet", self.out)

    def test_empty_file(self):
        code, _ = self.go(["history"], rules=[("tail", R(0, "not json\n"))])
        self.assertEqual(code, 0)
        self.assertIn("No deploys recorded yet", self.out)


if __name__ == "__main__":
    unittest.main()
