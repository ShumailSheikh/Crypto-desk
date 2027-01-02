"""Offline tests for the Actions loop timing and active-run checks."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import desk_loop  # noqa: E402
from scripts.desk_loop import seconds_until_next_mark  # noqa: E402


class DeskLoopTimingTest(unittest.TestCase):
    def test_sleeps_until_next_quarter_hour(self):
        # 12:07:00 UTC -> 8 minutes to 12:15:00
        self.assertEqual(seconds_until_next_mark(now=12 * 3600 + 7 * 60, step=900), 8 * 60)

    def test_on_the_mark_waits_a_full_interval(self):
        self.assertEqual(seconds_until_next_mark(now=900, step=900), 900)


def _run(run_id: int, *, age_hours: float = 0.2, conclusion=None) -> dict:
    started = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return {
        "id": run_id,
        "status": "in_progress",
        "conclusion": conclusion,
        "run_started_at": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


class OtherActiveRunTest(unittest.TestCase):
    def test_ignores_cancelling_and_stale_runs(self):
        runs = {
            "workflow_runs": [
                _run(1, conclusion="cancelled"),
                _run(2, age_hours=7),
            ]
        }

        def fake_api(path: str) -> dict:
            if path.startswith("/actions/workflows/"):
                return runs
            return {"jobs": [{"status": "in_progress", "conclusion": None}]}

        with mock.patch.dict("os.environ", {"GITHUB_RUN_ID": "99"}), mock.patch.object(desk_loop, "_api", side_effect=fake_api):
            self.assertFalse(desk_loop.other_active_run())

    def test_ignores_run_whose_job_already_cancelled(self):
        def fake_api(path: str) -> dict:
            if path.startswith("/actions/workflows/"):
                return {"workflow_runs": [_run(3)]}
            return {"jobs": [{"status": "completed", "conclusion": "cancelled"}]}

        with mock.patch.dict("os.environ", {"GITHUB_RUN_ID": "99"}), mock.patch.object(desk_loop, "_api", side_effect=fake_api):
            self.assertFalse(desk_loop.other_active_run())

    def test_detects_a_fresh_in_progress_run(self):
        def fake_api(path: str) -> dict:
            if path.startswith("/actions/workflows/"):
                return {"workflow_runs": [_run(7)]}
            return {"jobs": [{"status": "in_progress", "conclusion": None}]}

        with mock.patch.dict("os.environ", {"GITHUB_RUN_ID": "99"}), mock.patch.object(desk_loop, "_api", side_effect=fake_api):
            self.assertTrue(desk_loop.other_active_run())

    def test_startup_waits_until_the_other_run_clears(self):
        calls = {"n": 0}

        def fake_active() -> bool:
            calls["n"] += 1
            return calls["n"] < 3

        with mock.patch.object(desk_loop, "other_active_run", side_effect=fake_active), mock.patch.object(
            desk_loop.time, "sleep"
        ) as slept, mock.patch.object(desk_loop.time, "time", side_effect=[100.0, 100.0, 120.0, 140.0]):
            self.assertFalse(desk_loop.wait_for_other_run_to_clear())
        self.assertEqual(slept.call_count, 2)
        self.assertEqual(slept.call_args.args[0], 20)


class MainHeadTest(unittest.TestCase):
    def test_detects_when_main_has_moved(self):
        with mock.patch.object(desk_loop, "main_head_sha", return_value="bbbbbbb"):
            self.assertTrue(desk_loop.main_has_moved("aaaaaaa"))
            self.assertFalse(desk_loop.main_has_moved("bbbbbbb"))

    def test_api_failure_does_not_look_like_a_new_commit(self):
        with mock.patch.object(desk_loop, "main_head_sha", return_value=""):
            self.assertFalse(desk_loop.main_has_moved("aaaaaaa"))

    def test_pending_push_run_blocks_a_second_dispatch(self):
        def fake_api(path: str) -> dict:
            if "status=queued" in path:
                return {"workflow_runs": [{"id": 44, "status": "queued"}]}
            return {"workflow_runs": []}

        with mock.patch.dict("os.environ", {"GITHUB_RUN_ID": "99"}), mock.patch.object(
            desk_loop, "_api", side_effect=fake_api
        ):
            self.assertTrue(desk_loop.pending_successor_exists())

    def test_dispatch_skips_when_a_successor_is_already_pending(self):
        with mock.patch.object(desk_loop, "past_deadline", return_value=False), mock.patch.object(
            desk_loop, "other_active_run", return_value=False
        ), mock.patch.object(desk_loop, "pending_successor_exists", return_value=True), mock.patch.object(
            desk_loop.subprocess, "run"
        ) as run:
            desk_loop.dispatch_successor()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
