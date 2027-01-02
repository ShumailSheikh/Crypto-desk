#!/usr/bin/env python3
"""Keep the paper desk cycling inside one Actions job, then hand off to a successor run."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.persist import StateError, publish_ci, restore_ci_binary, validate_db, validate_snapshot
from engine.config import (
    DB_PATH,
    ENTRY_CYCLE_SECONDS,
    EXIT_POLL_SECONDS,
    FAST_CYCLES_ENABLED,
    PUBLISH_MAX_SECONDS,
    PUBLISH_MIN_SECONDS,
    SNAPSHOT_PATH,
    TRIAL_DEADLINE,
)

CT = ZoneInfo("America/Chicago")
DEADLINE = TRIAL_DEADLINE
LOOP_SECONDS = int(os.environ.get("PAPER_DESK_LOOP_SECONDS", str(5 * 3600 + 30 * 60)))
CYCLE_RESERVE_SECONDS = 3 * 60 if FAST_CYCLES_ENABLED else 8 * 60
WORKFLOW = "paper-desk.yml"
ACTIVE_RUN_MAX_AGE_SECONDS = 6 * 3600
STARTUP_WAIT_SECONDS = 180
STARTUP_POLL_SECONDS = 20
CODE_CHECK_SECONDS = 300


def log(message: str) -> None:
    print(message, flush=True)


def past_deadline() -> bool:
    return datetime.now(CT) >= DEADLINE


def seconds_until_next_mark(now: float | None = None, step: int = 900) -> int:
    current = time.time() if now is None else now
    nxt = (int(current) // step + 1) * step
    return max(1, int(nxt - current))


def _api(path: str) -> dict:
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        return {}
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "SolanaPaperDesk/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        log(f"GitHub API check failed: {exc}")
        return {}


def _parse_github_time(value: object) -> float | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _run_is_stale(run: dict, now: float | None = None) -> bool:
    started = _parse_github_time(run.get("run_started_at") or run.get("created_at"))
    if started is None:
        return False
    current = time.time() if now is None else now
    return (current - started) > ACTIVE_RUN_MAX_AGE_SECONDS


def _run_is_cancelling(run: dict) -> bool:
    """True when GitHub still lists the run in progress but cancellation has started."""
    if str(run.get("conclusion") or "") == "cancelled":
        return True
    run_id = run.get("id")
    if not run_id:
        return False
    payload = _api(f"/actions/runs/{run_id}/jobs?per_page=20")
    jobs = payload.get("jobs") or []
    if not jobs:
        return False
    if all(str(job.get("status") or "") == "completed" for job in jobs):
        return True
    return any(str(job.get("conclusion") or "") == "cancelled" for job in jobs)


def other_active_run() -> bool:
    """True when a different paper-desk run is genuinely still running."""
    mine = str(os.environ.get("GITHUB_RUN_ID") or "")
    payload = _api("/actions/workflows/paper-desk.yml/runs?status=in_progress&per_page=20")
    for run in payload.get("workflow_runs") or []:
        if str(run.get("id")) == mine or run.get("status") != "in_progress":
            continue
        if _run_is_stale(run):
            log(f"Ignoring stale paper-desk run {run.get('id')} older than 6h.")
            continue
        if _run_is_cancelling(run):
            log(f"Ignoring paper-desk run {run.get('id')} that is already cancelling.")
            continue
        log(f"Another paper-desk run is active ({run.get('id')}).")
        return True
    return False


def wait_for_other_run_to_clear() -> bool:
    """At startup, wait briefly for a cancelling run to finish. True means exit."""
    deadline = time.time() + STARTUP_WAIT_SECONDS
    while other_active_run():
        if time.time() >= deadline:
            log("Another paper-desk run stayed active; exiting this job.")
            return True
        log(f"Waiting {STARTUP_POLL_SECONDS}s for the other paper-desk run to finish.")
        time.sleep(STARTUP_POLL_SECONDS)
    return False


def run_cmd(args: list[str]) -> int:
    log("+ " + " ".join(args))
    proc = subprocess.run(args, cwd=str(ROOT))
    return int(proc.returncode)


def publish_if_valid() -> None:
    try:
        validate_db(DB_PATH)
    except StateError as exc:
        log(f"Skip publish; database is not valid: {exc}")
        return
    try:
        validate_snapshot(SNAPSHOT_PATH)
    except StateError as exc:
        log(f"Skip publish; snapshot is not valid: {exc}")
        return
    try:
        publish_ci()
        log("Published state:dashboard_snapshot.json")
    except StateError as exc:
        log(f"Publish failed: {exc}")


def restore_once() -> bool:
    try:
        source = restore_ci_binary()
        log(f"Restored desk state from {source}")
        return True
    except StateError as exc:
        log(f"Restore failed: {exc}")
        return False


def run_one_cycle() -> None:
    code = run_cmd([sys.executable, "run_cycle.py"])
    if code != 0:
        log(f"Cycle exited {code}; keeping the loop alive and publishing any valid state.")


def run_exit_poll() -> None:
    code = run_cmd([sys.executable, "run_cycle.py", "--exits-only"])
    if code != 0:
        log(f"Exit poll exited {code}; keeping the loop alive.")


def disable_workflow() -> None:
    log("Reached 2027-01-16 00:00 America/Chicago; disabling paper-desk workflow.")
    subprocess.run(["gh", "workflow", "disable", WORKFLOW], cwd=str(ROOT), check=False)


def checked_out_sha() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ROOT),
        check=False,
        text=True,
        capture_output=True,
    )
    return (proc.stdout or "").strip()


def main_head_sha() -> str:
    payload = _api("/commits/main")
    return str(payload.get("sha") or "")


def main_has_moved(start_sha: str) -> bool:
    """True when main's head is known and differs from the commit this job checked out."""
    if not start_sha:
        return False
    head = main_head_sha()
    if not head:
        return False
    if head == start_sha:
        return False
    log(f"main moved from {start_sha[:7]} to {head[:7]}.")
    return True


