"""Durable paper-desk state helpers. Never overwrite a damaged database with a fresh seed."""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from engine.config import BASE_DIR, DB_PATH, SEED_SQL_PATH, SNAPSHOT_PATH, STATE_DIR
from engine.roles.journal import SNAPSHOT_MAX_BYTES

STATE_BRANCH = os.environ.get("PAPER_DESK_STATE_BRANCH", "state")
REQUIRED_TABLES = {
    "account",
    "positions",
    "role_decisions",
    "activity_log",
    "equity_history",
    "cycle_runs",
}
SNAPSHOT_KEYS = {
    "mode",
    "cycleId",
    "cycleCount",
    "updatedAtCt",
    "account",
    "focusedToken",
    "openPositions",
    "closedTrades",
    "roles",
    "equityCurve",
    "activityLog",
}


class StateError(RuntimeError):
    """Raised when persisted desk state cannot be loaded safely."""


def _github_token() -> str:
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()


def _redact_secrets(text: str) -> str:
    token = _github_token()
    if not text:
        return text
    redacted = text
    if token:
        redacted = redacted.replace(token, "***")
        basic = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        redacted = redacted.replace(basic, "***")
    return redacted


def _checkout_has_github_auth() -> bool:
    """True when actions/checkout already stored an Authorization header in this repo."""
    result = subprocess.run(
        ["git", "config", "--local", "--get", "http.https://github.com/.extraheader"],
        cwd=str(BASE_DIR),
        check=False,
        text=True,
        capture_output=True,
    )
    return result.returncode == 0 and bool((result.stdout or "").strip())


