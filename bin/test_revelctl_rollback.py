"""Tests for `revelctl rollback` and bin/revelctl_lib.py. No ssh, docker or network.

    python3 -m unittest bin/test_revelctl.py bin/test_revelctl_rollback.py bin/test_revelctl_compat.py bin/test_revelctl_status.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import revelctl_lib as rb  # noqa: E402
import test_revelctl as base  # noqa: E402  (the fakes)

rc, R, FakeRunner, FakeRegistry = base.rc, base.R, base.FakeRunner, base.FakeRegistry
OLD_ID, FE_OLD, NEW_ID, FE_NEW = base.OLD_ID, base.FE_OLD, base.NEW_ID, base.FE_NEW
READ_ONLY = base.READ_ONLY + ("{ test -f deploy-history.jsonl",)

CHANGELOG = """# Changelog

## [Unreleased]
- **Restore-only:** an unreleased marker must never count

## [3.3.0] - 2026-12-02
### Deployment
- **Restore-only:** newer than the running backend

## [3.2.0] - 2026-12-01
### Deployment
- **Restore-only:** the invoice tables were rebuilt
- Normal note

## [3.1.0] - 2026-11-20
### Deployment
* **Restore-only:** events were merged

## [3.0.0] - 2026-11-01
### Deployment
- **Restore-only:** the target itself is not crossed
"""
CLEAN_CHANGELOG = "## [3.2.0]\n- Normal note\n\n## [3.1.0]\n- Another\n"


def hist(*items):
    """History lines. An item is (be, fe) or (be, fe, result)."""
    out = []
    for i, it in enumerate(items):
        be, fe, *res = it
        out.append(json.dumps({"time": f"2026-11-0{i + 1}T10:00:00Z", "be": be, "fe": fe,
                               "result": res[0] if res else "ok"}))
    return "\n".join(out) + "\n"


HISTORY = hist(("3.0.0", "2.38.0"), ("3.1.0", "2.40.0"), ("3.2.0", "2.41.0"))
PSQL_OK = "core.0001_initial\ncore.0002_more\nevents.0001_initial\n"
PLAN_OK = "[X]  core.0001_initial\n[X]  core.0002_more\n[ ]  events.0001_initial\n[X]  events.0002_x\n"


def host_rules(running="3.2.0", reads=2, fe=True):
    """Read-only answers for a host that runs `running`; the read after the rollout shows the target."""
    old = f"cw ghcr.io/letsrevel/revel:{running} {OLD_ID}\n"
    new = f"cw ghcr.io/letsrevel/revel:3.1.0 {NEW_ID}\n"
    img_old = f'{OLD_ID} ["ghcr.io/letsrevel/revel@sha256:oldbe"]\n'
    img_new = f'{NEW_ID} ["ghcr.io/letsrevel/revel@sha256:newbe"]\n'
    if fe:
        old += f"cf ghcr.io/letsrevel/revel-frontend:2.41.0 {FE_OLD}\n"
        new += f"cf ghcr.io/letsrevel/revel-frontend:2.40.0 {FE_NEW}\n"
        img_old += f'{FE_OLD} ["ghcr.io/letsrevel/revel-frontend@sha256:oldfe"]\n'
        img_new += f'{FE_NEW} ["ghcr.io/letsrevel/revel-frontend@sha256:newfe"]\n'
    env = f"REVEL_TAG={running}\n" + ("REVEL_FRONTEND_TAG=2.41.0\n" if fe else "")
    return [("grep -E", R(0, env)), ("docker compose ps", R(0, base.ps_json(fe))),
            ("docker inspect", [*[R(0, old)] * reads, R(0, new)]),
            ("docker image inspect", [*[R(0, img_old)] * reads, R(0, img_new)])]


def ok_rules(history=HISTORY, psql=PSQL_OK, plan=PLAN_OK):
    return [("tail", R(0, history)), ("psql", R(0, psql)), ("showmigrations", R(0, plan)),
            ("migrate --check", R(0)), ("pg_dump", base.dump_ok), ("pg_restore -l", R(0, "toc"))]


class RB(base.Base):
    def go(self, argv, rules=None, *, running="3.2.0", changelog=CLEAN_CHANGELOG, fetch_error=None, reads=3,
           fe=True, answer="y", tty=True, registry=None, **_):
        self.urls: list[str] = []

        def fetch(url):
            self.urls.append(url)
            if fetch_error:
                raise fetch_error
            return changelog

        runner = FakeRunner(list(rules if rules is not None else ok_rules()) + host_rules(running, reads, fe))
        with mock.patch.dict(os.environ, {"USER": "tester"}), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = rc.main(argv, runner=runner, registry=registry or FakeRegistry(), backup_root=self.tmp.name,
                           input_fn=lambda _p: answer, is_tty=lambda: tty, which=lambda _n: "/usr/bin/pg_restore",
                           fetch_text=fetch)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code, runner

    def assert_untouched(self, runner):
        for bad in ("pull", "pg_dump", "deploy-rollout.sh deploy", "printf", "psql", "showmigrations"):
            self.assertFalse(runner.find(bad), bad)


class SelectPreviousTests(unittest.TestCase):
    def test_picks_newest_older_ok_line(self):
        rec = rb.select_previous(hist(("3.0.0", None), ("3.1.0", None), ("3.2.0", None)).splitlines(), "3.2.0")
        self.assertEqual(rec["be"], "3.1.0")

    def test_non_ok_results_and_garbage_are_skipped(self):
        lines = hist(("3.0.0", None), ("3.1.0", None, "aborted: backup failed"), ("3.1.1", None, "interrupted"),
                     ("3.1.2", None, "rollout failed (exit 7)"), ("3.2.0", None)).splitlines()
        lines.insert(2, "not json")
        lines.append("[1, 2]")
        self.assertEqual(rb.select_previous(lines, "3.2.0")["be"], "3.0.0")

    def test_repeated_rollback_picks_the_one_before(self):
        # history W ok, X ok, Y ok, rollback to X ok; X runs now: the answer is W, not Y.
        lines = hist(("3.0.0", None), ("3.1.0", None), ("3.2.0", None), ("3.1.0", None)).splitlines()
        self.assertEqual(rb.select_previous(lines, "3.1.0")["be"], "3.0.0")

    def test_no_older_line(self):
        self.assertIsNone(rb.select_previous(hist(("3.2.0", None), ("3.3.0", None)).splitlines(), "3.2.0"))
        self.assertIsNone(rb.select_previous([], "3.2.0"))

    def test_running_unknown(self):
        for running in (None, "latest", "", "main"):
            self.assertIsNone(rb.select_previous(hist(("3.0.0", None)).splitlines(), running), running)

    def test_v_prefix_and_suffix(self):
        lines = hist(("v3.0.0", None), ("v3.1.0-rc1", None)).splitlines()
        self.assertEqual(rb.select_previous(lines, "v3.2.0")["be"], "v3.1.0-rc1")
        self.assertEqual(rb.select_previous(lines, "3.1.0")["be"], "v3.0.0")  # same base: not older
        self.assertEqual(rb.select_previous(hist(("3.10.0", None), ("3.9.0", None)).splitlines(), "3.10.1")["be"],
                         "3.9.0")


class ChangelogParseTests(unittest.TestCase):
    def test_markers_in_range_only(self):
        found = rb.restore_only_between(CHANGELOG, "3.0.0", "3.2.0")
        self.assertEqual(found, [("3.2.0", "the invoice tables were rebuilt"), ("3.1.0", "events were merged")])

    def test_marker_at_or_below_target_is_not_crossed(self):
        self.assertEqual(rb.restore_only_between(CHANGELOG, "3.1.0", "3.2.0"),
                         [("3.2.0", "the invoice tables were rebuilt")])
        self.assertEqual(rb.restore_only_between(CHANGELOG, "3.2.0", "3.2.0"), [])

    def test_unreleased_and_newer_sections_ignored(self):
        self.assertEqual(rb.restore_only_between(CHANGELOG, "3.2.0", "3.2.0"), [])
        self.assertEqual(rb.restore_only_between(CHANGELOG, "3.2.9", "3.3.0"),
                         [("3.3.0", "newer than the running backend")])

    def test_no_sections_raises(self):
        for text in ("", "# Changelog\nnothing here\n", "<html>404</html>"):
            with self.assertRaises(ValueError):
                rb.restore_only_between(text, "3.0.0", "3.2.0")

    def test_marker_must_be_a_list_item_with_bold_label(self):
        text = "## [3.2.0]\nRestore-only: no\n- Restore-only: no\n- **Restore-only:**\n  - **Restore-only:** nested\n"
        self.assertEqual(rb.restore_only_between(text, "3.0.0", "3.2.0"),
                         [("3.2.0", "(no reason given)"), ("3.2.0", "nested")])

    def test_url_uses_running_tag(self):
        self.assertEqual(rb.changelog_url("v3.2.0"), rb.changelog_url("3.2.0"))
        self.assertTrue(rb.changelog_url("3.2.0").endswith("/revel-backend/v3.2.0/CHANGELOG.md"))


class MigrationCompareTests(unittest.TestCase):
    def test_parse_plan(self):
        text = "[X]  core.0001_initial\n[ ]  events.0002_x\nnoise\n[X] core.0003_y  \n"
        self.assertEqual(rb.parse_migration_plan(text),
                         [("core", "0001_initial"), ("events", "0002_x"), ("core", "0003_y")])

    def test_ahead_rows(self):
        image = [("core", "0001_a"), ("core", "0002_b"), ("events", "0001_a")]
        ahead, apps = rb.compare_migrations(["core.0001_a", "core.0003_c", "core.0004_d", "events.0001_a"], image)
        self.assertEqual((ahead, apps), (["core.0003_c", "core.0004_d"], []))

    def test_unknown_app_listed_apart_once(self):
        ahead, apps = rb.compare_migrations(["newapp.0001_a", "newapp.0002_b", "core.0001_a"],
                                            [("core", "0001_a")])
        self.assertEqual((ahead, apps), ([], ["newapp"]))

    def test_names_without_number_are_ignored(self):
        ahead, apps = rb.compare_migrations(["core.initial", "core.0001_a", "junk", ""], [("core", "0001_a")])
        self.assertEqual((ahead, apps), ([], []))
        self.assertEqual(rb.migration_report(["core.0001_a"], [("core", "0001_a")])[1], 0)


class TargetTests(RB):
    def test_target_and_fe_from_history(self):
        code, runner = self.go(["rollback", "--yes"])
        self.assertEqual(code, 0, self.err)
        rec = self.history_record(runner)
        self.assertEqual((rec["be"], rec["fe"]), ("3.1.0", "2.40.0"))
        self.assertIn("Rollback: target from history line 2026-11-02T10:00:00Z", self.out)
        self.assertIn("tail -n 1000 deploy-history.jsonl", " ".join(runner.remote()))

    def test_fe_flag_wins_over_history(self):
        code, runner = self.go(["rollback", "--yes", "--fe", "2.39.0"])
        self.assertEqual((code, self.history_record(runner)["fe"]), (0, "2.39.0"))

    def test_demo_ignores_history_fe(self):
        code, runner = self.go(["rollback", "--demo", "--yes"], fe=False)
        self.assertEqual(code, 0, self.err)
        rec = self.history_record(runner)
        self.assertEqual((rec["be"], rec["fe"], rec["target"]), ("3.1.0", None, "demo"))
        self.assertIn("./deploy-rollout.sh deploy 3.1.0", " ".join(runner.remote()))
        self.assertNotIn("2.40.0", [c for c in runner.remote() if c.startswith("REVEL_SKIP")][0])

    def test_fe_on_demo_refused_before_any_contact(self):
        reg = FakeRegistry()
        code, runner = self.go(["rollback", "--demo", "--fe", "2.40.0", "--yes"], registry=reg)
        self.assertEqual(code, 2)
        self.assertEqual((runner.calls, reg.asked), ([], []))
        self.assertIn("cannot pin the frontend", self.err)

    def test_be_flag_skips_history(self):
        code, runner = self.go(["rollback", "--be", "v3.0.0", "--yes"])
        self.assertEqual(code, 0, self.err)
        self.assertFalse(runner.find("tail"))
        self.assertIn("Rollback: target from --be", self.out)
        self.assertEqual(self.history_record(runner)["fe"], None)

    def test_no_earlier_deploy_refused(self):
        code, runner = self.go(["rollback", "--yes"], rules=ok_rules(history=hist(("3.2.0", None))))
        self.assertEqual(code, 2)
        self.assertIn("No earlier successful deploy in the history; give --be.", self.err)
        self.assert_untouched(runner)

    def test_missing_history_file_refused(self):
        code, _ = self.go(["rollback", "--yes"], rules=[("tail", R(3))])
        self.assertEqual((code, "give --be" in self.err), (2, True))

    def test_unreadable_history_is_an_error(self):
        code, _ = self.go(["rollback", "--yes"], rules=[("tail", R(255, "", "ssh: timeout"))])
        self.assertEqual((code, "timeout" in self.err), (1, True))

    def test_running_unknown_needs_be(self):
        code, _ = self.go(["rollback", "--yes", "--force"], running="latest")
        self.assertEqual((code, "running backend version is unknown" in self.err), (2, True))
        self.assertIn("Give --be", self.err)
        self.assertNotIn("No earlier successful deploy", self.err)

    def test_registry_missing_tag_refused(self):
        code, runner = self.go(["rollback", "--yes"], registry=FakeRegistry(missing={"3.1.0"}))
        self.assertEqual((code, "Tag not found" in self.err), (2, True))
        self.assert_untouched(runner)


class OrderTests(RB):
    def test_not_older_refused(self):
        for be in ("3.2.0", "3.3.0"):
            code, runner = self.go(["rollback", "--be", be, "--yes"])
            self.assertEqual(code, 2, be)
            self.assertIn(f"{be} is not older than the running backend 3.2.0: use deploy.", self.err)
            self.assert_untouched(runner)

    def test_force_passes_and_still_backs_up(self):
        code, runner = self.go(["rollback", "--be", "3.3.0", "--yes", "--force"])
        self.assertEqual(code, 0, self.err)
        self.assertTrue(runner.find("pg_dump"))
        rec = self.history_record(runner)
        self.assertEqual((rec["rollback"], rec["forced"], rec["kind"]), (False, True, "rollback"))

    def test_unknown_order_refused_without_force(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--yes"], running="latest")
        self.assertEqual(code, 2)
        self.assertIn("Cannot tell if 3.0.0 is older than the running backend (", self.err)
        self.assertIn("Use --force to roll back anyway.", self.err)
        self.assert_untouched(runner)

    def test_unknown_order_with_force_skips_restore_only_check(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--yes", "--force"], running="latest")
        self.assertEqual(code, 0, self.err)
        self.assertIn("WARNING: restore-only check skipped: running version unknown.", self.out)
        self.assertEqual(self.urls, [])
        rec = self.history_record(runner)
        self.assertEqual((rec["rollback"], rec["restore_only"]), ("unknown", None))


class RestoreOnlyTests(RB):
    def test_marker_in_range_refuses_before_any_change(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--yes"], changelog=CHANGELOG)
        self.assertEqual(code, 1)
        self.assertIn("3.2.0: the invoice tables were rebuilt", self.err)
        self.assertIn("3.1.0: events were merged", self.err)
        self.assertNotIn("not crossed", self.err)
        self.assertIn("Restore a dump", self.err)
        self.assert_untouched(runner)

    def test_marker_only_at_or_below_target_is_fine(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CHANGELOG.replace(
            "the invoice tables were rebuilt", "x").replace("- **Restore-only:** x\n", ""))
        self.assertEqual(code, 0, self.err)
        self.assertEqual(self.history_record(runner)["restore_only"], [])
        self.assertIn("Restore-only releases: none", self.out)

    def test_url_uses_the_running_version(self):
        self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG, running="3.2.0")
        self.assertEqual(self.urls, ["https://raw.githubusercontent.com/letsrevel/revel-backend/v3.2.0/CHANGELOG.md"])

    def test_force_warns_lists_and_goes_on(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--yes", "--force"], changelog=CHANGELOG)
        self.assertEqual(code, 0, self.err)
        self.assertIn("WARNING", self.out)
        self.assertIn("3.2.0: the invoice tables were rebuilt", self.out)
        self.assertEqual(self.history_record(runner)["restore_only"], ["3.2.0", "3.1.0"])
        self.assertIn("Restore-only releases: 3.2.0, 3.1.0", self.out)

    def test_fetch_failure_refuses(self):
        for err in (urllib.error.URLError("down"), OSError("x"), ValueError("x")):
            code, runner = self.go(["rollback", "--be", "3.0.0", "--yes"], fetch_error=err)
            self.assertEqual(code, 1, err)
            self.assertIn("Cannot read the backend CHANGELOG for v3.2.0: cannot check restore-only releases. "
                          "Use --force to roll back anyway.", self.err)
            self.assert_untouched(runner)

    def test_changelog_without_sections_refuses(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--yes"], changelog="404: Not Found")
        self.assertEqual(code, 1)
        self.assertIn("Cannot read the backend CHANGELOG", self.err)
        self.assert_untouched(runner)

    def test_fetch_failure_with_force_goes_on(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--yes", "--force"],
                               fetch_error=urllib.error.URLError("down"))
        self.assertEqual(code, 0, self.err)
        self.assertIn("WARNING: Cannot read the backend CHANGELOG", self.out)
        self.assertIsNone(self.history_record(runner)["restore_only"])

    def test_check_is_part_of_the_dry_run(self):
        code, runner = self.go(["rollback", "--be", "3.0.0", "--dry-run"], changelog=CHANGELOG)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.urls), 1)


class DryRunTests(RB):
    def test_only_read_only_remote_commands(self):
        code, runner = self.go(["rollback", "--dry-run"], changelog=CLEAN_CHANGELOG)
        self.assertEqual(code, 0, self.err)
        self.assertTrue(runner.remote())
        for cmd in runner.remote():
            self.assertTrue(cmd.startswith(READ_ONLY), cmd)
        self.assert_untouched(runner)
        self.assertIn("migration check: skipped in dry-run", self.out)
        self.assertIn("Dry run: nothing changed.", self.out)
        self.assertIn("Post-deploy tasks: skipped on rollback (REVEL_SKIP_POST_DEPLOY=1)", self.out)
        self.assertIn("Migrations are never reversed.", self.out)
        self.assertIn("Restore-only releases: none", self.out)
        self.assertIn("3.2.0 -> 3.1.0", self.out)
        self.assertEqual(self.dumps(), [])


class PromptOrderTests(RB):
    def test_pull_and_migration_check_happen_before_the_prompt(self):
        code, runner = self.go(["rollback", "--be", "3.1.0"], changelog=CLEAN_CHANGELOG, answer="n")
        self.assertEqual(code, 1)
        self.assertIn("Aborted.", self.err)
        self.assertTrue(runner.find("REVEL_TAG=3.1.0 docker compose pull web"))
        self.assertTrue(runner.find("showmigrations --plan"))
        self.assertTrue(runner.find("psql"))
        for bad in ("pg_dump", "./deploy-rollout.sh deploy", "printf"):
            self.assertFalse(runner.find(bad), bad)

    def test_prompt_text_and_no_tty_message(self):
        code, _ = self.go(["rollback", "--be", "3.1.0"], tty=False)
        self.assertEqual(code, 2)
        self.assertIn("Use --yes to roll back without a prompt.", self.err)

    def test_pull_failure_no_rollout_no_history(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG,
                               rules=[("docker compose pull", R(1))] + ok_rules())
        self.assertEqual(code, 1)
        self.assertIn("Pull of the backend image failed", self.err)
        for bad in ("pg_dump", "./deploy-rollout.sh deploy", "printf", "psql"):
            self.assertFalse(runner.find(bad), bad)


class UnknownMigrationTests(RB):
    def run_it(self, **rules_kw):
        return self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG, rules=ok_rules(**rules_kw))

    def test_ahead_rows_are_listed_and_counted(self):
        code, runner = self.run_it(psql=PSQL_OK + "core.0003_new\ncore.0004_newer\n")
        self.assertEqual(code, 0, self.err)
        self.assertIn("WARNING: the database has migrations the target image does not know:", self.out)
        self.assertIn("  core.0003_new", self.out)
        self.assertIn("  core.0004_newer", self.out)
        self.assertEqual(self.history_record(runner)["unknown_migrations"], 2)

    def test_new_app_listed_apart(self):
        code, runner = self.run_it(psql=PSQL_OK + "shiny.0001_initial\n")
        self.assertEqual(code, 0, self.err)
        self.assertIn("Apps in the database that the target image does not have", self.out)
        self.assertIn("  shiny", self.out)
        self.assertNotIn("  shiny.0001", self.out)
        self.assertEqual(self.history_record(runner)["unknown_migrations"], 1)

    def test_all_known(self):
        code, runner = self.run_it()
        self.assertIn("Database migrations: none newer than the latest migration of each app in the target image.", self.out)
        others = [ln for ln in self.out.splitlines()  # the unlabelled-image compat warnings are expected
                  if "WARNING" in ln and not re.search(r"image \S+ has no \S+ label", ln)]
        self.assertEqual(others, [])
        self.assertEqual(self.history_record(runner)["unknown_migrations"], 0)

    def test_psql_failure_says_cannot_tell_and_goes_on(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG,
                               rules=[("psql", R(2, "", "FATAL: no such database"))] + ok_rules())
        self.assertEqual(code, 0, self.err)
        self.assertIn("Cannot tell if the database has migrations the target image does not know", self.out)
        self.assertIn("no such database", self.out)
        self.assertEqual(self.history_record(runner)["unknown_migrations"], "unknown")
        self.assertTrue(runner.find("./deploy-rollout.sh deploy"))

    def test_empty_output_and_image_failure_say_cannot_tell(self):
        for rules in ([("psql", R(0, ""))], [("showmigrations", R(1, "", "boom"))], [("showmigrations", R(0, "junk"))]):
            code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG,
                                   rules=rules + ok_rules())
            self.assertEqual(code, 0, self.err)
            for dump in self.dumps():
                dump.unlink()
            self.assertIn("Cannot tell if the database has", self.out)
            self.assertEqual(self.history_record(runner)["unknown_migrations"], "unknown")

    def test_psql_command_expands_vars_inside_container_and_never_migrates_down(self):
        _, runner = self.run_it()
        cmd = [c for c in runner.remote() if "psql" in c][0]
        self.assertTrue(cmd.startswith("docker exec revel_postgres sh -c 'psql -U \"$POSTGRES_USER\" "), cmd)
        self.assertIn('-d "$POSTGRES_DB" -Atc "SELECT app || chr(46) || name FROM django_migrations"\'', cmd)
        for c in runner.remote():
            self.assertNotRegex(c, r"manage\.py migrate (?!--)")


class SuccessTests(RB):
    def test_full_rollback(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG)
        self.assertEqual(code, 0, self.err)
        self.assertEqual(len(self.dumps()), 1)
        remote = runner.remote()
        self.assertEqual([c for c in remote if "./deploy-rollout.sh deploy" in c],
                         ["REVEL_SKIP_POST_DEPLOY=1 ./deploy-rollout.sh deploy 3.1.0"])
        self.assertLess(next(i for i, c in enumerate(runner.calls) if "pg_dump" in " ".join(c)),
                        next(i for i, c in enumerate(runner.calls) if "./deploy-rollout.sh deploy" in " ".join(c)))
        rec = self.history_record(runner)
        self.assertEqual((rec["kind"], rec["forced"], rec["restore_only"], rec["unknown_migrations"]),
                         ("rollback", False, [], 0))
        self.assertEqual((rec["be"], rec["rollback"], rec["result"], rec["previous_be"], rec["backup"] is not None),
                         ("3.1.0", True, "ok", "3.2.0", True))
        self.assertIn("Rollback result: ok", self.out)

    def test_rollout_argv_with_fe(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--fe", "2.40.0", "--yes"], changelog=CLEAN_CHANGELOG)
        self.assertEqual(code, 0, self.err)
        self.assertIn("REVEL_SKIP_POST_DEPLOY=1 ./deploy-rollout.sh deploy 3.1.0 2.40.0", runner.remote())

    def test_interrupted_hint_shows_the_same_command(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG,
                               rules=[("./deploy-rollout.sh deploy", R(255))] + ok_rules())
        self.assertEqual(code, 255)
        self.assertIn("REVEL_SKIP_POST_DEPLOY=1 ./deploy-rollout.sh deploy 3.1.0", self.err)
        self.assertEqual(self.history_record(runner)["result"], "interrupted")

    def test_backup_failure_aborts(self):
        code, runner = self.go(["rollback", "--be", "3.1.0", "--yes"], changelog=CLEAN_CHANGELOG,
                               rules=[("pg_dump", R(1))] + ok_rules())
        self.assertEqual(code, 1)
        self.assertEqual(self.history_record(runner)["result"], "aborted: backup failed")
        self.assertFalse(runner.find("./deploy-rollout.sh deploy"))

    def test_deploy_history_line_has_kind_deploy_and_plain_rollout(self):
        runner = FakeRunner([("migrate --check", R(0))] + base.status_rules())
        with mock.patch.dict(os.environ, {"USER": "tester"}), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = rc.main(["deploy", "--be", "3.2.0", "--yes"], runner=runner, registry=FakeRegistry(),
                           backup_root=self.tmp.name, is_tty=lambda: True)
        self.assertEqual(code, 0)
        self.assertEqual(self.history_record(runner)["kind"], "deploy")
        self.assertIn("./deploy-rollout.sh deploy 3.2.0", runner.remote())
        self.assertFalse(runner.find("REVEL_SKIP_POST_DEPLOY"))
        self.assertIs(self.history_record(runner)["forced"], False)

    def test_history_table_shows_kind(self):
        line = json.dumps({"time": "t", "who": "me", "kind": "rollback", "be": "3.1.0", "result": "ok"})
        code, _ = self.go(["history"], rules=[("tail", R(0, line))])
        self.assertEqual(code, 0)
        self.assertEqual(self.out.splitlines()[1].split()[:4], ["t", "me", "rollback", "3.1.0"])


class ReviewFixTests(RB):
    """Fixes from the self-review: plan text, host-script probe, bad history values."""

    def test_old_host_script_says_post_deploy_will_run(self):
        rules = [("grep -qF 'REVEL_SKIP_POST_DEPLOY'", R(1))] + ok_rules()
        code, runner = self.go(["rollback", "--dry-run"], rules)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Post-deploy tasks: WILL RUN", self.out)
        self.assertNotIn("skipped on rollback", self.out)

    def test_probe_runs_on_the_host(self):
        _, runner = self.go(["rollback", "--dry-run"])
        self.assertIn("grep -qF 'REVEL_SKIP_POST_DEPLOY' deploy-rollout.sh", runner.remote())

    def test_rollback_plan_says_backup_always(self):
        self.go(["rollback", "--dry-run"])
        self.assertIn("Backup: always taken first.", self.out)
        self.assertNotIn("a backup runs first if any are pending", self.out)
        self.assertEqual(self.out.count("Rollback:"), 1)

    def test_deploy_to_older_target_refused_without_force(self):
        for extra in ([], ["--dry-run"]):
            code, runner = self.go(["deploy", "--be", "3.1.0", "--yes", *extra])
            self.assertEqual(code, 2)
            self.assertIn("this is a downgrade: use `revelctl rollback --be 3.1.0`", self.err)
            self.assertIn("Use --force to deploy anyway.", self.err)
            self.assert_untouched(runner)
            self.assertFalse(runner.find("deploy-rollout"))

    def test_deploy_unknown_order_not_refused(self):
        code, _ = self.go(["deploy", "--be", "3.1.0", "--dry-run"], running="latest")
        self.assertEqual(code, 0, self.err)
        self.assertIn("Version order unknown", self.out)

    def test_deploy_to_older_target_points_to_rollback(self):
        code, _ = self.go(["deploy", "--be", "3.1.0", "--dry-run", "--force"])
        self.assertEqual(code, 0, self.err)
        self.assertIn("WARNING:", self.out)
        self.assertIn("Going on because of --force.", self.out)
        self.assertIn("'revelctl rollback' also checks restore-only releases", self.out)
        self.assertIn("a backup runs first if any are pending", self.out)

    def test_bad_fe_value_in_history_is_a_clean_error(self):
        bad = json.dumps({"time": "t1", "be": "3.1.0", "fe": 7, "result": "ok"}) + "\n"
        code, runner = self.go(["rollback", "--yes"], ok_rules(history=bad))
        self.assertEqual(code, 2)
        self.assertIn("bad 'fe' value", self.err)
        self.assert_untouched(runner)


class GeneralistFixTests(RB):
    """Fixes from the generalist review."""

    def test_forced_roll_forward_runs_post_deploy(self):
        code, runner = self.go(["rollback", "--be", "3.3.0", "--force", "--yes"])
        self.assertEqual(code, 0, self.err)
        self.assertIn("./deploy-rollout.sh deploy 3.3.0", runner.remote())
        self.assertFalse(runner.find("REVEL_SKIP_POST_DEPLOY=1"))
        self.assertIn("Post-deploy tasks: run (the target is not older", self.out)
        self.assertEqual(len(self.dumps()), 1)  # a rollback still backs up

    def test_fe_falls_back_to_previous_fe_of_the_line(self):
        lines = "\n".join(json.dumps(r) for r in [
            {"time": "t1", "be": "3.1.0", "fe": None, "previous_fe": "2.40.0", "result": "ok"},
            {"time": "t2", "be": "3.2.0", "fe": "2.41.0", "previous_fe": "2.40.0", "result": "ok"}]) + "\n"
        code, runner = self.go(["rollback", "--yes"], ok_rules(history=lines))
        self.assertEqual(code, 0, self.err)
        self.assertEqual(self.history_record(runner)["fe"], "2.40.0")

    def test_fe_latest_pin_is_not_pinned(self):
        lines = json.dumps({"time": "t1", "be": "3.1.0", "fe": None, "previous_fe": "latest", "result": "ok"}) + "\n"
        code, runner = self.go(["rollback", "--yes"], ok_rules(history=lines))
        self.assertEqual(code, 0, self.err)
        self.assertIsNone(self.history_record(runner)["fe"])

    def test_truncated_changelog_fails_closed(self):
        import http.client
        code, runner = self.go(["rollback", "--yes"], fetch_error=http.client.IncompleteRead(b"x"))
        self.assertEqual(code, 1)
        self.assertIn("Cannot read the backend CHANGELOG", self.err)
        self.assert_untouched(runner)

    def test_no_tty_refused_before_the_pull(self):
        code, runner = self.go(["rollback"], tty=False)
        self.assertEqual(code, 2)
        self.assertIn("No terminal to confirm on", self.err)
        self.assert_untouched(runner)


class DeltaReviewTests(RB):
    """Fixes from the generalist delta review (052a3a2..09e6482)."""

    def test_probe_error_is_not_an_old_script(self):
        for rc in (2, 255):
            rules = [("grep -qF 'REVEL_SKIP_POST_DEPLOY'", R(rc, "", "boom"))] + ok_rules()
            code, runner = self.go(["rollback", "--yes"], rules)
            self.assertEqual(code, 1)
            self.assertIn(f"Cannot read deploy-rollout.sh on the host (exit {rc}): boom", self.err)
            self.assertNotIn("WILL RUN", self.out)
            self.assert_untouched(runner)

    def test_fe_pin_probe_error_is_an_error(self):
        rules = [("grep -qF 'frontend_tag'", R(255, "", "ssh down"))] + ok_rules()
        code, runner = self.go(["rollback", "--be", "3.1.0", "--fe", "2.40.0", "--yes"], rules)
        self.assertEqual(code, 1)
        self.assertIn("Cannot read deploy-rollout.sh on the host (exit 255)", self.err)
        self.assert_untouched(runner)

    def test_old_fe_script_message_names_backend_only_path(self):
        rules = [("grep -qF 'frontend_tag'", R(1))] + ok_rules()
        code, _ = self.go(["rollback", "--yes"], rules)
        self.assertEqual(code, 2)
        self.assertIn("roll back the backend only with --be and without --fe", self.err)

    def test_unknown_order_plan_says_how_to_run_tasks(self):
        code, runner = self.go(["rollback", "--be", "3.3.0", "--force", "--yes"], running="latest")
        self.assertEqual(code, 0, self.err)
        self.assertIn("The version order is unknown: if the target is newer, run them by hand", self.out)
        self.assertTrue(runner.find("REVEL_SKIP_POST_DEPLOY=1 ./deploy-rollout.sh deploy 3.3.0"))
        self.assertEqual(self.history_record(runner)["post_deploy"], "skipped")

    def test_fe_latest_flag_without_be_is_refused(self):
        code, runner = self.go(["rollback", "--fe", "latest", "--yes"])
        self.assertEqual(code, 2)
        self.assertIn("latest", self.err)
        self.assert_untouched(runner)

    def test_history_records_post_deploy(self):
        _, runner = self.go(["rollback", "--yes"])
        self.assertEqual(self.history_record(runner)["post_deploy"], "skipped")
        rules = [("grep -qF 'REVEL_SKIP_POST_DEPLOY'", R(1))] + ok_rules()
        _, runner = self.go(["rollback", "--yes"], rules)
        self.assertEqual(self.history_record(runner)["post_deploy"], "run")


if __name__ == "__main__":
    unittest.main()
