"""The ssh options, and the rollout that runs detached on the host (infra#128).

The rollout does not write into the ssh session. It runs in its own session on the host, holds
`rollout-logs/lock`, and writes `<run-id>.log`, `.pid` and `.rc` there. `revelctl` follows the log.
After a lost connection it only reads again: nothing here starts a rollout a second time.
"""
from __future__ import annotations

import shlex
import sys
from typing import Any, Callable, Optional

SSH_LOST = 255  # ssh exit status when the connection fails or drops
LOG_DIR = "rollout-logs"
KEEP_LOGS = 10
LOST_TRIES, LOST_WAIT = 20, 15  # reconnects after a lost connection, seconds between them
UNCLEAR_TRIES, UNCLEAR_WAIT = 4, 10  # looks for a rollout that shows no sign of life yet
STOP_WAIT = 15  # seconds for the rollout to end after TERM
START_WAIT = 5  # seconds that a stop waits for a rollout that is still starting
MAX_DROPS = 100  # lost follows in total, each with the host still reachable


def ssh_argv(host: str, cmd: str, alive_count: int = 4) -> list[str]:
    """A dead connection ends after 15 s x `alive_count`. A quiet command does not: sshd answers for it."""
    return ["ssh", "-o", "ServerAliveInterval=15", "-o", f"ServerAliveCountMax={alive_count}",
            "-o", "ConnectTimeout=15", host, cmd]


def log_path(run_id: str) -> str:
    return f"{LOG_DIR}/{run_id}.log"


# The detached process. It owns the lock: fd 9 is closed for the rollout, so a child that stays
# alive cannot keep it. The trap makes it wait for the rollout after a TERM to the group, and a
# trapped signal (unlike an ignored one) is back to default in the children.
_JOB = """trap : TERM INT HUP
b=$1
exec 9>>"${b%/*}/lock"
if flock -n 9; then
  cat /proc/sys/kernel/random/boot_id >"$b.boot" 2>/dev/null
  echo $$ >"$b.tmp" && mv "$b.tmp" "$b.pid"
  ls -t "${b%/*}"/*.log | grep -vxF "$b.log" | tail -n +@PRUNE@ | while read -r f; do rm -f "${f%.log}".*; done
  sh -c "$2" >>"$b.log" 2>&1 9>&-
  r=$?
else
  r=busy
fi
echo "$r" >"$b.tmp" && mv "$b.tmp" "$b.rc"
""".replace("@PRUNE@", str(KEEP_LOGS))  # the others: the current log always stays


def _script(mark: str, run_id: str, body: str) -> str:
    # Braces: `cd <path> && {...}` runs nothing when the cd fails.
    return (f"{{ : rollout-{mark}\nb={LOG_DIR}/{run_id}\n"
            # The boot id: after a reboot, the saved pid can belong to another process.
            'alive() { [ -f "$b.pid" ] && [ "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)" = '
            '"$(cat "$b.boot" 2>/dev/null)" ] && kill -s 0 -- "-$(cat "$b.pid")" 2>/dev/null; }\n'
            f"{body}}}")


# Prints the log and ends when the rollout has ended (or shows no sign of it for 15 s).
_FOLLOW = """[ -f "$b.log" ] || exit 0
n=0; w=0
while :; do
  end=0
  if [ -f "$b.rc" ]; then end=1
  elif [ -f "$b.pid" ]; then alive || end=1
  else w=$((w+1)); [ "$w" -lt 15 ] || end=1
  fi
  s=$(($(wc -c <"$b.log")))
  if [ "$s" -gt "$n" ]; then tail -c "+$((n+1))" "$b.log" | head -c "$((s-n))"; n=$s; fi
  [ "$end" = 0 ] || break
  sleep 1
done
"""


def follow_script(run_id: str) -> str:
    return _script("follow", run_id, _FOLLOW)


def launch_script(cmd: str, run_id: str) -> str:
    """Creates the log (mode 600) first, starts the detached rollout, then follows it."""
    body = (f"mkdir -p {LOG_DIR} && (umask 077; : >\"$b.log\") || exit 1\n"
            "if command -v flock >/dev/null && command -v setsid >/dev/null; then\n"
            f"  setsid sh -c {shlex.quote(_JOB)} rollout \"$b\" {shlex.quote(cmd)} </dev/null >/dev/null 2>&1 &\n"
            "else\n"
            "  echo 'flock and setsid are needed on the host. Nothing rolled out.' >\"$b.log\"; echo 127 >\"$b.rc\"\n"
            "fi\n")
    return _script("launch", run_id, body + _FOLLOW)


def state_script(run_id: str) -> str:
    """One word: nolog, starting, running, gone (ended with no result), or `rc <value>`. Read-only."""
    return _script("state", run_id, """if [ ! -f "$b.log" ]; then echo nolog
elif [ -f "$b.rc" ]; then echo "rc $(cat "$b.rc")"
elif [ ! -f "$b.pid" ]; then echo starting
elif alive; then echo running
elif [ -f "$b.rc" ]; then echo "rc $(cat "$b.rc")"
else echo gone
fi
""")


