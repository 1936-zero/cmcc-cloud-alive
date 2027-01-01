"""Multi-profile keepalive job orchestrator (J2).

Parent-process only. Does NOT run keepalive loops on the ASGI event-loop
thread. Default mode is live (real child). dry-run only when mode explicitly
set to dry-run. #862 removed CMCC_WEBUI_ALLOW_LIVE gate.

Public method names match app.FakeOrchestrator so J3 `_load_orchestrator`
swaps in automatically.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = ["Orchestrator", "FakeBackend", "ThreadBackend", "live_allowed"]


def _now_iso() -> str:
    # HARD_GATE#861: Shanghai wall clock so orch stamps match child short_time().
    # Previous UTC "...Z" made card logs jump 8h (e.g. 21:xx child vs 13:xx orch).
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def live_allowed() -> bool:
    """#862: LIVE always on — no CMCC_WEBUI_ALLOW_LIVE gate (debug = real)."""
    return True


def _data_dir() -> Path:
    """Unified durable root shared with CLI + WebUI app (X8).

    Matches ``cmcc_cloud_alive.webui.app._data_dir`` and core
    ``DEFAULT_DATA_DIR`` (``$HOME/.cmcc-cloud-alive``; Docker HOME=/data
    → ``/data/.cmcc-cloud-alive``).
    """
    explicit = os.environ.get("CMCC_DATA_DIR")
    if explicit:
        p = Path(explicit)
        if p.name == ".cmcc-cloud-alive":
            return p
        return p / ".cmcc-cloud-alive"
    raw = os.environ.get("CMCC_ALIVE_HOME") or os.environ.get("HOME") or str(Path.home())
    home = Path(raw)
    if home.name == ".cmcc-cloud-alive":
        return home
    return home / ".cmcc-cloud-alive"


def _jobs_dir() -> Path:
    d = _data_dir() / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _spawn_cwd() -> str:
    """Working directory for LIVE child processes (HARD_GATE#870 family).

    Must NOT be ``/app`` (cwd-first import would shadow site-packages). Prefer
    the durable home that owns ``.cmcc-cloud-alive`` so custom ``HOME`` /
    ``CMCC_ALIVE_HOME`` / ``CMCC_DATA_DIR`` deployments work even when the
    legacy hard-coded ``/data`` path is missing. Official images still use
    ``HOME=/data`` + volume ``cmcc_data:/data``; missing volume is a
    persistence issue, not necessarily ENOENT.
    """
    data = _data_dir().resolve()
    # _data_dir() normally ends with ``.cmcc-cloud-alive``; parent is the home.
    cand = data.parent if data.name == ".cmcc-cloud-alive" else data
    # Never spawn with package/source tree as cwd (shadowing risk).
    try:
        if cand.resolve() == Path("/app").resolve():
            alt = Path(os.environ.get("HOME") or "/tmp")
            cand = Path("/tmp") if alt.resolve() == Path("/app").resolve() else alt
    except OSError:
        cand = Path("/tmp")
    try:
        cand.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Last resort: system temp still beats a missing hard-coded /data.
        cand = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or "/tmp")
        cand.mkdir(parents=True, exist_ok=True)
    return str(cand)


def _redact_line(line: str) -> str:
    """Strip obvious secret-ish tokens from log lines (never echo passwords)."""
    low = line.lower()
    for key in ("password", "passwd", "token", "secret", "authorization", "cookie"):
        if key in low:
            return f"[redacted:{key}]"
    return line[:2000]


