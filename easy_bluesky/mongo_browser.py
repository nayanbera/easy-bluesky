"""mongo_browser.py — Browse and plot bluesky runs stored in per-profile MongoDB."""

from datetime import datetime
from pathlib import Path

import numpy as np

try:
    import pyqtgraph as pg
    PG_AVAILABLE = True
except ImportError:
    PG_AVAILABLE = False

try:
    import h5py
    H5PY_AVAILABLE = True
except ImportError:
    H5PY_AVAILABLE = False

from qtpy.QtCore import Qt, QThread, QTimer, Signal
from qtpy.QtGui import QColor, QFont
from qtpy.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog,
    QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QListWidget,
    QLineEdit, QListWidgetItem, QMessageBox, QProgressBar, QPushButton, QSizePolicy,
    QSplitter, QStackedWidget, QTabBar, QTabWidget, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout, QWidget,
)


from .config import PLOT_COLORS
from .plot_tools import setup_crosshair, smart_legend_position, TwoDMapWidget, SmoothControls
from . import peak_fit as _peak_fit
from .curve_fit_dialog import FitParamsDialog as _FitParamsDialog


# ── Module-level helpers ───────────────────────────────────────────────────────

def _poisson_sigma(y_raw, norm_raw=None):
    """Poisson √N error with propagation through y/norm normalization.

    Raw:        σ = √|y|
    Normalized: σ = √(y/n² + y²/n³)  where n = norm_raw
                  = √|y|/n · √(1 + y/n)
    """
    y = np.abs(y_raw)
    if norm_raw is None:
        return np.sqrt(y)
    n = np.abs(norm_raw)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(n > 0, np.sqrt(y / n ** 2 + y ** 2 / n ** 3), np.nan)


def _compute_peak_stats(x, y) -> str:
    """Return a formatted stats string (cen, FWHM, max, COM) for a 1-D curve."""
    try:
        x = np.asarray(x, dtype=float)
        y = np.asarray(y, dtype=float)
        mask = np.isfinite(x) & np.isfinite(y)
        x, y = x[mask], y[mask]
        if len(x) < 4:
            return ""
        i_max = int(np.argmax(y))
        y_pos = y - y.min()
        denom = float(np.sum(y_pos))
        com = float(np.sum(x * y_pos) / denom) if denom > 0 else float(x[i_max])
        half  = (float(y.max()) + float(y.min())) / 2.0
        above = y >= half
        edges = np.where(np.diff(above.astype(int)))[0]
        if len(edges) >= 2:
            def _ic(i):
                x0, x1, y0, y1 = float(x[i]), float(x[i+1]), float(y[i]), float(y[i+1])
                return x0 + (half - y0) / (y1 - y0) * (x1 - x0) if y1 != y0 else (x0+x1)/2
            xl = _ic(edges[0]);  xr = _ic(edges[-1])
            cen = (xl + xr) / 2.0;  fwhm = abs(xr - xl)
            return (f"cen = {cen:.5g}    FWHM = {fwhm:.4g}"
                    f"    max = {y[i_max]:.4g} @ {x[i_max]:.5g}"
                    f"    COM = {com:.5g}")
        return (f"max = {y[i_max]:.4g} @ {x[i_max]:.5g}"
                f"    COM = {com:.5g}")
    except Exception:
        return ""


def _compute_peak_values(x, y):
    """Return (cen_or_None, com) as floats for vertical marker lines, or (None, None)."""
    try:
        x = np.asarray(x, dtype=float)
        y = np.asarray(y, dtype=float)
        mask = np.isfinite(x) & np.isfinite(y)
        x, y = x[mask], y[mask]
        if len(x) < 4:
            return None, None
        i_max = int(np.argmax(y))
        y_pos = y - y.min()
        denom = float(np.sum(y_pos))
        com = float(np.sum(x * y_pos) / denom) if denom > 0 else float(x[i_max])
        half  = (float(y.max()) + float(y.min())) / 2.0
        above = y >= half
        edges = np.where(np.diff(above.astype(int)))[0]
        if len(edges) >= 2:
            def _ic(i):
                x0, x1, y0, y1 = float(x[i]), float(x[i+1]), float(y[i]), float(y[i+1])
                return x0 + (half - y0) / (y1 - y0) * (x1 - x0) if y1 != y0 else (x0+x1)/2
            xl = _ic(edges[0]);  xr = _ic(edges[-1])
            return (xl + xr) / 2.0, com
        return None, com
    except Exception:
        return None, None


def _fetch_streams(db, uid: str) -> dict:
    """Fetch all event streams for one run UID from an open pymongo Database.

    Returns {stream_name: {"time": array, "data_keys": dict, field: array, ...}}.
    """
    descs = list(db["event_descriptor"].find({"run_start": uid}))
    result = {}
    for desc in descs:
        stream    = desc.get("name", "primary")
        desc_uid  = desc["uid"]
        data_keys = desc.get("data_keys", {})
        if not data_keys:
            continue

        times      = []
        field_data = {k: [] for k in data_keys}

        pages = list(db["event_page"].find({"descriptor": desc_uid}))
        if pages:
            pages.sort(key=lambda p: (p.get("seq_num") or [0])[0])
            for page in pages:
                times.extend(page.get("time", []))
                pdata = page.get("data", {})
                for field in data_keys:
                    field_data[field].extend(pdata.get(field, []))
        else:
            for ev in db["event"].find({"descriptor": desc_uid}).sort("seq_num", 1):
                times.append(ev.get("time", 0))
                edata = ev.get("data", {})
                for field in data_keys:
                    field_data[field].append(edata.get(field))

        if not times:
            continue

        stream_dict = {"time": np.array(times, dtype=float), "data_keys": data_keys}
        for field, vals in field_data.items():
            try:
                stream_dict[field] = np.array(vals, dtype=float)
            except (TypeError, ValueError):
                stream_dict[field] = np.array(vals)
        result[stream] = stream_dict
    return result


# ── Background workers ─────────────────────────────────────────────────────────

class _RunListFetcher(QThread):
    """Fetch the most recent N runs from MongoDB, optionally filtered by experiment."""
    runs_ready = Signal(list)
    error      = Signal(str)
    truncated  = Signal(bool)   # True when more runs exist than the limit

    def __init__(self, host, port, db_name, limit=300,
                 exp_dir_filter="", run_uids=None, parent=None):
        super().__init__(parent)
        self._host      = host
        self._port      = port
        self._db        = db_name
        self._limit     = limit
        self._exp_dir   = exp_dir_filter
        self._run_uids  = run_uids or []   # known UIDs from plans_log.jsonl

    def run(self):
        try:
            import pymongo
            client = pymongo.MongoClient(
                self._host, self._port, serverSelectionTimeoutMS=5000
            )
            db = client[self._db]

            query = {}
            if self._run_uids:
                # UIDs from plans_log.jsonl are authoritative — use them exclusively.
                # A folder-name regex fallback would spuriously match other experiments
                # that share the same folder name (e.g. multiple "test" directories).
                query = {"uid": {"$in": self._run_uids}}
            elif self._exp_dir:
                # Fallback when plan log is empty (brand-new experiment, no scans yet):
                # match by the last two path components to narrow the regex.
                import re as _re
                parts = Path(self._exp_dir).parts
                suffix = "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
                query["exp_dir"] = {"$regex": _re.escape(suffix) + r"/?$"}

            cursor = db["run_start"].find(query, {
                "uid": 1, "scan_id": 1, "scan_num": 1, "plan_name": 1,
                "time": 1, "motors": 1, "detectors": 1, "hints": 1,
                "exp_dir": 1, "sample_name": 1, "peak_stats": 1,
            }).sort("time", -1)
            if self._limit:                      # 0 / None = no limit ("All")
                cursor = cursor.limit(self._limit + 1)   # +1 detects truncation
            starts = list(cursor)
            more = bool(self._limit) and len(starts) > self._limit
            if more:
                starts = starts[:self._limit]
            self.truncated.emit(more)
            uids  = [s["uid"] for s in starts]
            stops = {
                s["run_start"]: s
                for s in db["run_stop"].find(
                    {"run_start": {"$in": uids}},
                    {"run_start": 1, "exit_status": 1, "time": 1, "num_events": 1},
                )
            }
            runs = [{"start": s, "stop": stops.get(s["uid"], {})} for s in starts]
            self.runs_ready.emit(runs)
            client.close()
        except Exception as exc:
            self.error.emit(str(exc))


class _MultiRunDataFetcher(QThread):
    """Fetch event data for one or more runs; returns a list of stream dicts."""
    data_ready = Signal(list)   # list of {uid, label, streams}
    error      = Signal(str)
    progress   = Signal(int, int)   # (done, total)

    def __init__(self, host, port, db_name, uid_labels, parent=None):
        super().__init__(parent)
        self._host       = host
        self._port       = port
        self._db         = db_name
        self._uid_labels = uid_labels   # list of (uid, label_str)

    def run(self):
        try:
            import pymongo
            client = pymongo.MongoClient(
                self._host, self._port, serverSelectionTimeoutMS=5000
            )
            db      = client[self._db]
            results = []
            total   = len(self._uid_labels)
            for i, (uid, label) in enumerate(self._uid_labels):
                streams = _fetch_streams(db, uid)
                if streams:
                    results.append({"uid": uid, "label": label, "streams": streams})
                self.progress.emit(i + 1, total)
            client.close()
            self.data_ready.emit(results)
        except Exception as exc:
            self.error.emit(str(exc))


class _HDF5Exporter(QThread):
    """Export selected runs from MongoDB to an HDF5 file readable by HDF5Viewer."""
    progress = Signal(int, int)   # (done, total)
    done     = Signal(str)        # output path
    error    = Signal(str)

    def __init__(self, host, port, db_name, runs, path, parent=None):
        super().__init__(parent)
        self._host = host
        self._port = port
        self._db   = db_name
        self._runs = runs   # list of {start: dict, stop: dict}
        self._path = path

    def run(self):
        try:
            import pymongo
            client = pymongo.MongoClient(
                self._host, self._port, serverSelectionTimeoutMS=5000
            )
            db = client[self._db]

            with h5py.File(self._path, "w") as hf:
                meta = hf.create_group("metadata")
                meta.attrs["n_scans"] = len(self._runs)

                for i, run in enumerate(self._runs):
                    start   = run["start"]
                    stop    = run.get("stop") or {}
                    uid     = start["uid"]
                    scan_id = start.get("scan_id", i + 1)
                    grp     = hf.create_group(f"scan_{scan_id:04d}")

                    grp.attrs["plan_name"]   = str(start.get("plan_name", ""))
                    grp.attrs["scan_num"]    = int(scan_id)
                    grp.attrs["uid"]         = uid
                    grp.attrs["exit_status"] = str(stop.get("exit_status", ""))
                    ts = start.get("time", 0)
                    if ts:
                        grp.attrs["timestamp"] = datetime.fromtimestamp(ts).isoformat()
                    t_start = start.get("time", 0)
                    t_stop  = stop.get("time",  0)
                    if t_start and t_stop:
                        grp.attrs["duration_s"] = float(t_stop - t_start)
                    for k in ("exp_dir", "sample_name", "sample_description"):
                        v = start.get(k, "")
                        if v:
                            grp.attrs[k] = str(v)
                    motors = start.get("motors", [])
                    if motors:
                        grp.attrs["motor"] = str(motors[0])
                    dets = start.get("detectors", [])
                    if dets:
                        grp.attrs["detectors"] = ", ".join(str(d) for d in dets)

                    from .hdf5_export import run_from_mongo, write_run
                    try:
                        n_events = write_run(grp, run_from_mongo(db, uid))
                    except Exception as _we:
                        grp.attrs["export_error"] = str(_we)

                    self.progress.emit(i + 1, len(self._runs))

            client.close()
            self.done.emit(self._path)
        except Exception as exc:
            self.error.emit(str(exc))


# ── Run detail dialog (double-click) ──────────────────────────────────────────

class _FullStartFetcher(QThread):
    """Fetches the complete run_start document (no field projection) for one UID."""
    ready = Signal(dict)

    def __init__(self, host, port, db_name, uid, parent=None):
        super().__init__(parent)
        self._host = host; self._port = port
        self._db   = db_name; self._uid = uid

    def run(self):
        try:
            import pymongo
            client = pymongo.MongoClient(self._host, self._port,
                                         serverSelectionTimeoutMS=4000)
            doc = client[self._db]["run_start"].find_one({"uid": self._uid},
                                                          {"_id": 0}) or {}
            client.close()
            self.ready.emit(doc)
        except Exception:
            self.ready.emit({})