def stop_script(run_id: str) -> str:
    """TERM to the rollout's process group. Says `stopped` only when the group is gone."""
    return _script("stop", run_id, f"""i=0
while [ ! -f "$b.pid" ] && [ ! -f "$b.rc" ] && [ "$i" -lt {START_WAIT} ]; do sleep 1; i=$((i+1)); done
if [ -f "$b.rc" ]; then echo ended; exit 0; fi
[ -f "$b.pid" ] || {{ echo unknown; exit 0; }}
alive || {{ if [ -f "$b.rc" ]; then echo ended; else echo gone; fi; exit 0; }}
kill -s TERM -- "-$(cat "$b.pid")" 2>/dev/null
i=0
while alive && [ "$i" -lt {STOP_WAIT} ]; do sleep 1; i=$((i+1)); done
if alive; then echo running; else echo stopped; fi
""")


def run_rollout(run: Callable[..., Any], cmd: str, run_id: str, sleep: Callable[[float], None],
                say: Callable[[str], None]) -> tuple[str, Optional[int]]:
    """Starts the rollout once and follows it to the end. `run(script, stream=...)` runs on the host.

    Returns ("done", exit code), ("busy", None): another rollout holds the lock, ("lost", None): no
    connection to read the result, ("gone", None): it ended with no result, or ("unknown", None): the
    host has no result to give.
    """
    script, lost, drops, unclear = launch_script(cmd, run_id), 0, 0, 0
    while True:
        dropped = run(script, stream=True).returncode == SSH_LOST
        script = follow_script(run_id)
        state = read_state(run, run_id)
        if state is None:
            lost += 1
            if lost > LOST_TRIES:
                return "lost", None
            say(f"No connection to the host. Trying again in {LOST_WAIT} s ({lost}/{LOST_TRIES})...")
            sleep(LOST_WAIT)
            continue
        lost = 0
        if state in ("nolog", "starting"):
            unclear += 1
            if unclear >= UNCLEAR_TRIES:
                return "unknown", None
            sleep(UNCLEAR_WAIT)
        elif state == "running" or (dropped and (state == "gone" or state.startswith("rc "))):
            drops += 1  # follow again: the log is not shown to the end yet
            if drops > MAX_DROPS:
                return ("lost", None) if state == "running" else _result(state)
            say("The connection to the rollout dropped. Reading it again...")
            sleep(LOST_WAIT)
        else:
            return _result(state)


def read_state(run: Callable[..., Any], run_id: str) -> Optional[str]:
    """The word of `state_script`, or None when the host cannot be read."""
    res = run(state_script(run_id))
    return res.stdout.strip() if res.returncode == 0 else None


def _result(state: str) -> tuple[str, Optional[int]]:
    if state == "rc busy":
        return "busy", None
    if state == "gone":
        return "gone", None
    if state.startswith("rc ") and state[3:].isdigit():
        return "done", int(state[3:])
    return "unknown", None


def stop_rollout(run: Callable[..., Any], run_id: str) -> str:
    """"stopped", "ended" (it had finished), "gone" (no process, no result), or "running" when not sure."""
    try:
        res = run(stop_script(run_id))
    except KeyboardInterrupt:
        return "running"
    word = res.stdout.strip() if res.returncode == 0 else ""
    return word if word in ("stopped", "ended", "gone") else "running"


def _hint(cmd: str, run_id: str, demo: bool, where: str, over: bool) -> str:
    return (f"The rollout did not finish here. It may have stopped part way{'' if over else ', or still run'}, "
            "and the services can be on mixed versions. To recover:\n"
            f"  1. revelctl status{' --demo' if demo else ''}\n"
            f"  2. on the host ({where}): cat {log_path(run_id)}\n"
            f"  3. on the host, check that no rollout runs: flock -n {LOG_DIR}/lock true && echo free\n"
            f"  4. only when it prints `free`, on the host: {cmd}")


def roll_out(run: Callable[..., Any], cmd: str, run_id: str, sleep: Callable[[float], None], *,
             demo: bool, where: str) -> tuple[Optional[int], str, int]:
    """run_rollout with the messages. Returns (rollout exit code, "", 0, or 130 after a Ctrl-C), or, when
    there is no exit code, (None, result for the history, exit code of revelctl). Ctrl-C also stops the
    rollout."""
    def say(msg: str) -> None:
        print(msg, file=sys.stderr)

    over, ctrl_c = False, False  # over: no rollout process is left
    try:
        status, rc = run_rollout(run, cmd, run_id, sleep, say)
    except KeyboardInterrupt:
        ctrl_c = True
        log, word = log_path(run_id), stop_rollout(run, run_id)
        say({"stopped": "The rollout on the host stopped.",
             "ended": f"The rollout on the host had already ended, log: {log}",
             "gone": f"The rollout on the host does not run and left no result, log: {log}",
             "running": f"The rollout on the host is still running, log: {log}"}[word])
        status, rc, over = "ctrl-c", None, word != "running"
        if word == "ended":  # it has a real result: record that one
            try:
                status, rc = _result(read_state(run, run_id) or "")
            except KeyboardInterrupt:
                pass
            if status == "unknown":
                status = "ctrl-c"
        elif word == "gone":
            status = "gone"
    if status == "done":
        return rc, "", 130 if ctrl_c else 0
    if status == "busy":
        say("Another rollout runs on the host. This one did not start.")
        return None, "aborted: rollout already running", 1
    if status == "unknown" or (status == "gone" and not ctrl_c):
        say("The host gives no result for this rollout.")
    say(_hint(cmd, run_id, demo, where, over or status == "gone"))
    result = "unknown" if status in ("unknown", "gone") else "interrupted"
    return None, result, 130 if ctrl_c else SSH_LOST
