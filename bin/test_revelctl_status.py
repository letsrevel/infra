"""Tests for `revelctl status` and `revelctl history`. Moved out of test_revelctl.py (line cap). Uses its fakes."""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_revelctl as base  # noqa: E402  (the fakes)

rc, R, FakeRunner, FakeRegistry = base.rc, base.R, base.FakeRunner, base.FakeRegistry
Base, status_rules, OLD_ID, NEW_ID = base.Base, base.status_rules, base.OLD_ID, base.NEW_ID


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

    def test_demo_status_reads_the_fe_pin(self):
        env = "REVEL_TAG=3.3.0\nREVEL_FRONTEND_TAG=2.5.0\n"
        code, runner = self.go(["status", "--demo", "--no-migrations"], extra=[("grep -E", R(0, env))])
        self.assertEqual(code, 0, self.err)
        self.assertIn("REVEL_FRONTEND_TAG=2.5.0", self.out)
        self.assertEqual(runner.find("grep -E")[0][:2], ["ssh", "personal"])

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