class _RunDetailDialog(QDialog):
    """Non-modal dialog showing all metadata and data for one run."""

    def __init__(self, run: dict, run_data: dict | None, seq_num: int,
                 mongo_profile: dict | None = None, parent=None):
        super().__init__(parent)
        start = run.get("start", {})
        stop  = run.get("stop",  {})
        uid   = start.get("uid", "")
        self.setWindowTitle(f"Run #{seq_num}  —  {start.get('plan_name','?')}  [{uid[:8]}…]")
        self.setMinimumSize(860, 620)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowFlags(
            self.windowFlags() | Qt.WindowType.WindowMaximizeButtonHint
        )

        import json as _json
        self._stop     = stop
        self._seq_num  = seq_num

        root = QVBoxLayout(self)
        root.setSpacing(6)

        self._tabs = QTabWidget()
        root.addWidget(self._tabs, 1)

        # ── Tab 1: Metadata ───────────────────────────────────────────────────
        meta_widget   = QWidget()
        meta_lay      = QVBoxLayout(meta_widget)
        self._meta_txt = QTextEdit()
        self._meta_txt.setReadOnly(True)
        self._meta_txt.setFont(QFont("Courier", 10))
        self._meta_txt.setPlainText(self._format_metadata(start, stop, seq_num))
        meta_lay.addWidget(self._meta_txt)
        self._tabs.addTab(meta_widget, "Metadata")

        # ── Tab 2: Data table ─────────────────────────────────────────────────
        data_widget = QWidget()
        data_lay    = QVBoxLayout(data_widget)
        if run_data:
            stream_combo = QComboBox()
            streams = run_data.get("streams", {})
            for s in sorted(streams.keys()):
                stream_combo.addItem(s)
            data_lay.addWidget(stream_combo)
            self._data_table = QTableWidget()
            self._data_table.setEditTriggers(
                QAbstractItemView.EditTrigger.NoEditTriggers)
            self._data_table.setAlternatingRowColors(True)
            self._data_table.setSelectionBehavior(
                QAbstractItemView.SelectionBehavior.SelectRows)
            self._data_table.verticalHeader().setVisible(False)
            data_lay.addWidget(self._data_table, 1)
            self._streams = streams
            self._populate_data_table(stream_combo.currentText())
            stream_combo.currentTextChanged.connect(self._populate_data_table)
        else:
            data_lay.addWidget(QLabel(
                "Data not yet loaded — select the run first, then double-click."))
        self._tabs.addTab(data_widget, "Data")

        # ── Tab: Baseline (positioner values at scan start/end) ──────────────
        self._tabs.addTab(
            _BaselinePanel([{"uid": uid, "label": f"#{seq_num}", "streams": (run_data or {}).get("streams", {})}]),
            "Baseline")

        # ── Tab 3: Peak Stats (populated now if already in start, or after fetch) ──
        self._ps_tab_idx = -1
        self._build_peak_stats_tab(start.get("peak_stats"))

        # ── Tab 4: Raw start doc ──────────────────────────────────────────────
        raw_widget   = QWidget()
        raw_lay      = QVBoxLayout(raw_widget)
        self._raw_txt = QTextEdit()
        self._raw_txt.setReadOnly(True)
        self._raw_txt.setFont(QFont("Courier", 9))
        self._raw_txt.setPlainText(_json.dumps(start, indent=2, default=str))
        raw_lay.addWidget(self._raw_txt)
        self._tabs.addTab(raw_widget, "Start Doc (raw)")

        # ── Buttons ───────────────────────────────────────────────────────────
        btn_row  = QHBoxLayout()
        btn_copy = QPushButton("Copy metadata")
        btn_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self._meta_txt.toPlainText()))
        btn_row.addWidget(btn_copy)
        btn_row.addStretch()
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.close)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)

        # ── Fetch complete start doc in background ────────────────────────────
        if mongo_profile:
            self._fetcher = _FullStartFetcher(
                host    = mongo_profile.get("mongo_host", "localhost"),
                port    = int(mongo_profile.get("mongo_port", 27017)),
                db_name = mongo_profile.get("mongo_db", ""),
                uid     = uid,
                parent  = self,
            )
            self._fetcher.ready.connect(self._on_full_start)
            self._fetcher.start()

    def _build_peak_stats_tab(self, peak_stats: dict | None):
        """Build (or replace) the Peak Stats tab."""
        if not peak_stats:
            return
        if self._ps_tab_idx >= 0:
            self._tabs.removeTab(self._ps_tab_idx)
        insert_at = self._tabs.count() - 1   # before "Start Doc (raw)"
        ps_widget = QWidget()
        ps_lay    = QVBoxLayout(ps_widget)
        ps_table  = QTableWidget(0, 7)
        ps_table.setHorizontalHeaderLabels(
            ["Signal", "Center", "FWHM", "COM", "Max pos", "Max val", "Min val"])
        ps_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        ps_table.setAlternatingRowColors(True)
        ps_table.verticalHeader().setVisible(False)
        hh = ps_table.horizontalHeader()
        for i in range(7):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        for signal, st in peak_stats.items():
            r = ps_table.rowCount()
            ps_table.insertRow(r)
            ps_table.setItem(r, 0, QTableWidgetItem(signal))
            ps_table.setItem(r, 1, QTableWidgetItem(_fmt(st.get("cen"))))
            ps_table.setItem(r, 2, QTableWidgetItem(_fmt(st.get("fwhm"))))
            ps_table.setItem(r, 3, QTableWidgetItem(_fmt(st.get("com"))))
            ps_table.setItem(r, 4, QTableWidgetItem(_fmt(st.get("max_pos"))))
            ps_table.setItem(r, 5, QTableWidgetItem(_fmt(st.get("max_val"))))
            ps_table.setItem(r, 6, QTableWidgetItem(_fmt(st.get("min_val"))))
        ps_lay.addWidget(ps_table, 1)
        self._ps_tab_idx = self._tabs.insertTab(insert_at, ps_widget, "Peak Stats")

    def _on_full_start(self, full_doc: dict):
        """Called by _FullStartFetcher when the complete start doc is ready."""
        import json as _json
        if not full_doc:
            return
        self._meta_txt.setPlainText(
            self._format_metadata(full_doc, self._stop, self._seq_num)
        )
        self._raw_txt.setPlainText(_json.dumps(full_doc, indent=2, default=str))
        ps = full_doc.get("peak_stats")
        if ps:
            self._build_peak_stats_tab(ps)

    def _format_metadata(self, start: dict, stop: dict, seq_num: int) -> str:
        ts_start = start.get("time", 0)
        ts_stop  = stop.get("time", 0) if stop else 0
        dur = f"{ts_stop - ts_start:.2f} s" if ts_start and ts_stop else "—"
        lines = [
            f"Scan #        : {seq_num}",
            f"Plan          : {start.get('plan_name', '—')}",
            f"UID           : {start.get('uid', '—')}",
            f"Scan ID       : {start.get('scan_id', '—')}",
            f"Status        : {(stop or {}).get('exit_status', 'running')}",
            f"Start         : {datetime.fromtimestamp(ts_start).strftime('%Y-%m-%d %H:%M:%S') if ts_start else '—'}",
            f"Stop          : {datetime.fromtimestamp(ts_stop).strftime('%Y-%m-%d %H:%M:%S') if ts_stop else '—'}",
            f"Duration      : {dur}",
            f"Num events    : {(stop or {}).get('num_events', {}).get('primary', '—')}",
            f"Motors        : {', '.join(start.get('motors', [])) or '—'}",
            f"Detectors     : {', '.join(start.get('detectors', [])) or '—'}",
        ]
        sample = start.get("sample_name", "")
        if sample:
            lines.append(f"Sample        : {sample}")
        exp = start.get("exp_dir", "")
        if exp:
            lines.append(f"Exp dir       : {exp}")
        # extra md keys
        skip = {"uid", "time", "plan_name", "scan_id", "motors", "detectors",
                "sample_name", "exp_dir", "hints", "plan_args", "plan_pattern",
                "plan_type", "peak_stats"}
        extras = {k: v for k, v in start.items() if k not in skip}
        if extras:
            lines.append("")
            lines.append("─── Extra metadata ───")
            for k, v in extras.items():
                lines.append(f"{k:<14}: {v}")
        ps = start.get("peak_stats")
        if ps:
            lines.append("")
            lines.append("─── Peak stats ───")
            for sig, st in ps.items():
                cen  = st.get("cen")
                fwhm = st.get("fwhm")
                com  = st.get("com")
                mxv  = st.get("max_val")
                mxp  = st.get("max_pos")
                lines.append(
                    f"{sig:<14}: cen={_fmt(cen)}  FWHM={_fmt(fwhm)}"
                    f"  COM={_fmt(com)}  max={_fmt(mxv)}@{_fmt(mxp)}"
                )
        return "\n".join(lines)

    def _populate_data_table(self, stream_name: str):
        sdata = self._streams.get(stream_name, {})
        data_keys = sdata.get("data_keys", {})
        fields = [k for k in data_keys if k in sdata]
        time_arr = sdata.get("time", np.array([]))
        n = len(time_arr)
        if not n:
            self._data_table.setRowCount(0)
            self._data_table.setColumnCount(0)
            return

        cols = ["seq_num", "time"] + fields
        self._data_table.setColumnCount(len(cols))
        self._data_table.setHorizontalHeaderLabels(cols)
        self._data_table.setRowCount(n)

        hh = self._data_table.horizontalHeader()
        for i in range(len(cols)):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)

        for i in range(n):
            self._data_table.setItem(i, 0, QTableWidgetItem(str(i + 1)))
            t_str = datetime.fromtimestamp(float(time_arr[i])).strftime("%H:%M:%S.%f")[:-3]
            self._data_table.setItem(i, 1, QTableWidgetItem(t_str))
            for j, f in enumerate(fields):
                arr = sdata.get(f, [])
                v = arr[i] if i < len(arr) else ""
                try:
                    txt = f"{float(v):.6g}"
                except (TypeError, ValueError):
                    txt = str(v)
                item = QTableWidgetItem(txt)
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self._data_table.setItem(i, j + 2, item)


def _fmt(v, spec=".5g"):
    return "—" if v is None else format(float(v), spec)


# ── Motor reproducibility dialog ───────────────────────────────────────────────