def _git_env_with_token(
    base: Optional[dict[str, str]] = None,
    *,
    reuse_checkout_auth: bool = False,
) -> dict[str, str]:
    """Authenticate git over HTTPS with the workflow token, without putting it in the remote URL.

    actions/checkout already writes Authorization into the workflow repository. Adding the
    same header again makes GitHub reject the request with HTTP 400 (duplicate Authorization).
    The temporary publish repository has no checkout header, so that push still needs the token.
    """
    env = dict(base or os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    token = _github_token()
    if token and not (reuse_checkout_auth and _checkout_has_github_auth()):
        basic = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return env


def _run_git(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(BASE_DIR),
        check=check,
        text=True,
        capture_output=True,
        env=_git_env_with_token(reuse_checkout_auth=True),
    )


def validate_db(path: Path) -> None:
    if not path.exists():
        raise StateError(f"database missing: {path}")
    if path.stat().st_size < 100:
        raise StateError(f"database too small to be valid: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise StateError(f"sqlite integrity_check failed for {path}: {row}")
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing = REQUIRED_TABLES - tables
        if missing:
            raise StateError(f"database {path} missing tables: {sorted(missing)}")
        acct = conn.execute("SELECT id, cash_usd, starting_balance_usd FROM account WHERE id = 1").fetchone()
        if acct is None:
            raise StateError(f"database {path} has no account row; refusing to reseed")
    except sqlite3.Error as exc:
        raise StateError(f"database {path} could not be read: {exc}") from exc
    finally:
        conn.close()


def restore_from_sql(sql_path: Path, db_path: Path) -> None:
    if not sql_path.exists():
        raise StateError(f"seed SQL missing: {sql_path}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix="desk-restore-", suffix=".db", dir=str(db_path.parent))
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.executescript(sql_path.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()
        validate_db(tmp_path)
        tmp_path.replace(db_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def checkpoint_db(path: Path = DB_PATH) -> None:
    if not path.exists():
        raise StateError(f"cannot checkpoint missing database: {path}")
    conn = sqlite3.connect(str(path), timeout=15.0)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        extra = Path(str(path) + suffix)
        if extra.exists() and extra.stat().st_size == 0:
            extra.unlink()


def _contains_null(obj: Any) -> bool:
    if obj is None:
        return True
    if isinstance(obj, dict):
        return any(_contains_null(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_null(v) for v in obj)
    return False


def validate_snapshot(path: Path = SNAPSHOT_PATH) -> dict[str, Any]:
    if not path.exists():
        raise StateError(f"snapshot missing: {path}")
    raw = path.read_bytes()
    if len(raw) > SNAPSHOT_MAX_BYTES:
        raise StateError(f"snapshot is {len(raw)} bytes; limit is {SNAPSHOT_MAX_BYTES}")
    try:
        snap = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise StateError(f"snapshot is not valid JSON: {exc}") from exc
    if not isinstance(snap, dict):
        raise StateError("snapshot root must be an object")
    missing = SNAPSHOT_KEYS - set(snap)
    if missing:
        raise StateError(f"snapshot missing keys: {sorted(missing)}")
    if _contains_null(snap):
        raise StateError("snapshot contains null values")
    updated = str(snap.get("updatedAtCt") or "")
    if "CT" not in updated:
        raise StateError(f"snapshot timestamp is not Central time: {updated!r}")
    if snap.get("mode") != "PAPER TRADING (SIMULATED USD ONLY)":
        raise StateError("snapshot mode field changed")
    return snap


def require_valid_state(path: Path = DB_PATH) -> None:
    validate_db(path)


def _remote_state_exists(remote: str = "origin") -> bool:
    result = _run_git(["ls-remote", "--heads", remote, STATE_BRANCH], check=False)
    if result.returncode != 0:
        raise StateError(
            f"could not query remote {remote} for {STATE_BRANCH}: {result.stderr.strip() or result.stdout.strip()}"
        )
    return bool(result.stdout.strip())


def restore_ci_binary(remote: str = "origin") -> str:
    """Restore the SQLite file from the state branch without decoding it as text."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        validate_db(DB_PATH)
        return "local-db"

    if _remote_state_exists(remote):
        fetch = _run_git(["fetch", remote, STATE_BRANCH], check=False)
        if fetch.returncode != 0:
            raise StateError(
                f"state branch {STATE_BRANCH} exists but fetch failed: {fetch.stderr.strip()}"
            )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "desk.db"
            extracted = subprocess.run(
                ["git", "show", f"{remote}/{STATE_BRANCH}:desk.db"],
                cwd=str(BASE_DIR),
                check=False,
                capture_output=True,
            )
            if extracted.returncode != 0 or not extracted.stdout:
                err = extracted.stderr.decode("utf-8", "replace").strip()
                raise StateError(
                    f"state branch {STATE_BRANCH} is present but desk.db could not be read ({err}); refusing to reseed"
                )
            dest.write_bytes(extracted.stdout)
            validate_db(dest)
            shutil.copy2(dest, DB_PATH)
        snap = subprocess.run(
            ["git", "show", f"{remote}/{STATE_BRANCH}:dashboard_snapshot.json"],
            cwd=str(BASE_DIR),
            check=False,
            capture_output=True,
        )
        if snap.returncode == 0 and snap.stdout:
            SNAPSHOT_PATH.write_bytes(snap.stdout)
        validate_db(DB_PATH)
        return "state-branch"

    restore_from_sql(SEED_SQL_PATH, DB_PATH)
    return "seed"


def publish_ci(remote: str = "origin") -> None:
    checkpoint_db(DB_PATH)
    validate_db(DB_PATH)
    validate_snapshot(SNAPSHOT_PATH)

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copy2(DB_PATH, work / "desk.db")
        shutil.copy2(SNAPSHOT_PATH, work / "dashboard_snapshot.json")
        readme = work / "README.md"
        readme.write_text(
            "Paper-desk durable state. `dashboard_snapshot.json` is the dashboard feed.\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.setdefault("GIT_AUTHOR_NAME", "github-actions[bot]")
        env.setdefault("GIT_AUTHOR_EMAIL", "41898282+github-actions[bot]@users.noreply.github.com")
        env.setdefault("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
        env.setdefault("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])

        def git_tmp(args: list[str]) -> None:
            subprocess.run(["git", *args], cwd=str(work), check=True, env=env)

        git_tmp(["init", "-b", STATE_BRANCH])
        git_tmp(["add", "desk.db", "dashboard_snapshot.json", "README.md"])
        git_tmp(["commit", "-m", "Update paper desk state"])
        remote_url = _run_git(["remote", "get-url", remote]).stdout.strip()
        if not remote_url:
            raise StateError("could not read origin remote URL for state publish")
        if not _github_token() and "github.com" in remote_url and "@" not in remote_url.split("://", 1)[-1]:
            raise StateError("GITHUB_TOKEN is required to publish the state branch")
        git_tmp(["remote", "add", "origin", remote_url])
        push = subprocess.run(
            ["git", "push", "--force", "origin", f"HEAD:{STATE_BRANCH}"],
            cwd=str(work),
            check=False,
            text=True,
            capture_output=True,
            env=_git_env_with_token(env),
        )
        if push.returncode != 0:
            detail = _redact_secrets((push.stderr or push.stdout or "").strip())
            raise StateError(f"failed to publish state branch: {detail}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Paper-desk state persistence")
    parser.add_argument(
        "command",
        choices=["restore-seed", "restore-ci", "validate", "validate-snapshot", "checkpoint", "publish-ci"],
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "restore-seed":
            if DB_PATH.exists():
                validate_db(DB_PATH)
                print(f"Keeping existing database at {DB_PATH}")
            else:
                restore_from_sql(SEED_SQL_PATH, DB_PATH)
                print(f"Restored seed state into {DB_PATH}")
        elif args.command == "restore-ci":
            source = restore_ci_binary()
            print(f"Restored desk state from {source}")
        elif args.command == "validate":
            validate_db(DB_PATH)
            print(f"Database OK: {DB_PATH}")
        elif args.command == "validate-snapshot":
            snap = validate_snapshot()
            print(f"Snapshot OK: {snap['cycleId']} {snap['updatedAtCt']}")
        elif args.command == "checkpoint":
            checkpoint_db()
            print("Checkpoint complete")
        elif args.command == "publish-ci":
            publish_ci()
            print(f"Published {STATE_BRANCH}:dashboard_snapshot.json")
    except StateError as exc:
        print(f"STATE ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
