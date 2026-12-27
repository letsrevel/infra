"""Tests for rotate.py. No docker, no network: the runner is faked.

    python3 -m unittest rotation/test_rotate.py
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manifest as mf  # noqa: E402
import rotate as r  # noqa: E402

SERVICES = ["web", "celery_default", "celery_webhooks", "beat", "telegram", "frontend", "revel_postgres", "pgbouncer",
            "postgres-exporter", "grafana", "alertmanager", "canary"]

ENV = """# header comment
SECRET_KEY=oldsecretkey
SALT_KEY="oldsalt+/="
SECRET_KEY_FALLBACKS=
SALT_KEY_FALLBACKS=
UNSUBSCRIBE_SIGNING_KEYS=
DB_USER=revel
DB_NAME=revel
DB_PASSWORD=olddbpass
STRIPE_SECRET_KEY=sk_old
STRIPE_WEBHOOK_SECRETS=whsec_old
TELEGRAM_BOT_TOKEN='tg-old' # bot
GRAFANA_ADMIN_PASSWORD=oldgraf
OIDC_SIGNING_KEY_PATH=/app/certs/oidc.pem
OIDC_SIGNING_KEYS_INACTIVE_PATHS=
API_DOMAIN=api.example.test
"""


def first_check_fails():
    """A verify that fails once (the rollout) and passes after (the verify that follows a rollback)."""
    seen: list[int] = []
    return lambda line: line.endswith("manage.py check") and not seen and bool(seen.append(1) or True)


class FakeRunner:
    """Records every call; ``fail`` is a predicate on the argv string that makes a call exit 1."""

    def __init__(self, base: Path, fail=None, fail_call=None, on_roll=None, logs="") -> None:
        self.base, self.fail, self.fail_call, self.on_roll, self.logs, self.calls = base, fail, fail_call, on_roll, logs, []

    def run(self, argv, *, input_text=None, stdout_path=None, stream=False):
        call = SimpleNamespace(argv=list(argv), input=input_text, stdout_path=stdout_path, stream=stream)
        self.calls.append(call)
        line = " ".join(argv)
        if "deploy-rollout.sh" in line and self.on_roll:
            self.on_roll(line)
        if (self.fail and self.fail(line)) or (self.fail_call and self.fail_call(call)):
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if argv[:3] == ["docker", "compose", "logs"]:
            return SimpleNamespace(returncode=0, stdout=self.logs, stderr="")
        if line == "docker compose --profile * config --services":
            return SimpleNamespace(returncode=0, stdout="\n".join([*SERVICES, "flower"]), stderr="")
        if line == "docker compose config --services":
            return SimpleNamespace(returncode=0, stdout="\n".join(SERVICES), stderr="")
        if argv[:4] == ["docker", "compose", "ps", "--format"]:
            rows = [{"Service": s, "State": "running", "Health": "healthy"} for s in argv[5:] if s != "--all"]
            return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")
        if argv[0] == "openssl":
            Path(argv[argv.index("-out") + 1]).write_text("PEM")
        if argv[0] == "age":
            Path(stdout_path).write_bytes(b"ENCRYPTED")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def argv_lines(self):
        return [" ".join(c.argv) for c in self.calls]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".env").write_text(ENV)
        os.chmod(self.tmp / ".env", 0o600)
        (self.tmp / "deploy-rollout.sh").write_text("#!/bin/sh\n")
        (self.tmp / "certs").mkdir()
        (self.tmp / "certs" / "oidc.pem").write_text("OLDPEM")
        self.clock = [datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)]
        self.out: list[str] = []
        self.secrets_in: list[str] = []

    def make(self, fail=None, prompts=(), files=(), maintenance=False, **kw) -> r.Rotator:
        self.runner = FakeRunner(self.tmp, fail, **kw)
        sec, plain = iter(prompts), iter(files)

        def prompt_secret(_msg):
            v = next(sec)
            self.secrets_in.append(v)
            return v

        return r.Rotator(self.tmp, self.runner, prompt_secret=prompt_secret, prompt=lambda _m: next(plain),
                         now=lambda: self.clock[0], sleep=lambda _s: None, out=self.out.append,
                         maintenance=maintenance)

    def env(self, name: str) -> str | None:
        return r.get_env((self.tmp / ".env").read_text(), name)

    def advance(self, **kw) -> None:
        self.clock[0] += timedelta(**kw)


class EnvEditTests(Base):
    def test_only_target_line_changes_preserving_comments_quotes_order(self) -> None:
        text = '# c1\nA=1\nB="two words" # why\nC=\'x\'\n\n# c2\nD=plain # tail\n'
        out = r.set_env(text, "B", 'new$val"q')
        self.assertEqual(out, '# c1\nA=1\nB="new\\$val\\"q" # why\nC=\'x\'\n\n# c2\nD=plain # tail\n')
        self.assertEqual(r.get_env(out, "B"), 'new$val"q')
        out = r.set_env(text, "C", "y")
        self.assertIn("C='y'\n", out)
        out = r.set_env(text, "D", "has space")
        self.assertIn('D="has space" # tail\n', out)

    def test_idempotent(self) -> None:
        once = r.set_env(ENV, "SECRET_KEY", "abc-DEF_123")
        self.assertEqual(r.set_env(once, "SECRET_KEY", "abc-DEF_123"), once)
        self.assertEqual(r.set_env(ENV, "DB_USER", "revel"), ENV)  # unchanged value: byte-identical

    def test_missing_key_is_appended_and_last_assignment_wins(self) -> None:
        self.assertTrue(r.set_env("A=1", "B", "2").endswith("A=1\nB=2\n"))
        out = r.set_env("A=1\nA=2\n", "A", "3")
        self.assertEqual(out, "A=1\nA=3\n")

    def test_newline_in_value_rejected(self) -> None:
        with self.assertRaises(r.RotationError):
            r.set_env("A=1\n", "A", "x\ny")

    def test_atomic_write_keeps_mode_and_leaves_no_temp(self) -> None:
        p = self.tmp / ".env"
        os.chmod(p, 0o640)
        r.write_atomic(p, "A=1\n")
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o640)
        self.assertEqual(p.read_text(), "A=1\n")
        with mock.patch.object(r.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                r.write_atomic(p, "A=2\n")
        self.assertEqual(p.read_text(), "A=1\n")
        self.assertEqual([f.name for f in self.tmp.iterdir() if ".tmp." in f.name], [])

    def test_backup_is_0600_and_unique(self) -> None:
        b1 = r.backup_file(self.tmp / ".env", self.clock[0])
        self.assertEqual(stat.S_IMODE(b1.stat().st_mode), 0o600)
        self.assertEqual(b1.read_text(), ENV)
        b2 = r.backup_file(self.tmp / ".env", self.clock[0])  # same timestamp: never overwrites
        self.assertNotEqual(b1, b2)


class ListOpsTests(Base):
    def test_prepend_dedupe_drop(self) -> None:
        self.assertEqual(r.csv_prepend(["a", "b"], "c"), ["c", "a", "b"])
        self.assertEqual(r.csv_prepend(["a", "b"], "b"), ["b", "a"])
        self.assertEqual(r.csv_drop(["a", "b", "c"], ["a", "c"]), ["b"])
        self.assertEqual(r.csv_split(" a, ,b ,"), ["a", "b"])

    def test_generated_secrets_never_contain_a_comma(self) -> None:
        self.assertFalse(any("," in r.generate_secret() for _ in range(2000)))

    def test_salt_is_kept_whole_and_never_split(self) -> None:
        rot = self.make()
        rot.stage(["SALT_KEY"])
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "oldsalt+/=")
        new = self.env("SALT_KEY")
        self.assertNotIn(",", new)
        self.assertEqual(r.csv_split(self.env("SALT_KEY")), [new])

    def test_salt_with_comma_is_refused(self) -> None:
        (self.tmp / ".env").write_text('SALT_KEY="a,b"\nSALT_KEY_FALLBACKS=\n')
        rot = self.make()
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertEqual(self.env("SALT_KEY"), "a,b")

    def test_promotion_puts_old_key_first_and_keeps_the_rest(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("SALT_KEY_FALLBACKS=", "SALT_KEY_FALLBACKS=older1,older2"))
        self.make().stage(["SALT_KEY"])
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "oldsalt+/=,older1,older2")


class UnsubscribePinTests(Base):
    def test_pin_set_before_secret_key_rotation(self) -> None:
        rot = self.make()
        rot.stage(["SECRET_KEY"])
        pin = r.csv_split(self.env("UNSUBSCRIBE_SIGNING_KEYS"))
        self.assertEqual(len(pin), 2)
        self.assertEqual(pin[1], "oldsecretkey")
        self.assertNotEqual(pin[0], self.env("SECRET_KEY"))
        self.assertEqual(self.env("SECRET_KEY_FALLBACKS"), "oldsecretkey")

    def test_existing_pin_is_left_alone(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("UNSUBSCRIBE_SIGNING_KEYS=", "UNSUBSCRIBE_SIGNING_KEYS=k1,k0"))
        self.make().stage(["SECRET_KEY"])
        self.assertEqual(self.env("UNSUBSCRIBE_SIGNING_KEYS"), "k1,k0")

    def test_rollback_restores_secret_key_but_keeps_the_pin(self) -> None:
        rot = self.make()
        rot.stage(["SECRET_KEY"])
        pin = self.env("UNSUBSCRIBE_SIGNING_KEYS")
        new = self.env("SECRET_KEY")
        rot.rollback("SECRET_KEY")
        self.assertEqual(self.env("SECRET_KEY"), "oldsecretkey")
        self.assertEqual(self.env("SECRET_KEY_FALLBACKS"), new)  # a key that was primary is never removed
        self.assertEqual(self.env("UNSUBSCRIBE_SIGNING_KEYS"), pin)

    def test_pin_is_never_dropped_by_finalize(self) -> None:
        rot = self.make()
        rot.stage(["SECRET_KEY"])
        pin = self.env("UNSUBSCRIBE_SIGNING_KEYS")
        rot.migrate()
        self.advance(days=31)
        rot.finalize(["SECRET_KEY"], archive=False)
        self.assertEqual(self.env("UNSUBSCRIBE_SIGNING_KEYS"), pin)
        self.assertEqual(self.env("SECRET_KEY_FALLBACKS"), "")


class StateMachineTests(Base):
    def test_transitions(self) -> None:
        self.assertEqual(r.next_step("idle", "stage"), "staged")
        self.assertEqual(r.next_step("staged", "migrate"), "migrated")
        self.assertEqual(r.next_step("migrated", "finalize"), "finalized")
        self.assertEqual(r.next_step("finalized", "stage"), "staged")
        for step, action in [("idle", "finalize"), ("idle", "rollback"), ("migrated", "rollback"),
                             ("staged", "stage"), ("finalized", "finalize")]:
            with self.assertRaises(r.RotationError):
                r.next_step(step, action)

    def test_grace_and_migrate_gates(self) -> None:
        rot = self.make()
        rot.stage(["SECRET_KEY"])
        self.assertEqual(rot.step_of("SECRET_KEY"), "staged")
        self.assertEqual(rot.finalize(["SECRET_KEY"], force=True, archive=False), 1)  # not migrated: even --force
        rot.migrate()
        self.assertEqual(rot.step_of("SECRET_KEY"), "migrated")
        self.assertEqual(rot.finalize(["SECRET_KEY"], archive=False), 1)  # grace still open
        self.assertEqual(self.env("SECRET_KEY_FALLBACKS"), "oldsecretkey")
        self.assertEqual(rot.finalize(["SECRET_KEY"], force=True, archive=False), 0)
        self.assertEqual(self.env("SECRET_KEY_FALLBACKS"), "")
        self.assertEqual(rot.step_of("SECRET_KEY"), "finalized")

    def test_finalize_after_grace_without_force(self) -> None:
        rot = self.make()
        rot.stage(["SECRET_KEY"])
        rot.migrate()
        self.advance(days=30, minutes=1)
        self.assertEqual(rot.finalize(["SECRET_KEY"], archive=False), 0)

    def test_salt_has_no_time_grace_only_migrate(self) -> None:
        rot = self.make()
        rot.stage(["SALT_KEY"])
        rot.migrate()
        self.assertEqual(rot.finalize(["SALT_KEY"], archive=False), 0)

    def test_backups_deleted_after_finalize_and_state_has_no_values(self) -> None:
        rot = self.make()
        rot.stage(["SALT_KEY"])
        self.assertTrue(list(self.tmp.glob(".env.bak.*")))
        rot.migrate()
        rot.finalize(["SALT_KEY"], archive=False)
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])
        state = (self.tmp / "rotation" / "state.json").read_text()
        self.assertNotIn("oldsalt", state)
        self.assertNotIn(self.env("SALT_KEY"), state)

    def test_verify_failure_rolls_back_automatically(self) -> None:
        rot = self.make(fail=first_check_fails(), prompts=["sk_new"])
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY"]), 1)
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "idle")
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_preflight_requires_backend_support(self) -> None:
        rot = self.make(fail=lambda line: "help rotate_encrypted_fields" in line)
        with self.assertRaises(r.RotationError):
            rot.stage(["SECRET_KEY", "SALT_KEY"])
        self.assertEqual(self.env("SECRET_KEY"), "oldsecretkey")

    def test_archive_requires_age_and_recipient(self) -> None:
        rot = self.make()
        rot.stage(["SALT_KEY"])
        rot.migrate()
        with mock.patch.object(r.shutil, "which", return_value=None):
            with self.assertRaises(r.RotationError):
                rot.finalize(["SALT_KEY"])
        with mock.patch.object(r.shutil, "which", return_value="/usr/bin/age"), \
                mock.patch.dict(os.environ, {"ROTATION_AGE_RECIPIENT": ""}):
            with self.assertRaises(r.RotationError):
                rot.finalize(["SALT_KEY"])
        self.assertEqual(rot.step_of("SALT_KEY"), "migrated")

    def test_archive_pipes_retired_values_to_age_stdin(self) -> None:
        (self.tmp / ".env").write_text(ENV + "ROTATION_AGE_RECIPIENT=age1abc\n")
        rot = self.make()
        rot.stage(["SALT_KEY"])
        rot.migrate()
        with mock.patch.object(r.shutil, "which", return_value="/usr/bin/age"):
            self.assertEqual(rot.finalize(["SALT_KEY"]), 0)
        calls = [c for c in self.runner.calls if c.argv[0] == "age"]
        self.assertEqual(calls[0].input, "x")  # trial encryption first, to /dev/null
        self.assertEqual(str(calls[0].stdout_path), os.devnull)
        call = calls[1]
        self.assertEqual(call.argv, ["age", "-r", "age1abc"])
        self.assertIn("SALT_KEY=oldsalt+/=", call.input)
        self.assertFalse(str(call.stdout_path).endswith(".age"))  # a temp name: .age appears only when complete
        self.assertEqual(len(list((self.tmp / "rotation" / "archive").glob("*.age"))), 1)
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_stripe_list_append_and_finalize_drops_only_old(self) -> None:
        rot = self.make(prompts=["whsec_new1, whsec_new2"])
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_old,whsec_new1,whsec_new2")
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"], archive=False), 1)  # 24h grace
        self.advance(hours=25)
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"], archive=False), 0)
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_new1,whsec_new2")

    def test_oidc_new_key_is_644_and_old_path_goes_inactive(self) -> None:
        rot = self.make()
        rot.stage(["OIDC_SIGNING_KEY_PATH"])
        new = self.env("OIDC_SIGNING_KEY_PATH")
        self.assertNotEqual(new, "/app/certs/oidc.pem")
        self.assertEqual(stat.S_IMODE((self.tmp / "certs" / new.rsplit("/", 1)[1]).stat().st_mode), 0o644)
        self.assertEqual(self.env("OIDC_SIGNING_KEYS_INACTIVE_PATHS"), "/app/certs/oidc.pem")
        self.advance(days=31)
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH"], archive=False), 0)
        self.assertEqual(self.env("OIDC_SIGNING_KEYS_INACTIVE_PATHS"), "")

    def test_oidc_skipped_when_unset(self) -> None:
        (self.tmp / ".env").write_text("OIDC_SIGNING_KEY_PATH=\n")
        self.make().stage(["OIDC_SIGNING_KEY_PATH"])
        self.assertFalse(list(self.tmp.glob(".env.bak.*")))

    def test_db_requires_maintenance_and_confirmation(self) -> None:
        with self.assertRaises(r.RotationError):
            self.make().prepare(mf.MANIFEST["DB_PASSWORD"], ENV)
        rot = self.make(maintenance=True, files=["nope"])
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 1)
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        self.assertFalse([c for c in self.runner.calls if "psql" in c.argv])

    def test_db_flow_order(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE])
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 0)
        lines = self.runner.argv_lines()
        alter = next(i for i, x in enumerate(lines) if "psql" in x)
        pgb = next(i for i, x in enumerate(lines) if "--force-recreate pgbouncer" in x)
        exp = next(i for i, x in enumerate(lines) if "--force-recreate postgres-exporter" in x)
        roll = next(i for i, x in enumerate(lines) if x.endswith("deploy-rollout.sh roll web celery_default celery_webhooks beat telegram"))
        self.assertTrue(alter < pgb < exp < roll)
        sql = self.runner.calls[alter].input
        self.assertIn("ALTER ROLE \"revel\" PASSWORD 'SCRAM-SHA-256$4096:", sql)
        self.assertNotIn(self.env("DB_PASSWORD"), sql)  # only the verifier leaves the host

    def test_failed_force_recreate_fails_the_db_roll(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE],
                        fail=lambda line: "--force-recreate pgbouncer" in line)
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 1)
        self.assertFalse([x for x in self.runner.argv_lines() if "deploy-rollout.sh" in x])  # no rollout ran

    def test_grafana_resets_via_stdin_and_does_not_roll(self) -> None:
        rot = self.make()
        rot.stage(["GRAFANA_ADMIN_PASSWORD"])
        call = [c for c in self.runner.calls if "reset-admin-password" in c.argv][0]
        self.assertEqual(call.input.strip(), self.env("GRAFANA_ADMIN_PASSWORD"))
        self.assertFalse([x for x in self.runner.argv_lines() if "deploy-rollout.sh" in x])

    def test_third_party_rejects_empty_and_file_needs_644(self) -> None:
        rot = self.make(prompts=["x\ny"])
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY"]), 1)  # a newline in a value is an error
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        (self.tmp / ".env").write_text("GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH=/app/certs/a.json\n")
        (self.tmp / "certs" / "b.json").write_text("{}")
        os.chmod(self.tmp / "certs" / "b.json", 0o600)
        rot = self.make(files=["/app/certs/b.json"])
        self.assertEqual(rot.stage(["GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH"]), 1)
        os.chmod(self.tmp / "certs" / "b.json", 0o644)
        rot = self.make(files=["/app/certs/b.json"])
        self.assertEqual(rot.stage(["GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH"]), 0)
        self.assertEqual(self.env("GOOGLE_WALLET_SERVICE_ACCOUNT_KEY_PATH"), "/app/certs/b.json")

    def test_services_outside_active_profiles_are_left_to_the_roll_script(self) -> None:
        # The script skips an inactive profile and rejects an undefined name (RollScriptTests): the tool
        # must not drop a target itself, or a typo in the manifest would pass silently.
        rot = self.make(prompts=["x"], files=[r.TELEGRAM_CONFIRM_PHRASE])
        with mock.patch.object(r.Rotator, "active_services", return_value={"web"}):
            rot.stage(["TELEGRAM_BOT_TOKEN"])
        self.assertTrue([x for x in self.runner.argv_lines() if x.endswith("deploy-rollout.sh roll telegram")])
        ps = [x for x in self.runner.argv_lines() if x.startswith("docker compose ps")]
        self.assertFalse([x for x in ps if "telegram" in x])  # but an inactive service is not health-checked

    def test_undefined_roll_target_fails_the_roll(self) -> None:
        rot = self.make(fail=lambda line: line.endswith("deploy-rollout.sh roll nosuch"))
        with self.assertRaisesRegex(r.RotationError, "roll nosuch failed"):
            rot.roll(["nosuch"])


class WebhooksWorkerTests(Base):
    def test_webhooks_worker_is_a_backend_service_rolled_after_celery_default(self) -> None:
        self.assertIn("celery_webhooks", mf.BACKEND)
        self.assertEqual(r.SERVICE_ORDER.index("celery_webhooks"), r.SERVICE_ORDER.index("celery_default") + 1)

    def test_secrets_read_by_the_backend_target_the_webhooks_worker(self) -> None:
        for name in ("SECRET_KEY", "SALT_KEY", "DB_PASSWORD"):
            secret = mf.MANIFEST[name]
            self.assertIn("celery_webhooks", secret.services, name)


class CheckDriftTests(Base):
    def test_unmanaged_secret_looking_keys_fail(self) -> None:
        bad, _ = r.check_drift(["FOO=1\n# NEW_VENDOR_API_TOKEN=\nSLACK_WEBHOOK_URL=\nSTRIPE_SECRET_KEY=\n"], None)
        self.assertEqual(bad, ["NEW_VENDOR_API_TOKEN", "SLACK_WEBHOOK_URL"])

    def test_managed_and_exempt_keys_pass(self) -> None:
        text = ("SECRET_KEY=\nSECRET_KEY_FALLBACKS=\nUNSUBSCRIBE_SIGNING_KEYS=\nTURNSTILE_SITE_KEY=\n"
                "ACCESS_TOKEN_LIFETIME_HOURS=1\nROTATION_AGE_RECIPIENT=\n# OIDC_SIGNING_KEYS_INACTIVE_PATHS=\n")
        self.assertEqual(r.check_drift([text], None)[0], [])

    def test_live_env_drift_and_missing_manifest_secrets(self) -> None:
        bad, missing = r.check_drift(["SECRET_KEY=\n"], "SECRET_KEY=x\nROGUE_PASSWORD=y\n")
        self.assertEqual(bad, ["ROGUE_PASSWORD"])
        self.assertIn("STRIPE_SECRET_KEY", missing)
        self.assertNotIn("SECRET_KEY", missing)

    def test_cli_exit_codes(self) -> None:
        (self.tmp / ".env.example").write_text("SECRET_KEY=\nBRAND_NEW_TOKEN=\n")
        rot = self.make()
        self.assertEqual(rot.check([self.tmp / ".env.example"]), 1)
        self.assertTrue(any("BRAND_NEW_TOKEN" in line for line in self.out))
        (self.tmp / ".env.example").write_text("SECRET_KEY=\n")
        self.assertEqual(rot.check([self.tmp / ".env.example"]), 0)

    def test_repo_env_example_is_covered_by_the_manifest(self) -> None:
        example = Path(__file__).resolve().parent.parent / ".env.example"
        self.assertEqual(r.check_drift([example.read_text()], None)[0], [])


class TwoPhaseTests(Base):
    def test_introduce_then_promote_with_a_rollout_between(self) -> None:
        snaps: list[str] = []
        rot = self.make(on_roll=lambda _l: snaps.append((self.tmp / ".env").read_text()))
        rot.stage(["SALT_KEY"])
        self.assertEqual(len(snaps), 2)
        new = self.env("SALT_KEY")
        # phase 1: old stays primary, the new key is already a fallback
        self.assertEqual(r.get_env(snaps[0], "SALT_KEY"), "oldsalt+/=")
        self.assertEqual(r.get_env(snaps[0], "SALT_KEY_FALLBACKS"), new)
        # phase 2: new is primary, old is first in the fallbacks
        self.assertEqual(r.get_env(snaps[1], "SALT_KEY"), new)
        self.assertEqual(r.get_env(snaps[1], "SALT_KEY_FALLBACKS"), "oldsalt+/=")
        self.assertEqual(rot.load_state()["secrets"]["SALT_KEY"]["phase"], 2)

    def test_unsubscribe_pin_is_in_place_before_promotion(self) -> None:
        snaps: list[str] = []
        self.make(on_roll=lambda _l: snaps.append((self.tmp / ".env").read_text())).stage(["SECRET_KEY"])
        pin1 = r.csv_split(r.get_env(snaps[0], "UNSUBSCRIBE_SIGNING_KEYS"))
        self.assertEqual(pin1[0], "oldsecretkey")  # phase 1: old key still first, so still signs with it
        self.assertEqual(len(pin1), 2)
        self.assertEqual(r.get_env(snaps[0], "SECRET_KEY"), "oldsecretkey")
        pin2 = r.csv_split(r.get_env(snaps[1], "UNSUBSCRIBE_SIGNING_KEYS"))
        self.assertEqual(pin2, [pin1[1], "oldsecretkey"])  # phase 2: promoted, new first

    def test_phase1_verify_failure_restores_old_config(self) -> None:
        rot = self.make(fail=first_check_fails())
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertEqual(self.env("SALT_KEY"), "oldsalt+/=")
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "")
        self.assertEqual(rot.step_of("SALT_KEY"), "idle")

    def test_phase2_verify_failure_keeps_the_new_key_as_fallback(self) -> None:
        checks = []
        rot = self.make(fail=lambda line: line.endswith("manage.py check") and (checks.append(1) or len(checks) == 2))
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertEqual(self.env("SALT_KEY"), "oldsalt+/=")
        new = self.env("SALT_KEY_FALLBACKS")
        self.assertTrue(new and new != "oldsalt+/=")
        entry = rot.load_state()["secrets"]["SALT_KEY"]
        self.assertEqual((entry["step"], entry["phase"], entry["ever_primary"]), ("staged", 1, True))
        self.assertTrue(list(self.tmp.glob(".env.bak.*")))  # the backup holding the new key stays
        self.assertNotIn(new, json.dumps(entry))

    def test_rollback_after_phase1_is_clean_but_never_after_the_key_was_primary(self) -> None:
        rot = self.make(on_roll=lambda _l: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):  # crash right after phase 1 was written
            rot.stage(["SALT_KEY"])
        rot = self.make()
        rot.rollback("SALT_KEY")
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "")
        self.assertEqual(rot.step_of("SALT_KEY"), "idle")
        rot.stage(["SALT_KEY"])
        rot.rollback("SALT_KEY")  # phase 2 -> back to phase 1, key kept
        kept = self.env("SALT_KEY_FALLBACKS")
        self.assertTrue(kept)
        with self.assertRaises(r.RotationError):  # it has been primary: cannot be removed
            rot.rollback("SALT_KEY")
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), kept)

    def test_crash_between_phases_resumes_with_the_same_key(self) -> None:
        calls = []
        rot = self.make(on_roll=lambda _l: (calls.append(1), len(calls) == 1 and (_ for _ in ()).throw(KeyboardInterrupt())))
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["SALT_KEY"])
        introduced = self.env("SALT_KEY_FALLBACKS")
        self.assertEqual(self.env("SALT_KEY"), "oldsalt+/=")
        snaps: list[str] = []
        rot = self.make(on_roll=lambda _l: snaps.append((self.tmp / ".env").read_text()))
        self.assertEqual(rot.stage(["SALT_KEY"]), 0)  # resumes: promotes, does not generate another key
        self.assertEqual(self.env("SALT_KEY"), introduced)
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "oldsalt+/=")
        # the phase 1 rollout is repeated BEFORE the promoted config is rolled (the first run may never have applied it)
        self.assertEqual(len(snaps), 2)
        self.assertEqual(r.get_env(snaps[0], "SALT_KEY"), "oldsalt+/=")
        self.assertEqual(r.get_env(snaps[0], "SALT_KEY_FALLBACKS"), introduced)
        self.assertEqual(r.get_env(snaps[1], "SALT_KEY"), introduced)

    def test_resume_does_not_promote_when_the_phase1_rollout_fails(self) -> None:
        rot = self.make(on_roll=lambda _l: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["SALT_KEY"])
        introduced = self.env("SALT_KEY_FALLBACKS")
        rot = self.make(fail=lambda line: "deploy-rollout.sh" in line)
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertEqual(self.env("SALT_KEY"), "oldsalt+/=")  # still not promoted
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), introduced)
        entry = rot.load_state()["secrets"]["SALT_KEY"]
        self.assertEqual((entry["step"], entry["phase"]), ("staged", 1))

    def test_preexisting_pin_is_never_touched(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("UNSUBSCRIBE_SIGNING_KEYS=", "UNSUBSCRIBE_SIGNING_KEYS=k1,oldsecretkey,k0"))
        snaps: list[str] = []
        self.make(on_roll=lambda _l: snaps.append((self.tmp / ".env").read_text())).stage(["SECRET_KEY"])
        self.assertEqual([r.get_env(x, "UNSUBSCRIBE_SIGNING_KEYS") for x in snaps], ["k1,oldsecretkey,k0"] * 2)

    def test_rollback_after_phase1_removes_the_pin_created_in_this_run(self) -> None:
        rot = self.make(on_roll=lambda _l: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["SECRET_KEY"])
        self.assertTrue(self.env("UNSUBSCRIBE_SIGNING_KEYS"))
        self.make().rollback("SECRET_KEY")
        self.assertEqual(self.env("UNSUBSCRIBE_SIGNING_KEYS"), "")

    def test_rollback_of_a_failed_phase1_removes_the_pin(self) -> None:
        self.make(fail=lambda line: line.endswith("manage.py check")).stage(["SECRET_KEY"])
        self.assertEqual(self.env("UNSUBSCRIBE_SIGNING_KEYS"), "")

    def test_migrate_needs_phase_two(self) -> None:
        rot = self.make(on_roll=lambda _l: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["SALT_KEY"])
        with self.assertRaises(r.RotationError):
            self.make().migrate()


class FinalizeSafetyTests(Base):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / ".env").write_text(ENV + "ROTATION_AGE_RECIPIENT=age1abc\n")
        self.failing = False
        self.which = mock.patch.object(r.shutil, "which", return_value="/usr/bin/age")
        self.which.start()
        self.addCleanup(self.which.stop)

    def staged(self, **kw) -> r.Rotator:
        rot = self.make(**kw)
        rot.stage(["SALT_KEY"])
        rot.migrate()
        return rot

    def test_archive_failure_changes_nothing(self) -> None:
        rot = self.staged(fail_call=lambda c: c.argv[0] == "age" and (c.input or "").startswith("# retired"))
        before, baks = (self.tmp / ".env").read_text(), sorted(self.tmp.glob(".env.bak.*"))
        n_calls = len(self.runner.calls)
        self.assertEqual(rot.finalize(["SALT_KEY"]), 1)
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertEqual(sorted(self.tmp.glob(".env.bak.*")), baks)
        self.assertEqual(rot.step_of("SALT_KEY"), "migrated")
        self.assertFalse([c for c in self.runner.calls[n_calls:] if "deploy-rollout.sh" in " ".join(c.argv)])

    def test_bad_recipient_is_caught_by_a_trial_encryption_up_front(self) -> None:
        rot = self.staged(fail_call=lambda c: c.argv[0] == "age" and c.input == "x")
        before = (self.tmp / ".env").read_text()
        with self.assertRaises(r.RotationError):
            rot.finalize(["SALT_KEY"])
        self.assertEqual((self.tmp / ".env").read_text(), before)

    def test_verify_failure_restores_and_leaves_no_plaintext_copy(self) -> None:
        rot = self.staged(fail=lambda line: self.failing and line.endswith("manage.py check"))
        baks = sorted(self.tmp.glob(".env.bak.*"))
        self.failing = True
        self.assertEqual(rot.finalize(["SALT_KEY"]), 1)
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "oldsalt+/=")
        self.assertEqual(sorted(self.tmp.glob(".env.bak.*")), baks)
        self.assertEqual(rot.step_of("SALT_KEY"), "migrated")

    def test_failed_restore_roll_says_services_are_out_of_sync(self) -> None:
        rot = self.staged(fail=lambda line: self.failing and "deploy-rollout.sh" in line)
        self.failing = True
        self.assertEqual(rot.finalize(["SALT_KEY"]), 1)
        text = "\n".join(self.out)
        self.assertIn("out of sync", text)
        self.assertIn("deploy-rollout.sh roll web celery_default celery_webhooks beat telegram", text)
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "oldsalt+/=")

    def test_oidc_retired_pem_deleted_after_archive(self) -> None:
        rot = self.make()
        rot.stage(["OIDC_SIGNING_KEY_PATH"])
        self.advance(days=31)
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH"]), 0)
        self.assertFalse((self.tmp / "certs" / "oidc.pem").exists())

    def test_oidc_retired_pem_kept_without_archive(self) -> None:
        rot = self.make()
        rot.stage(["OIDC_SIGNING_KEY_PATH"])
        self.advance(days=31)
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH"], archive=False), 0)
        self.assertTrue((self.tmp / "certs" / "oidc.pem").exists())  # the only copy

    def test_oidc_deletion_refuses_paths_outside_certs(self) -> None:
        outside = self.tmp / "outside.pem"
        outside.write_text("X")
        (self.tmp / "certs" / "link.pem").symlink_to(outside)
        rot = self.make()
        with self.assertRaises(r.RotationError):
            rot.delete_retired_key("/app/certs/link.pem")
        with self.assertRaises(r.RotationError):
            rot.delete_retired_key("/etc/passwd")
        self.assertTrue(outside.exists())
        rot.delete_retired_key("/app/certs/oidc.pem")
        self.assertFalse((self.tmp / "certs" / "oidc.pem").exists())


class ErrorBudgetTests(Base):
    def test_only_structured_error_levels_count(self) -> None:
        count = lambda t: sum(1 for x in t.splitlines() if r.ERROR_LINE.search(x))  # noqa: E731
        self.assertEqual(count('{"level": "error", "event": "x"}\n{"level":"critical"}\n{"level": "ERROR"}'), 3)
        self.assertEqual(count("2026 ERROR django.request boom\nCRITICAL oops"), 2)
        for line in ('{"level": "info", "event": "task events.cleanup_error_logs done", "path": "/api/error-report"}',
                     '{"level": "info", "event": "GET /api/errors/list"}',
                     "INFO celery.app.trace Task payments.handle_error[abc] succeeded",
                     "debug: error_handler registered"):
            self.assertEqual(count(line), 0, line)

    def test_error_scan_reads_the_webhooks_worker_logs(self) -> None:
        rot = self.make()
        rot.verify(["web"], self.clock[0])
        logs = [c for c in self.runner.calls if "logs" in c.argv]
        self.assertTrue(logs)
        self.assertIn("celery_webhooks", logs[0].argv)

    def test_info_lines_mentioning_error_do_not_fail_verify(self) -> None:
        logs = "\n".join('{"level": "info", "event": "task cleanup_error_logs"}' for _ in range(20))
        rot = self.make(logs=logs)
        self.assertTrue(rot.verify(["web"], self.clock[0]))
        rot = self.make(logs="\n".join('{"level": "error"}' for _ in range(6)))
        self.assertFalse(rot.verify(["web"], self.clock[0]))


class StageGuardTests(Base):
    def test_db_password_is_refused_in_batch_and_with_other_secrets(self) -> None:
        for names, batch in ((["DB_PASSWORD"], True), (["DB_PASSWORD", "STRIPE_SECRET_KEY"], False)):
            rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE])
            with self.assertRaises(r.RotationError):
                rot.stage(names, batch=batch)
            self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
            self.assertFalse([c for c in self.runner.calls if "psql" in c.argv])

    def test_bundles_must_be_named_whole(self) -> None:
        with self.assertRaises(r.RotationError) as cm:
            r.select(["AWS_ACCESS_KEY_ID"], None)
        self.assertIn("aws", str(cm.exception))
        with self.assertRaises(r.RotationError) as cm:
            r.select(["APPLE_WALLET_CERT_PATH", "APPLE_WALLET_KEY_PATH"], None)
        self.assertIn("apple_wallet", str(cm.exception))
        self.assertEqual(len(r.select(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"], None)), 2)
        self.assertIn("APPLE_WALLET_KEY_PASSWORD", r.select([], "thirdparty"))

    def test_bundle_is_staged_atomically_in_one_roll(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        rolls = []
        rot = self.make(prompts=["akid_new", "aws_new"], on_roll=rolls.append)
        self.assertEqual(rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]), 0)
        self.assertEqual(len(rolls), 1)
        self.assertEqual((self.env("AWS_ACCESS_KEY_ID"), self.env("AWS_SECRET_ACCESS_KEY")), ("akid_new", "aws_new"))

    def test_bundle_failure_rolls_both_members_back(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        rot = self.make(prompts=["akid_new", "aws_new"], fail=first_check_fails())
        self.assertEqual(rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]), 1)
        self.assertEqual((self.env("AWS_ACCESS_KEY_ID"), self.env("AWS_SECRET_ACCESS_KEY")), ("akid_old", "aws_old"))
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_legacy_stripe_secret_seeds_the_old_list(self) -> None:
        (self.tmp / ".env").write_text("STRIPE_WEBHOOK_SECRETS=\nSTRIPE_WEBHOOK_SECRET=whsec_legacy\n")
        self.make(prompts=["whsec_new"]).stage(["STRIPE_WEBHOOK_SECRETS"])
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_legacy,whsec_new")

    def test_legacy_stripe_secret_is_refused(self) -> None:
        text = "STRIPE_WEBHOOK_SECRETS=\nSTRIPE_WEBHOOK_SECRET=whsec_legacy\n"
        (self.tmp / ".env").write_text(text)
        rot = self.make(prompts=["whsec_new"])
        with self.assertRaises(r.RotationError) as cm:
            rot.stage(["STRIPE_WEBHOOK_SECRET"])
        self.assertIn("STRIPE_WEBHOOK_SECRETS", str(cm.exception))
        self.assertEqual((self.tmp / ".env").read_text(), text)
        self.assertEqual(rot.load_state()["secrets"], {})
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_groups_never_select_legacy_stripe_secret(self) -> None:
        for g in ("thirdparty", "all"):
            names = r.select([], g)
            self.assertNotIn("STRIPE_WEBHOOK_SECRET", names)
            self.assertIn("STRIPE_WEBHOOK_SECRETS", names)

    def test_plan_shows_legacy_stripe_secret_as_rolled_via_the_list(self) -> None:
        self.assertIn("via STRIPE_WEBHOOK_SECRETS", [row[1] for row in self.make().rows() if row[0] == "STRIPE_WEBHOOK_SECRET"])


class RunnerTests(Base):
    def test_stderr_is_printed_on_failure(self) -> None:
        logs: list[str] = []
        res = r.Runner(self.tmp, log=logs.append).run([sys.executable, "-c", "import sys;sys.stderr.write('boom');sys.exit(3)"])
        self.assertEqual(res.returncode, 3)
        self.assertIn("boom", "\n".join(logs))

    def test_stream_mode_does_not_capture(self) -> None:
        res = r.Runner(self.tmp, log=lambda _l: None).run([sys.executable, "-c", "print('hi')"], stream=True)
        self.assertEqual(res.returncode, 0)

    def test_rollout_output_is_streamed(self) -> None:
        self.make().roll(["web"])
        call = [c for c in self.runner.calls if "deploy-rollout.sh" in " ".join(c.argv)][0]
        self.assertTrue(call.stream)


class ScramTests(unittest.TestCase):
    def test_rfc7677_client_proof_verifies_against_our_stored_key(self) -> None:
        import base64
        import hashlib
        import hmac
        salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
        v = r.scram_verifier("pencil", salt=salt)
        keys = v.split("$")[2]
        stored, server = (base64.b64decode(x) for x in keys.split(":"))
        self.assertTrue(v.startswith("SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ==$"))
        auth = ("n=user,r=rOprNGfwEbeRWgbNEkqO,"
                "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
                "c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0")
        sig = hmac.new(stored, auth.encode(), hashlib.sha256).digest()
        proof = base64.b64decode("dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
        client_key = bytes(a ^ b for a, b in zip(proof, sig))
        self.assertEqual(hashlib.sha256(client_key).digest(), stored)
        sig_srv = hmac.new(server, auth.encode(), hashlib.sha256).digest()
        self.assertEqual(base64.b64encode(sig_srv).decode(), "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")

    def test_random_salt_and_no_plaintext(self) -> None:
        a, b = r.scram_verifier("s3cret-pw"), r.scram_verifier("s3cret-pw")
        self.assertNotEqual(a, b)
        self.assertNotIn("s3cret-pw", a)
        self.assertRegex(a, r"^SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}:[A-Za-z0-9+/=]{44}$")


class ReviewRound3Tests(Base):
    # 0. the new value reaches .env before the live credential changes
    def test_env_write_failure_means_the_live_hook_never_runs(self) -> None:
        real = r.write_atomic

        def failing(path, text):
            if Path(path).name == ".env":
                raise OSError("disk full")
            return real(path, text)

        for name, kw in (("DB_PASSWORD", dict(maintenance=True, files=[r.DB_CONFIRM_PHRASE])),
                         ("GRAFANA_ADMIN_PASSWORD", {})):
            rot = self.make(**kw)
            before = (self.tmp / ".env").read_text()
            with mock.patch.object(r, "write_atomic", failing), self.assertRaises(OSError):
                rot.stage([name])
            self.assertFalse([c for c in self.runner.calls if "psql" in c.argv or "reset-admin-password" in c.argv])
            self.assertEqual((self.tmp / ".env").read_text(), before)
            self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_hook_failure_restores_env(self) -> None:
        for name, kw, marker in (("DB_PASSWORD", dict(maintenance=True, files=[r.DB_CONFIRM_PHRASE]), "psql"),
                                 ("GRAFANA_ADMIN_PASSWORD", {}, "reset-admin-password")):
            rot = self.make(fail=lambda line, m=marker: m in line, **kw)
            before = (self.tmp / ".env").read_text()
            self.assertEqual(rot.stage([name]), 1)
            self.assertEqual((self.tmp / ".env").read_text(), before)
            self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    # 1. telegram by name only; empty input is a skip
    def test_telegram_is_not_in_the_thirdparty_group(self) -> None:
        self.assertNotIn("TELEGRAM_BOT_TOKEN", r.select([], "thirdparty"))
        self.assertNotIn("TELEGRAM_BOT_TOKEN", r.select([], "all"))
        self.assertEqual(r.select(["TELEGRAM_BOT_TOKEN"], None), ["TELEGRAM_BOT_TOKEN"])

    def test_empty_prompt_is_a_skip_not_an_error(self) -> None:
        rot = self.make(prompts=["", "  "], files=[r.TELEGRAM_CONFIRM_PHRASE])
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY", "TELEGRAM_BOT_TOKEN"]), 1)  # blank after a forward-only confirm is an error
        self.assertIn("a new value is required", "\n".join(self.out))
        self.assertIn("skipped STRIPE_SECRET_KEY", "\n".join(self.out))
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "idle")
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_empty_prompt_skips_a_whole_bundle(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        rot = self.make(prompts=["akid_new", ""])
        self.assertEqual(rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]), 0)
        self.assertEqual((self.env("AWS_ACCESS_KEY_ID"), self.env("AWS_SECRET_ACCESS_KEY")), ("akid_old", "aws_old"))

    # 2. rollback of bundles
    def test_bundle_rollback_by_member_names_and_by_bundle_name(self) -> None:
        for names in (["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"], ["aws"]):
            (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
            for f in self.tmp.glob(".env.bak.*"):
                f.unlink()
            (self.tmp / "rotation" / "state.json").unlink(missing_ok=True)
            rot = self.make(prompts=["akid_new", "aws_new"])
            rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
            self.assertEqual(r.main(["--dir", str(self.tmp), "rollback", *names], rotator=rot), 0)
            self.assertEqual((self.env("AWS_ACCESS_KEY_ID"), self.env("AWS_SECRET_ACCESS_KEY")),
                             ("akid_old", "aws_old"))
            self.assertEqual(rot.step_of("AWS_ACCESS_KEY_ID"), "idle")
            self.assertEqual(rot.step_of("AWS_SECRET_ACCESS_KEY"), "idle")
            self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_rollback_of_half_a_bundle_is_refused(self) -> None:
        self.assertEqual(r.main(["--dir", str(self.tmp), "rollback", "AWS_ACCESS_KEY_ID"], rotator=self.make()), 1)

    # 3. a missing retired PEM only fails its own secret
    def test_missing_retired_pem_does_not_abort_other_secrets(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["OIDC_SIGNING_KEY_PATH", "STRIPE_SECRET_KEY"])
        (self.tmp / "certs" / "oidc.pem").unlink()
        self.advance(days=31)
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH", "STRIPE_SECRET_KEY"], archive=False), 1)
        self.assertEqual(rot.step_of("OIDC_SIGNING_KEY_PATH"), "staged")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "finalized")

    # 8. the recreated DB services are verified
    def test_db_rotation_verifies_pgbouncer_and_exporter(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE])
        rot.stage(["DB_PASSWORD"])
        ps = [c.argv for c in self.runner.calls if c.argv[:4] == ["docker", "compose", "ps", "--format"]]
        self.assertTrue(any("pgbouncer" in a and "postgres-exporter" in a for a in ps))


class RollScriptTests(unittest.TestCase):
    def run_roll(self, *services: str):
        import subprocess
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stub = tmp / "docker"
        stub.write_text('#!/bin/sh\necho "$*" >> "$LOG"\ncase "$*" in\n'
                        '"compose --profile * config --services") printf "web\\ncelery_default\\ntelegram\\n" ;;\n'
                        '"compose config --services") printf "web\\ncelery_default\\n" ;;\nesac\n')
        stub.chmod(0o755)
        script = Path(__file__).resolve().parent.parent / "deploy-rollout.sh"
        env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", LOG=str(tmp / "log"))
        res = subprocess.run(["bash", str(script), "roll", *services], env=env, capture_output=True, text=True)
        log = (tmp / "log").read_text() if (tmp / "log").exists() else ""
        return res, log

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_inactive_profile_is_skipped_with_a_note(self) -> None:
        res, log = self.run_roll("web", "telegram")
        self.assertEqual(res.returncode, 0)
        self.assertIn("telegram", res.stdout)
        self.assertIn("rollout -t 120 web", log)
        self.assertNotIn("force-recreate telegram", log)

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_unknown_service_is_an_error_and_nothing_is_rolled(self) -> None:
        res, log = self.run_roll("web", "celery_defualt")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("celery_defualt", res.stdout + res.stderr)
        self.assertNotIn("rollout", log)

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_service_names_are_matched_literally_not_as_patterns(self) -> None:
        res, log = self.run_roll("web", "celery_default.*")
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("rollout", log)  # web was not rolled before the bad name was rejected

    def test_deploy_recreates_beat_and_telegram_without_their_dependencies(self) -> None:
        text = (Path(__file__).resolve().parent.parent / "deploy-rollout.sh").read_text()
        # replace_service recreates each service outside ROLLING_SERVICES. tests/test-rollout-changes.sh runs it.
        self.assertIn("ROLLING_SERVICES=(web celery_default celery_webhooks frontend)\n", text)
        self.assertIn('docker compose up -d --no-deps --force-recreate "$1"\n', text)
        self.assertNotIn("docker compose up -d --force-recreate", text)


class DeployScriptTextTests(unittest.TestCase):
    text = (Path(__file__).resolve().parent.parent / "deploy-rollout.sh").read_text()

    def test_roll_check_covers_stopped_containers_and_only_the_migration_images(self) -> None:
        self.assertIn('docker compose ps -a -q "$svc"', self.text)
        self.assertIn('cids=$(docker compose ps -a -q "$svc")', self.text)  # the stale-image loop lists all containers
        self.assertIn('want_ref=$(expected_ref "$ref")', self.text)  # backend/frontend repos only, by repository
        self.assertIn('[ -n "$want_ref" ] || continue', self.text)
        self.assertIn('if [ "$ref" != "$want_ref" ]; then', self.text)  # another tag than .env selects: refuse

    def test_roll_refusal_names_deploy_and_a_vanished_container_is_reported(self) -> None:
        self.assertIn("run '$0 deploy'", self.text)
        self.assertIn("container changed during the check; re-run roll", self.text)

    def test_deploy_rolls_a_component_that_is_behind_its_local_tag(self) -> None:
        self.assertIn("BACKEND_SERVICES=(web celery_default celery_webhooks beat telegram)\n", self.text)
        self.assertIn('component_behind "$IMAGE_BACKEND" "${BACKEND_SERVICES[@]}" && backend_changed=1', self.text)
        self.assertIn('component_behind "$IMAGE_FRONTEND" frontend && frontend_changed=1', self.text)
        self.assertLess(self.text.index("component_behind \"$IMAGE_BACKEND\""), self.text.index("nothing to deploy"))


class ReviewRound4Tests(Base):
    # 1. Telegram is forward-only
    def stage_telegram(self, **kw) -> r.Rotator:
        return self.make(prompts=["tg-NEW"], files=[r.TELEGRAM_CONFIRM_PHRASE], **kw)

    def test_telegram_needs_the_typed_confirmation(self) -> None:
        rot = self.make(prompts=["tg-NEW"], files=["yes"])
        self.assertEqual(rot.stage(["TELEGRAM_BOT_TOKEN"]), 1)
        self.assertEqual(self.env("TELEGRAM_BOT_TOKEN"), "tg-old")
        self.assertFalse([c for c in self.runner.calls if "deploy-rollout.sh" in " ".join(c.argv)])

    def test_failed_verify_keeps_the_new_token_and_prints_recovery(self) -> None:
        rot = self.stage_telegram(fail=lambda line: line.endswith("manage.py check") or "exec -T telegram" in line,
                                  )
        # the telegram service is verified through compose ps; force an unhealthy answer
        real = self.runner.run
        self.runner.run = lambda argv, **kw: (SimpleNamespace(returncode=0, stdout="[]", stderr="")
                                              if argv[:4] == ["docker", "compose", "ps", "--format"]
                                              else real(argv, **kw))
        self.assertEqual(rot.stage(["TELEGRAM_BOT_TOKEN"]), 1)
        self.assertEqual(self.env("TELEGRAM_BOT_TOKEN"), "tg-NEW")  # the old token is revoked: never restored
        text = "\n".join(self.out)
        self.assertIn("deploy-rollout.sh roll telegram", text)
        self.assertIn("NOT rolled back", text)
        self.assertEqual(rot.step_of("TELEGRAM_BOT_TOKEN"), "staged")
        self.assertNotIn("tg-NEW", text)

    def test_telegram_rollback_is_refused(self) -> None:
        rot = self.stage_telegram()
        self.assertEqual(rot.stage(["TELEGRAM_BOT_TOKEN"]), 0)
        with self.assertRaises(r.RotationError) as cm:
            rot.rollback("TELEGRAM_BOT_TOKEN")
        self.assertIn("BotFather", str(cm.exception))
        self.assertEqual(self.env("TELEGRAM_BOT_TOKEN"), "tg-NEW")

    def test_telegram_is_refused_in_batch(self) -> None:
        with self.assertRaises(r.RotationError):
            self.stage_telegram().stage(["TELEGRAM_BOT_TOKEN"], batch=True)

    # 2. bundles and unset members
    def test_bundle_with_a_required_member_unset_changes_nothing(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=\n")
        rot = self.make(prompts=["akid_new", "aws_new"])
        self.assertEqual(rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]), 0)
        self.assertEqual(self.env("AWS_ACCESS_KEY_ID"), "akid_old")
        self.assertIn("skipped bundle aws: AWS_SECRET_ACCESS_KEY is unset, nothing was changed", "\n".join(self.out))
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_apple_wallet_password_is_optional(self) -> None:
        (self.tmp / ".env").write_text(ENV + "APPLE_WALLET_CERT_PATH=/app/certs/c0.pem\n"
                                       "APPLE_WALLET_KEY_PATH=/app/certs/k0.pem\nAPPLE_WALLET_KEY_PASSWORD=\n")
        for n in ("c1.pem", "k1.pem"):
            (self.tmp / "certs" / n).write_text("x")
            os.chmod(self.tmp / "certs" / n, 0o644)
        rot = self.make(prompts=[""], files=["/app/certs/c1.pem", "/app/certs/k1.pem"])  # "" = no password
        names = ["APPLE_WALLET_CERT_PATH", "APPLE_WALLET_KEY_PATH", "APPLE_WALLET_KEY_PASSWORD"]
        self.assertEqual(rot.stage(names), 0)
        self.assertEqual(self.env("APPLE_WALLET_CERT_PATH"), "/app/certs/c1.pem")
        self.assertEqual(self.env("APPLE_WALLET_KEY_PATH"), "/app/certs/k1.pem")
        self.assertEqual(self.env("APPLE_WALLET_KEY_PASSWORD"), "")

    def apple_stage(self, old_password: str, prompts: list[str]) -> r.Rotator:
        (self.tmp / ".env").write_text(ENV + "APPLE_WALLET_CERT_PATH=/app/certs/c0.pem\n"
                                       f"APPLE_WALLET_KEY_PATH=/app/certs/k0.pem\nAPPLE_WALLET_KEY_PASSWORD={old_password}\n")
        for n in ("c1.pem", "k1.pem"):
            (self.tmp / "certs" / n).write_text("x")
            os.chmod(self.tmp / "certs" / n, 0o644)
        rot = self.make(prompts=prompts, files=["/app/certs/c1.pem", "/app/certs/k1.pem"])
        names = ["APPLE_WALLET_CERT_PATH", "APPLE_WALLET_KEY_PATH", "APPLE_WALLET_KEY_PASSWORD"]
        self.assertEqual(rot.stage(names), 0)
        return rot

    def test_apple_wallet_password_is_asked_when_the_old_one_is_empty(self) -> None:
        self.apple_stage("", ["new-key-pass"])
        self.assertEqual(self.env("APPLE_WALLET_KEY_PATH"), "/app/certs/k1.pem")
        self.assertEqual(self.env("APPLE_WALLET_KEY_PASSWORD"), "new-key-pass")

    def test_apple_wallet_empty_password_clears_an_old_one_and_does_not_skip_the_bundle(self) -> None:
        rot = self.apple_stage("old-pass", [""])
        self.assertEqual(self.env("APPLE_WALLET_KEY_PATH"), "/app/certs/k1.pem")
        self.assertEqual(self.env("APPLE_WALLET_KEY_PASSWORD"), "")
        rot.rollback_unit(list(mf.BUNDLES["apple_wallet"]))  # the bundle still rolls back as a whole
        self.assertEqual(self.env("APPLE_WALLET_KEY_PASSWORD"), "old-pass")

    # 3. finalize of an idle name
    def test_finalize_of_idle_names_is_a_noted_noop_in_a_multi_name_call(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH", "STRIPE_SECRET_KEY"], archive=False), 0)
        self.assertIn("[OIDC_SIGNING_KEY_PATH] not staged", "\n".join(self.out))
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "finalized")

    def test_finalize_of_a_single_idle_name_is_still_an_error(self) -> None:
        self.assertEqual(self.make().finalize(["OIDC_SIGNING_KEY_PATH"], archive=False), 1)


class NoValueLeakTests(Base):
    def test_values_never_reach_argv_logs_stdout_or_state(self) -> None:
        (self.tmp / ".env").write_text(ENV + "ROTATION_AGE_RECIPIENT=age1abc\n")
        os.chmod(self.tmp / "certs" / "oidc.pem", 0o644)
        rot = self.make(prompts=["sk_NEW_stripe", "whsec_NEW", "tg-NEW"], maintenance=True,
                        files=[r.TELEGRAM_CONFIRM_PHRASE, r.DB_CONFIRM_PHRASE])
        logged: list[str] = []
        real = self.runner.run
        self.runner.run = lambda argv, **kw: (logged.append(" ".join(argv)), real(argv, **kw))[1]
        names = ["SECRET_KEY", "SALT_KEY", "OIDC_SIGNING_KEY_PATH", "GRAFANA_ADMIN_PASSWORD", "STRIPE_SECRET_KEY",
                 "STRIPE_WEBHOOK_SECRETS", "TELEGRAM_BOT_TOKEN"]
        self.assertEqual(rot.stage(names), 0)
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 0)
        names.append("DB_PASSWORD")
        rot.migrate()
        self.advance(days=31)
        with mock.patch.object(r.shutil, "which", return_value="/usr/bin/age"):
            self.assertEqual(rot.finalize(names, archive=True), 0)

        env_now = (self.tmp / ".env").read_text()
        values = ["oldsecretkey", "oldsalt+/=", "olddbpass", "sk_old", "whsec_old", "tg-old", "oldgraf",
                  "sk_NEW_stripe", "whsec_NEW", "tg-NEW"]
        values += [self.env(n) for n in ("SECRET_KEY", "SALT_KEY", "DB_PASSWORD", "GRAFANA_ADMIN_PASSWORD")]
        argv_blob = "\n".join(self.runner.argv_lines())
        state_blob = (self.tmp / "rotation" / "state.json").read_text()
        for v in values:
            self.assertTrue(v)
            self.assertNotIn(v, argv_blob, f"value leaked into argv: {v[:4]}...")
            self.assertNotIn(v, "\n".join(logged))
            self.assertNotIn(v, "\n".join(self.out), f"value leaked into stdout: {v[:4]}...")
            self.assertNotIn(v, state_blob, f"value leaked into state: {v[:4]}...")
        # the secrets did travel, but only via stdin
        self.assertFalse(any(c.input and self.env("DB_PASSWORD") in c.input for c in self.runner.calls))
        self.assertTrue(any(c.input and "SECRET_KEY=oldsecretkey" in c.input for c in self.runner.calls))
        self.assertNotIn("olddbpass", env_now)


class ReviewRound5Tests(Base):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / ".env").write_text(ENV + "ROTATION_AGE_RECIPIENT=age1abc\n")
        which = mock.patch.object(r.shutil, "which", return_value="/usr/bin/age")
        which.start()
        self.addCleanup(which.stop)

    def test_rollback_aborts_untouched_when_the_live_credential_cannot_be_restored(self) -> None:
        failing = [False]
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE],
                        fail=lambda line: failing[0] and "psql" in line)
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 0)
        staged_env = (self.tmp / ".env").read_text()
        baks, n_calls = sorted(self.tmp.glob(".env.bak.*")), len(self.runner.calls)
        failing[0] = True
        with self.assertRaises(r.RotationError) as cm:
            rot.rollback("DB_PASSWORD")
        self.assertIn("still the NEW one", str(cm.exception))
        self.assertEqual((self.tmp / ".env").read_text(), staged_env)  # .env keeps the live value
        self.assertEqual(rot.step_of("DB_PASSWORD"), "staged")  # retryable
        self.assertEqual(sorted(self.tmp.glob(".env.bak.*")), baks)
        self.assertFalse([c for c in self.runner.calls[n_calls:] if "deploy-rollout.sh" in " ".join(c.argv)])
        failing[0] = False
        rot.rollback("DB_PASSWORD")  # the retry succeeds
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        self.assertEqual(rot.step_of("DB_PASSWORD"), "idle")

    def test_batch_rollback_failure_of_one_secret_does_not_strand_the_others(self) -> None:
        seen = {"roll": 0, "reset": 0}

        def fail(line: str) -> bool:
            if "deploy-rollout.sh" in line:
                seen["roll"] += 1
                return seen["roll"] == 1  # the batch roll fails, the rollback rolls succeed
            if "reset-admin-password" in line:
                seen["reset"] += 1
                return seen["reset"] > 1  # staging works, restoring the old password does not
            return False

        rot = self.make(prompts=["sk_new"], fail=fail)
        failures = rot.stage(["GRAFANA_ADMIN_PASSWORD", "STRIPE_SECRET_KEY"], batch=True)
        self.assertEqual(failures, 2)  # the failed batch + the secret whose rollback failed
        self.assertEqual(rot.step_of("GRAFANA_ADMIN_PASSWORD"), "staged")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "idle")
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        self.assertTrue(any("[GRAFANA_ADMIN_PASSWORD] ERROR" in o for o in self.out))
        seen["reset"] = -99  # the service is back
        self.assertEqual(r.main(["--dir", str(self.tmp), "rollback", "GRAFANA_ADMIN_PASSWORD"], rotator=rot), 0)
        self.assertEqual(rot.step_of("GRAFANA_ADMIN_PASSWORD"), "idle")

    def test_rollback_keeps_state_and_backup_when_the_recovery_roll_fails(self) -> None:
        failing = [False]
        rot = self.make(prompts=["sk_new"], fail=lambda line: failing[0] and "deploy-rollout.sh" in line)
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY"]), 0)
        baks = sorted(self.tmp.glob(".env.bak.*"))
        self.assertTrue(baks)
        failing[0] = True
        with self.assertRaises(r.RotationError) as cm:
            rot.rollback("STRIPE_SECRET_KEY")
        self.assertIn("may still run the NEW one", str(cm.exception))
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")  # .env already holds the old value
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "staged")
        self.assertEqual(sorted(self.tmp.glob(".env.bak.*")), baks)
        failing[0] = False
        rot.rollback("STRIPE_SECRET_KEY")  # the retry is idempotent
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "idle")
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_bundle_member_that_cannot_roll_back_does_not_strand_the_other(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        failing = [False]
        rot = self.make(prompts=["akid_new", "aws_new"], fail=lambda line: failing[0] and "deploy-rollout.sh" in line)
        rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
        failing[0] = True
        self.assertEqual(r.main(["--dir", str(self.tmp), "rollback", "aws"], rotator=rot), 1)
        self.assertEqual(rot.step_of("AWS_ACCESS_KEY_ID"), "staged")
        self.assertEqual(rot.step_of("AWS_SECRET_ACCESS_KEY"), "staged")
        failing[0] = False
        self.assertEqual(r.main(["--dir", str(self.tmp), "rollback", "aws"], rotator=rot), 0)
        self.assertEqual((self.env("AWS_ACCESS_KEY_ID"), self.env("AWS_SECRET_ACCESS_KEY")), ("akid_old", "aws_old"))
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def _half_rolled_back_aws(self, **kw):
        """A rollback killed between the per-member state updates: the secret member is idle, the ID still staged."""
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        rot = self.make(prompts=["akid_new", "aws_new"], **kw)
        rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
        rot.update_state("AWS_SECRET_ACCESS_KEY", step="idle")
        (self.tmp / ".env").write_text(r.set_env((self.tmp / ".env").read_text(), "AWS_SECRET_ACCESS_KEY", "aws_old"))
        return rot

    def test_retrying_a_bundle_skips_members_already_rolled_back(self) -> None:
        rot = self._half_rolled_back_aws()
        cli = ["--dir", str(self.tmp), "rollback", "aws"]
        self.assertEqual(r.main(cli, rotator=rot), 0)
        self.assertTrue(any("[AWS_SECRET_ACCESS_KEY] already rolled back, skipping" in o for o in self.out))
        self.assertEqual(rot.step_of("AWS_ACCESS_KEY_ID"), "idle")
        self.assertEqual(rot.step_of("AWS_SECRET_ACCESS_KEY"), "idle")
        self.assertEqual(self.env("AWS_ACCESS_KEY_ID"), "akid_old")

    def test_rollback_of_an_all_idle_bundle_is_still_refused(self) -> None:
        rot = self._half_rolled_back_aws()
        r.main(["--dir", str(self.tmp), "rollback", "aws"], rotator=rot)
        self.assertEqual(r.main(["--dir", str(self.tmp), "rollback", "aws"], rotator=rot), 1)

    def test_retry_hint_names_the_bundle_not_the_member(self) -> None:
        self.assertEqual(r.retry_name("AWS_SECRET_ACCESS_KEY"), "aws")
        self.assertEqual(r.retry_name("STRIPE_SECRET_KEY"), "STRIPE_SECRET_KEY")
        failing = [False]
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        rot = self.make(prompts=["akid_new", "aws_new"], fail=lambda l: failing[0] and "deploy-rollout.sh" in l)
        rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
        failing[0] = True
        with self.assertRaises(r.RotationError) as cm:
            rot.rollback_unit(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
        self.assertIn("`rollback aws`", str(cm.exception))

    def test_bundle_rollback_never_rolls_a_mismatched_pair(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        pairs: list[tuple[str | None, str | None]] = []

        def on_roll(_line: str) -> None:
            text = (self.tmp / ".env").read_text()
            pairs.append((r.get_env(text, "AWS_ACCESS_KEY_ID"), r.get_env(text, "AWS_SECRET_ACCESS_KEY")))

        rot = self.make(prompts=["akid_new", "aws_new"], on_roll=on_roll,
                        fail=first_check_fails())
        self.assertEqual(rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]), 1)
        self.assertEqual(pairs, [("akid_new", "aws_new"), ("akid_old", "aws_old")])  # one roll per direction
        self.assertEqual(rot.step_of("AWS_ACCESS_KEY_ID"), "idle")
        self.assertEqual(rot.step_of("AWS_SECRET_ACCESS_KEY"), "idle")

    def test_failed_env_write_in_finalize_leaves_no_plaintext_backup(self) -> None:
        rot = self.make()
        rot.stage(["SALT_KEY"])
        rot.migrate()
        baks = sorted(self.tmp.glob(".env.bak.*"))
        real = r.write_atomic

        def write(path, text):  # the journal save goes through; only the .env write fails
            if path == rot.env_path:
                raise OSError("disk full")
            real(path, text)

        with mock.patch.object(r, "write_atomic", write):
            with self.assertRaises(OSError):
                rot._finalize_one("SALT_KEY", False, "age1abc")
        self.assertEqual(sorted(self.tmp.glob(".env.bak.*")), baks)
        self.assertEqual(rot.step_of("SALT_KEY"), "migrated")
        self.assertIsNone(rot.load_state()["secrets"]["SALT_KEY"].get("finalizing"))  # the journal was cleared

    def test_two_archives_in_the_same_second_get_distinct_private_files(self) -> None:
        rot = self.make()
        paths = [rot.archive("age1abc", "SALT_KEY", [f"SALT_KEY=v{i}"]) for i in range(3)]
        self.assertEqual(len(set(paths)), 3)
        for p in paths:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_interrupted_archive_leaves_no_file(self) -> None:
        rot = self.make()

        def boom(*_a, **_k):
            raise KeyboardInterrupt

        self.runner.run = boom
        with self.assertRaises(KeyboardInterrupt):
            rot.archive("age1abc", "SALT_KEY", ["SALT_KEY=v"])
        self.assertEqual(list((self.tmp / "rotation" / "archive").glob("*")), [])

    def test_runner_writes_a_fresh_file_not_an_appended_stream(self) -> None:
        out = self.tmp / "o.bin"
        out.write_bytes(b"OLD")
        r.Runner(self.tmp, log=lambda _l: None).run(
            [sys.executable, "-c", "print('new', end='')"], stdout_path=out)
        self.assertEqual(out.read_bytes(), b"new")


class PendingJournalTests(Base):
    """Write-ahead journal: a hard kill between the .env write and the "staged" record leaves "pending"."""

    def interrupt(self, rot: r.Rotator, *names: str) -> None:
        """The on-disk state a SIGKILL leaves: everything done, the journal entries still "pending"."""
        state = rot.load_state()
        for n in names:
            state["secrets"][n]["step"] = "pending"
        rot.save_state(state)

    def test_state_is_pending_when_env_is_written_and_staged_afterwards(self) -> None:
        rot = self.make(prompts=["sk_new"])
        seen: list[str] = []
        real = r.write_atomic

        def spy(path, text):
            if path == rot.env_path:
                seen.append(rot.step_of("STRIPE_SECRET_KEY"))
            real(path, text)

        with mock.patch.object(r, "write_atomic", spy):
            rot.stage(["STRIPE_SECRET_KEY"])
        self.assertEqual(seen, ["pending"])
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "staged")

    def test_pending_is_recorded_before_the_live_credential_changes(self) -> None:
        steps: list[str] = []
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE],
                        fail_call=lambda c: bool(steps.append(rot.step_of("DB_PASSWORD")) if "psql" in c.argv else 0))
        rot.stage(["DB_PASSWORD"])
        self.assertEqual(steps, ["pending"])

    def test_interrupted_third_party_stage_is_rolled_back(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        self.interrupt(rot, "STRIPE_SECRET_KEY")
        rot = self.make()
        for call in (lambda: rot.stage(["TELEGRAM_BOT_TOKEN"]), lambda: rot.stage(["STRIPE_SECRET_KEY"]),
                     rot.migrate, lambda: rot.finalize(["STRIPE_SECRET_KEY"], archive=False)):
            with self.assertRaisesRegex(r.RotationError, "interrupted while changing STRIPE_SECRET_KEY: "
                                                          "run `rollback STRIPE_SECRET_KEY` first"):
                call()
        self.assertIn("pending (interrupted: run rollback)", "\n".join(self.out_after(rot.status)))
        rot.rollback("STRIPE_SECRET_KEY")
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "idle")
        self.assertFalse(list(self.tmp.glob(".env.bak.*")))

    def out_after(self, fn) -> list[str]:
        self.out.clear()
        fn()
        return list(self.out)

    def test_interrupted_phase2_promotion_restores_the_old_primary(self) -> None:
        rot = self.make()
        rot.stage(["SALT_KEY"])
        new = r.get_env((self.tmp / ".env").read_text(), "SALT_KEY")
        self.interrupt(rot, "SALT_KEY")
        with self.assertRaisesRegex(r.RotationError, "rollback SALT_KEY"):
            rot.stage(["STRIPE_SECRET_KEY"])
        b1 = rot.load_state()["secrets"]["SALT_KEY"]["b1"]
        rot.rollback("SALT_KEY")
        self.assertEqual(self.env("SALT_KEY"), "oldsalt+/=")
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), new)  # the promoted key is kept, never lost
        entry = rot.load_state()["secrets"]["SALT_KEY"]
        self.assertEqual((entry["step"], entry["phase"], entry["backup"]), ("staged", 1, b1))
        self.assertTrue((self.tmp / b1).exists())

    def test_interrupted_db_password_rotation_resets_the_role(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE])
        rot.stage(["DB_PASSWORD"])
        self.interrupt(rot, "DB_PASSWORD")
        rot = self.make()
        with self.assertRaisesRegex(r.RotationError, "rollback DB_PASSWORD"):
            rot.migrate()
        rot.rollback("DB_PASSWORD")
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        alter = [c for c in self.runner.calls if "psql" in c.argv]
        self.assertEqual(len(alter), 1)  # ALTER ROLE back to the old password
        self.assertIn("ALTER ROLE \"revel\" PASSWORD 'SCRAM-SHA-256$", alter[0].input)
        self.assertEqual(rot.step_of("DB_PASSWORD"), "idle")

    def test_kill_before_the_env_write_is_a_harmless_rollback(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        backup = rot.load_state()["secrets"]["STRIPE_SECRET_KEY"]["backup"]
        (self.tmp / ".env").write_text((self.tmp / backup).read_text())  # the write never happened
        self.interrupt(rot, "STRIPE_SECRET_KEY")
        rot = self.make()
        rot.rollback("STRIPE_SECRET_KEY")
        self.assertEqual((self.tmp / ".env").read_text(), ENV)
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "idle")

    def test_bundle_members_share_a_backup_that_survives_the_first_rollback(self) -> None:
        bundle = next(iter(mf.BUNDLES))
        members = list(mf.BUNDLES[bundle])
        rot = self.make()
        state = rot.load_state()
        (self.tmp / "bk").write_text(ENV)
        for n in members:
            state["secrets"][n] = {"step": "pending", "backup": "bk", "backups": ["bk"], "vars": [], "roll": False}
        rot.save_state(state)
        rot.rollback(members[0])
        self.assertTrue((self.tmp / "bk").exists())  # the pending siblings still reference it

    def test_in_process_failure_in_before_leaves_no_pending_entry(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE], fail=lambda line: "psql" in line)
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 1)
        self.assertNotIn("DB_PASSWORD", rot.load_state()["secrets"])
        self.assertEqual((self.tmp / ".env").read_text(), ENV)
        self.assertFalse(list(self.tmp.glob(".env.bak.*")))

    def test_in_process_failure_restores_the_previous_entry(self) -> None:
        rot = self.make(on_roll=lambda _l: None)
        rot.stage(["SALT_KEY"])
        state = rot.load_state()
        state["secrets"]["SALT_KEY"].update(step="staged", phase=1)
        rot.save_state(state)
        before = rot.load_state()["secrets"]["SALT_KEY"]
        rot = self.make(fail=lambda line: "manage.py help" in line)
        # resumed promotion whose .env write blows up: the phase-1 entry must come back untouched
        with mock.patch.object(r, "set_env", side_effect=OSError("boom")), self.assertRaises(OSError):
            rot._commit([(mf.MANIFEST["SALT_KEY"], r.Staged({"SALT_KEY": "x"}, ["SALT_KEY"], [], {"phase": 2}))],
                        True, resume=True)
        self.assertEqual(rot.load_state()["secrets"]["SALT_KEY"], before)


class ManifestTests(unittest.TestCase):
    def test_every_entry_is_well_formed(self) -> None:
        kinds = {mf.GENERATED_WITH_FALLBACK, mf.GENERATED_FILE_WITH_INACTIVE, mf.LIST_APPEND, mf.THIRD_PARTY,
                 mf.THIRD_PARTY_FILE, mf.DB_PASSWORD, mf.GRAFANA_ADMIN}
        for name, s in mf.MANIFEST.items():
            self.assertEqual(name, s.name)
            self.assertIn(s.kind, kinds)
            if s.kind in (mf.GENERATED_WITH_FALLBACK, mf.GENERATED_FILE_WITH_INACTIVE):
                self.assertTrue(s.fallback_var, name)
            if s.kind in (mf.THIRD_PARTY, mf.THIRD_PARTY_FILE, mf.LIST_APPEND):
                self.assertTrue(s.instructions, name)

    def test_groups_exclude_db_password(self) -> None:
        self.assertNotIn("DB_PASSWORD", r.select([], "all"))
        self.assertIn("SECRET_KEY", r.select([], "self"))
        self.assertIn("STRIPE_SECRET_KEY", r.select([], "thirdparty"))
        with self.assertRaises(r.RotationError):
            r.select(["NOPE"], None)


class LiveCredentialInterruptTests(Base):
    """An exception caught in-process after the live credential may have changed must keep the journal."""

    def assert_kept_pending(self, rot: r.Rotator) -> None:
        self.assertEqual(rot.step_of("DB_PASSWORD"), "pending")
        self.assertNotEqual(self.env("DB_PASSWORD"), "olddbpass")  # .env keeps the (possibly live) new value
        backup = rot.load_state()["secrets"]["DB_PASSWORD"]["backup"]
        self.assertTrue((self.tmp / backup).exists())
        rot = self.make()
        rot.rollback("DB_PASSWORD")
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        self.assertEqual(rot.step_of("DB_PASSWORD"), "idle")

    def test_ctrl_c_during_alter_role_keeps_the_entry_pending(self) -> None:
        def interrupt_psql(call):
            if "psql" in call.argv:
                raise KeyboardInterrupt
            return False

        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE], fail_call=interrupt_psql)
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["DB_PASSWORD"])
        self.assert_kept_pending(rot)

    def test_failed_state_write_after_alter_role_keeps_the_entry_pending(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE])
        real, calls = rot.save_state, []

        def save(state):
            calls.append(1)
            if len(calls) == 2:  # the "staged" save, after ALTER ROLE succeeded
                raise OSError("disk full")
            real(state)

        with mock.patch.object(rot, "save_state", save), self.assertRaises(OSError):
            rot.stage(["DB_PASSWORD"])
        self.assert_kept_pending(rot)

    def test_clean_alter_role_failure_still_reverts(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE], fail_call=lambda c: "psql" in c.argv)
        rot.stage(["DB_PASSWORD"])
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        self.assertNotIn("DB_PASSWORD", rot.load_state()["secrets"])


class ForwardOnlyPendingTests(Base):
    """A hard-killed `stage` of a forward-only secret must not deadlock the global pending guard."""

    def killed_telegram_stage(self) -> r.Rotator:
        rot = self.make(prompts=["tg-NEW"], files=[r.TELEGRAM_CONFIRM_PHRASE])
        self.assertEqual(rot.stage(["TELEGRAM_BOT_TOKEN"]), 0)
        state = rot.load_state()
        state["secrets"]["TELEGRAM_BOT_TOKEN"]["step"] = "pending"
        state["secrets"]["TELEGRAM_BOT_TOKEN"]["unrolled"] = True  # models an entry written by the old code
        rot.save_state(state)
        return rot

    def test_pending_with_new_value_written_resolves_to_staged(self) -> None:
        self.killed_telegram_stage()
        rot = self.make()
        with self.assertRaisesRegex(r.RotationError, "interrupted while changing TELEGRAM_BOT_TOKEN"):
            rot.stage(["STRIPE_SECRET_KEY"])
        rot.rollback("TELEGRAM_BOT_TOKEN")
        self.assertEqual(rot.step_of("TELEGRAM_BOT_TOKEN"), "staged")
        self.assertEqual(self.env("TELEGRAM_BOT_TOKEN"), "tg-NEW")  # never restored
        backup = rot.load_state()["secrets"]["TELEGRAM_BOT_TOKEN"]["backup"]
        self.assertTrue((self.tmp / backup).exists())
        text = "\n".join(self.out)
        self.assertIn("deploy-rollout.sh roll telegram", text)
        self.assertIn("rotate.py verify", text)
        self.assertNotIn("tg-NEW", text)
        rot.refuse_if_interrupted()  # the guard no longer blocks
        self.assertFalse(rot.load_state()["secrets"]["TELEGRAM_BOT_TOKEN"].get("unrolled"))
        rot.finalize(["TELEGRAM_BOT_TOKEN"], force=True, archive=False)  # an old-code entry is not stuck forever

    def test_kill_during_roll_then_rollback_then_finalize_succeeds(self) -> None:
        rot = self.make(prompts=["tg-NEW"], files=[r.TELEGRAM_CONFIRM_PHRASE],
                        on_roll=lambda _l: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["TELEGRAM_BOT_TOKEN"])
        rot = self.make()
        if rot.step_of("TELEGRAM_BOT_TOKEN") == "pending":
            rot.rollback("TELEGRAM_BOT_TOKEN")  # resolves the journal as documented
        self.assertEqual(rot.step_of("TELEGRAM_BOT_TOKEN"), "staged")
        self.assertFalse(rot.load_state()["secrets"]["TELEGRAM_BOT_TOKEN"].get("unrolled"))
        rot.finalize(["TELEGRAM_BOT_TOKEN"], force=True, archive=False)
        self.assertEqual(rot.step_of("TELEGRAM_BOT_TOKEN"), "finalized")

    def test_pending_with_env_unchanged_resolves_to_idle(self) -> None:
        rot = self.killed_telegram_stage()
        backup = rot.load_state()["secrets"]["TELEGRAM_BOT_TOKEN"]["backup"]
        (self.tmp / ".env").write_text((self.tmp / backup).read_text())  # the write never happened
        rot.rollback("TELEGRAM_BOT_TOKEN")
        entry = rot.load_state()["secrets"]["TELEGRAM_BOT_TOKEN"]
        self.assertEqual((entry["step"], entry["backups"]), ("idle", []))
        self.assertFalse((self.tmp / backup).exists())
        self.assertEqual(self.env("TELEGRAM_BOT_TOKEN"), "tg-old")
        self.assertIn("stage TELEGRAM_BOT_TOKEN", "\n".join(self.out))
        rot.refuse_if_interrupted()

    def test_staged_forward_only_rollback_is_still_refused(self) -> None:
        rot = self.make(prompts=["tg-NEW"], files=[r.TELEGRAM_CONFIRM_PHRASE])
        rot.stage(["TELEGRAM_BOT_TOKEN"])
        with self.assertRaisesRegex(r.RotationError, "cannot be rolled back"):
            rot.rollback("TELEGRAM_BOT_TOKEN")


class RevertStateRestoreFailureTests(Base):
    def test_failed_state_restore_keeps_the_backup_and_rollback_finishes(self) -> None:
        rot = self.make(maintenance=True, files=[r.DB_CONFIRM_PHRASE], fail=lambda line: "psql" in line)
        real, calls = rot.save_state, []

        def save(state):
            calls.append(1)
            if len(calls) == 2:  # the restore after the clean psql failure
                raise OSError("disk full")
            real(state)

        with mock.patch.object(rot, "save_state", save), self.assertRaises(OSError):
            rot.stage(["DB_PASSWORD"])
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        self.assertEqual(rot.step_of("DB_PASSWORD"), "pending")
        backup = rot.load_state()["secrets"]["DB_PASSWORD"]["backup"]
        self.assertTrue((self.tmp / backup).exists())
        self.assertIn("stays pending", "\n".join(self.out))
        rot = self.make()
        rot.rollback("DB_PASSWORD")
        self.assertEqual(rot.step_of("DB_PASSWORD"), "idle")
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")



class FinalizeRecoveryTests(Base):
    """A finalize that fails, or is killed, half way must leave a state that a re-run or the operator can finish."""

    def setUp(self) -> None:
        super().setUp()
        (self.tmp / ".env").write_text(ENV + "ROTATION_AGE_RECIPIENT=age1abc\n")
        which = mock.patch.object(r.shutil, "which", return_value="/usr/bin/age")
        which.start()
        self.addCleanup(which.stop)
        self.failing = False
        self.fin_backups: list[Path] = []
        real = r.backup_file

        def spy(path, now):
            dest = real(path, now)
            self.fin_backups.append(dest)
            return dest

        patcher = mock.patch.object(r, "backup_file", spy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def staged_salt(self, **kw) -> r.Rotator:
        rot = self.make(**kw)
        rot.stage(["SALT_KEY"])
        rot.migrate()
        self.fin_backups.clear()  # from here on, only the backups that finalize makes
        return rot

    def killed_before_the_state_update(self, rot: r.Rotator, name: str, archive: bool = True) -> None:
        """The on-disk result of a SIGKILL after the .env edit, the roll and the cleanup, before `finalized`."""
        real = rot.update_state

        def update(n, **fields):
            if fields.get("step") == "finalized":
                raise KeyboardInterrupt
            return real(n, **fields)

        with mock.patch.object(rot, "update_state", update), self.assertRaises(KeyboardInterrupt):
            rot.finalize([name], archive=archive)

    def archived_inputs(self) -> list[str]:
        return [c.input for c in self.runner.calls if c.argv[0] == "age" and (c.input or "").startswith("# retired")]

    def test_failed_verify_deletes_the_finalize_backup(self) -> None:
        rot = self.staged_salt(fail=lambda line: self.failing and line.endswith("manage.py check"))
        self.failing = True
        self.assertEqual(rot.finalize(["SALT_KEY"]), 1)
        self.assertIn("verification failed after dropping the old values", "\n".join(self.out))
        self.assertEqual(len(self.fin_backups), 1)
        self.assertFalse(self.fin_backups[0].exists())

    def test_failed_restore_roll_deletes_the_finalize_backup(self) -> None:
        rot = self.staged_salt(fail=lambda line: self.failing and "deploy-rollout.sh" in line)
        self.failing = True
        self.assertEqual(rot.finalize(["SALT_KEY"]), 1)
        self.assertEqual(len(self.fin_backups), 1)
        self.assertFalse(self.fin_backups[0].exists())

    def test_failed_env_restore_keeps_the_backup_and_names_it(self) -> None:
        rot = self.staged_salt(fail=lambda line: self.failing and line.endswith("manage.py check"))
        self.failing = True
        real, env_writes = r.write_atomic, []

        def write(path, text):
            if path == rot.env_path:
                env_writes.append(1)
                if len(env_writes) == 2:  # the restore after the failed verify
                    raise OSError("disk full")
            real(path, text)

        with mock.patch.object(r, "write_atomic", write):
            self.assertEqual(rot.finalize(["SALT_KEY"]), 1)
        backup = self.fin_backups[0]
        self.assertTrue(backup.exists())  # the only copy of the old values
        self.assertEqual(r.get_env(backup.read_text(), "SALT_KEY_FALLBACKS"), "oldsalt+/=")
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "")
        text = "\n".join(self.out)
        self.assertIn(f"the old values are kept in {backup.name} (recorded in state.json; do NOT delete it)", text)
        self.assertIn("run `finalize SALT_KEY` again: it resumes from that file", text)
        self.assertEqual(rot.step_of("SALT_KEY"), "migrated")
        self.out.clear()
        rot.status()  # the kept copy is referenced: no "delete it" warning, and the row says what to do
        text = "\n".join(self.out)
        self.assertNotIn(f"WARNING: {backup.name}", text)
        self.assertIn("migrated (phase 2) (finalize interrupted: run finalize)", text)
        self.failing = False
        self.assertEqual(rot.finalize(["SALT_KEY"]), 0)  # resumes from the kept copy
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "")
        self.assertIn("SALT_KEY=oldsalt+/=", self.archived_inputs()[-1])
        self.assertFalse(backup.exists())
        self.assertEqual(rot.step_of("SALT_KEY"), "finalized")

    def test_rerun_after_a_killed_list_finalize_completes(self) -> None:
        rot = self.make(prompts=["whsec_new1,whsec_new2"])
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.advance(hours=25)
        self.killed_before_the_state_update(rot, "STRIPE_WEBHOOK_SECRETS")
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_new1,whsec_new2")
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "staged")
        rot = self.make()
        with self.assertRaisesRegex(r.RotationError, "finalize of STRIPE_WEBHOOK_SECRETS was interrupted"):
            rot.rollback("STRIPE_WEBHOOK_SECRETS")  # it would restore the stage backup over a half-done finalize
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"]), 0)
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_new1,whsec_new2")
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "finalized")
        self.assertIn("resuming an interrupted finalize", "\n".join(self.out))
        self.assertIn("STRIPE_WEBHOOK_SECRETS=whsec_old", self.archived_inputs()[-1])
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_retry_with_archive_archives_what_a_killed_no_archive_run_dropped(self) -> None:
        rot = self.make(prompts=["whsec_new1"])
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.advance(hours=25)
        self.killed_before_the_state_update(rot, "STRIPE_WEBHOOK_SECRETS", archive=False)
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_new1")  # the old item is gone from .env
        rot = self.make()
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"]), 0)
        self.assertIn("STRIPE_WEBHOOK_SECRETS=whsec_old", self.archived_inputs()[-1])
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "finalized")

    def test_retry_refuses_a_list_replaced_by_hand_after_the_kill(self) -> None:
        rot = self.make(prompts=["whsec_new1,whsec_new2"])
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.advance(hours=25)
        self.killed_before_the_state_update(rot, "STRIPE_WEBHOOK_SECRETS")
        text = (self.tmp / ".env").read_text()
        (self.tmp / ".env").write_text(r.set_env(text, "STRIPE_WEBHOOK_SECRETS", "whsec_other,whsec_new2"))
        rot = self.make()
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"]), 1)
        self.assertIn("STRIPE_WEBHOOK_SECRETS was edited since the interrupted finalize", "\n".join(self.out))
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_other,whsec_new2")
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "staged")

    def test_list_with_the_new_items_removed_by_hand_is_still_refused(self) -> None:
        rot = self.make(prompts=["whsec_new1"])  # old_count == new_count == 1
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.advance(hours=25)
        text = (self.tmp / ".env").read_text()
        (self.tmp / ".env").write_text(r.set_env(text, "STRIPE_WEBHOOK_SECRETS", "whsec_old"))
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"]), 1)
        self.assertIn("was edited since staging; fix by hand", "\n".join(self.out))
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_old")
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "staged")

    def test_rerun_after_a_killed_list_finalize_seeded_from_the_legacy_secret(self) -> None:
        text = r.set_env((self.tmp / ".env").read_text(), "STRIPE_WEBHOOK_SECRETS", "")
        (self.tmp / ".env").write_text(r.set_env(text, "STRIPE_WEBHOOK_SECRET", "whsec_legacy"))
        rot = self.make(prompts=["whsec_new1"])
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_legacy,whsec_new1")
        self.advance(hours=25)
        self.killed_before_the_state_update(rot, "STRIPE_WEBHOOK_SECRETS")
        rot = self.make()
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"]), 0)
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_new1")
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "finalized")

    def test_legacy_seeded_list_with_the_new_item_removed_by_hand_is_still_refused(self) -> None:
        text = r.set_env((self.tmp / ".env").read_text(), "STRIPE_WEBHOOK_SECRETS", "")
        (self.tmp / ".env").write_text(r.set_env(text, "STRIPE_WEBHOOK_SECRET", "whsec_legacy"))
        rot = self.make(prompts=["whsec_new1"])  # old_count == new_count == 1
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.advance(hours=25)
        text = (self.tmp / ".env").read_text()
        (self.tmp / ".env").write_text(r.set_env(text, "STRIPE_WEBHOOK_SECRETS", "whsec_legacy"))
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"]), 1)
        self.assertIn("was edited since staging; fix by hand", "\n".join(self.out))
        self.assertEqual(rot.step_of("STRIPE_WEBHOOK_SECRETS"), "staged")

    def test_rerun_after_a_killed_oidc_finalize_completes(self) -> None:
        rot = self.make()
        rot.stage(["OIDC_SIGNING_KEY_PATH"])
        self.advance(days=31)
        self.killed_before_the_state_update(rot, "OIDC_SIGNING_KEY_PATH")
        self.assertFalse((self.tmp / "certs" / "oidc.pem").exists())  # archived, then deleted
        archives = sorted((self.tmp / "rotation" / "archive").glob("*.age"))
        rot = self.make()
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH"]), 0)
        self.assertIn("no retired value left to archive", "\n".join(self.out))
        self.assertEqual(sorted((self.tmp / "rotation" / "archive").glob("*.age")), archives)  # no empty archive
        self.assertEqual(rot.step_of("OIDC_SIGNING_KEY_PATH"), "finalized")
        self.assertEqual(self.env("OIDC_SIGNING_KEYS_INACTIVE_PATHS"), "")
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_failed_verify_on_an_oidc_resume_does_not_restore_the_deleted_pem(self) -> None:
        rot = self.make()
        rot.stage(["OIDC_SIGNING_KEY_PATH"])
        self.advance(days=31)
        self.killed_before_the_state_update(rot, "OIDC_SIGNING_KEY_PATH")  # PEM archived and deleted
        rot = self.make(fail=lambda line: line.endswith("manage.py check"))
        self.assertEqual(rot.finalize(["OIDC_SIGNING_KEY_PATH"]), 1)
        self.assertIn("already archived and deleted", "\n".join(self.out))
        self.assertEqual(self.env("OIDC_SIGNING_KEYS_INACTIVE_PATHS"), "")  # no path to a deleted file
        entry = rot.load_state()["secrets"]["OIDC_SIGNING_KEY_PATH"]
        self.assertTrue(entry["finalizing"])  # the journal stays: a retry resumes it
        self.assertTrue((self.tmp / entry["finalizing"]["backup"]).exists())
        self.assertEqual(self.make().finalize(["OIDC_SIGNING_KEY_PATH"]), 0)
        self.assertEqual(self.make().step_of("OIDC_SIGNING_KEY_PATH"), "finalized")

    def test_rerun_after_killed_fallback_and_one_shot_finalizes_completes(self) -> None:
        rot = self.staged_salt()
        self.killed_before_the_state_update(rot, "SALT_KEY")
        rot = self.make()
        self.assertEqual(rot.finalize(["SALT_KEY"]), 0)
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "")
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        self.killed_before_the_state_update(rot, "STRIPE_SECRET_KEY")
        rot = self.make()
        self.assertEqual(rot.finalize(["STRIPE_SECRET_KEY"]), 0)
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_new")
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    # ---- a failed directory sync after os.replace: the write happened
    def fsync_fails_once_after(self, target: Path, needle: str) -> None:
        real_write, real_sync, armed = r.write_atomic, r.fsync_dir, []

        def write(path, text):
            if path == target and needle in text and not armed:
                armed.append(1)
            real_write(path, text)

        def sync(path):
            if armed == [1]:
                armed.append(2)
                raise OSError(5, "Input/output error")
            real_sync(path)

        for name, fn in (("write_atomic", write), ("fsync_dir", sync)):
            patcher = mock.patch.object(r, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_write_atomic_raises_dirsyncerror_with_the_new_content_in_place(self) -> None:
        target = self.tmp / "f.txt"
        target.write_text("old")
        with mock.patch.object(r, "fsync_dir", side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(r.DirSyncError):
                r.write_atomic(target, "new")
        self.assertEqual(target.read_text(), "new")
        self.assertEqual(list(self.tmp.glob(".f.txt.tmp.*")), [])

    def _dir_sync_then_resume(self, rot: r.Rotator) -> None:
        with self.assertRaises(r.RotationError) as cm:
            rot._finalize_one("SALT_KEY", False, "age1abc")
        self.assertIn("Run `finalize SALT_KEY` again", str(cm.exception))
        backup = self.fin_backups[0]
        self.assertTrue(backup.exists())
        self.assertEqual(rot.load_state()["secrets"]["SALT_KEY"]["finalizing"]["backup"], backup.name)
        self.assertEqual(rot.finalize(["SALT_KEY"]), 0)  # the directory sync works again
        self.assertEqual(rot.step_of("SALT_KEY"), "finalized")
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), "")
        self.assertFalse(backup.exists())

    def test_dir_sync_failure_on_the_journal_save_keeps_the_backup(self) -> None:
        rot = self.staged_salt()
        self.fsync_fails_once_after(rot.state_path, '"finalizing": {')
        self._dir_sync_then_resume(rot)

    def test_dir_sync_failure_on_the_env_write_keeps_journal_and_backup(self) -> None:
        rot = self.staged_salt()
        self.fsync_fails_once_after(rot.env_path, "SALT_KEY_FALLBACKS=\n")
        self._dir_sync_then_resume(rot)


class UnreferencedBackupTests(Base):
    def test_status_warns_about_a_backup_the_state_does_not_reference(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])  # its backup is referenced: no warning for it
        self.advance(seconds=1)
        orphan = r.backup_file(rot.env_path, self.clock[0])  # a SIGKILL right after stage made its backup
        self.out.clear()
        rot.status()
        warnings = [line for line in self.out if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertIn(f"WARNING: {orphan.name} is not referenced by rotation/state.json", warnings[0])

    def test_status_warns_about_a_backup_a_finalized_entry_left_behind(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        backup = rot.load_state()["secrets"]["STRIPE_SECRET_KEY"]["backup"]
        with mock.patch.object(rot, "_unlink_unreferenced"):  # a SIGKILL after the state update
            rot.finalize(["STRIPE_SECRET_KEY"], archive=False)
        self.assertTrue((self.tmp / backup).exists())
        self.out.clear()
        rot.status()
        self.assertIn(f"WARNING: {backup} is not referenced", "\n".join(self.out))

    def test_status_is_quiet_when_every_backup_is_referenced(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        rot.status()
        self.assertFalse([line for line in self.out if line.startswith("WARNING")])


class BatchInterruptTests(Base):
    def test_interrupted_batch_names_the_units_left_staged(self) -> None:
        def ctrl_c(_line):
            raise KeyboardInterrupt

        rot = self.make(prompts=["sk_new", "whsec_new"], on_roll=ctrl_c)
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRETS"], batch=True)
        text = "\n".join(self.out)
        self.assertIn("INTERRUPTED: STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRETS staged by this --batch", text)
        self.assertIn("`rollback STRIPE_SECRET_KEY STRIPE_WEBHOOK_SECRETS`", text)
        rot = self.make()
        rot.rollback("STRIPE_SECRET_KEY")
        rot.rollback("STRIPE_WEBHOOK_SECRETS")
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")
        self.assertEqual(self.env("STRIPE_WEBHOOK_SECRETS"), "whsec_old")

    def test_interrupt_right_after_a_commit_still_names_that_unit(self) -> None:
        rot = self.make(prompts=["sk_new", "whsec_new"])
        rot.stage(["STRIPE_SECRET_KEY"])  # staged before the batch: not this batch's to report
        real = rot._stage_group

        def commit_then_ctrl_c(secs, roll):
            real(secs, roll)
            raise KeyboardInterrupt  # after _commit saved "staged", before the batch list was updated

        self.out.clear()
        with mock.patch.object(rot, "_stage_group", commit_then_ctrl_c), self.assertRaises(KeyboardInterrupt):
            rot.stage(["STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRETS"], batch=True)
        line = next(x for x in self.out if x.startswith("INTERRUPTED"))
        self.assertIn("INTERRUPTED: STRIPE_WEBHOOK_SECRETS staged by this --batch", line)
        self.assertNotIn("STRIPE_SECRET_KEY", line)

    def test_interrupt_before_anything_was_staged_says_nothing(self) -> None:
        rot = self.make()
        with mock.patch.object(rot, "_stage_group", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            rot.stage(["STRIPE_SECRET_KEY"], batch=True)
        self.assertFalse([line for line in self.out if "INTERRUPTED" in line])


class DurabilityTests(Base):
    """Round 1: files are synced before the next step, directories too (a rename or create is not durable alone)."""

    def synced(self):
        """Patch os.fsync; the returned list holds True for a directory, False for a file, per call."""
        kinds: list[bool] = []
        real = os.fsync

        def spy(fd):
            kinds.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            real(fd)

        patcher = mock.patch.object(r.os, "fsync", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return kinds

    def test_backup_syncs_the_file_and_its_directory(self) -> None:
        kinds = self.synced()
        r.backup_file(self.tmp / ".env", self.clock[0])
        self.assertIn(False, kinds)
        self.assertIn(True, kinds)

    def test_atomic_write_syncs_the_directory_after_the_rename(self) -> None:
        kinds = self.synced()
        r.write_atomic(self.tmp / ".env", "A=1\n")
        self.assertEqual(kinds, [False, True])

    def test_state_file_is_never_created_empty(self) -> None:
        rot = self.make()
        with mock.patch.object(r, "write_atomic", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                rot.save_state({"version": 1, "secrets": {}})
        self.assertFalse(rot.state_path.exists())
        rot.save_state({"version": 1, "secrets": {}})
        self.assertEqual(stat.S_IMODE(rot.state_path.stat().st_mode), 0o600)

    def test_age_output_is_published_only_when_complete_and_synced(self) -> None:
        rot = self.make()
        archive = self.tmp / "rotation" / "archive"
        seen: list[list[str]] = []
        real_run = self.runner.run

        def run(argv, **kw):
            if argv[0] == "age":
                seen.append([p.name for p in archive.glob("*.age")])
            return real_run(argv, **kw)

        self.runner.run = run
        kinds = self.synced()
        path = rot.archive("age1abc", "SALT_KEY", ["SALT_KEY=v"])
        self.assertEqual(seen, [[]])  # no *.age exists while age is still writing
        self.assertEqual(path.read_bytes(), b"ENCRYPTED")
        self.assertEqual([p.name for p in archive.iterdir()], [path.name])  # no temp file left
        self.assertIn(False, kinds)
        self.assertIn(True, kinds)

    def test_failed_age_publishes_nothing(self) -> None:
        rot = self.make(fail=lambda line: line.startswith("age "))
        with self.assertRaises(r.RotationError):
            rot.archive("age1abc", "SALT_KEY", ["SALT_KEY=v"])
        self.assertEqual(list((self.tmp / "rotation" / "archive").iterdir()), [])


class LockTests(Base):
    def test_a_second_mutating_command_fails_while_the_lock_is_held(self) -> None:
        rot = self.make()
        with rot.lock():
            with self.assertRaisesRegex(r.RotationError, "another rotate.py command"):
                with self.make().lock():
                    pass
        with self.make().lock():  # released with the first holder
            pass

    def test_main_takes_the_lock_for_mutating_commands_only(self) -> None:
        holder = self.make()
        cli = ["--dir", str(self.tmp)]
        with holder.lock():
            rot = self.make()
            self.assertEqual(r.main([*cli, "rollback", "STRIPE_SECRET_KEY"], rotator=rot), 1)
            self.assertEqual(r.main([*cli, "stage", "STRIPE_SECRET_KEY"], rotator=rot), 1)
            self.assertEqual(r.main([*cli, "migrate"], rotator=rot), 1)
            self.assertEqual(r.main([*cli, "finalize", "STRIPE_SECRET_KEY"], rotator=rot), 1)
            self.assertEqual(self.runner.calls, [])  # nothing ran
            self.assertEqual(r.main([*cli, "status"], rotator=rot), 0)  # read-only commands do not wait
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):  # lock free again: the command runs and fails on its own merits
            self.assertEqual(r.main([*cli, "rollback", "STRIPE_SECRET_KEY"], rotator=self.make()), 1)
        self.assertIn("cannot rollback from step 'idle'", err.getvalue())


class ReviewRound1Tests(Base):
    def test_verify_fails_when_the_logs_cannot_be_read(self) -> None:
        rot = self.make(fail=lambda line: line.startswith("docker compose logs"))
        self.assertFalse(rot.verify(["web"], self.clock[0]))
        self.assertIn("logs unreadable", "\n".join(self.out))

    def test_batch_verifies_grafana_although_it_is_not_rolled(self) -> None:
        rot = self.make()
        self.assertEqual(rot.stage(["GRAFANA_ADMIN_PASSWORD"], batch=True), 0)
        ps = [x for x in self.runner.argv_lines() if x.startswith("docker compose ps")]
        self.assertTrue([x for x in ps if x.endswith("grafana")])
        self.assertFalse([x for x in self.runner.argv_lines() if "deploy-rollout.sh" in x])

    def test_spaces_around_the_equals_sign(self) -> None:
        text = 'STRIPE_SECRET_KEY = sk_old # k\nB  =  "two words"\n'
        self.assertEqual(r.get_env(text, "STRIPE_SECRET_KEY"), "sk_old")
        self.assertEqual(r.get_env(text, "B"), "two words")
        out = r.set_env(text, "STRIPE_SECRET_KEY", "sk_new")
        self.assertEqual(out.split("\n")[0], "STRIPE_SECRET_KEY =sk_new # k")
        self.assertEqual(r.get_env(out, "STRIPE_SECRET_KEY"), "sk_new")
        self.assertIn("STRIPE_SECRET_KEY", r.env_keys(text))
        (self.tmp / ".env").write_text(ENV.replace("STRIPE_SECRET_KEY=sk_old", "STRIPE_SECRET_KEY = sk_old"))
        rot = self.make(prompts=["sk_new"])
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY"]), 0)
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_new")
        self.assertNotIn("nothing to rotate", "\n".join(self.out))


class PushoverForwardOnlyTests(Base):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / ".env").write_text(ENV + "PUSHOVER_USER_KEY=pu_old\nPUSHOVER_APP_TOKEN=pa_old\n")

    def test_user_key_is_forward_only_and_app_token_is_not(self) -> None:
        self.assertFalse(mf.MANIFEST["PUSHOVER_USER_KEY"].reversible)
        self.assertTrue(mf.MANIFEST["PUSHOVER_APP_TOKEN"].reversible)
        self.assertNotIn("PUSHOVER_USER_KEY", r.select([], "thirdparty"))  # by name only, like Telegram
        self.assertIn("PUSHOVER_APP_TOKEN", r.select([], "thirdparty"))

    def test_user_key_needs_its_own_typed_confirmation(self) -> None:
        rot = self.make(prompts=["pu_new"], files=[r.TELEGRAM_CONFIRM_PHRASE])
        self.assertEqual(rot.stage(["PUSHOVER_USER_KEY"]), 1)
        self.assertEqual(self.env("PUSHOVER_USER_KEY"), "pu_old")

    def test_failed_verify_keeps_the_new_user_key(self) -> None:
        rot = self.make(prompts=["pu_new"], files=[r.PUSHOVER_CONFIRM_PHRASE], fail=lambda l: l.endswith("manage.py check"))
        self.assertEqual(rot.stage(["PUSHOVER_USER_KEY"]), 1)
        self.assertEqual(self.env("PUSHOVER_USER_KEY"), "pu_new")  # the old key is dead: never restored
        self.assertIn("NOT rolled back", "\n".join(self.out))
        self.assertEqual(rot.step_of("PUSHOVER_USER_KEY"), "staged")
        with self.assertRaises(r.RotationError):
            rot.rollback("PUSHOVER_USER_KEY")
        self.assertEqual(self.env("PUSHOVER_USER_KEY"), "pu_new")

    def test_failed_verify_still_rolls_the_app_token_back(self) -> None:
        rot = self.make(prompts=["pa_new"], fail=lambda l: l.endswith("manage.py check"))
        self.assertEqual(rot.stage(["PUSHOVER_APP_TOKEN"]), 1)
        self.assertEqual(self.env("PUSHOVER_APP_TOKEN"), "pa_old")

    def test_user_key_is_refused_in_batch(self) -> None:
        with self.assertRaises(r.RotationError):
            self.make(prompts=["pu_new"]).stage(["PUSHOVER_USER_KEY"], batch=True)


class CodeRabbitRound3Tests(Base):
    def test_host_path_stays_inside_certs(self) -> None:
        rot = self.make()
        self.assertEqual(rot.host_path("/app/certs/oidc.pem"), self.tmp / "certs" / "oidc.pem")
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.tmp / "certs" / "link").symlink_to(outside)
        for bad in ("/app/certs//etc/passwd", "/app/certs/link/x.pem", "/app/certs/../x"):
            with self.assertRaises(r.RotationError, msg=bad):
                rot.host_path(bad)

    def test_frontend_probe_has_a_deadline(self) -> None:
        rot = self.make()
        self.assertTrue(rot.verify(["frontend"], self.clock[0]))
        probe = next(c.argv for c in self.runner.calls if "frontend" in c.argv and "node" in c.argv)
        self.assertIn("setTimeout(10000,()=>process.exit(1))", probe[-1])

    def test_verify_command_checks_the_named_services(self) -> None:
        rot = self.make()
        self.assertEqual(r.main(["--dir", str(self.tmp), "verify", "alertmanager"], rotator=rot), 0)
        ps = [x for x in self.runner.argv_lines() if x.startswith("docker compose ps")]
        self.assertEqual(ps, ["docker compose ps --format json --all alertmanager"])

    def test_verify_command_rejects_an_undefined_name(self) -> None:
        rot = self.make()
        self.assertEqual(r.main(["--dir", str(self.tmp), "verify", "alertmanger"], rotator=rot), 1)
        self.assertFalse([x for x in self.runner.argv_lines() if x.startswith("docker compose ps")])

    def test_verify_command_fails_when_the_named_list_is_all_inactive(self) -> None:
        rot = self.make()
        self.assertEqual(r.main(["--dir", str(self.tmp), "verify", "flower"], rotator=rot), 1)
        self.assertFalse([x for x in self.runner.argv_lines() if x.startswith("docker compose ps")])

    def test_verify_command_names_the_skipped_inactive_service(self) -> None:
        rot = self.make()
        self.assertEqual(r.main(["--dir", str(self.tmp), "verify", "alertmanager", "flower"], rotator=rot), 0)
        self.assertIn("skipped (not in the active compose profiles): flower", self.out)

    def test_pushover_recovery_verifies_alertmanager_too(self) -> None:
        (self.tmp / ".env").write_text(ENV + "PUSHOVER_USER_KEY=pu_old\n")
        rot = self.make(prompts=["pu_new"], files=[r.PUSHOVER_CONFIRM_PHRASE],
                        fail=lambda l: l.endswith("manage.py check"))
        rot.stage(["PUSHOVER_USER_KEY"])
        self.assertRegex("\n".join(self.out), r"rotate\.py verify [a-z_ ]*alertmanager")

    def test_unrolled_batch_entry_cannot_be_finalized(self) -> None:
        rot = self.make(prompts=["sk_new"], on_roll=lambda _l: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):  # stopped after the entry was saved, before the batch roll
            rot.stage(["STRIPE_SECRET_KEY"], batch=True)
        rot = self.make()
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "staged")
        self.assertEqual(rot.finalize(["STRIPE_SECRET_KEY"], force=True, archive=False), 1)
        self.assertIn("[STRIPE_SECRET_KEY] ERROR: STRIPE_SECRET_KEY was staged but its rollout and verify "
                      "did not finish", "\n".join(self.out))
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "staged")
        self.assertTrue(list(self.tmp.glob(".env.bak.*")))  # rollback stays possible
        rot.rollback("STRIPE_SECRET_KEY")
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")

    def test_finished_batch_entry_can_be_finalized(self) -> None:
        rot = self.make(prompts=["sk_new"])
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY"], batch=True), 0)
        self.assertEqual(rot.finalize(["STRIPE_SECRET_KEY"], archive=False), 0)

    def test_failed_rollback_reroll_blocks_migrate_and_finalize_until_it_completes(self) -> None:
        failing = [False]
        rot = self.make(fail=lambda l: failing[0] and "deploy-rollout.sh" in l)
        rot.stage(["SALT_KEY"])
        failing[0] = True
        with self.assertRaises(r.RotationError):
            rot.rollback("SALT_KEY")
        with self.assertRaisesRegex(r.RotationError, "last rollback did not finish"):
            rot.migrate()
        self.advance(days=31)
        fallbacks = self.env("SALT_KEY_FALLBACKS")
        self.assertEqual(rot.finalize(["SALT_KEY"], force=True, archive=False), 1)
        self.assertEqual(self.env("SALT_KEY_FALLBACKS"), fallbacks)
        failing[0] = False
        rot.rollback("SALT_KEY")
        self.assertFalse(rot.load_state()["secrets"]["SALT_KEY"]["rollback_incomplete"])

    def test_failed_rollback_reroll_blocks_finalize_of_a_non_migrate_secret(self) -> None:
        failing = [False]
        rot = self.make(prompts=["sk_new"], fail=lambda l: failing[0] and "deploy-rollout.sh" in l)
        rot.stage(["STRIPE_SECRET_KEY"])
        failing[0] = True
        with self.assertRaises(r.RotationError):
            rot.rollback("STRIPE_SECRET_KEY")
        self.assertFalse(r.MANIFEST["STRIPE_SECRET_KEY"].migrate)
        self.assertEqual(rot.finalize(["STRIPE_SECRET_KEY"], force=True, archive=False), 1)
        self.assertIn("the last rollback of STRIPE_SECRET_KEY did not finish", "\n".join(self.out))
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "staged")

    def test_interrupt_during_the_env_write_keeps_the_finalize_journal(self) -> None:
        rot = self.make(prompts=["whsec_new"])
        rot.stage(["STRIPE_WEBHOOK_SECRETS"])
        self.advance(days=2)
        real = r.write_atomic

        def replace_then_interrupt(path, text):
            real(path, text)  # the rename happened; the interrupt lands in the directory sync
            if path == self.tmp / ".env":
                raise KeyboardInterrupt

        with mock.patch.object(r, "write_atomic", replace_then_interrupt), self.assertRaises(KeyboardInterrupt):
            rot.finalize(["STRIPE_WEBHOOK_SECRETS"], archive=False)
        entry = rot.load_state()["secrets"]["STRIPE_WEBHOOK_SECRETS"]
        self.assertTrue(entry.get("finalizing"))
        self.assertTrue((self.tmp / entry["finalizing"]["backup"]).exists())
        self.assertEqual(rot.finalize(["STRIPE_WEBHOOK_SECRETS"], archive=False), 0)  # a re-run resumes

    def test_canary_password_is_forward_only(self) -> None:
        (self.tmp / ".env").write_text(ENV + "CANARY_PASSWORD=cp_old\n")
        self.assertFalse(mf.MANIFEST["CANARY_PASSWORD"].reversible)
        self.assertNotIn("CANARY_PASSWORD", r.select([], "thirdparty"))
        rot = self.make(prompts=["cp_new"], files=[r.CANARY_CONFIRM_PHRASE], fail=lambda l: "ps --format" in l)
        self.assertEqual(rot.stage(["CANARY_PASSWORD"]), 1)
        self.assertEqual(self.env("CANARY_PASSWORD"), "cp_new")  # the app already has it: never restored
        self.assertIn("NOT rolled back", "\n".join(self.out))


class CodeRabbitRound5ScriptTests(unittest.TestCase):
    script = Path(__file__).resolve().parent.parent / "deploy-rollout.sh"

    def stub_docker(self, **env: str):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stub = tmp / "docker"
        stub.write_text('#!/bin/sh\necho "$*" >> "$LOG"\ncase "$*" in\n'
                        '"compose --profile * config --services") printf "web\\ncelery_default\\n" ;;\n'
                        '"compose config --services") printf "web\\ncelery_default\\n" ;;\n'
                        '"compose ps -a -q web") [ -n "$PS_FAIL" ] && exit 1; printf "$PS_ALL" ;;\n'
                        '"compose ps -q web") printf "$PS_RUN" ;;\nesac\n')
        stub.chmod(0o755)
        return tmp, dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", LOG=str(tmp / "log"), **env)

    def roll(self, **env: str):
        import subprocess
        tmp, full = self.stub_docker(**env)
        res = subprocess.run(["bash", str(self.script), "roll", "web"], env=full, capture_output=True, text=True)
        log = (tmp / "log").read_text() if (tmp / "log").exists() else ""
        return res, log

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_roll_stops_when_ps_fails(self) -> None:
        res, log = self.roll(PS_FAIL="1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("docker compose ps failed for web", res.stderr)
        self.assertNotIn("rollout", log)

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_roll_refuses_running_and_stopped_replicas_together(self) -> None:
        res, log = self.roll(PS_ALL="c1\\nc2\\n", PS_RUN="c1\\n")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("running and stopped replicas", res.stderr)
        self.assertNotIn("rollout", log)

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_roll_accepts_all_running_and_all_stopped(self) -> None:
        for env in ({"PS_ALL": "c1\\nc2\\n", "PS_RUN": "c1\\nc2\\n"}, {"PS_ALL": "c1\\n", "PS_RUN": ""}):
            res, log = self.roll(**env)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("rollout -t 120 web", log)

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_component_behind_stops_the_deploy_when_ps_fails(self) -> None:
        import subprocess
        _, full = self.stub_docker(PS_FAIL="1")
        code = ('RED= NC=; image_id() { echo want; }; '
                f'eval "$(sed -n \'/^component_behind()/,/^}}/p\' {self.script})"; '
                'component_behind img web && echo BEHIND; echo REACHED')
        res = subprocess.run(["bash", "-c", code], env=full, capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("REACHED", res.stdout)
        self.assertIn("docker compose ps failed for web", res.stderr)


class CodeRabbitRound5Tests(Base):
    def test_single_quoted_value_ending_with_backslash_is_one_line(self) -> None:
        r.refuse_multiline("WINPATH='C:\\dir\\'\nOTHER=1\n")  # must not raise
        with self.assertRaisesRegex(r.RotationError, "MULTI has a quoted value that spans lines"):
            r.refuse_multiline("MULTI='a\nb'\n")

    MULTI = "MULTI='line one\nSTRIPE_SECRET_KEY=example\nline three'\n"

    def test_a_multiline_quoted_value_makes_every_edit_refuse(self) -> None:
        text = ENV + self.MULTI + "STRIPE_SECRET_KEY=real\n"
        with self.assertRaisesRegex(r.RotationError, "MULTI has a quoted value that spans lines"):
            r.set_env(text, "STRIPE_SECRET_KEY", "new")
        r.set_env(ENV + "OK='one line' # c\nQ=\"a b\"\n", "STRIPE_SECRET_KEY", "new")  # single-line quotes are fine

    def test_stage_refuses_a_multiline_value_before_any_prompt_or_backup(self) -> None:
        (self.tmp / ".env").write_text(ENV + self.MULTI)
        before = (self.tmp / ".env").read_text()
        rot = self.make()  # no prompts: a prompt would raise StopIteration
        with self.assertRaisesRegex(r.RotationError, "spans lines"):
            rot.stage(["STRIPE_SECRET_KEY"])
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertEqual(list(self.tmp.glob(".env.bak.*")), [])

    def test_new_directories_are_synced_in_their_parents(self) -> None:
        synced: list[Path] = []
        with mock.patch.object(r, "fsync_dir", synced.append):
            rot = self.make()
            with rot.lock():
                pass
            self.assertEqual(synced, [self.tmp])  # rotation/ was created in the deploy dir
            synced.clear()
            with rot.lock():  # exists now: nothing to sync
                pass
            self.assertEqual(synced, [])
            r.mkdir_synced(self.tmp / "rotation" / "archive")
            self.assertEqual(synced, [self.tmp / "rotation"])

    def test_verify_by_name_refuses_when_service_discovery_fails(self) -> None:
        rot = self.make(fail=lambda l: "--profile * config" in l)
        self.assertEqual(r.main(["--dir", str(self.tmp), "verify", "web", "alertmanger"], rotator=rot), 1)
        self.assertFalse([x for x in self.runner.argv_lines() if x.startswith("docker compose ps")])
        with self.assertRaisesRegex(r.RotationError, "cannot list the services"):
            rot.check_verify_names(["web", "alertmanger"], ["web"])

    def test_one_unhealthy_replica_fails_the_service(self) -> None:
        rot = self.make()
        rows = [{"Service": "web", "State": "running", "Health": "healthy"},
                {"Service": "web", "State": "running", "Health": "unhealthy"},
                {"Service": "frontend", "State": "running", "Health": ""}]
        with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(rows))):
            self.assertEqual(rot._unhealthy(["web", "frontend"]), ["web"])
        rows[1]["Health"] = "healthy"
        with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(rows))):
            self.assertEqual(rot._unhealthy(["web", "frontend", "beat"]), ["beat"])  # no row at all is also down

    def test_the_new_oidc_key_and_its_directory_are_synced_before_staging_completes(self) -> None:
        rot = self.make()
        synced: list[Path] = []
        with mock.patch.object(r, "fsync_dir", synced.append):
            rot.stage(["OIDC_SIGNING_KEY_PATH"])
        self.assertIn(self.tmp / "certs", synced)
        self.assertEqual(rot.step_of("OIDC_SIGNING_KEY_PATH"), "staged")

    def test_a_failed_oidc_sync_changes_nothing(self) -> None:
        rot = self.make()
        before = (self.tmp / ".env").read_text()

        def fail_on_certs(path: Path) -> None:
            if path == self.tmp / "certs":
                raise OSError(5, "Input/output error")

        with mock.patch.object(r, "fsync_dir", fail_on_certs):
            self.assertEqual(rot.stage(["OIDC_SIGNING_KEY_PATH"]), 1)
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertEqual([p.name for p in (self.tmp / "certs").iterdir()], ["oidc.pem"])  # no half-synced new key
        self.assertEqual(rot.step_of("OIDC_SIGNING_KEY_PATH"), "idle")

    def test_blank_input_after_the_canary_confirmation_is_an_error(self) -> None:
        (self.tmp / ".env").write_text(ENV + "CANARY_PASSWORD=cp_old\n")
        rot = self.make(prompts=[""], files=[r.CANARY_CONFIRM_PHRASE])
        self.assertEqual(rot.stage(["CANARY_PASSWORD"]), 1)
        self.assertIn("a new value is required", "\n".join(self.out))
        self.assertEqual(rot.step_of("CANARY_PASSWORD"), "idle")

    def test_a_non_ascii_current_db_password_is_refused_before_any_prompt(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("DB_PASSWORD=olddbpass", 'DB_PASSWORD="p\u00e4ss"'))
        rot = self.make(maintenance=True)  # no prompts: the confirmation prompt would raise StopIteration
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 1)
        self.assertIn("not ASCII", "\n".join(self.out))
        self.assertFalse([c for c in self.runner.calls if "psql" in c.argv])

    def test_an_interpolated_current_db_password_is_refused_before_any_prompt(self) -> None:
        before = ENV.replace("DB_PASSWORD=olddbpass", 'DB_PASSWORD="${BASE_DB}"')
        (self.tmp / ".env").write_text(before)
        rot = self.make(maintenance=True)  # no prompts: the confirmation prompt would raise StopIteration
        self.assertEqual(rot.stage(["DB_PASSWORD"]), 1)
        self.assertIn("interpolation", "\n".join(self.out))
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertFalse([c for c in self.runner.calls if "psql" in c.argv])
        self.assertEqual(rot.step_of("DB_PASSWORD"), "idle")

    def test_an_interpolated_current_grafana_password_is_refused_before_any_reset(self) -> None:
        before = ENV.replace("GRAFANA_ADMIN_PASSWORD=oldgraf", "GRAFANA_ADMIN_PASSWORD=${BASE_GRAF}")
        (self.tmp / ".env").write_text(before)
        rot = self.make()
        self.assertEqual(rot.stage(["GRAFANA_ADMIN_PASSWORD"]), 1)
        self.assertIn("interpolation", "\n".join(self.out))
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertFalse([c for c in self.runner.calls if "reset-admin-password" in c.argv])
        self.assertEqual(rot.step_of("GRAFANA_ADMIN_PASSWORD"), "idle")


class RolloutReadinessTests(Base):
    def kill_on_roll(self, nth: int):
        count = [0]

        def on_roll(_line: str) -> None:
            count[0] += 1
            if count[0] == nth:
                raise KeyboardInterrupt

        return on_roll

    def deploy_refuses(self) -> str:
        """The names that deploy-rollout.sh deploy refuses on, read from the state that rotate.py wrote."""
        import subprocess
        lib = Path(__file__).resolve().parent.parent / "image-diff.sh"
        res = subprocess.run(["bash", "-c", 'source "$0" && unfinished_rotation', str(lib)], cwd=self.tmp,
                             capture_output=True, text=True, check=True)
        return res.stdout.strip()

    @unittest.skipUnless(shutil.which("bash"), "bash needed")
    def test_deploy_is_refused_from_a_killed_roll_until_the_rollback(self) -> None:
        kw = dict(maintenance=True, files=[r.DB_CONFIRM_PHRASE])
        self.assertEqual(self.deploy_refuses(), "")
        with self.assertRaises(KeyboardInterrupt):  # the database has the new password, the services do not
            self.make(on_roll=self.kill_on_roll(1), **kw).stage(["DB_PASSWORD"])
        rot = self.make(maintenance=True)
        self.assertEqual(rot.step_of("DB_PASSWORD"), "staged")
        self.assertEqual(self.deploy_refuses(), "DB_PASSWORD")
        with self.assertRaises(r.RotationError):  # `roll` can ask for a deploy first: no deadlock then
            self.make(maintenance=True, fail=lambda line: "deploy-rollout.sh roll" in line).rollback("DB_PASSWORD")
        self.assertEqual(self.env("DB_PASSWORD"), "olddbpass")
        self.assertEqual(self.deploy_refuses(), "")
        self.make(maintenance=True).rollback("DB_PASSWORD")
        self.assertEqual(self.deploy_refuses(), "")
        self.assertEqual(self.make(**kw).stage(["DB_PASSWORD"]), 0)
        self.assertEqual(self.deploy_refuses(), "")  # finished: waits for finalize, does not block a deploy

    def test_a_stage_stopped_before_its_roll_cannot_be_finalized_until_rolled_back(self) -> None:
        rot = self.make(prompts=["sk_new"], on_roll=self.kill_on_roll(1))
        with self.assertRaises(KeyboardInterrupt):  # saved as staged, killed before the services ran it
            rot.stage(["STRIPE_SECRET_KEY"])
        rot = self.make()
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "staged")
        self.assertEqual(rot.finalize(["STRIPE_SECRET_KEY"], force=True, archive=False), 1)
        self.assertIn("rollout and verify did not finish", "\n".join(self.out))
        rot.rollback("STRIPE_SECRET_KEY")
        self.assertEqual(self.env("STRIPE_SECRET_KEY"), "sk_old")

    def test_a_promotion_stopped_before_its_roll_cannot_be_migrated(self) -> None:
        rot = self.make(on_roll=self.kill_on_roll(2))  # roll 1 = phase 1, roll 2 = the promotion
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["SALT_KEY"])
        rot = self.make()
        entry = rot.load_state()["secrets"]["SALT_KEY"]
        self.assertEqual((entry["step"], entry["phase"], entry["unrolled"]), ("staged", 2, True))
        with self.assertRaisesRegex(r.RotationError, "did not finish"):
            rot.migrate()
        self.assertFalse([c for c in self.runner.calls if "rotate_encrypted_fields" in " ".join(c.argv)
                          and "help" not in c.argv])

    def test_a_completed_stage_is_ready_for_migrate_and_finalize(self) -> None:
        rot = self.make(prompts=["sk_new"])
        self.assertEqual(rot.stage(["SALT_KEY", "STRIPE_SECRET_KEY"]), 0)
        self.assertFalse(any(e["unrolled"] for e in rot.load_state()["secrets"].values()))
        rot.migrate()

    def test_a_bundle_is_marked_rolled_in_one_state_write(self) -> None:
        (self.tmp / ".env").write_text(ENV + "AWS_ACCESS_KEY_ID=akid_old\nAWS_SECRET_ACCESS_KEY=aws_old\n")
        rot = self.make(prompts=["akid_new", "aws_new"])
        seen: list[tuple[bool, bool]] = []
        real = rot.save_state

        def spy(state):
            real(state)
            e = state["secrets"]
            if "AWS_ACCESS_KEY_ID" in e and "AWS_SECRET_ACCESS_KEY" in e:
                seen.append((e["AWS_ACCESS_KEY_ID"].get("unrolled"), e["AWS_SECRET_ACCESS_KEY"].get("unrolled")))

        rot.save_state = spy
        self.assertEqual(rot.stage(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"], batch=True), 0)
        self.assertIn((False, False), seen)
        self.assertTrue(all(a == b for a, b in seen), seen)  # never one member marked and the other not

    def test_a_forward_only_secret_with_a_failed_verify_is_not_left_unrolled(self) -> None:
        (self.tmp / ".env").write_text(ENV + "CANARY_PASSWORD=cp_old\n")
        rot = self.make(prompts=["cp_new"], files=[r.CANARY_CONFIRM_PHRASE], fail=lambda l: "ps --format" in l)
        self.assertEqual(rot.stage(["CANARY_PASSWORD"]), 1)
        self.assertFalse(rot.load_state()["secrets"]["CANARY_PASSWORD"]["unrolled"])  # recovery is by hand


class RoundSevenTests(Base):
    def test_a_stopped_replica_and_a_failed_ps_both_count_as_down(self) -> None:
        rot = self.make()
        rows = [{"Service": "web", "State": "running", "Health": "healthy"},
                {"Service": "web", "State": "exited", "Health": ""}]
        with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(rows))) as c:
            self.assertEqual(rot._unhealthy(["web"]), ["web"])
        self.assertIn("--all", c.call_args.args)
        with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=1, stdout="[]")):
            self.assertEqual(rot._unhealthy(["web"]), ["web"])
        oneoff = {"Service": "web", "State": "exited", "Health": "", "Labels": "a=b,com.docker.compose.oneoff=True"}
        with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=0, stdout=json.dumps([rows[0], oneoff]))):
            self.assertEqual(rot._unhealthy(["web"]), [])  # a leftover `compose run` container is not a replica

    def test_a_same_second_oidc_stage_never_reuses_an_existing_key_path(self) -> None:
        stamp = self.clock[0].strftime("%Y%m%dT%H%M%SZ")
        taken = self.tmp / "certs" / f"oidc-{stamp}.pem"
        taken.write_text("ACTIVE")
        text = (self.tmp / ".env").read_text().replace("/app/certs/oidc.pem", f"/app/certs/oidc-{stamp}.pem")
        (self.tmp / ".env").write_text(text)
        rot = self.make()
        self.assertEqual(rot.stage(["OIDC_SIGNING_KEY_PATH"]), 0)
        self.assertEqual(taken.read_text(), "ACTIVE")  # the live key was not overwritten
        new = self.env("OIDC_SIGNING_KEY_PATH")
        self.assertNotEqual(new, f"/app/certs/oidc-{stamp}.pem")
        self.assertEqual(self.env("OIDC_SIGNING_KEYS_INACTIVE_PATHS"), f"/app/certs/oidc-{stamp}.pem")

    def test_the_oidc_key_is_created_exclusively(self) -> None:
        rot = self.make()
        env = (self.tmp / ".env").read_text()
        staged = rot.prepare(mf.MANIFEST["OIDC_SIGNING_KEY_PATH"], env)
        Path(staged.extra["new_key_file"]).write_text("RACE")  # appears between planning and creation
        with self.assertRaisesRegex(r.RotationError, "cannot create"):
            staged.pre()
        self.assertEqual(Path(staged.extra["new_key_file"]).read_text(), "RACE")
        self.assertFalse(staged.extra.get("key_created"))  # so a failed stage never deletes it

    def test_the_oidc_pem_and_its_directory_are_synced_before_env_names_it(self) -> None:
        events: list[str] = []
        fds: dict[int, str] = {}
        real_open, real_fsync, real_write = os.open, os.fsync, r.write_atomic

        def spy_open(path, *a, **kw):
            fd = real_open(path, *a, **kw)
            fds[fd] = str(path)
            return fd

        def spy_fsync(fd):
            if fds.get(fd, "").endswith(".pem"):
                events.append("pem-sync")
            return real_fsync(fd)

        def spy_write(path, text):
            if Path(path) == self.tmp / ".env" and "oidc-2026" in text:
                events.append("env-names-pem")
            return real_write(path, text)

        rot = self.make()
        with mock.patch.object(r.os, "open", spy_open), mock.patch.object(r.os, "fsync", spy_fsync), \
                mock.patch.object(r, "write_atomic", spy_write), \
                mock.patch.object(r, "fsync_dir", lambda p: events.append("dir-sync") if p.name == "certs" else None):
            self.assertEqual(rot.stage(["OIDC_SIGNING_KEY_PATH"]), 0)
        self.assertIn("pem-sync", events)
        self.assertIn("dir-sync", events)
        first = events.index("env-names-pem")
        self.assertLess(events.index("pem-sync"), first)
        self.assertLess(events.index("dir-sync"), first)

    def test_an_unchanged_wallet_password_is_still_part_of_the_new_rotation(self) -> None:
        names = list(mf.BUNDLES["apple_wallet"])
        rot = ReviewRound4Tests.apple_stage(self, "pw", ["pw"])
        self.assertEqual(rot.finalize(names, archive=False), 0)
        for n in ("c2.pem", "k2.pem"):
            (self.tmp / "certs" / n).write_text("x")
            os.chmod(self.tmp / "certs" / n, 0o644)
        rot = self.make(prompts=["pw"], files=["/app/certs/c2.pem", "/app/certs/k2.pem"])
        self.assertEqual(rot.stage(names), 0)
        self.assertEqual(rot.step_of("APPLE_WALLET_KEY_PASSWORD"), "staged")
        rot.rollback_unit(names)
        self.assertEqual(self.env("APPLE_WALLET_CERT_PATH"), "/app/certs/c1.pem")
        self.assertEqual(self.env("APPLE_WALLET_KEY_PASSWORD"), "pw")

    def test_a_primary_with_surrounding_spaces_is_refused_before_phase_1(self) -> None:
        before = ENV.replace('SALT_KEY="oldsalt+/="', "SALT_KEY=' old-key '")
        (self.tmp / ".env").write_text(before)
        rot = self.make()
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertIn("leading/trailing spaces", "\n".join(self.out))
        self.assertNotIn("old-key", "\n".join(self.out))
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertEqual(rot.step_of("SALT_KEY"), "idle")

    def test_a_missing_fallback_assignment_is_treated_as_empty(self) -> None:
        before = ENV.replace("SALT_KEY_FALLBACKS=\n", "")
        self.assertNotIn("SALT_KEY_FALLBACKS", before)
        (self.tmp / ".env").write_text(before)
        rot = self.make()
        self.assertEqual(rot.stage(["SALT_KEY"]), 0)
        self.assertEqual(rot.step_of("SALT_KEY"), "staged")

    def test_a_primary_that_interpolates_is_refused_before_any_change(self) -> None:
        before = ENV.replace('SALT_KEY="oldsalt+/="', 'SALT_KEY="${BASE_SALT}"')
        (self.tmp / ".env").write_text(before)
        rot = self.make()
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertIn("interpolation", "\n".join(self.out))
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertEqual(rot.step_of("SALT_KEY"), "idle")

    def test_literal_dollars_are_not_interpolation(self) -> None:
        for raw in ("'a$b'", '"a\\$b"', "a$$b", "plain", "x$%y", "trail$", "abc$1", "'$HOME'"):
            self.assertFalse(r.has_interpolation(f"K={raw}\n", "K"), raw)
        for raw in ('"${X}"', "$X", '"a$b"', "$HOME", "${VAR}", "pre${X}post", "prefix\\$BASE_SALT", '"a\\\\$B"'):
            self.assertTrue(r.has_interpolation(f"K={raw}\n", "K"), raw)

    def test_a_failed_verify_after_a_rollback_keeps_the_journal_and_the_key_file(self) -> None:
        rot = self.make(fail=lambda line: line.endswith("manage.py check"))  # every verify fails, rollback's too
        self.assertEqual(rot.stage(["OIDC_SIGNING_KEY_PATH"]), 1)
        entry = rot.load_state()["secrets"]["OIDC_SIGNING_KEY_PATH"]
        self.assertEqual(entry["step"], "staged")
        self.assertTrue(entry["rollback_incomplete"])
        self.assertTrue(Path(entry["new_key_file"]).exists())
        self.assertTrue(list(self.tmp.glob(".env.bak.*")))
        self.assertIn("rollback OIDC_SIGNING_KEY_PATH", "\n".join(self.out))
        rot.runner.fail = None  # the cause is fixed: the same rollback now completes
        rot.rollback("OIDC_SIGNING_KEY_PATH")
        self.assertEqual(rot.step_of("OIDC_SIGNING_KEY_PATH"), "idle")
        self.assertFalse(Path(entry["new_key_file"]).exists())

    def test_a_rollback_with_nothing_to_undo_skips_the_roll_and_the_verify(self) -> None:
        rot = self.make()
        real_write, boundary = r.write_atomic, {}

        def spy_write(path, text):
            if Path(path) == self.tmp / ".env" and not boundary:  # the first .env write: capture what a kill here leaves
                boundary.update(env=(self.tmp / ".env").read_text(), state=rot.load_state())
                entry = boundary["state"]["secrets"]["OIDC_SIGNING_KEY_PATH"]
                boundary["pem_exists"] = bool(entry.get("new_key_file")) and Path(entry["new_key_file"]).exists()
            return real_write(path, text)

        with mock.patch.object(r, "write_atomic", spy_write):
            self.assertEqual(rot.stage(["OIDC_SIGNING_KEY_PATH"]), 0)
        entry = boundary["state"]["secrets"]["OIDC_SIGNING_KEY_PATH"]
        self.assertEqual(entry["step"], "pending")
        self.assertTrue(boundary["pem_exists"])  # the journal already records the PEM and the file exists
        pem = Path(entry["new_key_file"])
        (self.tmp / ".env").write_text(boundary["env"])
        rot.save_state(boundary["state"])
        rot = self.make(fail=lambda line: line.endswith("manage.py check"))  # any verify would fail
        rot.rollback("OIDC_SIGNING_KEY_PATH")
        self.assertEqual(rot.step_of("OIDC_SIGNING_KEY_PATH"), "idle")
        self.assertFalse(pem.exists())
        self.assertEqual((self.tmp / ".env").read_text(), ENV)
        self.assertFalse([c for c in rot.runner.calls if "manage.py" in " ".join(c.argv) or "roll" in " ".join(c.argv)])
        rot.refuse_if_interrupted()  # no longer blocks other commands

    def test_a_real_restore_with_a_failing_verify_still_raises_and_keeps_the_journal(self) -> None:
        rot = self.make(prompts=["sk_new"])
        rot.stage(["STRIPE_SECRET_KEY"])
        _interrupt(rot, "STRIPE_SECRET_KEY")  # .env holds the new value
        rot = self.make(fail=lambda line: line.endswith("manage.py check"))
        with self.assertRaises(r.RotationError):
            rot.rollback("STRIPE_SECRET_KEY")
        self.assertEqual(rot.step_of("STRIPE_SECRET_KEY"), "pending")
        self.assertTrue(rot.load_state()["secrets"]["STRIPE_SECRET_KEY"]["rollback_incomplete"])

    def test_an_older_array_format_one_off_row_is_not_counted_as_down(self) -> None:
        rot = self.make()
        rows = [{"Service": "web", "Name": "revel-web-1", "State": "running", "Health": ""},
                {"Service": "web", "Name": "revel-web-run-1a2b3c4d5e6f", "State": "exited", "Health": ""}]
        rows = [{**rows[0], "ID": "c1"}, {**rows[1], "ID": "c2"}]
        inspect = lambda argv, **kw: SimpleNamespace(returncode=0, stdout="True" if argv[-1] == "c2" else "")
        with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(rows))), \
             mock.patch.object(rot.runner, "run", side_effect=inspect):
            self.assertEqual(rot._unhealthy(["web"]), [])

    def test_the_oneoff_label_decides_not_the_container_name(self) -> None:
        rot = self.make()
        labelled = {"Service": "web", "Name": "web-run-deadbeef", "State": "running", "Health": "", "Labels": "a=b"}
        named = {"Service": "web", "ID": "c1", "Name": "migration-check", "State": "exited", "Health": ""}

        def ps(rows, label):
            with mock.patch.object(rot, "compose", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(rows))), \
                 mock.patch.object(rot.runner, "run", return_value=SimpleNamespace(returncode=0, stdout=label)) as run:
                return rot._unhealthy(["web"]), run.call_count
        self.assertEqual(ps([labelled], ""), ([], 0))  # label present, not one-off: the `-run-` name is a real replica
        self.assertEqual(ps([labelled, named], "True\n"), ([], 1))  # no Labels: inspected by ID, one-off dropped
        self.assertEqual(ps([labelled, named], ""), (["web"], 1))  # inspected as a replica: stopped counts as down


class RoundTenTests(Base):
    def test_colon_assignment_of_a_managed_key_is_refused(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("STRIPE_SECRET_KEY=sk_old", "STRIPE_SECRET_KEY: sk_old"))
        before = (self.tmp / ".env").read_text()
        rot = self.make(prompts=["sk_new"])
        with self.assertRaisesRegex(r.RotationError, "STRIPE_SECRET_KEY is written as `KEY: value`"):
            rot.stage(["STRIPE_SECRET_KEY"])
        self.assertEqual((self.tmp / ".env").read_text(), before)
        self.assertIn("STRIPE_SECRET_KEY", r.env_keys(before))  # check sees it as present
        self.assertEqual(r.refuse_multiline("NOT_MANAGED: x\nURL=http://a\n"), None)

    def test_wallet_password_keeps_its_whitespace(self) -> None:
        (self.tmp / ".env").write_text(ENV + "APPLE_WALLET_CERT_PATH=/app/certs/c0.pem\n"
                                       "APPLE_WALLET_KEY_PATH=/app/certs/k0.pem\nAPPLE_WALLET_KEY_PASSWORD=\n")
        for n in ("c1.pem", "k1.pem"):
            (self.tmp / "certs" / n).write_text("x")
            os.chmod(self.tmp / "certs" / n, 0o644)
        rot = self.make(prompts=["pass "], files=["/app/certs/c1.pem", "/app/certs/k1.pem"])
        self.assertEqual(rot.stage(["APPLE_WALLET_CERT_PATH", "APPLE_WALLET_KEY_PATH", "APPLE_WALLET_KEY_PASSWORD"]), 0)
        self.assertEqual(self.env("APPLE_WALLET_KEY_PASSWORD"), "pass ")

    def test_rollback_restores_an_interpolated_assignment_as_written(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("STRIPE_SECRET_KEY=sk_old", "SRC=sk_src\nSTRIPE_SECRET_KEY=\"${SRC}\""))
        rot = self.make(prompts=["sk_new"], fail=first_check_fails())
        self.assertEqual(rot.stage(["STRIPE_SECRET_KEY"]), 1)  # verify fails, so it rolls back
        text = (self.tmp / ".env").read_text()
        self.assertIn('\nSTRIPE_SECRET_KEY="${SRC}"\n', text)
        self.assertNotIn("\\$", text)

    def test_phase2_refuses_a_key_that_is_not_the_one_phase1_introduced(self) -> None:
        (self.tmp / ".env").write_text(ENV.replace("SALT_KEY_FALLBACKS=", "SALT_KEY_FALLBACKS=older"))
        calls = []
        rot = self.make(on_roll=lambda _l: (calls.append(1), len(calls) == 1 and (_ for _ in ()).throw(KeyboardInterrupt())))
        with self.assertRaises(KeyboardInterrupt):
            rot.stage(["SALT_KEY"])
        older, introduced = self.env("SALT_KEY_FALLBACKS").split(",")
        self.assertEqual(older, "older")
        (self.tmp / ".env").write_text((self.tmp / ".env").read_text().replace(
            f"SALT_KEY_FALLBACKS=older,{introduced}", f"SALT_KEY_FALLBACKS={introduced},older"))
        rot = self.make()
        self.assertEqual(rot.stage(["SALT_KEY"]), 1)
        self.assertIn("not the one phase 1 introduced", "\n".join(self.out))
        self.assertEqual(self.env("SALT_KEY"), "oldsalt+/=")


def _interrupt(rot: r.Rotator, name: str) -> None:
    state = rot.load_state()
    state["secrets"][name]["step"] = "pending"
    rot.save_state(state)


if __name__ == "__main__":
    unittest.main()