def _fake_short_time() -> str:
    """Shanghai-style stamp matching core.short_time without importing CLI core."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _usid_from_state(state_path: Path) -> str:
    """Best-effort userServiceId from profile state JSON (dry-run markers only)."""
    try:
        raw = Path(state_path).read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict):
            usid = (
                data.get("userServiceId")
                or data.get("selectedUserServiceId")
                or data.get("user_service_id")
                or ""
            )
            if usid:
                return str(usid)
    except Exception:
        pass
    return "dry-run-svc"


def _live_creds_from_state(state_path: Path) -> Dict[str, str]:
    """Read username/password/usid from profile state for non-interactive live spawn.

    simple-keepalive --non-interactive needs argv credentials
    (main.py raises without --password). Values stay out of orch log lines; only the
    child argv carries them (Popen cmd is not logged).
    """
    out: Dict[str, str] = {}
    try:
        raw = Path(state_path).read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        return out
    if not isinstance(data, dict):
        return out
    username = data.get("username") or data.get("phone") or ""
    password = data.get("password") or ""
    usid = (
        data.get("userServiceId")
        or data.get("selectedUserServiceId")
        or data.get("user_service_id")
        or ""
    )
    if username:
        out["username"] = str(username)
    if password:
        out["password"] = str(password)
    if usid:
        out["user_service_id"] = str(usid)
    return out



def _account_key_from_state(state_path: Path) -> str:
    """Normalize phone/username for same-account SCG first-connect serial gate."""
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    raw = (
        data.get("username")
        or data.get("phone")
        or data.get("mobile")
        or data.get("account")
        or ""
    )
    s = str(raw).strip()
    if not s:
        return ""
    # digits-only phone form when possible
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 11:
        return digits[-11:]
    return s.lower()


class FakeBackend:
    """In-process dry-run backend: mirrors simple-keepalive interactive lines."""

    name = "fake"

    def __init__(
        self,
        orch: "Orchestrator",
        job_id: str,
        stop_evt: threading.Event,
        protocol: str = "ZTE",
        traffic_sec: Optional[int] = None,
        user_service_id: str = "dry-run-svc",
    ) -> None:
        self.orch = orch
        self.job_id = job_id
        self.stop_evt = stop_evt
        self.protocol = (protocol or "ZTE").upper()
        if self.protocol not in ("ZTE", "SCG"):
            self.protocol = "ZTE"
        self.traffic_sec = int(traffic_sec) if traffic_sec and int(traffic_sec) > 0 else 60
        self.user_service_id = user_service_id or "dry-run-svc"
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name=f"fake-job-{self.job_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self.stop_evt.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)

    def pid(self) -> Optional[int]:
        return None

    def _stamp(self) -> str:
        return _fake_short_time()

    def _emit_round(self, round_no: int) -> None:
        """Emit one simple-keepalive interactive round (CLI-shaped, no LIVE)."""
        proto = self.protocol
        kind = proto.lower()
        duration_cfg = self.traffic_sec
        duration_done = f"{float(duration_cfg) + 0.42:.2f}"
        stage_done = f"{kind}-keepalive-done"
        usid = self.user_service_id
        if proto == "SCG":
            hand = (
                f"[{self._stamp()}] 第{round_no}轮SCG保活：手选SCG，调用纯Python SCG协议 "
                f"duration={duration_cfg}s userServiceId={usid}"
            )
            done = (
                f"[{self._stamp()}] 第{round_no}轮SCG保活完成 "
                f"kind={kind} ok=True stage={stage_done} duration={duration_done}s"
            )
        else:
            hand = (
                f"[{self._stamp()}] 第{round_no}轮ZTE保活：手选ZTE，调用长测同款CAG/mux/raw-SPICE "
                f"duration={duration_cfg}s userServiceId={usid}"
            )
            done = (
                f"[{self._stamp()}] 第{round_no}轮ZTE保活完成 "
                f"kind={kind} ok=True stage={stage_done} duration={duration_done}s"
            )
        status = f"[{self._stamp()}] 云桌面状态：开机运行中"
        for line in (hand, done, status):
            if self.stop_evt.is_set():
                return
            self.orch._append_log(self.job_id, line)

    def _run(self) -> None:
        # Mirror simple-keepalive interactive boot/loop banners only.
        self.orch._append_log(
            self.job_id,
            "[orch] dry-run backend=fake (no LIVE child; simulated simple-keepalive lines)",
        )
        script = [
            "爱家移动云电脑",
            f"  协议：{self.protocol}",
            "[首次开机检查] 云电脑已运行，跳过开机，马上进入第一轮保活。",
            (
                f"进入保活循环：模式=永久 协议={self.protocol} "
                f"间隔=5分钟 单轮流量={self.traffic_sec}s"
            ),
        ]
        for line in script:
            if self.stop_evt.is_set():
                break
            self.orch._append_log(self.job_id, line)
            if self.stop_evt.wait(0.15):
                break

        round_no = 0
        while not self.stop_evt.is_set():
            round_no += 1
            self._emit_round(round_no)
            wait_s = 0.35 if round_no < 3 else 2.0
            if self.stop_evt.wait(wait_s):
                break
            if not self.stop_evt.is_set():
                self.orch._append_log(
                    self.job_id,
                    f"[{self._stamp()}] 云桌面状态：开机运行中",
                )
        self.orch._append_log(self.job_id, "[orch] dry-run backend stopped")


class SubprocessBackend:
    """LIVE child: python -m cmcc_cloud_alive --state <path> simple-keepalive ...

    Constructed when mode=live (always allowed after #862).
    """

    name = "subprocess"

    def __init__(
        self,
        orch: "Orchestrator",
        job_id: str,
        state_path: Path,
        protocol: str,
        extra_args: Optional[List[str]],
        stop_evt: threading.Event,
        log_path: Path,
        lock_path: Path,
        user_service_id: Optional[str] = None,
    ) -> None:
        self.orch = orch
        self.job_id = job_id
        self.state_path = state_path
        self.protocol = protocol
        self.extra_args = list(extra_args or [])
        self.stop_evt = stop_evt
        self.log_path = log_path
        self.lock_path = lock_path
        # HARD_GATE#868: per-card usid override (shared state holds token only)
        self.user_service_id = (user_service_id or "").strip() or None
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._lock_fd: Optional[int] = None

    def start(self) -> None:
        self._acquire_lock()
        # Everything between acquiring the lock and a successful spawn must
        # release the lock on failure — otherwise _build_cmd() raising (e.g.
        # "state missing userServiceId") leaks the flock and the profile is
        # permanently unstartable until the WebUI restarts.
        try:
            cmd = self._build_cmd()
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_f = open(self.log_path, "a", encoding="utf-8")  # noqa: SIM115 — kept open for child lifetime
        except Exception:
            self._release_lock()
            raise
        try:
            # HARD_GATE#870: never inherit a cwd that shadows site-packages with
            # stale /app/cmcc_cloud_alive (python -m prefers cwd first).
            # cwd follows HOME/data-dir parent (mkdir); not hard-coded /data.
            self._proc = subprocess.Popen(
                cmd,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=_spawn_cwd(),
                env=self._child_env(),
            )
        except Exception as e:
            log_f.close()
            self._release_lock()
            raise RuntimeError(f"spawn failed: {e}") from e
        self.orch._append_log(
            self.job_id,
            f"[orch] live spawned pid={self._proc.pid} protocol={self.protocol} state={self.state_path.name}",
        )
        self._thread = threading.Thread(
            target=self._watch,
            args=(log_f,),
            name=f"live-job-{self.job_id}",
            daemon=True,
        )
        self._thread.start()

    @staticmethod
    def _signal_proc(proc: "subprocess.Popen", hard: bool) -> None:
        """Signal the child. POSIX: whole session group (start_new_session=True).
        Windows has no killpg/SIGKILL/process-group, so fall back to
        terminate()/kill() — os.killpg would raise AttributeError there and
        (uncaught) leave the child alive while the job is marked stopped."""
        killpg = getattr(os, "killpg", None)
        if killpg is not None:
            sig = getattr(signal, "SIGKILL", signal.SIGTERM) if hard else signal.SIGTERM
            try:
                killpg(proc.pid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass  # fall through to per-process terminate/kill
        try:
            proc.kill() if hard else proc.terminate()
        except Exception:
            pass

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_evt.set()
        proc = self._proc
        if proc and proc.poll() is None:
            self._signal_proc(proc, hard=False)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._signal_proc(proc, hard=True)
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
        self._release_lock()

    def pid(self) -> Optional[int]:
        if self._proc is None:
            return None
        # None once the child has exited so the UI never shows a stale PID that
        # the OS may have since reused for an unrelated process.
        return self._proc.pid if self._proc.poll() is None else None

    def _build_cmd(self) -> List[str]:
        # LIVE child matches Python simple interactive path:
        # simple-keepalive -> _simple_run_keepalive -> _simple_forced_keepalive(ZTE|SCG).
        # HARD_GATE#868: card usid override wins; shared acct_*.json supplies token/creds.
        creds = _live_creds_from_state(self.state_path)
        usid = (self.user_service_id or "") or (creds.get("user_service_id") or "")
        if not usid:
            raise RuntimeError("state missing userServiceId/selectedUserServiceId")
        proto = (self.protocol or "ZTE").upper()
        if proto not in ("ZTE", "SCG"):
            proto = "ZTE"
        cmd = [
            sys.executable,
            "-m",
            "cmcc_cloud_alive",
            "--state",
            str(self.state_path),
            "simple-keepalive",
            "--user-service-id",
            str(usid),
            "--protocol",
            proto,
        ]
        # extra_args already carries --interval-minutes/--traffic-seconds/--mode
        cmd.extend(self.extra_args)
        return cmd

    def _child_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["CMCC_ORCH_JOB_ID"] = self.job_id
        env["CMCC_ORCH_PROTOCOL"] = self.protocol
        # HARD_GATE#870: drop PYTHONPATH so spawn cwd cannot re-introduce /app
        # package shadowing of site-packages (invalid choice: simple-keepalive).
        env.pop("PYTHONPATH", None)
        # LIVE child stdout is a file; force line-buffer so path/progress
        # appear in worker.log / card UI immediately (not only at exit).
        env["PYTHONUNBUFFERED"] = "1"
        # Container must not send SPICE/SCG via HTTP(S) proxy (user hard rule).
        for k in (
            "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
            "all_proxy", "ALL_PROXY", "ftp_proxy", "FTP_PROXY",
        ):
            env.pop(k, None)
        # Prefer direct for all destinations when a proxy-capable stack is present.
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
        # Ensure child does not inherit a webui token requirement that confuses CLI
        return env

    def _acquire_lock(self) -> None:
        # Cross-platform: fcntl is Unix-only; Windows uses msvcrt (same as token.py).
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                # Ensure at least 1 byte so msvcrt.locking has a range.
                try:
                    if os.fstat(fd).st_size < 1:
                        os.write(fd, b"\0")
                        os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as e:
            try:
                os.close(fd)
            except OSError:
                pass
            raise RuntimeError(f"PROFILE_LOCK: {e}") from e
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        self._lock_fd = fd

    def _release_lock(self) -> None:
        fd = self._lock_fd
        self._lock_fd = None
        if fd is None:
            return
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            if self.lock_path.is_file():
                self.lock_path.unlink()
        except Exception:
            pass

    _MAX_LOG_FILE_BYTES = 1024 * 1024  # 1 MiB cap on router flash

    def _watch(self, log_f: Any) -> None:
        """Incremental tail of child stdout file → ring buffer as Python-raw lines.

        Card UI dumps `x.line` only. Do NOT prefix child lines with `[live]`;
        multi-line bursts must all pass through (not last-line-only).
        """
        proc = self._proc
        offset = 0
        pending = ""
        try:
            # Start at EOF so we only stream post-spawn output (spawn meta is [orch]).
            try:
                if self.log_path.is_file():
                    offset = self.log_path.stat().st_size
            except Exception:
                offset = 0
            while proc and proc.poll() is None and not self.stop_evt.is_set():
                try:
                    offset, pending = self._drain_log(offset, pending)
                except Exception:
                    pass
                if self.stop_evt.wait(1.0):
                    break
            # Final drain after child exit / stop
            try:
                offset, pending = self._drain_log(offset, pending, final=True)
            except Exception:
                pass
            rc = proc.returncode if proc else None
            if self.stop_evt.is_set():
                self.orch._mark_stopped(self.job_id, detail="stopped by API", exit_code=rc)
            else:
                status = "stopped" if rc == 0 else "error"
                self.orch._mark_stopped(
                    self.job_id,
                    detail=f"child exited rc={rc}",
                    exit_code=rc,
                    status=status,
                )
                if rc == -9:
                    self.orch._append_log(
                        self.job_id,
                        "[orch] 提示：rc=-9 表示子进程被系统强杀(SIGKILL)，常见原因为容器内存限额不足(OOM)；建议增大 --memory 或启用 CMCC_ORCH_BACKEND=thread",
                    )
        finally:
            try:
                log_f.close()
            except Exception:
                pass
            self._release_lock()

    def _drain_log(self, offset: int, pending: str, *, final: bool = False) -> tuple:
        """Read new bytes from log_path; append complete lines as raw (redacted) text."""
        try:
            st_size = self.log_path.stat().st_size
        except OSError:
            return offset, pending
        if st_size < offset:
            offset = 0
        if st_size == offset:
            if final and pending.strip():
                self.orch._append_log(self.job_id, pending.rstrip("\r\n"))
                pending = ""
            return offset, pending
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as rf:
            rf.seek(offset)
            chunk = rf.read()
            offset = rf.tell()
        if not chunk:
            if final and pending.strip():
                self.orch._append_log(self.job_id, pending.rstrip("\r\n"))
                pending = ""
            return offset, pending
        data = pending + chunk
        lines = data.splitlines(keepends=True)
        if lines and not lines[-1].endswith(("\n", "\r")):
            pending = lines.pop()
        else:
            pending = ""
        for raw in lines:
            line = raw.rstrip("\r\n")
            if line == "":
                continue
            # Raw child stdout only — _append_log already redacts secrets.
            self.orch._append_log(self.job_id, line)
        if final and pending.strip():
            self.orch._append_log(self.job_id, pending.rstrip("\r\n"))
            pending = ""
        # Cap on-disk worker.log to avoid filling small OpenWrt router flash;
        # child stdout is opened in O_APPEND mode so next write lands at offset 0.
        if not final and offset > self._MAX_LOG_FILE_BYTES:
            try:
                os.truncate(self.log_path, 0)
                offset = 0
            except OSError:
                pass
        return offset, pending


class _ThreadStdoutRouter:
    """Thread-aware sys.stdout proxy routing worker print() calls to per-job logs.

    Non-worker threads pass directly through to the wrapped original stdout.
    """

    def __init__(self, orig: Any) -> None:
        self._orig = orig
        self._lock = threading.Lock()
        self._routes: Dict[int, Any] = {}
        self._pending: Dict[int, str] = {}

    def register(self, tid: int, orch: "Orchestrator", job_id: str) -> None:
        with self._lock:
            self._routes[tid] = (orch, job_id)
            self._pending[tid] = ""

    def unregister(self, tid: int) -> None:
        rem = ""
        route = None
        with self._lock:
            route = self._routes.pop(tid, None)
            rem = self._pending.pop(tid, "")
        if route and rem.strip():
            orch, job_id = route
            try:
                orch._append_log(job_id, rem.rstrip("\r\n"))
            except Exception:
                pass

    def write(self, s: str) -> int:
        if not s:
            return 0
        tid = threading.get_ident()
        with self._lock:
            route = self._routes.get(tid)
            if route is None:
                orig = self._orig
            else:
                data = self._pending.get(tid, "") + str(s)
                lines = data.splitlines(keepends=True)
                if lines and not lines[-1].endswith(("\n", "\r")):
                    self._pending[tid] = lines.pop()
                else:
                    self._pending[tid] = ""
                orig = None
        if route is None:
            return orig.write(s)
        orch, job_id = route
        for raw in lines:
            line = raw.rstrip("\r\n")
            if line == "":
                continue
            try:
                orch._append_log(job_id, line)
            except Exception:
                pass
        return len(s)

    def flush(self) -> None:
        tid = threading.get_ident()
        with self._lock:
            routed = tid in self._routes
        if not routed:
            self._orig.flush()

    def isatty(self) -> bool:
        return bool(getattr(self._orig, "isatty", lambda: False)())

    @property
    def encoding(self) -> str:
        return getattr(self._orig, "encoding", "utf-8")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._orig, name)


_STDOUT_ROUTER_LOCK = threading.Lock()
_STDOUT_ROUTER: Optional[_ThreadStdoutRouter] = None


def _ensure_stdout_router() -> _ThreadStdoutRouter:
    global _STDOUT_ROUTER
    with _STDOUT_ROUTER_LOCK:
        if _STDOUT_ROUTER is None or sys.stdout is not _STDOUT_ROUTER:
            orig = sys.stdout
            if isinstance(orig, _ThreadStdoutRouter):
                _STDOUT_ROUTER = orig
            else:
                _STDOUT_ROUTER = _ThreadStdoutRouter(orig)
                sys.stdout = _STDOUT_ROUTER
        return _STDOUT_ROUTER


def _card_log_limit() -> int:
    try:
        return max(20, min(500, int(os.getenv("CMCC_CARD_LOG_LINES", "500"))))
    except ValueError:
        return 500


def _live_backend_mode() -> str:
    raw = (os.environ.get("CMCC_ORCH_BACKEND") or "subprocess").strip().lower()
    if raw in ("thread", "threads", "inproc", "in-process", "inprocess"):
        return "thread"
    return "subprocess"


class ThreadBackend:
    """Low-memory in-process LIVE backend running cmd_simple_keepalive in a thread.

    Eliminates per-card Python interpreter overhead (~25 MB RSS per machine) so
    routers with small RAM (e.g. OpenWrt) can keep 5+ machines alive inside a
    single ~40 MB process with zero worker.log flash writes.
    """

    name = "thread"

    def __init__(
        self,
        orch: "Orchestrator",
        job_id: str,
        state_path: Path,
        protocol: str,
        extra_args: Optional[List[str]],
        stop_evt: threading.Event,
        lock_path: Path,
        user_service_id: Optional[str] = None,
        interval_sec: Optional[int] = None,
        traffic_sec: Optional[int] = None,
        duration_sec: Optional[int] = None,
    ) -> None:
        self.orch = orch
        self.job_id = job_id
        self.state_path = state_path
        self.protocol = (protocol or "ZTE").upper()
        if self.protocol not in ("ZTE", "SCG"):
            self.protocol = "ZTE"
        self.extra_args = list(extra_args or [])
        self.stop_evt = stop_evt
        self.lock_path = lock_path
        self.user_service_id = (user_service_id or "").strip() or None
        self.interval_sec = interval_sec
        self.traffic_sec = traffic_sec
        self.duration_sec = duration_sec
        self._thread: Optional[threading.Thread] = None
        self._lock_fd: Optional[int] = None

    def _resolve_args(self) -> Any:
        import types

        creds = _live_creds_from_state(self.state_path)
        usid = (self.user_service_id or "") or (creds.get("user_service_id") or "")
        if not usid:
            raise RuntimeError("state missing userServiceId/selectedUserServiceId")

        interval_minutes = max(1, int(self.interval_sec) // 60) if self.interval_sec else 5
        traffic_seconds = int(self.traffic_sec) if self.traffic_sec and int(self.traffic_sec) > 0 else 60
        simple_mode = "2" if (self.duration_sec is None or int(self.duration_sec) == 0) else "1"

        i = 0
        args = self.extra_args
        while i < len(args):
            tok = str(args[i])
            val = args[i + 1] if i + 1 < len(args) else None
            if tok == "--interval-minutes" and val is not None:
                try:
                    interval_minutes = max(1, int(val))
                except ValueError:
                    pass
                i += 2
                continue
            if tok == "--traffic-seconds" and val is not None:
                try:
                    traffic_seconds = max(1, int(val))
                except ValueError:
                    pass
                i += 2
                continue
            if tok == "--mode" and val is not None:
                simple_mode = str(val)
                i += 2
                continue
            i += 1

        return types.SimpleNamespace(
            state=str(self.state_path),
            user_service_id=str(usid),
            protocol=self.protocol,
            interval_minutes=interval_minutes,
            traffic_seconds=traffic_seconds,
            mode=simple_mode,
        )

    def _acquire_lock(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    if os.fstat(fd).st_size < 1:
                        os.write(fd, b"\0")
                        os.lseek(fd, 0, os.SEEK_SET)
                except OSError:
                    pass
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as e:
            try:
                os.close(fd)
            except OSError:
                pass
            raise RuntimeError(f"PROFILE_LOCK: {e}") from e
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        self._lock_fd = fd

    def _release_lock(self) -> None:
        fd = self._lock_fd
        self._lock_fd = None
        if fd is None:
            return
        try:
            if sys.platform.startswith("win"):
                import msvcrt

                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            if self.lock_path.is_file():
                self.lock_path.unlink()
        except Exception:
            pass

    def start(self) -> None:
        self._acquire_lock()
        try:
            ns = self._resolve_args()
            router = _ensure_stdout_router()
        except Exception:
            self._release_lock()
            raise
        self._thread = threading.Thread(
            target=self._run,
            args=(ns, router),
            name=f"live-thread-{self.job_id}",
            daemon=True,
        )
        self.orch._append_log(
            self.job_id,
            f"[orch] live thread started pid={os.getpid()} protocol={self.protocol} state={self.state_path.name}",
        )
        try:
            self._thread.start()
        except Exception:
            self._release_lock()
            raise

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_evt.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)
        if not (t and t.is_alive()):
            self._release_lock()

    def pid(self) -> Optional[int]:
        t = self._thread
        if t is None or not t.is_alive():
            return None
        return os.getpid()

    def _run(self, ns: Any, router: _ThreadStdoutRouter) -> None:
        tid = threading.get_ident()
        rc, detail = 1, "worker terminated"
        try:
            from cmcc_cloud_alive import core, main as main_mod

            router.register(tid, self.orch, self.job_id)
            core.set_thread_stop_event(self.stop_evt)
            try:
                if not self.stop_evt.is_set():
                    rc = int(main_mod.cmd_simple_keepalive(ns) or 0)
                    detail = f"worker exited rc={rc}"
            finally:
                core.set_thread_stop_event(None)
        except Exception as exc:
            detail = f"worker error: {type(exc).__name__}: {exc}"
        finally:
            router.unregister(tid)
            # Publish the terminal state only after the profile lock is available.
            self._release_lock()
            if self.stop_evt.is_set():
                rc, detail = 0, "stopped by API"
            self.orch._mark_stopped(
                self.job_id, detail=detail, exit_code=rc,
                status="stopped" if rc == 0 else "error",
            )


class Orchestrator:
    """In-memory job table + per-profile mutex + dry-run/LIVE backends."""

    # Page-level run log (not card/job scoped). Survives FE reload / tunnel re-open.
    _GLOBAL_LOG_LIMIT = 500

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._by_profile: Dict[str, str] = {}
        # userServiceId -> job_id (same desktop must not stack across cards)
        self._by_usid: Dict[str, str] = {}
        # same-account+same-protocol first-connect serial: "acct|proto" -> {jobId, t0, protocol}
        # HARD_GATE#871d-proto-serial1: cross-protocol (SCG vs ZTE) does NOT share the gate.
        self._account_scg_gate: Dict[str, Dict[str, Any]] = {}
        self._card_log_limit = _card_log_limit()
        self._log_buffers: Dict[str, List[Dict[str, str]]] = {}
        self._last_log_line: Dict[str, str] = {}
        # HARD_GATE#global-run-log: backend-owned page log (FE only mirrors)
        self._global_log: List[Dict[str, str]] = []
        self._subscribers: List[asyncio.Queue] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._backends: Dict[str, Any] = {}  # job_id -> backend
        self._stop_events: Dict[str, threading.Event] = {}
        self._load_global_log_from_disk()
        self._prune_finished_jobs()

    # ------------------------------------------------------------------
    # SSE / loop
    # ------------------------------------------------------------------

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    @staticmethod
    def _deliver(subs: List[asyncio.Queue], payload: Dict[str, Any]) -> None:
        for q in subs:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _emit(self, event: str, data: Dict[str, Any]) -> None:
        payload = {"event": event, "data": data}
        with self._lock:
            subs = list(self._subscribers)
        if not subs:
            return
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        # asyncio.Queue is not thread-safe: a bare put_nowait from a worker
        # thread appends to the queue but never wakes the loop selector, so the
        # SSE consumer only sees the event on its next timeout. Hop onto the
        # loop thread via call_soon_threadsafe so waiting get()s wake at once.
        if loop is not None and running is not loop:
            try:
                loop.call_soon_threadsafe(self._deliver, subs, payload)
                return
            except RuntimeError:
                pass  # loop closed/not running — best-effort direct put below
        self._deliver(subs, payload)

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(j) for j in self._jobs.values()]

    def get_status(self, profile_id: str) -> Dict[str, Any]:
        with self._lock:
            jid = self._by_profile.get(profile_id)
            if not jid:
                return {"profileId": profile_id, "status": "idle", "jobId": None}
            j = self._jobs.get(jid) or {}
            st = j.get("status", "unknown")
            # If mapping still points at a finished job (legacy / race),
            # report idle so profiles.jobStatus does not sticky-stop cards.
            if st not in ("running", "stopping", "pending", "starting", "alive"):
                if self._by_profile.get(profile_id) == jid:
                    self._by_profile.pop(profile_id, None)
                return {
                    "profileId": profile_id,
                    "status": "idle" if st in ("stopped", "stop", "exited", "unknown") else st,
                    "jobId": None,
                    "protocol": j.get("protocol"),
                    "pid": None,
                    "startedAt": j.get("startedAt"),
                    "lastJobId": jid,
                    "lastStatus": st,
                }
            return {
                "profileId": profile_id,
                "status": st,
                "jobId": jid,
                "protocol": j.get("protocol"),
                "pid": j.get("pid"),
                "startedAt": j.get("startedAt"),
            }

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(job_id)
            return dict(j) if j else None

    @staticmethod
    def _sticky_key(profile_id: str) -> str:
        """HARD_GATE#854: profile-sticky log buffer key (survives job remaps)."""
        return "p:" + str(profile_id)

    def recent_logs(
        self,
        job_id: Optional[str] = None,
        profile_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, str]]:
        """Return job/card logs only when scoped.

        HARD_GATE#768-B / ASSIGN#785#4: unscoped /api/logs must not flatten
        job buffers into page-level global log. Card logs stay profile/job scoped
        via /api/profiles/{id}/logs or ?profileId=/jobId=.

        HARD_GATE#854: prefer active job buffer; fall back / merge sticky profile
        buffer so logs reappear after clear even if job mapping races.
        """
        with self._lock:
            pid = profile_id
            if not job_id and profile_id:
                job_id = self._by_profile.get(profile_id)
            if not job_id and profile_id:
                # fallback: newest job for this profile that still has a buffer
                candidates = []
                for jid, job in self._jobs.items():
                    if (job or {}).get("profileId") == profile_id:
                        candidates.append((job.get("startedAt") or job.get("createdAt") or "", jid))
                if candidates:
                    candidates.sort()
                    job_id = candidates[-1][1]
                else:
                    # last resort: any buffer whose job table maps to profile
                    for jid, buf in self._log_buffers.items():
                        if str(jid).startswith("p:"):
                            continue
                        job = self._jobs.get(jid) or {}
                        if job.get("profileId") == profile_id and buf:
                            job_id = jid
                            break
            if not pid and job_id:
                pid = (self._jobs.get(job_id) or {}).get("profileId")
            job_lines = list(self._log_buffers.get(job_id, [])) if job_id else []
            sticky_lines: List[Dict[str, str]] = []
            if pid:
                sticky_lines = list(self._log_buffers.get(self._sticky_key(pid), []))
            if job_lines and sticky_lines:
                # merge by (at,line) preserving order, prefer sticky chronology then job
                seen = set()
                merged: List[Dict[str, str]] = []
                for entry in sticky_lines + job_lines:
                    key = (entry.get("at") or "", entry.get("line") or "")
                    if key in seen:
                        continue
                    seen.add(key)
                    merged.append(entry)
                return merged[-limit:]
            if job_lines:
                return job_lines[-limit:]
            if sticky_lines:
                return sticky_lines[-limit:]
            return []

    def recent_logs_batch(
        self,
        profile_ids: List[str],
        limit: int = 100,
    ) -> Dict[str, List[Dict[str, str]]]:
        """HARD_GATE#R2: multi-profile card logs in one call (poll batch).

        Each profile is resolved via recent_logs (sticky + active job merge).
        """
        out: Dict[str, List[Dict[str, str]]] = {}
        for raw in profile_ids or []:
            pid = str(raw or "").strip()
            if not pid:
                continue
            out[pid] = self.recent_logs(profile_id=pid, limit=limit)
        return out

    def forget_profile(self, profile_id: str) -> None:
        """A deleted card must not retain buffers or pass history to a new card."""
        with self._lock:
            ids = [jid for jid, job in self._jobs.items() if job.get("profileId") == profile_id]
            if any(jid in self._backends or jid in self._stop_events for jid in ids):
                return
            self._by_profile.pop(profile_id, None)
            for key in ids + [self._sticky_key(profile_id)]:
                self._jobs.pop(key, None)
                self._log_buffers.pop(key, None)
                self._last_log_line.pop(key, None)

    def clear_logs(
        self,
        job_id: Optional[str] = None,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """HARD_GATE#853/#854: really clear job+sticky card log buffers (not FE-only)."""
        with self._lock:
            if not job_id and profile_id:
                job_id = self._by_profile.get(profile_id)
            # also clear any historical buffers that still map to this profile
            targets = set()
            if job_id:
                targets.add(job_id)
            if profile_id:
                for jid, job in self._jobs.items():
                    if (job or {}).get("profileId") == profile_id:
                        targets.add(jid)
                # buffers may outlive job table; keep by_profile mapping job
                mapped = self._by_profile.get(profile_id)
                if mapped:
                    targets.add(mapped)
                # HARD_GATE#854: always clear sticky profile buffer even if no job map
                targets.add(self._sticky_key(profile_id))
            cleared = 0
            for jid in list(targets):
                buf = self._log_buffers.get(jid)
                if buf:
                    cleared += len(buf)
                # keep key present so live backend keeps appending to same buffer
                self._log_buffers[jid] = []
                self._last_log_line.pop(jid, None)
            # HARD_GATE#854: never drop by_profile mapping on clear (new logs must reattach)
            pid = profile_id
            if not pid and job_id:
                pid = (self._jobs.get(job_id) or {}).get("profileId")
            if pid:
                # ensure sticky key exists empty so subsequent appends dual-write cleanly
                self._log_buffers[self._sticky_key(pid)] = []
                self._last_log_line.pop(self._sticky_key(pid), None)
            if pid and pid not in self._by_profile and job_id:
                self._by_profile[pid] = job_id
            elif pid and job_id and self._by_profile.get(pid) not in targets and job_id in targets:
                # keep mapped id if it was a target (already mapped)
                pass
        if pid or job_id:
            self._emit(
                "job_log_cleared",
                {
                    "jobId": job_id,
                    "profileId": pid,
                    "cleared": cleared,
                    "at": _now_iso(),
                },
            )
        return {
            "ok": True,
            "jobId": job_id,
            "profileId": pid,
            "cleared": cleared,
        }

    # ------------------------------------------------------------------
    # Page-level global run log (not card/job; survives FE reload)
    # ------------------------------------------------------------------

    def _global_log_path(self) -> Path:
        d = _data_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return d / "webui_global.jsonl"

    def _load_global_log_from_disk(self) -> None:
        """Best-effort restore of page run log across process restarts."""
        path = self._global_log_path()
        if not path.is_file():
            return
        try:
            lines_out: List[Dict[str, str]] = []
            with path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    line = str(obj.get("line") or "")[:2000]
                    if not line:
                        continue
                    lines_out.append(
                        {
                            "at": str(obj.get("at") or _now_iso()),
                            "line": line,
                            "level": str(obj.get("level") or "info")[:32],
                        }
                    )
            if lines_out:
                self._global_log = lines_out[-self._GLOBAL_LOG_LIMIT :]
            self._global_log_disk_lines = len(lines_out)
        except Exception:
            pass

    def _persist_global_log_locked(self) -> None:
        """Rewrite durable jsonl under lock (caller holds self._lock)."""
        path = self._global_log_path()
        try:
            tmp = path.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                for item in self._global_log:
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            tmp.replace(path)
            self._global_log_disk_lines = len(self._global_log)
        except Exception:
            pass

    def _append_global_log_disk_locked(self, entry: Dict[str, str]) -> None:
        """Append one entry to durable jsonl; compact only when file exceeds 2x limit."""
        disk_lines = getattr(self, "_global_log_disk_lines", 0)
        if disk_lines >= self._GLOBAL_LOG_LIMIT * 2:
            self._persist_global_log_locked()
            return
        path = self._global_log_path()
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._global_log_disk_lines = disk_lines + 1
        except Exception:
            pass

    def append_global_log(
        self,
        line: str,
        *,
        level: str = "info",
        at: Optional[str] = None,
        emit: bool = True,
    ) -> Dict[str, str]:
        """Append one page-level run-log line; ring-buffer + disk + optional SSE."""
        entry = {
            "at": at or _now_iso(),
            "line": _redact_line(str(line or ""))[:2000],
            "level": str(level or "info")[:32],
        }
        with self._lock:
            self._global_log.append(entry)
            if len(self._global_log) > self._GLOBAL_LOG_LIMIT:
                self._global_log = self._global_log[-self._GLOBAL_LOG_LIMIT :]
            self._append_global_log_disk_locked(entry)
        if emit:
            self._emit("global_log", dict(entry))
        return dict(entry)

    def recent_global_logs(self, limit: int = 300) -> List[Dict[str, str]]:
        """Return newest-tail of page-level run log (unscoped, not job buffers)."""
        try:
            n = max(1, min(int(limit), self._GLOBAL_LOG_LIMIT))
        except Exception:
            n = 300
        with self._lock:
            return [dict(x) for x in self._global_log[-n:]]

    def clear_global_logs(self) -> Dict[str, Any]:
        """Clear page-level run log (memory + disk) and notify SSE clients."""
        with self._lock:
            cleared = len(self._global_log)
            self._global_log = []
            self._persist_global_log_locked()
        self._emit(
            "global_log_cleared",
            {"cleared": cleared, "at": _now_iso()},
        )
        return {"ok": True, "cleared": cleared}

    # ------------------------------------------------------------------
    # Start / stop
    # ------------------------------------------------------------------

    def start_job(
        self,
        profile_id: str,
        state_path: Path,
        protocol: str = "ZTE",
        extra_args: Optional[List[str]] = None,
        mode: str = "live",
        interval_sec: Optional[int] = None,
        traffic_sec: Optional[int] = None,
        duration_sec: Optional[int] = None,
        user_service_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        protocol = (protocol or "ZTE").upper()
        if protocol not in ("ZTE", "SCG"):
            raise ValueError("protocol must be ZTE or SCG")
        mode = (mode or "live").lower()
        # #848: 永久(live)/单轮(once|single) 都走真子进程；仅显式 dry-run 走 FakeBackend
        if mode in ("dry-run", "dryrun", "fake", "sim", "simulate"):
            mode = "dry-run"
        elif mode in ("live", "prod", "production", "once", "single", "forever", "permanent", "loop"):
            # #862: always allow live; gate removed
            mode = "live"
        else:
            # unknown -> live (real keepalive)
            mode = "live"

        state_path = Path(state_path)

        # HARD_GATE#871d-acct-serial1: same-account SCG live first-connect serial.
        # HARD_GATE#871d-acct-serial2: extend first-connect serial to ZTE live as well.
        # HARD_GATE#871d-proto-serial1: gate key = account|protocol — cross-protocol no wait.
        # HARD_GATE#871d-relogin-serial1: token/auth same-account re-login flock (see token.py).
        # Dual-card same login+same protocol thrash platform session if first-connect races; stagger ~75s.
        # dry-run skip. Blocks caller thread (app must asyncio.to_thread).
        account_key = ""
        gate_key = ""
        if protocol in ("SCG", "ZTE") and mode == "live":
            account_key = _account_key_from_state(state_path)
            if account_key:
                # same-account + same-protocol only; SCG vs ZTE run in parallel
                gate_key = f"{account_key}|{protocol}"
                serial_sec = float(
                    os.environ.get(
                        "CMCC_ACCOUNT_SERIAL_SEC",
                        os.environ.get("CMCC_SCG_ACCOUNT_SERIAL_SEC", "75"),
                    )
                    or "75"
                )
                if serial_sec < 0:
                    serial_sec = 0.0
                # wait until previous same-account+same-protocol live job's first-connect window ends
                while serial_sec > 0:
                    wait_more = 0.0
                    with self._lock:
                        gate = self._account_scg_gate.get(gate_key)
                        if not gate:
                            break
                        other_jid = str(gate.get("jobId") or "")
                        t0 = float(gate.get("t0") or 0.0)
                        other = self._jobs.get(other_jid) if other_jid else None
                        elapsed = time.time() - t0 if t0 else serial_sec
                        # free gate if other gone / not running / window elapsed
                        if (
                            not other
                            or other.get("status") not in ("running", "pending", "stopping")
                            or elapsed >= serial_sec
                        ):
                            if gate is self._account_scg_gate.get(gate_key):
                                # only drop if still same gate entry
                                if not other or other.get("status") not in ("running", "pending", "stopping"):
                                    self._account_scg_gate.pop(gate_key, None)
                            break
                        # same profile re-entry handled by PROFILE_IN_USE later
                        if other and other.get("profileId") == profile_id:
                            break
                        wait_more = min(serial_sec - elapsed, 1.0)
                        if wait_more <= 0:
                            break
                    if wait_more > 0:
                        time.sleep(wait_more)
                    else:
                        break

        with self._lock:
            existing = self._by_profile.get(profile_id)
            if existing and self._jobs.get(existing, {}).get("status") in ("running", "stopping"):
                raise RuntimeError("PROFILE_IN_USE")

            usid = (user_service_id or "").strip()
            if usid:
                old_jid = self._by_usid.get(usid)
                old_job = self._jobs.get(old_jid) if old_jid else None
                if (
                    old_job
                    and old_job.get("status") in ("running", "stopping")
                    and old_job.get("profileId") != profile_id
                ):
                    # Strategy 1: refuse stack same desktop on another card
                    raise RuntimeError("USID_IN_USE")

            live_backend = _live_backend_mode() if mode == "live" else "fake"
            job_id = uuid.uuid4().hex[:12]
            job = {
                "id": job_id,
                "jobId": job_id,
                "profileId": profile_id,
                "statePath": str(state_path),
                "protocol": protocol,
                "mode": mode,
                "status": "running",
                "pid": None,
                "startedAt": _now_iso(),
                "stoppedAt": None,
                "detail": (
                    "dry-run FakeBackend (no LIVE child)"
                    if mode == "dry-run"
                    else (
                        "live thread pending"
                        if live_backend == "thread"
                        else "live subprocess pending"
                    )
                ),
                "extraArgs": list(extra_args or []),
                "intervalSec": interval_sec,
                "trafficSec": traffic_sec,
                "durationSec": duration_sec,
                "backend": live_backend,
                "exitCode": None,
                "userServiceId": usid or None,
            }
            self._jobs[job_id] = job
            self._by_profile[profile_id] = job_id
            if usid:
                self._by_usid[usid] = job_id
            if account_key:
                job["accountKey"] = account_key
                if protocol in ("SCG", "ZTE") and mode == "live":
                    # HARD_GATE#871d-proto-serial1: key includes protocol
                    gk = gate_key or f"{account_key}|{protocol}"
                    job["serialGateKey"] = gk
                    self._account_scg_gate[gk] = {
                        "jobId": job_id,
                        "t0": time.time(),
                        "profileId": profile_id,
                        "protocol": protocol,
                        "accountKey": account_key,
                    }
            self._log_buffers.setdefault(job_id, [])
            stop_evt = threading.Event()
            self._stop_events[job_id] = stop_evt

        # start backend outside lock (may block on flock for LIVE)
        try:
            if mode == "dry-run":
                backend = FakeBackend(
                    self,
                    job_id,
                    stop_evt,
                    protocol=protocol,
                    traffic_sec=traffic_sec,
                    user_service_id=(user_service_id or _usid_from_state(state_path)),
                )
            elif live_backend == "thread":
                lock_path = _data_dir() / "locks" / f"{profile_id}.lock"
                backend = ThreadBackend(
                    self,
                    job_id,
                    state_path=state_path,
                    protocol=protocol,
                    extra_args=extra_args,
                    stop_evt=stop_evt,
                    lock_path=lock_path,
                    user_service_id=user_service_id,
                    interval_sec=interval_sec,
                    traffic_sec=traffic_sec,
                    duration_sec=duration_sec,
                )
            else:
                jdir = _jobs_dir() / job_id
                jdir.mkdir(parents=True, exist_ok=True)
                log_path = jdir / "worker.log"
                lock_path = _data_dir() / "locks" / f"{profile_id}.lock"
                backend = SubprocessBackend(
                    self,
                    job_id,
                    state_path=state_path,
                    protocol=protocol,
                    extra_args=extra_args,
                    stop_evt=stop_evt,
                    log_path=log_path,
                    lock_path=lock_path,
                    user_service_id=user_service_id,
                )
            if live_backend != "thread":
                backend.start()
            with self._lock:
                # The thread can exit immediately. Register it before it can
                # publish its final status or a concurrent stop can miss it.
                if live_backend == "thread":
                    if stop_evt.is_set():
                        return self._mark_stopped(job_id, detail="cancelled before launch", exit_code=0)
                    backend.start()
                self._backends[job_id] = backend
                pid = backend.pid()
                if pid is not None and self._jobs[job_id].get("status") == "running":
                    self._jobs[job_id]["pid"] = pid
                    self._jobs[job_id]["detail"] = (
                        f"live thread pid={pid}"
                        if live_backend == "thread"
                        else f"live subprocess pid={pid}"
                    )
                job_out = dict(self._jobs[job_id])
                ak_note = f" account={account_key}" if account_key else ""
                self._append_log(
                    job_id,
                    f"[orch] start protocol={protocol} mode={mode} state={state_path.name}{ak_note}",
                )
                self._emit(
                    "job_status",
                    {
                        "jobId": job_id,
                        "profileId": profile_id,
                        "status": job_out["status"],
                        "at": job_out["startedAt"],
                        "detail": job_out["detail"],
                    },
                )
        except Exception as e:
            with self._lock:
                j = self._jobs.get(job_id)
                if j:
                    j["status"] = "error"
                    j["stoppedAt"] = _now_iso()
                    j["detail"] = f"start failed: {e}"
                    fail_usid = (j.get("userServiceId") or "").strip()
                    if fail_usid and self._by_usid.get(fail_usid) == job_id:
                        self._by_usid.pop(fail_usid, None)
                    fail_gk = (j.get("serialGateKey") or "").strip()
                    if not fail_gk:
                        # legacy fallback: pre-proto-serial used bare accountKey
                        fail_ak = (j.get("accountKey") or "").strip()
                        fail_proto = (j.get("protocol") or "").strip()
                        if fail_ak and fail_proto:
                            fail_gk = f"{fail_ak}|{fail_proto}"
                        else:
                            fail_gk = fail_ak
                    gate = self._account_scg_gate.get(fail_gk) if fail_gk else None
                    if gate and gate.get("jobId") == job_id:
                        self._account_scg_gate.pop(fail_gk, None)
                self._stop_events.pop(job_id, None)
            self._append_log(job_id, f"[orch] start failed: {e}")
            self._emit(
                "job_status",
                {
                    "jobId": job_id,
                    "profileId": profile_id,
                    "status": "error",
                    "at": _now_iso(),
                    "detail": str(e),
                },
            )
            raise

        return job_out

    def stop_job(self, profile_id: str) -> Dict[str, Any]:
        with self._lock:
            jid = self._by_profile.get(profile_id)
            if not jid or jid not in self._jobs:
                raise KeyError("NOT_FOUND")
            job = self._jobs[jid]
            if job.get("status") != "running":
                return dict(job)
            backend = self._backends.get(jid)
            stop_evt = self._stop_events.get(jid)
            usid = (job.get("userServiceId") or "").strip()
            state_path = job.get("statePath")
            is_live = job.get("backend") != "fake" and job.get("mode") != "dry-run"
            if job.get("backend") == "thread":
                job.update(status="stopping", detail="waiting for worker shutdown")
                self._emit("job_status", {
                    "jobId": jid, "profileId": profile_id, "status": "stopping", "at": _now_iso(),
                })
                if backend is None:
                    # No remote session exists yet. Cancel before launch.
                    stop_evt.set()
                    return dict(job)

        # Graceful remote release BEFORE local SIGTERM (stop/clear buttons).
        # Local kill alone can leave SOHO/SCG ghost sessions → MAIN_INIT missing.
        # dry-run never established a real session, so skip the network logout
        # (it would otherwise block on the SOHO endpoint for no reason).
        if usid and state_path and is_live:
            try:
                from cmcc_cloud_alive import logout as logout_mod

                self._append_log(
                    jid,
                    f"[orch] stop: desktop_logout before kill usid={usid}",
                )
                logout_mod.desktop_logout(
                    user_service_id=usid,
                    state_path=str(state_path),
                )
                self._append_log(jid, "[orch] stop: desktop_logout ok")
            except Exception as e:
                self._append_log(
                    jid,
                    f"[orch] stop: desktop_logout failed (continue kill): {e}",
                )

        if stop_evt is not None:
            stop_evt.set()
        if backend is not None:
            try:
                backend.stop()
            except Exception as e:
                self._append_log(jid, f"[orch] stop error: {e}")

        if job.get("backend") == "thread":
            # A join timeout is not a successful shutdown. Only the worker
            # releases its reservation, including the shared desktop ID.
            with self._lock:
                return dict(job)
        return self._mark_stopped(jid, detail="stopped by API")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _append_log(self, job_id: str, line: str, *, dedupe: bool = False) -> None:
        safe = _redact_line(line)
        at = _now_iso()
        with self._lock:
            if dedupe and self._last_log_line.get(job_id) == safe:
                return
            self._last_log_line[job_id] = safe
            buf = self._log_buffers.setdefault(job_id, [])
            entry = {"at": at, "line": safe}
            buf.append(entry)
            # cap buffer
            if len(buf) > self._card_log_limit:
                del buf[: len(buf) - self._card_log_limit]
            profile_id = (self._jobs.get(job_id) or {}).get("profileId")
            # HARD_GATE#854: dual-write sticky profile buffer so card logs
            # reappear after clear even if job mapping races.
            if profile_id:
                sk = self._sticky_key(profile_id)
                if dedupe and self._last_log_line.get(sk) == safe:
                    pass
                else:
                    self._last_log_line[sk] = safe
                    sbuf = self._log_buffers.setdefault(sk, [])
                    sbuf.append(entry)
                    if len(sbuf) > self._card_log_limit:
                        del sbuf[: len(sbuf) - self._card_log_limit]
        self._emit(
            "job_log",
            {"jobId": job_id, "profileId": profile_id, "at": at, "line": safe},
        )

    def _mark_stopped(
        self,
        job_id: str,
        *,
        detail: str,
        exit_code: Optional[int] = None,
        status: str = "stopped",
    ) -> Dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return {"jobId": job_id, "status": status, "detail": detail}
            if job.get("status") not in ("running", "pending", "stopping"):
                return dict(job)
            job["status"] = status
            job["stoppedAt"] = _now_iso()
            job["detail"] = detail
            if exit_code is not None:
                job["exitCode"] = exit_code
            profile_id = job.get("profileId")
            # Clear profile→job map when this job is the current one so
            # get_status() no longer reports a long-dead stopped job as
            # the card's live status (multi-card badge drift).
            if profile_id and self._by_profile.get(profile_id) == job_id:
                self._by_profile.pop(profile_id, None)
            usid = (job.get("userServiceId") or "").strip()
            if usid and self._by_usid.get(usid) == job_id:
                self._by_usid.pop(usid, None)
            gk = (job.get("serialGateKey") or "").strip()
            if not gk:
                # legacy fallback: pre-proto-serial used bare accountKey
                ak = (job.get("accountKey") or "").strip()
                proto = (job.get("protocol") or "").strip()
                if ak and proto:
                    gk = f"{ak}|{proto}"
                else:
                    gk = ak
            gate = self._account_scg_gate.get(gk) if gk else None
            if gate and gate.get("jobId") == job_id:
                self._account_scg_gate.pop(gk, None)
            out = dict(job)
            self._backends.pop(job_id, None)
            self._stop_events.pop(job_id, None)
            self._append_log(job_id, f"[orch] {detail}")
            self._emit(
                "job_status",
                {
                    "jobId": job_id,
                    "profileId": profile_id,
                    "status": status,
                    "at": out["stoppedAt"],
                    "detail": detail,
                },
            )
        self._prune_finished_jobs()
        return out

    _MAX_FINISHED_JOBS_MEM = 32
    _MAX_JOB_DIRS_DISK = 10

    def _prune_finished_jobs(self) -> None:
        """Evict old finished job entries from memory and old worker.log dirs from flash."""
        import shutil

        active_jids: set = set()
        with self._lock:
            finished: List[tuple] = []
            for jid, j in list(self._jobs.items()):
                st = (j or {}).get("status")
                if st in ("running", "pending", "stopping") or jid in self._backends:
                    active_jids.add(jid)
                else:
                    ts = str((j or {}).get("stoppedAt") or (j or {}).get("startedAt") or "")
                    finished.append((ts, jid))
            active_jids.update(self._by_profile.values())
            active_jids.update(self._by_usid.values())
            if len(finished) > self._MAX_FINISHED_JOBS_MEM:
                finished.sort()
                for _ts, old_jid in finished[: len(finished) - self._MAX_FINISHED_JOBS_MEM]:
                    if old_jid in active_jids:
                        continue
                    self._jobs.pop(old_jid, None)
                    self._log_buffers.pop(old_jid, None)
                    self._last_log_line.pop(old_jid, None)
            keep_mem_jids = set(self._jobs.keys()) | active_jids

        try:
            jroot = _data_dir() / "jobs"
            if not jroot.is_dir():
                return
            dirs = []
            for entry in jroot.iterdir():
                if not entry.is_dir():
                    continue
                if entry.name in active_jids:
                    continue
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                dirs.append((mtime, entry))
            if len(dirs) > self._MAX_JOB_DIRS_DISK:
                dirs.sort(key=lambda x: x[0])
                for _mt, old_dir in dirs[: len(dirs) - self._MAX_JOB_DIRS_DISK]:
                    if old_dir.name in active_jids:
                        continue
                    shutil.rmtree(old_dir, ignore_errors=True)
            # Also prune orphan dirs from previous container lifetimes beyond limit
            _ = keep_mem_jids
        except Exception:
            pass
