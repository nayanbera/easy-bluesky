"""worker.py — ZMQ worker thread for RE Manager communication."""

import json
import os
import queue as _queue
import shutil
import subprocess
import sys as _sys
import threading
import time
from pathlib import Path
from qtpy.QtCore import QObject, QThread, Signal, Slot
from bluesky_queueserver_api.zmq import REManagerAPI
from .config import ZMQ_CONTROL, ZMQ_INFO, ZMQ_DOC_ADDR


# ── Direct ZMQ console subscriber ─────────────────────────────────────────────

class _DirectConsoleMonitor:
    """
    Subscribes to the RE Manager's ZMQ info PUB socket and extracts console
    output messages.  This bypasses bluesky_queueserver_api's own
    console_monitor to avoid version-specific format issues.
    """

    def __init__(self):
        self._q      = _queue.Queue()
        self._thread = None
        self._active = False

    def start(self, info_addr: str) -> str:
        self.stop()
        self._active = True
        self._thread = threading.Thread(
            target=self._run, args=(info_addr,), daemon=True
        )
        self._thread.start()
        return f"Console monitor enabled — subscribed to {info_addr}"

    def stop(self):
        self._active = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._flush()

    def _flush(self):
        try:
            while True:
                self._q.get_nowait()
        except _queue.Empty:
            pass

    def drain(self) -> list:
        msgs = []
        try:
            while True:
                msgs.append(self._q.get_nowait())
        except _queue.Empty:
            pass
        return msgs

    def _run(self, info_addr: str):
        try:
            import zmq
        except ImportError:
            self._q.put("[Console] pyzmq not available.\n")
            return

        ctx = zmq.Context()
        try:
            sock = ctx.socket(zmq.SUB)
            sock.setsockopt(zmq.RCVTIMEO, 500)   # unblock every 500 ms to check _active
            sock.setsockopt(zmq.SUBSCRIBE, b"")   # receive all topics
            sock.connect(info_addr)
        except Exception as e:
            self._q.put(f"[Console] Could not connect to {info_addr}: {e}\n")
            ctx.term()
            return

        while self._active:
            try:
                parts = sock.recv_multipart()
            except zmq.Again:
                continue          # normal timeout
            except Exception:
                break

            text = self._extract(parts)
            if text:
                self._q.put(text)

        try:
            sock.close()
            ctx.term()
        except Exception:
            pass

    @staticmethod
    def _extract(parts: list) -> str:
        """
        Parse one ZMQ message (1 or 2 frames) and return console text.

        Two formats observed in the wild:

        Format A — newer versions (single JSON frame):
            {"type": "console_output", "msg": "text…"}

        Format B — v0.0.x (two frames: topic + JSON wrapper):
            [b"QS_Console", {"time": …, "msg": {"console_output": {"text": "…"}}}]

        The topic frame (b"QS_Info" / b"QS_Console") is not valid JSON and is
        skipped.  Status frames (msg.status) have no console_output key and
        are silently ignored.
        """
        for frame in parts:
            if not frame:
                continue
            try:
                obj = json.loads(frame)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue

            # Format A: top-level "type" key
            msg_type = obj.get("type", "")
            if msg_type == "console_output" or "console" in msg_type.lower():
                return obj.get("msg", "") or obj.get("text", "") or ""

            # Format B: {"time": …, "msg": {"console_output": {"text": …}}}
            inner = obj.get("msg")
            if isinstance(inner, dict):
                co = inner.get("console_output")
                if co is not None:
                    if isinstance(co, dict):
                        return co.get("text", "") or co.get("msg", "") or ""
                    if isinstance(co, str):
                        return co
                # Nested type field variant
                inner_type = inner.get("type", "")
                if inner_type == "console_output" or "console" in inner_type.lower():
                    return inner.get("msg", "") or inner.get("text", "") or ""
        return ""

# ── SSH log-file tailer ────────────────────────────────────────────────────────

