"""Offline regressions for measured stage progress and live job heartbeats."""
from __future__ import annotations

import copy
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))

import desktop_backend as desktop


def counted(stage="decrypt-source", unit="bytes", completed=0, total=1000):
    return {"stage": stage, "unit": unit, "completed": completed, "total": total}


class JobTimingTests(unittest.TestCase):
    def test_unknown_total_and_immature_samples_have_no_estimate(self):
        timing = desktop._JobTiming(100)
        timing.observe(counted(total=None), 100)
        timing.observe(counted(completed=100, total=None), 102)
        self.assertIsNone(timing.values(102)["eta_seconds"])
        self.assertIsNone(timing.values(102)["rate_per_second"])
        timing.observe(counted(completed=100), 103)
        timing.observe(counted(completed=200), 103.5)
        self.assertIsNone(timing.values(103.5)["eta_seconds"])

    def test_mature_estimate_uses_actual_stage_average_and_hides_when_stalled(self):
        timing = desktop._JobTiming(100)
        timing.observe(counted(), 100)
        timing.observe(counted(completed=100), 102)
        values = timing.values(102)
        self.assertEqual(values["rate_per_second"], 50)
        self.assertEqual(values["eta_seconds"], 18)
        timing.observe(counted(completed=400), 104)
        values = timing.values(104)
        self.assertEqual(values["rate_per_second"], 100)
        self.assertEqual(values["eta_seconds"], 6)
        self.assertIsNone(timing.values(107.1)["eta_seconds"])
        self.assertIsNone(timing.values(107.1)["rate_per_second"])
        timing.observe(counted(completed=500), 108)
        self.assertEqual(timing.values(108)["eta_seconds"], 8)

    def test_stage_unit_total_and_regressed_count_start_new_samples(self):
        changes = [counted(stage="second-source", completed=200),
                   counted(unit="pages", completed=200),
                   counted(completed=200, total=2000),
                   counted(completed=50)]
        for changed in changes:
            with self.subTest(changed=changed):
                timing = desktop._JobTiming(100)
                timing.observe(counted(), 100)
                timing.observe(counted(completed=200), 102)
                self.assertIsNotNone(timing.values(102)["eta_seconds"])
                timing.observe(changed, 104)
                values = timing.values(104)
                self.assertEqual(values["elapsed_seconds"], 4)
                self.assertEqual(values["stage_elapsed_seconds"], 0)
                self.assertIsNone(values["eta_seconds"])
                advanced = {**changed, "completed": changed["completed"] + 100}
                timing.observe(advanced, 106)
                self.assertEqual(timing.values(106)["rate_per_second"], 50)

    def test_unknown_to_known_total_resets_rate_baseline(self):
        timing = desktop._JobTiming(100)
        timing.observe(counted(total=None), 100)
        timing.observe(counted(completed=800, total=None), 105)
        timing.observe(counted(completed=800), 110)
        self.assertIsNone(timing.values(110)["eta_seconds"])
        timing.observe(counted(completed=900), 112)
        self.assertEqual(timing.values(112)["rate_per_second"], 50)
        self.assertEqual(timing.values(112)["eta_seconds"], 2)

    def test_completed_stage_has_no_remaining_estimate_and_terminal_elapsed_freezes(self):
        timing = desktop._JobTiming(100)
        timing.observe(counted(), 100)
        timing.observe(counted(completed=1000), 104)
        self.assertIsNone(timing.values(104)["eta_seconds"])
        finished = timing.values(104, terminal=True)
        self.assertEqual(finished["elapsed_seconds"], 4)
        self.assertIsNone(finished["rate_per_second"])
        self.assertEqual(timing.values(1000, terminal=True), finished)
        self.assertEqual(timing.values(1000), finished)


class DesktopProgressTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-progress-合成-")
        self.addCleanup(temporary.cleanup)
        self.events = []
        self.backend = desktop.DesktopBackend(demo=True, data_dir=Path(temporary.name), event_sink=self.events.append)
        self.addCleanup(self.backend.shutdown)

    def seed_job(self):
        self.backend._job_id = "synthetic-progress-job"
        self.backend._jobs[self.backend._job_id] = {
            "id": self.backend._job_id, "state": "running", "phase": "reading", "message": "合成读取",
            "completed": 0, "total": 0, "progress": 0.0}
        self.backend._job_timing[self.backend._job_id] = desktop._JobTiming(100)

    def test_progress_events_keep_units_unknown_totals_and_reset_phase_measurements(self):
        self.seed_job()
        with mock.patch.object(desktop.time, "monotonic", return_value=100):
            self.backend._detail_progress({**counted(), "phase": "decrypt", "detail": "读取合成数据库"})
        with mock.patch.object(desktop.time, "monotonic", return_value=102):
            self.backend._detail_progress({**counted(completed=200), "phase": "decrypt"})
        measured = self.backend.get_job()
        self.assertEqual(measured["progress"], .2)
        self.assertEqual(measured["progress_detail"]["unit"], "bytes")
        self.assertEqual(measured["progress_detail"]["eta_seconds"], 8)
        with mock.patch.object(desktop.time, "monotonic", return_value=103):
            self.backend._update_job(phase="verify", message="校验合成数据库")
        reset = self.backend.get_job()
        self.assertEqual((reset["completed"], reset["total"], reset["progress"]), (0, 0, 0))
        self.assertEqual(reset["progress_detail"]["stage_elapsed_seconds"], 0)
        self.assertIsNone(reset["progress_detail"]["eta_seconds"])
        with mock.patch.object(desktop.time, "monotonic", return_value=104):
            self.backend._detail_progress({**counted(stage="verify-source", unit="pages", total=None), "phase": "verify"})
        unknown = self.backend.get_job()["progress_detail"]
        self.assertEqual(unknown["unit"], "pages")
        self.assertIsNone(unknown["total"])
        self.assertIsNone(unknown["eta_seconds"])
        self.assertEqual(measured["progress_detail"]["completed"], 200)

    def test_invalid_progress_values_do_not_become_counts_or_leak_extra_fields(self):
        self.seed_job()
        with mock.patch.object(desktop.time, "monotonic", return_value=100):
            self.backend._detail_progress({"phase": "not-a-phase", "stage": "x" * 300, "detail": "d" * 300,
                "unit": "private-row-unit", "completed": True, "total": -3, "current_item": "p" * 300,
                "items_completed": False, "items_total": 4, "database_path": "SECRET SOURCE PATH"})
        detail = self.backend.get_job()["progress_detail"]
        self.assertEqual(detail["unit"], "items")
        self.assertEqual(detail["completed"], 0)
        self.assertIsNone(detail["total"])
        self.assertEqual(detail["items_total"], 4)
        self.assertNotIn("items_completed", detail)
        self.assertNotIn("database_path", detail)
        self.assertEqual((len(detail["stage"]), len(detail["detail"]), len(detail["current_item"])), (160, 160, 120))

    def test_every_terminal_state_freezes_elapsed_and_does_not_keep_eta(self):
        for state in desktop.FINAL_STATES:
            with self.subTest(state=state):
                self.seed_job()
                with mock.patch.object(desktop.time, "monotonic", return_value=100):
                    self.backend._detail_progress({**counted(), "phase": "decrypt"})
                with mock.patch.object(desktop.time, "monotonic", return_value=102):
                    self.backend._detail_progress({**counted(completed=200), "phase": "decrypt"})
                with mock.patch.object(desktop.time, "monotonic", return_value=104):
                    self.backend._update_job(state=state, phase="done", can_cancel=False)
                finished = copy.deepcopy(self.backend.get_job()["progress_detail"])
                self.assertEqual(finished["elapsed_seconds"], 4)
                self.assertIsNone(finished["eta_seconds"])
                with mock.patch.object(desktop.time, "monotonic", return_value=1000):
                    self.backend._update_job()
                self.assertEqual(self.backend.get_job()["progress_detail"], finished)

    def test_live_heartbeat_reports_elapsed_without_fabricating_progress(self):
        entered, advanced, release = threading.Event(), threading.Event(), threading.Event()
        def sink(event):
            self.events.append(event)
            job = event.get("data", {})
            detail = job.get("progress_detail", {})
            if job.get("state") == "running" and detail.get("elapsed_seconds", 0) >= 1:
                advanced.set()
        self.backend._sink = sink
        def blocked(_plan, cancel):
            self.backend._detail_progress({**counted(stage="synthetic-validation", unit="pages", total=None), "phase": "verify"})
            entered.set()
            if not release.wait(5):
                raise AssertionError("test runner was not released")
            return {"summary": "合成任务完成"}
        plan = desktop.JobPlan("demo-personal", "", 0, 0, "read", "chat")
        try:
            job = self.backend._launch(plan, blocked)
            self.assertTrue(entered.wait(2))
            self.assertTrue(advanced.wait(3), self.events)
            current = self.backend.get_job({"job_id": job["id"]})
            self.assertEqual(current["state"], "running")
            self.assertGreaterEqual(current["progress_detail"]["elapsed_seconds"], 1)
            self.assertEqual(current["completed"], 0)
            self.assertEqual(current["progress"], 0)
            self.assertIsNone(current["progress_detail"]["eta_seconds"])
        finally:
            release.set()
            self.backend._thread.join(5)
        self.assertFalse(self.backend._thread.is_alive())
        finished = self.backend.get_job({"job_id": job["id"]})
        self.assertEqual(finished["state"], "succeeded")
        saved = copy.deepcopy(finished["progress_detail"])
        self.backend._update_job(job_id=job["id"])
        self.assertEqual(self.backend.get_job({"job_id": job["id"]})["progress_detail"], saved)


if __name__ == "__main__":
    unittest.main()
