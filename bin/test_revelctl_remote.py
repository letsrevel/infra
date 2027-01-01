"""A lost connection during the rollout (infra#128). No ssh, docker or network.

    python3 -m unittest bin/test_revelctl_remote.py

FlowTests fake the runner. ShellTests run the host scripts with `sh` in a temp dir, with a stand-in
for the rollout. Where `flock` or `setsid` are missing (macOS), Python shims take their place.
"""
from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import revelctl_remote as remote  # noqa: E402
from test_revelctl import Base, R, dump_ok, ps_json, status_rules  # noqa: E402

DEPLOY = ["deploy", "--be", "3.2.0", "--yes"]
LOST = R(255)


def stops(argv, fh):
    raise KeyboardInterrupt


class FlowTests(Base):
    def deploy(self, *rules):
        code, runner = self.go(DEPLOY, extra=[("migrate --check", R(0)), *rules])
        return code, runner, self.history_record(runner)["result"]

    def launches(self, runner):
        return len(runner.find("rollout-launch"))

    def test_lost_during_the_rollout_follows_again_and_gets_the_result(self):
        code, runner, result = self.deploy(("rollout-launch", LOST), ("rollout-follow", [LOST, LOST, R(0)]),
                                           ("rollout-state", R(0, "rc 0\n")))
        self.assertEqual((code, result), (0, "ok"), self.err)
        self.assertEqual(self.launches(runner), 1)
        self.assertEqual(len(runner.find("rollout-follow")), 3)
        self.assertTrue(runner.find("docker image ls"), "the prune must run after a recovered deploy")

    def test_lost_after_the_end_records_the_real_failure(self):
        code, runner, result = self.deploy(("rollout-launch", LOST), ("rollout-state", R(0, "rc 3\n")))
        self.assertEqual((code, result), (3, "rollout failed (exit 3)"), self.err)
        self.assertEqual(self.launches(runner), 1)
        self.assertFalse(runner.find("docker image ls"))

    def test_lost_before_the_start_is_unknown_after_several_looks(self):
        code, runner, result = self.deploy(("rollout-launch", LOST), ("rollout-state", R(0, "nolog\n")))
        self.assertEqual((code, result), (255, "unknown"))
        self.assertEqual(len(runner.find("rollout-state")), remote.UNCLEAR_TRIES)
        self.assertEqual(self.launches(runner), 1)

    def test_a_late_start_is_still_found(self):
        code, _, result = self.deploy(("rollout-launch", LOST),
                                      ("rollout-state", [R(0, "nolog\n"), R(0, "starting\n"), R(0, "rc 0\n")]))
        self.assertEqual((code, result), (0, "ok"), self.err)

    def test_no_connection_at_all_is_interrupted(self):
        code, runner, result = self.deploy(("rollout-", LOST))
        self.assertEqual((code, result), (255, "interrupted"))
        self.assertEqual(self.launches(runner), 1)
        self.assertEqual(len(runner.find("rollout-follow")), remote.LOST_TRIES)
        self.assertIn("only when it prints `free`", self.err)
        self.assertIn("mixed versions", self.err)
        self.assertIn("revelctl status", self.err)
        self.assertRegex(self.err, r"cat rollout-logs/\S+\.log")
        self.assertFalse(runner.find("docker image ls"))

    def test_a_rollout_that_still_runs_or_an_unread_state_is_not_a_result(self):
        for first in (R(0, "running\n"), R(255), R(1)):
            with self.subTest(first=first):
                code, runner, result = self.deploy(("rollout-state", [first, R(0, "rc 0\n")]))
                self.assertEqual((code, result), (0, "ok"), self.err)
                self.assertEqual(self.launches(runner), 1)

    def test_the_limit_counts_tries_in_a_row(self):
        drops = [R(255), R(0, "running\n")] * (remote.LOST_TRIES + 5)
        code, _, result = self.deploy(("rollout-state", [*drops, R(0, "rc 0\n")]))
        self.assertEqual((code, result), (0, "ok"), self.err)

    def test_a_known_result_is_kept_at_the_limit_of_drops(self):
        code, runner, result = self.deploy(("rollout-launch", LOST), ("rollout-follow", LOST),
                                           ("rollout-state", R(0, "rc 0\n")))
        self.assertEqual((code, result), (0, "ok"), self.err)
        self.assertEqual(len(runner.find("rollout-follow")), remote.MAX_DROPS)

    def test_a_dropped_follow_shows_the_log_of_a_dead_rollout(self):
        code, runner, result = self.deploy(("rollout-launch", LOST), ("rollout-state", R(0, "gone\n")))
        self.assertEqual((code, result), (255, "unknown"))
        self.assertEqual(len(runner.find("rollout-follow")), 1)

    def test_ctrl_c_during_the_history_retries_prints_the_line(self):
        self.go(DEPLOY, extra=[("migrate --check", R(0)), ("grep -qxF", stops),
                               (">> deploy-history.jsonl", R(255))])
        self.assertIn("by hand", self.err)

    def test_ctrl_c_during_the_history_write_skips_the_prune(self):
        code, runner = self.go(DEPLOY, extra=[("migrate --check", R(0)), (">> deploy-history.jsonl", stops)])
        self.assertEqual(code, 0, self.err)
        self.assertIn("Check that the line is not in the file", self.err)
        self.assertFalse(runner.find("docker image ls"))

    def test_ctrl_c_while_reading_the_images_still_writes_the_history(self):
        launched: list[int] = []

        def launch(argv, fh):
            launched.append(1)
            return R(0)

        def ps(argv, fh):
            if launched:
                raise KeyboardInterrupt
            return R(0, ps_json())

        code, runner, result = self.deploy(("rollout-launch", launch), ("docker compose ps", ps))
        self.assertEqual((code, result), (0, "ok"), self.err)
        self.assertIn("image prune skipped", self.err)
        self.assertFalse(runner.find("docker image ls"))

    def test_ctrl_c_on_a_dead_rollout_is_unknown_and_not_still_running(self):
        code, _, result = self.deploy(("rollout-launch", stops), ("rollout-stop", R(0, "gone\n")))
        self.assertEqual((code, result), (130, "unknown"), self.err)
        self.assertNotIn("still run", self.err)
        self.assertIn("only when it prints `free`", self.err)

    def test_ctrl_c_after_the_end_records_the_real_result(self):
        for state, want in (("rc 0", (0, "ok")), ("rc 3", (3, "rollout failed (exit 3)")),
                            ("rc busy", (1, "aborted: rollout already running"))):
            with self.subTest(state=state):
                code, runner, result = self.deploy(("rollout-launch", stops), ("rollout-stop", R(0, "ended\n")),
                                              ("rollout-state", R(0, state + "\n")))
                self.assertEqual((code, result), want, self.err)
                self.assertFalse(runner.find("docker image ls"), "no prune after Ctrl-C")

    def test_the_history_line_is_written_again_after_a_lost_connection(self):
        code, runner = self.go(DEPLOY, extra=[("migrate --check", R(0)), ("grep -qxF", R(0)),
                                              (">> deploy-history.jsonl", R(255))])
        self.assertEqual(code, 0, self.err)
        (retry,) = runner.find("grep -qxF")
        self.assertIn("cd infra && { grep -qxF", retry[-1])
        self.assertNotIn("by hand", self.err)

    def test_a_history_line_that_cannot_be_written_is_printed(self):
        self.go(DEPLOY, extra=[("migrate --check", R(0)), (">> deploy-history.jsonl", R(255))])
        self.assertRegex(self.err, r'by hand:\n\{.*"result":"ok"')

    def test_a_process_that_died_without_a_result_is_unknown(self):
        code, _, result = self.deploy(("rollout-state", R(0, "gone\n")))
        self.assertEqual((code, result), (255, "unknown"))
        self.assertIn("gives no result", self.err)
        self.assertNotIn("or still run", self.err)

    def test_busy_host_is_not_a_rollout(self):
        code, runner, result = self.deploy(("rollout-state", R(0, "rc busy\n")))
        self.assertEqual((code, result), (1, "aborted: rollout already running"))
        self.assertFalse(runner.find("docker image ls"))

    def test_ctrl_c_stops_the_rollout_and_says_what_happened(self):
        for answer, text in ((R(0, "stopped\n"), "stopped."), (R(0, "running\n"), "is still running, log:"),
                             (R(255), "is still running, log:"), (R(0, "unknown\n"), "is still running, log:")):
            with self.subTest(answer=answer):
                code, runner, result = self.deploy(("rollout-launch", stops), ("rollout-stop", answer))
                self.assertEqual((code, result), (130, "interrupted"))
                self.assertIn(f"The rollout on the host {text}", self.err)
                self.assertEqual("or still run" in self.err, "still running" in text)
                self.assertEqual(len(runner.find("rollout-stop")), 1)

    def test_ctrl_c_while_reconnecting_also_stops_the_rollout(self):
        code, runner, _ = self.deploy(("rollout-launch", LOST), ("rollout-follow", stops),
                                      ("rollout-stop", R(0, "stopped\n")))
        self.assertEqual(code, 130)
        self.assertEqual(len(runner.find("rollout-stop")), 1)

    def test_backup_streams_wait_longer_than_the_other_calls(self):
        _, runner = self.go(DEPLOY, rules=[("migrate --check", R(1)), ("migrate --plan", R(0, "x")),
                                           ("pg_dump", dump_ok), ("pg_restore -l", R(0, "toc")), *status_rules(reads=3)])
        self.assertIn("ServerAliveCountMax=20", runner.find("pg_dump")[0])
        self.assertIn("ServerAliveCountMax=4", runner.find("rollout-launch")[0])


