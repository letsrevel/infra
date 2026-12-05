"""Pure helpers for revelctl: version order, `docker compose ps` parsing, and the rollback logic
(history selection, CHANGELOG restore-only markers, migration compare). Stdlib only. Imports
nothing from revelctl.

Every function takes plain values. A function raises ValueError or returns None when the input is
unusable. `revelctl` turns that into a CtlError.
"""
from __future__ import annotations

import json
import re
from typing import Optional

# fullmatch, ASCII digits only: "$" would accept a trailing newline, and \d accepts non-ASCII digits.
TAG_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?")
_SECTION_RE = re.compile(r"^##\s+\[([^\]]*)\]")
_MARKER_RE = re.compile(r"^\s*[-*]\s+\*\*Restore-only:\*\*\s*(.*)")
_PLAN_RE = re.compile(r"^\[[ X]\]\s+([^.\s]+)\.(\S+)\s*$")
_NUMBER_RE = re.compile(r"^(\d{4})_")
CHANGELOG_URL = "https://raw.githubusercontent.com/letsrevel/revel-backend/v{tag}/CHANGELOG.md"


class CtlError(Exception):
    """A user-facing failure. `code` is the process exit code."""

    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


def version_of(tag: Optional[str]) -> Optional[tuple]:
    """(major, minor, patch) of 'X.Y.Z', 'X.Y.Z-suffix' or either with a leading 'v'. Else None."""
    if not isinstance(tag, str):
        return None
    return tag_version(tag[1:] if tag.startswith("v") else tag)


def changelog_url(running: str) -> str:
    return CHANGELOG_URL.format(tag=running.removeprefix("v"))


def select_previous(lines: list[str], running: Optional[str]) -> Optional[dict]:
    """The newest successful history record whose backend is strictly older than `running`.
    Lines that are not JSON objects are skipped. None when there is none, or `running` is unknown."""
    limit = version_of(running)
    if limit is None:
        return None
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or rec.get("result") != "ok":
            continue
        found = version_of(rec.get("be"))
        if found is not None and found < limit:
            return rec
    return None


def restore_only_between(text: str, target: str, running: str) -> list[tuple[str, str]]:
    """(release, reason) for each Restore-only marker in a release `v` with target < v <= running.
    Raises ValueError when the text has no '## [' section at all."""
    low, high = version_of(target), version_of(running)
    if low is None or high is None:
        raise ValueError("bad version")
    sections = 0
    current: Optional[tuple[str, Optional[tuple]]] = None
    found: list[tuple[str, str]] = []
    for line in text.splitlines():
        head = _SECTION_RE.match(line)
        if head:
            sections += 1
            current = (head.group(1).strip(), version_of(head.group(1).strip()))
        elif line.startswith("## "):
            current = None
        elif current and current[1] is not None and low < current[1] <= high:
            marker = _MARKER_RE.match(line)
            if marker:
                found.append((current[0], marker.group(1).strip() or "(no reason given)"))
    if sections == 0:
        raise ValueError("no release sections")
    return found


def parse_migration_plan(text: str) -> list[tuple[str, str]]:
    """(app, name) from the lines of `showmigrations --plan`."""
    return [(m.group(1), m.group(2)) for m in map(_PLAN_RE.match, text.splitlines()) if m]


