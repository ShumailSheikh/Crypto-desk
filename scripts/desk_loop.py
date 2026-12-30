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
from engine.config import DB_PATH, SNAPSHOT_PATH

CT = ZoneInfo("America/Chicago")
DEADLINE = datetime(2027, 1, 6, 0, 0, tzinfo=CT)
LOOP_SECONDS = int(os.environ.get("PAPER_DESK_LOOP_SECONDS", str(5 * 3600 + 30 * 60)))
CYCLE_RESERVE_SECONDS = 8 * 60
WORKFLOW = "paper-desk.yml"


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


def other_active_run() -> bool:
    """True when a different paper-desk run is already in progress."""
    mine = str(os.environ.get("GITHUB_RUN_ID") or "")
    payload = _api("/actions/workflows/paper-desk.yml/runs?status=in_progress&per_page=20")
    for run in payload.get("workflow_runs") or []:
        if str(run.get("id")) != mine and run.get("status") == "in_progress":
            log(f"Another paper-desk run is active ({run.get('id')}); exiting this job.")
            return True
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


def run_one_cycle() -> None:
    try:
        source = restore_ci_binary()
        log(f"Restored desk state from {source}")
    except StateError as exc:
        log(f"Restore failed: {exc}")
        return

    code = run_cmd([sys.executable, "run_cycle.py"])
    if code != 0:
        log(f"Cycle exited {code}; keeping the loop alive and publishing any valid state.")
    publish_if_valid()


def disable_workflow() -> None:
    log("Reached 2027-01-06 00:00 America/Chicago; disabling paper-desk workflow.")
    subprocess.run(["gh", "workflow", "disable", WORKFLOW], cwd=str(ROOT), check=False)


def dispatch_successor() -> None:
    if past_deadline():
        log("Deadline reached; not dispatching a successor.")
        return
    if other_active_run():
        log("Another run is already active; not dispatching a successor.")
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
    if other_active_run():
        return 0

    started = time.time()
    cycle_no = 0
    while True:
        if past_deadline():
            disable_workflow()
            return 0
        if other_active_run():
            return 0

        cycle_no += 1
        log(f"=== loop cycle {cycle_no} ===")
        run_one_cycle()

        elapsed = time.time() - started
        remaining = LOOP_SECONDS - elapsed
        wait = seconds_until_next_mark()
        if remaining <= CYCLE_RESERVE_SECONDS or wait + CYCLE_RESERVE_SECONDS > remaining:
            log(f"Loop budget exhausted after {elapsed:.0f}s; handing off.")
            break
        if past_deadline():
            disable_workflow()
            return 0
        log(f"Sleeping {wait}s until the next 15-minute mark.")
        time.sleep(wait)

    dispatch_successor()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