# fd 9 is inherited from the shell, so the lock stays with it after the shim ends.
FLOCK_SHIM = """import fcntl, sys
try:
    fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
"""
SETSID_SHIM = """import os, sys
os.setsid()
os.execvp(sys.argv[1], sys.argv[1:])
"""


class ShellTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        shims = self.dir / "shims"
        shims.mkdir()
        for name, body in (("flock", FLOCK_SHIM), ("setsid", SETSID_SHIM)):
            if not shutil.which(name):
                (shims / name).write_text(f"#!{sys.executable}\n{body}")
                (shims / name).chmod(0o755)
        self.env = dict(os.environ, PATH=f"{shims}{os.pathsep}{os.environ['PATH']}")
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in self.dir.glob("rollout-logs/*.pid"):
            try:
                os.killpg(int(pid.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def sh(self, script):
        return subprocess.run(["sh", "-c", script], cwd=self.dir, env=self.env, capture_output=True,
                              text=True, timeout=60)

    def start(self, cmd, run_id="r1"):
        """The launch call as its own process, as over ssh."""
        return self.start_script(remote.launch_script(cmd, run_id))

    def start_script(self, script):
        proc = subprocess.Popen(["sh", "-c", script], cwd=self.dir, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        self.addCleanup(proc.communicate)
        self.addCleanup(proc.kill)
        return proc

    def wait_for(self, name, timeout=20):
        end = time.time() + timeout
        while not (self.dir / name).exists():
            self.assertLess(time.time(), end, f"{name} did not appear")
            time.sleep(0.1)

    def state(self, run_id="r1"):
        return self.sh(remote.state_script(run_id)).stdout.strip()

    def test_output_exit_code_and_log_mode(self):
        res = self.sh(remote.launch_script("REVEL_SKIP_POST_DEPLOY=1 sh -c 'echo skip=$REVEL_SKIP_POST_DEPLOY; "
                                           "echo err >&2; exit 3'", "r1"))
        self.assertEqual(res.stdout, "skip=1\nerr\n", res.stderr)
        self.assertEqual(self.state(), "rc 3")
        self.assertEqual(stat.S_IMODE((self.dir / "rollout-logs/r1.log").stat().st_mode), 0o600)

    def test_the_rollout_survives_a_lost_follower_and_the_log_is_read_again(self):
        follower = self.start("echo first; while [ ! -f go ]; do sleep 0.1; done; echo last; touch done")
        self.wait_for("rollout-logs/r1.pid")
        os.killpg(follower.pid, signal.SIGKILL)  # the connection drops
        follower.wait()
        self.assertEqual(self.state(), "running")
        (self.dir / "go").touch()
        res = self.sh(remote.follow_script("r1"))
        self.assertEqual(res.stdout, "first\nlast\n", res.stderr)
        self.assertTrue((self.dir / "done").exists())
        self.assertEqual(self.state(), "rc 0")

    def test_a_second_rollout_does_not_start(self):
        self.start("while [ ! -f go ]; do sleep 0.1; done")
        self.wait_for("rollout-logs/r1.pid")
        self.sh(remote.launch_script("touch second", "r2"))
        self.assertEqual(self.state("r2"), "rc busy")
        self.assertFalse((self.dir / "second").exists())
        (self.dir / "go").touch()

    def test_the_lock_is_free_after_the_end_while_a_child_stays_alive(self):
        self.sh(remote.launch_script("sleep 30 >/dev/null 2>&1 & echo ok", "r1"))
        self.assertEqual(self.state(), "rc 0")
        self.sh(remote.launch_script("touch second", "r2"))
        self.assertEqual(self.state("r2"), "rc 0")
        self.assertTrue((self.dir / "second").exists())

    def test_the_pid_file_appears_complete(self):
        shim = self.dir / "shims/mv"
        shim.write_text(f'#!/bin/sh\necho "$2" >>moves\nexec {shutil.which("mv")} "$@"\n')
        shim.chmod(0o755)
        self.sh(remote.launch_script("true", "r1"))
        self.assertIn("rollout-logs/r1.pid", (self.dir / "moves").read_text().split())

    def test_stop_ends_the_group_and_says_so(self):
        self.start("echo up; touch up; sleep 30")
        self.wait_for("up")
        group = int((self.dir / "rollout-logs/r1.pid").read_text())
        self.assertEqual(self.sh(remote.stop_script("r1")).stdout.strip(), "stopped")
        with self.assertRaises(ProcessLookupError):
            os.killpg(group, 0)
        self.assertRegex(self.state(), r"^rc \d+$")
        self.assertEqual(self.sh(remote.stop_script("r1")).stdout.strip(), "ended")

    def test_stop_says_running_when_the_rollout_ignores_term(self):
        self.start("trap '' TERM; touch up; while [ ! -f go ]; do sleep 0.1; done")
        self.wait_for("up")
        script = remote.stop_script("r1").replace(f"-lt {remote.STOP_WAIT}", "-lt 1")
        self.assertEqual(self.sh(script).stdout.strip(), "running")
        self.assertEqual(self.state(), "running")
        (self.dir / "go").touch()

    def test_a_killed_process_has_no_result_and_the_follower_ends(self):
        follower = self.start("touch up; sleep 30")
        self.wait_for("up")
        os.killpg(int((self.dir / "rollout-logs/r1.pid").read_text()), signal.SIGKILL)  # reboot, OOM
        follower.communicate(timeout=20)
        self.assertEqual(self.state(), "gone")

    def test_run_rollout_against_a_real_shell_after_a_lost_connection(self):
        calls = []

        def run(script, stream=False):
            calls.append(script)
            if len(calls) == 1:  # the launch reaches the host, then the connection drops
                self.start_script(script)
                self.wait_for("rollout-logs/r1.pid")
                return R(255)
            res = self.sh(script)
            return R(res.returncode, res.stdout)

        got = remote.run_rollout(run, "sleep 1; echo x >>ran; exit 4", "r1", lambda _s: None, lambda _m: None)
        self.assertEqual(got, ("done", 4))
        self.assertEqual((self.dir / "ran").read_text(), "x\n")

    def test_states_before_any_process(self):
        self.assertEqual(self.state(), "nolog")
        (self.dir / "rollout-logs").mkdir()
        (self.dir / "rollout-logs/r1.log").touch()
        self.assertEqual(self.state(), "starting")

    def test_stop_before_the_start_is_not_called_stopped(self):
        (self.dir / "rollout-logs").mkdir()
        (self.dir / "rollout-logs/r1.log").touch()
        script = remote.stop_script("r1").replace(f"-lt {remote.START_WAIT}", "-lt 1")
        self.assertEqual(self.sh(script).stdout.strip(), "unknown")

    def test_a_pid_from_before_a_reboot_is_not_alive(self):
        logs = self.dir / "rollout-logs"
        logs.mkdir()
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)  # has the pid of the old rollout
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        (logs / "r1.log").touch()
        (logs / "r1.pid").write_text(str(other.pid))
        (logs / "r1.boot").write_text("the-boot-before\n")
        self.assertEqual(self.state(), "gone")
        self.assertEqual(self.sh(remote.stop_script("r1")).stdout.strip(), "gone")
        self.assertIsNone(other.poll())

    def old_logs(self):
        logs = self.dir / "rollout-logs"
        logs.mkdir()
        for i in range(15):
            for ext in ("log", "rc"):
                (logs / f"old{i:02}.{ext}").touch()
                os.utime(logs / f"old{i:02}.{ext}", (1000 + i, 1000 + i))
        return logs

    def test_keeps_the_newest_logs_only(self):
        logs = self.old_logs()
        self.sh(remote.launch_script("true", "r1"))
        kept = sorted(p.stem for p in logs.glob("*.log"))
        self.assertEqual(kept, [f"old{i:02}" for i in range(6, 15)] + ["r1"])
        self.assertFalse((logs / "old00.rc").exists())

    def test_the_current_log_is_kept_when_older_logs_have_later_times(self):
        logs = self.old_logs()
        for path in logs.iterdir():
            os.utime(path, (2**31 - 100, 2**31 - 100))  # the clock went back
        self.sh(remote.launch_script("true", "r1"))
        self.assertTrue((logs / "r1.log").exists())
        self.assertEqual(self.state(), "rc 0")
        self.assertEqual(len(list(logs.glob("*.log"))), remote.KEEP_LOGS)

    def test_a_refused_launch_removes_no_log(self):
        self.start("touch up; while [ ! -f go ]; do sleep 0.1; done")
        self.wait_for("up")
        logs = self.dir / "rollout-logs"
        before = len(list(logs.glob("*.log")))
        for i in range(remote.KEEP_LOGS + 2):
            self.sh(remote.launch_script("true", f"busy{i:02}"))
        self.assertEqual(len(list(logs.glob("*.log"))), before + remote.KEEP_LOGS + 2)
        self.assertTrue((logs / "r1.pid").exists())
        (self.dir / "go").touch()

if __name__ == "__main__":
    unittest.main()