class _SSHLogTailer:
    """
    Tails a remote log file over SSH using 'tail -n 50 -f'.

    This is the reliable fallback console source for RE Manager versions that
    do not forward worker stdout to the ZMQ info socket.  The procServ log
    captures everything start-re-manager and its worker subprocess print, so
    tailing it gives full startup and plan output.

    Uses the same Queue drain interface as _DirectConsoleMonitor.
    """

    def __init__(self):
        self._q       = _queue.Queue()
        self._thread  = None
        self._active  = False
        self._channel = None
        self._client  = None

    def start(self, settings: dict, log_file: str) -> str:
        self.stop()
        self._active = True
        self._thread = threading.Thread(
            target=self._run, args=(settings, log_file), daemon=True
        )
        self._thread.start()
        return f"SSH log tail started — following {log_file}"

    def stop(self):
        self._active = False
        for obj in (self._channel, self._client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread  = None
        self._channel = None
        self._client  = None

    def drain(self) -> list:
        msgs = []
        try:
            while True:
                msgs.append(self._q.get_nowait())
        except _queue.Empty:
            pass
        return msgs

    def _run(self, settings: dict, log_file: str):
        try:
            from .ssh_manager import _get_client
            self._client = _get_client(settings)
            transport = self._client.get_transport()
            self._channel = transport.open_session()
            # Request a PTY so that when the SSH connection drops (even on crash),
            # sshd sends SIGHUP to the remote tail process — no orphaned tails.
            self._channel.get_pty(term="dumb", width=220, height=50)
            self._channel.settimeout(0.5)
            # -n 50: replay the last 50 log lines immediately on connect
            self._channel.exec_command(f"tail -n 50 -f {log_file} 2>/dev/null")
            buf = ""
            while self._active:
                try:
                    data = self._channel.recv(4096)
                    if not data:
                        break   # channel closed by remote side
                    buf += data.decode("utf-8", errors="replace").replace("\r", "")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        self._q.put(line + "\n")
                except Exception:
                    if not self._active:
                        break
                    # Timeout (socket.timeout) is the expected path — settimeout(0.5)
                    # keeps the loop responsive.  Any other exception (connection
                    # dropped, channel closed) would otherwise spin the thread at
                    # 100 % per core.  Sleep briefly so we don't peg the CPU.
                    time.sleep(0.2)
        except Exception as e:
            if self._active:
                self._q.put(f"[Console] SSH log tail error: {e}\n")
        finally:
            for obj in (self._channel, self._client):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:
                    pass


class _LocalDocWriter:
    """
    Subscribe to the bluesky ZMQ PUB document stream and write JSONL files
    locally in the active experiment's runs/ directory.

    This lets remote RE Manager scans be captured on the local machine without
    relying on the remote side having write access to any local path.
    Each run becomes <exp_dir>/runs/<uid>.jsonl in [name, doc] line format.
    """

    def __init__(self):
        self._thread   = None
        self._active   = False
        self._exp_dir  = None   # Path or None, guarded by _lock
        self._lock     = threading.Lock()
        self._open_fhs = {}     # uid → file handle (only accessed by _run thread)
        self.event_queue: _queue.Queue = _queue.Queue()  # (seq_num) drained by poll()
        self.doc_queue:   _queue.Queue = _queue.Queue()  # (name, doc) for start/stop

    def set_exp_dir(self, path: str):
        with self._lock:
            self._exp_dir = Path(path) / "runs" if path else None

    def start(self, addr: str):
        self.stop()
        self._active = True
        self._thread = threading.Thread(
            target=self._run, args=(addr,), daemon=True
        )
        self._thread.start()

    def stop(self):
        self._active = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None
        for fh in self._open_fhs.values():
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass
        self._open_fhs.clear()

    def _get_exp_dir(self):
        with self._lock:
            return self._exp_dir

    def _run(self, addr: str):
        try:
            import zmq
        except ImportError:
            return

        ctx  = zmq.Context()
        sock = ctx.socket(zmq.SUB)
        sock.setsockopt(zmq.RCVTIMEO, 500)
        sock.setsockopt(zmq.SUBSCRIBE, b"")
        try:
            sock.connect(addr)
        except Exception:
            ctx.term()
            return

        while self._active:
            try:
                raw        = sock.recv_string()
                name, doc  = json.loads(raw)
                self._handle(name, doc)
            except zmq.Again:
                continue
            except Exception:
                time.sleep(0.1)  # prevent CPU spin on persistent socket errors

        for fh in self._open_fhs.values():
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass
        self._open_fhs.clear()
        sock.close()
        ctx.term()

    def _handle(self, name: str, doc: dict):
        if not hasattr(self, "_primary_only"):
            from .run_docs import PrimaryOnly
            self._primary_only = PrimaryOnly()
        if name == "start":
            self._primary_only.reset()
        _primary = self._primary_only.keep(name, doc)   # baseline events don't count as scan points
        if name == "event" and _primary:
            self.event_queue.put_nowait(doc.get("seq_num", 0))
        if name in ("start", "stop"):
            self.doc_queue.put_nowait((name, doc))
        # The app no longer writes run files itself: run files are the RE machine's backup copy
        # and the HDF5 export (from MongoDB or those files) is the way to save data locally.


_USER_SCRIPTS_DIR = Path.home() / ".easy_bluesky" / "scripts"
_PKG_SCRIPTS_DIR  = Path(__file__).parent / "scripts"

_BUNDLED_FILES = [
    "existing_plans_and_devices.yaml",
    "user_group_permissions.yaml",
    "re_startup_mongo.py",
    "easy_bluesky_common.py",
    "re_startup_sim.py",
    "devices.py",
    "start_re_managers.sh",
    "stop_re_managers.sh",
    "re-manager-real.service",
    "re-manager-sim.service",
]

# These files are always overwritten from the package bundle so that
# updates to queueserver config (permissions, startup scripts) are
# applied without requiring the user to manually delete their copy.
_ALWAYS_OVERWRITE = {"user_group_permissions.yaml"}

_EXECUTABLE_SCRIPTS = {"start_re_managers.sh", "stop_re_managers.sh"}

def _get_scripts_dir() -> Path:
    """
    Return the user scripts directory (~/.easy_bluesky/scripts/), creating it
    and copying bundled defaults the first time it is needed.
    """
    _USER_SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    for fname in _BUNDLED_FILES:
        dest = _USER_SCRIPTS_DIR / fname
        if not dest.exists() or fname in _ALWAYS_OVERWRITE:
            src = _PKG_SCRIPTS_DIR / fname
            if src.exists():
                shutil.copy2(src, dest)
                if fname in _EXECUTABLE_SCRIPTS:
                    os.chmod(dest, 0o755)
    return _USER_SCRIPTS_DIR

class _PVNamesReader(QThread):
    """Background thread: calls get_device_pvnames() via function_execute."""
    pv_names_ready = Signal(dict)
    read_error     = Signal(str)

    def __init__(self, rm, rm_lock, parent=None):
        super().__init__(parent)
        self._rm      = rm
        self._rm_lock = rm_lock

    def run(self):
        try:
            from bluesky_queueserver_api import BFunc
            with self._rm_lock:
                r = self._rm.function_execute(item=BFunc("get_device_pvnames"))
            if not r.get("success"):
                msg = r.get("msg", "function_execute failed")
                if "not found in the worker namespace" in msg or "not allowed" in msg:
                    self.read_error.emit(
                        "Restart RE Manager to enable live monitoring "
                        "(re_startup_mongo.py needs to be re-uploaded)"
                    )
                else:
                    self.read_error.emit(msg)
                return
            task_uid = r["task_uid"]
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                time.sleep(0.3)
                with self._rm_lock:
                    res = self._rm.task_result(task_uid=task_uid)
                state = res.get("status", "")
                if state == "completed":
                    result = res.get("result", {})
                    if not result.get("success", True):
                        tb = str(result.get("return_value", "unknown error"))
                        if "not found in the worker namespace" in tb:
                            self.read_error.emit(
                                "Restart RE Manager to enable live monitoring "
                                "(re_startup_mongo.py needs to be re-uploaded)"
                            )
                        else:
                            self.read_error.emit(tb[:200])
                        return
                    rv = result.get("return_value", {})
                    self.pv_names_ready.emit(rv if isinstance(rv, dict) else {})
                    return
                if state in ("failed", "aborted", "not_found"):
                    self.read_error.emit(res.get("msg", f"Task {state}"))
                    return
            self.read_error.emit("get_device_pvnames timed out")
        except Exception as e:
            self.read_error.emit(str(e))


def _fetch_plan_origins(rm, rm_lock, timeout: float = 10.0):
    """Call get_plan_origins() in the RE worker; returns {plan: origin} or None when the
    function is unavailable (RE Manager not restarted yet), busy, or timed out."""
    try:
        from bluesky_queueserver_api import BFunc
        with rm_lock:
            r = rm.function_execute(item=BFunc("get_plan_origins"))
        if not r.get("success"):
            return None
        task_uid = r["task_uid"]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.2)
            with rm_lock:
                res = rm.task_result(task_uid=task_uid)
            state = res.get("status", "")
            if state == "completed":
                result = res.get("result", {})
                if not result.get("success", True):
                    return None
                rv = result.get("return_value", {})
                return rv if isinstance(rv, dict) else None
            if state in ("failed", "aborted", "not_found"):
                return None
    except Exception:
        pass
    return None


class _PlanOriginsReader(QThread):
    """Background thread: fetches the plan upload origins for the plan table."""
    origins_ready = Signal(dict)

    def __init__(self, rm, rm_lock, parent=None):
        super().__init__(parent)
        self._rm      = rm
        self._rm_lock = rm_lock

    def run(self):
        rv = _fetch_plan_origins(self._rm, self._rm_lock, timeout=15.0)
        if rv is not None:
            self.origins_ready.emit(rv)


