"""Regression tests for the 2026-07-26 WebUI bug sweep.

Each test pins a specific defect found during the audit so it cannot silently
regress. Kept dependency-light: real Orchestrator + Starlette TestClient only.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path


def _fresh_home() -> str:
    # CMCC_DATA_DIR outranks CMCC_ALIVE_HOME in _data_dir(); a sibling test may
    # have left it set, so clear it for a clean, isolated data root.
    os.environ.pop("CMCC_DATA_DIR", None)
    home = tempfile.mkdtemp()
    os.environ["CMCC_ALIVE_HOME"] = os.path.join(home, ".cmcc-cloud-alive")
    os.makedirs(os.path.join(os.environ["CMCC_ALIVE_HOME"], "profiles"), exist_ok=True)
    # Reset the process-wide one-shot legacy-migration flag so we neither depend
    # on nor poison it for other (ordering-sensitive) tests in the same run.
    import cmcc_cloud_alive.webui.common as _common

    _common._LEGACY_PROFILES_MIGRATED = False
    return os.environ["CMCC_ALIVE_HOME"]


def tearDownModule() -> None:
    # Don't leak our env/flag state into ordering-sensitive tests (e.g.
    # test_dual_profile_via_api relies on the one-shot migration running).
    import cmcc_cloud_alive.webui.common as _common

    _common._LEGACY_PROFILES_MIGRATED = False
    os.environ.pop("CMCC_ALIVE_HOME", None)
    os.environ.pop("CMCC_DATA_DIR", None)


class TestP0Crashers(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("CMCC_WEBUI_TOKEN", None)
        self.data_dir = _fresh_home()
        from starlette.testclient import TestClient
        import cmcc_cloud_alive.webui.app as appmod

        self.appmod = appmod
        self.TestClient = TestClient

    def test_profiles_list_no_500_when_updatedAt_missing(self) -> None:
        # Legacy/migrated profile files carry no updatedAt; the list must not 500.
        Path(self.data_dir, "profiles", "legacy.json").write_text(
            '{"displayName":"L","username":"u12345678"}', encoding="utf-8"
        )
        with self.TestClient(self.appmod.app, raise_server_exceptions=False) as c:
            r = c.get("/api/profiles")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(len(r.json()["profiles"]), 1)

    def test_auth_disable_env_token_returns_400_not_500(self) -> None:
        os.environ["CMCC_WEBUI_TOKEN"] = "envsecret"
        try:
            with self.TestClient(self.appmod.app, raise_server_exceptions=False) as c:
                r = c.post(
                    "/api/auth/disable", headers={"Authorization": "Bearer envsecret"}
                )
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json()["error"]["code"], "ENV_TOKEN")
        finally:
            os.environ.pop("CMCC_WEBUI_TOKEN", None)

    def test_auth_disable_file_token_succeeds(self) -> None:
        with self.TestClient(self.appmod.app, raise_server_exceptions=False) as c:
            c.post("/api/auth/setup", json={"token": "filesecret"})
            r = c.post(
                "/api/auth/disable",
                headers={"Authorization": "Bearer filesecret"},
                json={"currentToken": "filesecret"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["disabled"])


class TestStopPaths(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("CMCC_WEBUI_TOKEN", None)
        _fresh_home()
        from starlette.testclient import TestClient
        import cmcc_cloud_alive.webui.app as appmod

        self.appmod = appmod
        self.TestClient = TestClient

    def test_stale_job_id_stop_does_not_kill_current_job(self) -> None:
        with self.TestClient(self.appmod.app, raise_server_exceptions=False) as c:
            c.post("/api/profiles", json={"displayName": "A", "username": "u1"})
            j1 = c.post(
                "/api/profiles/A/jobs", json={"protocol": "ZTE", "mode": "dry-run"}
            ).json()["job"]["jobId"]
            c.delete("/api/profiles/A/jobs/current")
            j2 = c.post(
                "/api/profiles/A/jobs", json={"protocol": "ZTE", "mode": "dry-run"}
            ).json()["job"]["jobId"]
            self.assertNotEqual(j1, j2)
            # stopping the STALE j1 must return j1's snapshot, not touch j2
            rs = c.post(f"/api/jobs/{j1}/stop")
            self.assertEqual(rs.status_code, 200)
            self.assertEqual(rs.json()["job"]["jobId"], j1)
            prof = c.get("/api/profiles/A").json()["profile"]
            self.assertEqual(prof["jobId"], j2)
            self.assertEqual(prof["jobStatus"], "running")
            c.delete("/api/profiles/A/jobs/current")


class TestSSECrossThread(unittest.TestCase):
    def test_worker_thread_emit_wakes_consumer_immediately(self) -> None:
        from cmcc_cloud_alive.webui.orchestrator import Orchestrator

        async def run() -> float:
            o = Orchestrator()
            o.bind_loop(asyncio.get_running_loop())
            q = o.subscribe()

            def worker() -> None:
                time.sleep(0.15)
                o._emit("job_log", {"jobId": "j", "line": "round1"})

            threading.Thread(target=worker, daemon=True).start()
            t0 = time.time()
            await asyncio.wait_for(q.get(), timeout=5.0)
            return time.time() - t0

        _fresh_home()
        dt = asyncio.run(run())
        # buggy path only wakes on the 5s timeout; fixed path ~0.15s
        self.assertLess(dt, 1.0)


class TestFakeParity(unittest.TestCase):
    def test_fake_has_clear_logs_and_usid_param(self) -> None:
        _fresh_home()
        from cmcc_cloud_alive.webui.orch_runtime import FakeOrchestrator

        f = FakeOrchestrator()
        sp = Path(tempfile.mkdtemp()) / "p.json"
        sp.write_text("{}", encoding="utf-8")
        job = f.start_job("p1", sp, protocol="ZTE", mode="dry-run", user_service_id="u9")
        self.assertEqual(job["userServiceId"], "u9")
        self.assertTrue(hasattr(f, "clear_logs"))
        self.assertTrue(f.clear_logs(profile_id="p1")["ok"])


class TestFlockLeak(unittest.TestCase):
    def test_lock_released_after_build_cmd_failure(self) -> None:
        _fresh_home()
        from cmcc_cloud_alive.webui.orchestrator import Orchestrator

        o = Orchestrator()
        sp = Path(tempfile.mkdtemp()) / "p1.json"
        sp.write_text("{}", encoding="utf-8")  # no userServiceId -> _build_cmd raises
        with self.assertRaises(RuntimeError):
            o.start_job("p1", sp, protocol="ZTE", mode="live")
        # after the failure the flock must be free so a fixed profile can start
        sp.write_text(json.dumps({"userServiceId": "u1"}), encoding="utf-8")
        job = o.start_job("p1", sp, protocol="ZTE", mode="live", user_service_id="u1")
        try:
            self.assertEqual(job["status"], "running")
        finally:
            o.stop_job("p1")


class TestContractFixes(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("CMCC_WEBUI_TOKEN", None)
        _fresh_home()
        from starlette.testclient import TestClient
        import cmcc_cloud_alive.webui.app as appmod

        self.appmod = appmod
        self.TestClient = TestClient

    def test_select_desktop_rejects_empty_body(self) -> None:
        with self.TestClient(self.appmod.app, raise_server_exceptions=False) as c:
            c.post("/api/profiles", json={"displayName": "D", "username": "u1"})
            self.assertEqual(c.post("/api/profiles/D/select-desktop", json={}).status_code, 400)
            r = c.post(
                "/api/profiles/D/select-desktop",
                json={"userServiceId": "2663816", "protocol": "SCG"},
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["profile"]["userServiceId"], "2663816")
            self.assertEqual(r.json()["profile"]["protocol"], "SCG")


class TestSharedToken(unittest.TestCase):
    def test_non_login_sync_does_not_clobber_newer_shared_token(self) -> None:
        _fresh_home()
        from cmcc_cloud_alive.webui import handlers as H

        H._sync_shared_account(
            {"username": "acct1", "sohoToken": "OLD"}, allow_token_overwrite=True
        )
        H._sync_shared_account(
            {"username": "acct1", "sohoToken": "NEW"}, allow_token_overwrite=True
        )
        # a later non-login start/patch with a stale token must NOT overwrite NEW
        H._sync_shared_account({"username": "acct1", "sohoToken": "OLD"})
        shared = H._read_state(H._shared_account_path("acct1"))
        self.assertEqual(shared.get("sohoToken"), "NEW")


class TestRound3WebUIRegressions(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("CMCC_WEBUI_TOKEN", None)
        _fresh_home()
        from starlette.testclient import TestClient
        import cmcc_cloud_alive.webui.app as appmod

        self.appmod = appmod
        self.TestClient = TestClient

    def test_patch_display_name_persists_without_affecting_other_profile(self) -> None:
        with self.TestClient(self.appmod.app, raise_server_exceptions=False) as c:
            r1 = c.post("/api/profiles", json={"displayName": "DemoA", "username": "uA"})
            r2 = c.post("/api/profiles", json={"displayName": "DemoB", "username": "uB"})
            self.assertIn(r1.status_code, (200, 201))
            self.assertIn(r2.status_code, (200, 201))
            pid_a = r1.json()["profile"]["id"]
            pid_b = r2.json()["profile"]["id"]

            rp = c.patch(
                f"/api/profiles/{pid_a}",
                json={
                    "displayName": "DemoA-Renamed",
                    "intervalMin": 15,
                    "trafficSec": 90,
                    "mode": "once",
                },
            )
            self.assertEqual(rp.status_code, 200)
            self.assertEqual(rp.json()["profile"]["displayName"], "DemoA-Renamed")
            self.assertEqual(rp.json()["profile"]["intervalMin"], 15)
            self.assertEqual(rp.json()["profile"]["trafficSec"], 90)
            self.assertEqual(rp.json()["profile"]["mode"], "once")

            # Invalid intervalMin must return 400
            rbad = c.patch(f"/api/profiles/{pid_a}", json={"intervalMin": 0})
            self.assertEqual(rbad.status_code, 400)

            rl = c.get("/api/profiles")
            self.assertEqual(rl.status_code, 200)
            by_id = {p["id"]: p for p in rl.json()["profiles"]}
            self.assertEqual(by_id[pid_a]["displayName"], "DemoA-Renamed")
            self.assertEqual(by_id[pid_a]["intervalMin"], 15)
            self.assertEqual(by_id[pid_a]["trafficSec"], 90)
            self.assertEqual(by_id[pid_a]["mode"], "once")
            self.assertEqual(by_id[pid_b]["displayName"], "DemoB")
            self.assertEqual(by_id[pid_b]["intervalMin"], 5)

    def test_static_frontend_round3_contracts_and_build_parity(self) -> None:
        static_dir = Path(__file__).resolve().parent.parent / "cmcc_cloud_alive" / "webui" / "static"
        html = (static_dir / "index.html").read_text(encoding="utf-8")
        app_js = (static_dir / "app.js").read_text(encoding="utf-8")
        src_dir = static_dir / "src"
        parts = sorted(src_dir.glob("[0-9][0-9]_*.js"))
        built = "".join(p.read_text(encoding="utf-8") for p in parts)
        self.assertEqual(app_js, built, "static/app.js must match concatenated src/*.js")

        # P1: password inputs default to type=password (no plaintext default)
        self.assertIn('type="password" name="password" id="c-password"', html)
        self.assertNotIn('type="text" name="password" id="c-password"', html)
        self.assertIn('type="password" autocomplete="new-password"', app_js)
        self.assertIn('data-act="toggle-password"', app_js)

        # P1: timeout cleared in finally after res.text(), non-JSON/ok:false rejected
        self.assertIn("INVALID_RESPONSE", app_js)
        self.assertIn("await res.text()", app_js)

        # P1: onRefreshLogs calls loadLogs instead of clearing local state
        self.assertIn("async function onRefreshLogs", app_js)
        self.assertIn("await loadLogs(pid, false", app_js)

        # P1: onSave sends PATCH with displayName
        self.assertIn('method: "PATCH"', app_js)

        # P2: clearGlobalLogs waits for DELETE before clearing DOM
        self.assertIn('await api("/api/global-logs", { method: "DELETE"', app_js)

        # P2: top refresh skips per-card log fetches in renderCards
        self.assertIn("skipLogFetch: true", app_js)

        # UX: cards above composer + filter pills + sync status + explicit log expand
        self.assertLess(html.index('id="timeline"'), html.index('id="composer"'))
        self.assertIn('id="sync-status"', html)
        self.assertIn('id="btn-expand-global-log"', html)

        # Dark mode contracts: .btn-stop, .btn-danger, bare .btn, .desk-seg-item
        app_css = (static_dir / "app.css").read_text(encoding="utf-8")
        self.assertIn('html[data-theme="dark"] .btn-stop', app_css)
        self.assertIn('html[data-theme="dark"] .btn-danger', app_css)
        self.assertIn('html[data-theme="dark"] .desk-seg-item', app_css)


class TestRouterPerformanceAndAutoResume(unittest.TestCase):
    def test_atomic_save_state_and_cached_ssl_contexts(self) -> None:
        from cmcc_cloud_alive import core

        d = _fresh_home()
        sp = Path(d) / "state.json"
        ns = core.argparse.Namespace(state=str(sp))
        core.save_state({"username": "u1", "sohoToken": "tok"}, ns)
        self.assertEqual(core.load_state(ns)["sohoToken"], "tok")
        self.assertEqual(list(Path(d).glob(".*.tmp")), [])
        self.assertIs(core._default_ssl_context(), core._default_ssl_context())
        self.assertIs(core._insecure_ssl_context(), core._insecure_ssl_context())

    def test_cag_mux_close_stops_reader_and_caps_buffer(self) -> None:
        import socket
        from cmcc_cloud_alive import zte_cag_mux

        a, b = socket.socketpair()
        try:
            mux = zte_cag_mux.CAGMux.open(a)
            link = zte_cag_mux.CAGMuxLink(mux, 1, b"\0" * 16, "t", "s")
            link._append(b"x" * (link._MAX_RBUF_BYTES + 4096))
            self.assertEqual(len(link._rbuf), link._MAX_RBUF_BYTES)
            mux.close()
            mux._reader.join(timeout=1.5)
            self.assertFalse(mux._reader.is_alive())
        finally:
            try:
                b.close()
            except OSError:
                pass

    def test_orchestrator_prunes_finished_jobs_and_resumes_desired(self) -> None:
        from unittest import mock
        from cmcc_cloud_alive.webui import handlers
        from cmcc_cloud_alive.webui.orchestrator import Orchestrator

        d = _fresh_home()
        o = Orchestrator()
        o._MAX_FINISHED_JOBS_MEM = 4
        o._MAX_JOB_DIRS_DISK = 3
        jroot = Path(d) / "jobs"
        jroot.mkdir(parents=True, exist_ok=True)
        for idx in range(7):
            (jroot / f"oldjob{idx}").mkdir(exist_ok=True)
            sp = Path(d) / f"p{idx}.json"
            sp.write_text('{"userServiceId":"u1"}', encoding="utf-8")
            j = o.start_job(f"p{idx}", sp, protocol="ZTE", mode="dry-run")
            o.stop_job(f"p{idx}")
            self.assertEqual(o.get_status(f"p{idx}")["status"], "idle")
        self.assertLessEqual(len(o.list_jobs()), 4)
        self.assertLessEqual(len(list(jroot.iterdir())), 3)

        # keepaliveDesired auto-resume check
        prof_path = handlers.profiles_dir() / "card1.json"
        prof_path.parent.mkdir(parents=True, exist_ok=True)
        prof_path.write_text(
            '{"displayName":"Card1","username":"13800138000","password":"pw",'
            '"sohoToken":"tok","userServiceId":"svc-1","protocol":"SCG",'
            '"keepaliveDesired":true,"intervalMin":5,"trafficSec":60}',
            encoding="utf-8",
        )
        with mock.patch.object(handlers.ORCH, "get_status", return_value={"status": "idle"}), \
             mock.patch.object(handlers.ORCH, "start_job", return_value={"jobId": "r1"}) as m_start:
            resumed = handlers.resume_desired_profiles()
        self.assertEqual(resumed, 1)
        self.assertEqual(m_start.call_args.kwargs["protocol"], "SCG")
        self.assertEqual(m_start.call_args.kwargs["user_service_id"], "svc-1")

    def test_thread_backend_5_concurrent_cards_isolated_logs_and_fast_stop(self) -> None:
        import threading
        import time
        from unittest import mock
        from cmcc_cloud_alive import core, main as main_mod
        from cmcc_cloud_alive.webui.orchestrator import Orchestrator

        d = _fresh_home()
        o = Orchestrator()
        entered = threading.Barrier(5, timeout=5.0)

        def fake_keepalive(ns):
            usid = ns.user_service_id
            print(f"[card-{usid}] start proto={ns.protocol} mode={ns.mode} int={ns.interval_minutes} traf={ns.traffic_seconds}", flush=True)
            entered.wait()
            # Simulate long idle sleep that must wake immediately on stop_job()
            core.thread_sleep(60.0)
            print(f"[card-{usid}] bye", flush=True)
            return 0

        env_patch = {"CMCC_ORCH_BACKEND": "thread", "CMCC_ACCOUNT_SERIAL_SEC": "0"}
        with mock.patch.dict(os.environ, env_patch, clear=False), \
             mock.patch.object(main_mod, "cmd_simple_keepalive", side_effect=fake_keepalive), \
             mock.patch("cmcc_cloud_alive.logout.desktop_logout", return_value={"ok": True}):
            jobs = []
            for idx in range(5):
                sp = Path(d) / f"card_{idx}.json"
                sp.write_text(f'{{"userServiceId":"usid-{idx}","username":"1380000000{idx}"}}', encoding="utf-8")
                j = o.start_job(
                    f"p{idx}",
                    sp,
                    protocol="SCG" if idx % 2 else "ZTE",
                    mode="live",
                    extra_args=["--interval-minutes", "5", "--traffic-seconds", "60", "--mode", "2"],
                    user_service_id=f"usid-{idx}",
                )
                self.assertEqual(j["backend"], "thread")
                jobs.append((f"p{idx}", f"usid-{idx}", j["jobId"]))

            # Wait briefly for all 5 threads to log their start line
            deadline = time.time() + 4.0
            while time.time() < deadline:
                if all(
                    any(f"[card-{usid}] start" in x.get("line", "") for x in o.recent_logs(job_id=jid))
                    for _pid, usid, jid in jobs
                ):
                    break
                time.sleep(0.05)

            # Assert strict per-card stdout isolation and zero worker.log files on disk
            for pid, usid, jid in jobs:
                lines = [x.get("line", "") for x in o.recent_logs(job_id=jid)]
                text = "\n".join(lines)
                self.assertIn(f"[card-{usid}] start", text)
                for _opid, other_usid, _ojid in jobs:
                    if other_usid != usid:
                        self.assertNotIn(f"[card-{other_usid}]", text)
            self.assertEqual(list((Path(d) / "jobs").glob("*/worker.log")), [])

            # Stopping all 5 cards must wake them immediately (not wait 60s)
            t0 = time.monotonic()
            for pid, _usid, _jid in jobs:
                res = o.stop_job(pid)
                self.assertEqual(res["status"], "stopped")
            self.assertLess(time.monotonic() - t0, 3.0)

    def test_kpi_hooks_thread_local_and_concurrent_merge_state(self) -> None:
        import threading
        from cmcc_cloud_alive import core, kpi_hooks

        barrier = threading.Barrier(2, timeout=5.0)
        seen = {}
        errors = []

        def kpi_worker(tag: str) -> None:
            try:
                c = kpi_hooks.start_session(session_tag=tag)
                barrier.wait()
                c.note_hold_heartbeat()
                seen[tag] = kpi_hooks.get_active().session_tag
            except Exception as e:
                errors.append(e)
            finally:
                kpi_hooks.end_session(flush=False)

        t1 = threading.Thread(target=kpi_worker, args=("card-A",))
        t2 = threading.Thread(target=kpi_worker, args=("card-B",))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(seen, {"card-A": "card-A", "card-B": "card-B"})

        d = _fresh_home()
        sp = Path(d) / "shared.json"
        sp.write_text("{}", encoding="utf-8")
        b5 = threading.Barrier(5, timeout=5.0)
        m_errors = []

        def merge_worker(idx: int) -> None:
            try:
                b5.wait()
                for step in range(5):
                    core.merge_state({f"k_{idx}_{step}": idx}, sp)
            except Exception as e:
                m_errors.append(e)

        threads = [threading.Thread(target=merge_worker, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        self.assertEqual(m_errors, [])
        final_state = core.load_state(sp)
        self.assertEqual(len(final_state), 25)


if __name__ == "__main__":
    unittest.main()