def pending_successor_exists() -> bool:
    """True when another paper-desk run is already queued behind this one."""
    mine = str(os.environ.get("GITHUB_RUN_ID") or "")
    for status in ("queued", "pending", "waiting", "requested"):
        payload = _api(f"/actions/workflows/paper-desk.yml/runs?status={status}&per_page=10")
        for run in payload.get("workflow_runs") or []:
            if str(run.get("id")) == mine:
                continue
            if str(run.get("status") or "") in {"queued", "pending", "waiting", "requested"}:
                log(f"A paper-desk run is already pending ({run.get('id')}).")
                return True
    return False


def dispatch_successor() -> None:
    if past_deadline():
        log("Deadline reached; not dispatching a successor.")
        return
    if other_active_run():
        log("Another run is already active; not dispatching a successor.")
        return
    if pending_successor_exists():
        log("A successor is already pending; not dispatching another.")
        return
    log("Dispatching successor paper-desk run.")
    proc = subprocess.run(
        ["gh", "workflow", "run", WORKFLOW, "--ref", "main"],
        cwd=str(ROOT),
        check=False,
    )
    if proc.returncode != 0:
        log(f"Successor dispatch failed with exit {proc.returncode}. Cron and push remain as backups.")


def main() -> int:
    if past_deadline():
        disable_workflow()
        return 0
    if wait_for_other_run_to_clear():
        return 0

    if not restore_once():
        return 1

    start_sha = checked_out_sha()
    log(f"Checked out {start_sha[:7] or 'unknown'}.")
    started = time.time()
    last_publish = 0.0
    last_code_check = time.time()
    cycle_no = 0
    while True:
        if past_deadline():
            disable_workflow()
            return 0
        if other_active_run():
            return 0

        cycle_no += 1
        log(f"=== loop cycle {cycle_no} ===")
        cycle_started = time.time()
        run_one_cycle()
        publish_if_valid()
        last_publish = time.time()
        last_code_check = time.time()
        if main_has_moved(start_sha):
            log("Finishing this loop so the next run can check out the new main.")
            dispatch_successor()
            return 0

        elapsed = time.time() - started
        remaining = LOOP_SECONDS - elapsed
        if FAST_CYCLES_ENABLED:
            wait = max(1, ENTRY_CYCLE_SECONDS - int(time.time() - cycle_started))
        else:
            wait = seconds_until_next_mark()
        if remaining <= CYCLE_RESERVE_SECONDS or wait + CYCLE_RESERVE_SECONDS > remaining:
            log(f"Loop budget exhausted after {elapsed:.0f}s; handing off.")
            break
        if past_deadline():
            disable_workflow()
            return 0

        if not FAST_CYCLES_ENABLED:
            log(f"Sleeping {wait}s until the next 15-minute mark.")
            time.sleep(wait)
            continue

        log(f"Watching exits for {wait}s before the next entry cycle.")
        deadline_wait = time.time() + wait
        while time.time() < deadline_wait:
            slice_s = min(EXIT_POLL_SECONDS, max(1, int(deadline_wait - time.time())))
            time.sleep(slice_s)
            if past_deadline() or other_active_run():
                break
            run_exit_poll()
            if time.time() - last_code_check >= CODE_CHECK_SECONDS:
                last_code_check = time.time()
                if main_has_moved(start_sha):
                    publish_if_valid()
                    log("Finishing this loop so the next run can check out the new main.")
                    dispatch_successor()
                    return 0
            since_publish = time.time() - last_publish
            if since_publish >= PUBLISH_MAX_SECONDS or (
                since_publish >= PUBLISH_MIN_SECONDS and _snapshot_changed()
            ):
                publish_if_valid()
                last_publish = time.time()
        if past_deadline():
            disable_workflow()
            return 0
        if other_active_run():
            return 0

    dispatch_successor()
    return 0


_LAST_SNAPSHOT = ""


def _snapshot_changed() -> bool:
    global _LAST_SNAPSHOT
    try:
        current = SNAPSHOT_PATH.read_text(encoding="utf-8")
    except OSError:
        return False
    changed = current != _LAST_SNAPSHOT
    _LAST_SNAPSHOT = current
    return changed


if __name__ == "__main__":
    raise SystemExit(main())