class _DeviceStatusReader(QThread):
    """Background thread: calls read_devices_status() via function_execute and waits for result."""
    readings_ready = Signal(dict)
    read_error     = Signal(str)

    def __init__(self, rm, rm_lock, parent=None):
        super().__init__(parent)
        self._rm      = rm
        self._rm_lock = rm_lock

    def run(self):
        try:
            from bluesky_queueserver_api import BFunc
            with self._rm_lock:
                r = self._rm.function_execute(item=BFunc("read_devices_status"))
            if not r.get("success"):
                self.read_error.emit(r.get("msg", "function_execute failed"))
                return
            task_uid = r["task_uid"]
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                time.sleep(0.3)
                with self._rm_lock:
                    res = self._rm.task_result(task_uid=task_uid)
                state = res.get("status", "")
                if state == "completed":
                    result = res.get("result", {})
                    if not result.get("success", True):
                        tb = result.get("return_value", "Unknown error")
                        self.read_error.emit(f"read_devices_status raised:\n{str(tb)[:300]}")
                        return
                    rv = result.get("return_value", {})
                    self.readings_ready.emit(rv if isinstance(rv, dict) else {})
                    return
                if state in ("failed", "aborted"):
                    self.read_error.emit(res.get("msg", f"Task {state}"))
                    return
                if state == "not_found":
                    self.read_error.emit(f"Task result expired (uid={task_uid})")
                    return
            self.read_error.emit("read_devices_status timed out (>15 s)")
        except Exception as e:
            self.read_error.emit(str(e))


class _SimDeviceSetter(QThread):
    """Background thread: calls set_sim_device() via function_execute and polls for completion."""
    done  = Signal(str, bool, str)   # dev_name, success, message

    def __init__(self, rm, rm_lock, name: str, value: float, parent=None):
        super().__init__(parent)
        self._rm      = rm
        self._rm_lock = rm_lock
        self._name    = name
        self._value   = value

    def run(self):
        try:
            from bluesky_queueserver_api import BFunc
            with self._rm_lock:
                r = self._rm.function_execute(
                    item=BFunc("set_sim_device", name=self._name, value=self._value)
                )
            if not r.get("success"):
                self.done.emit(self._name, False, r.get("msg", "function_execute failed"))
                return
            task_uid = r["task_uid"]
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                time.sleep(0.2)
                with self._rm_lock:
                    res = self._rm.task_result(task_uid=task_uid)
                state = res.get("status", "")
                if state == "completed":
                    result = res.get("result", {})
                    if not result.get("success", True):
                        tb = str(result.get("return_value", "unknown error"))
                        self.done.emit(self._name, False, tb[:200])
                        return
                    self.done.emit(self._name, True, "")
                    return
                if state in ("failed", "aborted", "not_found"):
                    self.done.emit(self._name, False, res.get("msg", f"Task {state}"))
                    return
            self.done.emit(self._name, False, "set_sim_device timed out (>15 s)")
        except Exception as e:
            self.done.emit(self._name, False, str(e))


class _PumpActionRunner(QThread):
    """Background thread: runs pump_stop()/pump_restore() in the RE environment.

    Uses function_execute(run_in_background=True): a foreground call is refused while a
    plan is paused (the manager is not idle), a background task is not.
    """
    done = Signal(str, bool, object)   # action, success, result dict

    def __init__(self, rm, rm_lock, action: str, parent=None):
        super().__init__(parent)
        self._rm      = rm
        self._rm_lock = rm_lock
        self._action  = action

    def run(self):
        act = self._action
        try:
            from bluesky_queueserver_api import BFunc
            with self._rm_lock:
                r = self._rm.function_execute(item=BFunc(act), run_in_background=True)
            if not r.get("success"):
                self.done.emit(act, False, {"errors": [r.get("msg", "function_execute failed")]})
                return
            task_uid = r["task_uid"]
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                time.sleep(0.2)
                with self._rm_lock:
                    res = self._rm.task_result(task_uid=task_uid)
                state = res.get("status", "")
                if state == "completed":
                    result = res.get("result", {}) or {}
                    if not result.get("success", True):
                        why = result.get("msg") or str(result.get("return_value") or "unknown error")
                        self.done.emit(act, False, {"errors": [str(why)[:300]]})
                        return
                    rv = result.get("return_value")
                    rv = rv if isinstance(rv, dict) else {}
                    self.done.emit(act, bool(rv.get("ok", True)), rv)
                    return
                if state in ("failed", "aborted", "not_found"):
                    self.done.emit(act, False, {"errors": [res.get("msg", f"Task {state}")]})
                    return
            self.done.emit(act, False, {"errors": [f"{act} timed out (>30 s)"]})
        except Exception as e:
            self.done.emit(act, False, {"errors": [str(e)]})


class _ScanLogFetcher(QThread):
    """Fetch scans_log.json from the remote RE machine via SFTP."""
    data_ready  = Signal(bytes)
    fetch_error = Signal(str)

    def __init__(self, settings: dict, remote_path: str):
        super().__init__()
        self._settings    = settings
        self._remote_path = remote_path

    def run(self):
        try:
            import io
            from .ssh_manager import _get_client
            client = _get_client(self._settings)
            sftp   = client.open_sftp()
            buf    = io.BytesIO()
            sftp.getfo(self._remote_path, buf)
            sftp.close()
            client.close()
            self.data_ready.emit(buf.getvalue())
        except Exception as e:
            self.fetch_error.emit(str(e))