def compare_migrations(db_rows: list[str], image: list[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """(ahead, unknown_apps). `db_rows` are 'app.name' lines from django_migrations.
    ahead: rows whose number is above the highest number the image has for that app.
    unknown_apps: apps in the database that the image does not have at all."""
    top: dict[str, int] = {}
    for app, name in image:
        num = _NUMBER_RE.match(name)
        top.setdefault(app, -1)
        if num:
            top[app] = max(top[app], int(num.group(1)))
    ahead: list[str] = []
    unknown: list[str] = []
    for row in db_rows:
        app, _, name = row.strip().partition(".")
        num = _NUMBER_RE.match(name)
        if not app or not num:
            continue
        if app not in top:
            if app not in unknown:
                unknown.append(app)
        elif int(num.group(1)) > top[app]:
            ahead.append(f"{app}.{name}")
    return ahead, unknown


def format_crossed(found: list[tuple[str, str]]) -> str:
    return "\n".join(f"  {rel}: {why}" for rel, why in found)


def post_deploy_mode(rollback: bool | str, can_skip: bool) -> str:
    """A forced "rollback" to a target that is not older is a roll forward: its post-deploy tasks run,
    because a later deploy of the same tag sees no image change and runs none. With an unknown order
    they are skipped (the safe side), and the plan says how to run them by hand."""
    if rollback is False:
        return "run"
    if not can_skip:
        return "cannot-skip"
    return "skip-unknown" if rollback == "unknown" else "skip"


def plan_lines(source: str, crossed: Optional[list[tuple[str, str]]], post_deploy: str = "skip") -> list[str]:
    """The extra plan lines of a rollback. `crossed` is None when the restore-only check did not run.
    `post_deploy`: "skip"; "cannot-skip" (the host's deploy-rollout.sh does not know the variable);
    "run" (a forced target that is not older: a roll forward runs its tasks); "skip-unknown" (skipped,
    but the version order is unknown)."""
    only = "not checked" if crossed is None else ", ".join(rel for rel, _ in crossed) or "none"
    return [f"Rollback: target {source}", f"Restore-only releases: {only}",
            {"skip": "Post-deploy tasks: skipped on rollback (REVEL_SKIP_POST_DEPLOY=1)",
             "cannot-skip": "Post-deploy tasks: WILL RUN: the deploy-rollout.sh on the host cannot skip them "
                            "(an older copy, or the demo)",
             "run": "Post-deploy tasks: run (the target is not older than the running backend)",
             "skip-unknown": "Post-deploy tasks: skipped (REVEL_SKIP_POST_DEPLOY=1). The version order is "
                             "unknown: if the target is newer, run them by hand after the rollback with "
                             "'docker compose run --rm --no-deps post_deploy'"}[post_deploy],
            "Migrations are never reversed."]


def migration_report(db_rows: list[str], image: list[tuple[str, str]]) -> tuple[list[str], int]:
    """(lines to print, number of items listed) for the database against the target image."""
    ahead, apps = compare_migrations(db_rows, image)
    if not ahead and not apps:
        return ["Database migrations: none newer than the latest migration of each app in the target image."], 0
    lines = ["WARNING: the database has migrations the target image does not know:"]
    lines += [f"  {row}" for row in ahead]
    if apps:
        lines.append("Apps in the database that the target image does not have (new since the target, or removed):")
        lines += [f"  {app}" for app in apps]
    return lines, len(ahead) + len(apps)


# ---- version order and ps parsing (deploy, status and rollback)

def parse_ps(text: str) -> list[dict]:
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows


def tag_version(tag: Optional[str]) -> Optional[tuple]:
    """(major, minor, patch) of 'X.Y.Z' or 'X.Y.Z-suffix' (no leading 'v'). Else None."""
    if not tag or not TAG_RE.fullmatch(tag):
        return None
    return tuple(int(x) for x in tag.split("-", 1)[0].split("."))


def is_rollback(previous: Optional[str], target: str) -> bool | str:
    """False: target same or newer. True: older. "unknown": the order cannot be told."""
    previous = previous[1:] if previous and previous.startswith("v") else previous
    target = target[1:] if target.startswith("v") else target
    if previous == target:
        return False
    prev, new = tag_version(previous), tag_version(target)
    if prev is None or new is None or (prev == new and ("-" in previous or "-" in target)):
        return "unknown"
    return new < prev


def image_tag(image: Optional[str]) -> Optional[str]:
    """The tag of 'repo:tag'. None when there is no tag or the image is a digest form."""
    if not image or "@" in image:
        return None
    return image.rsplit("/", 1)[-1].partition(":")[2] or None


def running_be(tags: dict, before: dict) -> tuple[Optional[str], Optional[str]]:
    """(previous version, reason the order is unknown). Known only when the running web image has a
    version tag and .env is unset or agrees with it."""
    env, image = tags.get("REVEL_TAG"), before.get("web", {}).get("image")
    img = image_tag(image)
    strip = lambda t: t[1:] if t and t.startswith("v") else t
    if not tag_version(strip(img)) or (env and strip(env) != strip(img)):
        return env or img, f".env: {env or 'not set'}, running image: {image or 'unknown'}"
    return env or img, None


def rollback_notice(rollback: bool | str, previous: Optional[str], reason: Optional[str] = None) -> Optional[str]:
    if rollback is True:
        return "Target is older than the running backend: the schema may be ahead of this code; a backup runs first."
    if rollback == "unknown" and reason:
        return f"Cannot tell if the target is older than the running backend ({reason}); a backup runs first."
    if rollback == "unknown":
        return (f"Cannot tell if the target is older than the running backend ({previous or 'not set'}); "
                "a backup runs first.")
    return None


# ---------------------------------------------------------------- compatibility ranges (infra#106)

BE_LABEL = "io.letsrevel.requires.frontend"  # on the backend image: the frontend range it needs
FE_LABEL = "io.letsrevel.requires.backend"  # on the frontend image: the backend range it needs
_COMPARATOR_RE = re.compile(r"(>=|>|<=|<|==)([0-9]+)\.([0-9]+)\.([0-9]+)")
_RANGE_SPLIT_RE = re.compile(r" +")
_OPS = {">=": lambda a, b: a >= b, ">": lambda a, b: a > b, "<=": lambda a, b: a <= b,
        "<": lambda a, b: a < b, "==": lambda a, b: a == b}


def parse_range(text: str) -> list[tuple[str, tuple[int, int, int]]]:
    """1 to 4 comparators such as ">=2.44.0 <3.0.0", separated by ASCII spaces. Else ValueError."""
    parts = [p for p in _RANGE_SPLIT_RE.split(text) if p] if isinstance(text, str) else []
    if not 1 <= len(parts) <= 4:
        raise ValueError(f"bad range: {text!r}")
    out = []
    for part in parts:
        m = _COMPARATOR_RE.fullmatch(part)
        if m is None or not part.isascii():
            raise ValueError(f"bad comparator {part!r} in range {text!r}")
        out.append((m.group(1), (int(m.group(2)), int(m.group(3)), int(m.group(4)))))
    return out


def in_range(version: tuple, rng: list[tuple[str, tuple[int, int, int]]]) -> bool:
    return all(_OPS[op](tuple(version), bound) for op, bound in rng)


def compat_verdict(be: Optional[str], fe: Optional[str], be_labels: dict, fe_labels: dict) -> tuple[str, list[str]]:
    """("ok" | "skipped" | "mismatch", lines). `be_labels` are the labels of the backend image, `fe_labels`
    those of the frontend image. A missing or unparseable label only warns; a declared range that fails
    gives "mismatch". "ok" needs at least one range that holds."""
    bv, fv = version_of(be), version_of(fe)
    if bv is None or fv is None:
        return "skipped", ["WARNING: compatibility not checked: a version is unknown."]
    lines: list[str] = []
    bad: list[str] = []
    held = 0
    # (who declares, its version, its label, its labels, the other side, the other version)
    for who, name, label, labels, other, oname, over in (
            ("backend", be, BE_LABEL, be_labels, "frontend", fe, fv),
            ("frontend", fe, FE_LABEL, fe_labels, "backend", be, bv)):
        raw = labels.get(label)
        if raw is None:
            lines.append(f"WARNING: the {who} image {name} has no {label} label: its range is not checked.")
            continue
        try:
            rng = parse_range(raw)
        except ValueError:
            lines.append(f"WARNING: the {who} image {name} has an unusable {label} label {raw!r}: ignored.")
            continue
        if in_range(over, rng):
            held += 1
        else:
            bad.append(f'{who} {name} requires {other} "{raw}"; {other} {oname} is outside it.')
    if bad:
        return "mismatch", bad
    return ("ok" if held else "skipped"), lines