class _MotorReproDialog(QDialog):
    """Show peak-position reproducibility across repeated scans."""

    def __init__(self, x_field, y_field, results, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Motor Reproducibility — {x_field}")
        self.setMinimumSize(720, 580)

        positions = np.array([r["x_peak"] for r in results])
        indices   = np.arange(len(positions), dtype=float)
        mean_pos  = float(np.mean(positions))
        std_pos   = float(np.std(positions, ddof=1)) if len(positions) > 1 else 0.0
        pp        = float(positions.max() - positions.min())
        rms       = float(np.sqrt(np.mean((positions - mean_pos) ** 2)))
        coeffs    = np.polyfit(indices, positions, 1) if len(positions) >= 2 else [0.0, mean_pos]
        drift_per_scan = float(coeffs[0])

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        # ── Summary line ─────────────────────────────────────────────────────
        txt = (
            f"<b>Peak position reproducibility for <i>{x_field}</i>"
            f" (N={len(results)}, field: {y_field})</b><br>"
            f"Mean = {mean_pos:.5f} &nbsp;|&nbsp; "
            f"Std = {std_pos:.5f} &nbsp;|&nbsp; "
            f"Peak-to-peak = {pp:.5f} &nbsp;|&nbsp; "
            f"RMS = {rms:.5f} &nbsp;|&nbsp; "
            f"Drift = {drift_per_scan*1e3:.3f} &times;10⁻³ / scan"
        )
        lbl = QLabel(txt)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        # ── Scatter plot ─────────────────────────────────────────────────────
        if PG_AVAILABLE:
            pw = pg.PlotWidget(background="#1e1e1e")
            pw.setLabel("left", x_field)
            pw.setLabel("bottom", "Scan index (oldest → newest)")
            pw.showGrid(x=True, y=True, alpha=0.3)
            pw.setFixedHeight(220)

            # ±1σ fill
            uf = pw.plot(indices, np.full_like(indices, mean_pos + std_pos), pen=None)
            lf = pw.plot(indices, np.full_like(indices, mean_pos - std_pos), pen=None)
            pw.addItem(pg.FillBetweenItem(uf, lf, brush=pg.mkBrush(100, 210, 130, 70)))

            # Mean line
            pw.addItem(pg.InfiniteLine(
                pos=mean_pos, angle=0,
                pen=pg.mkPen("#69db7c", width=2, style=Qt.PenStyle.DashLine),
                label=f"mean = {mean_pos:.4f}",
                labelOpts={"color": "#69db7c", "position": 0.92},
            ))

            # Drift line
            if abs(drift_per_scan) > 1e-9:
                pw.plot(
                    indices, np.polyval(coeffs, indices),
                    pen=pg.mkPen("#ff6b6b", width=1, style=Qt.PenStyle.DashDotLine),
                )

            # Data points
            colors = [
                "#ff6b6b" if abs(p - mean_pos) > std_pos else "#4dabf7"
                for p in positions
            ]
            for i, (xi, yi, c) in enumerate(zip(indices, positions, colors)):
                sc = pg.ScatterPlotItem(
                    x=[xi], y=[yi], size=10,
                    pen=pg.mkPen("#ffffff", width=0.5),
                    brush=pg.mkBrush(c),
                )
                sc.setToolTip(results[i]["label"])
                pw.addItem(sc)

            layout.addWidget(pw)

        # ── Table ─────────────────────────────────────────────────────────────
        table = QTableWidget(len(results), 3)
        table.setHorizontalHeaderLabels(["Scan", "Peak position", "Δ from mean"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        for i, r in enumerate(results):
            table.setItem(i, 0, QTableWidgetItem(r["label"]))
            table.setItem(i, 1, QTableWidgetItem(f"{r['x_peak']:.5f}"))
            dev = r["x_peak"] - mean_pos
            dev_item = QTableWidgetItem(f"{dev:+.5f}")
            dev_item.setForeground(QColor("#ff6b6b" if abs(dev) > std_pos else "#aaffaa"))
            table.setItem(i, 2, dev_item)
        layout.addWidget(table)

        # ── Close button ─────────────────────────────────────────────────────
        btn = QPushButton("Close")
        btn.clicked.connect(self.accept)
        layout.addWidget(btn, alignment=Qt.AlignmentFlag.AlignRight)


def _ask_move_position(parent, motor_name, x_clicked, cen, com, x_field=""):
    """Dialog offering move-to choices: clicked position, CEN, COM. Returns float or None."""
    dlg = QDialog(parent)
    dlg.setWindowTitle("Move Motor")
    lay = QVBoxLayout(dlg)
    lay.setSpacing(6)

    info = QLabel(f"Move  <b>{motor_name}</b>  to:")
    info.setTextFormat(Qt.TextFormat.RichText)
    lay.addWidget(info)
    if x_field and x_field != motor_name:
        sub = QLabel(f"<small>(X-axis signal: {x_field})</small>")
        sub.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(sub)

    chosen = [None]

    def _btn(label, value, color=None):
        b = QPushButton(label)
        if color:
            b.setStyleSheet(f"color: {color}; font-weight: bold;")
        b.clicked.connect(lambda: (chosen.__setitem__(0, value), dlg.accept()))
        lay.addWidget(b)

    _btn(f"Clicked position  ({x_clicked:.6g})", x_clicked)
    if cen is not None:
        _btn(f"CEN  ({cen:.6g})", cen, "#e08a00")
    if com is not None:
        _btn(f"COM  ({com:.6g})", com, "#00ccff")

    cancel = QPushButton("Cancel")
    cancel.clicked.connect(dlg.reject)
    lay.addWidget(cancel)

    dlg.exec()
    return chosen[0]


# ── Main tab ───────────────────────────────────────────────────────────────────

class _BaselineDialog(QDialog):
    """Stand-alone window around _BaselinePanel (used by the plot view's Baseline… button)."""

    def __init__(self, run_data_list: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Baseline — positioner values at the start of the scan")
        self.resize(900, 560)
        lay = QVBoxLayout(self)
        lay.addWidget(_BaselinePanel(run_data_list))


class _BaselinePanel(QWidget):
    """Positioner values read at the start (and end) of each run (``baseline`` stream)."""

    def __init__(self, run_data_list: list, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        # columns: one "start" (+ "end" when present) per run that has a baseline stream
        self._cols = []      # (header, {field: value}, differs_from_first_start_check)
        self._sources = {}
        for rd in run_data_list:
            bl = (rd.get("streams") or {}).get("baseline")
            if not bl:
                continue
            for k, dk in (bl.get("data_keys") or {}).items():
                self._sources.setdefault(k, (dk or {}).get("source", ""))
            fields = [k for k in bl if k not in ("time", "data_keys")]
            n = len(bl.get("time", []))
            label = (rd.get("label") or rd.get("uid", "")[:8]).strip()
            for i, tag in ((0, "start"), (n - 1, "end")):
                if i < 0 or (tag == "end" and n < 2):
                    continue
                self._cols.append((f"{label}\n{tag}", {f: bl[f][i] for f in fields}))

        if not self._cols:
            lay.addWidget(QLabel(
                "The selected run(s) have no baseline stream.\n\n"
                "Baseline is recorded by runs started after the RE Manager was restarted with the "
                "updated startup script (disable with EASY_BLUESKY_BASELINE=0)."))
            return

        top = QHBoxLayout()
        top.addWidget(QLabel("Filter:"))
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("device or signal name…")
        self._filter.textChanged.connect(self._apply_filter)
        top.addWidget(self._filter)
        self._chk_sp = QCheckBox("Show setpoints")
        self._chk_sp.toggled.connect(self._apply_filter)
        top.addWidget(self._chk_sp)
        self._chk_diff = QCheckBox("Only rows that differ")
        self._chk_diff.setToolTip("Hide signals with the same value in every column")
        self._chk_diff.toggled.connect(self._apply_filter)
        top.addWidget(self._chk_diff)
        btn_copy = QPushButton("Copy table")
        btn_copy.clicked.connect(self._copy)
        top.addWidget(btn_copy)
        lay.addLayout(top)

        names = sorted({f for _h, d in self._cols for f in d})
        self._names = names
        self._table = QTableWidget(len(names), len(self._cols) + 2)
        self._table.setHorizontalHeaderLabels(["Signal", "Source (PV)"] + [h for h, _d in self._cols])
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        for r, nm in enumerate(names):
            self._table.setItem(r, 0, QTableWidgetItem(nm))
            self._table.setItem(r, 1, QTableWidgetItem(self._sources.get(nm, "")))
            vals = [d.get(nm) for _h, d in self._cols]
            first = self._fmt(vals[0])
            for c, v in enumerate(vals):
                it = QTableWidgetItem(self._fmt(v))
                it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if c and self._fmt(v) != first:
                    it.setForeground(QColor("#e8a838"))       # changed vs the first column
                self._table.setItem(r, c + 2, it)
        hdr = self._table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.resizeColumnsToContents()
        lay.addWidget(self._table, 1)
        self._info = QLabel("Orange = differs from the first column.")
        self._info.setObjectName("dim_text")
        lay.addWidget(self._info)
        self._apply_filter()

    @staticmethod
    def _fmt(v) -> str:
        if v is None:
            return ""
        try:
            f = float(v)
            return f"{f:.6g}"
        except (TypeError, ValueError):
            return str(v)

    def _apply_filter(self, *_):
        text = self._filter.text().strip().lower()
        show_sp = self._chk_sp.isChecked()
        only_diff = self._chk_diff.isChecked()
        for r, nm in enumerate(self._names):
            hide = False
            if text and text not in nm.lower():
                hide = True
            if not show_sp and nm.endswith("_setpoint"):
                hide = True
            if only_diff and not hide:
                vals = {self._table.item(r, c).text() for c in range(2, self._table.columnCount())}
                hide = len(vals) <= 1
            self._table.setRowHidden(r, hide)

    def _copy(self):
        rows = []
        cols = self._table.columnCount()
        rows.append("\t".join(self._table.horizontalHeaderItem(c).text().replace("\n", " ")
                              for c in range(cols)))
        for r in range(self._table.rowCount()):
            if not self._table.isRowHidden(r):
                rows.append("\t".join(self._table.item(r, c).text() for c in range(cols)))
        QApplication.clipboard().setText("\n".join(rows))
        self._info.setText("Copied to clipboard.")


class MongoDataBrowserTab(QWidget):
    """Browse bluesky runs stored in MongoDB; supports multi-run selection,
    common-column overlay plotting, experiment filtering, and HDF5 export."""

    COLORS = PLOT_COLORS

    move_requested    = Signal(str, float)           # (motor_name, target_position) — 1D
    move_2d_requested = Signal(str, float, str, float)  # (x_motor, x_val, y_motor, y_val)

    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self._settings       = settings
        self._runs: list     = []       # raw run dicts from _RunListFetcher
        self._run_data_list  = []       # [{uid, label, streams}] for selected rows
        self._run_fetcher    = None
        self._data_fetcher   = None
        self._hdf5_exporter  = None
        self._btn_export_exp = None
        self._curves: dict      = {}
        self._error_items: dict = {}   # pg.ErrorBarItem per curve
        self._fit_curves: dict       = {}   # fit overlay curves {label: PlotDataItem}
        self._fit_texts: list        = []   # pg.TextItem annotations for fit results
        self._fit_items_cache: list  = []   # raw fit data for redrawing on transform change
        self._fit_preview_curve      = None   # live preview PlotDataItem (dotted)
        self._fit_dlg                = None   # open FitParamsDialog (non-modal ref)
        self._fit_datasets: list     = []     # datasets passed to the open dialog
        self._fit_key: str           = ""     # key identifying current dataset selection
        self._saved_fit_states: dict = {}     # {fit_key: {model_name, bg_name, params}}
        self._active_exp_dir = ""       # current experiment filter
        self._uid_scan_num: dict = {}          # uid → scan_num from plans_log.jsonl
        self._running_uid_scan_num: dict = {}  # uid → scan_num for currently running scan
        self._saved_x: str   = ""       # last X field key — restored on run switch
        self._saved_y: set   = set()    # last checked Y field names — restored on run switch
        self._crosshair_cleanup = None
        self._stat_lines: list  = []   # pg.InfiniteLine markers for cen / COM
        self._cen_val: float | None = None   # last computed centroid (for move dialog)
        self._com_val: float | None = None   # last computed COM      (for move dialog)
        self._fill_items: list  = []   # pg.FillBetweenItem for ±σ bands
        self._mean_curves: list = []   # mean PlotDataItems on main plot
        self._stats_panel       = None # secondary PlotWidget for RSD
        self._stats_label       = None # QLabel showing χ² results
        self._stats_cb          = None # checkbox reference (set in _build_ui)
        self._repro_btn         = None # Motor Repro button (set in _build_ui)
        self._map_mode       = False
        self._2d_map_data    = None   # (xs, ys, zs, x_field, z_field, scan_labels)
        self._load_prog_bar  = None   # set in _build_ui
        self._fetch_timer    = QTimer(self)
        self._fetch_timer.setSingleShot(True)
        self._fetch_timer.timeout.connect(self._schedule_data_fetch)

        self._build_ui()
        self._populate_profile_combo()

    # ── UI construction ────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # ── Top bar: profile / DB / experiment filter ─────────────────────────
        top = QHBoxLayout()
        top.addWidget(QLabel("Profile:"))

        self._profile_combo = QComboBox()
        self._profile_combo.setMinimumWidth(160)
        self._profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        top.addWidget(self._profile_combo)

        self._db_label = QLabel("")
        self._db_label.setObjectName("dim_text")
        top.addWidget(self._db_label, 1)

        top.addWidget(_vline())

        self._exp_label = QLabel("All experiments")
        self._exp_label.setObjectName("dim_text")
        self._exp_label.setMinimumWidth(200)
        top.addWidget(self._exp_label)

        self._show_all_cb = QCheckBox("All runs")
        self._show_all_cb.setToolTip(
            "When unchecked, only runs from the active experiment are shown"
        )
        self._show_all_cb.toggled.connect(self._fetch_runs)
        top.addWidget(self._show_all_cb)

        top.addWidget(QLabel("Max:"))
        self._max_combo = QComboBox()
        for label, val in (("100", 100), ("300", 300), ("1000", 1000),
                           ("3000", 3000), ("All", 0)):
            self._max_combo.addItem(label, val)
        self._max_combo.setCurrentIndex(2)       # 1000
        self._max_combo.setToolTip(
            "Maximum number of runs to load (newest first). "
            "'All' loads every run — can be slow on a large database."
        )
        self._max_combo.currentIndexChanged.connect(lambda _i: self._fetch_runs())
        top.addWidget(self._max_combo)

        btn_refresh = QPushButton("↻  Refresh")
        btn_refresh.setFixedHeight(28)
        btn_refresh.clicked.connect(self._fetch_runs)
        top.addWidget(btn_refresh)

        root.addLayout(top)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        root.addWidget(sep)

        # ── Main splitter ─────────────────────────────────────────────────────
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ── Left: run table + info ─────────────────────────────────────────────
        left = QWidget()
        left.setMinimumWidth(320)
        left.setMaximumWidth(500)
        llayout = QVBoxLayout(left)
        llayout.setContentsMargins(0, 0, 0, 0)
        llayout.setSpacing(4)

        self._run_table = QTableWidget(0, 6)
        self._run_table.setHorizontalHeaderLabels(
            ["Scan #", "Plan", "Date / Time", "Status", "Points", "Detectors"]
        )
        hh = self._run_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self._run_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._run_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self._run_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._run_table.verticalHeader().setVisible(False)
        self._run_table.setAlternatingRowColors(True)
        self._run_table.itemSelectionChanged.connect(self._on_run_selected)
        self._run_table.cellDoubleClicked.connect(self._on_run_double_clicked)
        llayout.addWidget(self._run_table, 1)

        info_frame = QFrame()
        info_frame.setFrameShape(QFrame.Shape.StyledPanel)
        info_lay = QVBoxLayout(info_frame)
        info_lay.setContentsMargins(6, 4, 6, 4)
        info_lay.setSpacing(2)
        self._info_label = QLabel("Select a run to see details.")
        self._info_label.setWordWrap(True)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(10)
        self._info_label.setFont(mono)
        info_lay.addWidget(self._info_label)
        llayout.addWidget(info_frame)

        splitter.addWidget(left)

        # ── Right: compact toolbar + plot ─────────────────────────────────────
        right   = QWidget()
        rlayout = QVBoxLayout(right)
        rlayout.setContentsMargins(0, 0, 0, 0)
        rlayout.setSpacing(2)

        # ── Shared top bar: Stream, X, Screenshot ─────────────────────────────
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(2, 2, 2, 2)
        top_bar.setSpacing(4)

        top_bar.addWidget(QLabel("Stream:"))
        self._stream_combo = QComboBox()
        self._stream_combo.setMinimumWidth(90)
        self._stream_combo.setMaximumWidth(180)
        self._stream_combo.setFixedHeight(26)
        self._stream_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._stream_combo.setToolTip("Event stream")
        self._stream_combo.currentIndexChanged.connect(self._on_stream_changed)
        top_bar.addWidget(self._stream_combo)

        top_bar.addWidget(_vline())
        top_bar.addWidget(QLabel("X:"))
        self._x_combo = QComboBox()
        self._x_combo.setMinimumWidth(120)
        self._x_combo.setMaximumWidth(240)
        self._x_combo.setFixedHeight(26)
        self._x_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._x_combo.setToolTip("X axis signal")
        self._x_combo.currentIndexChanged.connect(self._auto_plot)
        top_bar.addWidget(self._x_combo)

        top_bar.addWidget(_vline())
        btn_screenshot = QPushButton("Screenshot")
        btn_screenshot.setFixedHeight(26)
        btn_screenshot.setToolTip("Copy plot to clipboard")
        btn_screenshot.clicked.connect(self._save_screenshot)
        top_bar.addWidget(btn_screenshot)
        btn_baseline = QPushButton("Baseline…")
        btn_baseline.setFixedHeight(26)
        btn_baseline.setToolTip("Positioner values at the start/end of the selected run(s) "
                                "(the 'baseline' stream)")
        btn_baseline.clicked.connect(self._show_baseline)
        top_bar.addWidget(btn_baseline)
        top_bar.addStretch()
        rlayout.addLayout(top_bar)

        # ── Mode tabs: 1D Plot / 2D Map ────────────────────────────────────────
        self._mode_tabs = QTabBar()
        self._mode_tabs.setDocumentMode(True)

        # Tab 0 — 1D Plot controls
        _tab_1d = QWidget()
        _1d_bar = QHBoxLayout(_tab_1d)
        _1d_bar.setContentsMargins(4, 2, 4, 2)
        _1d_bar.setSpacing(4)

        _1d_bar.addWidget(QLabel("Norm:"))
        self._norm_combo = QComboBox()
        self._norm_combo.setMinimumWidth(100)
        self._norm_combo.setMaximumWidth(220)
        self._norm_combo.setFixedHeight(26)
        self._norm_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._norm_combo.setToolTip("Divide Y by this signal")
        self._norm_combo.addItem("None", userData=None)
        self._norm_combo.currentIndexChanged.connect(self._auto_plot)
        _1d_bar.addWidget(self._norm_combo)

        # Log Y / Errors / Deriv live in the bottom bar beside the crosshair label.
        self._log_y_cb = QCheckBox("Log Y")
        self._log_y_cb.stateChanged.connect(self._auto_plot)

        self._err_cb = QCheckBox("± Errors")
        self._err_cb.setToolTip(
            "Overlay Poisson √N error bars (propagated through normalization;\n"
            "converted to log₁₀ space when Log Y is active)"
        )
        self._err_cb.stateChanged.connect(self._auto_plot)

        self._deriv_combo = QComboBox()
        self._deriv_combo.addItems(["—", "dy/dx", "d²y/dx²"])
        self._deriv_combo.setFixedHeight(22)
        self._deriv_combo.setFixedWidth(90)
        self._deriv_combo.setToolTip(
            "Derivative transform applied to data and fit curves after normalization.\n"
            "Uses central differences (np.gradient) — no x-shift, same point count."
        )
        self._deriv_combo.currentIndexChanged.connect(self._auto_plot)

        self._smooth = SmoothControls()
        self._smooth.changed.connect(self._auto_plot)

        _1d_bar.addWidget(_vline())
        _1d_bar.addWidget(QLabel("Fit:"))
        self._fit_model_combo = QComboBox()
        self._fit_model_combo.addItem("None")
        self._fit_model_combo.insertSeparator(self._fit_model_combo.count())
        for m in _peak_fit.PEAK_MODELS:
            self._fit_model_combo.addItem(m)
        self._fit_model_combo.insertSeparator(self._fit_model_combo.count())
        for m in _peak_fit.STEP_MODELS:
            self._fit_model_combo.addItem(m)
        self._fit_model_combo.setCurrentText(_peak_fit.PEAK_MODELS[0])
        self._fit_model_combo.setFixedHeight(26)
        self._fit_model_combo.setToolTip("Peak/step model for curve fitting")
        _1d_bar.addWidget(self._fit_model_combo)

        bg_lbl = QLabel("+ BG:")
        bg_lbl.setStyleSheet("font-size: 11px;")
        _1d_bar.addWidget(bg_lbl)
        self._fit_bg_combo = QComboBox()
        self._fit_bg_combo.setFixedHeight(26)
        self._fit_bg_combo.setMinimumWidth(80)
        self._fit_bg_combo.setMaximumWidth(110)
        for bg in _peak_fit.BACKGROUND_MODELS:
            self._fit_bg_combo.addItem(bg)
        self._fit_bg_combo.setToolTip("Background model added to the peak/step")
        _1d_bar.addWidget(self._fit_bg_combo)

        self._btn_fit = QPushButton("Fit")
        self._btn_fit.setFixedHeight(26)
        self._btn_fit.setToolTip("Fit a peak to the plotted data")
        self._btn_fit.clicked.connect(self._fit_peak)
        _1d_bar.addWidget(self._btn_fit)
        self._btn_clear_fit = QPushButton("✕")
        self._btn_clear_fit.setFixedSize(26, 26)
        self._btn_clear_fit.setToolTip("Clear fit overlays")
        self._btn_clear_fit.setEnabled(False)
        self._btn_clear_fit.clicked.connect(self._clear_fit_overlays)
        _1d_bar.addWidget(self._btn_clear_fit)

        _1d_bar.addWidget(_vline())
        self._btn_export_hdf5 = QPushButton("Export HDF5…")
        self._btn_export_hdf5.setFixedHeight(26)
        self._btn_export_hdf5.setToolTip(
            "Export selected run(s) to an HDF5 file readable by the HDF5 Viewer tab"
        )
        self._btn_export_hdf5.clicked.connect(self._export_hdf5)
        if not H5PY_AVAILABLE:
            self._btn_export_hdf5.setEnabled(False)
            self._btn_export_hdf5.setToolTip("pip install h5py to enable HDF5 export")
        _1d_bar.addWidget(self._btn_export_hdf5)

        self._btn_export_exp = QPushButton("Export Exp…")
        self._btn_export_exp.setFixedHeight(26)
        self._btn_export_exp.setToolTip(
            "Export ALL currently-displayed runs to a single HDF5 file\n"
            "(respects the experiment filter when active)"
        )
        self._btn_export_exp.clicked.connect(self._export_experiment_hdf5)
        if not H5PY_AVAILABLE:
            self._btn_export_exp.setEnabled(False)
        _1d_bar.addWidget(self._btn_export_exp)
        _1d_bar.addStretch()

        self._mode_tabs.addTab("1D Plot")
        self._mode_tabs.addTab("2D Map")
        self._mode_tabs.currentChanged.connect(self._on_mode_tab_changed)
        rlayout.addWidget(self._mode_tabs)
        self._1d_controls = _tab_1d
        rlayout.addWidget(self._1d_controls)

        self._coord_label = QLabel("")
        self._coord_label.setObjectName("dim_text")
        self._coord_label.setStyleSheet(
            "font-size: 11px; padding: 2px 4px;"
            " font-family: Menlo, Consolas, Monaco, 'Courier New';"
        )

        # Y list on the right of the plot (in a resizable splitter)
        self._y_list = QListWidget()
        self._y_list.setMinimumWidth(100)
        self._y_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._y_list.setToolTip("Y signals — click to select, Ctrl+click to add/remove, Shift+click to range-select")
        self._y_list.itemSelectionChanged.connect(self._auto_plot)
        y_lbl = QLabel("Y signals")
        y_lbl.setObjectName("dim_text")
        y_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        y_container = QWidget()
        y_layout = QVBoxLayout(y_container)
        y_layout.setSpacing(2)
        y_layout.setContentsMargins(4, 0, 0, 0)
        y_layout.addWidget(y_lbl)
        y_layout.addWidget(self._y_list, 1)

        if PG_AVAILABLE:
            self._plot_widget = pg.PlotWidget(background="#1e1e1e")
            self._plot_widget.showGrid(x=True, y=True, alpha=0.3)
            self._plot_widget.addLegend()
            self._plot_widget.scene().sigMouseClicked.connect(self._on_plot_clicked)
            self._crosshair_cleanup = setup_crosshair(
                self._plot_widget, self._coord_label, lambda: self._curves
            )
            plot_area = self._plot_widget

            self._stats_panel = pg.PlotWidget(background="#1e1e1e")
            self._stats_panel.showGrid(x=True, y=True, alpha=0.3)
            self._stats_panel.setLabel("left", "RSD (%)")
            self._stats_panel.setMaximumHeight(160)
            self._stats_panel.setVisible(False)
        else:
            self._plot_widget = None
            plot_area = QLabel("pyqtgraph not available — pip install pyqtgraph")

        self._stats_label = QLabel("")
        self._stats_label.setWordWrap(True)
        self._stats_label.setStyleSheet("font-size: 10px; color: #e0e0e0; padding: 2px 4px;")
        self._stats_label.setVisible(False)

        plot_splitter = QSplitter(Qt.Orientation.Horizontal)
        plot_splitter.addWidget(plot_area)
        plot_splitter.addWidget(y_container)
        plot_splitter.setSizes([720, 180])
        plot_splitter.setStretchFactor(0, 1)
        plot_splitter.setStretchFactor(1, 0)

        self._vplot_splitter = QSplitter(Qt.Orientation.Vertical)
        self._vplot_splitter.addWidget(plot_splitter)
        if self._stats_panel:
            self._vplot_splitter.addWidget(self._stats_panel)
            self._vplot_splitter.setStretchFactor(0, 1)
            self._vplot_splitter.setStretchFactor(1, 0)

        self._2d_widget = TwoDMapWidget(parent=self)
        self._2d_widget.selection_changed.connect(self._update_2d_plot)
        self._2d_widget.move_2d_requested.connect(self.move_2d_requested)

        self._btn_save_2d = QPushButton("Save 2D…")
        self._btn_save_2d.setFixedHeight(26)
        self._btn_save_2d.setVisible(False)
        self._btn_save_2d.setToolTip("Save multi-scan 2D map as CSV (x, scan_index, z)")
        self._btn_save_2d.clicked.connect(self._save_2d_map)
        self._2d_widget.add_to_ctrl_row(self._btn_save_2d)

        self._plot_stack = QStackedWidget()
        self._plot_stack.addWidget(self._vplot_splitter)  # index 0 → 1D
        self._plot_stack.addWidget(self._2d_widget)        # index 1 → 2D
        rlayout.addWidget(self._plot_stack, 1)
        # _stats_label removed from layout — chi² text is shown as the RSD panel title

        # ── Bottom bar: crosshair coords + display transforms ─────────────────
        bot_bar = QHBoxLayout()
        bot_bar.setContentsMargins(0, 2, 0, 0)
        bot_bar.setSpacing(6)
        bot_bar.addWidget(self._coord_label, 1)
        bot_bar.addWidget(_vline())
        bot_bar.addWidget(self._log_y_cb)
        bot_bar.addWidget(self._err_cb)
        bot_bar.addWidget(_vline())
        lbl_deriv = QLabel("Deriv:")
        lbl_deriv.setStyleSheet("font-size: 11px;")
        bot_bar.addWidget(lbl_deriv)
        bot_bar.addWidget(self._deriv_combo)
        bot_bar.addWidget(_vline())
        bot_bar.addWidget(self._smooth)
        bot_bar.addWidget(_vline())
        self._stats_cb = QCheckBox("Stats")
        self._stats_cb.setToolTip("Show mean ± σ band and RSD panel (≥2 runs selected)")
        self._stats_cb.stateChanged.connect(self._auto_plot)
        bot_bar.addWidget(self._stats_cb)
        self._repro_btn = QPushButton("Motor Repro…")
        self._repro_btn.setToolTip(
            "Show peak-position reproducibility across repeated scans (≥2 runs)"
        )
        self._repro_btn.setEnabled(False)
        self._repro_btn.clicked.connect(self._show_motor_repro)
        bot_bar.addWidget(self._repro_btn)
        rlayout.addLayout(bot_bar)

        self._load_prog_bar = QProgressBar()
        self._load_prog_bar.setFixedHeight(4)
        self._load_prog_bar.setTextVisible(False)
        self._load_prog_bar.setVisible(False)
        rlayout.addWidget(self._load_prog_bar)

        splitter.addWidget(right)
        splitter.setSizes([400, 900])
        root.addWidget(splitter, 1)

        self._status_label = QLabel("")
        self._status_label.setWordWrap(True)
        root.addWidget(self._status_label)

    # ── Profile management ─────────────────────────────────────────────────────

    def _populate_profile_combo(self):
        active   = self._settings.get("active_profile", "")
        profiles = [
            p for p in self._settings.get("profiles", [])
            if p.get("mongo_db", "").strip()
        ]
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        active_idx = 0
        for i, p in enumerate(profiles):
            self._profile_combo.addItem(p["name"], userData=p)
            if p["name"] == active:
                active_idx = i
        self._profile_combo.blockSignals(False)

        if not profiles:
            self._db_label.setText(
                "No profiles with MongoDB configured.  "
                "Add a Database name in File → Connection Settings."
            )
            self._profile_combo.setEnabled(False)
            return

        self._profile_combo.setEnabled(True)
        self._profile_combo.setCurrentIndex(active_idx)
        self._on_profile_changed(active_idx)

    def update_settings(self, settings: dict):
        self._settings = settings
        self._populate_profile_combo()

    def _current_profile(self):
        return self._profile_combo.currentData() or {}

    def _on_profile_changed(self, _idx: int):
        profile = self._current_profile()
        db   = profile.get("mongo_db",   "")
        host = profile.get("mongo_host", "") or "localhost"
        port = profile.get("mongo_port", 27017)
        if db:
            self._db_label.setText(f"  {db}  @  {host}:{port}")
            self._runs          = []
            self._run_data_list = []
            self._run_table.setRowCount(0)
            self._clear_axis_controls()
            self._fetch_runs()
        else:
            self._db_label.setText("  (no MongoDB configured)")

    # ── Experiment filter ──────────────────────────────────────────────────────

    def set_running_item(self, item: dict) -> None:
        """Track the currently running RE Manager item so its scan_num is available
        before plans_log.jsonl is written (i.e. while the scan is still running)."""
        # Clear previous entry whenever the running item changes
        self._running_uid_scan_num = {}
        if not item:
            return
        uid = item.get("item_uid", "")
        scan_num = ((item.get("kwargs") or {}).get("md") or {}).get("scan_num")
        if uid and scan_num is not None:
            self._running_uid_scan_num[uid] = int(scan_num)

    def set_active_experiment(self, exp_dir: str):
        """Called by the main window when the active experiment changes."""
        self._active_exp_dir = exp_dir
        name = Path(exp_dir).name if exp_dir else ""
        self._exp_label.setText(f"Exp: {name}" if name else "All experiments")
        self._show_all_cb.setChecked(False)   # auto-apply the filter
        self._fetch_runs()

    def refresh(self):
        """Re-fetch the run list (called after a scan completes)."""
        self._fetch_runs()

    # ── Run list ───────────────────────────────────────────────────────────────

    def _read_exp_run_uids(self) -> list:
        """Read run UIDs from the active experiment's plans_log.jsonl.

        Side-effect: populates self._uid_scan_num with uid→scan_num from the log
        so _on_runs_ready can show the same number the Plan Log shows.
        """
        self._uid_scan_num = {}
        if not self._active_exp_dir:
            return []
        log_file = Path(self._active_exp_dir) / "plans_log.jsonl"
        if not log_file.exists():
            return []
        uids = []
        try:
            import json as _json
            with open(log_file) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = _json.loads(line)
                        scan_num = entry.get("scan_num")
                        for uid in entry.get("run_uids", []):
                            uids.append(uid)
                            if scan_num is not None:
                                self._uid_scan_num[uid] = scan_num
                    except Exception:
                        pass
        except Exception:
            pass
        return uids

    def _fetch_runs(self):
        profile = self._current_profile()
        db   = profile.get("mongo_db",   "")
        host = profile.get("mongo_host", "") or "localhost"
        port = profile.get("mongo_port", 27017)
        if not db:
            return
        if self._run_fetcher and self._run_fetcher.isRunning():
            # Disconnect stale fetcher so its results don't populate the table
            # after the experiment has already changed, then let it finish quietly.
            try:
                self._run_fetcher.runs_ready.disconnect(self._on_runs_ready)
                self._run_fetcher.error.disconnect(self._on_fetch_error)
            except Exception:
                pass
            self._run_fetcher = None

        show_all   = self._show_all_cb.isChecked()
        exp_filter = "" if show_all else self._active_exp_dir
        if show_all:
            self._uid_scan_num = {}
            run_uids = []
        else:
            run_uids = self._read_exp_run_uids()   # also populates _uid_scan_num
        self._set_status("Fetching runs…", busy=True)
        self._run_fetcher = _RunListFetcher(
            host, int(port), db, limit=self._max_combo.currentData(),
            exp_dir_filter=exp_filter, run_uids=run_uids, parent=self,
        )
        self._run_truncated = False
        self._run_fetcher.truncated.connect(
            lambda t: setattr(self, "_run_truncated", t))
        self._run_fetcher.runs_ready.connect(self._on_runs_ready)
        self._run_fetcher.error.connect(self._on_fetch_error)
        self._run_fetcher.start()

    def _on_runs_ready(self, runs: list):
        self._runs = runs
        self._run_table.setRowCount(0)

        def _scan_num(run: dict, row: int) -> int:
            """Return scan_num consistent with the Plan Log.

            Priority: plans_log.jsonl mapping (by UID) → running item md →
            run_start["scan_num"] → positional fallback.
            """
            uid = run["start"].get("uid", "")
            from_log = self._uid_scan_num.get(uid)
            if from_log is not None:
                return from_log
            from_running = self._running_uid_scan_num.get(uid)
            if from_running is not None:
                return from_running
            return run["start"].get("scan_num") or (len(runs) - row)

        for row, run in enumerate(runs):
            start = run["start"]
            stop  = run["stop"]

            self._run_table.insertRow(row)

            seq_num = str(_scan_num(run, row))
            plan    = start.get("plan_name", "—")
            ts      = start.get("time", 0)
            dt_str  = (datetime.fromtimestamp(ts).strftime("%Y-%m-%d  %H:%M:%S")
                       if ts else "—")
            exit_st = stop.get("exit_status", "running" if not stop else "—")
            num_ev  = (str(stop.get("num_events", {}).get("primary", "—"))
                       if stop else "—")
            dets    = ", ".join(start.get("detectors", [])) or "—"

            if exit_st == "success":
                status_color, status_icon = "#2ca02c", "✓ success"
            elif exit_st in ("fail", "error"):
                status_color, status_icon = "#d62728", "✗ fail"
            elif exit_st == "abort":
                status_color, status_icon = "#ff7f0e", "⊘ abort"
            else:
                status_color, status_icon = "#888888", "… running"

            cols = [seq_num, plan, dt_str, status_icon, num_ev, dets]
            for col, text in enumerate(cols):
                item = QTableWidgetItem(text)
                if col in (0, 4):
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                if col == 3:
                    item.setForeground(QColor(status_color))
                self._run_table.setItem(row, col, item)

        n      = len(runs)
        suffix = (" (experiment)" if (self._active_exp_dir and
                                       not self._show_all_cb.isChecked()) else "")
        more = (" Older runs exist — raise Max or choose All."
                if getattr(self, "_run_truncated", False) else "")
        self._set_status(f"{n} run{'s' if n != 1 else ''} loaded{suffix}.{more}")

    def _on_fetch_error(self, msg: str):
        self._load_prog_bar.setVisible(False)
        self._set_status(f"Error: {msg}", error=True)

    # ── Run selection (debounced) ──────────────────────────────────────────────

    def _on_run_selected(self):
        rows = self._run_table.selectionModel().selectedRows()
        if not rows:
            self._info_label.setText("Select a run to see details.")
            self._run_data_list = []
            self._clear_axis_controls()
            self._clear_plot()
            return

        if len(rows) == 1:
            self._update_info_single(rows[0].row())
        else:
            self._info_label.setText(f"{len(rows)} runs selected.")

        self._fetch_timer.stop()
        self._fetch_timer.start(180)

    def _on_run_double_clicked(self, row: int, _col: int):
        if row >= len(self._runs):
            return
        run     = self._runs[row]
        seq_num = run["start"].get("scan_num") or (len(self._runs) - row)
        # Find matching run_data if already fetched
        uid = run["start"].get("uid", "")
        run_data = next(
            (rd for rd in self._run_data_list if rd.get("uid") == uid), None
        )
        dlg = _RunDetailDialog(run, run_data, seq_num,
                              mongo_profile=self._current_profile(), parent=self)
        dlg.show()

    def _update_info_single(self, row: int):
        if row >= len(self._runs):
            return
        run   = self._runs[row]
        start = run["start"]
        stop  = run["stop"]

        seq_num  = start.get("scan_num") or (len(self._runs) - row)
        plan     = start.get("plan_name", "—")
        ts_start = start.get("time", 0)
        ts_stop  = stop.get("time", 0) if stop else 0
        dur      = f"{ts_stop - ts_start:.1f} s" if ts_start and ts_stop else "—"
        motors   = ", ".join(start.get("motors", [])) or "—"
        dets     = ", ".join(start.get("detectors", [])) or "—"
        uid      = start.get("uid", "")[:8]
        exit_st  = stop.get("exit_status", "running") if stop else "running"

        self._info_label.setText(
            f"Scan #  : {seq_num}\n"
            f"Plan    : {plan}\n"
            f"Start   : {datetime.fromtimestamp(ts_start).strftime('%Y-%m-%d %H:%M:%S') if ts_start else '—'}\n"
            f"Duration: {dur}\n"
            f"Status  : {exit_st}\n"
            f"Motors  : {motors}\n"
            f"Dets    : {dets}\n"
            f"UID     : {uid}…"
        )

    def _schedule_data_fetch(self):
        """Debounce callback — launches the data fetcher for all selected rows."""
        rows = self._run_table.selectionModel().selectedRows()
        if not rows:
            return

        profile = self._current_profile()
        db   = profile.get("mongo_db",   "")
        host = profile.get("mongo_host", "") or "localhost"
        port = profile.get("mongo_port", 27017)
        if not db:
            return

        n = len(rows)
        self._set_status(f"Loading data for {n} run(s)…", busy=True)

        uid_labels = []
        for idx in rows:
            row = idx.row()
            if row >= len(self._runs):
                continue
            start   = self._runs[row]["start"]
            uid     = start.get("uid", "")
            seq_num = start.get("scan_num") or (len(self._runs) - row)
            plan    = start.get("plan_name", "?")
            uid_labels.append((uid, f"#{seq_num} {plan}"))

        if not uid_labels:
            return

        if self._data_fetcher and self._data_fetcher.isRunning():
            self._data_fetcher.terminate()

        self._data_fetcher = _MultiRunDataFetcher(
            host, int(port), db, uid_labels, parent=self
        )
        self._data_fetcher.data_ready.connect(self._on_data_ready)
        self._data_fetcher.error.connect(self._on_fetch_error)
        self._data_fetcher.progress.connect(self._on_load_progress)

        self._load_prog_bar.setRange(0, n)
        self._load_prog_bar.setValue(0)
        self._load_prog_bar.setVisible(True)
        self._set_status(f"Loading run 0 of {n}…", busy=True)

        self._data_fetcher.start()

    def _on_load_progress(self, done: int, total: int):
        self._load_prog_bar.setValue(done)
        self._set_status(f"Loading run {done} of {total}…", busy=True)

    def _on_data_ready(self, run_data_list: list):
        self._load_prog_bar.setVisible(False)
        self._run_data_list = run_data_list
        multi = len(run_data_list) >= 2
        if self._repro_btn:
            self._repro_btn.setEnabled(multi)
        self._populate_axis_controls()

        n_events = sum(
            len(v.get("time", []))
            for rd in run_data_list
            for v in rd.get("streams", {}).values()
        )
        n_runs = len(run_data_list)
        self._set_status(
            f"Data loaded — {n_runs} run(s), ~{n_events} total events."
        )
        rows = self._run_table.selectionModel().selectedRows()
        if len(rows) == 1 and rows[0].row() < len(self._runs):
            self._update_info_single(rows[0].row())

        if self._map_mode:
            self._populate_2d_columns()
            self._update_2d_plot()
        else:
            self._plot()

    # ── Axis controls ──────────────────────────────────────────────────────────

    def _clear_axis_controls(self):
        self._stream_combo.blockSignals(True)
        self._stream_combo.clear()
        self._stream_combo.blockSignals(False)
        self._x_combo.clear()
        self._y_list.clear()
        self._norm_combo.blockSignals(True)
        self._norm_combo.clear()
        self._norm_combo.addItem("None", userData=None)
        self._norm_combo.blockSignals(False)

    def _populate_axis_controls(self):
        if not self._run_data_list:
            self._clear_axis_controls()
            return

        # Streams present in ALL runs (intersection)
        stream_sets    = [set(rd["streams"].keys()) for rd in self._run_data_list]
        common_streams = stream_sets[0].intersection(*stream_sets[1:])

        self._stream_combo.blockSignals(True)
        self._stream_combo.clear()
        for s in sorted(common_streams):
            self._stream_combo.addItem(s)
        idx = self._stream_combo.findText("primary")
        if idx >= 0:
            self._stream_combo.setCurrentIndex(idx)
        self._stream_combo.blockSignals(False)
        self._update_field_lists()

    def _on_stream_changed(self, _idx: int):
        self._update_field_lists()
        self._auto_plot()

    def _update_field_lists(self):
        if not self._run_data_list:
            return
        stream = self._stream_combo.currentText()
        if not stream:
            return

        def numeric_fields(rd):
            sdata = rd["streams"].get(stream, {})
            return {
                k for k, v in sdata.items()
                if k not in ("time", "data_keys")
                and isinstance(v, np.ndarray)
                and v.dtype.kind in ("f", "i", "u")
            }

        runs_with_stream = [rd for rd in self._run_data_list if stream in rd["streams"]]
        if not runs_with_stream:
            return
        field_sets = [numeric_fields(rd) for rd in runs_with_stream]
        all_fields = set().union(*field_sets)

        seen = set()
        keys = []
        for rd in runs_with_stream:
            sdata = rd["streams"].get(stream, {})
            for k in sdata:
                if k not in ("time", "data_keys") and k in all_fields and k not in seen:
                    keys.append(k)
                    seen.add(k)

        # Save current selections before repopulating so they survive run switches
        cur_x = self._x_combo.currentData()
        if cur_x:
            self._saved_x = cur_x
        cur_y = {
            self._y_list.item(i).text()
            for i in range(self._y_list.count())
            if self._y_list.item(i).isSelected()
        }
        if cur_y:
            self._saved_y = cur_y

        # ── X ─────────────────────────────────────────────────────────────────
        self._x_combo.clear()
        self._x_combo.addItem("time (s)", userData="time")
        self._x_combo.addItem("sequence #", userData="seq_num")

        auto_motor = ""
        rows = self._run_table.selectionModel().selectedRows()
        if rows and rows[0].row() < len(self._runs):
            start = self._runs[rows[0].row()]["start"]
            dims  = start.get("hints", {}).get("dimensions", [])
            if dims:
                for f in (dims[0][0] if dims[0] else []):
                    if f in keys:
                        auto_motor = f
                        break
            if not auto_motor:
                motors = start.get("motors", [])
                if motors:
                    for k in keys:
                        if k == motors[0] or k.startswith(motors[0]):
                            auto_motor = k
                            break

        for k in sorted(keys):
            self._x_combo.addItem(k, userData=k)

        # Restore saved X if available; fall back to auto-detected motor
        restored_x = False
        if self._saved_x:
            for i in range(self._x_combo.count()):
                if self._x_combo.itemData(i) == self._saved_x:
                    self._x_combo.setCurrentIndex(i)
                    restored_x = True
                    break
        if not restored_x and auto_motor:
            for i in range(self._x_combo.count()):
                if self._x_combo.itemData(i) == auto_motor:
                    self._x_combo.setCurrentIndex(i)
                    break

        # ── Y ─────────────────────────────────────────────────────────────────
        motor_names = set()
        if rows and rows[0].row() < len(self._runs):
            motor_names = set(self._runs[rows[0].row()]["start"].get("motors", []))

        key_set = set(keys)
        self._y_list.blockSignals(True)
        self._y_list.clear()
        for k in sorted(keys):
            self._y_list.addItem(QListWidgetItem(k))

        # Restore saved Y if any saved field is present; otherwise select the first non-motor
        first_y = next(
            (k for k in sorted(keys)
             if not any(k == m or k.startswith(m) for m in motor_names)),
            sorted(keys)[0] if keys else "",
        )
        for i in range(self._y_list.count()):
            item = self._y_list.item(i)
            k = item.text()
            if self._saved_y & key_set:
                item.setSelected(k in self._saved_y)
            else:
                item.setSelected(k == first_y)
        self._y_list.blockSignals(False)

        # ── Norm by ───────────────────────────────────────────────────────────
        prev_norm = self._norm_combo.currentData()
        self._norm_combo.blockSignals(True)
        self._norm_combo.clear()
        self._norm_combo.addItem("None", userData=None)
        for k in sorted(keys):
            self._norm_combo.addItem(k, userData=k)
        for i in range(self._norm_combo.count()):
            if self._norm_combo.itemData(i) == prev_norm:
                self._norm_combo.setCurrentIndex(i)
                break
        self._norm_combo.blockSignals(False)

    # ── Plotting ───────────────────────────────────────────────────────────────

    def _plot(self):
        if not PG_AVAILABLE or self._plot_widget is None:
            return
        if not self._run_data_list:
            self._set_status("No data — select run(s) first.", error=True)
            return

        stream     = self._stream_combo.currentText()
        x_field    = self._x_combo.currentData() or self._x_combo.currentText()
        y_fields   = [
            self._y_list.item(i).text()
            for i in range(self._y_list.count())
            if self._y_list.item(i).isSelected()
        ]
        norm_field = self._norm_combo.currentData()

        if not y_fields:
            self._set_status("Select at least one Y signal.", error=True)
            return

        for item in list(self._error_items.values()) + list(self._curves.values()):
            try:
                self._plot_widget.removeItem(item)
            except Exception:
                pass
        # Also remove stale fit overlays — they'll be redrawn below with current settings.
        for fit_item in list(self._fit_curves.values()) + self._fit_texts:
            try:
                self._plot_widget.removeItem(fit_item)
            except Exception:
                pass
        self._fit_curves = {}
        self._fit_texts  = []

        pi = self._plot_widget.getPlotItem()
        if pi.legend:
            pi.legend.clear()
        self._curves     = {}
        self._error_items = {}

        log_y      = self._log_y_cb.isChecked()
        show_err   = self._err_cb.isChecked()
        deriv_mode = self._deriv_combo.currentIndex()   # 0=raw, 1=dy/dx, 2=d²y/dx²
        color_idx  = 0
        multi_run = len(self._run_data_list) > 1

        stats_on = (
            self._stats_cb is not None
            and self._stats_cb.isChecked()
            and len(self._run_data_list) >= 2
        )

        # Resolve x_label before the loop so it's available even when the loop
        # is skipped (Stats mode hides individual curves).
        if x_field == "time":
            x_label = "Time  (s)"
        elif x_field == "seq_num":
            x_label = "Sequence #"
        else:
            x_label = x_field

        # When Stats is active show only mean±σ; skip individual run curves.
        for rd in self._run_data_list if not stats_on else []:
            sdata = rd["streams"].get(stream)
            if not sdata:
                continue

            run_label = rd["label"] if multi_run else ""

            if x_field == "time":
                x_raw = sdata.get("time")
                if x_raw is None or not len(x_raw):
                    continue
                x_arr   = x_raw - x_raw[0]
                x_label = "Time  (s)"
            elif x_field == "seq_num":
                t     = sdata.get("time")
                x_arr = np.arange(1, len(t) + 1) if t is not None else np.array([])
                x_label = "Sequence #"
            else:
                x_arr = sdata.get(x_field)
                x_label = x_field
                if x_arr is None:
                    continue

            norm_arr = None
            if norm_field and norm_field in sdata:
                norm_arr = sdata[norm_field].astype(float)

            for field in y_fields:
                y_arr = sdata.get(field)
                if y_arr is None or not len(y_arr):
                    continue
                n = min(len(x_arr), len(y_arr))
                x     = x_arr[:n].astype(float)
                y_raw = y_arr[:n].astype(float)
                norm_raw = norm_arr[:n] if norm_arr is not None else None

                # Normalization
                y = y_raw.copy()
                if norm_raw is not None:
                    denom = norm_raw
                    with np.errstate(divide="ignore", invalid="ignore"):
                        y = np.where(denom != 0, y / denom, np.nan)

                # Poisson σ in linear space (before derivative / log transforms)
                sigma = _poisson_sigma(y_raw, norm_raw)

                # Smoothing (display only): after normalization, before derivative / log
                y, sigma = self._smooth.apply(y, sigma)

                # Derivative (applied after normalization, before log)
                if deriv_mode > 0:
                    _, y, sigma = self._apply_deriv(x, y, sigma, order=deriv_mode)

                y_linear = y.copy()   # y after norm+deriv, before log — needed for σ conversion

                if log_y:
                    with np.errstate(divide="ignore", invalid="ignore"):
                        y = np.log10(np.where(y > 0, y, np.nan))
                    # Convert σ to log₁₀ space: σ_log = σ_lin / (y_lin · ln10)
                    with np.errstate(divide="ignore", invalid="ignore"):
                        sigma = np.where(
                            y_linear > 0,
                            sigma / (y_linear * np.log(10)),
                            np.nan,
                        )

                mask = np.isfinite(x) & np.isfinite(y)
                x, y  = x[mask], y[mask]
                sigma = sigma[mask]
                if not len(x):
                    continue

                color     = self.COLORS[color_idx % len(self.COLORS)]
                pen       = pg.mkPen(color=color, width=2)
                base_name = field if not norm_field else f"{field}/{norm_field}"
                name      = f"{base_name}  [{run_label}]" if run_label else base_name
                curve     = self._plot_widget.plot(
                    x, y, pen=pen, name=name,
                    symbol="o", symbolSize=5,
                    symbolBrush=color, symbolPen=None,
                )
                self._curves[name] = curve

                if show_err and np.any(np.isfinite(sigma)):
                    err_item = pg.ErrorBarItem(
                        x=x, y=y, height=2 * sigma,
                        beam=0.0, pen=pg.mkPen(color=color, width=1),
                    )
                    self._plot_widget.addItem(err_item)
                    self._error_items[name] = err_item

                color_idx += 1

        self._plot_widget.setLabel("bottom", x_label)
        y_label = ", ".join(y_fields)
        if norm_field:
            y_label += f"  /  {norm_field}"
        if deriv_mode == 1:
            y_label += "  [dy/dx]"
        elif deriv_mode == 2:
            y_label += "  [d²y/dx²]"
        if log_y:
            y_label += "  [log₁₀]"
        self._plot_widget.setLabel("left", y_label)

        # Redraw cached fit overlays with the current log_y / deriv_mode.
        for idx, cached in enumerate(self._fit_items_cache):
            self._add_fit_overlay(
                cached["x"], cached["y"], cached["info"], cached["label"],
                log_y, deriv_mode, idx
            )
        if self._fit_items_cache:
            self._btn_clear_fit.setEnabled(True)

        rows = self._run_table.selectionModel().selectedRows()
        if rows and rows[0].row() < len(self._runs):
            start   = self._runs[rows[0].row()]["start"]
            seq_num = start.get("scan_num") or (len(self._runs) - rows[0].row())
            plan    = start.get("plan_name", "")
            title   = f"Scan {seq_num}  —  {plan}"
            if len(rows) > 1:
                title += f"  (+{len(rows)-1} more)"
            # Clear previous stat lines then redraw for single-curve case.
            for _ln in self._stat_lines:
                try:
                    self._plot_widget.removeItem(_ln)
                except Exception:
                    pass
            self._stat_lines = []
            self._cen_val = None
            self._com_val = None
            # For a single curve, show peak stats (cen/FWHM/COM) in the title
            # and draw vertical dotted marker lines for cen (yellow) and COM (cyan).
            if len(self._curves) == 1 and not stats_on:
                sole_xy = list(self._curves.values())[0].getData()
                if sole_xy[0] is not None:
                    ps = _compute_peak_stats(*sole_xy)
                    if ps:
                        self._plot_widget.setTitle(ps, color="#aaaaaa", size="11pt")
                        cen, com = _compute_peak_values(*sole_xy)
                        self._cen_val = cen
                        self._com_val = com
                        _dash = Qt.PenStyle.DashLine
                        if cen is not None:
                            ln = pg.InfiniteLine(
                                pos=cen, angle=90,
                                pen=pg.mkPen("#ffdd00", width=1.5, style=_dash),
                                label=f"cen={cen:.5g}",
                                labelOpts={"color": "#ffdd00", "position": 0.92,
                                           "fill": pg.mkBrush(30, 30, 30, 160)},
                            )
                            self._plot_widget.addItem(ln)
                            self._stat_lines.append(ln)
                        ln = pg.InfiniteLine(
                            pos=com, angle=90,
                            pen=pg.mkPen("#00ccff", width=1.5, style=_dash),
                            label=f"COM={com:.5g}",
                            labelOpts={"color": "#00ccff", "position": 0.82,
                                       "fill": pg.mkBrush(30, 30, 30, 160)},
                        )
                        self._plot_widget.addItem(ln)
                        self._stat_lines.append(ln)
                    else:
                        self._plot_widget.setTitle(title, color="#aaaaaa", size="10pt")
            else:
                self._plot_widget.setTitle(title, color="#aaaaaa", size="10pt")

        if stats_on:
            self._draw_statistics(stream, x_field, y_fields, norm_field, log_y, deriv_mode)
        else:
            # Clear any leftover stats items
            for item in self._fill_items + self._mean_curves:
                try:
                    self._plot_widget.removeItem(item)
                except Exception:
                    pass
            self._fill_items  = []
            self._mean_curves = []
            if self._stats_panel:
                self._stats_panel.setVisible(False)

        smart_legend_position(self._plot_widget)

    def _clear_plot(self):
        if self._plot_widget is None:
            return
        self._clear_fit_overlays()
        for _ln in self._stat_lines:
            try:
                self._plot_widget.removeItem(_ln)
            except Exception:
                pass
        self._stat_lines = []
        self._cen_val = None
        self._com_val = None
        # Clean up stats overlays on the main plot
        for item in self._fill_items + self._mean_curves:
            try:
                self._plot_widget.removeItem(item)
            except Exception:
                pass
        self._fill_items  = []
        self._mean_curves = []
        if self._stats_panel:
            self._stats_panel.clear()
            self._stats_panel.setTitle("RSD (%)", size="10pt", color="#e0e0e0")
            self._stats_panel.setVisible(False)
        for item in list(self._error_items.values()) + list(self._curves.values()):
            try:
                self._plot_widget.removeItem(item)
            except Exception:
                pass
        pi = self._plot_widget.getPlotItem()
        if pi.legend:
            pi.legend.clear()
        self._curves      = {}
        self._error_items = {}
        self._plot_widget.setTitle("")

    def _auto_plot(self, *_args):
        """Re-plot whenever axis controls change — guard against no data."""
        if not self._run_data_list:
            return
        if self._map_mode:
            self._update_2d_plot()
        else:
            self._plot()

    def _on_mode_tab_changed(self, idx: int):
        self._1d_controls.setVisible(idx == 0)
        self._toggle_map_mode(idx == 1)

    def _toggle_map_mode(self, checked: bool):
        self._map_mode = checked
        self._plot_stack.setCurrentIndex(1 if checked else 0)
        if checked:
            self._populate_2d_columns()
            self._update_2d_plot()
        else:
            self._btn_save_2d.setVisible(False)
            self._2d_map_data = None

    def _populate_2d_columns(self):
        """Populate TwoDMapWidget column combos from current run data."""
        if not self._run_data_list:
            return
        stream = self._stream_combo.currentText()
        rd = self._run_data_list[0]
        sdata = rd["streams"].get(stream, {})
        cols = [k for k in sdata if k not in ("time", "seq_num")]
        x_col = self._x_combo.currentData() or self._x_combo.currentText()
        # Detect motors/detectors from metadata hints
        meta = rd.get("meta", {})
        motors = meta.get("motors", [])
        dets   = meta.get("detectors", [])
        self._2d_widget.set_columns(cols, x_col=x_col, motors=motors, detectors=dets)

    def _update_2d_plot(self):
        """Route to single-scan intra-scan map or multi-scan stacked map."""
        if not PG_AVAILABLE or not self._run_data_list or not self._map_mode:
            return
        if len(self._run_data_list) >= 2:
            self._update_2d_map_multi_scan()
        else:
            self._btn_save_2d.setVisible(False)
            stream  = self._stream_combo.currentText()
            x_field = self._x_combo.currentData() or self._x_combo.currentText()
            y_field = self._2d_widget.get_y_signal()
            z_field = self._2d_widget.get_z_signal()
            if not y_field or not z_field:
                return
            rd = self._run_data_list[0]
            sdata = rd["streams"].get(stream, {})
            if not sdata:
                return
            if x_field == "time":
                raw = sdata.get("time")
                x_arr = (raw - raw[0]).astype(float) if raw is not None and len(raw) else None
            elif x_field == "seq_num":
                t = sdata.get("time")
                x_arr = np.arange(1, len(t) + 1, dtype=float) if t is not None else None
            else:
                raw = sdata.get(x_field)
                x_arr = raw.astype(float) if raw is not None else None
            y_raw = sdata.get(y_field)
            z_raw = sdata.get(z_field)
            if x_arr is None or y_raw is None or z_raw is None:
                return
            try:
                y_arr = np.asarray(y_raw, dtype=float).ravel()
                z_arr = np.asarray(z_raw, dtype=float).ravel()
            except (TypeError, ValueError):
                return
            n = min(len(x_arr), len(y_arr), len(z_arr))
            self._2d_widget.replot(
                x_arr[:n], y_arr[:n], z_arr[:n],
                x_label=x_field, y_label=y_field, z_label=z_field,
            )

    def _update_2d_map_multi_scan(self):
        stream  = self._stream_combo.currentText()
        x_field = (self._x_combo.currentData() or self._x_combo.currentText()).strip()
        if not x_field:
            self._mode_tabs.setCurrentIndex(0)
            QMessageBox.warning(self, "2D Map", "Please select an X field before creating a 2D map.")
            return
        y_fields = [
            self._y_list.item(i).text()
            for i in range(self._y_list.count())
            if self._y_list.item(i).isSelected()
        ]
        if not y_fields:
            return
        z_field = y_fields[0]
        y_field = self._2d_widget.get_y_signal()

        eligible = [
            rd for rd in self._run_data_list
            if stream in rd["streams"]
            and (x_field in ("time", "seq_num") or x_field in rd["streams"][stream])
            and z_field in rd["streams"][stream]
            and (not y_field or y_field in rd["streams"][stream])
        ]
        if len(eligible) < 2:
            self._mode_tabs.setCurrentIndex(0)
            QMessageBox.warning(
                self, "2D Map",
                f"Fewer than 2 scans have both '{x_field}' and '{z_field}' — "
                "2D map requires at least 2 compatible scans."
            )
            return

        def _get_x(sdata):
            if x_field == "time":
                raw = sdata.get("time")
                return (raw - raw[0]).astype(float) if raw is not None and len(raw) else None
            if x_field == "seq_num":
                t = sdata.get("time")
                return np.arange(1, len(t) + 1, dtype=float) if t is not None else None
            raw = sdata.get(x_field)
            return raw.astype(float) if raw is not None else None

        if y_field:
            xs_list, ys_list, zs_list = [], [], []
            for rd in eligible:
                sdata = rd["streams"].get(stream, {})
                x_arr = _get_x(sdata)
                y_raw = sdata.get(y_field)
                z_raw = sdata.get(z_field)
                if x_arr is None or y_raw is None or z_raw is None:
                    continue
                try:
                    y_arr = np.asarray(y_raw, dtype=float).ravel()
                    z_arr = np.asarray(z_raw, dtype=float).ravel()
                except (TypeError, ValueError):
                    continue
                n = min(len(x_arr), len(y_arr), len(z_arr))
                xs_list.append(x_arr[:n])
                ys_list.append(y_arr[:n])
                zs_list.append(z_arr[:n])
            if len(xs_list) < 2:
                return
            all_x = np.concatenate(xs_list)
            all_y = np.concatenate(ys_list)
            all_z = np.concatenate(zs_list)
            self._2d_map_data = (all_x, all_y, all_z, x_field, y_field, z_field, None)
            self._load_prog_bar.setRange(0, 0)
            self._load_prog_bar.setVisible(True)
            self._set_status("Building 2D map…", busy=True)
            QApplication.processEvents()
            self._2d_widget.replot(all_x, all_y, all_z,
                                   x_label=x_field, y_label=y_field, z_label=z_field)
            self._load_prog_bar.setVisible(False)
            self._load_prog_bar.setRange(0, 100)
            self._set_status("")
        else:
            xs_list, zs_list, scan_labels = [], [], []
            for i, rd in enumerate(eligible):
                sdata = rd["streams"].get(stream, {})
                x_arr = _get_x(sdata)
                z_raw = sdata.get(z_field)
                if x_arr is None or z_raw is None:
                    continue
                try:
                    z_arr = np.asarray(z_raw, dtype=float).ravel()
                except (TypeError, ValueError):
                    continue
                n = min(len(x_arr), len(z_arr))
                xs_list.append(x_arr[:n])
                zs_list.append(z_arr[:n])
                scan_labels.append(rd.get("label", str(i)))
            if len(xs_list) < 2:
                return
            n_pts = int(np.median([len(x) for x in xs_list]))
            x_min = float(max(x.min() for x in xs_list))
            x_max = float(min(x.max() for x in xs_list))
            if x_min >= x_max:
                return
            x_common = np.linspace(x_min, x_max, n_pts)
            xs_flat, ys_flat, zs_flat = [], [], []
            for i, (x_arr, z_arr) in enumerate(zip(xs_list, zs_list)):
                z_interp = np.interp(x_common, x_arr, z_arr)
                xs_flat.append(x_common)
                ys_flat.append(np.full(n_pts, float(i)))
                zs_flat.append(z_interp)
            xs = np.concatenate(xs_flat)
            ys = np.concatenate(ys_flat)
            zs = np.concatenate(zs_flat)
            self._2d_map_data = (xs, ys, zs, x_field, "scan_index", z_field, scan_labels)
            self._load_prog_bar.setRange(0, 0)
            self._load_prog_bar.setVisible(True)
            self._set_status("Building 2D map…", busy=True)
            QApplication.processEvents()
            self._2d_widget.replot(xs, ys, zs,
                                   x_label=x_field, y_label="scan index", z_label=z_field)
            self._2d_widget.set_y_ticks(len(xs_list), scan_labels)
            self._load_prog_bar.setVisible(False)
            self._load_prog_bar.setRange(0, 100)
            self._set_status("")
        self._btn_save_2d.setVisible(True)

    def _save_2d_map(self):
        if not self._2d_map_data:
            return
        xs, ys, zs, x_field, y_field, z_field, _labels = self._2d_map_data
        path, _ = QFileDialog.getSaveFileName(
            self, "Save 2D Map", "", "CSV files (*.csv)"
        )
        if not path:
            return
        try:
            with open(path, "w") as fh:
                fh.write(f"{x_field},{y_field},{z_field}\n")
                for xi, yi, zi in zip(xs, ys, zs):
                    fh.write(f"{xi:.8g},{yi:.8g},{zi:.8g}\n")
        except Exception as exc:
            QMessageBox.warning(self, "Save Error", str(exc))

    # ── Derivative transform ───────────────────────────────────────────────────

    @staticmethod
    def _apply_deriv(x, y, sigma=None, order=1):
        """Central-difference derivative of (x, y); returns (x, dy, sigma_dy).

        Uses np.gradient internally so the result has the same length and x
        positions as the input — no shift.  Error propagation uses the exact
        formula for the central-difference stencil:
            σ_dy[i] = √(σ[i+1]² + σ[i−1]²) / (x[i+1] − x[i−1])
        with one-sided differences at the endpoints.
        """
        finite = np.isfinite(x) & np.isfinite(y)
        if finite.sum() < 3:
            nan_y = np.full_like(y, np.nan)
            nan_s = np.full_like(sigma, np.nan) if sigma is not None else None
            return x, nan_y, nan_s

        xf = x[finite]
        yf = y[finite]

        dy = np.gradient(yf, xf)
        if order == 2:
            dy = np.gradient(dy, xf)

        y_out = np.full_like(y, np.nan)
        y_out[finite] = dy

        if sigma is None:
            return x, y_out, None

        sf = sigma[finite]
        n = len(sf)
        dsf = np.full(n, np.nan)

        if n >= 3:
            fin_s = np.isfinite(sf)
            if fin_s.sum() >= 2:
                # Interior: central difference error propagation
                dxc = xf[2:] - xf[:-2]
                valid = fin_s[2:] & fin_s[:-2] & (dxc != 0)
                dsf[1:-1] = np.where(
                    valid,
                    np.sqrt(np.where(fin_s[2:], sf[2:], 0)**2
                            + np.where(fin_s[:-2], sf[:-2], 0)**2) / np.where(dxc != 0, dxc, np.nan),
                    np.nan,
                )
                # Endpoints: one-sided
                dx0 = xf[1] - xf[0]
                if fin_s[0] and fin_s[1] and dx0 != 0:
                    dsf[0] = np.sqrt(sf[0]**2 + sf[1]**2) / abs(dx0)
                dx_n = xf[-1] - xf[-2]
                if fin_s[-1] and fin_s[-2] and dx_n != 0:
                    dsf[-1] = np.sqrt(sf[-1]**2 + sf[-2]**2) / abs(dx_n)

            if order == 2:
                # Approximate 2nd-order propagation by applying the 1st-order
                # formula again on the already-propagated errors.
                dsf2 = np.full(n, np.nan)
                fin2 = np.isfinite(dsf)
                if fin2.sum() >= 3:
                    dxc2 = xf[2:] - xf[:-2]
                    v2 = fin2[2:] & fin2[:-2] & (dxc2 != 0)
                    dsf2[1:-1] = np.where(
                        v2,
                        np.sqrt(np.where(fin2[2:], dsf[2:], 0)**2
                                + np.where(fin2[:-2], dsf[:-2], 0)**2)
                        / np.where(dxc2 != 0, dxc2, np.nan),
                        np.nan,
                    )
                    dx0b = xf[1] - xf[0]
                    if fin2[0] and fin2[1] and dx0b != 0:
                        dsf2[0] = np.sqrt(dsf[0]**2 + dsf[1]**2) / abs(dx0b)
                    dx_nb = xf[-1] - xf[-2]
                    if fin2[-1] and fin2[-2] and dx_nb != 0:
                        dsf2[-1] = np.sqrt(dsf[-1]**2 + dsf[-2]**2) / abs(dx_nb)
                dsf = dsf2

        sigma_out = np.full_like(sigma, np.nan)
        sigma_out[finite] = dsf
        return x, y_out, sigma_out

    # ── Statistical comparison ────────────────────────────────────────────────

    def _draw_statistics(self, stream, x_field, y_fields, norm_field, log_y, deriv_mode):
        """Overlay mean±σ band on main plot; show RSD and χ² panels."""
        from scipy.stats import chi2 as _chi2_dist

        # Clean up previous stats items
        for item in self._fill_items + self._mean_curves:
            try:
                self._plot_widget.removeItem(item)
            except Exception:
                pass
        self._fill_items  = []
        self._mean_curves = []
        if self._stats_panel:
            self._stats_panel.clear()
        chi_texts = []

        for fi, field in enumerate(y_fields):
            # Collect aligned (x, y) arrays across runs
            arrays = []
            for rd in self._run_data_list:
                sdata = rd["streams"].get(stream)
                if not sdata:
                    continue
                if x_field == "time":
                    x_raw = sdata.get("time")
                    if x_raw is None or not len(x_raw):
                        continue
                    x_arr = x_raw - x_raw[0]
                elif x_field == "seq_num":
                    t = sdata.get("time")
                    x_arr = np.arange(1, len(t) + 1) if t is not None else None
                else:
                    x_arr = sdata.get(x_field)
                if x_arr is None or not len(x_arr):
                    continue

                y_arr = sdata.get(field)
                if y_arr is None or not len(y_arr):
                    continue

                n = min(len(x_arr), len(y_arr))
                x = x_arr[:n].astype(float)
                y = y_arr[:n].astype(float)

                norm_arr = None
                if norm_field and norm_field in sdata:
                    norm_arr = sdata[norm_field][:n].astype(float)

                y_raw = y.copy()
                if norm_arr is not None:
                    with np.errstate(divide="ignore", invalid="ignore"):
                        y = np.where(norm_arr != 0, y / norm_arr, np.nan)

                sigma = _poisson_sigma(y_raw, norm_arr)

                y, sigma = self._smooth.apply(y, sigma)

                if deriv_mode > 0:
                    _, y, sigma = self._apply_deriv(x, y, sigma, order=deriv_mode)

                if log_y:
                    y_lin = y.copy()
                    with np.errstate(divide="ignore", invalid="ignore"):
                        y = np.log10(np.where(y > 0, y, np.nan))
                    with np.errstate(divide="ignore", invalid="ignore"):
                        sigma = np.where(y_lin > 0, sigma / (y_lin * np.log(10)), np.nan)

                arrays.append((x, y, sigma))

            if len(arrays) < 2:
                continue

            # Interpolate all runs to the shortest common x grid
            ref_x = min(arrays, key=lambda a: len(a[0]))[0]
            ys_interp = []
            for x_i, y_i, _ in arrays:
                try:
                    ys_interp.append(np.interp(ref_x, x_i, y_i))
                except Exception:
                    pass
            if len(ys_interp) < 2:
                continue

            Y = np.array(ys_interp)            # shape (n_runs, n_points)
            mean_y = np.nanmean(Y, axis=0)
            std_y  = np.nanstd(Y, axis=0, ddof=1)

            color = self.COLORS[fi % len(self.COLORS)]
            r, g, b = pg.mkColor(color).getRgb()[:3]

            # Solid ±σ boundary lines (no individual curves behind them when Stats is on)
            sigma_pen  = pg.mkPen(color=(r, g, b, 220), width=1.5)
            upper_line = self._plot_widget.plot(ref_x, mean_y + std_y, pen=sigma_pen)
            lower_line = self._plot_widget.plot(ref_x, mean_y - std_y, pen=sigma_pen)

            # Filled band between the two boundary curves
            fill = pg.FillBetweenItem(
                upper_line, lower_line, brush=pg.mkBrush(r, g, b, 100)
            )
            self._plot_widget.addItem(fill)

            # Bold mean curve on top of the band
            mean_pen   = pg.mkPen(color=color, width=3)
            mean_curve = self._plot_widget.plot(
                ref_x, mean_y, pen=mean_pen, name=f"mean({field})"
            )
            self._fill_items.extend([upper_line, lower_line, fill])
            self._mean_curves.append(mean_curve)

            # RSD panel
            with np.errstate(divide="ignore", invalid="ignore"):
                rsd = np.where(np.abs(mean_y) > 0, std_y / np.abs(mean_y) * 100.0, np.nan)
            if self._stats_panel:
                rsd_pen = pg.mkPen(color=color, width=2)
                self._stats_panel.plot(ref_x, rsd, pen=rsd_pen, name=field)

            # χ²/DOF + p-value (per-point Poisson σ vs scatter)
            sigma_arr = np.array([
                np.interp(ref_x, arrays[i][0], arrays[i][2])
                for i in range(len(arrays))
            ])
            pooled_sigma = np.nanmean(sigma_arr, axis=0)
            valid = np.isfinite(mean_y) & np.isfinite(pooled_sigma) & (pooled_sigma > 0)
            if valid.sum() > 1:
                residuals = Y[:, valid] - mean_y[valid]
                chi2_vals = (residuals / pooled_sigma[valid]) ** 2
                dof = (len(arrays) - 1) * valid.sum()
                chi2_sum = float(np.nansum(chi2_vals))
                chi2_red = chi2_sum / dof
                p_val    = float(_chi2_dist.sf(chi2_sum, dof))
                if chi2_red < 0.5:
                    symbol, interp = "●", "sub-Poisson"
                elif chi2_red < 2.0:
                    symbol, interp = "●", "Poisson-limited"
                elif chi2_red < 5.0:
                    symbol, interp = "▲", "excess scatter"
                else:
                    symbol, interp = "✗", "large scatter!"
                chi_texts.append(
                    f"{symbol} {field}:  χ²/DOF={chi2_red:.2f}  p={p_val:.3f}  ({interp})"
                )

        show_stats = bool(self._fill_items)
        if self._stats_panel:
            self._stats_panel.setVisible(show_stats)
            if show_stats and hasattr(self, "_vplot_splitter"):
                total = self._vplot_splitter.height()
                rsd_h = min(160, max(100, total // 5))
                self._vplot_splitter.setSizes([total - rsd_h, rsd_h])

        # Auto-range to the statistics region (common x overlap across runs).
        # This avoids the main plot being locked to a wide range from a single
        # outlier run that has a different scan range than the others.
        if show_stats and self._mean_curves and self._plot_widget:
            self._plot_widget.autoRange(items=self._mean_curves)
        if self._stats_panel:
            title = "    ".join(chi_texts) if chi_texts else "RSD (%)"
            self._stats_panel.setTitle(title, size="9pt", color="#e0e0e0")

    # ── Motor reproducibility ─────────────────────────────────────────────────

    def _show_motor_repro(self):
        """Compute peak positions via center-of-mass and show reproducibility dialog."""
        if len(self._run_data_list) < 2:
            QMessageBox.information(
                self, "Motor Reproducibility",
                "Select ≥2 runs to compare motor positioning reproducibility."
            )
            return

        stream = self._stream_combo.currentText()
        x_field = self._x_combo.currentData() or self._x_combo.currentText()
        y_fields = [
            self._y_list.item(i).text()
            for i in range(self._y_list.count())
            if self._y_list.item(i).isSelected()
        ]
        norm_field = self._norm_combo.currentData()

        if not y_fields or x_field in ("time", "seq_num"):
            QMessageBox.information(
                self, "Motor Reproducibility",
                "Select a motor field as X and at least one detector as Y."
            )
            return

        y_field = y_fields[0]
        results = []
        for rd in self._run_data_list:
            sdata = rd["streams"].get(stream)
            if not sdata:
                continue
            x_arr = sdata.get(x_field)
            y_arr = sdata.get(y_field)
            if x_arr is None or y_arr is None or not len(x_arr):
                continue
            n = min(len(x_arr), len(y_arr))
            x = x_arr[:n].astype(float)
            y = y_arr[:n].astype(float)

            if norm_field and norm_field in sdata:
                norm = sdata[norm_field][:n].astype(float)
                with np.errstate(divide="ignore", invalid="ignore"):
                    y = np.where(norm > 0, y / norm, np.nan)

            y_max = np.nanmax(y)
            if not np.isfinite(y_max) or y_max <= 0:
                continue
            mask = np.isfinite(y) & (y >= 0.5 * y_max)
            if mask.sum() < 2:
                continue

            x_peak = float(np.sum(x[mask] * y[mask]) / np.sum(y[mask]))
            results.append({"label": rd.get("label", "?"), "x_peak": x_peak})

        if len(results) < 2:
            QMessageBox.information(
                self, "Motor Reproducibility",
                "Not enough valid runs to compute reproducibility "
                "(need clear peaks in ≥2 runs)."
            )
            return

        dlg = _MotorReproDialog(x_field, y_field, results, parent=self)
        dlg.exec()

    # ── Peak fitting ───────────────────────────────────────────────────────────

    def _clear_fit_overlays(self):
        """Remove all fit curves and text annotations from the plot."""
        if self._plot_widget is None:
            return
        for curve in self._fit_curves.values():
            try:
                self._plot_widget.removeItem(curve)
            except Exception:
                pass
        for ti in self._fit_texts:
            try:
                self._plot_widget.removeItem(ti)
            except Exception:
                pass
        self._fit_curves     = {}
        self._fit_texts      = []
        self._fit_items_cache = []
        if hasattr(self, "_btn_clear_fit"):
            self._btn_clear_fit.setEnabled(False)

    def _clear_fit_preview(self):
        """Remove the live preview curve from the plot."""
        if self._fit_preview_curve is not None and self._plot_widget is not None:
            try:
                self._plot_widget.removeItem(self._fit_preview_curve)
            except Exception:
                pass
            self._fit_preview_curve = None

    def _get_xy_for_fit(self, sdata, x_field, y_field, norm_field):
        """Return (x, y) arrays ready for fitting, or (None, None) on failure."""
        y_raw = sdata.get(y_field)
        if y_raw is None or not len(y_raw):
            return None, None

        if x_field == "time":
            t = sdata.get("time")
            if t is None:
                return None, None
            x_raw = t - t[0]
        elif x_field == "seq_num":
            t = sdata.get("time")
            if t is None:
                return None, None
            x_raw = np.arange(1, len(t) + 1, dtype=float)
        else:
            x_raw = sdata.get(x_field)
            if x_raw is None:
                return None, None

        n = min(len(x_raw), len(y_raw))
        x = x_raw[:n].astype(float)
        y = y_raw[:n].astype(float)

        if norm_field and norm_field in sdata:
            denom = sdata[norm_field][:n].astype(float)
            with np.errstate(divide="ignore", invalid="ignore"):
                y = np.where(denom != 0, y / denom, np.nan)

        mask = np.isfinite(x) & np.isfinite(y)
        return x[mask], y[mask]

    def _add_fit_overlay(self, x_fit, y_fit, info, label, log_y, deriv_mode, color_idx):
        """Draw one fit curve + vertical line(s) at peak center(s) on the plot."""
        if not PG_AVAILABLE or self._plot_widget is None:
            return
        color = self.COLORS[color_idx % len(self.COLORS)]
        pen   = pg.mkPen(color=color, width=2, style=Qt.PenStyle.DashLine)

        y_plot = y_fit.copy()
        if deriv_mode > 0:
            _, y_plot, _ = self._apply_deriv(x_fit, y_plot, order=deriv_mode)
        if log_y:
            with np.errstate(divide="ignore", invalid="ignore"):
                y_plot = np.log10(np.where(y_plot > 0, y_plot, np.nan))

        curve = self._plot_widget.plot(x_fit, y_plot, pen=pen, name=f"fit: {label}")
        self._fit_curves[label] = curve

        # Vertical line(s) at peak center(s) — one per peak for multi-peak fits
        peaks = info.get("peaks")
        if peaks and len(peaks) > 1:
            for pk_idx, pk in enumerate(peaks):
                pk_color = self.COLORS[pk_idx % len(self.COLORS)]
                vline = pg.InfiniteLine(
                    pos=float(pk["center"]), angle=90,
                    pen=pg.mkPen(color=pk_color, width=1, style=Qt.PenStyle.DotLine),
                    label=f"p{pk_idx + 1}",
                    labelOpts={"position": 0.92, "color": pk_color,
                               "fill": (0, 0, 0, 0), "movable": False},
                )
                self._plot_widget.addItem(vline)
                self._fit_texts.append(vline)
        else:
            vline = pg.InfiniteLine(
                pos=float(info["x0"]), angle=90,
                pen=pg.mkPen(color=color, width=1, style=Qt.PenStyle.DashLine),
            )
            self._plot_widget.addItem(vline)
            self._fit_texts.append(vline)

    def _fit_peak(self):
        """Fit a peak or step to the currently plotted data."""
        if not _peak_fit.LMFIT_AVAILABLE:
            QMessageBox.warning(
                self, "Missing dependency",
                "lmfit is required for curve fitting.\n\n  pip install lmfit"
            )
            return
        if not self._run_data_list:
            QMessageBox.warning(self, "No data", "Load run data first.")
            return

        stream     = self._stream_combo.currentText()
        x_field    = self._x_combo.currentData() or self._x_combo.currentText()
        y_fields   = [
            self._y_list.item(i).text()
            for i in range(self._y_list.count())
            if self._y_list.item(i).isSelected()
        ]
        norm_field = self._norm_combo.currentData()
        log_y      = self._log_y_cb.isChecked()
        deriv_mode = self._deriv_combo.currentIndex()
        model_name = self._fit_model_combo.currentText()

        if not y_fields:
            QMessageBox.warning(self, "No Y signal", "Check at least one Y signal.")
            return

        # Build datasets list
        combine = False
        if len(self._run_data_list) > 1:
            dlg = _MultiRunFitDialog(parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            combine = dlg.combine

        datasets = []   # (x, y, label)
        if combine:
            for y_field in y_fields:
                xs, ys = [], []
                for rd in self._run_data_list:
                    sdata = rd["streams"].get(stream, {})
                    x_arr, y_arr = self._get_xy_for_fit(sdata, x_field, y_field, norm_field)
                    if x_arr is not None and len(x_arr):
                        xs.append(x_arr); ys.append(y_arr)
                if xs:
                    x_all = np.concatenate(xs); y_all = np.concatenate(ys)
                    order = np.argsort(x_all)
                    datasets.append((x_all[order], y_all[order], f"Combined / {y_field}"))
        else:
            for rd in self._run_data_list:
                sdata     = rd["streams"].get(stream, {})
                run_label = rd.get("label", "Run")
                for y_field in y_fields:
                    x_arr, y_arr = self._get_xy_for_fit(sdata, x_field, y_field, norm_field)
                    if x_arr is not None and len(x_arr):
                        lbl = f"{run_label} / {y_field}" if len(self._run_data_list) > 1 else y_field
                        datasets.append((x_arr, y_arr, lbl))

        if not datasets:
            QMessageBox.warning(self, "No data", "No plottable data found.")
            return

        self._fit_datasets   = datasets    # stored for _on_fit_applied
        self._fit_log_y      = log_y       # stored for _on_fit_applied
        self._fit_deriv_mode = deriv_mode  # stored for _on_fit_applied

        # Compute a key that identifies this exact dataset selection.
        uids      = tuple(sorted(rd.get("uid", "") for rd in self._run_data_list))
        fit_key   = f"{uids}|{stream}|{x_field}|{tuple(sorted(y_fields))}"
        self._fit_key = fit_key

        # Close any existing fit dialog before opening a new one
        if self._fit_dlg is not None:
            try:
                self._fit_dlg.close()
            except Exception:
                pass

        initial_bg_name = self._fit_bg_combo.currentText()
        initial_params  = None
        saved = self._saved_fit_states.get(fit_key)
        if saved:
            model_name      = saved.get("model_name", model_name)
            initial_bg_name = saved.get("bg_name", initial_bg_name)
            initial_params  = saved.get("params")

        initial_n_peaks = saved.get("n_peaks", 1) if saved else 1
        self._fit_dlg = _FitParamsDialog(
            datasets, model_name, initial_bg_name, initial_params,
            initial_n_peaks=initial_n_peaks, parent=self
        )
        self._fit_dlg.preview_changed.connect(self._on_fit_preview)
        self._fit_dlg.fit_applied.connect(self._on_fit_applied)
        self._fit_dlg.rejected.connect(self._on_fit_cancelled)
        self._fit_dlg.show()
        self._fit_dlg.raise_()
        self._fit_dlg.activateWindow()

    def _on_fit_preview(self, x_fit, y_fit):
        """Draw or update the dotted preview curve on the main plot."""
        if not PG_AVAILABLE or self._plot_widget is None:
            return
        try:
            log_y      = getattr(self, "_fit_log_y", False)
            deriv_mode = getattr(self, "_fit_deriv_mode", 0)
            y_plot = y_fit.copy()
            if deriv_mode > 0:
                _, y_plot, _ = self._apply_deriv(x_fit, y_plot, order=deriv_mode)
            if log_y:
                with np.errstate(divide="ignore", invalid="ignore"):
                    y_plot = np.log10(np.where(y_plot > 0, y_plot, np.nan))
            if self._fit_preview_curve is None:
                pen = pg.mkPen("#ffcc44", width=2, style=Qt.PenStyle.DotLine)
                self._fit_preview_curve = self._plot_widget.plot(x_fit, y_plot, pen=pen)
            else:
                self._fit_preview_curve.setData(x_fit, y_plot)
        except Exception:
            pass

    def _on_fit_applied(self, fit_items):
        """Remove preview, draw permanent overlays for all datasets, save state."""
        self._clear_fit_preview()
        self._clear_fit_overlays()   # also resets _fit_items_cache
        log_y      = getattr(self, "_fit_log_y", False)
        deriv_mode = getattr(self, "_fit_deriv_mode", 0)
        # Cache the raw fit data so _auto_plot can redraw on log/deriv changes.
        self._fit_items_cache = [
            {"x": item["x_fit"], "y": item["y_fit"],
             "info": item["info"], "label": item["label"]}
            for item in fit_items
        ]
        for idx, item in enumerate(fit_items):
            self._add_fit_overlay(
                item["x_fit"], item["y_fit"], item["info"], item["label"],
                log_y, deriv_mode, idx
            )
        if fit_items:
            self._btn_clear_fit.setEnabled(True)
            info0 = fit_items[0]["info"]
            self._saved_fit_states[self._fit_key] = {
                "model_name": fit_items[0]["model_name"],
                "bg_name":    fit_items[0]["bg_name"],
                "n_peaks":    fit_items[0].get("n_peaks", 1),
                "params":     info0["result"].params,
            }

    def _on_fit_cancelled(self):
        """Remove the preview curve when the fit dialog is cancelled."""
        self._clear_fit_preview()

    # ── Double-click: move motor ───────────────────────────────────────────────

    def _on_plot_clicked(self, event):
        if not event.double():
            return
        pos = event.scenePos()
        if not self._plot_widget.sceneBoundingRect().contains(pos):
            return

        vb     = self._plot_widget.getPlotItem().vb
        mp     = vb.mapSceneToView(pos)
        x_val  = mp.x()

        x_field = self._x_combo.currentData() or self._x_combo.currentText()
        if x_field in ("time", "seq_num", None, ""):
            return   # time/sequence axes are not motor positions

        # Strip common readback suffixes to get the motor name
        motor_guess = x_field
        for suffix in ("_user_readback", "_readback", "_user_setpoint", "_setpoint"):
            if motor_guess.endswith(suffix):
                motor_guess = motor_guess[: -len(suffix)]
                break

        # Show last known position from the run data as context
        last_pos = None
        if self._run_data_list:
            stream = self._stream_combo.currentText()
            sdata  = self._run_data_list[-1]["streams"].get(stream, {})
            arr    = sdata.get(x_field)
            if arr is not None and len(arr):
                last_pos = float(arr[-1])

        target = _ask_move_position(
            self, motor_guess, x_val, self._cen_val, self._com_val, x_field
        )
        if target is None:
            return
        self.move_requested.emit(motor_guess, target)

    # ── Screenshot ─────────────────────────────────────────────────────────────

    def _show_baseline(self):
        if not self._run_data_list:
            QMessageBox.information(self, "Baseline", "Select one or more runs first.")
            return
        _BaselineDialog(self._run_data_list, self).exec()

    def _save_screenshot(self):
        if not PG_AVAILABLE or self._plot_widget is None:
            return
        QApplication.clipboard().setPixmap(self._plot_widget.grab())
        self._set_status("✓ Plot copied to clipboard — paste into any document")

    # ── HDF5 export ────────────────────────────────────────────────────────────

    def _export_hdf5(self):
        if not H5PY_AVAILABLE:
            QMessageBox.warning(
                self, "h5py Missing", "Install h5py first:\n  pip install h5py"
            )
            return

        rows = self._run_table.selectionModel().selectedRows()
        if not rows:
            QMessageBox.warning(
                self, "No Selection", "Select at least one run to export."
            )
            return

        selected_runs = [
            self._runs[idx.row()]
            for idx in rows
            if idx.row() < len(self._runs)
        ]
        if not selected_runs:
            return

        profile = self._current_profile()
        db   = profile.get("mongo_db",   "")
        host = profile.get("mongo_host", "") or "localhost"
        port = profile.get("mongo_port", 27017)
        if not db:
            QMessageBox.warning(self, "No MongoDB", "No MongoDB database configured.")
            return

        if self._active_exp_dir and not self._show_all_cb.isChecked():
            exp_name     = Path(self._active_exp_dir).name
            default_path = str(Path(self._active_exp_dir) / f"{exp_name}.h5")
        else:
            default_path = "runs_export.h5"

        path, _ = QFileDialog.getSaveFileName(
            self, "Export Selected Runs to HDF5", default_path,
            "HDF5 Files (*.h5 *.hdf5)"
        )
        if not path:
            return

        if self._hdf5_exporter and self._hdf5_exporter.isRunning():
            QMessageBox.warning(self, "Busy", "An export is already in progress.")
            return

        self._btn_export_hdf5.setEnabled(False)
        self._set_status(
            f"Exporting {len(selected_runs)} run(s) to HDF5…", busy=True
        )
        self._hdf5_exporter = _HDF5Exporter(
            host, int(port), db, selected_runs, path, parent=self
        )
        self._hdf5_exporter.progress.connect(self._on_export_progress)
        self._hdf5_exporter.done.connect(self._on_export_done)
        self._hdf5_exporter.error.connect(self._on_export_error)
        self._hdf5_exporter.start()

    def _on_export_progress(self, done: int, total: int):
        self._set_status(f"Exporting… {done}/{total}", busy=True)

    def _on_export_done(self, path: str):
        self._btn_export_hdf5.setEnabled(H5PY_AVAILABLE)
        n = len(self._run_table.selectionModel().selectedRows())
        self._set_status(f"✓ Exported {n} run(s) → {Path(path).name}")
        QMessageBox.information(
            self, "Export Complete",
            f"Exported {n} run(s) to:\n{path}"
        )

    def _on_export_error(self, msg: str):
        self._btn_export_hdf5.setEnabled(H5PY_AVAILABLE)
        self._set_status(f"Export failed: {msg}", error=True)
        QMessageBox.critical(self, "Export Failed", msg)

    # ── Experiment export (all displayed runs) ─────────────────────────────────

    def _export_experiment_hdf5(self):
        if not H5PY_AVAILABLE:
            QMessageBox.warning(
                self, "h5py Missing", "Install h5py first:\n  pip install h5py"
            )
            return

        if not self._runs:
            QMessageBox.warning(self, "No Runs", "No runs to export.")
            return

        profile = self._current_profile()
        db   = profile.get("mongo_db",   "")
        host = profile.get("mongo_host", "") or "localhost"
        port = profile.get("mongo_port", 27017)
        if not db:
            QMessageBox.warning(self, "No MongoDB", "No MongoDB database configured.")
            return

        if self._active_exp_dir and not self._show_all_cb.isChecked():
            exp_name     = Path(self._active_exp_dir).name
            default_path = str(Path(self._active_exp_dir) / f"{exp_name}.h5")
        else:
            default_path = "runs_export.h5"

        path, _ = QFileDialog.getSaveFileName(
            self, "Export All Displayed Runs to HDF5", default_path,
            "HDF5 Files (*.h5 *.hdf5)"
        )
        if not path:
            return

        if self._hdf5_exporter and self._hdf5_exporter.isRunning():
            QMessageBox.warning(self, "Busy", "An export is already in progress.")
            return

        self._btn_export_exp.setEnabled(False)
        self._set_status(
            f"Exporting {len(self._runs)} run(s) to HDF5…", busy=True
        )
        self._hdf5_exporter = _HDF5Exporter(
            host, int(port), db, self._runs, path, parent=self
        )
        self._hdf5_exporter.progress.connect(self._on_exp_export_progress)
        self._hdf5_exporter.done.connect(self._on_exp_export_done)
        self._hdf5_exporter.error.connect(self._on_exp_export_error)
        self._hdf5_exporter.start()

    def _on_exp_export_progress(self, done: int, total: int):
        self._set_status(f"Exporting… {done}/{total}", busy=True)

    def _on_exp_export_done(self, path: str):
        self._btn_export_exp.setEnabled(H5PY_AVAILABLE)
        n = len(self._runs)
        self._set_status(f"✓ Exported {n} run(s) → {Path(path).name}")
        QMessageBox.information(
            self, "Export Complete",
            f"Exported {n} run(s) to:\n{path}"
        )

    def _on_exp_export_error(self, msg: str):
        self._btn_export_exp.setEnabled(H5PY_AVAILABLE)
        self._set_status(f"Export failed: {msg}", error=True)
        QMessageBox.critical(self, "Export Failed", msg)

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _set_status(self, msg: str, error: bool = False, busy: bool = False):
        self._status_label.setText(msg)
        if error:
            self._status_label.setStyleSheet("color: #d62728;")
        elif busy:
            self._status_label.setStyleSheet("color: #ff7f0e;")
        else:
            self._status_label.setStyleSheet("color: #888888;")

    def closeEvent(self, event):
        if self._crosshair_cleanup:
            self._crosshair_cleanup()
        super().closeEvent(event)


class _MultiRunFitDialog(QDialog):
    """Ask whether to fit each run individually or combine all into one dataset."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Fit — Multiple Runs")
        self.combine = False
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "Multiple runs are selected.\n"
            "How would you like to fit the data?"
        ))
        btn_row = QHBoxLayout()
        btn_indiv = QPushButton("Fit Individually")
        btn_comb  = QPushButton("Combine All Runs")
        btn_cancel = QPushButton("Cancel")
        btn_indiv.clicked.connect(self._individual)
        btn_comb.clicked.connect(self._combine)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_indiv)
        btn_row.addWidget(btn_comb)
        btn_row.addWidget(btn_cancel)
        lay.addLayout(btn_row)

    def _individual(self):
        self.combine = False
        self.accept()

    def _combine(self):
        self.combine = True
        self.accept()


class _PeakFitReportDialog(QDialog):
    """Non-blocking dialog showing detailed peak-fit results."""

    def __init__(self, results: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Peak Fit Report")
        self.setMinimumSize(520, 380)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        lay = QVBoxLayout(self)

        txt = QTextEdit()
        txt.setReadOnly(True)
        from qtpy.QtGui import QFont
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(11)
        txt.setFont(mono)

        lines = []
        sep = "─" * 52
        for i, (label, info) in enumerate(results):
            if i:
                lines.append(sep)
            lines.append(f"Dataset  :  {label}")
            lines.append(f"Model    :  {info['model']}")
            lines.append(f"Points   :  {info['n_points']}")
            lines.append("")
            for name, val, err in zip(
                info["param_names"], info["params"], info["perr"]
            ):
                lines.append(f"  {name:<26} {val:>14.6g}  ±  {err:.4g}")
            fwhm_val = info.get("fwhm", float("nan"))
            _nan = isinstance(fwhm_val, float) and (fwhm_val != fwhm_val)
            if not _nan:
                _is_step = info.get("model", "").startswith("Step")
                _wlbl    = "10–90% width" if _is_step else "FWHM"
                lines.append(f"  {_wlbl:<26} {fwhm_val:>14.6g}")
            lines.append(f"  {'R²':<26} {info['r2']:>14.6f}")
            lines.append("")

        txt.setPlainText("\n".join(lines))
        lay.addWidget(txt)

        btn_row = QHBoxLayout()
        btn_copy = QPushButton("Copy to Clipboard")
        btn_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(txt.toPlainText())
        )
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.close)
        btn_row.addWidget(btn_copy)
        btn_row.addStretch()
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)


def _vline() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.Shape.VLine)
    return f
