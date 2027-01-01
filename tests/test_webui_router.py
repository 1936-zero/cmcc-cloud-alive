"""Offline resource and lifecycle checks for the router image."""
import asyncio
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cmcc_cloud_alive.webui import handlers
from cmcc_cloud_alive.webui.orchestrator import Orchestrator


class RouterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, CMCC_DATA_DIR=tmp.name, CMCC_ORCH_BACKEND="thread",
                         CMCC_ACCOUNT_SERIAL_SEC="0", CMCC_CARD_LOG_LINES="80",
                         CMCC_RESUME_GAP_SEC="10")
        env.start()
        self.addCleanup(env.stop)
        self.orch = Orchestrator()
        orch = patch.object(handlers, "ORCH", self.orch)
        orch.start()
        self.addCleanup(orch.stop)
        self.path = handlers.profiles_dir() / "demo.json"
        self.path.parent.mkdir(exist_ok=True, parents=True)
        self.path.write_text('{"userServiceId":"u"}', encoding="utf-8")
        self.request = SimpleNamespace(path_params={"profile_id": "demo"})

    def test_slow_stop_reserves_profile_and_desktop_until_cleanup(self):
        entered, release = threading.Event(), threading.Event()

        def blocked(_args):
            entered.set()
            release.wait(10)
            return 0

        with patch("cmcc_cloud_alive.main.cmd_simple_keepalive", blocked), \
             patch("cmcc_cloud_alive.logout.desktop_logout"):
            job = self.orch.start_job("demo", self.path, user_service_id="u")
            backend = self.orch._backends[job["id"]]
            try:
                self.assertTrue(entered.wait(2))
                with patch.object(backend._thread, "join", return_value=None):
                    self.assertEqual(self.orch.stop_job("demo")["status"], "stopping")
                self.assertEqual(self.orch.get_status("demo")["status"], "stopping")
                self.assertEqual(asyncio.run(handlers.profiles_delete(self.request)).status_code, 409)
                self.assertTrue(self.path.exists())
                with self.assertRaisesRegex(RuntimeError, "PROFILE_IN_USE"):
                    self.orch.start_job("demo", self.path, user_service_id="u")
                with self.assertRaisesRegex(RuntimeError, "USID_IN_USE"):
                    self.orch.start_job("other", self.path, user_service_id="u")
            finally:
                release.set()
                backend._thread.join(2)
            self.assertIsNone(backend._lock_fd)
            self.assertEqual(self.orch.get_status("demo")["status"], "idle")
            self.orch.start_job("demo", self.path, user_service_id="u")
            # This second worker can finish before the caller resumes.
            for _ in range(100):
                if self.orch.get_status("demo")["status"] == "idle":
                    break
                threading.Event().wait(.01)
            self.assertFalse(self.orch._backends)
            self.assertFalse(self.orch._stop_events)

    def test_delete_discards_all_retained_card_buffers(self):
        job = self.orch.start_job("demo", self.path, mode="dry-run")
        self.orch.stop_job("demo")
        for i in range(250):
            self.orch._append_log(job["id"], f"row {i}", dedupe=True)
        rows = self.orch.recent_logs(profile_id="demo", limit=500)
        self.assertEqual(len(rows), 80)
        self.assertEqual(rows[0]["line"], "row 170")
        self.assertEqual(asyncio.run(handlers.profiles_delete(self.request)).status_code, 200)
        self.assertFalse(self.orch._log_buffers)
        self.assertFalse(self.orch._last_log_line)
        self.assertFalse(self.orch.list_jobs())

    def test_auto_resume_rechecks_intent_after_stagger(self):
        data = {"keepaliveDesired": True, "userServiceId": "u", "password": "dummy"}
        self.path.write_text(json.dumps(data))
        second = self.path.with_name("second.json")
        second.write_text(json.dumps(dict(data, userServiceId="v")))

        def cancel(delay):
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 10)
            handlers._set_keepalive_desired(second, False)

        with patch.object(self.orch, "start_job") as start, \
             patch.object(handlers.time, "sleep", side_effect=cancel) as sleep:
            self.assertEqual(handlers.resume_desired_profiles(), 1)
            sleep.assert_called_once()
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0], "demo")
