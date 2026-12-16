"""experiments_tab.py — Experiments tab: experiment manager, queue, live plot, plan log."""

import errno
import json
import os
import re
import socket
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

try:
    import h5py
    H5PY_AVAILABLE = True
except ImportError:
    H5PY_AVAILABLE = False

from qtpy.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QSplitter, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QInputDialog, QFileDialog, QMessageBox,
    QAbstractItemView, QTabWidget, QComboBox, QPlainTextEdit, QDialog,
    QDialogButtonBox, QMainWindow, QLineEdit, QFormLayout, QGroupBox,
    QMenu, QFrame, QCheckBox, QSpinBox, QProgressBar, QSizePolicy,
)
from qtpy.QtCore import Signal, Qt, QThread, QTimer, QFileSystemWatcher, QItemSelectionModel
from qtpy.QtGui import QColor, QFont, QDesktopServices, QKeySequence
try:
    from qtpy.QtGui import QShortcut          # Qt6
except ImportError:                           # Qt5
    from qtpy.QtWidgets import QShortcut
from qtpy.QtCore import QUrl

from .config import (
    SUCCESS, DANGER, WARNING, ACCENT,
    EXPERIMENTS_DIR, ACTIVE_EXPERIMENT_FILE, PLOT_COLORS, UI_PREFS_FILE,
    ESAF_INFO_FILE, PLAN_TIMING_DB,
)
from .plan_timing import PlanTimingDB
from .live_viewer import LiveViewer
from .widgets import PlanDialog
from .plan_summary import plan_tooltip
from .queue_manager import RunDetailDialog
from .report_generator import generate_report

# ── Recent-experiments tracking file ──────────────────────────────────────────
# Stores experiments created or opened from ANY location (not just EXPERIMENTS_DIR).
# Per-computer — lives in ~/.easy_bluesky/ alongside connection.json.

_RECENT_FILE = Path.home() / ".easy_bluesky" / "recent_experiments.json"

_ESAF_PATH_RE = re.compile(r"(?:^|[\\/])ESAF[-_](\d+)", re.IGNORECASE)

# Fields from the ESAF API response that are large/redundant and should not
# be written into esaf_info.json.
_ESAF_SKIP_FIELDS = {"raw_json", "raw_data", "_sa_instance_state"}


def _clean_esaf_record(rec: dict) -> dict:
    """Return a copy of rec with internal/bulky server fields removed."""
    return {k: v for k, v in rec.items() if k not in _ESAF_SKIP_FIELDS}


def _esaf_id_from_path(path: str) -> dict:
    """Return {"esaf_id": id} if the path contains an ESAF folder pattern, else {}."""
    m = _ESAF_PATH_RE.search(path)
    return {"esaf_id": m.group(1)} if m else {}


def _load_ui_prefs() -> dict:
    try:
        return json.loads(Path(UI_PREFS_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {}

def _save_ui_prefs(prefs: dict):
    try:
        p = Path(UI_PREFS_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(prefs, indent=2), encoding="utf-8")
    except Exception:
        pass


def _load_recent_list() -> list:
    """Return list of {path, name, created, ...} dicts, newest first."""
    try:
        if _RECENT_FILE.exists():
            return json.loads(_RECENT_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return []


def _save_recent_list(entries: list):
    try:
        _RECENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        _RECENT_FILE.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    except Exception:
        pass


def _add_to_recent_list(path: str, info: dict):
    """Upsert an experiment into the recent list, keeping newest first."""
    entries = _load_recent_list()
    entries = [e for e in entries if e.get("path") != path]
    entries.insert(0, {"path": path, **info})
    _save_recent_list(entries[:30])

# Plans that never produce detector data — shown in neutral color in logs
_MOTION_PLANS = frozenset({
    "mv", "mvr", "abs_set", "rel_set", "move", "sleep", "rd", "set",
    "kickoff", "complete", "collect", "null",
})
_NEUTRAL_COLOR = "#aaaaaa"  # light grey for motion-only plans


def _is_motion_only(name: str, kwargs: dict) -> bool:
    return name.lower() in _MOTION_PLANS


def _same_experiment(path_a: str, path_b: str, n: int = 2) -> bool:
    """Compare experiment directories across OS mount points.

    Different clients may access the same NFS share under different mount paths
    (e.g. /Volumes/data-2/... on Mac vs Y:\\... on Windows).  Comparing only the
    last *n* path components case-insensitively avoids false foreign-experiment
    warnings when the paths refer to the same physical directory.
    """
    def _tail(p: str) -> tuple:
        parts = p.replace("\\", "/").rstrip("/").split("/")
        return tuple(c.lower() for c in parts[-n:] if c)

    return bool(path_a) and bool(path_b) and _tail(path_a) == _tail(path_b)


def _next_scan_num_for(exp_path: str) -> int:
    """Return the next scan_num from plans_log.jsonl (completed scans only).

    Callers with live queue access can rely on _renumber_queue() firing on the
    next poll to assign final scan_nums after any queue mutation.
    """
    max_seen = 0
    p = Path(exp_path) / "plans_log.jsonl"
    if not p.exists():
        return 1
    try:
        with open(p) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    sn = json.loads(line).get("scan_num")
                    if sn is not None and int(sn) > max_seen:
                        max_seen = int(sn)
                except Exception:
                    pass
    except Exception:
        pass
    return max_seen + 1


def _read_scan_num_json(exp_path: str) -> int:
    """Return last_completed from scan_num.json, or fall back to plans_log parse."""
    try:
        p = Path(exp_path) / "scan_num.json"
        if p.exists():
            return int(json.loads(p.read_text()).get("last_completed", 0))
    except Exception:
        pass
    # Backward compat for experiments that predate scan_num.json.
    return _next_scan_num_for(exp_path) - 1


def _jsonl_dicts(path: Path):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except Exception:
        return


def _max_reserved_scan_num(exp_path: str) -> int:
    """Highest scan_num in queued_scans.jsonl (reservations by any client + RE-side
    replacements of stale loop numbers).  0 when the file is missing."""
    best = 0
    for e in _jsonl_dicts(Path(exp_path) / "queued_scans.jsonl"):
        try:
            best = max(best, int(e.get("scan_num")))
        except (TypeError, ValueError):
            pass
    return best


def _reserve_scan_num(exp_path: str, scan_num: int, name: str = "") -> None:
    """Record a queue-time reservation so the RE side and other clients skip the number."""
    try:
        with open(Path(exp_path) / "queued_scans.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"scan_num": int(scan_num), "name": name,
                                 "client_host": socket.gethostname(),
                                 "queued_at": time.time()}) + "\n")
    except Exception:
        pass


def _actual_scan_num(exp_path: str, run_uids) -> "int | None":
    """scan_num a finished run really used, from scan_nums.jsonl (written by the RE
    machine when the run starts).  It differs from the queued md value when the RE side
    replaced a stale number (loop re-queue, aborted plan put back).  None if unknown."""
    wanted = {u for u in (run_uids or []) if u}
    if not wanted or not exp_path:
        return None
    for e in _jsonl_dicts(Path(exp_path) / "scan_nums.jsonl"):
        if e.get("uid") in wanted:
            try:
                return int(e.get("scan_num"))
            except (TypeError, ValueError):
                return None
    return None


def _write_scan_num_json(exp_path: str, scan_num: int):
    """Atomically update last_completed in scan_num.json (never decreases)."""
    try:
        p = Path(exp_path) / "scan_num.json"
        current = 0
        if p.exists():
            try:
                current = int(json.loads(p.read_text()).get("last_completed", 0))
            except Exception:
                pass
        if scan_num <= current:
            return
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"last_completed": scan_num}))
        tmp.replace(p)
    except Exception:
        pass


# ── MongoDB-based HDF5 exporter (whole experiment) ────────────────────────────

class _MongoHDF5Exporter(QThread):
    """Export all runs for an experiment from MongoDB to one HDF5 file."""
    progress = Signal(int, int)   # (done, total)
    done     = Signal(str)
    error    = Signal(str)

    def __init__(self, host, port, db_name, exp_dir, entries, path, parent=None):
        super().__init__(parent)
        self._host    = host
        self._port    = port
        self._db      = db_name
        self._exp_dir = exp_dir
        self._entries = entries   # list of plans_log.jsonl dicts
        self._path    = path

    def run(self):
        try:
            import pymongo
            from .hdf5_export import run_from_mongo, write_run
            client = pymongo.MongoClient(
                self._host, self._port, serverSelectionTimeoutMS=5000
            )
            db = client[self._db]

            with h5py.File(self._path, "w") as hf:
                meta = hf.create_group("metadata")
                exp_name = Path(self._exp_dir).name if self._exp_dir else ""
                if exp_name:
                    meta.attrs["experiment_name"] = exp_name
                if self._exp_dir:
                    meta.attrs["exp_dir"] = self._exp_dir
                meta.attrs["n_scans"] = len(self._entries)

                for i, entry in enumerate(self._entries):
                    run_uids  = entry.get("run_uids", [])
                    uid       = run_uids[0] if run_uids else ""
                    scan_num  = entry.get("scan_num", i + 1)
                    name      = entry.get("name", "?")
                    kwargs    = entry.get("kwargs", {}) or {}
                    md        = kwargs.get("md", {}) or {}
                    grp_name  = f"scan_{scan_num:04d}"

                    grp = hf.create_group(grp_name)
                    grp.attrs["plan_name"]   = name
                    grp.attrs["scan_num"]    = int(scan_num)
                    grp.attrs["exit_status"] = entry.get("exit_status", "")
                    grp.attrs["timestamp"]   = entry.get("timestamp", "")
                    if entry.get("duration_s") is not None:
                        grp.attrs["duration_s"] = float(entry["duration_s"])
                    for attr in ("sample_name", "sample_description", "exp_dir"):
                        v = md.get(attr, "")
                        if v:
                            grp.attrs[attr] = str(v)
                    if uid:
                        grp.attrs["uid"] = uid

                    if uid:
                        try:
                            write_run(grp, run_from_mongo(db, uid))
                        except Exception as _we:
                            grp.attrs["export_error"] = str(_we)

                    self.progress.emit(i + 1, len(self._entries))

            client.close()
            self.done.emit(self._path)
        except Exception as exc:
            self.error.emit(str(exc))


def _parse_jsonl_run(path) -> dict:
    """Parse a JSONL run file and return {field: numpy_array} for event data.

    Each line in the file is [doc_type, doc_body].  Collects data from
    'event' and 'event_page' documents and returns float arrays per field.
    Returns {} if no event data is found.
    """
    import numpy as _np

    fields: dict = {}   # field -> list of raw values
    from .run_docs import PrimaryOnly
    _po = PrimaryOnly()

    try:
        with open(path) as _fh:
            for line in _fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    doc_type, doc = json.loads(line)
                except Exception:
                    continue
                if not _po.keep(doc_type, doc):
                    continue

                if doc_type == "event":
                    data = doc.get("data", {})
                    for k, v in data.items():
                        fields.setdefault(k, []).append(v)

                elif doc_type == "event_page":
                    data     = doc.get("data", {})
                    seq_nums = doc.get("seq_num", [])
                    n        = len(seq_nums) if seq_nums else 0
                    for k, v_list in data.items():
                        if isinstance(v_list, list):
                            fields.setdefault(k, []).extend(v_list)
                        else:
                            fields.setdefault(k, []).extend([v_list] * n)
    except Exception:
        pass

    if not fields:
        return {}

    result = {}
    for k, vals in fields.items():
        arr = []
        for v in vals:
            try:
                arr.append(float(v))
            except (TypeError, ValueError):
                arr.append(float("nan"))
        result[k] = _np.array(arr)
    return result


class _JSONLHDFExporter(QThread):
    """Export all runs for an experiment from JSONL run files to one HDF5 file."""
    progress = Signal(int, int)   # (done, total)
    done     = Signal(str)
    error    = Signal(str)

    def __init__(self, exp_path, entries, path, parent=None):
        super().__init__(parent)
        self._exp_path = exp_path
        self._entries  = entries   # list of plans_log.jsonl dicts
        self._path     = path

    def run(self):
        try:
            from .hdf5_export import run_from_jsonl, write_run
            with h5py.File(self._path, "w") as hf:
                meta     = hf.create_group("metadata")
                exp_name = Path(self._exp_path).name if self._exp_path else ""
                if exp_name:
                    meta.attrs["experiment_name"] = exp_name
                if self._exp_path:
                    meta.attrs["exp_dir"] = self._exp_path
                meta.attrs["n_scans"] = len(self._entries)

                for i, entry in enumerate(self._entries):
                    run_uids = entry.get("run_uids", [])
                    uid      = run_uids[0] if run_uids else ""
                    scan_num = entry.get("scan_num", i + 1)
                    name     = entry.get("name", "?")
                    kwargs   = entry.get("kwargs", {}) or {}
                    md       = kwargs.get("md", {}) or {}
                    grp_name = f"scan_{scan_num:04d}"

                    grp = hf.create_group(grp_name)
                    grp.attrs["plan_name"]   = name
                    grp.attrs["scan_num"]    = int(scan_num)
                    grp.attrs["exit_status"] = entry.get("exit_status", "")
                    grp.attrs["timestamp"]   = entry.get("timestamp", "")
                    if entry.get("duration_s") is not None:
                        grp.attrs["duration_s"] = float(entry["duration_s"])
                    for attr in ("sample_name", "sample_description", "exp_dir"):
                        v = md.get(attr, "")
                        if v:
                            grp.attrs[attr] = str(v)
                    if uid:
                        grp.attrs["uid"] = uid

                    if uid and self._exp_path:
                        jsonl_path = Path(self._exp_path) / "runs" / f"{uid}.jsonl"
                        if jsonl_path.exists():
                            try:
                                write_run(grp, run_from_jsonl(jsonl_path))
                            except Exception as _we:
                                grp.attrs["export_error"] = str(_we)

                    self.progress.emit(i + 1, len(self._entries))

            self.done.emit(self._path)
        except Exception as exc:
            self.error.emit(str(exc))


# ── Placeholder class (kept to avoid AttributeError on legacy code paths) ─────

class _HistoryWidgetStub:
    """Minimal stub so any remaining references to history_widget don't crash."""
    def load_jsonl_file(self, *a):  pass
    def load_jsonl_files(self, *a): pass
    run_label = type("_L", (), {"setText": lambda *a: None})()


class _ESAFHealthWorker(QThread):
    """Background check of ESAF server health — non-blocking UI."""
    result = Signal(str, str)   # (status, detail)  status: ok_mongo|ok_sqlite|error|unconfigured

    def __init__(self, url: str, api_key: str, parent=None):
        super().__init__(parent)
        self._url     = url.strip()
        self._api_key = api_key.strip()

    def run(self):
        if not self._url:
            self.result.emit("unconfigured", "")
            return
        import urllib.request as _urq
        import json as _json
        try:
            url = self._url.rstrip("/") + "/api/esafs?limit=1"
            with _urq.urlopen(url, timeout=8) as resp:
                _json.loads(resp.read())
            self.result.emit("ok_sqlite", self._url)
        except Exception as exc:
            self.result.emit("error", str(exc))


# ── ESAF DOI poller ───────────────────────────────────────────────────────────

class _ESAFDoiPoller(QThread):
    """One-shot background fetch of DOI + full ESAF record from the server."""
    doi_found  = Signal(str, dict)  # (doi, full_record)
    no_doi     = Signal(dict)       # (full_record) — server reached but no DOI yet

    def __init__(self, esaf_id: str, server_url: str, parent=None):
        super().__init__(parent)
        self._esaf_id = str(esaf_id).strip()
        self._url     = server_url.rstrip("/")

    def run(self):
        if not self._url or not self._esaf_id:
            self.no_doi.emit({})
            return
        import urllib.request as _urq
        import json as _json
        try:
            # Try /api/esafs/<id> first
            url = f"{self._url}/api/esafs/{self._esaf_id}"
            with _urq.urlopen(url, timeout=10) as resp:
                record = _json.loads(resp.read())
            if isinstance(record, dict) and record.get("esaf_id"):
                doi = (record.get("doi") or "").strip()
                if doi:
                    self.doi_found.emit(doi, record)
                else:
                    self.no_doi.emit(record)
                return
            # Fallback: search the list endpoint
            list_url = f"{self._url}/api/esafs?esaf_id={self._esaf_id}&limit=5"
            with _urq.urlopen(list_url, timeout=10) as resp2:
                records = _json.loads(resp2.read())
            if isinstance(records, list):
                for rec in records:
                    if str(rec.get("esaf_id", "")) == self._esaf_id:
                        doi = (rec.get("doi") or "").strip()
                        if doi:
                            self.doi_found.emit(doi, rec)
                        else:
                            self.no_doi.emit(rec)
                        return
            self.no_doi.emit({})
        except Exception:
            self.no_doi.emit({})


# ── ESAF list fetcher (aps-esaf-fetcher public API) ───────────────────────────

class _APSESAFFetchWorker(QThread):
    """Fetch ESAF list from aps-esaf-fetcher /api/esafs endpoint."""
    done  = Signal(list)   # list of dicts
    error = Signal(str)

    def __init__(self, server_url: str, year=None, status="", parent=None):
        super().__init__(parent)
        self._url    = server_url.rstrip("/")
        self._year   = year
        self._status = status.strip()

    def run(self):
        import urllib.request as _urq
        import urllib.parse as _up
        import json as _json
        try:
            params = {"limit": 1000}
            if self._year:
                params["year"] = self._year
            if self._status:
                params["status"] = self._status
            url = self._url + "/api/esafs?" + _up.urlencode(params)
            with _urq.urlopen(url, timeout=15) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            if isinstance(data, list):
                self.done.emit(data)
            elif isinstance(data, dict) and "esafs" in data:
                self.done.emit(data["esafs"])
            else:
                self.done.emit([])
        except Exception as exc:
            self.error.emit(str(exc))


# ── Startup experiment picker ──────────────────────────────────────────────────