class ZMQWorker(QObject):
    status_updated       = Signal(dict)
    queue_updated        = Signal(list)
    running_item_updated = Signal(dict)   # {} when idle, plan item dict when running
    history_updated      = Signal(list)
    plans_updated   = Signal(dict)
    devices_updated         = Signal(dict)
    device_readings_updated = Signal(dict)
    device_read_error       = Signal(str)
    pv_names_ready          = Signal(dict)
    pv_names_error          = Signal(str)
    pv_names_cached         = Signal()     # the last pv_names_ready came from the saved copy
    plan_origins_ready      = Signal(dict)   # {plan: origin} from get_plan_origins
    sim_device_set_done     = Signal(str, bool, str)  # dev_name, success, msg
    pump_action_done        = Signal(str, bool, object)  # action, success, result dict
    plan_sources_ready      = Signal(bool, object)       # success, {files, plans, missing} or {errors}
    error_occurred          = Signal(str)
    connected       = Signal()
    disconnected    = Signal()
    env_opened      = Signal(bool)  # True = genuine close→open; False = app reconnect
    env_closed      = Signal()
    re_manager_started = Signal(int)   # pid
    console_updated      = Signal(str)   # new console text since last poll
    scan_point_completed = Signal(int)   # seq_num of each completed event doc
    scan_start_doc       = Signal(dict)  # bluesky start document
    scan_stop_doc        = Signal(dict)  # bluesky stop document
    scan_log_ready  = Signal(bytes)    # raw bytes of remote scans_log.json
    scan_log_error  = Signal(str)      # error message if SFTP fetch failed

    def __init__(self):
        super().__init__()
        self.rm              = None
        self._active         = True
        self._poll_interval  = 1.0
        self._re_proc        = None
        self._is_connecting  = False   # blocks poll while connect() runs
        self._console_mon    = _DirectConsoleMonitor()
        self._log_tailer     = _SSHLogTailer()
        self._doc_writer     = _LocalDocWriter()
        self._device_reader  = None   # strong ref to _DeviceStatusReader
        self._pv_names_reader = None  # strong ref to _PVNamesReader
        self._sim_device_setter = None  # strong ref to _SimDeviceSetter
        self._pump_runners: list = []   # strong refs to running _PumpActionRunner threads
        self._ssh_settings   = {}     # saved from start_log_tail for SFTP use
        self._scan_log_fetcher = None  # strong ref to _ScanLogFetcher
        # Set by main thread after script_upload; polled each cycle so
        # _load_plans_devices() always runs in the poll thread (thread-safe).
        self._reload_plans_requested = False
        self._reload_follow_ups = 0       # extra reloads after a script upload (task runs async)
        self._reload_not_before = 0.0     # monotonic time before which a reload is deferred
        self._pv_names_pending = False       # PV-name fetch skipped because a plan was running
        self._last_manager_state = "idle"   # updated every poll; read on main thread
        self._current_task: str  = ""       # name of in-flight function_execute task
        self._rm_lock = threading.Lock()    # serialises all self.rm.* ZMQ calls
        self.locked_out: bool = False       # True when another client holds operator lock
        self.lock_holder: str = ""          # hostname of the current lock holder
        # Cache last seen history count to avoid fetching the full history payload
        # (potentially hundreds of KB) on every poll tick when nothing has changed.
        self._last_history_count: int       = -1
        self._last_running_uid:   object   = None  # None = reconnect sentinel; always triggers on first poll
        self._poll_count:         int       = 0     # for periodic history fallback
        self._cached_history: dict          = {}
        self._history_fetch_event = threading.Event()
        self._history_active = True
        _history_thread = threading.Thread(
            target=self._history_fetch_loop, daemon=True, name="history-fetch"
        )
        _history_thread.start()

    @Slot(str, str)
    def connect(self, zmq_control=None, zmq_info=None, zmq_doc=None):
        self._is_connecting = True
        # Replace the lock so any background reader thread that survived a
        # sleep/wake cycle keeps a reference to the OLD lock object and can
        # no longer block the new poll loop.  The old lock is harmlessly
        # orphaned; the old reader will either time out and exit or block
        # forever on its dead ZMQ socket — but it can no longer starve us.
        self._rm_lock = threading.Lock()
        try:
            ctrl_addr = zmq_control or ZMQ_CONTROL
            self._ctrl_key = ctrl_addr
            # TCP pre-check: probe the control port before creating the ZMQ
            # API object.  ZMQ's lazy connect means the first status() call
            # blocks for timeout_recv (2 s) × several internal retries when
            # nothing is listening — totalling several minutes on Windows where
            # there is no fast ICMP unreachable.  A TCP probe gives an
            # immediate ConnectionRefusedError when the port is free (no server)
            # and times out in at most 3 s when the host is unreachable.
            try:
                _parts = ctrl_addr.replace("tcp://", "").rsplit(":", 1)
                _host, _port = (_parts[0] or "localhost"), int(_parts[1])
                import socket as _sock
                try:
                    _sock.create_connection((_host, _port), timeout=3).close()
                except ConnectionRefusedError:
                    self.rm = None
                    self.error_occurred.emit(
                        f"Nothing is listening on {_host}:{_port}.\n"
                        "Start the RE Manager first (Restart RE Manager button),\n"
                        "or check that the correct profile is selected."
                    )
                    self.disconnected.emit()
                    return False
                except OSError:
                    # Timeout or network error — let ZMQ try; it will fail with
                    # its own error message.
                    pass
            except Exception:
                pass  # address parse error — proceed and let ZMQ handle it

            self.rm = REManagerAPI(
                zmq_control_addr=ctrl_addr,
                zmq_info_addr=zmq_info or ZMQ_INFO,
                # Disable the API's own proactive status-poll background thread
                # so it never wakes up to call plans_allowed() on its own.
                # plans_allowed() json.loads of the full plan schema holds the
                # GIL for 200-300 ms, blocking CA callback threads.  Our poll()
                # calls plans_allowed() only on env-open (infrequent).
                #
                # status_expiration_period is intentionally left at the default
                # (0.5 s) so that queue_get() / history_get() see fresh
                # plan_queue_uid / plan_history_uid on every poll tick.  With
                # a 3600-s expiration those UIDs are stale and the API returns
                # cached queue/history data even when plans complete.
                status_polling_period=3600,
            )
            status = self.rm.status()
            self.connected.emit()
            self.status_updated.emit(status)
            self._load_plans_devices()
            info_addr = zmq_info or ZMQ_INFO
            msg = self._console_mon.start(info_addr)
            self.console_updated.emit(f"[EasyBluesky] {msg}\n")
            self._doc_writer.start(zmq_doc or ZMQ_DOC_ADDR)
            return True
        except Exception as e:
            self.rm = None
            self.error_occurred.emit(f"Connection failed: {e}")
            self.disconnected.emit()
            return False
        finally:
            self._is_connecting = False

    def start_log_tail(self, settings: dict, log_file: str):
        """Start SSH log-file tailing for SSH-managed RE Manager instances."""
        self._ssh_settings = settings   # reused by fetch_scan_log
        msg = self._log_tailer.start(settings, log_file)
        self.console_updated.emit(f"[EasyBluesky] {msg}\n")

    def stop_log_tail(self):
        """Stop the SSH log tailer (call on disconnect or profile switch)."""
        self._log_tailer.stop()

    @property
    def sim_mode(self) -> bool:
        """Kept for backward compatibility — always returns False in profile mode."""
        return False

    def start_re_manager(self, profile: dict,
                         ctrl_port: int = None, info_port: int = None):
        """
        Launch start-re-manager locally for the given profile.

        Ports come from the profile dict unless overridden by ctrl_port/info_port.
        Sets EASY_BLUESKY_DEVICES_FILE so re_startup_mongo.py loads the right devices.
        """
        exe = shutil.which("start-re-manager")
        if not exe:
            self.error_occurred.emit("start-re-manager not found — install bluesky-queueserver")
            return False

        if self._re_proc and self._re_proc.poll() is None:
            self.error_occurred.emit("RE Manager is already running")
            return False

        p_ctrl = ctrl_port if ctrl_port is not None else profile.get("control_port", 60615)
        p_info = info_port if info_port is not None else profile.get("info_port", 60625)
        devices_file = profile.get("devices_file", "devices.py")

        scripts_dir = _get_scripts_dir()
        startup_script = scripts_dir / "re_startup_mongo.py"
        existing_pd    = scripts_dir / "existing_plans_and_devices.yaml"
        permissions    = scripts_dir / "user_group_permissions.yaml"

        cmd = [exe,
               "--zmq-control-addr", f"tcp://*:{p_ctrl}",
               "--zmq-info-addr",    f"tcp://*:{p_info}",
               "--zmq-publish-console", "ON",
               "--existing-plans-devices", str(existing_pd),
               "--user-group-permissions", str(permissions)]
        if startup_script.exists():
            cmd += ["--startup-script", str(startup_script)]

        # Pass the devices file and MongoDB settings via environment variables
        env = dict(os.environ)
        env["EASY_BLUESKY_DEVICES_FILE"] = devices_file
        mongo_db   = profile.get("mongo_db",   "").strip()
        mongo_host = profile.get("mongo_host", "").strip() or "localhost"
        mongo_port = str(int(profile.get("mongo_port", 27017)))
        if mongo_db:
            env["EASY_BLUESKY_MONGO_DB"]   = mongo_db
            env["EASY_BLUESKY_MONGO_HOST"] = mongo_host
            env["EASY_BLUESKY_MONGO_PORT"] = mongo_port

        try:
            self._re_proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, env=env)
            self.re_manager_started.emit(self._re_proc.pid)
            return True
        except Exception as e:
            self.error_occurred.emit(f"Failed to start RE Manager: {e}")
            return False

    def stop_re_manager(self):
        """Terminate the RE Manager process started by this app."""
        if self._re_proc and self._re_proc.poll() is None:
            self._re_proc.terminate()
            self._re_proc = None

    def _load_plans_devices(self, reload: bool = False) -> bool:
        """Fetch plans/devices; returns False on a transient failure (caller may retry).

        reload=True bypasses the client-side cache — after script_upload the lists change
        on the server but the cached copy (keyed by the last status uid) can be stale.
        """
        try:
            with self._rm_lock:
                plans   = self.rm.plans_allowed(reload=reload)
                devices = self.rm.devices_allowed(reload=reload)
            self.plans_updated.emit(plans.get("plans_allowed", {}))
            self.devices_updated.emit(devices.get("devices_allowed", {}))
            return True
        except Exception as e:
            msg = str(e).lower()
            # Suppress transient states that resolve on the next poll cycle.
            if "environment is not open" not in msg and "must be in idle state" not in msg:
                self.error_occurred.emit(f"Failed to load plans/devices: {e}")
                return True
            return False

    def reload_plans_devices(self):
        """Schedule a plans/devices refresh on the next poll cycle.

        Setting a flag instead of calling _load_plans_devices() directly keeps
        all rm ZMQ calls on the poll thread and avoids socket conflicts when
        called from the main thread (e.g. after script_upload).
        """
        self._reload_plans_requested = True
        # script_upload is executed asynchronously by the worker: the new plans may only
        # appear a second or two after the upload call returned, so refresh a few times.
        self._reload_follow_ups = 3
        self._reload_not_before = time.monotonic() + 1.0

    def diagnose_console(self, info_addr: str, duration: float = 6.0) -> str:
        """
        Subscribe directly to info_addr for *duration* seconds and report
        every message type received.  Returns a multi-line diagnostic string.
        Runs synchronously — call from a background thread.
        """
        try:
            import zmq
        except ImportError:
            return "  pyzmq not installed — cannot test ZMQ socket.\n"

        lines = [f"  Subscribing to {info_addr} for {duration:.0f} s…\n"]
        ctx = zmq.Context()
        try:
            sock = ctx.socket(zmq.SUB)
            sock.setsockopt(zmq.RCVTIMEO, 500)
            sock.setsockopt(zmq.SUBSCRIBE, b"")
            sock.connect(info_addr)
        except Exception as e:
            ctx.term()
            return f"  Could not connect socket: {e}\n"

        deadline = time.monotonic() + duration
        total, console_msgs = 0, 0
        types_seen: set = set()
        topics_seen: set = set()
        samples: list = []          # first 3 frames for inspection
        while time.monotonic() < deadline:
            try:
                parts = sock.recv_multipart()
                total += 1
                for frame in parts:
                    try:
                        obj = json.loads(frame)
                        if isinstance(obj, dict):
                            # Determine message type (Format A or B)
                            t = obj.get("type", "")
                            if not t:
                                inner = obj.get("msg")
                                if isinstance(inner, dict):
                                    if "console_output" in inner:
                                        t = "console_output"
                                    elif inner.get("type"):
                                        t = inner["type"]
                                    elif "status" in inner:
                                        t = "status"
                                    else:
                                        t = "(no type)"
                                else:
                                    t = "(no type)"
                            types_seen.add(t)
                            if t == "console_output":
                                console_msgs += 1
                            if len(samples) < 3:
                                samples.append(repr(frame[:120]))
                    except Exception:
                        if frame:
                            topics_seen.add(frame[:20].decode("utf-8", errors="replace"))
                            if len(samples) < 3:
                                samples.append(f"[topic] {frame[:40]!r}")
            except zmq.Again:
                pass

        try:
            sock.close()
            ctx.term()
        except Exception:
            pass

        if total == 0:
            lines.append(
                "  ✗ No ZMQ frames received.\n"
                "    The info port may be bound but not routing to this host,\n"
                "    or the RE Manager is not publishing on that address.\n"
            )
        else:
            lines.append(f"  ✓ Received {total} frames in {duration:.0f} s.\n")
            if topics_seen:
                lines.append(f"    ZMQ topics seen:  {sorted(topics_seen)}\n")
            lines.append(f"    Message types:    {sorted(types_seen)}\n")
            if samples:
                lines.append("    Sample frames:\n")
                for s in samples:
                    lines.append(f"      {s}\n")
            if console_msgs:
                lines.append(f"    console_output messages: {console_msgs}\n")
            else:
                lines.append(
                    "    ✗ No console_output in this window (normal for idle env).\n"
                    "    → Open Env while the console is visible — startup\n"
                    "      messages from re_startup_mongo.py should appear live.\n"
                )
        return "".join(lines)

    def _history_fetch_loop(self):
        """Dedicated thread: fetches history only when triggered by count change.

        Decoupled from the poll loop so json.loads of the full history payload
        (potentially 100s of KB) never blocks status/queue signal delivery.
        """
        while self._history_active:
            triggered = self._history_fetch_event.wait(timeout=5.0)
            if not triggered:
                continue
            self._history_fetch_event.clear()
            if self.rm is None:
                continue
            try:
                with self._rm_lock:
                    h = self.rm.history_get()
                self._cached_history = h
                items = h.get("items", [])
                self.history_updated.emit(items)
            except Exception:
                pass

    def poll(self):
        _prev_env_state     = None
        _prev_manager_state = None
        _opening_env        = False  # True after closed→executing_task

        while self._active:
            if self.rm and not self._is_connecting:
                if self._reload_plans_requested and time.monotonic() >= self._reload_not_before:
                    self._reload_plans_requested = False
                    if not self._load_plans_devices(reload=True):
                        # env busy (e.g. script task still running) — retry a few times
                        if self._reload_follow_ups > 0:
                            self._reload_follow_ups -= 1
                            self._reload_plans_requested = True
                            self._reload_not_before = time.monotonic() + 1.5
                    elif self._reload_follow_ups > 0:
                        self._reload_follow_ups -= 1
                        self._reload_plans_requested = True
                        self._reload_not_before = time.monotonic() + 2.0
                try:
                    _step = "status"
                    _t_call = time.monotonic()
                    with self._rm_lock:
                        status = self.rm.status()
                        _step = "queue_get"
                        queue  = self.rm.queue_get()
                    self._polls_ok = getattr(self, "_polls_ok", 0) + 1
                    self._poll_timeouts = 0
                    self._last_poll_error = None

                    # Trigger a background history fetch when scan count changes.
                    # history_get() can return 100s of KB (json.loads holds GIL
                    # ~200 ms); running it in _history_fetch_loop decouples it from
                    # the fast status/queue poll.
                    n_history = status.get("items_in_history", -1)
                    if n_history != self._last_history_count:
                        self._last_history_count = n_history
                        self._history_fetch_event.set()

                    # Also trigger when the running item changes: new uid means a
                    # plan just started (previous plan finished).  In queueserver
                    # v0.0.25, items_in_history may not increment during a
                    # continuous queue run, so this is the reliable signal that a
                    # completed plan is waiting in history.
                    # _last_running_uid is reset to None on every disconnect so the
                    # first poll after reconnect ALWAYS triggers a fetch — this
                    # catches plans that completed while the Mac was asleep.
                    running_uid = (queue.get("running_item") or {}).get("item_uid", "")
                    if running_uid != self._last_running_uid:
                        _prev_running = self._last_running_uid
                        self._last_running_uid = running_uid
                        self._history_fetch_event.set()
                        # Race guard: the server may not have committed the just-finished
                        # plan to history by the time the immediate fetch runs above.
                        # Schedule a second fetch 2.5 s later so the plan is reliably
                        # caught even if the immediate fetch sees stale state.
                        if _prev_running:
                            _t = threading.Timer(2.5, self._history_fetch_event.set)
                            _t.daemon = True
                            _t.start()

                    # Periodic fallback: fetch history every ~30 s regardless of
                    # other triggers.  Catches any plans completed while the app
                    # was disconnected or sleeping that slipped through the
                    # running_item / items_in_history triggers.
                    self._poll_count += 1
                    if self._poll_count % 30 == 0:
                        self._history_fetch_event.set()

                    self._last_manager_state = status.get("manager_state", "idle")
                    if self._pv_names_pending and self._last_manager_state == "idle":
                        self._pv_names_pending = False
                        self.fetch_device_pvnames()
                    # Save before auto-clear so transition logic can check whether
                    # the completing task was ours (non-empty) or external (empty).
                    _prev_app_task = self._current_task
                    if self._last_manager_state != "executing_task":
                        self._current_task = ""
                    status["_app_task"] = self._current_task
                    self.status_updated.emit(status)
                    self.queue_updated.emit(queue.get("items", []))
                    self.running_item_updated.emit(queue.get("running_item") or {})
                    # history_updated is emitted by _history_fetch_loop whenever
                    # items_in_history changes — NOT on every poll tick.  Emitting
                    # it here from the cache every second triggered a full rebuild
                    # of the 863-item history list on the main thread each tick.

                    env_state = status.get("worker_environment_state", "")
                    if not env_state:
                        env_state = "idle" if status.get("worker_environment_exists") else "closed"

                    # environment_open() goes: closed → executing_task → idle.
                    # script_upload / function_execute goes: idle → executing_task → idle.
                    # Only fire env_opened for the first case.
                    # _was_open uses a wider set that includes executing_task so that
                    # a function_execute completing (executing_task → idle) is NOT
                    # treated as a fresh env-open event.
                    _OPEN_STATES     = ("idle", "executing_plan", "paused")
                    _OPEN_OR_TASK    = ("idle", "executing_plan", "paused", "executing_task")
                    _env_open = env_state in _OPEN_STATES
                    _was_open = _prev_env_state in _OPEN_OR_TASK
                    _was_task = _prev_env_state == "executing_task"

                    if env_state == "executing_task" and _prev_env_state in (None, "closed"):
                        _opening_env = True
                    elif env_state == "closed":
                        _opening_env = False

                    # True when env genuinely opened from closed, OR on the very
                    # first poll (_prev_env_state is None) where we have no history
                    # and must upload custom plans to ensure they are current.
                    # False only when reconnecting to an env that was already open
                    # before disconnect (_prev_env_state has a known value).
                    _opened_from_closed = (
                        (_was_task and env_state == "idle" and _opening_env) or
                        (_prev_env_state is None and _env_open)
                    )
                    just_opened = (
                        (_env_open and (not _was_open or _prev_env_state is None)) or
                        (_was_task and env_state == "idle" and _opening_env)
                    )

                    if just_opened:
                        _opening_env = False
                        self._load_plans_devices()
                        self.fetch_device_pvnames()
                        self.env_opened.emit(_opened_from_closed)
                    elif _was_task and env_state == "idle" and _prev_app_task:
                        # Our own script_upload or function_execute finished —
                        # reload plans/devices. Skip read-only queries (they
                        # don't change the namespace) and external tasks (empty
                        # _prev_app_task).  Reloading after get_device_pvnames
                        # would re-trigger fetch → infinite loop.
                        _READONLY = ("get_device_pvnames", "read_devices_status")
                        if not (_prev_app_task in _READONLY or
                                _prev_app_task.startswith("set_sim_device")):
                            self._load_plans_devices()
                    elif env_state == "closed" and _was_open:
                        self.env_closed.emit()

                    _prev_env_state = env_state

                    # Drain both ZMQ subscriber and SSH log tailer
                    msgs = self._console_mon.drain() + self._log_tailer.drain()
                    if msgs:
                        self.console_updated.emit("".join(msgs))
                    # Drain bluesky event documents for adaptive ETA estimation
                    try:
                        while True:
                            seq_num = self._doc_writer.event_queue.get_nowait()
                            self.scan_point_completed.emit(seq_num)
                    except _queue.Empty:
                        pass
                    # Drain start/stop documents for real-time Plans Log updates
                    try:
                        while True:
                            doc_name, doc = self._doc_writer.doc_queue.get_nowait()
                            if doc_name == "start":
                                self.scan_start_doc.emit(doc)
                            elif doc_name == "stop":
                                self.scan_stop_doc.emit(doc)
                    except _queue.Empty:
                        pass
                except Exception as _poll_exc:
                    # A request timeout while the RE worker runs a foreground task
                    # (e.g. get_device_pvnames on a slow devices file) is not a lost
                    # connection: keep polling and only give up after several in a row.
                    if (type(_poll_exc).__name__ == "RequestTimeoutError"
                            and not self._is_connecting):
                        self._poll_timeouts = getattr(self, "_poll_timeouts", 0) + 1
                        if self._poll_timeouts < 4:
                            if self._poll_timeouts == 1:
                                self.console_updated.emit(
                                    "[EasyBluesky] RE Manager did not answer in time "
                                    "(busy?) — retrying before disconnecting\n")
                            continue
                    self._poll_timeouts = 0
                    if not self._is_connecting:
                        # Say why — otherwise the app just shows "disconnected"
                        # and reconnects in a loop with no hint of the cause.
                        import traceback as _tb
                        _key = f"{type(_poll_exc).__name__}: {_poll_exc}"
                        if _key != getattr(self, "_last_poll_error", None):
                            self._last_poll_error = _key
                            self.console_updated.emit(
                                f"[EasyBluesky] Poll failed in {locals().get('_step', '?')} after "
                                f"{time.monotonic() - locals().get('_t_call', time.monotonic()):.1f} s "
                                f"({getattr(self, '_polls_ok', 0)} polls ok since last failure), disconnecting:\n"
                                + "".join(_tb.format_exception(
                                    type(_poll_exc), _poll_exc,
                                    _poll_exc.__traceback__)[-6:])
                                + self._thread_dump())
                        self._polls_ok = 0
                        self.rm = None
                        self.disconnected.emit()
            time.sleep(self._poll_interval)

    @staticmethod
    def _thread_dump(depth: int = 4) -> str:
        """What every thread is doing right now (innermost frames) — diagnostic
        for ZMQ timeouts caused by another thread hogging the GIL."""
        import traceback as _tb
        names = {t.ident: t.name for t in threading.enumerate()}
        out = ["  --- thread dump ---\n"]
        for tid, frame in _sys._current_frames().items():
            out.append(f"  [{names.get(tid, tid)}]\n")
            _d = 16 if names.get(tid) == "MainThread" else depth
            for fs in _tb.extract_stack(frame)[-_d:]:
                out.append(f"    {Path(fs.filename).name}:{fs.lineno} {fs.name}\n")
        return "".join(out)

    def disconnect(self):
        """Drop the ZMQ connection immediately without stopping the poll loop."""
        self._console_mon.stop()
        self._log_tailer.stop()
        self._doc_writer.stop()
        self.rm = None
        self._last_history_count = -1    # force re-fetch on next connect
        self._last_running_uid   = None  # None sentinel: always triggers on first poll after reconnect
        self.disconnected.emit()

    def request_history_fetch(self):
        """Trigger an out-of-band history re-fetch (e.g. to retry items with no exit_status)."""
        self._history_fetch_event.set()

    def stop(self):
        self._active = False
        self._history_active = False
        self._history_fetch_event.set()  # unblock the history thread so it can exit

    # ── Queue operations ───────────────────────────────────────────────────────
    def execute_item(self, item):
        """Execute an item immediately, bypassing queue waiting."""
        try:
            with self._rm_lock:
                r = self.rm.item_execute(item=item)
            if r.get("success"):
                return True, "Executing immediately"
            return False, r.get("msg", "Unknown error")
        except Exception as e:
            return False, str(e)

    def add_item(self, item, pos=None):
        if self.locked_out:
            holder = self.lock_holder or "another computer"
            return False, (
                f"Operator lock held by {holder}.\n"
                f"Click the 🔒 lock icon in the toolbar to take control."
            )
        try:
            with self._rm_lock:
                kwargs = {"item": item}
                if pos is not None:
                    kwargs["pos"] = pos
                r = self.rm.item_add(**kwargs)
            if r.get("success"):
                item_uid = (r.get("item") or {}).get("item_uid", "")
                return True, item_uid
            return False, r.get("msg", "Unknown error")
        except Exception as e:
            return False, str(e)

    def update_item(self, item):
        try:
            with self._rm_lock:
                r = self.rm.item_update(item=item, replace=True)
            if r.get("success"):
                return True, "Plan updated"
            return False, r.get("msg", "Unknown error")
        except Exception as e:
            return False, str(e)

    def remove_item(self, uid):
        try:
            with self._rm_lock:
                r = self.rm.item_remove(uid=uid)
            if r.get("success"):
                return True, "Plan removed"
            return False, r.get("msg", "Unknown error")
        except Exception as e:
            return False, str(e)

    def move_item(self, uid, pos_dest):
        try:
            with self._rm_lock:
                r = self.rm.item_move(uid=uid, pos_dest=pos_dest)
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def clear_queue(self):
        try:
            with self._rm_lock:
                r = self.rm.queue_clear()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def clear_history(self):
        try:
            with self._rm_lock:
                r = self.rm.history_clear()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def request_history_fetch(self):
        """Force the next poll tick to re-fetch history.

        Called by experiments_tab when a history item had no exit_status yet
        (queueserver race), so the entry is retried 2 s later without waiting
        for the 30-tick forced-refresh window.
        """
        self._last_history_count = -1

    # ── RE operations ──────────────────────────────────────────────────────────
    def queue_start(self):
        try:
            with self._rm_lock:
                r = self.rm.queue_start()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def queue_stop(self):
        try:
            with self._rm_lock:
                r = self.rm.queue_stop()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def queue_mode_set(self, mode: dict) -> tuple:
        try:
            with self._rm_lock:
                r = self.rm.queue_mode_set(mode=mode)
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def re_pause(self, option="deferred"):
        try:
            with self._rm_lock:
                r = self.rm.re_pause(option=option)
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def re_resume(self):
        try:
            with self._rm_lock:
                r = self.rm.re_resume()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def re_abort(self):
        try:
            with self._rm_lock:
                r = self.rm.re_abort()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def re_stop(self):
        try:
            with self._rm_lock:
                r = self.rm.re_stop()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def open_environment(self):
        try:
            with self._rm_lock:
                r = self.rm.environment_open()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def close_environment(self):
        try:
            with self._rm_lock:
                r = self.rm.environment_close()
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            return False, str(e)

    def request_plan_origins(self):
        """Fetch where/when each plan was uploaded; emits plan_origins_ready."""
        if self.rm is None:
            return
        if getattr(self, "_origins_reader", None) is not None and self._origins_reader.isRunning():
            return
        if self._last_manager_state in ("executing_plan", "executing_queue"):
            return
        self._origins_reader = _PlanOriginsReader(self.rm, self._rm_lock)
        self._origins_reader.origins_ready.connect(self.plan_origins_ready)
        self._origins_reader.start()

    def fetch_plan_origins(self, timeout: float = 8.0):
        """Blocking variant for the overwrite check; None if it cannot be determined."""
        if self.rm is None or self._last_manager_state in ("executing_plan", "executing_queue"):
            return None
        return _fetch_plan_origins(self.rm, self._rm_lock, timeout)

    def upload_script(self, script, source=None):
        """Upload *script*; *source* (a file path or label) is recorded as its origin."""
        if source is not None:
            from .plan_provenance import with_provenance
            script = with_provenance(script, source)
        self._current_task = "script_upload"
        try:
            with self._rm_lock:
                r = self.rm.script_upload(script=script)
            self._current_task = ""
            return r.get("success", False), r.get("msg", "")
        except Exception as e:
            self._current_task = ""
            return False, str(e)

    def upload_scripts(self, scripts: list, sources: list = None) -> list:
        """Upload multiple Python script strings via script_upload.

        *sources* gives the origin (file path) of each script.  Returns a list of
        (ok, msg) tuples, one per script.  Stops on the first failure and fills
        remaining entries with (False, "skipped").
        """
        if sources:
            from .plan_provenance import with_provenance
            scripts = [with_provenance(c, sources[i] if i < len(sources) else "")
                       for i, c in enumerate(scripts)]
        self._current_task = "script_upload"
        results = []
        for script in scripts:
            try:
                with self._rm_lock:
                    r = self.rm.script_upload(script=script)
                ok  = r.get("success", False)
                msg = r.get("msg", "")
                results.append((ok, msg))
                if not ok:
                    break
            except Exception as e:
                results.append((False, str(e)))
                break
        skipped = len(scripts) - len(results)
        results.extend([(False, "skipped")] * skipped)
        self._current_task = ""
        return results

    def _on_device_read_error(self, msg: str) -> None:
        _m = msg.lower()
        if "environment is not open" not in _m and "must be in idle" not in _m:
            self.error_occurred.emit(msg)

    def read_devices_status(self):
        """Submit read_devices_status() to the RE environment and emit device_readings_updated when done."""
        if self.rm is None:
            self.error_occurred.emit("Not connected — cannot read device status")
            return
        if self._device_reader is not None and self._device_reader.isRunning():
            return  # already in progress
        self._current_task = "read_devices_status"
        self._device_reader = _DeviceStatusReader(self.rm, self._rm_lock)
        self._device_reader.readings_ready.connect(self.device_readings_updated)
        self._device_reader.read_error.connect(self.device_read_error)
        self._device_reader.read_error.connect(self._on_device_read_error)
        self._device_reader.finished.connect(lambda: self._clear_task("read_devices_status"))
        self._device_reader.start()

    def set_sim_device(self, name: str, value: float):
        """Call set_sim_device() in the RE environment via a proper QThread that polls task_result."""
        if self.rm is None:
            return
        if self._sim_device_setter is not None and self._sim_device_setter.isRunning():
            # Previous set still in flight — drop this one to avoid stacking requests.
            return
        self._current_task = f"set_sim_device({name})"
        self._sim_device_setter = _SimDeviceSetter(self.rm, self._rm_lock, name, value)
        self._sim_device_setter.done.connect(self.sim_device_set_done)
        self._sim_device_setter.finished.connect(lambda: self._clear_task(f"set_sim_device({name})"))
        self._sim_device_setter.start()

    def pump_action(self, action: str):
        """Run pump_stop / pump_restore / pump_forget in the RE environment (background task).

        Emits pump_action_done(action, ok, result).  Runs while a plan is paused.
        """
        if self.rm is None:
            self.pump_action_done.emit(action, False, {"errors": ["not connected to the RE Manager"]})
            return
        runner = _PumpActionRunner(self.rm, self._rm_lock, action)
        runner.done.connect(self.pump_action_done)
        self._pump_runners.append(runner)
        runner.finished.connect(lambda r=runner: self._pump_runners.remove(r) if r in self._pump_runners else None)
        runner.start()

    def fetch_plan_sources(self):
        """Ask the RE environment for the source of every user plan (background task).

        Emits plan_sources_ready(ok, result).  Works while a plan is running or paused.
        """
        if self.rm is None:
            self.plan_sources_ready.emit(False, {"errors": ["not connected to the RE Manager"]})
            return
        runner = _PumpActionRunner(self.rm, self._rm_lock, "get_plan_sources")
        runner.done.connect(lambda _a, ok, res: self.plan_sources_ready.emit(ok, res))
        self._pump_runners.append(runner)
        runner.finished.connect(lambda r=runner: self._pump_runners.remove(r) if r in self._pump_runners else None)
        runner.start()

    def fetch_scan_log(self, remote_path: str):
        """Fetch scans_log.json from the remote machine via SFTP.

        Emits scan_log_ready(bytes) on success or scan_log_error(str) on failure.
        If SSH settings are not available (local/sim profile), emits scan_log_error.
        """
        if not self._ssh_settings.get("host"):
            self.scan_log_error.emit("No SSH host configured — cannot fetch remote scan log")
            return
        if self._scan_log_fetcher and self._scan_log_fetcher.isRunning():
            return   # already in flight
        self._scan_log_fetcher = _ScanLogFetcher(self._ssh_settings, remote_path)
        self._scan_log_fetcher.data_ready.connect(self.scan_log_ready)
        self._scan_log_fetcher.fetch_error.connect(self.scan_log_error)
        self._scan_log_fetcher.start()

    def _clear_task(self, name: str) -> None:
        if self._current_task == name:
            self._current_task = ""

    def reset_scan_id(self):
        """Reset the RunEngine scan_id counter to 0 (fire-and-forget background thread)."""
        if self.rm is None:
            return
        self._current_task = "reset_scan_id"
        def _run():
            try:
                from bluesky_queueserver_api import BFunc
                with self._rm_lock:
                    self.rm.function_execute(item=BFunc("reset_scan_id"))
            except Exception:
                pass
            finally:
                self._clear_task("reset_scan_id")
        import threading
        threading.Thread(target=_run, daemon=True).start()

    def _pv_names_cache_path(self) -> Path:
        import re as _re
        key = _re.sub(r"[^A-Za-z0-9]+", "_", getattr(self, "_ctrl_key", "") or "default")
        return Path.home() / ".easy_bluesky" / f"pvnames_{key.strip('_')}.json"

    def _load_pv_names_cache(self) -> dict:
        try:
            d = json.loads(self._pv_names_cache_path().read_text())
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _on_pv_names_fresh(self, pv_map: dict):
        if pv_map:
            try:
                path = self._pv_names_cache_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(pv_map))
            except Exception:
                pass
        self.pv_names_ready.emit(pv_map)

    def fetch_device_pvnames(self):
        """Fetch PV names for all devices from the RE environment and emit pv_names_ready."""
        if self.rm is None:
            return
        if self._pv_names_reader is not None and self._pv_names_reader.isRunning():
            return
        # Don't start a function_execute while a plan is running — it may block
        # on the ZMQ socket and hold _rm_lock for the entire plan duration.
        if self._last_manager_state in ("executing_plan", "executing_queue"):
            # PV names do not change during a scan: show the ones saved from the last
            # successful fetch now, and fetch fresh ones as soon as the manager is idle.
            if self._pv_names_pending:
                return                      # already waiting; do not re-emit
            self._pv_names_pending = True
            cached = self._load_pv_names_cache()
            if cached:
                self.pv_names_ready.emit(cached)
                self.pv_names_cached.emit()
            else:
                # Wording matches the "manager busy" checks in main/devices tab, which
                # treat it as transient (no re-upload, no error state).
                self.pv_names_error.emit(
                    "A plan is running — device PV names load when it finishes "
                    "(RE Manager must be in idle state)")
            return
        self._pv_names_pending = False
        self._current_task = "get_device_pvnames"
        self._pv_names_reader = _PVNamesReader(self.rm, self._rm_lock)
        self._pv_names_reader.pv_names_ready.connect(self._on_pv_names_fresh)
        self._pv_names_reader.read_error.connect(self.pv_names_error)
        self._pv_names_reader.finished.connect(lambda: self._clear_task("get_device_pvnames"))
        self._pv_names_reader.start()

    def last_manager_state(self) -> str:
        """Return the last known manager_state string from the poll thread."""
        return self._last_manager_state or "unknown"

    def is_executing_task(self) -> bool:
        """Return True if RE Manager is in executing_task state.

        Checks the last known server-side manager_state (updated every poll
        cycle) — covers function_execute, script_upload, and any other admin
        task, not just the local QThread readers we happen to track.
        """
        if self._last_manager_state == "executing_task":
            return True
        dr = self._device_reader
        pn = self._pv_names_reader
        return bool((dr is not None and dr.isRunning()) or
                    (pn is not None and pn.isRunning()))