class _StartupExperimentDialog(QDialog):
    """
    Shown once at app launch so the user explicitly picks an experiment
    rather than silently restoring the last session's folder.
    """

    def __init__(self, recent_experiments: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Select Experiment")
        self.setMinimumWidth(540)
        self.setMinimumHeight(340)
        self.action = None   # 'new' | 'open' | (path, info) tuple

        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        lay.addWidget(QLabel("Select an experiment to work with, or create a new one:"))

        self._list = QListWidget()
        self._list.setAlternatingRowColors(True)
        for path, info in recent_experiments:
            name    = info.get("name", Path(path).name)
            created = info.get("created", "")[:10]
            short   = path if len(path) <= 60 else "…" + path[-59:]
            label   = f"{name}  ({created})" if created else name
            li = QListWidgetItem(label)
            li.setToolTip(path)
            li.setData(Qt.ItemDataRole.UserRole,     path)
            li.setData(Qt.ItemDataRole.UserRole + 1, info)
            dim = QLabel(short)   # we store as tooltip, display via text
            li.setData(Qt.ItemDataRole.UserRole + 2, short)
            self._list.addItem(li)
        self._list.itemDoubleClicked.connect(self._on_double_click)
        lay.addWidget(self._list, 1)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        lay.addWidget(sep)

        btn_row = QHBoxLayout()
        btn_new  = QPushButton("New Experiment…")
        btn_new.setObjectName("btn_primary")
        btn_new.clicked.connect(self._on_new)
        btn_open = QPushButton("Open Folder…")
        btn_open.clicked.connect(self._on_open)
        btn_skip = QPushButton("Skip")
        btn_skip.setToolTip("Continue without selecting an experiment")
        btn_skip.clicked.connect(self.reject)
        self._btn_load = QPushButton("Load Selected")
        self._btn_load.setEnabled(False)
        self._btn_load.clicked.connect(self._on_load)

        btn_row.addWidget(btn_new)
        btn_row.addWidget(btn_open)
        btn_row.addStretch()
        btn_row.addWidget(btn_skip)
        btn_row.addWidget(self._btn_load)
        lay.addLayout(btn_row)

        self._list.currentItemChanged.connect(
            lambda cur, _: self._btn_load.setEnabled(cur is not None)
        )
        if self._list.count():
            self._list.setCurrentRow(0)

    def _on_new(self):
        self.action = "new"
        self.accept()

    def _on_open(self):
        self.action = "open"
        self.accept()

    def _on_load(self):
        li = self._list.currentItem()
        if li:
            self.action = (li.data(Qt.ItemDataRole.UserRole),
                           li.data(Qt.ItemDataRole.UserRole + 1))
            self.accept()

    def _on_double_click(self, li: QListWidgetItem):
        self.action = (li.data(Qt.ItemDataRole.UserRole),
                       li.data(Qt.ItemDataRole.UserRole + 1))
        self.accept()


# ── New experiment dialog ─────────────────────────────────────────────────────

class _NewExperimentDialog(QDialog):
    """Two-tab dialog for opening or creating an experiment.

    Tab 1 "From ESAF" — open-or-create within the canonical ESAF folder structure:
        ``<experiments_root>/<pi_slug>/ESAF-<id>_<start_date>/<experiment_name>``
        Existing experiments are listed; selecting one opens it.
        Typing a new name creates a new experiment subfolder.
    Tab 2 "Manual" — the original free-form name + local/remote paths.

    Result attributes (set on accept):
        experiment_name    : str  — folder name (ESAF-id_date or manual name)
        local_parent_dir   : str  — parent dir; final path = parent/sanitized_name
        remote_exp_dir     : str  — full remote path (may be empty)
        esaf_info          : dict — ESAF metadata for experiment.json (may be {})
        open_existing_path : str  — if non-empty, open this existing experiment
                                    instead of creating a new one
    """

    def __init__(self, remote_data_root: str = "", local_data_root: str = "",
                 settings: dict = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Open / New Experiment")
        self.setMinimumWidth(600)
        self.setMinimumHeight(480)
        self._remote_data_root = remote_data_root.rstrip("/")
        self._local_data_root  = local_data_root.rstrip("/") or EXPERIMENTS_DIR
        self._settings         = settings or {}
        self.experiment_name    = ""
        self.local_parent_dir   = ""
        self.remote_exp_dir     = ""
        self.esaf_info          = {}
        self.open_existing_path = ""   # set when opening an existing run
        self._selected_esaf     = None
        self._build()

    # ── Layout ────────────────────────────────────────────────────────────────

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setSpacing(8)

        self._tabs = QTabWidget()
        self._tabs.currentChanged.connect(self._on_tab_changed)
        lay.addWidget(self._tabs, 1)

        self._build_esaf_tab()
        self._build_manual_tab()

        self._ok_btn = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._ok_btn.accepted.connect(self._on_accept)
        self._ok_btn.rejected.connect(self.reject)
        lay.addWidget(self._ok_btn)

    # ── Tab 1: From ESAF ──────────────────────────────────────────────────────

    def _build_esaf_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        # ── Filter row ────────────────────────────────────────────────────────
        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        filter_row.addWidget(QLabel("Year:"))
        self._esaf_year = QSpinBox()
        self._esaf_year.setRange(1998, 2099)
        self._esaf_year.setValue(2026)
        self._esaf_year.setFixedWidth(64)
        filter_row.addWidget(self._esaf_year)
        filter_row.addWidget(QLabel("Status:"))
        self._esaf_status_combo = QComboBox()
        self._esaf_status_combo.addItems(["(any)", "Approved", "Active", "Submitted", "Closed"])
        self._esaf_status_combo.setFixedWidth(90)
        filter_row.addWidget(self._esaf_status_combo)
        self._btn_esaf_search = QPushButton("Refresh")
        self._btn_esaf_search.clicked.connect(self._fetch_esafs)
        filter_row.addWidget(self._btn_esaf_search)
        lay.addLayout(filter_row)

        regex_row = QHBoxLayout()
        regex_row.setSpacing(6)
        regex_row.addWidget(QLabel("Technique:"))
        self._esaf_technique_combo = QComboBox()
        self._esaf_technique_combo.addItem("(any)")
        self._esaf_technique_combo.setMinimumWidth(110)
        self._esaf_technique_combo.currentTextChanged.connect(self._apply_esaf_filter)
        self._esaf_technique_combo.currentTextChanged.connect(self._save_esaf_technique_pref)
        regex_row.addWidget(self._esaf_technique_combo)
        regex_row.addWidget(QLabel("Filter (regex):"))
        self._esaf_search = QLineEdit()
        self._esaf_search.setPlaceholderText("any field — e.g.  smith|jones  or  (?i)saxs")
        self._esaf_search.setClearButtonEnabled(True)
        self._esaf_search.textChanged.connect(self._apply_esaf_filter)
        regex_row.addWidget(self._esaf_search, 1)
        self._esaf_regex_status = QLabel("")
        self._esaf_regex_status.setStyleSheet("font-size: 10px;")
        regex_row.addWidget(self._esaf_regex_status)
        lay.addLayout(regex_row)

        # ── ESAF list ─────────────────────────────────────────────────────────
        self._all_esafs: list = []   # full server response; regex filter works on this
        self._esaf_list = QListWidget()
        self._esaf_list.setMaximumHeight(150)
        self._esaf_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._esaf_list.currentItemChanged.connect(self._on_esaf_list_selection)
        self._esaf_list.itemDoubleClicked.connect(self._on_accept)
        lay.addWidget(self._esaf_list)
        self._esaf_list_status = QLabel("(click Refresh to load ESAFs from server)")
        self._esaf_list_status.setStyleSheet("color: #888; font-style: italic; font-size: 10px;")
        lay.addWidget(self._esaf_list_status)

        # ── Summary panel ─────────────────────────────────────────────────────
        summary_grp = QGroupBox("Selected ESAF")
        sg_lay = QFormLayout(summary_grp)
        sg_lay.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        sg_lay.setHorizontalSpacing(8)
        sg_lay.setVerticalSpacing(2)
        self._esaf_sum_title    = QLabel("—")
        self._esaf_sum_dates    = QLabel("—")
        self._esaf_sum_pi       = QLabel("—")
        self._esaf_sum_beamline = QLabel("—")
        self._esaf_sum_status   = QLabel("—")
        self._esaf_sum_pi_group = QLabel("—")
        for lbl in (self._esaf_sum_title, self._esaf_sum_dates, self._esaf_sum_pi,
                    self._esaf_sum_beamline, self._esaf_sum_status, self._esaf_sum_pi_group):
            lbl.setWordWrap(True)
            lbl.setStyleSheet("font-size: 10px;")
        sg_lay.addRow("Title:",    self._esaf_sum_title)
        sg_lay.addRow("Dates:",    self._esaf_sum_dates)
        sg_lay.addRow("PI:",       self._esaf_sum_pi)
        sg_lay.addRow("Beamline:", self._esaf_sum_beamline)
        sg_lay.addRow("Status:",   self._esaf_sum_status)
        sg_lay.addRow("PI Group:", self._esaf_sum_pi_group)
        lay.addWidget(summary_grp)

        # ── Existing experiments ───────────────────────────────────────────────
        runs_lbl = QLabel("Existing experiments under this ESAF:")
        runs_lbl.setStyleSheet("font-weight: bold;")
        lay.addWidget(runs_lbl)

        self._runs_list = QListWidget()
        self._runs_list.setMaximumHeight(100)
        self._runs_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._runs_list.itemSelectionChanged.connect(self._on_run_selected)
        self._runs_list.itemDoubleClicked.connect(self._on_accept)
        self._no_runs_lbl = QLabel("  (select an ESAF above)")
        self._no_runs_lbl.setStyleSheet("color: #888; font-style: italic;")
        lay.addWidget(self._runs_list)
        lay.addWidget(self._no_runs_lbl)

        # ── Separator ──────────────────────────────────────────────────────────
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #555;")
        lay.addWidget(sep)

        new_lbl = QLabel("— or create a new experiment —")
        new_lbl.setStyleSheet("color: #888; font-size: 10px;")
        new_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(new_lbl)

        new_form = QFormLayout()
        new_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        new_form.setHorizontalSpacing(12)
        self._esaf_run_name = QLineEdit()
        self._esaf_run_name.setPlaceholderText("experiment name (e.g. SAXS_day1)")
        self._esaf_run_name.textChanged.connect(self._on_new_run_name_changed)
        new_form.addRow("New experiment name:", self._esaf_run_name)
        lay.addLayout(new_form)

        # ── Path preview ───────────────────────────────────────────────────────
        path_grp = QGroupBox("Path")
        pg_lay = QFormLayout(path_grp)
        pg_lay.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        pg_lay.setHorizontalSpacing(10)
        self._esaf_local_lbl = QLabel("(select an ESAF above)")
        self._esaf_local_lbl.setWordWrap(True)
        self._esaf_local_lbl.setStyleSheet("font-size: 10px;")
        pg_lay.addRow("Local:", self._esaf_local_lbl)
        self._esaf_remote_lbl = QLabel(
            "(not configured)" if not self._remote_data_root else "(select an ESAF above)"
        )
        self._esaf_remote_lbl.setWordWrap(True)
        self._esaf_remote_lbl.setStyleSheet("font-size: 10px;")
        pg_lay.addRow("Remote:", self._esaf_remote_lbl)
        lay.addWidget(path_grp)

        self._tabs.addTab(w, "From ESAF")
        self._refresh_runs_list()
        self._update_esaf_paths()

        # Restore saved technique preference for this profile
        self._restore_esaf_technique_pref()

        # Auto-fetch if server is configured
        if (self._settings.get("esaf_server_url") or "").strip():
            QTimer.singleShot(150, self._fetch_esafs)

    def _esaf_base_path(self) -> str | None:
        """Return the ESAF folder path (pi_slug/ESAF-id_date) or None if no ESAF selected."""
        rec = self._selected_esaf
        if rec is None:
            return None
        pi_slug = re.sub(r"[^\w]", "_", (rec.get("pi_group") or rec.get("pi_name") or "").strip().lower()).strip("_") or "no_pi"
        start = (rec.get("start_date", "") or "").split("T")[0].split(" ")[0]
        esaf_folder = f"ESAF-{rec['esaf_id']}" + (f"_{start}" if start else "")
        return "/".join([self._local_data_root, pi_slug, esaf_folder])

    def _on_esaf_selected(self, record):
        """Called when an ESAF dict is selected; updates summary and path preview."""
        self._selected_esaf = record
        if record:
            self._esaf_sum_title.setText(record.get("title", "—") or "—")
            start = record.get("start_date", "")
            end   = record.get("end_date", "")
            self._esaf_sum_dates.setText(f"{start} → {end}" if (start or end) else "—")
            self._esaf_sum_pi.setText(
                f"{record.get('pi_name', '?')}  ({record.get('pi_institution', '?')})"
            )
            self._esaf_sum_beamline.setText(record.get("beamline", "—") or "—")
            self._esaf_sum_status.setText(record.get("status", "—") or "—")
            pi_group = (record.get("pi_group") or "").strip()
            if pi_group:
                self._esaf_sum_pi_group.setText(pi_group)
                self._esaf_sum_pi_group.setStyleSheet("font-size: 10px; color: #33aa44;")
            else:
                self._esaf_sum_pi_group.setText("⚠  not set — assign a PI Group in aps-esaf-fetcher first")
                self._esaf_sum_pi_group.setStyleSheet("font-size: 10px; color: #cc8800;")
        else:
            for lbl in (self._esaf_sum_title, self._esaf_sum_dates, self._esaf_sum_pi,
                        self._esaf_sum_beamline, self._esaf_sum_status, self._esaf_sum_pi_group):
                lbl.setText("—")
                lbl.setStyleSheet("font-size: 10px;")
        self._refresh_runs_list()
        self._update_esaf_paths()

    def _save_esaf_technique_pref(self, technique: str):
        profile = self._settings.get("name") or "__default__"
        prefs = _load_ui_prefs()
        prefs.setdefault(profile, {})["esaf_technique"] = technique
        _save_ui_prefs(prefs)

    def _restore_esaf_technique_pref(self):
        profile = self._settings.get("name") or "__default__"
        saved = _load_ui_prefs().get(profile, {}).get("esaf_technique", "(any)")
        # The combo only has "(any)" at this point; real techniques arrive after fetch.
        # Store for use in _on_esafs_fetched which restores the selection.
        self._saved_esaf_technique = saved

    def _fetch_esafs(self):
        """Fetch ESAF list from aps-esaf-fetcher server with current filters."""
        url = (self._settings.get("esaf_server_url") or "").strip()
        if not url:
            self._esaf_list_status.setText("⚠  No ESAF server URL in connection settings.")
            self._esaf_list_status.setStyleSheet("color: #cc8800; font-size: 10px;")
            return
        self._esaf_list_status.setText("Fetching…")
        self._esaf_list_status.setStyleSheet("color: #888; font-style: italic; font-size: 10px;")
        self._btn_esaf_search.setEnabled(False)
        self._esaf_list.clear()

        year   = self._esaf_year.value()
        status = self._esaf_status_combo.currentText()
        if status == "(any)":
            status = ""

        self._esaf_fetch_worker = _APSESAFFetchWorker(
            url, year=year, status=status, parent=self
        )
        self._esaf_fetch_worker.done.connect(self._on_esafs_fetched)
        self._esaf_fetch_worker.error.connect(self._on_esaf_fetch_error)
        self._esaf_fetch_worker.finished.connect(lambda: self._btn_esaf_search.setEnabled(True))
        self._esaf_fetch_worker.start()

    def _on_esafs_fetched(self, records: list):
        self._all_esafs = records
        # Repopulate technique combo from fetched data
        techniques = sorted({
            str(r.get("technique") or "").strip()
            for r in records
            if (r.get("technique") or "").strip()
        })
        # Prefer saved pref on first load, then the current selection on subsequent refreshes
        want = getattr(self, "_saved_esaf_technique", None) or self._esaf_technique_combo.currentText()
        self._saved_esaf_technique = None   # consumed
        self._esaf_technique_combo.blockSignals(True)
        self._esaf_technique_combo.clear()
        self._esaf_technique_combo.addItem("(any)")
        self._esaf_technique_combo.addItems(techniques)
        idx = self._esaf_technique_combo.findText(want)
        self._esaf_technique_combo.setCurrentIndex(max(0, idx))
        self._esaf_technique_combo.blockSignals(False)
        self._apply_esaf_filter()

    def _apply_esaf_filter(self):
        import re as _re
        pattern = self._esaf_search.text().strip()
        self._esaf_list.clear()

        if pattern:
            try:
                rx = _re.compile(pattern, _re.IGNORECASE)
                self._esaf_regex_status.setText("")
            except _re.error as exc:
                self._esaf_regex_status.setText(f"⚠ {exc}")
                self._esaf_regex_status.setStyleSheet("font-size: 10px; color: #cc3333;")
                return
        else:
            rx = None
            self._esaf_regex_status.setText("")

        tech_filter = self._esaf_technique_combo.currentText()
        if tech_filter == "(any)":
            tech_filter = ""

        matched = []
        for rec in self._all_esafs:
            if tech_filter and (rec.get("technique") or "").strip() != tech_filter:
                continue
            if rx is None or any(
                rx.search(str(v)) for v in rec.values() if v is not None
            ):
                matched.append(rec)

        if not matched:
            if not self._all_esafs:
                self._esaf_list_status.setText("(click Refresh to load ESAFs from server)")
                self._esaf_list_status.setStyleSheet("color: #888; font-style: italic; font-size: 10px;")
            else:
                self._esaf_list_status.setText("No ESAFs match the filter.")
                self._esaf_list_status.setStyleSheet("color: #888; font-style: italic; font-size: 10px;")
            return

        total = len(self._all_esafs)
        n = len(matched)
        if rx is not None and n < total:
            self._esaf_list_status.setText(f"{n} of {total} ESAF(s) matched.")
        else:
            self._esaf_list_status.setText(f"{total} ESAF(s) loaded.")
        self._esaf_list_status.setStyleSheet("color: #33aa44; font-size: 10px;")

        for rec in matched:
            esaf_id = rec.get("esaf_id", "?")
            title   = (rec.get("title", "") or "(no title)")[:55]
            pi      = rec.get("pi_name", "?")
            year    = rec.get("year", "")
            pi_grp  = rec.get("pi_group", "") or ""
            label   = f"#{esaf_id}  {title}  —  PI: {pi}  [{year}]"
            if pi_grp:
                label += f"  [{pi_grp}]"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, rec)
            self._esaf_list.addItem(item)

    def _on_esaf_fetch_error(self, msg: str):
        self._esaf_list_status.setText(f"✗  {msg}")
        self._esaf_list_status.setStyleSheet("color: #cc3333; font-size: 10px;")

    def _on_esaf_list_selection(self, current, _prev):
        if current is None:
            self._on_esaf_selected(None)
            return
        rec = current.data(Qt.ItemDataRole.UserRole)
        self._on_esaf_selected(rec)

    def _refresh_runs_list(self):
        """Scan the ESAF folder on disk and populate the existing-runs list."""
        self._runs_list.clear()
        base = self._esaf_base_path()
        if base is None:
            self._runs_list.setVisible(False)
            self._no_runs_lbl.setText("  (none yet — select an ESAF above)")
            self._no_runs_lbl.setVisible(True)
            return

        base_path = Path(base)
        runs = []
        if base_path.is_dir():
            for child in sorted(base_path.iterdir()):
                if child.is_dir() and (child / "experiment.json").exists():
                    try:
                        info = json.loads((child / "experiment.json").read_text())
                        created = info.get("created", "")[:16].replace("T", "  ")
                        label = f"{child.name}   —   created {created}" if created else child.name
                    except Exception:
                        label = child.name
                    runs.append((child.name, str(child), label))

        if runs:
            for name, path, label in runs:
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, path)
                self._runs_list.addItem(item)
            self._runs_list.setVisible(True)
            self._no_runs_lbl.setVisible(False)
        else:
            self._runs_list.setVisible(False)
            self._no_runs_lbl.setText("  (no experiments yet under this ESAF)")
            self._no_runs_lbl.setVisible(True)

    def _on_run_selected(self):
        """When an existing run is selected, clear the new-run name field."""
        if self._runs_list.currentItem():
            self._esaf_run_name.blockSignals(True)
            self._esaf_run_name.clear()
            self._esaf_run_name.blockSignals(False)
            self._update_esaf_paths()

    def _on_new_run_name_changed(self, text: str):
        """When typing a new name, deselect any existing run."""
        if text:
            self._runs_list.clearSelection()
        self._update_esaf_paths()

    def _update_esaf_paths(self):
        base = self._esaf_base_path()
        if base is None:
            self._esaf_local_lbl.setText("(select an ESAF above)")
            self._esaf_remote_lbl.setText("(select an ESAF above)")
            return

        selected_item = self._runs_list.currentItem()
        if selected_item:
            existing_path = selected_item.data(Qt.ItemDataRole.UserRole)
            self._esaf_local_lbl.setText(f"Open: {existing_path}")
            self._esaf_remote_lbl.setText("(remote path stored in experiment.json)")
            return

        run = self._sanitize(self._esaf_run_name.text().strip())
        rec = self._selected_esaf

        pi_slug     = re.sub(r"[^\w]", "_", (rec.get("pi_group") or rec.get("pi_name") or "").strip().lower()).strip("_") or "no_pi"
        start = (rec.get("start_date", "") or "").split("T")[0].split(" ")[0]
        esaf_folder = f"ESAF-{rec['esaf_id']}" + (f"_{start}" if start else "")

        parts_local  = [self._local_data_root, pi_slug, esaf_folder]
        parts_remote = ([self._remote_data_root, pi_slug, esaf_folder]
                        if self._remote_data_root else [])
        if run:
            parts_local.append(run)
            if parts_remote:
                parts_remote.append(run)

        self._esaf_local_lbl.setText("/".join(parts_local) + ("/" if not run else ""))
        if parts_remote:
            self._esaf_remote_lbl.setText("/".join(parts_remote) + ("/" if not run else ""))
        else:
            self._esaf_remote_lbl.setText("(remote_data_root not set in profile)")

    # ── Tab 2: Manual ─────────────────────────────────────────────────────────

    def _build_manual_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        name_form = QFormLayout()
        name_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        name_form.setHorizontalSpacing(12)
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("e.g. SAXS_run_2026")
        self._name_edit.textChanged.connect(self._on_name_changed)
        name_form.addRow("Experiment name:", self._name_edit)
        lay.addLayout(name_form)

        local_grp = QGroupBox("Local Path  (this computer)")
        local_lay = QVBoxLayout(local_grp)
        local_form = QFormLayout()
        local_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        local_form.setHorizontalSpacing(12)
        local_row = QHBoxLayout()
        self._local_edit = QLineEdit(self._local_data_root)
        self._local_edit.textChanged.connect(lambda _t: self._update_local_label())
        btn_local = QPushButton("Browse…")
        btn_local.setMaximumWidth(70)
        btn_local.clicked.connect(self._browse_local)
        local_row.addWidget(self._local_edit)
        local_row.addWidget(btn_local)
        local_form.addRow("Parent folder:", local_row)
        self._local_result_lbl = QLabel("")
        self._local_result_lbl.setObjectName("dim_text")
        self._local_result_lbl.setStyleSheet("font-size: 10px;")
        local_form.addRow("Will create:", self._local_result_lbl)
        local_lay.addLayout(local_form)
        lay.addWidget(local_grp)

        remote_grp = QGroupBox("Remote Path  (RE machine — for detector files)")
        remote_lay = QVBoxLayout(remote_grp)
        remote_note = QLabel(
            "The <b>same folder</b> as 'Will create' above, as the Linux RE machine sees it "
            "(shared/NFS). Detector files and the run .jsonl files are written here, so the "
            "last parts must match the local folder (…/&lt;date&gt;/&lt;name&gt;).\n"
            "Injected as  <b>remote_exp_dir</b>  in every plan's metadata. "
            "Pre-filled by replacing the local data root with the remote data root of the "
            "connection profile; edit it only if the mapping differs."
        )
        remote_note.setTextFormat(Qt.TextFormat.RichText)
        remote_note.setWordWrap(True)
        remote_note.setObjectName("dim_text")
        remote_lay.addWidget(remote_note)
        remote_form = QFormLayout()
        remote_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        remote_form.setHorizontalSpacing(12)
        remote_row = QHBoxLayout()
        self._remote_edit = QLineEdit()
        self._remote_edit.setPlaceholderText(
            "/home/chem_epics/data/experiment_name  (optional)"
        )
        self._remote_edit.textEdited.connect(
            lambda _t: setattr(self, "_remote_user_edited", True))
        self._btn_browse_remote = QPushButton("Browse…")
        self._btn_browse_remote.setMaximumWidth(70)
        self._btn_browse_remote.clicked.connect(self._browse_remote)
        remote_row.addWidget(self._remote_edit)
        remote_row.addWidget(self._btn_browse_remote)
        remote_form.addRow("Remote path:", remote_row)
        remote_lay.addLayout(remote_form)
        lay.addWidget(remote_grp)
        lay.addStretch()

        self._tabs.addTab(w, "Manual")
        self._update_local_label()

    def _on_tab_changed(self, _):
        pass

    # ── Shared helpers ─────────────────────────────────────────────────────────

    @staticmethod
    def _sanitize(name: str) -> str:
        return re.sub(r"[^\w\-]", "_", name.strip())

    def _on_name_changed(self, text: str):
        self._update_local_label()

    def _update_local_label(self):
        name   = self._name_edit.text().strip()
        parent = self._local_edit.text().strip().rstrip("/")
        if name and parent:
            local = f"{parent}/{self._sanitize(name)}"
            self._local_result_lbl.setText(local)
            self._sync_remote_from_local(local)
        else:
            self._local_result_lbl.setText("")

    def _sync_remote_from_local(self, local: str):
        """Mirror the local folder on the RE machine: local data root -> remote data root.
        Not applied once the user typed/browsed a remote path themselves."""
        if getattr(self, "_remote_user_edited", False) or not self._remote_data_root:
            return
        root = self._local_data_root
        if local == root or local.startswith(root + "/"):
            self._remote_edit.setText(self._remote_data_root + local[len(root):])

    def _browse_local(self):
        path = QFileDialog.getExistingDirectory(
            self, "Choose parent folder for experiment",
            self._local_edit.text() or self._local_data_root,
        )
        if path:
            self._local_edit.setText(path)
            self._update_local_label()

    def _browse_remote(self):
        from .connection_settings import RemotePathBrowser, is_local_host
        settings = self._settings
        current  = self._remote_edit.text().strip() or self._remote_data_root or "~"
        if is_local_host(settings) or not settings.get("host", ""):
            path = QFileDialog.getExistingDirectory(
                self, "Select Remote Data Directory",
                current if current != "~" else str(Path.home()),
            )
            if path:
                self._remote_edit.setText(path)
                self._remote_user_edited = True
            return
        dlg = RemotePathBrowser(settings, initial_path=current, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.selected_path:
            self._remote_edit.setText(dlg.selected_path)
            self._remote_user_edited = True

    # ── Accept ─────────────────────────────────────────────────────────────────

    def _on_accept(self):
        if self._tabs.currentIndex() == 0:
            self._accept_esaf()
        else:
            self._accept_manual()

    def _accept_esaf(self):
        rec = self._selected_esaf
        if rec is None:
            QMessageBox.warning(self, "Required", "Search for and select an ESAF first.")
            return

        # ── Open existing run ──────────────────────────────────────────────────
        selected_item = self._runs_list.currentItem()
        if selected_item:
            self.open_existing_path = selected_item.data(Qt.ItemDataRole.UserRole)
            self.accept()
            return

        # ── Create new run ─────────────────────────────────────────────────────
        run_raw = self._esaf_run_name.text().strip()
        if not run_raw:
            QMessageBox.warning(self, "Required",
                                "Select an existing experiment from the list or enter a new experiment name.")
            return
        run = self._sanitize(run_raw)

        pi_slug     = re.sub(r"[^\w]", "_", (rec.get("pi_group") or rec.get("pi_name") or "").strip().lower()).strip("_") or "no_pi"
        start = (rec.get("start_date", "") or "").split("T")[0].split(" ")[0]
        esaf_folder = f"ESAF-{rec['esaf_id']}" + (f"_{start}" if start else "")

        local_parent = "/".join([self._local_data_root, pi_slug, esaf_folder])
        remote_parts = ([self._remote_data_root, pi_slug, esaf_folder, run]
                        if self._remote_data_root else [])

        self.experiment_name    = run
        self.local_parent_dir   = local_parent
        self.remote_exp_dir     = "/".join(remote_parts) if remote_parts else ""
        self.open_existing_path = ""
        # Store the complete API record (minus bulky internal fields) plus derived keys
        self.esaf_info = _clean_esaf_record(rec)
        self.esaf_info.setdefault("proposal_id",
                                  rec.get("gup_id", "") or rec.get("local_id", ""))
        self.esaf_info.setdefault("esaf_start_date", rec.get("start_date", ""))
        self.esaf_info.setdefault("esaf_end_date",   rec.get("end_date",   ""))
        self.accept()

    def _accept_manual(self):
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Required", "Experiment name is required.")
            return
        parent = self._local_edit.text().strip()
        if not parent:
            QMessageBox.warning(self, "Required", "Local parent folder is required.")
            return
        self.experiment_name  = name
        self.local_parent_dir = parent.rstrip("/") or parent
        self.remote_exp_dir   = self._remote_edit.text().strip()
        self.esaf_info        = {}
        self.accept()


# ── Main experiments tab ───────────────────────────────────────────────────────

class ExperimentsTab(QWidget):
    """Three-panel layout:
      Left  — experiment info, sample fields, plan log
      Middle — compact queue + console
      Right  — Live plot tab (detachable)
    """

    experiment_changed  = Signal(str)        # emits runs_dir path
    scan_completed      = Signal()           # emits when a new scan is logged
    start_requested    = Signal()
    pause_requested    = Signal()
    resume_requested   = Signal()
    abort_requested      = Signal()
    skip_requested       = Signal()   # re_stop + auto-restart queue
    queue_stop_requested = Signal()   # queue_stop: finish current plan then stop
    auto_start_toggled   = Signal(bool)

    def __init__(self, worker=None, parent=None):
        super().__init__(parent)
        self.worker            = worker
        self._plans: dict      = {}
        self._devices: dict    = {}
        self._active_exp_path  = ""
        self._remote_exp_dir: str = ""   # Linux path on RE machine for detector files
        self._esaf_info: dict  = {}      # esaf_id, pi_group, proposal_id, esaf_start_date
        self._logged_uids: set = set()
        self._logged_scan_nums: set = set()   # scan_nums already in plans_log.jsonl
        self._shown_error_uids: set = set()
        self._error_dialog_after: float = 0.0
        self._exp_created_at: float = 0.0
        self._exp_end_time: float   = 0.0
        self._next_scan_num: int      = 1
        self._needs_renumber: bool    = False  # set True on experiment load; triggers _renumber_queue
        self._queue_has_items: bool   = False
        self._detached_win     = None
        self._plot_placeholder = None
        self._sample_name: str = ""
        self._sample_description: str = ""
        self._settings: dict   = {}         # connection settings for MongoDB export
        self._active_profile: str = ""      # current profile name — gates history logging
        self._suppressed_uids: set = set()  # manually deleted UIDs — never re-logged
        self._hdf5_exporter    = None
        self._scan_log_exp     = ""    # exp path that triggered the in-flight SFTP fetch
        self.history_widget    = _HistoryWidgetStub()
        self._console_log      = None   # open file handle for <exp_dir>/console.log
        self._doi_value: str   = ""     # empty until DOI is fetched and confirmed
        self._running_scan_num: int    = 0   # scan_num of currently executing plan
        self._active_run_sn = None   # (run_uid, scan_num) of the started, not yet stopped run
        self._doi_poller       = None   # _ESAFDoiPoller instance
        self._doi_timer        = QTimer()
        self._doi_timer.setInterval(3_600_000)   # re-poll every hour
        self._doi_timer.timeout.connect(self._poll_doi_once)
        self._fs_watcher       = QFileSystemWatcher()
        self._fs_watcher.directoryChanged.connect(self._on_exp_dir_changed)
        self._fs_watcher.fileChanged.connect(self._on_scan_log_file_changed)
        self._exp_health_timer = QTimer()
        self._exp_health_timer.setInterval(10_000)
        self._exp_health_timer.timeout.connect(self._check_exp_dir_health)
        # Stall watchdog: tells the user when a started plan produces no data point for a while.
        self._stall_active   = False
        self._stall_ref      = 0.0      # monotonic time of the last sign of progress
        self._stall_next_s   = 30.0     # next elapsed-time threshold that triggers a message
        self._stall_timer = QTimer()
        self._stall_timer.setInterval(5_000)
        self._stall_timer.timeout.connect(self._check_stall)
        self._re_state: str    = ""
        self._manager_state: str = "idle"
        self._prev_re_state: str = ""
        self._pv_map: dict             = {}
        self._velocity_cache: dict     = {}
        self._acquire_time_cache: dict = {}
        self._running_item_uid         = ""
        self._running_item_total_points: int = 0  # num_points from start doc
        self._pending_total_points: int = 0       # buffered num_points if start doc arrives before poll
        self._running_item_start_time: float = 0.0  # wall time when current plan started
        self._foreign_run_warned_uid   = ""   # uid of last foreign-client run we logged
        self._foreign_plan_msg_shown   = False  # one-shot: foreign plan skipped in update_history
        self._completed_points          = 0    # event docs received so far
        # Generation counter: incremented on each running-item uid change.
        # on_scan_point_completed events are only counted when their generation
        # matches — prevents stale ZMQ events from a finished scan incrementing
        # _completed_points for the next (non-scan) plan.
        self._event_gen: int     = 0   # incremented each uid change
        self._scan_gen: int      = -1  # generation when last start doc arrived
        self._pending_start_seen: bool = False  # a start doc arrived (num_points may be 0 = unknown)
        self._plan_first_event_time     = 0.0  # wall time of first event (for init/final move estimate)
        self._plan_last_event_wall_time = 0.0  # wall time of last event (for total_s recording)
        self._plan_event_intervals: deque = deque(maxlen=8)  # inter-event seconds
        self._plan_last_event_time      = 0.0
        self._queue_done_events        = 0    # events from plans already finished
        self._queue_done_plans         = 0    # plans completed this session
        self._queue_total_events       = 0    # sum of num_points from all started plans (ZMQ start docs)
        self._queue_started_plans      = 0    # how many plans have started (ZMQ start docs)
        self._queue_in_progress        = False  # True while a queue session is active (including between-plan gaps)
        self._manager_state_prev: str  = "idle"  # previous manager_state for transition detection
        self._skip_requested: bool     = False   # True while waiting to auto-restart after Skip
        self._queue_plans_at_start     = 0    # items in queue when Start was pressed (set by main.py)
        # Server-side loop state
        self._server_loop_active: bool = False   # True when queue_mode.loop=True
        self._server_loop_cycle_size: int = 0    # plans per cycle (queue size at loop enable)
        self._server_loop_n_cycles: int   = 0    # requested cycles (0=∞)
        self._server_loop_history_start: int = 0 # items_in_history when loop was enabled
        self._loop_started_uids: set = set()     # run uids whose ZMQ start doc arrived in this loop
        self._loop_stopped_uids: set = set()     # run uids whose ZMQ stop doc arrived in this loop
        self._loop_patched_uids: set = set()     # item_uids already patched with new scan_num
        self._loop_mode_lost_warned: bool = False  # guard for one-time warning per loss event
        self._history_count_at_loop_start: int = 0  # items_in_history when queue started
        self._current_history_count: int        = 0  # latest items_in_history from status
        self._last_history_len: int             = 0  # for incremental update_history
        self._start_doc_cache:  dict            = {}  # run_uid → start-doc metadata
        self._stop_doc_wait:    dict            = {}  # run_uid → monotonic time first deferred
        self._plan_duration_cache: dict = {}  # plan_name → avg duration (s) from log (fallback)
        self._timing_db = PlanTimingDB(PLAN_TIMING_DB)
        self._prev_queue_was_empty     = True
        self._current_running_item: dict = {}
        self._current_queue_items: list  = []
        self._watcher_debounce = QTimer()
        self._watcher_debounce.setSingleShot(True)
        self._watcher_debounce.setInterval(500)
        self._watcher_debounce.timeout.connect(self._check_exp_dir_health)
        self._all_re_history: list = []
        self._last_re_history_fp   = None
        self._detail_visible: bool = False
        self._build()
        if worker:
            worker.scan_log_ready.connect(self._on_scan_log_fetched)
            worker.scan_log_error.connect(self._on_scan_log_error)

    # ── Layout ─────────────────────────────────────────────────────────────────

    def _build(self):
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_left())
        splitter.addWidget(self._build_middle())
        splitter.addWidget(self._build_right())
        splitter.setSizes([240, 260, 720])
        lay.addWidget(splitter)

    # ── Left panel: experiment info + sample + plan log ────────────────────────

    def _build_left(self) -> QWidget:
        w = QWidget()
        vlay = QVBoxLayout(w)
        vlay.setContentsMargins(8, 8, 4, 8)
        vlay.setSpacing(6)

        # ── ESAF server status ─────────────────────────────────────────────────
        esaf_row = QHBoxLayout()
        esaf_row.setSpacing(4)
        self._esaf_dot = QLabel("●")
        self._esaf_dot.setStyleSheet("font-size: 12px; color: #888888;")
        self._esaf_status = QLabel("ESAF server not configured")
        self._esaf_status.setStyleSheet("font-size: 10px; color: #888888;")
        self._esaf_status.setWordWrap(True)
        self._btn_check_esaf = QPushButton("Check")
        self._btn_check_esaf.clicked.connect(self._check_esaf_server)
        self._btn_open_esaf = QPushButton("Open ↗")
        self._btn_open_esaf.setToolTip("Open ESAF server in browser")
        self._btn_open_esaf.setEnabled(False)
        self._btn_open_esaf.clicked.connect(self._open_esaf_browser)
        esaf_row.addWidget(self._esaf_dot)
        esaf_row.addWidget(self._esaf_status, 1)
        esaf_row.addWidget(self._btn_check_esaf)
        esaf_row.addWidget(self._btn_open_esaf)
        vlay.addLayout(esaf_row)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet("color: #444;")
        vlay.addWidget(sep)

        lbl_active = QLabel("ACTIVE EXPERIMENT")
        lbl_active.setObjectName("section_title")
        vlay.addWidget(lbl_active)

        self.exp_name_label = QLabel("—")
        self.exp_name_label.setStyleSheet("font-size: 13px; font-weight: bold;")
        vlay.addWidget(self.exp_name_label)

        self.exp_path_label = QLabel("")
        self.exp_path_label.setObjectName("dim_text")
        self.exp_path_label.setStyleSheet("font-size: 10px;")
        self.exp_path_label.setWordWrap(True)
        vlay.addWidget(self.exp_path_label)

        self.exp_remote_label = QLabel("")
        self.exp_remote_label.setObjectName("dim_text")
        self.exp_remote_label.setStyleSheet("font-size: 10px;")
        self.exp_remote_label.setWordWrap(True)
        vlay.addWidget(self.exp_remote_label)

        self.exp_date_label = QLabel("")
        self.exp_date_label.setObjectName("dim_text")
        self.exp_date_label.setStyleSheet("font-size: 10px;")
        vlay.addWidget(self.exp_date_label)

        # DOI chip — visible only for ESAF-route experiments
        self._doi_chip = QLabel("")
        self._doi_chip.setStyleSheet("font-size: 10px;")
        self._doi_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self._doi_chip.setVisible(False)
        self._doi_chip.mousePressEvent = self._on_doi_chip_click
        vlay.addWidget(self._doi_chip)

        self._exp_deleted_warning = QLabel("⚠  Experiment folder was deleted — please open or create a new experiment.")
        self._exp_deleted_warning.setStyleSheet("font-size: 10px; color: #cc4400;")
        self._exp_deleted_warning.setWordWrap(True)
        self._exp_deleted_warning.setVisible(False)
        vlay.addWidget(self._exp_deleted_warning)

        btn_row = QHBoxLayout()
        btn_new  = QPushButton("New Experiment")
        btn_new.setObjectName("btn_primary")
        btn_new.clicked.connect(self.new_experiment)
        btn_open = QPushButton("Open…")
        btn_open.clicked.connect(self.open_experiment)
        btn_row.addWidget(btn_new)
        btn_row.addWidget(btn_open)
        vlay.addLayout(btn_row)

        # ── Sample fields ──────────────────────────────────────────────────────
        sample_grp = QGroupBox("Sample")
        sample_lay = QFormLayout(sample_grp)
        sample_lay.setSpacing(4)

        self.sample_name_edit = QLineEdit()
        self.sample_name_edit.setPlaceholderText("e.g. Si_wafer_01")
        self.sample_name_edit.editingFinished.connect(self._on_sample_name_commit)
        sample_lay.addRow("Name:", self.sample_name_edit)

        self.sample_desc_edit = QLineEdit()
        self.sample_desc_edit.setPlaceholderText("optional description")
        self.sample_desc_edit.editingFinished.connect(self._on_sample_desc_commit)
        sample_lay.addRow("Desc:", self.sample_desc_edit)

        vlay.addWidget(sample_grp)

        log_header = QHBoxLayout()
        lbl_log = QLabel("HISTORY")
        lbl_log.setObjectName("section_title")
        log_header.addWidget(lbl_log)
        log_header.addStretch()
        self._btn_report = QPushButton("📄 Report")
        self._btn_report.setToolTip("Generate an HTML experiment report and open in browser")
        self._btn_report.setEnabled(False)
        self._btn_report.clicked.connect(self._generate_report)
        log_header.addWidget(self._btn_report)
        vlay.addLayout(log_header)

        self._running_banner = QLabel("")
        self._running_banner.setWordWrap(False)
        self._running_banner.setMinimumWidth(0)
        self._running_banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._running_banner.setStyleSheet(
            "background: #1a3a1a; color: #6ddc6d; font-size: 11px;"
            "padding: 3px 6px; border-radius: 3px;"
        )
        self._running_banner.setVisible(False)
        vlay.addWidget(self._running_banner)

        # ── History sub-tabs ───────────────────────────────────────────────────
        hist_tabs = QTabWidget()
        hist_tabs.setDocumentMode(True)

        # -- Tab 0: Plans Log --------------------------------------------------
        plans_log_w = QWidget()
        plans_log_lay = QVBoxLayout(plans_log_w)
        plans_log_lay.setContentsMargins(0, 4, 0, 0)
        plans_log_lay.setSpacing(4)

        self._plan_log_search = QLineEdit()
        self._plan_log_search.setPlaceholderText("🔍  Search plan log…")
        self._plan_log_search.setClearButtonEnabled(True)
        self._plan_log_search.textChanged.connect(self._filter_plan_log)
        plans_log_lay.addWidget(self._plan_log_search)

        self.plan_log_list = QListWidget()
        self.plan_log_list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self.plan_log_list.itemSelectionChanged.connect(self._on_plan_log_selection_changed)
        self.plan_log_list.itemDoubleClicked.connect(self._on_plan_log_double_clicked)
        self.plan_log_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.plan_log_list.customContextMenuRequested.connect(self._plan_log_context_menu)
        self.plan_log_list.currentItemChanged.connect(self._on_plan_log_selection_for_detail)
        plans_log_lay.addWidget(self.plan_log_list, 1)

        self._btn_requeue = QPushButton("↑  Add Selected to Queue")
        self._btn_requeue.setEnabled(False)
        self._btn_requeue.setToolTip(
            "Add all selected plan log entries to the queue using their saved settings.\n"
            "Double-click a single entry to edit it before queuing."
        )
        self._btn_requeue.clicked.connect(self._requeue_selected)
        plans_log_lay.addWidget(self._btn_requeue)

        self._btn_export_h5 = QPushButton("Export HDF5…")
        self._btn_export_h5.setObjectName("btn_primary")
        self._btn_export_h5.setToolTip("Save all scan data to a single HDF5 file")
        self._btn_export_h5.clicked.connect(self._export_hdf5)
        if not H5PY_AVAILABLE:
            self._btn_export_h5.setEnabled(False)
            self._btn_export_h5.setToolTip("pip install h5py to enable HDF5 export")
        plans_log_lay.addWidget(self._btn_export_h5)

        hist_tabs.addTab(plans_log_w, "Plans Log")

        # -- Tab 1: RE History -------------------------------------------------
        re_hist_w = QWidget()
        re_hist_lay = QVBoxLayout(re_hist_w)
        re_hist_lay.setContentsMargins(0, 4, 0, 0)
        re_hist_lay.setSpacing(4)

        re_hist_hdr = QHBoxLayout()
        self._hist_range = QLineEdit("0-100")
        self._hist_range.setFixedWidth(72)
        self._hist_range.setToolTip(
            "Range of history entries to show (newest-first).\n"
            "0-100 = most recent 100 items.\n"
            "100-200 = next 100 older items.\n"
            "Press Enter to apply."
        )
        self._hist_range.returnPressed.connect(self._apply_re_history_range)
        self._hist_range.editingFinished.connect(self._apply_re_history_range)
        self._hist_count_lbl = QLabel("of 0")
        self._hist_count_lbl.setObjectName("dim_text")
        self._hist_count_lbl.setToolTip("Total history entries available in the RE Manager")
        btn_clr_hist = QPushButton("Clear")
        btn_clr_hist.clicked.connect(self._clear_re_history)
        re_hist_hdr.addWidget(self._hist_range)
        re_hist_hdr.addWidget(self._hist_count_lbl)
        re_hist_hdr.addStretch()
        re_hist_hdr.addWidget(btn_clr_hist)
        re_hist_lay.addLayout(re_hist_hdr)

        self._re_history_search = QLineEdit()
        self._re_history_search.setPlaceholderText("🔍  Search RE history…")
        self._re_history_search.setClearButtonEnabled(True)
        self._re_history_search.textChanged.connect(self._filter_re_history)
        re_hist_lay.addWidget(self._re_history_search)

        self.re_history_list = QListWidget()
        self.re_history_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.re_history_list.customContextMenuRequested.connect(self._re_history_context_menu)
        self.re_history_list.itemDoubleClicked.connect(self._requeue_from_re_history_dialog)
        self.re_history_list.currentItemChanged.connect(self._on_re_history_selection)
        re_hist_lay.addWidget(self.re_history_list, 1)

        hist_tabs.addTab(re_hist_w, "RE History")
        vlay.addWidget(hist_tabs, 1)

        # ── Collapsible detail panel ───────────────────────────────────────────
        self._btn_toggle_detail = QPushButton("▶  Details")
        self._btn_toggle_detail.setCheckable(False)
        self._btn_toggle_detail.setStyleSheet("text-align: left; font-size: 11px;")
        self._btn_toggle_detail.clicked.connect(self._toggle_detail_panel)
        vlay.addWidget(self._btn_toggle_detail)

        self._detail_text = QPlainTextEdit()
        self._detail_text.setReadOnly(True)
        self._detail_text.setFont(QFont("Courier New", 10))
        self._detail_text.setPlaceholderText("Select a queue item or history entry to see details…")
        self._detail_text.setFixedHeight(120)
        self._detail_text.setVisible(False)
        vlay.addWidget(self._detail_text)

        return w

    # ── Middle panel: queue + buttons + console ────────────────────────────────

    def _build_middle(self) -> QWidget:
        w = QWidget()
        vlay = QVBoxLayout(w)
        vlay.setContentsMargins(4, 8, 4, 8)
        vlay.setSpacing(4)

        # ── Queue management buttons (Add / Remove / Save / Load / Clear) ─────────
        q_btns = QHBoxLayout()
        q_btns.setSpacing(4)
        self.btn_add = QPushButton("＋ Add")
        self.btn_add.setObjectName("btn_primary")
        self.btn_add.setEnabled(False)
        self.btn_add.setToolTip("Waiting for RE Manager to load plans…")
        self.btn_add.clicked.connect(self._add_plan)
        btn_add = self.btn_add
        btn_rem = QPushButton("Remove")
        btn_rem.clicked.connect(self._remove_plan)
        btn_up = QPushButton("▲")
        btn_up.setFixedWidth(32)
        btn_up.setToolTip("Move the selected plans up one step (Alt+Up)")
        btn_up.clicked.connect(lambda: self._step_selected(-1))
        btn_down = QPushButton("▼")
        btn_down.setFixedWidth(32)
        btn_down.setToolTip("Move the selected plans down one step (Alt+Down)")
        btn_down.clicked.connect(lambda: self._step_selected(+1))
        for _b in (btn_up, btn_down):       # the global style gives buttons min-width 70px
            _b.setStyleSheet("min-width: 0px; padding: 6px 8px;")
        self.btn_q_up, self.btn_q_down = btn_up, btn_down
        btn_save = QPushButton("💾 Save…")
        btn_save.setToolTip("Save the current queue to a .queue file")
        btn_save.clicked.connect(self._save_queue)
        btn_load = QPushButton("📂 Load…")
        btn_load.setToolTip("Load a .queue file and append its plans to the current queue")
        btn_load.clicked.connect(self._load_queue)
        btn_clr = QPushButton("Clear")
        btn_clr.setObjectName("btn_danger")
        btn_clr.clicked.connect(self._clear_queue)
        q_btns.addWidget(btn_add)
        q_btns.addWidget(btn_rem)
        q_btns.addWidget(btn_up)
        q_btns.addWidget(btn_down)
        q_btns.addWidget(btn_save)
        q_btns.addWidget(btn_load)
        q_btns.addStretch()
        q_btns.addWidget(btn_clr)
        vlay.addLayout(q_btns)

        # ── Queue list ────────────────────────────────────────────────────────────
        q_hdr = QHBoxLayout()
        lbl_q = QLabel("QUEUE")
        lbl_q.setObjectName("section_title")
        q_hdr.addWidget(lbl_q)
        q_hdr.addStretch()
        self.queue_count_label = QLabel("0 items")
        self.queue_count_label.setObjectName("dim_text")
        q_hdr.addWidget(self.queue_count_label)
        vlay.addLayout(q_hdr)

        self.queue_compact = QListWidget()
        self.queue_compact.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self.queue_compact.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.queue_compact.setToolTip("Double-click to edit plan; Ctrl/Shift-click to select multiple; drag to reorder")
        self.queue_compact.itemDoubleClicked.connect(self._on_queue_item_clicked)
        self.queue_compact.model().rowsMoved.connect(self._on_compact_queue_reorder)
        self.queue_compact.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_compact.customContextMenuRequested.connect(self._queue_compact_context_menu)
        self.queue_compact.currentItemChanged.connect(self._on_queue_compact_selection)
        for _key, _d in (("Alt+Up", -1), ("Alt+Down", +1)):
            _sc = QShortcut(QKeySequence(_key), self.queue_compact)
            _sc.setContext(Qt.ShortcutContext.WidgetShortcut)
            _sc.activated.connect(lambda d=_d: self._step_selected(d))
        vlay.addWidget(self.queue_compact, 1)

        # ── Queue execution buttons ────────────────────────────────────────────────
        exec_row = QHBoxLayout()
        exec_row.setSpacing(4)
        self.btn_q_start      = QPushButton("▶ Start")
        self.btn_q_start.setObjectName("btn_primary")
        self.btn_q_pause      = QPushButton("⏸ Pause")
        self.btn_q_resume     = QPushButton("▶▶ Resume")
        self.btn_q_resume.setObjectName("btn_success")
        self.btn_q_skip       = QPushButton("⏭ Skip")
        self.btn_q_skip.setToolTip(
            "Stop current plan cleanly and continue to the next one.\n"
            "In loop mode the skipped plan is re-queued to the back."
        )
        self.btn_q_stop_queue = QPushButton("⏹ Stop Queue")
        self.btn_q_stop_queue.setToolTip(
            "Let the current plan finish, then stop the queue."
        )
        self.btn_q_abort      = QPushButton("✕ Abort")
        self.btn_q_abort.setObjectName("btn_danger")
        self.btn_q_abort.setToolTip(
            "Kill the current plan immediately and stop the queue.\n"
            "The aborted plan is pushed back to the front of the queue."
        )
        for btn in (self.btn_q_start, self.btn_q_pause, self.btn_q_resume,
                    self.btn_q_skip, self.btn_q_stop_queue, self.btn_q_abort):
            btn.setEnabled(False)
            exec_row.addWidget(btn)
        exec_row.addStretch()
        vlay.addLayout(exec_row)

        # Wire execution buttons
        self.btn_q_start.clicked.connect(self.start_requested)
        self.btn_q_pause.clicked.connect(self.pause_requested)
        self.btn_q_resume.clicked.connect(self.resume_requested)
        self.btn_q_skip.clicked.connect(self._on_skip_clicked)
        self.btn_q_stop_queue.clicked.connect(self.queue_stop_requested)
        self.btn_q_abort.clicked.connect(self.abort_requested)

        # Baseline row: whether plans queued from now on record the positioner baseline
        bl_row = QHBoxLayout()
        self.chk_baseline = QCheckBox("Record baseline (all positioner positions at scan start/end)")
        self.chk_baseline.setToolTip(
            "Plans queued while this is checked save a 'baseline' stream with the position of every\n"
            "positioner at the start and end of the scan (see MongoDB Browser → Baseline…).\n"
            "The choice is stored with each queued plan, so changing it does not affect plans\n"
            "already in the queue.  Needs the updated RE startup script (restart the RE Manager).")
        self.chk_baseline.setChecked(bool(_load_ui_prefs().get("record_baseline", True)))
        self.chk_baseline.toggled.connect(self._on_baseline_toggled)
        bl_row.addWidget(self.chk_baseline)
        bl_row.addStretch()
        vlay.addLayout(bl_row)

        # Auto-start + Loop row
        opt_row = QHBoxLayout()
        opt_row.setSpacing(8)

        self.chk_auto_start = QCheckBox("Auto-start")
        self.chk_auto_start.setToolTip(
            "Automatically start the queue when the first plan is added\n"
            "and the RE is idle.")
        opt_row.addWidget(self.chk_auto_start)

        vsep1 = QFrame()
        vsep1.setFrameShape(QFrame.Shape.VLine)
        vsep1.setFrameShadow(QFrame.Shadow.Sunken)
        vsep1.setFixedWidth(1)
        opt_row.addWidget(vsep1)

        self.chk_loop = QCheckBox("Loop")
        self.chk_loop.setToolTip(
            "Enable server-side loop: RE Manager re-queues each plan after it completes.\n"
            "Set cycles to 0 for infinite looping."
        )
        opt_row.addWidget(self.chk_loop)

        self.spin_loop = QSpinBox()
        self.spin_loop.setRange(0, 9999)
        self.spin_loop.setValue(0)
        self.spin_loop.setSpecialValueText("∞")
        self.spin_loop.setToolTip("Number of cycles (0 = run forever).")
        self.spin_loop.setFixedWidth(64)
        self.spin_loop.setEnabled(False)
        opt_row.addWidget(self.spin_loop)

        lbl_times = QLabel("cycles")
        lbl_times.setStyleSheet("font-size: 11px;")
        opt_row.addWidget(lbl_times)

        self._loop_iter_lbl = QLabel("")
        self._loop_iter_lbl.setStyleSheet("font-size: 11px; color: #e8a44a; font-style: italic;")
        opt_row.addWidget(self._loop_iter_lbl)

        self._loop_drag_lbl = QLabel("⚠ Reordering disabled while loop is active")
        self._loop_drag_lbl.setStyleSheet("font-size: 10px; color: #e8a44a;")
        self._loop_drag_lbl.setVisible(False)
        opt_row.addWidget(self._loop_drag_lbl)

        opt_row.addStretch()
        vlay.addLayout(opt_row)

        vsep2 = QFrame()
        vsep2.setFrameShape(QFrame.Shape.VLine)
        vsep2.setFrameShadow(QFrame.Shadow.Sunken)
        vsep2.setFixedWidth(1)
        opt_row.addWidget(vsep2)

        self.chk_ignore_failures = QCheckBox("Ignore failures")
        self.chk_ignore_failures.setToolTip(
            "When checked, a plan that raises an exception is treated as\n"
            "completed and the queue continues to the next plan.\n"
            "In loop mode the failed plan is re-queued to the back."
        )
        opt_row.addWidget(self.chk_ignore_failures)

        # Wire auto-start + loop + ignore_failures
        self.chk_auto_start.toggled.connect(self.auto_start_toggled)
        self.chk_loop.toggled.connect(self._on_loop_checkbox)
        self.spin_loop.valueChanged.connect(self._on_spin_loop_changed)
        self.chk_ignore_failures.toggled.connect(self._on_ignore_failures_changed)

        self._plan_bar = QProgressBar()
        self._plan_bar.setTextVisible(True)
        self._plan_bar.setVisible(False)
        self._plan_bar.setFixedHeight(16)
        vlay.addWidget(self._plan_bar)

        self._queue_bar = QProgressBar()
        self._queue_bar.setTextVisible(True)
        self._queue_bar.setVisible(False)
        self._queue_bar.setFixedHeight(16)
        vlay.addWidget(self._queue_bar)

        # Large "time left" read-out for plan and queue.  Not in this tab's layout: main.py
        # places it in the top-right corner of the tab bar, so it is readable from across the
        # room and from every tab.  The bars above keep their own text.
        self.eta_panel = QWidget()
        _eta_lay = QHBoxLayout(self.eta_panel)
        _eta_lay.setContentsMargins(8, 0, 12, 0)
        _eta_lay.setSpacing(22)
        self._eta_plan_lbl = QLabel("")
        self._eta_queue_lbl = QLabel("")
        for _lbl in (self._eta_plan_lbl, self._eta_queue_lbl):
            _lbl.setTextFormat(Qt.TextFormat.RichText)
            _eta_lay.addWidget(_lbl)
        self._eta_plan_lbl.setToolTip("Time left for the running plan")
        self._eta_queue_lbl.setToolTip("Time left for the whole queue")
        self.eta_panel.setVisible(False)

        lbl_con = QLabel("CONSOLE")
        lbl_con.setObjectName("section_title")
        vlay.addWidget(lbl_con)

        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setFont(QFont("Courier New", 10))
        self.console.setPlaceholderText("RE manager output…")
        self.console.setMaximumHeight(160)
        vlay.addWidget(self.console)

        return w

    # ── Right panel: detachable plot tabs ──────────────────────────────────────

    def _build_right(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 8, 8, 8)
        lay.setSpacing(0)

        self._plot_container = QWidget()
        self._plot_container_lay = QVBoxLayout(self._plot_container)
        self._plot_container_lay.setContentsMargins(0, 0, 0, 0)
        self._plot_container_lay.setSpacing(0)

        self.plot_tabs   = QTabWidget()
        self.live_viewer = LiveViewer(worker=self.worker)
        self.plot_tabs.addTab(self.live_viewer, "📡  Live")

        self._detach_btn = QPushButton("⊔  Detach")
        self._detach_btn.setFixedHeight(22)
        self._detach_btn.setStyleSheet("font-size: 11px; padding: 0 8px; margin: 1px;")
        self._detach_btn.setToolTip("Detach plots into a floating window")
        self._detach_btn.clicked.connect(self._toggle_detach)
        self.plot_tabs.setCornerWidget(self._detach_btn, Qt.Corner.TopRightCorner)

        self._plot_container_lay.addWidget(self.plot_tabs)
        lay.addWidget(self._plot_container, 1)
        return w

    # ── Plot detach / reattach ─────────────────────────────────────────────────

    def _toggle_detach(self):
        if self._detached_win is None:
            self._do_detach()
        else:
            self._do_reattach()

    def _do_detach(self):
        self._plot_container_lay.removeWidget(self.plot_tabs)
        self._plot_placeholder = QLabel(
            "Plots are in a floating window.\nClose it to re-attach.")
        self._plot_placeholder.setObjectName("dim_text")
        self._plot_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._plot_placeholder.setStyleSheet("font-size: 14px;")
        self._plot_container_lay.addWidget(self._plot_placeholder)

        win = QMainWindow()
        win.setWindowTitle("EasyBluesky — Plots")
        win.setMinimumSize(900, 600)
        win.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        cw  = QWidget()
        cl  = QVBoxLayout(cw)
        cl.setContentsMargins(0, 0, 0, 0)
        self.plot_tabs.setParent(cw)
        cl.addWidget(self.plot_tabs)
        win.setCentralWidget(cw)

        def _close(event):
            self._do_reattach()
            event.accept()
        win.closeEvent = _close

        self._detached_win = win
        win.show()
        self._detach_btn.setText("⊓  Re-attach")

    def close_detached_windows(self):
        """Close the detached Plots window if open (called on app quit)."""
        if self._detached_win:
            try:
                self._detached_win.close()
            except RuntimeError:
                pass
            self._detached_win = None

    def _do_reattach(self):
        if not self._detached_win:
            return
        if self._plot_placeholder:
            self._plot_container_lay.removeWidget(self._plot_placeholder)
            self._plot_placeholder.deleteLater()
            self._plot_placeholder = None
        self.plot_tabs.setParent(self._plot_container)
        self._plot_container_lay.addWidget(self.plot_tabs)
        self._detached_win.hide()
        self._detached_win = None
        self._detach_btn.setText("⊔  Detach")

    # ── Settings (for MongoDB-backed HDF5 export) ─────────────────────────────

    def update_settings(self, settings: dict):
        self._settings = settings
        self._check_esaf_server()

    def _open_esaf_browser(self):
        """Open the ESAF server URL in the system browser."""
        url = (self._settings.get("esaf_server_url") or "").strip()
        if not url:
            return
        from qtpy.QtCore import QUrl
        from qtpy.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl(url))

    def _check_esaf_server(self):
        """Spawn a background thread to ping the ESAF server health endpoint."""
        url = (self._settings.get("esaf_server_url") or "").strip()
        key = (self._settings.get("esaf_api_key") or "").strip()
        self._btn_open_esaf.setEnabled(bool(url))
        if not url:
            self._on_esaf_health_result("unconfigured", "")
            return
        self._esaf_dot.setStyleSheet("font-size: 12px; color: #888888;")
        self._esaf_status.setText("Checking…")
        self._esaf_status.setStyleSheet("font-size: 10px; color: #888888;")
        self._btn_check_esaf.setEnabled(False)
        worker = _ESAFHealthWorker(url, key, self)
        worker.result.connect(self._on_esaf_health_result)
        worker.finished.connect(lambda: self._btn_check_esaf.setEnabled(True))
        worker.start()

    def _on_esaf_health_result(self, status: str, detail: str):
        self._btn_check_esaf.setEnabled(True)
        if status == "unconfigured":
            self._esaf_dot.setStyleSheet("font-size: 12px; color: #888888;")
            self._esaf_status.setText("ESAF server not configured")
            self._esaf_status.setStyleSheet("font-size: 10px; color: #888888;")
        elif status in ("ok_mongo", "ok_sqlite"):
            self._esaf_dot.setStyleSheet("font-size: 12px; color: #33aa44;")
            self._esaf_status.setText("ESAF server connected")
            self._esaf_status.setStyleSheet("font-size: 10px; color: #33aa44;")
        else:
            self._esaf_dot.setStyleSheet("font-size: 12px; color: #cc3333;")
            host = detail.split("/")[2] if "//" in detail else detail
            self._esaf_status.setText(f"Unreachable ({host})" if host else "Unreachable")
            self._esaf_status.setStyleSheet("font-size: 10px; color: #cc3333;")

    # ── DOI tracking ──────────────────────────────────────────────────────────

    def _load_esaf_info_json(self) -> dict:
        if not self._active_exp_path:
            return {}
        p = Path(self._active_exp_path) / ESAF_INFO_FILE
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_esaf_info_json(self, data: dict):
        if not self._active_exp_path:
            return
        p = Path(self._active_exp_path) / ESAF_INFO_FILE
        try:
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _update_doi_chip(self):
        if not self._esaf_info:
            self._doi_chip.setVisible(False)
            return
        self._doi_chip.setVisible(True)
        if self._doi_value:
            self._doi_chip.setText(f"⬤ DOI: {self._doi_value}  ↗")
            self._doi_chip.setToolTip("Click to open in browser")
            self._doi_chip.setStyleSheet(
                "font-size: 10px; color: #2ca02c; font-weight: bold;"
                " padding: 1px 4px; border-radius: 3px;"
                " background: rgba(44,160,44,0.12);"
            )
        else:
            self._doi_chip.setText("◌ DOI pending")
            self._doi_chip.setToolTip("DOI not yet available — checking every hour")
            self._doi_chip.setStyleSheet(
                "font-size: 10px; color: #cc8800;"
                " padding: 1px 4px; border-radius: 3px;"
                " background: rgba(204,136,0,0.10);"
            )

    def _on_doi_chip_click(self, _event):
        if self._doi_value:
            QDesktopServices.openUrl(QUrl(f"https://doi.org/{self._doi_value}"))

    def _poll_doi_once(self):
        if not self._esaf_info:
            return
        esaf_id = str(self._esaf_info.get("esaf_id") or "").strip()
        server  = (self._settings.get("esaf_server_url") or "").strip()
        if not esaf_id or not server:
            return
        if self._doi_poller and self._doi_poller.isRunning():
            return
        self._doi_poller = _ESAFDoiPoller(esaf_id, server, self)
        self._doi_poller.doi_found.connect(self._on_doi_found)
        self._doi_poller.no_doi.connect(self._on_doi_not_found)
        self._doi_poller.start()

    def _on_doi_found(self, doi: str, record: dict):
        if doi == self._doi_value and record.get("esaf_id"):
            # Already have this DOI — still update esaf_info.json if record is richer
            self._merge_esaf_record(record)
            return
        self._doi_value = doi
        self._update_doi_chip()
        self._merge_esaf_record(record, doi=doi)
        self._doi_timer.stop()   # DOI is permanent once assigned

    def _on_doi_not_found(self, record: dict):
        # Server reached — save full record even though DOI isn't assigned yet
        if record.get("esaf_id"):
            self._merge_esaf_record(record)

    def _merge_esaf_record(self, record: dict, doi: str = None):
        """Update _esaf_info and esaf_info.json with the full API record."""
        if not record:
            return
        # Enrich _esaf_info with everything the server returned (skip bulky fields)
        merged = _clean_esaf_record(record)
        merged.setdefault("esaf_id", self._esaf_info.get("esaf_id", ""))
        # Keep derived/renamed keys for backward-compat with _build_metadata
        merged.setdefault("esaf_start_date", record.get("start_date", ""))
        merged.setdefault("esaf_end_date",   record.get("end_date",   ""))
        merged.setdefault("proposal_id",
                          record.get("gup_id", "") or record.get("local_id", ""))
        self._esaf_info = merged
        saved_doi = doi if doi is not None else (self._load_esaf_info_json().get("doi") or "")
        self._save_esaf_info_json({"esaf": merged, "doi": saved_doi})

    def _start_doi_polling(self):
        self._doi_timer.stop()
        self._poll_doi_once()        # immediate first check
        self._doi_timer.start()      # then every hour

    def _stop_doi_polling(self):
        self._doi_timer.stop()
        if self._doi_poller:
            self._doi_poller.doi_found.disconnect()
            self._doi_poller.no_doi.disconnect()
            self._doi_poller = None

    def set_profile(self, profile_name: str):
        """Switch the active profile — clears the current experiment and loads the
        one saved for the new profile, if any.  Called by main.py on profile change."""
        if profile_name == self._active_profile:
            return
        self._active_profile = profile_name
        if self._fs_watcher.directories():
            self._fs_watcher.removePaths(self._fs_watcher.directories())
        self._watcher_debounce.stop()
        self._exp_health_timer.stop()
        self._close_console_log()
        self._exp_deleted_warning.setVisible(False)
        # Clear current state so history from the old profile is not mixed in.
        self._active_exp_path  = ""
        self._remote_exp_dir   = ""
        self._esaf_info        = {}
        self._logged_uids      = set()
        self._logged_scan_nums = set()
        self._start_doc_cache  = {}
        self._suppressed_uids  = set()
        self._shown_error_uids = set()
        self._exp_created_at   = 0.0
        self._exp_end_time     = 0.0
        self._next_scan_num = 1
        self._clear_sample()
        # Reset display labels — _set_active_experiment will re-populate them
        # if a saved experiment exists for this profile.
        self.exp_name_label.setText("—")
        self.exp_path_label.setText("")
        self.exp_remote_label.setText("")
        self.exp_date_label.setText("")
        self.plan_log_list.clear()
        self._load_active_experiment()
        # Notify the rest of the app (mongo browser, RE startup md, etc.)
        if self._active_exp_path:
            runs_dir = str(Path(self._active_exp_path) / "runs")
            self.experiment_changed.emit(runs_dir)
        self._check_esaf_server()

    # ── Queue operations ───────────────────────────────────────────────────────

    def _build_metadata(self) -> dict:
        """Build md dict injected automatically into every submitted plan."""
        md: dict = {}
        if self._active_exp_path:
            md["exp_dir"] = self._active_exp_path
        if self._remote_exp_dir:
            md["remote_exp_dir"] = self._remote_exp_dir
        if self._sample_name:
            md["sample_name"] = self._sample_name
        if self._sample_description:
            md["sample_description"] = self._sample_description
        # ESAF metadata — injected when an experiment was created from an ESAF
        esaf = getattr(self, "_esaf_info", {})
        for key in ("esaf_id", "pi_name", "pi_institution", "proposal_id",
                    "esaf_start_date", "esaf_end_date"):
            if esaf.get(key):
                md[key] = esaf[key]
        for key in ("title", "beamline", "technique"):
            if esaf.get(key):
                md[f"esaf_{key}"] = esaf[key]
        if getattr(self, "_doi_value", ""):
            md["doi"] = self._doi_value
        md["client_host"] = socket.gethostname()
        md["baseline"] = self.chk_baseline.isChecked()
        return md

    def _on_baseline_toggled(self, on: bool):
        prefs = _load_ui_prefs()
        prefs["record_baseline"] = bool(on)
        _save_ui_prefs(prefs)

    def _renumber_queue(self):
        """Push corrected scan_nums to queueserver for all pending queue items.

        Queueserver is the source of truth — we only call update_item() here
        and let the next poll tick bring back the confirmed scan_nums for
        display.  Items that already have the correct number are skipped.
        """
        if not self.worker or not self._active_exp_path:
            return
        items = list(self._current_queue_items)
        if not items:
            return
        self._needs_renumber = False  # consume flag regardless of caller

        import copy as _copy
        base = _read_scan_num_json(self._active_exp_path)
        # Skip _running_scan_num as floor if it is already assigned to a
        # queued plan — avoids pushing all queued plans to +1 during the
        # brief transition where the running plan still appears in the list.
        _queue_scan_nums: set = set()
        for _it in items:
            _sn = ((_it.get("kwargs") or {}).get("md") or {}).get("scan_num")
            if _sn is not None:
                try:
                    _queue_scan_nums.add(int(_sn))
                except (ValueError, TypeError):
                    pass
        if self._running_scan_num > base and self._running_scan_num not in _queue_scan_nums:
            base = self._running_scan_num
        next_num = base + 1

        for item in items:
            name   = item.get("name", "")
            kwargs = item.get("kwargs", {}) or {}

            if _is_motion_only(name, kwargs):
                continue

            plan_info = self._plans.get(name, {})
            params    = plan_info.get("parameters", []) if plan_info else []
            if not any(p.get("name") == "md" for p in params):
                continue

            current_sn = (kwargs.get("md") or {}).get("scan_num")

            if current_sn != next_num:
                patched = _copy.deepcopy(item)
                patched.setdefault("kwargs", {}).setdefault("md", {})["scan_num"] = next_num
                self.worker.update_item(patched)
                _reserve_scan_num(self._active_exp_path, next_num, item.get("name", ""))

            next_num += 1

        # _next_scan_num must still be kept in sync for _inject_metadata.
        self._next_scan_num = next_num

    def _inject_metadata(self, result_item: dict, keep_scan_num=None):
        """Inject experiment/sample metadata into a plan item's md key.

        ``keep_scan_num``: reuse this scan number instead of reserving a new one
        (used when editing an already-queued plan in place).
        """
        auto_md = self._build_metadata()
        if not auto_md:
            return result_item
        # Only inject md if the plan accepts it (from schema) OR if the item
        # already carries md (re-queued from history — the plan accepted md
        # when it ran before, so updating it here is safe even if the RE
        # environment is currently closed and the schema isn't loaded).
        plan_name = result_item.get("name", "")
        plan_info = self._plans.get(plan_name, {})
        params = plan_info.get("parameters", []) if plan_info else []
        has_md_param    = any(p.get("name") == "md" for p in params)
        already_has_md  = bool((result_item.get("kwargs") or {}).get("md"))
        if not has_md_param and not already_has_md:
            return result_item
        existing_md = result_item.get("kwargs", {}).get("md", {}) or {}
        # Strip infrastructure fields from existing metadata — they belong to the
        # original experiment/host and must be refreshed for the current context.
        # scan_num is recalculated below; exp_dir and client_host come from auto_md.
        for _k in ("scan_num", "exp_dir", "remote_exp_dir", "client_host", "baseline"):
            existing_md.pop(_k, None)
        merged = {**auto_md, **existing_md}   # user-supplied md wins
        # Lock in scan_num at queue time so custom_plans.py doesn't need to
        # read scans_log.json at execution time (avoids stale-file off-by-one).
        if keep_scan_num is not None:
            merged["scan_num"] = keep_scan_num
        elif self._active_exp_path:
            # Skip numbers other clients (or the RE side, replacing a stale loop number)
            # have already reserved in the shared experiment folder.
            _sn = max(self._next_scan_num, _max_reserved_scan_num(self._active_exp_path) + 1)
            merged["scan_num"] = _sn
            self._next_scan_num = _sn + 1
            _reserve_scan_num(self._active_exp_path, _sn, plan_name)
        # Preserve the queue item's registered plan name so on_scan_start_doc can
        # use the correct name regardless of what bluesky puts in plan_name
        # (custom plans that yield from rel_scan appear as "rel_scan" in start docs).
        merged["_queue_plan_name"] = plan_name
        result_item.setdefault("kwargs", {})["md"] = merged
        return result_item

    def _add_plan(self):
        if not self.worker or not self._plans:
            return
        dlg = PlanDialog(self._plans, self._devices, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_item:
            item = self._inject_metadata(dlg.result_item)
            ok, result = self.worker.add_item(item)
            if ok:
                self._needs_renumber = True
                self._log("✓ Add plan: queued")
            else:
                self._log(f"✗ Add plan: {result}")


    def queue_plan_item(self, result_item: dict):
        """Queue an item built elsewhere (e.g. Blockly composer's Add Plan dialog)."""
        if not self.worker:
            return
        item = self._inject_metadata(result_item)
        ok, result = self.worker.add_item(item)
        if ok:
            self._needs_renumber = True
            self._log(f"✓ Add plan: {item.get('name')} queued")
        else:
            self._log(f"✗ Add plan: {result}")

    def _on_compact_queue_reorder(self, parent, start, end, dest, row):
        QTimer.singleShot(100, self._sync_compact_queue_order)

    def _sync_compact_queue_order(self):
        if not self.worker:
            return
        for i in range(self.queue_compact.count()):
            uid = self.queue_compact.item(i).data(Qt.ItemDataRole.UserRole)
            if uid:
                self.worker.move_item(uid, i)
        self._needs_renumber = True  # re-number scan_nums to match new queue order

    def _remove_plan(self):
        if not self.worker:
            return
        selected = self.queue_compact.selectedItems()
        if not selected:
            return
        # Extract UIDs and labels immediately — the queue poll may rebuild the
        # list widget while the confirmation dialog is open, invalidating the
        # QListWidgetItem C++ objects.
        n = len(selected)
        first_label = selected[0].text().split("  ", 1)[-1].split("  ")[0]
        uids = [li.data(Qt.ItemDataRole.UserRole) for li in selected]
        msg = (f"Remove {n} plan{'s' if n > 1 else ''} from the queue?"
               if n > 1 else
               f"Remove '{first_label}' from the queue?")
        r = QMessageBox.question(self, "Remove Plan", msg)
        if r != QMessageBox.StandardButton.Yes:
            return
        removed = 0
        for uid in uids:
            if uid:
                ok, msg = self.worker.remove_item(uid)
                if ok:
                    removed += 1
                else:
                    self._log(f"✗ Remove: {msg}")
        if removed:
            self._log(f"✓ Removed {removed} plan(s) from queue")

    def _clear_queue(self):
        if not self.worker:
            return
        r = QMessageBox.question(self, "Clear Queue",
                                 "Remove all items from the queue?")
        if r == QMessageBox.StandardButton.Yes:
            ok, msg = self.worker.clear_queue()
            self._log(f"{'✓' if ok else '✗'} Clear queue: {msg}")

    def _save_queue(self):
        items = []
        for i in range(self.queue_compact.count()):
            raw = self.queue_compact.item(i).data(Qt.ItemDataRole.UserRole + 1)
            if raw:
                clean = {k: v for k, v in raw.items()
                         if k not in ("item_uid", "status", "result", "msg")}
                items.append(clean)
        if not items:
            QMessageBox.information(self, "Empty Queue", "Queue is empty — nothing to save.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Queue", "", "Queue Files (*.queue);;All Files (*)"
        )
        if not path:
            return
        if not path.endswith(".queue"):
            path += ".queue"
        try:
            Path(path).write_text(json.dumps(items, indent=2), encoding="utf-8")
            self._log(f"✓ Saved {len(items)} plan(s) → {Path(path).name}")
        except Exception as e:
            QMessageBox.critical(self, "Save Failed", str(e))

    def _load_queue(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Queue", "", "Queue Files (*.queue);;All Files (*)"
        )
        if not path:
            return
        try:
            items = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as e:
            QMessageBox.critical(self, "Load Failed", f"Could not read queue file:\n{e}")
            return
        if not isinstance(items, list):
            QMessageBox.critical(self, "Invalid Format", "Queue file must contain a JSON array.")
            return
        if not self.worker:
            QMessageBox.warning(self, "Not Connected", "Connect to the queue-server first.")
            return
        added = failed = 0
        for item in items:
            if not isinstance(item, dict) or "name" not in item:
                failed += 1
                continue
            item.setdefault("item_type", "plan")
            # The file carries the scan numbers and experiment fields of the session
            # it was saved in.  Refresh them like Duplicate does: _inject_metadata drops
            # the old scan_num/exp_dir/client_host and reserves the next free number, in
            # file order, so imported plans line up with the current logs.
            for k in ("item_uid", "status", "result", "msg"):
                item.pop(k, None)
            md = (item.get("kwargs") or {}).get("md") or {}
            for k in ("_loop_n_cycles", "_loop_cycle_num", "_loop_cycle_size"):
                md.pop(k, None)
            item = self._inject_metadata(item)
            ok, _ = self.worker.add_item(item)
            if ok:
                added += 1
            else:
                failed += 1
        if added:
            self._needs_renumber = True
        self._log(f"{'✓' if not failed else '⚠'} Loaded queue: {added} added"
                  + (f", {failed} failed" if failed else ""))

    def _on_queue_item_clicked(self, li: QListWidgetItem):
        if not self.worker:
            return
        item = li.data(Qt.ItemDataRole.UserRole + 1)
        if not item:
            return
        dlg = PlanDialog(self._plans, self._devices, item=item, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_item:
            # Editing in place keeps the plan's reserved scan number.
            old_sn = ((item.get("kwargs") or {}).get("md") or {}).get("scan_num")
            updated = self._inject_metadata(dlg.result_item, keep_scan_num=old_sn)
            ok, msg = self.worker.update_item(updated)
            self._log(f"{'✓' if ok else '✗'} Update plan: {msg}")

    # ── Queue compact context menu ─────────────────────────────────────────────

    def _queue_compact_context_menu(self, pos):
        li = self.queue_compact.itemAt(pos)
        if not li:
            return

        selected  = self.queue_compact.selectedItems()
        n_sel     = len(selected)
        loop_on   = self._server_loop_active

        menu = QMenu(self)

        act_edit = menu.addAction("Edit")
        act_edit.triggered.connect(lambda: self._on_queue_item_clicked(li))
        act_edit.setEnabled(not loop_on and n_sel == 1)
        if loop_on:
            act_edit.setToolTip("Disabled while loop is active")
        elif n_sel > 1:
            act_edit.setToolTip("Select a single plan to edit")

        act_rem = menu.addAction("Remove")
        act_rem.triggered.connect(self._remove_plan)
        act_rem.setEnabled(not loop_on and n_sel >= 1)
        if loop_on:
            act_rem.setToolTip("Disabled while loop is active")

        menu.addSeparator()

        act_dup_end   = menu.addAction("Duplicate to end")
        act_dup_start = menu.addAction("Duplicate to start")
        act_dup_end.triggered.connect(lambda: self._duplicate_selected("back"))
        act_dup_start.triggered.connect(lambda: self._duplicate_selected("front"))
        act_dup_end.setEnabled(not loop_on and n_sel >= 1)
        act_dup_start.setEnabled(not loop_on and n_sel >= 1)

        menu.addSeparator()

        act_up   = menu.addAction("Move up")
        act_down = menu.addAction("Move down")
        act_up.triggered.connect(lambda: self._step_selected(-1))
        act_down.triggered.connect(lambda: self._step_selected(+1))
        act_up.setEnabled(not loop_on and n_sel >= 1)
        act_down.setEnabled(not loop_on and n_sel >= 1)
        act_mv_start = menu.addAction("Move to start")
        act_mv_end   = menu.addAction("Move to end")
        act_mv_start.triggered.connect(lambda: self._move_selected("front"))
        act_mv_end.triggered.connect(lambda: self._move_selected("back"))
        act_mv_start.setEnabled(not loop_on and n_sel >= 1)
        act_mv_end.setEnabled(not loop_on and n_sel >= 1)

        if loop_on:
            for act in (act_dup_end, act_dup_start, act_mv_start, act_mv_end,
                        act_up, act_down):
                act.setToolTip("Disabled while loop is active")

        menu.exec(self.queue_compact.viewport().mapToGlobal(pos))

    def _selected_queue_items_in_order(self) -> list:
        """Return selected queue items ordered by their current position in the list."""
        selected_set = set(id(li) for li in self.queue_compact.selectedItems())
        result = []
        for i in range(self.queue_compact.count()):
            li = self.queue_compact.item(i)
            if id(li) in selected_set:
                result.append(li)
        return result

    def _move_selected(self, dest: str) -> None:
        """Move all selected queue items to 'front' or 'back', maintaining their relative order."""
        if not self.worker:
            return
        items_in_order = self._selected_queue_items_in_order()
        if not items_in_order:
            return
        if dest == "front":
            # Insert in reverse order, each at position 0 → result is selection order at front
            for li in reversed(items_in_order):
                uid = li.data(Qt.ItemDataRole.UserRole)
                if uid:
                    self.worker.move_item(uid, 0)
        else:
            # Append in forward order → result is selection order at back
            for li in items_in_order:
                uid = li.data(Qt.ItemDataRole.UserRole)
                if uid:
                    self.worker.move_item(uid, "back")
        self._needs_renumber = True

    @staticmethod
    def _plan_step_moves(uids: list, selected: set, delta: int) -> list:
        """Moves ``[(uid, new_index), ...]`` that shift *selected* one step.

        ``delta`` is -1 (up) or +1 (down).  Items are processed from the
        leading edge, so a block of selected items moves as a block and items
        already at the edge (or stacked behind one) stay where they are.
        Applying the moves in the returned order reproduces the final order.
        """
        order = list(uids)
        moves = []
        rng = (range(len(order)) if delta < 0
               else range(len(order) - 1, -1, -1))
        for i in rng:
            u = order[i]
            j = i + delta
            if u not in selected or not 0 <= j < len(order):
                continue
            if order[j] in selected:        # neighbour is selected and stuck/moved
                continue
            order[i], order[j] = order[j], order[i]
            moves.append((u, j))
        return moves

    def _step_selected(self, delta: int) -> None:
        """Move the selected queue items one step up (-1) or down (+1)."""
        if not self.worker or self._server_loop_active:
            return
        uids = [self.queue_compact.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self.queue_compact.count())]
        selected = {li.data(Qt.ItemDataRole.UserRole)
                    for li in self.queue_compact.selectedItems()} - {None}
        if not selected or None in uids:
            return
        moved = False
        for uid, idx in self._plan_step_moves(uids, selected, delta):
            ok, msg = self.worker.move_item(uid, idx)
            if not ok:
                self._log(f"✗ Move: {msg}")
                break
            moved = True
        if moved:
            self._needs_renumber = True

    def _duplicate_selected(self, dest: str) -> None:
        """Duplicate selected queue items to 'front' or 'back', stripping loop metadata."""
        if not self.worker or not self._active_exp_path:
            return
        import copy as _copy
        items_in_order = self._selected_queue_items_in_order()
        if not items_in_order:
            return

        _LOOP_MD_KEYS = ("_loop_n_cycles", "_loop_cycle_num", "_loop_cycle_size")

        added = 0
        if dest == "front":
            # Add in reverse selection order so the first selected item ends up at front
            to_add = list(reversed(items_in_order))
            pos_arg: object = 0
        else:
            to_add  = items_in_order
            pos_arg = "back"

        for li in to_add:
            raw = li.data(Qt.ItemDataRole.UserRole + 1)
            if not raw:
                continue
            item = _copy.deepcopy(raw)
            # Strip loop metadata from the copy
            md = (item.get("kwargs") or {}).get("md") or {}
            for k in _LOOP_MD_KEYS:
                md.pop(k, None)
            # Strip old item_uid so queueserver generates a fresh one
            item.pop("item_uid", None)
            # Assign fresh scan_num and experiment metadata
            item = self._inject_metadata(item)
            ok, result = self.worker.add_item(item, pos=pos_arg)
            if ok:
                added += 1
                if dest == "front":
                    # Each subsequent item must go one position later
                    if isinstance(pos_arg, int):
                        pos_arg += 1
            else:
                self._log(f"✗ Duplicate: {result}")

        if added:
            self._needs_renumber = True
            self._log(f"✓ Duplicated {added} plan(s) to {'start' if dest == 'front' else 'end'}")

    def _on_queue_compact_selection(self, current, _previous):
        if not current:
            return
        item = current.data(Qt.ItemDataRole.UserRole + 1)
        if item:
            self._detail_text.setPlainText(json.dumps(item, indent=2, default=str))

    # ── Detail panel toggle ────────────────────────────────────────────────────

    def _toggle_detail_panel(self):
        self._detail_visible = not self._detail_visible
        self._detail_text.setVisible(self._detail_visible)
        self._btn_toggle_detail.setText(
            "▼  Details" if self._detail_visible else "▶  Details"
        )

    # ── RE History tab methods ─────────────────────────────────────────────────

    def update_re_history_display(self, items: list):
        """Called by worker.history_updated — cache and refresh the RE History tab."""
        new_fp = (len(items), items[-1].get("item_uid", "") if items else "")
        if new_fp == self._last_re_history_fp:
            return
        self._last_re_history_fp = new_fp
        self._all_re_history = items
        self._repair_plan_log_from_history(items)
        n = len(items)
        self._hist_count_lbl.setText(f"of {n}")
        self._apply_re_history_range()

    def _apply_re_history_range(self):
        text = self._hist_range.text().strip()
        try:
            lo, hi = [int(p.strip()) for p in text.split("-", 1)]
            if lo < 0 or hi <= lo:
                raise ValueError
        except Exception:
            lo, hi = 0, 100

        items_rev = list(reversed(self._all_re_history))
        visible   = items_rev[lo:hi]

        cur = self._active_exp_path
        try:
            cur_resolved = str(Path(cur).resolve()) if cur else ""
        except Exception:
            cur_resolved = cur

        self.re_history_list.clear()
        for item in visible:
            name   = item.get("name", "unknown")
            args   = item.get("args", []) or []
            kwargs = item.get("kwargs", {}) or {}
            result = item.get("result", {}) or {}
            status = result.get("exit_status", "?")
            t_stop  = result.get("time_stop",  0)
            t_start = result.get("time_start", 0)
            t_str   = datetime.fromtimestamp(t_stop).strftime("%H:%M:%S") if t_stop else "?"
            dur_str = f"  ({t_stop - t_start:.1f}s)" if (t_stop and t_start) else ""
            ok_     = status in ("completed", "success")
            motion  = _is_motion_only(name, kwargs)
            icon    = "✓" if ok_ else "✗"

            item_exp = (kwargs.get("md") or {}).get("exp_dir", "")
            try:
                is_cur = bool(cur_resolved and item_exp and
                              str(Path(item_exp).resolve()) == cur_resolved)
            except Exception:
                is_cur = False

            if motion:
                color = _NEUTRAL_COLOR if is_cur else "#666666"
            elif ok_:
                color = SUCCESS if is_cur else "#5588aa"
            else:
                color = DANGER if is_cur else "#aa6644"

            summary = self._plan_summary(name, kwargs, args, self._plans.get(name))
            label   = f"{icon}  {t_str}  {name}{summary}{dur_str}"
            li = QListWidgetItem(label)
            li.setForeground(QColor(color))
            li.setData(Qt.ItemDataRole.UserRole, item)
            li.setToolTip(
                f"Exit: {status}"
                + ("" if is_cur else "  [other experiment]")
                + "\nDouble-click to edit & re-queue  |  Right-click for more options"
            )
            self.re_history_list.addItem(li)
        self._filter_re_history(self._re_history_search.text())

    def _filter_re_history(self, text: str):
        q = text.strip().lower()
        for i in range(self.re_history_list.count()):
            item = self.re_history_list.item(i)
            item.setHidden(bool(q and q not in item.text().lower()))

    def _clear_re_history(self):
        if self.worker:
            ok, msg = self.worker.clear_history()
            self._log(f"{'✓' if ok else '✗'} Clear RE history: {msg}")

    def _on_re_history_selection(self, current, _previous):
        if not current:
            return
        item = current.data(Qt.ItemDataRole.UserRole)
        if item:
            self._detail_text.setPlainText(json.dumps(item, indent=2, default=str))

    def _re_history_context_menu(self, pos):
        li = self.re_history_list.itemAt(pos)
        if not li:
            return
        menu = QMenu(self)
        menu.addAction("Edit & Re-queue",   lambda: self._requeue_from_re_history_dialog(li))
        menu.addAction("Re-queue directly", lambda: self._direct_requeue_re_history(li))
        menu.addSeparator()
        menu.addAction("View Details",      lambda: self._show_re_run_detail(li))
        menu.exec(self.re_history_list.viewport().mapToGlobal(pos))

    def _requeue_from_re_history_dialog(self, li: QListWidgetItem):
        item = li.data(Qt.ItemDataRole.UserRole)
        if not item:
            return
        base = {k: v for k, v in item.items() if k not in ("item_uid", "result")}
        base.setdefault("item_type", "plan")
        name = item.get("name", "?")
        if name in (self._plans or {}):
            dlg = PlanDialog(self._plans, self._devices, item=base, parent=self)
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_item:
                item = self._inject_metadata(dlg.result_item)
                ok, result = self.worker.add_item(item)
                self._log(f"✓ Re-queue '{name}': queued" if ok else f"✗ Re-queue '{name}': {result}")
        else:
            r = QMessageBox.question(
                self, "Re-queue",
                f"Plan '{name}' is not in the current allowed plans list "
                f"(RE environment may be closed).\n\nRe-queue with original arguments anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if r == QMessageBox.StandardButton.Yes:
                base = self._inject_metadata(base)
                ok, result = self.worker.add_item(base)
                self._log(f"✓ Re-queue '{name}': queued" if ok else f"✗ Re-queue '{name}': {result}")

    def _direct_requeue_re_history(self, li: QListWidgetItem):
        item = li.data(Qt.ItemDataRole.UserRole)
        if not item:
            return
        base = {k: v for k, v in item.items() if k not in ("item_uid", "result")}
        base.setdefault("item_type", "plan")
        base = self._inject_metadata(base)
        ok, result = self.worker.add_item(base)
        self._log(f"✓ Re-queue '{item.get('name', '?')}': queued" if ok
                  else f"✗ Re-queue '{item.get('name', '?')}': {result}")

    def _show_re_run_detail(self, li: QListWidgetItem):
        item = li.data(Qt.ItemDataRole.UserRole)
        if not item:
            return
        dlg = RunDetailDialog(item, worker=self.worker,
                              plans=self._plans, devices=self._devices, parent=self,
                              prepare=self._inject_metadata)
        dlg.exec()

    def _on_plan_log_selection_for_detail(self, current, _previous):
        """Update the detail panel when a Plans Log item is selected."""
        if not current:
            return
        raw = current.data(Qt.ItemDataRole.UserRole)
        if raw:
            self._detail_text.setPlainText(json.dumps(raw, indent=2, default=str))

    # ── Console ────────────────────────────────────────────────────────────────

    def _open_console_log(self, exp_path: str):
        self._close_console_log()
        try:
            log_path = Path(exp_path) / "console.log"
            self._console_log = open(log_path, "a", encoding="utf-8", buffering=1)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._console_log.write(f"\n=== Session started {ts} ===\n")
        except OSError:
            self._console_log = None

    def _close_console_log(self):
        if self._console_log is not None:
            try:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self._console_log.write(f"=== Session closed {ts} ===\n")
                self._console_log.close()
            except OSError:
                pass
            self._console_log = None

    def write_console_log(self, text: str):
        """Write raw console text (from RE Manager) to the experiment log file."""
        if self._console_log is not None:
            try:
                self._console_log.write(text)
            except OSError:
                pass

    def append_console(self, text: str):
        self.console.appendPlainText(text)
        sb = self.console.verticalScrollBar()
        sb.setValue(sb.maximum())
        self.write_console_log(text + "\n")

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self.append_console(f"[{ts}] {msg}")

    # ── RE-status-driven button enable/disable ─────────────────────────────────

    def update_re_status(self, status: dict) -> None:
        """Enable/disable execution buttons based on RE state."""
        env_state = status.get("worker_environment_state", "")
        if not env_state:
            env_state = "idle" if status.get("worker_environment_exists") else "closed"
        re_state      = status.get("re_state", "")
        manager_state = status.get("manager_state", "idle")
        self._re_state    = re_state
        prev_manager      = self._manager_state
        self._manager_state = manager_state
        self._manager_state_prev = prev_manager

        _EXECUTING = ("executing_queue", "executing_plan", "starting_queue")
        if manager_state in _EXECUTING and prev_manager not in _EXECUTING:
            self._queue_in_progress = True
        # Reset queue session only when ALL three are true:
        #  1. manager is idle
        #  2. all ZMQ-counted plans have finished (stop docs >= start docs)
        #  3. the queue is empty (previous tick's snapshot, so non-empty during
        #     the brief inter-plan idle blip bluesky-queueserver v0.0.25 emits)
        # Condition 3 handles the edge case where stop doc for plan N fires
        # before start doc for plan N+1 making done==started transiently.
        _queue_truly_done = (
            manager_state == "idle"
            and self._queue_in_progress
            and self._queue_started_plans > 0
            and self._queue_done_plans >= self._queue_started_plans
            and not self._current_queue_items
        )
        if _queue_truly_done:
            self._queue_done_events   = 0
            self._queue_done_plans    = 0
            self._queue_total_events  = 0
            self._queue_started_plans = 0
            self._queue_in_progress   = False
            self._plan_event_intervals.clear()
            self._plan_last_event_time = 0.0

        # Track current history count for progress bar and loop label
        self._current_history_count = status.get("items_in_history", self._current_history_count)
        # Server-side loop: verify mode is still active on server and auto-reapply if lost
        queue_running = manager_state == "executing_queue"
        if self._server_loop_active and self.worker:
            srv_mode = status.get("plan_queue_mode", {})
            if not srv_mode.get("loop"):
                if not getattr(self, "_loop_mode_lost_warned", False):
                    self._loop_mode_lost_warned = True
                    self._log(f"⚠ Server loop mode was lost (plan_queue_mode={srv_mode}). Re-applying…")
                self.worker.queue_mode_set({"loop": True})
            else:
                self._loop_mode_lost_warned = False
        # Server-side loop: auto-stop after N cycles
        if (queue_running and self._server_loop_active
                and self._server_loop_n_cycles > 0
                and self._server_loop_cycle_size > 0):
            total_plans = self._server_loop_n_cycles * self._server_loop_cycle_size
            # Switch the loop off as soon as finished + running + already-queued plans reach
            # the target.  From then on the server adds no more re-queued copies, so the queue
            # simply drains (nothing to clear).  Waiting until the last plan finishes is too
            # late: the server re-queues it and starts another one first.
            # Runs finished or started are counted from the ZMQ stop/start documents.
            committed = max(len(self._loop_started_uids), len(self._loop_stopped_uids))
            if committed + self._loop_queued_runs() >= total_plans:
                completed_cycles = self._server_loop_n_cycles
                self._log(f"Loop: all {total_plans} plan(s) of {completed_cycles} cycle(s) are "
                          f"done, running or queued — disabling loop (no more re-queueing).")
                if self.worker:
                    self.worker.queue_mode_set({"loop": False})
                self._clear_loop_state()
                self.chk_loop.blockSignals(True)
                self.chk_loop.setChecked(False)
                self.spin_loop.setEnabled(False)
                self.chk_loop.blockSignals(False)
                self._update_loop_ui()
        # Transition "running" → other state means a plan just finished.
        # Trigger an immediate history fetch to log completed plans without
        # waiting for the running_item sentinel or the 30-second fallback.
        if self._prev_re_state == "running" and re_state != "running":
            if self.worker:
                QTimer.singleShot(500, self.worker.request_history_fetch)
        self._prev_re_state = re_state

        env_open = env_state not in ("", "closed")
        running  = re_state == "running"
        paused   = re_state == "paused"
        # Only block Start for queue-lifecycle states; function_execute sets
        # "executing_task" which is unrelated to queue readiness.
        _QUEUE_BUSY = {"starting_queue", "executing_queue", "closing_environment",
                       "opening_environment", "destroying_environment"}
        manager_idle = manager_state not in _QUEUE_BUSY
        idle     = re_state in ("", "idle") and env_open and manager_idle
        self.btn_q_start.setEnabled(idle and self._queue_has_items)
        self.btn_q_pause.setEnabled(running)
        self.btn_q_resume.setEnabled(paused)
        self.btn_q_skip.setEnabled(running or paused)
        self.btn_q_stop_queue.setEnabled(manager_state == "executing_queue")
        self.btn_q_abort.setEnabled(running or paused)
        # Auto-restart after skip: when manager transitions executing_queue→idle
        # and queue still has items, re-emit start_requested to continue.
        if (self._skip_requested
                and self._manager_state_prev == "executing_queue"
                and manager_state == "idle"
                and self._queue_has_items):
            self._skip_requested = False
            self.start_requested.emit()
        if not (running or paused):
            self._running_banner.setVisible(False)

    def update_running_item(self, item: dict) -> None:
        """Show/hide the 'now running' banner above the Plan Log."""
        uid = (item or {}).get("item_uid", "")
        if uid != self._running_item_uid:
            if self._running_item_uid:
                # Plan-completion accounting is now driven by the ZMQ stop doc
                # (on_scan_stopped), so only record timing here; event/plan counts
                # are already updated.
                self._record_plan_timing()
                # Plan just completed — schedule delayed history fetches so the
                # server has time to commit the result before we read history_get().
                # QTimer is main-thread safe and more reliable than threading.Timer.
                if self.worker:
                    QTimer.singleShot(1500, self.worker.request_history_fetch)
                    QTimer.singleShot(4000, self.worker.request_history_fetch)
            self._running_item_uid = uid
            # Bump generation so stale ZMQ events from the just-finished scan are
            # rejected by on_scan_point_completed.
            self._event_gen += 1
            # Pick up num_points if the ZMQ start doc arrived before this poll tick;
            # otherwise on_scan_started will set it when the start doc arrives.
            # Only consume _pending_total_points for a real plan uid, not the
            # transient empty-uid gap the RE Manager emits between consecutive plans.
            if uid:
                self._running_item_total_points = self._pending_total_points
                if self._pending_start_seen:
                    self._scan_gen = self._event_gen
                else:
                    self._scan_gen = -1
                self._pending_total_points      = 0
                self._pending_start_seen        = False
                self._queue_in_progress         = True
            else:
                self._running_item_total_points = 0
                self._scan_gen = -1
            self._running_item_start_time   = time.time() if uid else 0.0
            self._completed_points          = 0
            self._plan_first_event_time     = 0.0
            self._plan_last_event_wall_time = 0.0
            self._plan_event_intervals.clear()
            self._plan_last_event_time = 0.0
        elif self._pending_start_seen and self._scan_gen < 0:
            # Start doc arrived after this uid was set (ZMQ is faster than the poll).
            # Apply now that we know the uid is stable.
            self._running_item_total_points = self._pending_total_points
            self._scan_gen = self._event_gen
            self._pending_total_points = 0
            self._pending_start_seen = False


        self._current_running_item = item or {}
        # Cache running scan_num so _renumber_queue bases queued plans after it.
        run_sn = ((item or {}).get("kwargs", {}) or {}).get("md", {}).get("scan_num")
        if run_sn is not None and not self._active_run_sn:
            try:
                self._running_scan_num = int(run_sn)
            except (ValueError, TypeError):
                pass
        self._update_progress_bars()

        if not item:
            self._active_run_sn = None
            self._running_banner.setVisible(False)
            return
        name   = item.get("name", "?")
        kwargs = item.get("kwargs", {}) or {}
        args   = item.get("args",   []) or []
        md     = kwargs.get("md", {}) or {}
        scan_n = self._displayed_scan_num(md.get("scan_num"))
        scan_prefix = f"#{scan_n} · " if scan_n is not None else ""
        parts  = []
        sample = md.get("sample_name", "")
        if sample:
            parts.append(sample)
        if args:
            parts.append(", ".join(str(a) for a in args[:3]))
        detail = f"  [{', '.join(parts)}]" if parts else ""

        # Detect foreign-client run: different host or different experiment folder.
        running_host = md.get("client_host", "")
        running_exp  = md.get("exp_dir") or ""
        my_host      = socket.gethostname()
        foreign_host = running_host and running_host != my_host
        foreign_exp  = bool(running_exp) and not _same_experiment(
            running_exp, self._active_exp_path
        )

        if foreign_host or foreign_exp:
            notes = []
            if foreign_host:
                notes.append(f"queued from {running_host}")
            if foreign_exp:
                notes.append(f"experiment: {Path(running_exp).name}")
            self._running_banner.setText(
                f"{scan_prefix}▶  Running: {name}{detail}  ⚠ {', '.join(notes)}"
            )
            self._running_banner.setStyleSheet(
                "background: #3a2e00; color: #e8c44a; font-size: 11px;"
                "padding: 3px 6px; border-radius: 3px;"
            )
            if uid and uid != self._foreign_run_warned_uid:
                self._foreign_run_warned_uid = uid
                who = running_host if foreign_host else "another client"
                where = f" for experiment '{Path(running_exp).name}'" if foreign_exp else ""
                self._log(
                    f"⚠ Running plan '{name}' was queued by {who}{where} — "
                    f"live plot and plan log updates may not appear here"
                )
        else:
            self._running_banner.setText(f"{scan_prefix}▶  Running: {name}{detail}")
            self._running_banner.setStyleSheet(
                "background: #1a3a1a; color: #6ddc6d; font-size: 11px;"
                "padding: 3px 6px; border-radius: 3px;"
            )
        self._running_banner.setVisible(True)

    # ── ETA estimation ──────────────────────────────────────────────────────────

    def set_pv_map(self, pv_map: dict) -> None:
        self._pv_map = pv_map
        self._velocity_cache.clear()
        self._acquire_time_cache.clear()
        vel_pvs = {dev: sigs["user_velocity"]
                   for dev, sigs in pv_map.items()
                   if not dev.startswith('__') and sigs.get("user_velocity")}
        acq_pvs = pv_map.get("__timing__", {})
        if vel_pvs or acq_pvs:
            threading.Thread(target=self._fetch_device_pvs,
                             args=(vel_pvs, acq_pvs), daemon=True).start()

    def _fetch_device_pvs(self, vel_pvs: dict, acq_pvs: dict) -> None:
        try:
            import epics  # noqa: PLC0415
            for dev_name, pvname in vel_pvs.items():
                try:
                    val = epics.caget(pvname, timeout=1.5)
                    if val is not None:
                        v = float(val)
                        if v > 0:
                            self._velocity_cache[dev_name] = v
                except Exception:
                    pass
            for dev_name, pvname in acq_pvs.items():
                try:
                    val = epics.caget(pvname, timeout=1.5)
                    if val is not None:
                        self._acquire_time_cache[dev_name] = float(val)
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _format_duration(secs: float) -> str:
        secs = int(round(max(0.0, secs)))
        if secs < 60:
            return f"{secs}s"
        m, s = divmod(secs, 60)
        if m < 60:
            return f"{m}m {s:02d}s"
        h, m = divmod(m, 60)
        return f"{h}h {m:02d}m"

    def _estimate_motor_seconds(self, motor_name: str, distance: float) -> float:
        vel = self._velocity_cache.get(motor_name)
        if vel and vel > 0 and distance > 0:
            return distance / vel
        return 0.0

    def _estimate_plan_seconds(self, item: dict):
        if not item:
            return None
        kwargs = item.get("kwargs", {}) or {}
        args   = item.get("args",   []) or []

        num = kwargs.get("num")
        if num is None:
            return None
        acquire_time = float(kwargs.get("acquire_time") or
                             kwargs.get("exposure_time") or
                             kwargs.get("count_time") or 0.0)

        # For plans without an explicit timing kwarg (e.g. built-in rel_scan),
        # fall back to the cached PV readback for the first listed detector.
        if acquire_time == 0.0:
            det_list = next((a for a in args if isinstance(a, list)), [])
            for det_name in det_list:
                cached = self._acquire_time_cache.get(str(det_name))
                if cached:
                    acquire_time = cached
                    break

        num          = int(num)
        delay        = float(kwargs.get("delay", 0) or 0)
        acq_total    = num * (acquire_time + delay)

        # Motor travel: args layout after stripping detector lists is
        # motor, start, stop [, motor, start, stop, ...] for rel_scan-style plans.
        # Motors move simultaneously, so per-step time = max across axes.
        per_step_times = []
        flat_args = [a for a in args if not isinstance(a, list)]
        i = 0
        while i + 2 < len(flat_args):
            motor_name = flat_args[i]
            try:
                start = float(flat_args[i + 1])
                stop  = float(flat_args[i + 2])
                per_step_times.append(
                    self._estimate_motor_seconds(str(motor_name), abs(stop - start) / max(num - 1, 1))
                )
                i += 3
            except (TypeError, ValueError):
                i += 1

        motor_time = max(per_step_times) * num if per_step_times else 0.0
        return acq_total + motor_time


    def on_scan_started(self, num_points: int) -> None:
        """Called when a start document arrives — sets total point count for the plan bar.

        The ZMQ start doc often arrives before the RE Manager poll fires and sets
        _running_item_uid, so we buffer the value in _pending_total_points so that
        update_running_item() can pick it up on the next poll tick.

        Always buffer: update_running_item() is the sole place that sets _scan_gen.
        This prevents a race where the ZMQ start doc for the NEXT plan arrives before
        the poll detects the queue-item-uid change, which would otherwise attribute
        the next plan's events to the currently displayed plan.
        """
        # Save timing for the previous plan before clearing its counters.
        if self._running_item_uid and self._plan_event_intervals:
            self._record_plan_timing()

        self._stall_active = True
        self._stall_ref    = time.monotonic()
        self._stall_next_s = 30.0
        self._stall_timer.start()
        self._pending_total_points = num_points
        # Plans that open their run by hand (open_run(md=md)) report no num_points; the
        # events still belong to this plan, so remember that a start doc was seen.
        self._pending_start_seen = True
        # A ZMQ start doc means a plan is running — the queue session is active.
        # Set _queue_in_progress unconditionally so we don't miss the first plan
        # when the start doc arrives before the poll loop detects executing_plan.
        self._queue_in_progress   = True
        self._queue_total_events  += num_points
        self._queue_started_plans += 1
        # Reset per-run counters so plan #N+1 events don't start from where plan #N left off.
        self._completed_points          = 0
        self._plan_first_event_time     = 0.0
        self._plan_last_event_wall_time = 0.0
        self._plan_event_intervals.clear()
        self._plan_last_event_time      = 0.0
        if self._running_item_uid:
            self._running_item_total_points = num_points
        self._update_progress_bars()

    def on_scan_stopped(self) -> None:
        """Called when a ZMQ stop doc arrives — plan finished (success or fail).

        Moves _completed_points into _queue_done_events and increments
        _queue_done_plans so the queue progress bar advances immediately on
        plan completion, without waiting for the poll loop.
        """
        self._stall_active = False
        self._stall_timer.stop()
        self._queue_done_events += self._completed_points
        self._queue_done_plans  += 1
        # _completed_points will be reset by on_scan_started() for the next plan,
        # but zero it here so the queue bar doesn't double-count while we wait.
        self._completed_points = 0
        self._update_progress_bars()

    def on_scan_point_completed(self, seq_num: int) -> None:
        """Called each time an event document arrives from the ZMQ doc stream."""
        if self._scan_gen < 0 or self._scan_gen != self._event_gen:
            return  # stale event from a finished scan or no scan started yet
        now = time.monotonic()
        self._stall_ref    = now
        self._stall_next_s = 30.0
        wall_now = time.time()
        if self._plan_first_event_time == 0.0 and self._running_item_start_time > 0.0:
            self._plan_first_event_time = wall_now
        self._plan_last_event_wall_time = wall_now
        if self._plan_last_event_time > 0.0:
            interval = now - self._plan_last_event_time
            if 0.01 < interval < 3600.0:
                self._plan_event_intervals.append(interval)
        self._plan_last_event_time = now
        self._completed_points = max(self._completed_points, seq_num)
        self._update_progress_bars()

    def _check_stall(self) -> None:
        """Explain a silent plan: started (run open) but no data point for a while."""
        if not self._stall_active or self._re_state != "running":
            self._stall_ref = time.monotonic()   # paused / not running: restart the clock
            return
        waited = time.monotonic() - self._stall_ref
        # Normal gaps between points scale with the exposure/settle time of the plan.
        iv = self._plan_event_intervals
        typical = (sum(iv) / len(iv)) if iv else 0.0
        longest = max(iv) if iv else 0.0
        # Plans with an energy / sample change every N points (e.g. aswaxs_energy_scan) have
        # one long gap per block: allow twice the longest gap seen so far, and at least 60 s
        # once data is flowing (the first block's energy change has not been seen yet).
        floor = 60.0 if self._completed_points > 0 else 0.0
        if waited < max(self._stall_next_s, 5 * typical, 2 * longest, floor):
            return
        self._stall_next_s = max(self._stall_next_s * 2, waited * 1.5)
        item   = self._current_running_item or {}
        name   = item.get("name", "plan")
        kw     = item.get("kwargs", {}) or {}
        sn     = self._displayed_scan_num((kw.get("md") or {}).get("scan_num"))
        extra  = [f"{k}={kw[k]}" for k in ("acquire_time", "settle_time", "delay") if k in kw]
        if self._completed_points == 0:
            what = ("no data point yet — the plan is probably waiting for a motor to reach its "
                    "start position, or for a detector/scaler to finish its first acquisition "
                    "(not responding, count time too long, or a device not connected)")
        else:
            what = (f"stuck after point {self._completed_points} — waiting for a motor to "
                    f"settle or a detector to finish acquiring")
        self._log(f"⏳ {name}{f' #{sn}' if sn is not None else ''} is running but silent for "
                  f"{waited:.0f} s: {what}. " + (f"({', '.join(extra)}) " if extra else "") +
                  "Check the RE Console tab; use Pause/Abort if a device is stuck.")

    def _record_plan_timing(self) -> None:
        """Persist timing for the just-completed plan to the SQLite DB."""
        plan_name  = (self._current_running_item or {}).get("name", "")
        num_points = self._running_item_total_points
        if not plan_name or num_points < 1:
            return
        t_init_s = (
            self._plan_first_event_time - self._running_item_start_time
            if self._plan_first_event_time > 0.0 and self._running_item_start_time > 0.0
            else 0.0
        )
        avg_interval = (
            sum(self._plan_event_intervals) / len(self._plan_event_intervals)
            if self._plan_event_intervals else 0.0
        )
        per_step_s = avg_interval
        # total_s: first→last event + initial and final move
        if self._plan_last_event_wall_time > 0.0 and self._running_item_start_time > 0.0:
            total_s = self._plan_last_event_wall_time - self._running_item_start_time + t_init_s
        else:
            total_s = num_points * per_step_s + 2.0 * t_init_s
        if per_step_s <= 0 or total_s <= 0:
            return
        kwargs = (self._current_running_item or {}).get("kwargs", {}) or {}
        try:
            self._timing_db.record(plan_name, num_points, t_init_s, per_step_s, total_s, kwargs)
        except Exception:
            pass

    def _update_progress_bars(self) -> None:
        running  = self._current_running_item
        done     = self._completed_points
        total    = self._running_item_total_points       # from start doc; 0 if unknown
        elapsed  = (time.time() - self._running_item_start_time
                    if self._running_item_start_time else 0.0)
        # t_init: time from plan start to first event = motor ramp-up / initial move.
        # We add the same duration to the remaining estimate to cover the final move.
        t_init = (self._plan_first_event_time - self._running_item_start_time
                  if self._plan_first_event_time > 0.0 and self._running_item_start_time > 0.0
                  else 0.0)
        plan_name    = (running or {}).get("name", "")
        avg_interval = (sum(self._plan_event_intervals) / len(self._plan_event_intervals)
                        if self._plan_event_intervals else None)

        # DB-based full-plan estimate (used when num_points not yet known).
        db_est, db_conf = self._timing_db.estimate(plan_name, max(total, 1), t_init)
        # Fallback to plans_log mean only if DB has no data.
        if db_est is None:
            _legacy = self._plan_duration_cache.get(plan_name)
            db_est  = _legacy
            db_conf = "mean (log)" if _legacy else None

        plan_left  = None      # seconds, for the large read-out (None = unknown)
        queue_left = None

        # ── Plan progress bar ──────────────────────────────────────────────────
        if running and total > 0 and done > total:
            # More events than the plan declared (e.g. num_points counted points, not frames):
            # never overflow the bar; say so instead of showing a made-up total.
            self._plan_bar.setRange(0, done)
            self._plan_bar.setValue(done)
            elapsed_str = f"  {self._format_duration(elapsed)} elapsed" if elapsed > 5 else ""
            self._plan_bar.setFormat(
                f"Plan: {done} events  (plan declared {total}; total unknown){elapsed_str}")
            self._plan_bar.setVisible(True)
        elif running and total > 0:
            # Exact event count from start doc — most accurate mode.
            self._plan_bar.setRange(0, total)
            self._plan_bar.setValue(done)
            elapsed_str = f"  {self._format_duration(elapsed)} elapsed" if elapsed > 5 else ""
            if avg_interval is not None and done < total:
                # Seconds per event over the WHOLE run so far (first -> latest event), so the
                # pauses between blocks of points (energy / position changes) are averaged in.
                # The mean of the last few gaps (avg_interval) swings with whether a pause
                # happens to be in that window; it is only the fallback for the first points.
                rate = avg_interval
                if (done >= 2 and self._plan_first_event_time > 0.0
                        and self._plan_last_event_wall_time > self._plan_first_event_time):
                    rate = ((self._plan_last_event_wall_time - self._plan_first_event_time)
                            / (done - 1))
                secs = (total - done) * rate + t_init
                # Earlier runs of this plan know about pauses that have not happened yet:
                # never promise less than they took.
                if db_est and db_est > 0:
                    secs = max(secs, db_est - elapsed)
                plan_left = secs
                conf_tag = f" [{db_conf}]" if db_conf and "live" in db_conf else ""
                self._plan_bar.setFormat(
                    f"Plan: %v / %m events  (~{self._format_duration(secs)} left"
                    f"{conf_tag}{elapsed_str})")
            else:
                self._plan_bar.setFormat(f"Plan: %v / %m events{elapsed_str}")
            self._plan_bar.setVisible(True)
        elif running and db_est and db_est > 0:
            # No start-doc total — use DB estimate to fill the bar.
            # Cap at 0.97 so the bar never appears "done" on estimate alone.
            frac = min(elapsed / db_est, 0.97)
            self._plan_bar.setRange(0, 1000)
            self._plan_bar.setValue(int(frac * 1000))
            remaining = max(0.0, db_est - elapsed)
            event_str = f"  {done} events" if done > 0 else ""
            plan_left = remaining if elapsed < db_est else None
            if elapsed >= db_est:
                self._plan_bar.setFormat(
                    f"Plan:{event_str}  running longer than the typical "
                    f"{self._format_duration(db_est)}  ({self._format_duration(elapsed)} elapsed)")
            else:
                self._plan_bar.setFormat(
                    f"Plan:{event_str}  ~{self._format_duration(remaining)} left"
                    f"  [{db_conf}]  ({self._format_duration(elapsed)} elapsed)")
            self._plan_bar.setVisible(True)
        elif running:
            # No information at all — show event count, no fill.
            self._plan_bar.setRange(0, 100)
            self._plan_bar.setValue(0)
            elapsed_str = f"  {self._format_duration(elapsed)} elapsed" if elapsed > 5 else ""
            self._plan_bar.setFormat(
                f"Plan: {done} events{elapsed_str}" if done > 0 else "Plan: running…")
            self._plan_bar.setVisible(True)
        else:
            self._plan_bar.setVisible(False)

        # ── Queue progress bar — event-count based (ZMQ start/event docs) ───────
        # Using cumulative event counts avoids poll-loop race conditions: the bar
        # never resets mid-session regardless of queue_updated / running_item_updated
        # ordering.  _queue_total_events grows as plans start (via on_scan_started);
        # _queue_done_events accumulates finished plans; _completed_points tracks the
        # current plan.  All three are monotonically increasing within a session.
        if self._queue_in_progress:
            if self._server_loop_active and self._server_loop_n_cycles == 0:
                # Infinite loop — no meaningful total, hide the queue bar.
                self._queue_bar.setVisible(False)
            elif self._server_loop_active and self._server_loop_n_cycles > 0:
                # Finite loop — show cycle-based progress instead of plan counts.
                cycle_size  = max(self._server_loop_cycle_size, 1)
                n_cycles    = self._server_loop_n_cycles
                done_plans  = self._loop_done()
                total_plans = n_cycles * cycle_size
                cur_cycle   = min(done_plans // cycle_size + 1, n_cycles)
                q_frac      = min(done_plans / total_plans, 1.0) if total_plans > 0 else 0.0
                self._queue_bar.setRange(0, 1000)
                self._queue_bar.setValue(int(q_frac * 1000))
                self._queue_bar.setFormat(
                    f"Loop: cycle {cur_cycle} / {n_cycles}  ({done_plans} / {total_plans} plans)")
                self._queue_bar.setVisible(True)
            else:
                done_ev    = self._queue_done_events + self._completed_points
                started_ev = self._queue_total_events          # total from started plans
                n_remaining = len(self._current_queue_items)
                avg_ev     = (started_ev / self._queue_started_plans
                              if self._queue_started_plans > 0 else 0)

                # During the between-plan gap the queue may momentarily appear empty
                # (plan popped before running_item is updated).  If we're still
                # executing but n_remaining is 0 and no plan is running, assume at
                # least one more plan is coming so the bar doesn't flash to 100%.
                _gap = (not running
                        and self._manager_state in ("executing_queue", "starting_queue"))
                n_est = max(n_remaining, 1) if (_gap and n_remaining == 0) else n_remaining

                # If a plan is running but its ZMQ start doc hasn't arrived yet,
                # the current plan is not counted in started_ev.  Add one extra
                # avg_ev slot so the bar doesn't briefly show 100%.
                _cur_unaccounted = (running
                                    and self._running_item_total_points == 0
                                    and self._queue_started_plans > 0)
                total_ev = (started_ev + (n_est + (1 if _cur_unaccounted else 0)) * avg_ev
                            if avg_ev > 0 else max(started_ev, 1))
                q_frac   = min(done_ev / total_ev, 1.0) if total_ev > 0 else 0.0

                n_done  = self._queue_done_plans
                n_total = n_done + (1 if running else 0) + n_remaining

                self._queue_bar.setRange(0, 1000)
                self._queue_bar.setValue(int(q_frac * 1000))

                # Time estimate for remaining queue (only when plan is actively running).
                if running and total > 0 and avg_interval is not None:
                    events_left = max(0, total - done)
                    secs_left   = events_left * avg_interval + t_init
                    if n_remaining > 0:
                        per_plan = db_est if db_est and db_est > 0 else (total * avg_interval + 2 * t_init)
                        secs_left += n_remaining * per_plan
                    queue_left = secs_left
                    time_str = f"  (~{self._format_duration(secs_left)} left)"
                elif running and db_est and db_est > 0:
                    secs_left = max(0.0, db_est * (1.0 - min(elapsed / db_est, 1.0))) + n_remaining * db_est
                    queue_left = secs_left
                    time_str  = f"  (~{self._format_duration(secs_left)} left  [{db_conf}])"
                else:
                    time_str = ""

                ev_str = f"  |  {done_ev} / {int(total_ev)} events" if total_ev > 0 else ""
                self._queue_bar.setFormat(
                    f"Queue: {n_done} / {n_total} plans{ev_str}{time_str}")
                self._queue_bar.setVisible(True)
        else:
            self._queue_bar.setVisible(False)

        self._update_eta_labels(plan_left, queue_left)

    def _update_eta_labels(self, plan_left, queue_left) -> None:
        """Large time-left read-out (top right).  A label shows while its bar is shown:
        the time when an estimate exists, otherwise an em dash."""
        def _html(caption, secs):
            val = self._format_duration(secs) if secs is not None else "—"
            return (f"<span style='font-size:11px; color:#8a8a8a;'>{caption}&nbsp;</span>"
                    f"<span style='font-size:22px; font-weight:600;'>{val}</span>")

        plan_on  = self._plan_bar.isVisibleTo(self)
        queue_on = self._queue_bar.isVisibleTo(self)
        self._eta_plan_lbl.setVisible(plan_on)
        self._eta_queue_lbl.setVisible(queue_on)
        if plan_on:
            self._eta_plan_lbl.setText(_html("PLAN", plan_left))
        if queue_on:
            self._eta_queue_lbl.setText(_html("QUEUE", queue_left))
        self.eta_panel.setVisible(plan_on or queue_on)

    # ── End ETA estimation ──────────────────────────────────────────────────────

    def on_disconnected(self) -> None:
        for b in (self.btn_q_start, self.btn_q_pause, self.btn_q_resume,
                  self.btn_q_skip, self.btn_q_stop_queue, self.btn_q_abort):
            b.setEnabled(False)
        self.btn_add.setEnabled(False)
        self.btn_add.setToolTip("Waiting for RE Manager to load plans…")
        self._running_banner.setVisible(False)

    def _on_loop_checkbox(self, checked: bool) -> None:
        self.spin_loop.setEnabled(checked)
        if not checked:
            self._on_loop_unchecked()
        else:
            self._on_loop_enabled()
        self._update_loop_ui()

    def _on_loop_enabled(self) -> None:
        """Enable server-side loop mode."""
        if not self.worker:
            return
        self._server_loop_cycle_size = self._loop_queued_runs()
        self._loop_started_uids.clear()
        self._loop_stopped_uids.clear()
        self._server_loop_n_cycles   = self.spin_loop.value()
        self._server_loop_history_start = self._current_history_count
        self._loop_patched_uids.clear()
        ok, msg = self.worker.queue_mode_set({"loop": True})
        if not ok:
            self._log(f"✗ Loop: {msg}")
            self.chk_loop.blockSignals(True)
            self.chk_loop.setChecked(False)
            self.spin_loop.setEnabled(False)
            self.chk_loop.blockSignals(False)
            return
        self._server_loop_active = True
        n = self._server_loop_n_cycles
        lbl = "∞" if n == 0 else str(n)
        self._log(f"Loop enabled — {lbl} cycles, {self._server_loop_cycle_size} plans/cycle")

    def _on_loop_unchecked(self) -> None:
        """Disable server-side loop mode."""
        if self.worker and self._server_loop_active:
            ok, msg = self.worker.queue_mode_set({"loop": False})
            if not ok:
                self._log(f"✗ Loop off: {msg}")
        self._clear_loop_state()

    def _clear_loop_state(self) -> None:
        self._server_loop_active     = False
        self._server_loop_cycle_size = 0
        self._server_loop_n_cycles   = 0
        self._server_loop_history_start = 0
        self._loop_started_uids.clear()
        self._loop_stopped_uids.clear()
        self._loop_patched_uids.clear()
        self._loop_mode_lost_warned  = False

    def _on_spin_loop_changed(self, n: int) -> None:
        if self.chk_loop.isChecked():
            self._server_loop_n_cycles = n

    def _on_skip_clicked(self) -> None:
        """Set the skip flag then signal main.py to call re_stop()."""
        self._skip_requested = True
        self.skip_requested.emit()

    def _on_ignore_failures_changed(self, checked: bool) -> None:
        if not self.worker:
            return
        ok, msg = self.worker.queue_mode_set({"ignore_failures": checked})
        if ok:
            state = "enabled" if checked else "disabled"
            self._log(f"Ignore failures {state}")
        else:
            self._log(f"✗ Ignore failures: {msg}")
            self.chk_ignore_failures.blockSignals(True)
            self.chk_ignore_failures.setChecked(not checked)
            self.chk_ignore_failures.blockSignals(False)

    def _update_loop_ui(self) -> None:
        """Sync loop controls and drag state to current loop state."""
        from qtpy.QtWidgets import QAbstractItemView
        if self._server_loop_active:
            self.queue_compact.setDragDropMode(QAbstractItemView.DragDropMode.NoDragDrop)
        else:
            self.queue_compact.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._loop_drag_lbl.setVisible(self._server_loop_active)
        # Update iteration label
        if self._server_loop_active and self._server_loop_cycle_size > 0:
            done = self._loop_done()
            cur  = done // self._server_loop_cycle_size + 1
            n    = self._server_loop_n_cycles
            if n == 0:
                self._loop_iter_lbl.setText(f"(cycle {cur}/∞)")
            else:
                cur = min(cur, n)
                self._loop_iter_lbl.setText(f"(cycle {cur}/{n})")
        else:
            self._loop_iter_lbl.setText("")

    def on_queue_started(self, history_count: int, total_items: int) -> None:
        """Called by main.py when queue is successfully started."""
        self._history_count_at_loop_start    = history_count
        self._server_loop_history_start      = history_count
        # Start/Resume of a loop that was only interrupted (Stop Queue, Abort, Skip's
        # auto-restart, a failed plan) keeps counting; a fresh loop starts at zero because
        # enabling the loop (or ending it) already cleared the counts.
        self._loop_patched_uids.clear()
        self._update_progress_bars()

    # ── Public setters ─────────────────────────────────────────────────────────

    def is_ready_to_run(self) -> tuple:
        """Return (ok: bool, reason: str). ok is False if prerequisites are missing."""
        if not self._active_exp_path:
            return False, "No active experiment — create or open one first."
        if not self._sample_name:
            return False, "Sample name is required before starting the queue.\n\nEnter a sample name in the Experiments tab."
        return True, ""

    def set_plans(self, plans: dict):
        self._plans = plans
        ready = bool(plans)
        self.btn_add.setEnabled(ready)
        self.btn_add.setToolTip("" if ready else "Waiting for RE Manager to load plans…")

    def set_devices(self, devices: dict):
        self._devices = devices

    def get_ai_context(self) -> dict:
        return {
            "profile_name":    self._active_profile,
            "exp_path":        self._active_exp_path,
            "exp_name":        self.exp_name_label.text(),
            "current_sample":  self.sample_name_edit.text().strip(),
            "plans":           dict(self._plans),
            "devices":         dict(self._devices),
            "queue_items":     list(self._current_queue_items),
        }

    def open_ai_plan_dialog(self, plan_name: str, kwargs: dict):
        """Open PlanDialog pre-populated with an AI-suggested plan."""
        if not self.worker or not self._plans:
            return
        item = {"name": plan_name, "args": [], "kwargs": dict(kwargs or {}), "item_type": "plan"}
        dlg = PlanDialog(self._plans, self._devices, item=item, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_item:
            queued = self._inject_metadata(dlg.result_item)
            ok, result = self.worker.add_item(queued)
            if ok:
                self._needs_renumber = True
                self._log("✓ AI plan: queued")
            else:
                self._log(f"✗ AI plan: {result}")

    # ── Sample management ──────────────────────────────────────────────────────

    def _on_sample_name_commit(self):
        name = self.sample_name_edit.text().strip()
        if not name or name == self._sample_name:
            return
        # Commit _sample_name BEFORE any QMessageBox so that if the dialog's
        # nested event loop processes a pending "Add Plan" click, _inject_metadata
        # already sees the correct sample name.
        old_name = self._sample_name
        self._sample_name = name
        if self._active_exp_path:
            safe = re.sub(r"[^\w\-]", "_", name)
            sample_dir = Path(self._active_exp_path) / safe
            if sample_dir.exists():
                r = QMessageBox.question(
                    self, "Sample Exists",
                    f"A folder for sample '{safe}' already exists in this experiment.\nUse it anyway?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if r != QMessageBox.StandardButton.Yes:
                    self._sample_name = old_name
                    self.sample_name_edit.setText(old_name)
                    return
        self._log(f"✓ Sample: {name}")
        self._offer_queue_sample_update(old_name, name)

    def _offer_queue_sample_update(self, old_name: str, new_name: str):
        """Ask whether to patch sample_name in already-queued plans."""
        if not self.worker:
            return
        items_to_update = []
        for i in range(self.queue_compact.count()):
            item = self.queue_compact.item(i).data(Qt.ItemDataRole.UserRole + 1)
            if not item:
                continue
            md = item.get("kwargs", {}).get("md")
            if not isinstance(md, dict):
                continue
            # Include plans that either have a different sample_name or none at all
            if md.get("sample_name", "") != new_name:
                items_to_update.append(item)
        if not items_to_update:
            return
        n = len(items_to_update)
        if old_name:
            body = (f"{n} plan(s) in the queue use sample '{old_name}' or have no "
                    f"sample name.\nUpdate them all to '{new_name}'?")
        else:
            body = (f"{n} plan(s) in the queue have no sample name.\n"
                    f"Set sample_name='{new_name}' on them now?")
        r = QMessageBox.question(
            self, "Update Queued Plans",
            body,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if r != QMessageBox.StandardButton.Yes:
            return
        updated = 0
        for item in items_to_update:
            patched = json.loads(json.dumps(item))
            patched["kwargs"]["md"]["sample_name"] = new_name
            ok, _ = self.worker.update_item(patched)
            if ok:
                updated += 1
        self._log(f"✓ Updated sample_name in {updated}/{n} queued plan(s)")

    def _on_scan_log_file_changed(self, path: str):
        """fileChanged fires when scans_log.json is modified (not just created)."""
        if Path(path).exists():
            self._fs_watcher.addPath(path)

    def _on_sample_desc_commit(self):
        self._sample_description = self.sample_desc_edit.text().strip()

    def _clear_sample(self):
        self._sample_name = ""
        self._sample_description = ""
        self.sample_name_edit.clear()
        self.sample_desc_edit.clear()

    # ── Experiment management ──────────────────────────────────────────────────

    def new_experiment(self):
        from .connection_settings import get_active_profile
        profile          = get_active_profile(self._settings)
        remote_data_root = profile.get("remote_data_root", "").strip()
        local_data_root  = profile.get("local_data_root", "").strip()

        dlg = _NewExperimentDialog(
            remote_data_root=remote_data_root,
            local_data_root=local_data_root,
            settings=self._settings,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        # ── Open existing run (From ESAF → selected from list) ────────────────
        if dlg.open_existing_path:
            self._open_experiment_at(dlg.open_existing_path)
            return

        # ── Create new run ─────────────────────────────────────────────────────
        name           = dlg.experiment_name
        parent_dir     = dlg.local_parent_dir
        remote_exp_dir = dlg.remote_exp_dir
        esaf_info      = dlg.esaf_info

        ts        = datetime.now()
        sanitized = re.sub(r"[^\w\-]", "_", name)
        exp_dir   = Path(parent_dir) / sanitized
        if exp_dir.exists():
            suffix = 2
            while (Path(parent_dir) / f"{sanitized}_{suffix}").exists():
                suffix += 1
            exp_dir = Path(parent_dir) / f"{sanitized}_{suffix}"
        runs_dir = exp_dir / "runs"
        try:
            runs_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            QMessageBox.critical(
                self, "Error", f"Could not create experiment folder:\n{e}")
            return

        exp_info = {
            "name":           name,
            "created":        ts.isoformat(),
            "description":    "",
            "remote_exp_dir": remote_exp_dir,
        }
        if esaf_info:
            exp_info["esaf"] = esaf_info
        (exp_dir / "experiment.json").write_text(json.dumps(exp_info, indent=2))
        if esaf_info:
            (exp_dir / ESAF_INFO_FILE).write_text(
                json.dumps({"esaf": esaf_info, "doi": ""}, indent=2)
            )

        active_info = {
            "name":           name,
            "path":           str(exp_dir),
            "created":        ts.isoformat(),
            "remote_exp_dir": remote_exp_dir,
        }
        if esaf_info:
            active_info["esaf"] = esaf_info
        self._write_active_experiment(active_info)
        self._set_active_experiment(str(exp_dir), active_info)
        if self.worker:
            self.worker.reset_scan_id()
        self._clear_sample()
        self.experiment_changed.emit(str(runs_dir))
        self._exp_end_time = self._compute_exp_end_time()

    def open_experiment(self):
        path = QFileDialog.getExistingDirectory(self, "Open Experiment Folder")
        if not path:
            return
        self._open_experiment_at(path)

    def _open_experiment_at(self, path: str):
        """Open an experiment folder by absolute path (shared by open_experiment and new_experiment)."""
        exp_json = Path(path) / "experiment.json"
        if not exp_json.exists():
            QMessageBox.warning(
                self, "Invalid Folder",
                "Selected folder does not contain experiment.json.")
            return
        try:
            info = json.loads(exp_json.read_text())
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Could not read experiment.json:\n{e}")
            return

        active_info = {
            "name":           info.get("name", Path(path).name),
            "path":           path,
            "created":        info.get("created", ""),
            "remote_exp_dir": info.get("remote_exp_dir", ""),
        }
        if info.get("esaf"):
            active_info["esaf"] = info["esaf"]
        self._write_active_experiment(active_info)
        self._set_active_experiment(path, active_info)
        self._clear_sample()
        runs_dir = Path(path) / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        self.experiment_changed.emit(str(runs_dir))

    def prompt_experiment_on_startup(self):
        """Show the startup experiment picker.  Called once after the main window shows."""
        recent = self.get_recent_experiments(12)
        dlg = _StartupExperimentDialog(recent, parent=self.window())
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.action is None:
            return
        if dlg.action == "new":
            self.new_experiment()
        elif dlg.action == "open":
            self.open_experiment()
        elif isinstance(dlg.action, tuple):
            path, info = dlg.action
            self.load_experiment(path, info)

    def load_experiment(self, path: str, info: dict = None):
        """Public entry point called from File → Recent Experiments menu."""
        if not Path(path).exists():
            QMessageBox.warning(self, "Not Found",
                                f"Experiment folder not found:\n{path}")
            return
        if info is None:
            exp_json = Path(path) / "experiment.json"
            try:
                info = json.loads(exp_json.read_text())
            except Exception:
                info = {"name": Path(path).name, "path": path, "created": ""}

        active_info = {
            "name":           info.get("name", Path(path).name),
            "path":           path,
            "created":        info.get("created", ""),
            "remote_exp_dir": info.get("remote_exp_dir", ""),
        }
        self._write_active_experiment(active_info)
        self._set_active_experiment(path, active_info)
        self._clear_sample()
        runs_dir = Path(path) / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        self.experiment_changed.emit(str(runs_dir))

    def get_recent_experiments(self, limit: int = 12) -> list:
        """Return list of (path, info) tuples, most-recent first.

        Merges the explicit tracking file (all created/opened experiments,
        any location) with a scan of EXPERIMENTS_DIR (backward compat for
        experiments that existed before tracking was introduced).
        """
        seen: set  = set()
        merged: list = []   # (sort_key, path, info)

        # Tracked list — experiments created/opened from anywhere on this computer
        for entry in _load_recent_list():
            path = entry.get("path", "")
            if not path or not Path(path).exists():
                continue
            info = {k: v for k, v in entry.items() if k != "path"}
            seen.add(path)
            merged.append((entry.get("created", ""), path, info))

        # Scan EXPERIMENTS_DIR — picks up experiments created before tracking
        exps_dir = Path(EXPERIMENTS_DIR)
        if exps_dir.exists():
            for d in exps_dir.iterdir():
                if not d.is_dir() or str(d) in seen:
                    continue
                exp_json = d / "experiment.json"
                if not exp_json.exists():
                    continue
                try:
                    info = json.loads(exp_json.read_text())
                    merged.append((info.get("created", ""), str(d), info))
                    seen.add(str(d))
                except Exception:
                    pass

        merged.sort(key=lambda x: x[0], reverse=True)
        return [(path, info) for _, path, info in merged[:limit]]

    # ── HDF5 export ────────────────────────────────────────────────────────────

    def _export_hdf5(self):
        if not H5PY_AVAILABLE:
            QMessageBox.warning(self, "h5py Missing",
                                "Install h5py first:\n  pip install h5py")
            return
        if not self._active_exp_path:
            QMessageBox.warning(self, "No Experiment",
                                "Open or create an experiment first.")
            return

        from .connection_settings import get_active_profile
        profile = get_active_profile(self._settings)
        db      = profile.get("mongo_db", "").strip()
        host    = profile.get("mongo_host", "") or "localhost"
        port    = int(profile.get("mongo_port", 27017))

        log_file = Path(self._active_exp_path) / "plans_log.jsonl"
        if not log_file.exists():
            QMessageBox.warning(self, "No Data",
                                "No plan log found for this experiment.")
            return

        entries: list = []
        try:
            with open(log_file) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            entries.append(json.loads(line))
                        except Exception:
                            pass
        except Exception as e:
            QMessageBox.critical(self, "Read Error", str(e))
            return

        next_n = 1
        for e in entries:
            if e.get("scan_num") is None:
                e["scan_num"] = next_n
            next_n = max(next_n, e.get("scan_num", 0)) + 1

        exp_name     = self.exp_name_label.text()
        default_path = str(Path(self._active_exp_path) / f"{exp_name}.h5")
        path, _      = QFileDialog.getSaveFileName(
            self, "Export Experiment to HDF5", default_path,
            "HDF5 Files (*.h5 *.hdf5)"
        )
        if not path:
            return

        if self._hdf5_exporter and self._hdf5_exporter.isRunning():
            QMessageBox.warning(self, "Busy", "An export is already in progress.")
            return

        self._btn_export_h5.setEnabled(False)

        if db:
            self._log(f"Exporting {len(entries)} scans to HDF5 via MongoDB…")
            self._hdf5_exporter = _MongoHDF5Exporter(
                host, port, db, self._active_exp_path, entries, path, parent=self
            )
            self._hdf5_exporter.progress.connect(
                lambda done, total: self._log(f"  Exporting… {done}/{total}")
            )
            self._hdf5_exporter.done.connect(self._on_hdf5_done)
            self._hdf5_exporter.error.connect(self._on_hdf5_error)
            self._hdf5_exporter.start()
        else:
            runs_dir   = Path(self._active_exp_path) / "runs"
            jsonl_files = list(runs_dir.glob("*.jsonl")) if runs_dir.exists() else []
            if not jsonl_files:
                self._btn_export_h5.setEnabled(True)
                QMessageBox.information(
                    self, "No Run Files",
                    f"No MongoDB configured and no JSONL run files found in\n"
                    f"{runs_dir}.\n\nRun at least one scan first."
                )
                return
            self._log(f"Exporting {len(entries)} scans to HDF5 via JSONL files…")
            self._hdf5_exporter = _JSONLHDFExporter(
                self._active_exp_path, entries, path, parent=self
            )
            self._hdf5_exporter.progress.connect(
                lambda done, total: self._log(f"  Exporting… {done}/{total}")
            )
            self._hdf5_exporter.done.connect(self._on_hdf5_done)
            self._hdf5_exporter.error.connect(self._on_hdf5_error)
            self._hdf5_exporter.start()

    def _on_hdf5_done(self, path: str):
        self._btn_export_h5.setEnabled(True)
        n = len(self.plan_log_list)
        self._log(f"✓ Exported → {Path(path).name}")
        QMessageBox.information(self, "Export Complete", f"Saved to:\n{path}")

    def _on_hdf5_error(self, msg: str):
        self._btn_export_h5.setEnabled(True)
        self._log(f"✗ HDF5 export failed: {msg}")
        QMessageBox.critical(self, "Export Failed", msg)

    def _generate_report(self):
        if not self._active_exp_path:
            return
        try:
            path = generate_report(self._active_exp_path, self._active_profile)
            self._log(f"✓ Report saved → {Path(path).name}")
        except Exception as exc:
            QMessageBox.critical(self, "Report Error", str(exc))

    def _write_active_experiment(self, info: dict):
        active_file = Path(ACTIVE_EXPERIMENT_FILE)
        active_file.parent.mkdir(parents=True, exist_ok=True)
        # Store per-profile so switching profiles restores the correct experiment.
        try:
            existing = json.loads(active_file.read_text()) if active_file.exists() else {}
        except Exception:
            existing = {}
        # Migrate legacy flat format (single dict with "path" key) on first write.
        if "path" in existing:
            existing = {}
        profile_key = self._active_profile or "__default__"
        existing[profile_key] = info
        active_file.write_text(json.dumps(existing, indent=2))

    def _compute_exp_end_time(self) -> float:
        if not self._exp_created_at:
            return 0.0
        exps_dir = Path(EXPERIMENTS_DIR)
        if not exps_dir.exists():
            return 0.0
        # Only meaningful when the active experiment lives inside EXPERIMENTS_DIR.
        # NFS-mounted or external paths have no "next local experiment" relationship.
        try:
            Path(self._active_exp_path).relative_to(exps_dir)
        except ValueError:
            return 0.0
        next_t = float("inf")
        for d in exps_dir.iterdir():
            if not d.is_dir() or Path(d) == Path(self._active_exp_path):
                continue
            exp_json = d / "experiment.json"
            if not exp_json.exists():
                continue
            try:
                info = json.loads(exp_json.read_text())
                ct = datetime.fromisoformat(info.get("created", "")).timestamp()
                if ct > self._exp_created_at and ct < next_t:
                    next_t = ct
            except Exception:
                pass
        return next_t if next_t != float("inf") else 0.0

    def _set_active_experiment(self, path: str, info: dict):
        _add_to_recent_list(path, info)
        if self._fs_watcher.directories():
            self._fs_watcher.removePaths(self._fs_watcher.directories())
        if self._fs_watcher.files():
            self._fs_watcher.removePaths(self._fs_watcher.files())
        self._fs_watcher.addPath(path)
        self._exp_health_timer.start()
        self._exp_deleted_warning.setVisible(False)
        self._active_exp_path = path
        self._btn_report.setEnabled(True)
        self._open_console_log(path)
        self._needs_renumber  = True   # re-number pending queue items from last_completed+1
        self._remote_exp_dir  = info.get("remote_exp_dir", "")
        self._esaf_info       = info.get("esaf", {})
        # Fallback: infer esaf_id from the folder path when experiment.json
        # predates the ESAF metadata feature (e.g. ".../ESAF-300747_date/name")
        if not self._esaf_info:
            self._esaf_info = _esaf_id_from_path(path)
        # ── DOI: load persisted value, update chip, start polling if needed ──
        self._stop_doi_polling()
        self._doi_value = ""
        if self._esaf_info:
            saved      = self._load_esaf_info_json()
            self._doi_value = (saved.get("doi") or "").strip()
            # Clean skip-fields out of the saved record so they're removed on next write
            saved_esaf = _clean_esaf_record(saved.get("esaf") or {})
            # Merge: experiment.json/path-detected fields fill gaps; server-fetched
            # (saved_esaf) wins on conflicts since it is more authoritative.
            merged = {**self._esaf_info, **saved_esaf}
            self._esaf_info = merged
            # Rewrite whenever the cleaned result differs from what's on disk
            # (catches raw_json removal, new fields from experiment.json, missing file)
            if merged != (saved.get("esaf") or {}):
                self._save_esaf_info_json({"esaf": merged, "doi": self._doi_value})
        self._update_doi_chip()
        # Poll when DOI is unknown OR the stored record is thin (< 5 keys means we
        # only have path-detected or old partial data — a fresh server fetch will
        # fill in title, PI, dates, status, etc.)
        if self._esaf_info and (not self._doi_value or len(self._esaf_info) < 5):
            self._start_doi_polling()
        self._logged_uids          = set()
        self._start_doc_cache      = {}
        self._shown_error_uids     = set()  # reset so old errors don't re-appear
        self._suppressed_uids      = set()   # suppressions are per-experiment
        self._foreign_run_warned_uid = ""
        self._foreign_plan_msg_shown = False
        # Only show error dialogs for plans that finish AFTER this moment.
        # Plans already in RE Manager history when we connect (including those
        # that ran on another machine) are silently ignored.
        self._error_dialog_after = datetime.now().timestamp()
        created = info.get("created", "")
        try:
            self._exp_created_at = datetime.fromisoformat(created).timestamp()
        except Exception:
            self._exp_created_at = 0.0
        self._exp_end_time = self._compute_exp_end_time()
        # Scan counter belongs to the experiment: a new (empty) experiment starts at 1.
        # _load_plan_log returns early when plans_log.jsonl doesn't exist yet, so
        # without this the previous experiment's counter leaked into the new one.
        self._next_scan_num = max(_next_scan_num_for(path) - 1,
                                  _read_scan_num_json(path)) + 1
        self._running_scan_num = 0

        name = info.get("name", Path(path).name)
        self.exp_name_label.setText(name)
        self.exp_path_label.setText(path)
        if self._remote_exp_dir:
            self.exp_remote_label.setText(f"Remote: {self._remote_exp_dir}")
        else:
            self.exp_remote_label.setText("")
        self.exp_date_label.setText(f"Created: {created[:10]}" if created else "")
        self._load_plan_log(path)
        self._apply_re_history_range()
        QTimer.singleShot(0, self._offer_queue_exp_update)

    def queued_sample_mismatches(self) -> list:
        """[(item, queued_sample_name)] for queued scan plans whose sample_name/description
        differs from the sample currently entered in the Experiments tab."""
        cur_n = (self._sample_name or "").strip()
        cur_d = (self._sample_description or "").strip()
        out = []
        for it in list(self._current_queue_items):
            if it.get("item_type", "plan") != "plan":
                continue
            kw = it.get("kwargs") or {}
            md = kw.get("md")
            if not isinstance(md, dict) or _is_motion_only(it.get("name", ""), kw):
                continue
            qn = (md.get("sample_name") or "").strip()
            qd = (md.get("sample_description") or "").strip()
            if qn != cur_n or qd != cur_d:
                out.append((it, qn))
        return out

    def apply_current_sample_to_queue(self, mism: list):
        import copy as _copy
        n = 0
        for it, _ in mism:
            patched = _copy.deepcopy(it)
            md = patched["kwargs"]["md"]
            for k, v in (("sample_name", self._sample_name), ("sample_description", self._sample_description)):
                if v:
                    md[k] = v
                else:
                    md.pop(k, None)
            ok, _m = self.worker.update_item(patched)
            n += bool(ok)
        self._log(f"✓ Set current sample on {n}/{len(mism)} queued plan(s)")

    @staticmethod
    def format_sample_mismatch(mism: list, current: str) -> str:
        names = sorted({(n or "(none)") for _, n in mism})
        return (f"{len(mism)} queued plan(s) carry a different sample than the one now "
                f"entered ('{current or '(none)'}'):  " + ", ".join(f"'{n}'" for n in names[:6])
                + ("…" if len(names) > 6 else ""))

    def _offer_queue_exp_update(self):
        """After switching experiments, offer to move already-queued plans of another
        experiment to the active one (exp_dir, remote_exp_dir, ESAF/DOI metadata)."""
        if not self.worker or not self._active_exp_path:
            return
        foreign = [it for it in list(self._current_queue_items)
                   if it.get("item_type", "plan") == "plan"
                   and ((it.get("kwargs") or {}).get("md") or {}).get("exp_dir")
                   and not _same_experiment(((it.get("kwargs") or {}).get("md") or {})["exp_dir"],
                                            self._active_exp_path)]
        if not foreign:
            return
        other = Path(foreign[0]["kwargs"]["md"]["exp_dir"]).name
        box = QMessageBox(self)
        box.setWindowTitle("Queued plans from another experiment")
        box.setText(
            f"{len(foreign)} plan(s) in the queue belong to another experiment "
            f"('{other}'); they would save their data there.\n\n"
            f"Move them to the active experiment '{Path(self._active_exp_path).name}'?\n"
            "(exp_dir, remote_exp_dir and ESAF metadata are replaced; scan numbers are renumbered. "
            "The sample metadata is NOT changed.)"
            + (("\n\n⚠ " + self.format_sample_mismatch(sm, self._sample_name)) if (sm := self.queued_sample_mismatches()) else ""))
        b_yes = box.addButton("Move to active experiment", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Keep as is", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is not b_yes:
            return
        import copy as _copy
        auto = self._build_metadata()
        exp_keys = ("exp_dir", "remote_exp_dir", "esaf_id", "pi_name", "pi_institution",
                    "proposal_id", "esaf_start_date", "esaf_end_date", "doi",
                    "esaf_title", "esaf_beamline", "esaf_technique")
        n_ok = 0
        for it in foreign:
            patched = _copy.deepcopy(it)
            md = patched["kwargs"]["md"]
            for k in exp_keys:
                md.pop(k, None)
            md.update({k: auto[k] for k in exp_keys if k in auto})
            ok, _ = self.worker.update_item(patched)
            n_ok += bool(ok)
        self._log(f"✓ Moved {n_ok}/{len(foreign)} queued plan(s) to the active experiment")
        # renumber from a fresh queue snapshot (a stale one would write the old exp_dir back)
        self._needs_renumber = False
        QTimer.singleShot(2000, self._renumber_queue)

    def _on_exp_dir_changed(self, _changed_path: str):
        """Called by QFileSystemWatcher when the experiment directory changes.
        Debounce into the background health check — never calls os.stat() here."""
        if not self._active_exp_path:
            return
        # Restart the debounce timer; the actual stat runs in a background thread.
        self._watcher_debounce.start()

    def _check_exp_dir_health(self):
        """Periodic NFS fallback: stat the experiment dir in a background thread
        to avoid blocking the Qt event loop on slow or stale NFS mounts."""
        path = self._active_exp_path
        if not path:
            return

        def _stat_worker():
            try:
                os.stat(path)
                lost, nfs = False, False
            except OSError as exc:
                lost = True
                nfs = getattr(exc, "errno", None) in (
                    errno.ESTALE, errno.EIO, errno.ENOTCONN, errno.ENOENT)
            QTimer.singleShot(0, lambda: self._on_health_result(path, lost, nfs))

        threading.Thread(target=_stat_worker, daemon=True).start()

    def _on_health_result(self, path: str, lost: bool, nfs: bool):
        """Delivered back on the main thread after the background stat completes."""
        if path != self._active_exp_path:
            return  # experiment changed while stat was in flight
        if lost:
            self._handle_exp_dir_lost(nfs=nfs)

    def _handle_exp_dir_lost(self, nfs: bool):
        """Clear active experiment state and notify the user."""
        if not self._active_exp_path:
            return  # already handled (guard against double-fire)

        lost_path = self._active_exp_path
        scan_running = self._re_state == "running"

        # Stop watching and health-checking immediately
        self._watcher_debounce.stop()
        if self._fs_watcher.directories():
            self._fs_watcher.removePaths(self._fs_watcher.directories())
        self._exp_health_timer.stop()

        # Pause the scan before showing the dialog
        if scan_running:
            self.pause_requested.emit()

        self._close_console_log()

        # Clear all active-experiment state
        self._active_exp_path = ""
        self._remote_exp_dir  = ""
        self._esaf_info       = {}
        self._logged_uids     = set()
        self._suppressed_uids = set()
        self._stop_doi_polling()
        self._doi_value = ""
        self._update_doi_chip()
        self.exp_name_label.setText("—")
        self.exp_path_label.setText("")
        self.exp_remote_label.setText("")
        self.exp_date_label.setText("")
        self.plan_log_list.clear()
        self._btn_report.setEnabled(False)
        self.experiment_changed.emit("")

        # Build the dialog message
        if nfs:
            reason = (
                "The experiment folder is no longer accessible.\n"
                "The NFS server may have disconnected or the mount became stale.\n\n"
                f"Path:  {lost_path}"
            )
        else:
            reason = (
                "The experiment folder was deleted externally.\n\n"
                f"Path:  {lost_path}"
            )

        if scan_running:
            msg = (
                f"{reason}\n\n"
                "The running scan has been paused.\n"
                "Please resolve the issue, open or recreate the experiment folder,\n"
                "and then resume the scan manually."
            )
            QMessageBox.warning(self, "Experiment Folder Lost — Scan Paused", msg)
        else:
            QMessageBox.information(self, "Experiment Folder Lost", reason)

    def _load_active_experiment(self):
        active_file = Path(ACTIVE_EXPERIMENT_FILE)
        if not active_file.exists():
            return
        try:
            data = json.loads(active_file.read_text())
            # Legacy flat format (single dict with "path" key) — treat as __default__
            if "path" in data:
                info = data
            else:
                profile_key = self._active_profile or "__default__"
                info = data.get(profile_key) or {}
            path = info.get("path", "")
            if path and Path(path).exists():
                self._set_active_experiment(path, info)
        except Exception:
            pass

    # ── Plan log ───────────────────────────────────────────────────────────────

    @staticmethod
    def _plan_summary(name: str, kwargs: dict, args: list = None, spec: dict = None) -> str:
        from .plan_summary import plan_summary
        return plan_summary(name, kwargs, args, spec)

    def _entry_belongs_here(self, entry: dict) -> bool:
        """True when this entry's timestamp falls within the experiment's lifetime."""
        ts_str = entry.get("timestamp", "")
        try:
            ts = datetime.fromisoformat(ts_str).timestamp()
            if self._exp_created_at and ts < self._exp_created_at:
                return False
            if self._exp_end_time and ts >= self._exp_end_time:
                return False
            return True
        except Exception:
            return True

    def _filter_plan_log(self, text: str):
        q = text.strip().lower()
        for i in range(self.plan_log_list.count()):
            item = self.plan_log_list.item(i)
            item.setHidden(bool(q and q not in item.text().lower()))

    def _trigger_scan_log_fetch(self):
        """Start an SFTP fetch of scans_log.json from the remote exp directory.

        Falls back to reading a local scans_log.json (NFS case) when no remote_exp_dir
        is configured.  Silent no-op when there is no worker or no active experiment.
        """
        if not self._active_exp_path or not self.worker:
            return
        self._scan_log_exp = self._active_exp_path  # guard for late-arriving responses
        if self._remote_exp_dir:
            remote_path = self._remote_exp_dir.rstrip("/") + "/scans_log.json"
            self.worker.fetch_scan_log(remote_path)
        else:
            # NFS / local case: scans_log.json written by RE at local exp path
            local_sl = Path(self._active_exp_path) / "scans_log.json"
            if local_sl.exists():
                try:
                    self._on_scan_log_fetched(local_sl.read_bytes())
                except Exception:
                    pass

    def _on_scan_log_fetched(self, data: bytes):
        """Handle raw bytes of scans_log.json received from the RE machine."""
        if self._scan_log_exp != self._active_exp_path:
            return   # experiment switched while fetch was in flight
        try:
            entries = json.loads(data.decode("utf-8"))
            if not isinstance(entries, list):
                return
        except Exception:
            return
        self._populate_plan_log_from_scan_log(entries)

    def _on_scan_log_error(self, _msg: str):
        """SFTP fetch failed — plan_log_list already shows plans_log.jsonl, nothing to do."""
        pass

    def _populate_plan_log_from_scan_log(self, entries: list):
        """Repopulate the Plan Log list from scans_log.json entries."""
        try:
            entries = sorted(entries, key=lambda e: e.get("start_time", 0))
        except Exception:
            pass

        # Forward pass: assign scan numbers oldest→newest so #1 = first scan.
        scan_counter = 1
        for entry in entries:
            uid = entry.get("uid", "")
            if uid and uid in self._suppressed_uids:
                entry["_scan_num"] = None
                continue
            motion = _is_motion_only(entry.get("plan_name", "?"), {})
            if motion:
                entry["_scan_num"] = None
            else:
                entry["_scan_num"] = scan_counter
                scan_counter += 1

        self.plan_log_list.clear()
        for entry in reversed(entries):
            uid = entry.get("uid", "")
            if uid and uid in self._suppressed_uids:
                continue
            name        = entry.get("plan_name", "?")
            exit_status = entry.get("exit_status", "")
            ok          = exit_status in ("completed", "success")
            aborted     = exit_status == "aborted"
            motion      = _is_motion_only(name, {})
            icon        = "✓" if ok else ("⊘" if aborted else ("✗" if exit_status else "?"))
            color       = (_NEUTRAL_COLOR if motion
                           else (SUCCESS if ok else (WARNING if aborted else DANGER)))

            start_time = entry.get("start_time", 0)
            t_str = (datetime.fromtimestamp(start_time).strftime("%H:%M:%S")
                     if start_time else "?")

            dur     = entry.get("duration_s")
            dur_str = f"  ({dur:.1f}s)" if dur is not None else ""

            scan_num = entry.get("_scan_num")
            prefix   = f"#{scan_num:<3} " if scan_num is not None else "     "

            motors    = entry.get("motors", []) or []
            detectors = entry.get("detectors", []) or []
            num_ev    = entry.get("num_events", 0) or 0
            sample    = entry.get("sample_name", "") or ""
            parts = []
            if sample:
                parts.append(sample)
            if motors:
                parts.append(", ".join(str(m) for m in motors[:2]))
            if detectors:
                parts.append(", ".join(str(d) for d in detectors[:2]))
            if num_ev:
                parts.append(f"{num_ev}pts")
            summary = f"  [{', '.join(parts)}]" if parts else ""

            li = QListWidgetItem(f"{prefix}{icon}  {t_str}  {name}{summary}{dur_str}")
            li.setForeground(QColor(color))
            li.setData(Qt.ItemDataRole.UserRole, {
                "uid":         uid,
                "name":        name,
                "args":        entry.get("plan_args",   []) or [],
                "kwargs":      entry.get("plan_kwargs", {}) or {},
                "exit_status": exit_status,
                "run_uids":    [uid] if uid else [],
                "timestamp":   (datetime.fromtimestamp(start_time).isoformat()
                                if start_time else ""),
                "duration_s":  dur,
                "scan_num":    scan_num,
            })
            self.plan_log_list.addItem(li)

        self._filter_plan_log(self._plan_log_search.text())

    def _suppressed_file(self, exp_path: str) -> Path:
        return Path(exp_path) / "suppressed_uids.json"

    def _load_suppressed_uids(self, exp_path: str) -> None:
        try:
            data = json.loads(self._suppressed_file(exp_path).read_text())
            self._suppressed_uids = set(data) if isinstance(data, list) else set()
        except Exception:
            self._suppressed_uids = set()

    def _save_suppressed_uids(self, exp_path: str) -> None:
        try:
            self._suppressed_file(exp_path).write_text(
                json.dumps(sorted(self._suppressed_uids), indent=2)
            )
        except Exception:
            pass

    def _reconstruct_plans_log_from_runs(self, exp_path: str) -> list:
        """Parse runs/*.jsonl files and build plans_log entries for old experiments."""
        runs_dir = Path(exp_path) / "runs"
        if not runs_dir.is_dir():
            return []
        entries = []
        for jf in sorted(runs_dir.glob("*.jsonl")):
            start_doc = stop_doc = None
            try:
                with open(jf) as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            doc_type, doc = json.loads(line)
                            if doc_type == "start":
                                start_doc = doc
                            elif doc_type == "stop":
                                stop_doc = doc
                        except Exception:
                            continue
            except Exception:
                continue
            if not start_doc:
                continue
            run_uid = start_doc.get("uid", "")
            if not run_uid:
                continue
            md = start_doc.get("md", {}) or {}
            name = start_doc.get("plan_name", "") or md.get("plan_name", "")
            args = start_doc.get("plan_args", []) or []
            kwargs = start_doc.get("plan_kwargs", {}) or {}
            if md:
                kwargs = dict(kwargs)
                kwargs["md"] = md
            t_start = start_doc.get("time", 0)
            t_stop  = stop_doc.get("time", 0) if stop_doc else 0
            exit_status = (stop_doc.get("exit_status", "completed")
                           if stop_doc else "completed")
            ts  = (datetime.fromtimestamp(t_stop or t_start).isoformat()
                   if (t_stop or t_start) else "")
            dur = round(t_stop - t_start, 2) if (t_stop and t_start) else None
            entries.append({
                "timestamp":   ts,
                "uid":         run_uid,
                "run_uids":    [run_uid],
                "name":        name,
                "args":        args,
                "kwargs":      kwargs,
                "exit_status": exit_status,
                "duration_s":  dur,
                "scan_num":    md.get("scan_num"),
            })
        return entries

    def _load_plan_log(self, exp_path: str, auto_select_newest: bool = False):
        log_file = Path(exp_path) / "plans_log.jsonl"
        self.plan_log_list.clear()
        self._logged_uids      = set()
        self._logged_scan_nums = set()
        self._last_history_len = 0  # reset incremental pointer on experiment change
        self._loop_patched_uids.clear()
        # Any UID already in plans_log.jsonl was processed in a prior session;
        # mark it seen so update_history never re-shows its error dialog.
        self._shown_error_uids = set()
        self._load_suppressed_uids(exp_path)   # restore persisted deletions

        # Collect UIDs from all experiments so we don't double-log after switching.
        exps_dir = Path(EXPERIMENTS_DIR)
        if exps_dir.exists():
            for d in exps_dir.iterdir():
                other_log = d / "plans_log.jsonl"
                if other_log.exists():
                    try:
                        with open(other_log) as f:
                            for line in f:
                                line = line.strip()
                                if not line:
                                    continue
                                uid = json.loads(line).get("uid", "")
                                if uid:
                                    self._logged_uids.add(uid)
                    except Exception:
                        pass

        if not log_file.exists():
            reconstructed = self._reconstruct_plans_log_from_runs(exp_path)
            if reconstructed:
                try:
                    with open(log_file, "w") as f:
                        for e in reconstructed:
                            f.write(json.dumps(e) + "\n")
                    self._log(f"✓ Reconstructed plan log from {len(reconstructed)} run file(s)")
                except Exception:
                    pass
            if not log_file.exists():
                return
        try:
            # Read ALL raw entries without timestamp filtering.
            # Deduplicate by uid — a second client may have appended the same
            # entry before our multi-client guard was applied (keep last write).
            all_entries = []
            _seen_uids: set = set()
            with open(log_file) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        uid = entry.get("uid", "")
                        if uid:
                            if uid in _seen_uids:
                                continue   # skip duplicate written by a second client
                            _seen_uids.add(uid)
                            self._logged_uids.add(uid)
                        sn = entry.get("scan_num")
                        if sn is not None:
                            try:
                                self._logged_scan_nums.add(int(sn))
                            except (ValueError, TypeError):
                                pass
                        # Also track run_uids so ZMQ-written entries are deduped
                        # against the history-based fallback in update_history.
                        for ruid in entry.get("run_uids", []):
                            if ruid:
                                self._logged_uids.add(ruid)
                        all_entries.append(entry)
                    except Exception:
                        pass

            # Sort chronologically by timestamp so display and numbering are
            # consistent even when entries were appended out of order.
            def _ts_key(e):
                try:
                    return datetime.fromisoformat(e.get("timestamp", "")).timestamp()
                except Exception:
                    return 0.0
            all_entries.sort(key=_ts_key)

            # Rebuild per-plan average duration cache (last 5 completions each).
            _dur_lists: dict = {}
            for _e in all_entries:
                _n = _e.get("name", "")
                _d = _e.get("duration_s")
                if _n and isinstance(_d, (int, float)) and _d > 0:
                    _dur_lists.setdefault(_n, []).append(float(_d))
            self._plan_duration_cache = {
                _n: sum(_ds[-5:]) / len(_ds[-5:])
                for _n, _ds in _dur_lists.items()
            }

            # Trigger a renumber so queued scan_nums stay in sync after any
            # plan log change (completion, removal, experiment switch, etc.).
            # Use the max of scan_num.json and the actual log — scan_num.json can
            # lag behind if plans were logged via _load_plan_log (not update_history)
            # in a previous session, causing new sessions to re-use numbers.
            if self._active_exp_path:
                _log_max  = _next_scan_num_for(self._active_exp_path) - 1
                _json_max = _read_scan_num_json(self._active_exp_path)
                base = max(_log_max, _json_max)
                if _log_max > _json_max:
                    _write_scan_num_json(self._active_exp_path, _log_max)
            else:
                base = 0
            self._next_scan_num = base + 1
            self._needs_renumber = True

            # Show all entries in the file — no time-window cap.
            entries = all_entries

            for entry in reversed(entries):
                name    = entry.get("name", "?")
                args    = entry.get("args", []) or []
                kwargs  = entry.get("kwargs", {}) or {}
                status  = entry.get("exit_status", "")
                ok      = status in ("completed", "success")
                aborted = status == "aborted"
                motion  = _is_motion_only(name, kwargs)
                icon    = "✓" if ok else ("⊘" if aborted else ("✗" if status else "?"))
                if motion:
                    color = _NEUTRAL_COLOR
                elif ok:
                    color = SUCCESS
                elif aborted:
                    color = WARNING
                else:
                    color = DANGER
                ts       = entry.get("timestamp", "")
                t_str    = ts[11:19] if len(ts) >= 19 else ts[:19]
                dur      = entry.get("duration_s")
                scan_num = entry.get("scan_num")
                summary  = self._plan_summary(name, kwargs, args, self._plans.get(name))
                dur_str  = f"  ({dur:.1f}s)" if dur is not None else ""
                prefix   = f"#{scan_num:<3} " if scan_num is not None else "     "
                li = QListWidgetItem(
                    f"{prefix}{icon}  {t_str}  {name}{summary}{dur_str}")
                li.setForeground(QColor(color))
                li.setData(Qt.ItemDataRole.UserRole, entry)
                self.plan_log_list.addItem(li)
        except Exception:
            pass
        # Always re-apply manually suppressed UIDs so they survive repeated reloads
        self._logged_uids |= self._suppressed_uids
        # All UIDs now in _logged_uids were processed in this or a prior session;
        # never show their error dialogs again.
        self._shown_error_uids = set(self._logged_uids)
        self._filter_plan_log(self._plan_log_search.text())

        if auto_select_newest and self.plan_log_list.count() > 0:
            self.plan_log_list.scrollToTop()

        # The RE history usually arrives before the log is loaded (and its
        # fingerprint then never changes), so repair empty entries here too.
        self._repair_plan_log_from_history(self._all_re_history)

    def _history_item_for_run(self, run_uid: str):
        """Return the RE Manager history item that produced *run_uid*, or None."""
        for it in reversed(self._all_re_history):
            if run_uid in ((it.get("result") or {}).get("run_uids") or []):
                return it
        return None

    def _repair_plan_log_from_history(self, items: list) -> None:
        """Fill in args/kwargs of plan-log entries written without them.

        Entries written from the ZMQ stop doc can end up with empty args/kwargs
        when the start doc beat the poll loop.  The RE Manager history always
        has the full item, so match by run_uid and patch both the list widget
        and plans_log.jsonl.
        """
        if not self._active_exp_path or not items:
            return
        by_run = {}
        for it in items:
            if not (it.get("args") or it.get("kwargs")):
                continue
            for ruid in (it.get("result") or {}).get("run_uids", []) or []:
                by_run[ruid] = it
        if not by_run:
            return
        patched = {}   # entry uid -> (args, kwargs)
        for i in range(self.plan_log_list.count()):
            li = self.plan_log_list.item(i)
            e = li.data(Qt.ItemDataRole.UserRole)
            if not isinstance(e, dict) or e.get("args") or e.get("kwargs"):
                continue
            src = next((by_run[r] for r in e.get("run_uids", []) if r in by_run), None)
            if src is None:
                continue
            e["args"]   = src.get("args", []) or []
            e["kwargs"] = src.get("kwargs", {}) or {}
            li.setData(Qt.ItemDataRole.UserRole, e)
            ts    = e.get("timestamp", "")
            t_str = ts[11:19] if len(ts) >= 19 else ts[:19]
            dur   = e.get("duration_s")
            sn    = e.get("scan_num")
            ok    = e.get("exit_status", "") in ("completed", "success")
            aborted = e.get("exit_status", "") == "aborted"
            icon  = "✓" if ok else ("⊘" if aborted else ("✗" if e.get("exit_status") else "?"))
            li.setText(
                f"{f'#{sn:<3} ' if sn is not None else '     '}{icon}  {t_str}  {e.get('name', '?')}"
                f"{self._plan_summary(e.get('name', '?'), e['kwargs'], e['args'], self._plans.get(e.get('name')))}"
                f"{f'  ({dur:.1f}s)' if dur is not None else ''}"
            )
            patched[e.get("uid", "")] = (e["args"], e["kwargs"])
        if not patched:
            return
        log_file = Path(self._active_exp_path) / "plans_log.jsonl"
        try:
            out = []
            for line in log_file.read_text().splitlines():
                try:
                    d = json.loads(line)
                    if d.get("uid", "") in patched and not (d.get("args") or d.get("kwargs")):
                        d["args"], d["kwargs"] = patched[d["uid"]]
                        line = json.dumps(d)
                except Exception:
                    pass
                out.append(line)
            log_file.write_text("\n".join(out) + "\n")
            self._log(f"✓ Plan Log: restored arguments for {len(patched)} entr"
                      f"{'y' if len(patched) == 1 else 'ies'} from RE history")
        except Exception as exc:
            self._log(f"⚠ Plan Log repair write error: {exc}")

    def _prepend_plan_log_entry(self, entry: dict) -> None:
        """Insert a single new completed-plan entry at the top of the list widget.

        Called immediately after writing the entry to plans_log.jsonl so the
        display updates without re-reading the file (avoids NFS read-after-write
        latency on macOS where the just-written bytes may not yet be visible on a
        subsequent open/read of the same path).
        """
        name     = entry.get("name", "?")
        args     = entry.get("args", []) or []
        kwargs   = entry.get("kwargs", {}) or {}
        status   = entry.get("exit_status", "")
        ok       = status in ("completed", "success")
        aborted  = status == "aborted"
        motion   = _is_motion_only(name, kwargs)
        icon     = "✓" if ok else ("⊘" if aborted else ("✗" if status else "?"))
        if motion:
            color = _NEUTRAL_COLOR
        elif ok:
            color = SUCCESS
        elif aborted:
            color = WARNING
        else:
            color = DANGER
        ts       = entry.get("timestamp", "")
        t_str    = ts[11:19] if len(ts) >= 19 else ts[:19]
        dur      = entry.get("duration_s")
        scan_num = entry.get("scan_num")
        summary  = self._plan_summary(name, kwargs, args, self._plans.get(name))
        dur_str  = f"  ({dur:.1f}s)" if dur is not None else ""
        prefix   = f"#{scan_num:<3} " if scan_num is not None else "     "
        li = QListWidgetItem(f"{prefix}{icon}  {t_str}  {name}{summary}{dur_str}")
        li.setForeground(QColor(color))
        li.setData(Qt.ItemDataRole.UserRole, entry)
        self.plan_log_list.insertItem(0, li)
        # Update duration cache from this new entry.
        dur_val = entry.get("duration_s")
        if name and isinstance(dur_val, (int, float)) and dur_val > 0:
            cached = self._plan_duration_cache.get(name, 0.0)
            self._plan_duration_cache[name] = (cached + dur_val) / 2 if cached else dur_val
        self._filter_plan_log(self._plan_log_search.text())
        self.plan_log_list.scrollToTop()

    # ── Public update slots ────────────────────────────────────────────────────

    def _loop_done(self) -> int:
        """Loop plans finished, counted from ZMQ stop documents (the history count lags)."""
        return len(self._loop_stopped_uids)

    def _loop_queued_runs(self) -> int:
        """Queued items that will open a run (motion-only plans emit no start/stop doc)."""
        return sum(1 for it in self._current_queue_items
                   if not _is_motion_only(it.get("name", ""), it.get("kwargs", {}) or {}))

    def _displayed_scan_num(self, queued_sn):
        """Scan number of the running plan: the one in its start document (the RE side
        replaces a stale queued number, e.g. a loop re-queue) while that run is active,
        otherwise the queued md value."""
        return self._active_run_sn[1] if self._active_run_sn else queued_sn

    def on_scan_start_doc(self, doc: dict) -> None:
        """Cache start-document metadata for Plans Log correlation with stop doc."""
        run_uid = doc.get("uid", "")
        if not run_uid:
            return
        # Correlate with the current running queue item for item_uid and kwargs.
        # update_running_item fires every ~1 s; the ZMQ start doc usually arrives
        # within 1-2 poll ticks so _current_running_item is typically correct.
        running = self._current_running_item or {}
        if self._server_loop_active:
            self._loop_started_uids.add(run_uid)
        try:
            _sn = int(doc.get("scan_num"))
            self._active_run_sn = (run_uid, _sn)
            self._running_scan_num = _sn
        except (TypeError, ValueError):
            self._active_run_sn = None
        self._start_doc_cache[run_uid] = {
            "scan_num":   doc.get("scan_num"),
            "exp_dir":    doc.get("exp_dir", ""),
            # _queue_plan_name is injected by _inject_metadata — always the queue
            # item's registered name.  Fall back to bluesky's plan_name (which can
            # be the inner generator name, e.g. "rel_scan" for "rel_scan_w_time_n_delay")
            # and then to the current running item's name.
            "plan_name":  doc.get("_queue_plan_name") or doc.get("plan_name", running.get("name", "")),
            "time_start": doc.get("time", 0),
            "item_uid":   running.get("item_uid", ""),
            "args":       running.get("args", []),
            "kwargs":     running.get("kwargs", {}),
        }
        if len(self._start_doc_cache) > 50:
            self._start_doc_cache.pop(next(iter(self._start_doc_cache)))

    def on_scan_stop_doc(self, doc: dict) -> None:
        """Write plan to Plans Log immediately from ZMQ stop document.

        queueserver v0.0.25 holds completed plans in an internal staging buffer
        and only commits them to history_get() when the queue is aborted.  This
        handler bypasses that limitation by writing directly to plans_log.jsonl
        as soon as the RunEngine emits its stop document.
        """
        run_uid    = doc.get("run_start", "")
        exit_status = doc.get("exit_status", "")
        self._log(f"[ZMQ stop] run={run_uid[:8] if run_uid else '?'} status={exit_status or '?'}")
        if self._active_run_sn and self._active_run_sn[0] == run_uid:
            self._active_run_sn = None
        if self._server_loop_active and run_uid:
            self._loop_stopped_uids.add(run_uid)
        if not self._active_exp_path:
            return
        if not run_uid or not exit_status:
            return
        if run_uid in self._logged_uids:
            return  # already written

        start_meta = self._start_doc_cache.get(run_uid)
        if start_meta is None:
            # Start doc was missed; try to recover from current running item.
            running = self._current_running_item or {}
            start_meta = {
                "scan_num":  ((running.get("kwargs") or {}).get("md") or {}).get("scan_num"),
                "exp_dir":   ((running.get("kwargs") or {}).get("md") or {}).get("exp_dir", ""),
                "plan_name": running.get("name", ""),
                "time_start": 0,
                "item_uid":  running.get("item_uid", ""),
                "args":      running.get("args", []),
                "kwargs":    running.get("kwargs", {}),
            }

        # The start doc carries no queue-item arguments; they are copied from
        # _current_running_item, which can still be empty when the start doc
        # beats the poll loop.  Fill any gap, preferring the RE Manager history
        # (always complete), then the running item.  If neither has it yet,
        # wait briefly for the history to catch up before writing.
        if not start_meta.get("args") and not start_meta.get("kwargs"):
            hist = self._history_item_for_run(run_uid)
            if hist is not None:
                if hist.get("item_uid") in self._logged_uids:
                    self._logged_uids.add(run_uid)   # update_history already logged it
                    self._start_doc_cache.pop(run_uid, None)
                    self._stop_doc_wait.pop(run_uid, None)
                    return
                start_meta["args"]     = hist.get("args", []) or []
                start_meta["kwargs"]   = hist.get("kwargs", {}) or {}
                start_meta["item_uid"] = hist.get("item_uid", "") or start_meta.get("item_uid", "")
                if hist.get("name"):
                    start_meta["plan_name"] = hist["name"]
            else:
                _run = self._current_running_item or {}
                if (_run.get("name") and _run.get("name") == start_meta.get("plan_name")
                        and _run.get("kwargs")
                        and _run.get("item_uid") not in self._logged_uids):
                    start_meta["args"]     = _run.get("args", [])
                    start_meta["kwargs"]   = _run.get("kwargs", {})
                    start_meta["item_uid"] = start_meta.get("item_uid") or _run.get("item_uid", "")
                elif not _is_motion_only(start_meta.get("plan_name", ""), {}):
                    first = self._stop_doc_wait.setdefault(run_uid, time.monotonic())
                    if time.monotonic() - first < 10.0:
                        from PyQt6.QtCore import QTimer
                        QTimer.singleShot(2500, lambda d=doc: self.on_scan_stop_doc(d))
                        return
                    self._log(f"⚠ Plan Log: no history entry for run {run_uid[:8]} after 10 s — "
                              f"writing without arguments (will be restored from history later)")
            if not start_meta.get("exp_dir"):
                start_meta["exp_dir"] = (start_meta.get("kwargs", {}).get("md") or {}).get("exp_dir", "")

        plan_exp_dir = start_meta.get("exp_dir", "")
        if plan_exp_dir and not _same_experiment(plan_exp_dir, self._active_exp_path):
            self._logged_uids.add(run_uid)
            self._start_doc_cache.pop(run_uid, None)
            self._stop_doc_wait.pop(run_uid, None)
            return  # foreign experiment — silently skip

        self._start_doc_cache.pop(run_uid, None)
        self._stop_doc_wait.pop(run_uid, None)
        plan_name = start_meta.get("plan_name", "")
        # If _current_running_item still refers to this plan (item_uid matches),
        # use its name — it's the registered queue name, immune to the bluesky
        # start-doc plan_name showing the inner generator (e.g. "rel_scan" instead
        # of "rel_scan_w_time_n_delay").  This works even when _queue_plan_name
        # was not injected (plans queued before the md-injection fix).
        _cur = self._current_running_item or {}
        if _cur.get("item_uid") and _cur.get("item_uid") == start_meta.get("item_uid") and _cur.get("name"):
            plan_name = _cur["name"]
        is_motion = _is_motion_only(plan_name, {})
        scan_num  = None if is_motion else start_meta.get("scan_num")

        t_start = start_meta.get("time_start", 0)
        t_stop  = doc.get("time", 0)
        timestamp = (
            datetime.fromtimestamp(t_stop).isoformat()
            if t_stop else datetime.now().isoformat()
        )
        dur = (t_stop - t_start) if (t_stop and t_start) else None

        # Use item_uid as primary key so update_history dedup catches duplicates.
        # Fall back to run_uid when item_uid was not available (start doc missed).
        item_uid    = start_meta.get("item_uid", "")
        primary_uid = item_uid or run_uid
        if primary_uid in self._logged_uids:
            # primary_uid already logged.  This can mean two things:
            # (a) Multi-run plan: same item_uid produced run_uid1 (logged) and
            #     run_uid2 (this call) — skip the second run's entry.
            # (b) Race condition: start doc for plan N arrived while
            #     _current_running_item still held plan N-1's item_uid, so the
            #     cache has the wrong item_uid.  Since run_uid was NOT in
            #     _logged_uids (checked above), this plan has not been written
            #     yet — use run_uid as the primary key instead of skipping.
            if item_uid and item_uid != run_uid:
                primary_uid = run_uid   # retry with run_uid
                if primary_uid in self._logged_uids:
                    # run_uid also logged — genuine duplicate
                    return
            else:
                self._logged_uids.add(run_uid)
                return

        entry = {
            "timestamp":   timestamp,
            "uid":         primary_uid,
            "run_uids":    [run_uid],
            "name":        plan_name,
            "args":        start_meta.get("args", []),
            "kwargs":      start_meta.get("kwargs", {}),
            "exit_status": exit_status,
            "duration_s":  round(dur, 2) if dur else None,
            "scan_num":    scan_num,
        }
        log_file = Path(self._active_exp_path) / "plans_log.jsonl"
        try:
            with open(log_file, "a") as f:
                f.write(json.dumps(entry) + "\n")
            self._logged_uids.add(primary_uid)
            self._logged_uids.add(run_uid)  # ensures update_history skips this run
            if not is_motion and scan_num is not None:
                _write_scan_num_json(self._active_exp_path, int(scan_num))
                self._needs_renumber = True
                # For abort/fail the server pushes the plan back to the queue
                # front with the same scan_num.  Queue-updated may have already
                # fired before this ZMQ doc arrived, so _needs_renumber would
                # never be consumed by update_compact_queue.  Schedule a
                # deferred renumber so _current_queue_items is guaranteed to
                # include the returned plan (poll period is ~1 s).
                if exit_status in ("abort", "fail"):
                    from PyQt6.QtCore import QTimer
                    QTimer.singleShot(1500, self._renumber_queue)
            if not is_motion and scan_num is not None and scan_num >= self._next_scan_num:
                self._next_scan_num = scan_num + 1
            sn_str = f"#{scan_num} " if scan_num is not None else ""
            self._log(f"✓ Plan Log: {sn_str}{plan_name} ({exit_status})")
            self._prepend_plan_log_entry(entry)
            self.scan_completed.emit()
        except Exception as exc:
            self._log(f"⚠ Plans Log write error (ZMQ): {exc}")

    def update_history(self, items: list):
        if not self._active_exp_path:
            return
        log_file = Path(self._active_exp_path) / "plans_log.jsonl"
        changed       = False
        has_pending   = False   # True if any item has no exit_status yet
        # Incremental: only process items that are new since last call.
        # _logged_uids still guards multi-client dedup within the new slice.
        # IMPORTANT: advance _last_history_len only for FULLY processed items.
        # Pending items (exit_status not yet set) must NOT advance the pointer
        # or the 2-second retry will slice past them and miss them permanently.
        new_items = items[self._last_history_len:]
        for item in new_items:
            uid = item.get("item_uid", "")
            if not uid or uid in self._logged_uids:
                self._last_history_len += 1
                continue
            result      = item.get("result") or {}
            exit_status = result.get("exit_status", "")
            # If any run from this item was already written via ZMQ stop doc,
            # skip writing but mark item_uid as seen so future calls skip it too.
            run_uids_in_item = result.get("run_uids", [])
            if any(ruid in self._logged_uids for ruid in run_uids_in_item):
                self._logged_uids.add(uid)
                self._last_history_len += 1
                continue
            t_stop   = result.get("time_stop",  0)
            plan_exp_dir = (
                ((item.get("kwargs") or {}).get("md") or {}).get("exp_dir") or ""
            )
            if not exit_status:
                # queueserver may add history entries before populating exit_status.
                # Stop here — do NOT advance _last_history_len — so the retry
                # will reprocess this item and any that follow it.
                has_pending = True
                break
            t_start  = result.get("time_start", 0)
            run_uids = result.get("run_uids", [])

            # Check exp_dir first — it is the authoritative experiment identifier
            # injected at queue time.  When present, use it as the sole filter and
            # skip the timestamp guards (which fire incorrectly when the user returns
            # to an old experiment after creating a newer one).
            if plan_exp_dir:
                if not _same_experiment(plan_exp_dir, self._active_exp_path):
                    self._logged_uids.add(uid)
                    self._last_history_len += 1
                    if not self._foreign_plan_msg_shown:
                        self._foreign_plan_msg_shown = True
                        other_name = Path(plan_exp_dir).name
                        other_host = (
                            ((item.get("kwargs") or {}).get("md") or {}).get("client_host") or ""
                        )
                        who = f" (queued from {other_host})" if other_host else ""
                        self._log(
                            f"⚠ Completed plan '{item.get('name', '?')}' belongs to "
                            f"experiment '{other_name}'{who} — it will not appear in this "
                            f"Plan Log. Switch to that experiment to see its results."
                        )
                    continue
                # exp_dir matches → log it.  Only exception: the plan finished before this
                # experiment folder was created (same folder name re-created after the old
                # one was deleted) — it belongs to the previous incarnation of the folder.
                if t_stop and self._exp_created_at and t_stop < self._exp_created_at - 5:
                    self._logged_uids.add(uid)
                    self._last_history_len += 1
                    continue
            else:
                # No exp_dir metadata (plans queued before _inject_metadata): fall
                # back to timestamp-based filtering so old history stays clean.
                if t_stop and self._exp_created_at and t_stop < self._exp_created_at:
                    self._logged_uids.add(uid)
                    self._last_history_len += 1
                    continue
                if t_stop and self._exp_end_time and t_stop >= self._exp_end_time:
                    self._log(f"⚠ Plan Log: skipping '{item.get('name','?')}' — completed after exp_end_time (no exp_dir metadata)")
                    self._logged_uids.add(uid)
                    self._last_history_len += 1
                    continue

            # Use the scan number that was injected into the item's md at queue
            # time. Fall back to the in-session lookup for plans queued before
            # _inject_metadata was introduced, then to _next_scan_num.
            # Motion-only plans (mv etc.) always get None — they don't appear in
            # MongoDB and shouldn't consume a scan slot.
            plan_name = item.get("name", "")
            is_motion = _is_motion_only(plan_name, item.get("kwargs", {}) or {})
            if is_motion:
                scan_num = None
            else:
                md_sn = ((item.get("kwargs") or {}).get("md") or {}).get("scan_num")
                try:
                    scan_num = int(md_sn) if md_sn is not None else self._next_scan_num
                except (ValueError, TypeError):
                    scan_num = self._next_scan_num
                # The number the run really used (the RE side replaces a stale queued
                # number, e.g. a loop re-queue) wins over the queued md value.
                _real_sn = _actual_scan_num(self._active_exp_path, run_uids)
                if _real_sn is not None:
                    scan_num = _real_sn

            # Skip re-runs with a scan_num already in plans_log.jsonl.  This
            # can happen when a previous session's history was never written
            # (frozen poll) and the user re-ran the same plans — the counter
            # reused the same numbers.  Keep the first occurrence processed
            # (chronological order) to avoid duplicate rows.
            if not is_motion and scan_num is not None and scan_num in self._logged_scan_nums:
                self._logged_uids.add(uid)
                continue

            timestamp = (
                datetime.fromtimestamp(t_stop).isoformat()
                if t_stop else datetime.now().isoformat()
            )
            dur = (t_stop - t_start) if (t_stop and t_start) else None
            entry = {
                "timestamp":   timestamp,
                "uid":         uid,
                "run_uids":    run_uids,
                "name":        plan_name,
                "args":        item.get("args", []) or [],
                "kwargs":      item.get("kwargs", {}) or {},
                "exit_status": exit_status,
                "duration_s":  round(dur, 2) if dur else None,
                "scan_num":    scan_num,
            }
            try:
                # Guard against multi-client double-writes: re-scan the file
                # just before appending so we don't duplicate an entry that
                # another client wrote since our last _load_plan_log call.
                already = False
                if log_file.exists():
                    try:
                        with open(log_file) as _chk:
                            for _line in _chk:
                                try:
                                    if json.loads(_line.strip()).get("uid") == uid:
                                        already = True
                                        break
                                except Exception:
                                    pass
                    except Exception:
                        pass
                if already:
                    self._logged_uids.add(uid)
                    self._last_history_len += 1
                    # Another client wrote it; display from in-memory entry rather
                    # than re-reading the NFS file (avoids resetting _logged_uids
                    # with stale data that would allow duplicate writes later).
                    self._prepend_plan_log_entry(entry)
                    changed = True
                    continue
                with open(log_file, "a") as f:
                    f.write(json.dumps(entry) + "\n")
                self._logged_uids.add(uid)
                if not is_motion and scan_num is not None:
                    self._logged_scan_nums.add(scan_num)
                if not is_motion and scan_num is not None and self._active_exp_path:
                    _write_scan_num_json(self._active_exp_path, int(scan_num))
                # Advance both counters so the next queued scan gets a fresh number
                # even when this scan was aborted (with or without bluesky run_uids).
                if not is_motion and scan_num >= self._next_scan_num:
                    self._next_scan_num = scan_num + 1
                # Aborted/halted/failed plan is pushed back to the queue front by
                # the server with the same scan_num.  Renumber all queued items so
                # the re-attempt gets the next fresh number and none are duplicated.
                if exit_status in ("aborted", "halted", "failed") and not is_motion:
                    self._needs_renumber = True
                changed = True
                self._last_history_len += 1
                sn_str = f"#{scan_num} " if scan_num is not None else ""
                self._log(f"✓ Plan Log: {sn_str}{plan_name} ({exit_status})")
                # Update the list widget directly — do NOT re-read from the NFS
                # file because macOS NFS attribute caching can return stale data
                # on an immediate open/read after a write (new entry invisible).
                self._prepend_plan_log_entry(entry)
            except Exception as _exc:
                self._log(f"⚠ Plans Log write error (uid {uid[:8]}): {_exc}")

            # Show error dialog for newly failed plans — only for plans that
            # finished AFTER this session connected (ignores history from other
            # machines or previous sessions that is already in RE Manager).
            if (exit_status == "failed"
                    and uid not in self._shown_error_uids
                    and t_stop >= self._error_dialog_after):
                self._shown_error_uids.add(uid)
                err_msg = result.get("msg", "") or result.get("traceback", "") or "(no details)"
                QMessageBox.warning(
                    self, f"Plan Failed — {item.get('name', '?')}",
                    f"Plan  '{item.get('name', '?')}'  failed.\n\n{err_msg[:1000]}",
                )

        if changed:
            self.scan_completed.emit()

        if has_pending and self.worker:
            # History entries exist but exit_status not yet populated (queueserver
            # race). Retry once after 2 s so the plan appears in the log without
            # waiting for the next natural items_in_history change.
            QTimer.singleShot(2000, self.worker.request_history_fetch)

    def update_compact_queue(self, items: list):
        # Queueserver is the single source of truth for queue contents.
        # Keep a read-only snapshot for other code that needs to inspect it.
        self._current_queue_items = list(items)

        # If a renumber is pending, push the corrected scan_nums to queueserver
        # now.  The display will show them on the next poll tick (~1 s later).
        if self._needs_renumber:
            self._needs_renumber = False
            self._renumber_queue()

        # Always rebuild the display from queueserver data — no diff/skip logic.
        # This keeps the panel in sync without any local state divergence.
        selected_uids = {
            self.queue_compact.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.queue_compact.count())
            if self.queue_compact.item(i).isSelected()
        }
        # Server-side loop: assign a fresh scan_num to any plan the server re-queued
        # at the end of the queue after completion.
        #
        # Detection strategy (N ≥ 2 plans):
        #   The server always appends a re-queued item with its ORIGINAL (lower) scan_num.
        #   So when scan_num[second-to-last] > scan_num[last], the last item is stale.
        #   New scan_num = second-to-last + 1  (no disk reads, no race conditions).
        #
        # Single-plan fallback (N = 1):
        #   No neighbour to compare against → fall back to _logged_scan_nums.
        if self._server_loop_active and self.worker:
            import copy as _copy
            # Collect (scan_num, item) for non-motion items, skipping already-patched uids.
            sn_entries = []
            for item in items:
                uid = item.get("item_uid", "")
                if not uid or uid in self._loop_patched_uids:
                    continue
                name   = item.get("name", "")
                kwargs = item.get("kwargs", {}) or {}
                if _is_motion_only(name, kwargs):
                    continue
                plan_info = self._plans.get(name, {})
                params    = plan_info.get("parameters", []) if plan_info else []
                if not any(p.get("name") == "md" for p in params):
                    continue
                sn = (kwargs.get("md") or {}).get("scan_num")
                if sn is None:
                    continue
                try:
                    sn = int(sn)
                except (ValueError, TypeError):
                    continue
                sn_entries.append((sn, item))

            patch_item = None
            new_sn     = None
            if len(sn_entries) >= 2:
                prev_sn, _      = sn_entries[-2]
                last_sn, last_item = sn_entries[-1]
                if prev_sn > last_sn:
                    # Last item has a lower scan_num than its predecessor → re-queued copy.
                    patch_item = last_item
                    new_sn     = prev_sn + 1
            elif len(sn_entries) == 1 and self._logged_scan_nums:
                # Single-plan loop: fall back to _logged_scan_nums (may lag by ≤1 poll tick).
                last_sn, last_item = sn_entries[0]
                if last_sn in self._logged_scan_nums:
                    patch_item = last_item
                    new_sn     = self._next_scan_num

            if patch_item is not None and new_sn is not None:
                uid = patch_item.get("item_uid", "")
                patched = _copy.deepcopy(patch_item)
                patched.setdefault("kwargs", {}).setdefault("md", {})["scan_num"] = new_sn
                ok, err = self.worker.update_item(patched)
                if ok:
                    self._loop_patched_uids.add(uid)
                    _reserve_scan_num(self._active_exp_path, new_sn, patch_item.get("name", ""))
                    self._next_scan_num = max(self._next_scan_num, new_sn + 1)
                else:
                    self._log(f"⚠ Loop scan_num patch failed: {err}")

        # The poll loop delivers the queue every tick.  Rebuilding an unchanged
        # list resets the scroll position, current row and any drag in progress,
        # which makes long queues unusable — so only rebuild on a real change.
        try:
            sig = (json.dumps(items, sort_keys=True, default=str), len(self._plans))
        except Exception:
            sig = None
        if sig is not None and sig == getattr(self, "_queue_compact_sig", None):
            return
        self._queue_compact_sig = sig

        # Keep the view where the user left it across a real rebuild.
        sb = self.queue_compact.verticalScrollBar()
        scroll_pos = sb.value()
        cur = self.queue_compact.currentItem()
        current_uid = cur.data(Qt.ItemDataRole.UserRole) if cur else None
        self.queue_compact.setUpdatesEnabled(False)
        self.queue_compact.clear()
        for i, item in enumerate(items):
            name    = item.get("name", "unknown")
            args    = item.get("args", []) or []
            kwargs  = item.get("kwargs", {}) or {}
            uid     = item.get("item_uid", "")
            summary  = self._plan_summary(name, kwargs, args, self._plans.get(name))
            md       = kwargs.get("md", {}) or {}
            scan_num = md.get("scan_num")
            prefix   = f"#{scan_num}" if scan_num is not None else f"{i + 1}."
            li = QListWidgetItem(f"{prefix}  {name}{summary}")
            li.setData(Qt.ItemDataRole.UserRole,     uid)
            li.setData(Qt.ItemDataRole.UserRole + 1, item)
            client_host = md.get("client_host", "")
            foreign = bool(client_host and client_host != socket.gethostname())
            if foreign:
                li.setForeground(QColor("#e8a44a"))
            li.setToolTip(plan_tooltip(
                item, self._plans.get(name),
                f"Queued from: {client_host}" if foreign else ""))
            self.queue_compact.addItem(li)
            if uid and uid in selected_uids:
                li.setSelected(True)
            if uid and uid == current_uid:
                self.queue_compact.setCurrentItem(
                    li, QItemSelectionModel.SelectionFlag.NoUpdate)
        self.queue_compact.setUpdatesEnabled(True)
        sb.setValue(scroll_pos)
        n = len(items)
        self._queue_has_items = n > 0
        self.queue_count_label.setText(f"{n} item{'s' if n != 1 else ''}")

        # Queue-session counter reset is handled in update_re_status() via
        # manager_state transition detection — no reset here to avoid the
        # poll-loop race (queue_updated fires before running_item_updated).

        self._update_progress_bars()

    # ── Internal slots ─────────────────────────────────────────────────────────

    def _on_plan_log_selection_changed(self):
        self._btn_requeue.setEnabled(bool(self.plan_log_list.selectedItems()))

    def _requeue_selected(self):
        """Add all selected plan log entries to the queue using their saved settings."""
        selected = self.plan_log_list.selectedItems()
        if not selected or not self.worker:
            return
        added = 0
        for li in selected:
            entry = li.data(Qt.ItemDataRole.UserRole)
            if not entry:
                continue
            saved_args   = entry.get("args", []) or []
            saved_kwargs = {k: v for k, v in (entry.get("kwargs", {}) or {}).items()
                           if k != "md"}
            # If both args and kwargs are empty, the plan was submitted without
            # parameters (e.g. due to the old _populate race condition). Open
            # PlanDialog so the user can fill in the settings before re-queuing.
            if not saved_args and not saved_kwargs:
                base = {
                    "name":      entry.get("name", ""),
                    "args":      [],
                    "kwargs":    {},
                    "item_type": "plan",
                }
                dlg = PlanDialog(self._plans, self._devices, item=base, parent=self)
                if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_item:
                    item = self._inject_metadata(dlg.result_item)
                    ok, result = self.worker.add_item(item)
                    if ok:
                        self._needs_renumber = True
                        added += 1
                    else:
                        self._log(f"✗ Re-queue '{base['name']}': {result}")
                continue
            item = {
                "name":      entry.get("name", ""),
                "args":      saved_args,
                "kwargs":    saved_kwargs,
                "item_type": "plan",
            }
            item = self._inject_metadata(item)
            ok, result = self.worker.add_item(item)
            if ok:
                self._needs_renumber = True
                added += 1
            else:
                self._log(f"✗ Re-queue '{item['name']}': {result}")
        if added:
            self._log(f"✓ Added {added} plan(s) to queue")

    def _on_plan_log_double_clicked(self, li: QListWidgetItem):
        """Double-click: open PlanDialog pre-populated so the user can edit & re-queue."""
        entry = li.data(Qt.ItemDataRole.UserRole)
        if not entry or not self.worker:
            return
        self._requeue_from_plan_log_entry(entry)

    def _plan_log_context_menu(self, pos):
        li = self.plan_log_list.itemAt(pos)
        if not li:
            return
        entry = li.data(Qt.ItemDataRole.UserRole)
        if not entry:
            return
        # If the right-clicked item is not already selected, select it alone.
        if not li.isSelected():
            self.plan_log_list.clearSelection()
            li.setSelected(True)
        # Extract all data from Qt items NOW — menu.exec() runs the event loop
        # and may cause plan_log_list to be rebuilt, invalidating item refs.
        selected_entries = [
            it.data(Qt.ItemDataRole.UserRole)
            for it in self.plan_log_list.selectedItems()
        ]
        selected_entries = [e for e in selected_entries if e]
        menu = QMenu(self)
        menu.addAction("Edit & Re-queue", lambda: self._requeue_from_plan_log_entry(entry))
        menu.addAction("View Details",    lambda: self._view_plan_detail(entry))
        menu.addSeparator()
        n = len(selected_entries)
        lbl = f"Remove {n} entr{'ies' if n != 1 else 'y'} from log"
        menu.addAction(lbl, lambda: self._remove_from_plan_log(selected_entries))
        menu.exec(self.plan_log_list.viewport().mapToGlobal(pos))

    def _requeue_from_plan_log_entry(self, entry: dict):
        """Open PlanDialog pre-populated from a plan log entry dict."""
        if not entry or not self.worker:
            return
        base = {
            "name":      entry.get("name", ""),
            "args":      entry.get("args", []) or [],
            "kwargs":    {k: v for k, v in (entry.get("kwargs", {}) or {}).items()
                         if k != "md"},
            "item_type": "plan",
        }
        dlg = PlanDialog(self._plans, self._devices, item=base, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_item:
            item = self._inject_metadata(dlg.result_item)
            ok, result = self.worker.add_item(item)
            if ok:
                self._needs_renumber = True
                self._log(f"✓ Re-queue '{base['name']}': queued")
            else:
                self._log(f"✗ Re-queue '{base['name']}': {result}")

    def _remove_from_plan_log(self, items):
        """Remove plan log entries. Accepts a list of entry dicts or QListWidgetItems."""
        if not items or not self._active_exp_path:
            return
        # Accept either plain entry dicts (new path) or QListWidgetItems (legacy).
        entries = []
        for it in items:
            if isinstance(it, dict):
                entries.append(it)
            else:
                e = it.data(Qt.ItemDataRole.UserRole)
                if e:
                    entries.append(e)
        if not entries:
            return
        n = len(entries)
        if n > 1:
            r = QMessageBox.question(
                self, "Remove Entries",
                f"Remove {n} entries from the plan log?\n"
                "This edits plans_log.jsonl on disk and cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if r != QMessageBox.StandardButton.Yes:
                return

        # Collect UIDs to remove
        uids_to_remove = set()
        for entry in entries:
            uids_to_remove.add(entry.get("uid", ""))
        uids_to_remove.discard("")

        # Rewrite plans_log.jsonl keeping only entries not in the removal set
        log_file = Path(self._active_exp_path) / "plans_log.jsonl"
        try:
            lines = log_file.read_text().splitlines() if log_file.exists() else []
            kept = []
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if entry.get("uid", "") not in uids_to_remove:
                        kept.append(line)
                except Exception:
                    kept.append(line)   # keep malformed lines intact
            log_file.write_text("\n".join(kept) + ("\n" if kept else ""))
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Could not update plans_log.jsonl:\n{e}")
            return

        # Persist removed UIDs — survives both repeated reloads and app restarts
        self._suppressed_uids |= uids_to_remove
        self._save_suppressed_uids(self._active_exp_path)
        # Reload the plan log display (_load_plan_log re-reads suppressed_uids.json)
        self._load_plan_log(self._active_exp_path)

    def _view_plan_detail(self, entry: dict):
        ts_str = entry.get("timestamp", "")
        dur    = entry.get("duration_s")
        try:
            t_stop = datetime.fromisoformat(ts_str).timestamp()
        except Exception:
            t_stop = 0.0
        t_start = (t_stop - dur) if (t_stop and dur) else t_stop
        item = {
            "name":      entry.get("name", "?"),
            "args":      entry.get("args", []) or [],
            "kwargs":    entry.get("kwargs", {}) or {},
            "_run_file": entry.get("run_file", ""),
            "_scan_num": entry.get("scan_num"),
            "result": {
                "exit_status": entry.get("exit_status", "?"),
                "time_start":  t_start,
                "time_stop":   t_stop,
                "run_uids":    entry.get("run_uids", []),
            },
        }
        dlg = RunDetailDialog(item, worker=self.worker,
                              plans=self._plans, devices=self._devices, parent=self,
                              prepare=self._inject_metadata)
        dlg.exec()
