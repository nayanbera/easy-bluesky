"""Graphical editor for areaDetector NDAttributes XML files (``*_Attributes.xml``).

Edit the attributes of a detector in a table instead of in a text editor: add / duplicate /
delete / reorder rows and section comments, check that the PVs exist, copy attributes to the
other detectors' files in the same folder.  See ``attribute_file`` for the file format.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from qtpy.QtCore import Qt, QThread, QTimer, Signal
from qtpy.QtGui import QBrush, QColor, QFont
from qtpy.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from . import attribute_file as af

_SETTINGS = Path.home() / ".easy_bluesky" / "attr_editor.json"

COLS = ["Name", "Type", "Source (PV)", "DBR type / datatype", "Description", "Live value"]
C_NAME, C_TYPE, C_SRC, C_DBR, C_DESC, C_LIVE = range(6)
_ROLE = Qt.ItemDataRole.UserRole

_ERR  = QBrush(QColor(120, 40, 40, 110))
_WARN = QBrush(QColor(150, 110, 20, 90))
_SECT = QBrush(QColor(60, 90, 130, 90))
_NONE = QBrush()


def _load_settings() -> dict:
    try:
        return json.loads(_SETTINGS.read_text())
    except Exception:
        return {}


def _save_settings(d: dict) -> None:
    try:
        _SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        _SETTINGS.write_text(json.dumps(d, indent=2))
    except Exception:
        pass


class _PVChecker(QThread):
    """Connect to many PVs at once and report their values (or 'not connected')."""
    result = Signal(int, str, str)     # row, pv, text
    finished_all = Signal(int, int)    # n_ok, n_total

    def __init__(self, jobs: list, parent=None):
        super().__init__(parent)
        self._jobs = jobs              # [(row, pv)]

    def run(self):
        try:
            import epics
        except ImportError:
            for row, pv in self._jobs:
                self.result.emit(row, pv, "pyepics not installed")
            self.finished_all.emit(0, len(self._jobs))
            return
        pvs = [(row, name, epics.PV(name, auto_monitor=False)) for row, name in self._jobs]
        deadline = time.monotonic() + 4.0
        ok = 0
        for row, name, pv in pvs:
            pv.wait_for_connection(timeout=max(0.05, deadline - time.monotonic()))
            if not pv.connected:
                self.result.emit(row, name, "✗ not connected")
                continue
            val = pv.get(as_string=True, timeout=1.0)
            ok += 1
            self.result.emit(row, name, "✓ " + ("" if val is None else str(val)))
        for _row, _name, pv in pvs:
            try:
                pv.disconnect()
            except Exception:
                pass
        self.finished_all.emit(ok, len(pvs))


class _CopyDialog(QDialog):
    """Choose the other files that receive the selected attributes."""

    def __init__(self, files: list, n_attrs: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Copy attributes to other files")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            f"Copy the {n_attrs} selected attribute(s) into these files.\n"
            "An attribute with the same name is replaced in place; new ones are "
            "appended at the end.  A backup of each file is kept."))
        self._list = QListWidget()
        for p in files:
            it = QListWidgetItem(p.name)
            it.setData(_ROLE, str(p))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self._list.addItem(it)
        lay.addWidget(self._list)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(420, 320)

    def chosen(self) -> list:
        return [Path(self._list.item(i).data(_ROLE)) for i in range(self._list.count())
                if self._list.item(i).checkState() == Qt.CheckState.Checked]


class AttributeEditorDialog(QDialog):
    """Table editor for one attribute file at a time; sibling files are one click away."""

    def __init__(self, folder: str | Path | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Detector Attribute Files")
        self.resize(1250, 720)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self._path: Path | None = None
        self._stamp = None
        self._dirty = False
        self._building = False
        self._checker: _PVChecker | None = None
        self._folder: Path | None = None
        self._detectors: dict = {}      # name -> {"kind": ..., "ioc_prefix": ...} (Devices tab)
        self._validate_timer = QTimer(self)
        self._validate_timer.setSingleShot(True)
        self._validate_timer.timeout.connect(self._validate)
        self._build_ui()
        st = _load_settings()
        start = Path(folder) if folder else Path(st.get("folder", ""))
        if start and start.is_dir():
            self._set_folder(start, select=st.get("file") if not folder else None)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        lay = QVBoxLayout(self)

        det = QHBoxLayout()
        det.addWidget(QLabel("Detector:"))
        self._det_combo = QComboBox()
        self._det_combo.setMinimumWidth(240)
        self._det_combo.setToolTip("Detectors found in the Devices & Plans table; choosing one "
                                   "opens its attribute file")
        self._det_combo.activated.connect(self._on_detector_chosen)
        det.addWidget(self._det_combo)
        self._chk_all_dev = QCheckBox("Show all devices")
        self._chk_all_dev.setToolTip("Also list devices that are not recognised as detectors "
                                     "(e.g. a custom class), so you can assign them a file")
        self._chk_all_dev.toggled.connect(lambda _c: self.set_detectors(self._detectors))
        det.addWidget(self._chk_all_dev)
        btn_assign = QPushButton("Assign file…")
        btn_assign.setToolTip("Choose which attribute file belongs to the selected detector")
        btn_assign.clicked.connect(self._on_assign_file)
        det.addWidget(btn_assign)
        self._btn_prefix = QPushButton("Set XRF prefix")
        self._btn_prefix.setToolTip("Replace the PV prefix of the XRF_* attributes with this "
                                    "detector's IOC prefix (in the table; Save to write)")
        self._btn_prefix.clicked.connect(self._apply_xrf_prefix)
        self._btn_prefix.setVisible(False)
        det.addWidget(self._btn_prefix)
        det.addStretch()
        lay.addLayout(det)

        top = QHBoxLayout()
        self._folder_lbl = QLabel("(no folder)")
        self._folder_lbl.setStyleSheet("color:#888;")
        btn_folder = QPushButton("Folder…")
        btn_folder.setToolTip("Folder that holds the *_Attributes.xml files")
        btn_folder.clicked.connect(self._on_choose_folder)
        self._file_combo = QComboBox()
        self._file_combo.setMinimumWidth(220)
        self._file_combo.activated.connect(self._on_file_chosen)
        btn_reload = QPushButton("Reload")
        btn_reload.setToolTip("Discard unsaved edits and read the file again")
        btn_reload.clicked.connect(lambda: self._load_file(self._path, force=True))
        top.addWidget(QLabel("Folder:"))
        top.addWidget(self._folder_lbl, 1)
        top.addWidget(btn_folder)
        top.addWidget(QLabel("File:"))
        top.addWidget(self._file_combo)
        top.addWidget(btn_reload)
        lay.addLayout(top)

        row = QHBoxLayout()
        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter by name, PV or description…")
        self._filter.setClearButtonEnabled(True)
        self._filter.textChanged.connect(self._apply_filter)
        row.addWidget(self._filter, 1)
        lay.addLayout(row)

        self._table = QTableWidget(0, len(COLS))
        self._table.setHorizontalHeaderLabels(COLS)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(C_NAME, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(C_SRC, QHeaderView.ResizeMode.Interactive)
        hh.setSectionResizeMode(C_DESC, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(C_NAME, 190)
        self._table.setColumnWidth(C_TYPE, 100)
        self._table.setColumnWidth(C_SRC, 330)
        self._table.setColumnWidth(C_DBR, 130)
        self._table.setColumnWidth(C_LIVE, 150)
        self._table.itemChanged.connect(self._on_item_changed)
        lay.addWidget(self._table, 1)

        btns = QHBoxLayout()

        def _b(text, tip, slot):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            btns.addWidget(b)
            return b

        _b("+ Attribute", "Add an attribute below the selected row", self._on_add)
        _b("+ Section", "Add a section comment below the selected row", self._on_add_section)
        _b("Duplicate", "Duplicate the selected rows", self._on_duplicate)
        _b("Delete", "Delete the selected rows", self._on_delete)
        _b("▲", "Move the selected rows up", lambda: self._move(-1))
        _b("▼", "Move the selected rows down", lambda: self._move(+1))
        btns.addSpacing(16)
        _b("Check PVs", "Connect to the PVs of the selected rows (all rows if none selected) "
           "and show their current value", self._on_check_pvs)
        _b("Copy to other files…", "Add the selected attributes to other attribute files "
           "in this folder", self._on_copy_to_files)
        btns.addStretch()
        self._btn_save = _b("Save", "Write the file (a backup is kept)", self._on_save)
        self._btn_save.setDefault(True)
        _b("Close", "", self.close)
        lay.addLayout(btns)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet("color:#888; font-size:11px;")
        lay.addWidget(self._status)

    # ── Detectors from the Devices & Plans table ──────────────────────────────

    def set_detectors(self, detectors: dict) -> None:
        """detectors: {device_name: {"kind": "AD"|"XRF"|"AD+XRF", "ioc_prefix": str}}."""
        self._detectors = dict(detectors or {})
        mapped = _load_settings().get("device_files", {})
        cur = self._det_combo.currentData()
        self._det_combo.blockSignals(True)
        self._det_combo.clear()
        self._det_combo.addItem("(choose a detector…)" if self._detectors
                                else "(no detectors in the Devices table)", None)
        show_all = self._chk_all_dev.isChecked()
        for name, info in sorted(self._detectors.items(), key=lambda kv: kv[0].lower()):
            if not info.get("kind") and not show_all:
                continue
            guess = self._guess_file(name) if self._folder else None
            f = mapped.get(name) or (guess.name if guess else None)
            self._det_combo.addItem(f"{name}  [{info.get('kind') or 'device'}]"
                                    + (f"  →  {f}" if f else ""), name)
        i = self._det_combo.findData(cur)
        self._det_combo.setCurrentIndex(max(0, i))
        self._det_combo.blockSignals(False)
        self._update_prefix_button()

    def _update_prefix_button(self):
        info = self._detectors.get(self._det_combo.currentData() or "", {})
        pre = info.get("ioc_prefix", "")
        self._btn_prefix.setVisible("XRF" in info.get("kind", ""))
        self._btn_prefix.setText(f"Set XRF prefix → {pre}" if pre else "Set XRF prefix…")

    def _guess_file(self, name: str) -> Path | None:
        """Attribute file of a detector: saved choice, else best match by name."""
        files = af.list_attribute_files(self._folder) if self._folder else []
        by_name = {p.name: p for p in files}
        saved = _load_settings().get("device_files", {}).get(name)
        if saved in by_name:
            return by_name[saved]
        low = name.lower()
        stems = {p: p.stem[:-len("_Attributes")] if p.stem.endswith("_Attributes") else p.stem
                 for p in files}
        for p, st in stems.items():
            if st.lower() == low:
                return p
        for p, st in stems.items():          # e.g. device "XRF_Dante" / file "XRF"
            if st and (st.lower() in low or low in st.lower()):
                return p
        if "XRF" in self._detectors.get(name, {}).get("kind", ""):
            for p, st in stems.items():      # dante / mca1 -> the XRF file
                if "xrf" in st.lower():
                    return p
        return None

    def _remember_file(self, name: str, path: Path) -> None:
        st = _load_settings()
        st.setdefault("device_files", {})[name] = path.name
        _save_settings(st)
        self.set_detectors(self._detectors)

    def _ask_file_for(self, name: str) -> Path | None:
        files = af.list_attribute_files(self._folder) if self._folder else []
        if not files:
            return None
        names = [p.name for p in files]
        cur = self._path.name if self._path and self._path.name in names else names[0]
        pick, ok = QInputDialog.getItem(
            self, "Attribute file", f"Which attribute file belongs to '{name}'?",
            names, names.index(cur), False)
        if not ok:
            return None
        path = self._folder / pick
        self._remember_file(name, path)
        return path

    def _ensure_folder(self) -> bool:
        if self._folder and self._folder.is_dir():
            return True
        self._on_choose_folder()
        return bool(self._folder and self._folder.is_dir())

    def select_detector(self, name: str, apply_prefix: bool = False) -> None:
        """Open the attribute file of detector *name* (ask once if it cannot be guessed)."""
        i = self._det_combo.findData(name)
        if i >= 0:
            self._det_combo.setCurrentIndex(i)
        self._update_prefix_button()
        if not self._ensure_folder():
            return
        path = self._guess_file(name) or self._ask_file_for(name)
        if path is None:
            self._set_status(f"No attribute file chosen for '{name}'.", "#e8c44a")
            return
        if path != self._path:
            if not self._confirm_discard():
                return
            self._file_combo.setCurrentIndex(max(0, self._file_combo.findText(path.name)))
            self._load_file(path, force=True)
        if apply_prefix:
            self._apply_xrf_prefix()

    def _on_detector_chosen(self, idx: int):
        name = self._det_combo.itemData(idx)
        if name:
            self.select_detector(name)
        else:
            self._update_prefix_button()

    def _on_assign_file(self):
        name = self._det_combo.currentData()
        if not name:
            self._set_status("Choose a detector first.", "#e8c44a")
            return
        if not self._ensure_folder():
            return
        path = self._ask_file_for(name)
        if path is not None:
            self.select_detector(name)

    def _apply_xrf_prefix(self):
        """Replace the XRF_* PV prefix in the table with the selected detector's IOC prefix."""
        from . import xrf_attributes as xa
        info = self._detectors.get(self._det_combo.currentData() or "", {})
        new = info.get("ioc_prefix", "")
        if self._path is None:
            return
        text = af.serialize(self._items())
        cur = xa.current_prefix(text)
        if not new:       # PV names not known yet (e.g. a plan is running): ask
            new, ok = QInputDialog.getText(
                self, "XRF IOC prefix",
                "IOC prefix of this detector (the part before the first ':'):",
                text=cur or "")
            new = new.strip().strip(":")
            if not ok or not new:
                return
        if cur is None:
            self._set_status("This file has no XRF_* attributes with a PV prefix.", "#e8c44a")
            return
        new_text, n = xa.replace_prefix(text, new, cur)
        if n == 0:
            self._set_status(f"XRF_* attributes already use '{cur}' ✓", "#2ca02c")
            return
        self._populate(af.parse(new_text))
        self._on_edited()
        self._set_status(f"{n} XRF_* attributes changed in the table: {cur} → {new}.  "
                         "Review, then Save.", "#e8c44a")

    # ── Folder / file ─────────────────────────────────────────────────────────

    def open_path(self, path: str | Path) -> None:
        """Show the editor on *path* (its folder is listed, the file selected)."""
        path = Path(path)
        folder = path if path.is_dir() else path.parent
        if folder.is_dir():
            self._set_folder(folder, select=None if path.is_dir() else path.name)

    def _set_folder(self, folder: Path, select: str | None = None) -> None:
        if not self._confirm_discard():
            return
        self._folder = folder
        self._folder_lbl.setText(str(folder))
        files = af.list_attribute_files(folder)
        self._file_combo.blockSignals(True)
        self._file_combo.clear()
        for p in files:
            self._file_combo.addItem(p.name, str(p))
        self._file_combo.blockSignals(False)
        if not files:
            self._path = None
            self._table.setRowCount(0)
            self._set_status("No attribute (*.xml with an <Attributes> root) files in "
                             "this folder.", "#e05050")
            return
        self.set_detectors(self._detectors)
        idx = max(0, self._file_combo.findText(select)) if select else 0
        self._file_combo.setCurrentIndex(idx)
        self._load_file(Path(self._file_combo.itemData(idx)), force=True)

    def _on_choose_folder(self):
        d = QFileDialog.getExistingDirectory(
            self, "Folder with the detector attribute files",
            str(getattr(self, "_folder", "") or ""))
        if d:
            self._set_folder(Path(d))

    def _on_file_chosen(self, idx: int):
        path = Path(self._file_combo.itemData(idx))
        if path == self._path:
            return
        if not self._confirm_discard():
            self._file_combo.setCurrentIndex(max(0, self._file_combo.findText(
                self._path.name if self._path else "")))
            return
        self._load_file(path, force=True)

    def _confirm_discard(self) -> bool:
        if not self._dirty:
            return True
        r = QMessageBox.question(
            self, "Unsaved changes",
            f"{self._path.name if self._path else 'The file'} has unsaved changes.\n"
            "Discard them?")
        return r == QMessageBox.StandardButton.Yes

    def _load_file(self, path: Path | None, force: bool = False) -> None:
        if path is None:
            return
        if not force and not self._confirm_discard():
            return
        try:
            text = path.read_text(encoding="utf-8")
            items = af.parse(text)
            stamp = af.file_stamp(path)
        except Exception as e:
            self._set_status(f"⚠ Cannot open {path.name}: {e}", "#e05050")
            return
        self._path, self._stamp = path, stamp
        self._populate(items)
        self._set_dirty(False)
        self._set_status(f"{path.name}: {sum(i['kind'] == 'attr' for i in items)} attributes")
        self.setWindowTitle(f"Detector Attribute Files — {path.name}")
        st = _load_settings()
        st.update(folder=str(path.parent), file=path.name)
        _save_settings(st)
        self._validate()

    # ── Table <-> items ───────────────────────────────────────────────────────

    def _populate(self, items: list, select: list | None = None) -> None:
        self._building = True
        t = self._table
        t.setRowCount(0)
        t.setRowCount(len(items))
        italic = QFont()
        italic.setItalic(True)
        for r, it in enumerate(items):
            if it["kind"] == "comment":
                cell = QTableWidgetItem(it["text"])
                cell.setFont(italic)
                cell.setBackground(_SECT)
                cell.setData(_ROLE, {"kind": "comment"})
                cell.setToolTip("Section comment (edit the text)")
                t.setItem(r, C_NAME, cell)
                t.setSpan(r, C_NAME, 1, C_DESC - C_NAME + 1)
                continue
            f = it["fields"]
            extras = {k: v for k, v in f.items() if k not in
                      ("name", "type", "source", "dbrtype", "datatype", "description")}
            name = QTableWidgetItem(f.get("name", ""))
            name.setData(_ROLE, {"kind": "attr", "extras": extras,
                                 "dbr_key": "datatype" if f.get("type") == "PARAM"
                                 and "datatype" in f else "dbrtype"})
            t.setItem(r, C_NAME, name)
            t.setCellWidget(r, C_TYPE, self._combo(af.TYPES, f.get("type", "EPICS_PV")))
            t.setItem(r, C_SRC, QTableWidgetItem(f.get("source", "")))
            dbr_key = "datatype" if f.get("type") == "PARAM" and "datatype" in f else "dbrtype"
            opts = af.DATATYPES if dbr_key == "datatype" else af.DBR_TYPES
            t.setCellWidget(r, C_DBR, self._combo(opts, f.get(dbr_key, ""), editable=True))
            t.setItem(r, C_DESC, QTableWidgetItem(f.get("description", "")))
            live = QTableWidgetItem("")
            live.setFlags(live.flags() & ~Qt.ItemFlag.ItemIsEditable)
            live.setForeground(QBrush(QColor("#888")))
            t.setItem(r, C_LIVE, live)
        self._building = False
        self._apply_filter()
        if select:
            sm, model = t.selectionModel(), t.model()
            sm.clearSelection()
            for r in select:
                if 0 <= r < t.rowCount():
                    sm.select(model.index(r, 0), sm.SelectionFlag.Select | sm.SelectionFlag.Rows)

    def _combo(self, options, current: str, editable: bool = False) -> QComboBox:
        cb = QComboBox()
        cb.setEditable(editable)
        cb.addItems(list(options))
        if current and cb.findText(current) < 0:
            cb.addItem(current)
        cb.setCurrentText(current)
        cb.wheelEvent = lambda e: e.ignore()
        cb.currentTextChanged.connect(self._on_edited)
        return cb

    def _items(self) -> list:
        t = self._table
        out = []
        for r in range(t.rowCount()):
            name_item = t.item(r, C_NAME)
            meta = name_item.data(_ROLE) or {}
            if meta.get("kind") == "comment":
                out.append(af.new_comment(name_item.text()))
                continue
            typ = t.cellWidget(r, C_TYPE).currentText()
            dbr = t.cellWidget(r, C_DBR).currentText().strip()
            f = {"name": name_item.text().strip(), "type": typ,
                 "source": t.item(r, C_SRC).text().strip()}
            key = "datatype" if typ in ("PARAM", "CONSTANT") else "dbrtype"
            if dbr:
                f[key] = dbr
            f.update(meta.get("extras", {}))
            desc = t.item(r, C_DESC).text().strip()
            if desc:
                f["description"] = desc
            out.append({"kind": "attr", "fields": f})
        return out

    def _selected_rows(self) -> list:
        return sorted({i.row() for i in self._table.selectionModel().selectedRows()})

    # ── Editing events ────────────────────────────────────────────────────────

    def _on_item_changed(self, _item):
        if not self._building:
            self._on_edited()

    def _on_edited(self, *_):
        if self._building:
            return
        self._set_dirty(True)
        self._validate_timer.start(300)

    def _set_dirty(self, dirty: bool):
        self._dirty = dirty
        name = self._path.name if self._path else ""
        self.setWindowTitle(f"Detector Attribute Files — {name}{' *' if dirty else ''}")
        self._btn_save.setEnabled(bool(self._path))

    def _set_status(self, msg: str, color: str = "#888"):
        self._status.setText(msg)
        self._status.setStyleSheet(f"color:{color}; font-size:11px;")

    def _validate(self):
        problems = af.validate(self._items())
        self._building = True
        n_err = n_warn = 0
        for r in range(self._table.rowCount()):
            meta = (self._table.item(r, C_NAME).data(_ROLE) or {})
            if meta.get("kind") == "comment":
                continue
            lvl, msg = problems.get(r, (None, ""))
            brush = _ERR if lvl == "error" else _WARN if lvl == "warn" else _NONE
            for c in (C_NAME, C_SRC, C_DESC):
                it = self._table.item(r, c)
                if it is not None:
                    it.setBackground(brush)
                    it.setToolTip(msg)
            n_err += lvl == "error"
            n_warn += lvl == "warn"
        self._building = False
        n = sum(1 for i in self._items() if i["kind"] == "attr")
        txt = f"{self._path.name if self._path else ''}: {n} attributes"
        if n_err or n_warn:
            txt += f"  —  {n_err} error(s), {n_warn} warning(s) (hover a highlighted row)"
        self._set_status(txt, "#e05050" if n_err else "#e8c44a" if n_warn else "#888")

    def _apply_filter(self):
        needle = self._filter.text().strip().lower()
        for r in range(self._table.rowCount()):
            if not needle:
                self._table.setRowHidden(r, False)
                continue
            meta = self._table.item(r, C_NAME).data(_ROLE) or {}
            if meta.get("kind") == "comment":
                self._table.setRowHidden(r, True)
                continue
            hay = " ".join((self._table.item(r, c).text() if self._table.item(r, c) else "")
                           for c in (C_NAME, C_SRC, C_DESC)).lower()
            self._table.setRowHidden(r, needle not in hay)

    # ── Row operations ────────────────────────────────────────────────────────

    def _insert_at(self) -> int:
        rows = self._selected_rows()
        return (rows[-1] + 1) if rows else self._table.rowCount()

    def _on_add(self):
        items, at = self._items(), self._insert_at()
        items.insert(at, af.new_attr(name="New_Attribute"))
        self._populate(items, [at])
        self._table.scrollToItem(self._table.item(at, C_NAME))
        self._table.editItem(self._table.item(at, C_NAME))
        self._on_edited()

    def _on_add_section(self):
        items, at = self._items(), self._insert_at()
        items.insert(at, af.new_comment("New section"))
        self._populate(items, [at])
        self._table.editItem(self._table.item(at, C_NAME))
        self._on_edited()

    def _on_duplicate(self):
        rows = self._selected_rows()
        if not rows:
            return
        items = self._items()
        at = rows[-1] + 1
        copies = []
        for r in rows:
            c = {"kind": items[r]["kind"]}
            if c["kind"] == "attr":
                c["fields"] = dict(items[r]["fields"])
                c["fields"]["name"] = c["fields"].get("name", "") + "_copy"
            else:
                c["text"] = items[r]["text"]
            copies.append(c)
        items[at:at] = copies
        self._populate(items, list(range(at, at + len(copies))))
        self._on_edited()

    def _on_delete(self):
        rows = self._selected_rows()
        if not rows:
            return
        items = self._items()
        named = [items[r]["fields"].get("name", "") if items[r]["kind"] == "attr"
                 else f"[{items[r]['text']}]" for r in rows]
        if len(rows) > 1 or items[rows[0]]["kind"] == "attr":
            msg = "Delete " + (named[0] if len(rows) == 1 else f"{len(rows)} rows") + "?"
            if QMessageBox.question(self, "Delete", msg) != QMessageBox.StandardButton.Yes:
                return
        items = [it for i, it in enumerate(items) if i not in set(rows)]
        self._populate(items, [min(rows[0], len(items) - 1)] if items else None)
        self._on_edited()

    def _move(self, delta: int):
        rows = self._selected_rows()
        items = self._items()
        if not rows or (delta < 0 and rows[0] == 0) or (delta > 0 and rows[-1] >= len(items) - 1):
            return
        for r in (rows if delta < 0 else rows[::-1]):
            items[r], items[r + delta] = items[r + delta], items[r]
        self._populate(items, [r + delta for r in rows])
        self._on_edited()

    # ── PV check ──────────────────────────────────────────────────────────────

    def _on_check_pvs(self):
        if self._checker is not None and self._checker.isRunning():
            return
        rows = self._selected_rows() or range(self._table.rowCount())
        jobs = []
        for r in rows:
            meta = self._table.item(r, C_NAME).data(_ROLE) or {}
            if meta.get("kind") != "attr":
                continue
            if self._table.cellWidget(r, C_TYPE).currentText() != "EPICS_PV":
                continue
            pv = self._table.item(r, C_SRC).text().strip()
            if pv:
                jobs.append((r, pv))
        if not jobs:
            self._set_status("No EPICS_PV rows to check.")
            return
        self._building = True
        for r, _pv in jobs:
            self._table.item(r, C_LIVE).setText("…")
        self._building = False
        self._set_status(f"Checking {len(jobs)} PVs…")
        self._checker = _PVChecker(jobs, self)
        self._checker.result.connect(self._on_pv_result)
        self._checker.finished_all.connect(self._on_pv_done)
        self._checker.start()

    def _on_pv_result(self, row: int, pv: str, text: str):
        if row >= self._table.rowCount():
            return
        src = self._table.item(row, C_SRC)
        if src is None or src.text().strip() != pv:      # rows were edited meanwhile
            return
        it = self._table.item(row, C_LIVE)
        self._building = True
        it.setText(text)
        it.setForeground(QBrush(QColor("#6ddc6d" if text.startswith("✓") else "#e05050")))
        self._building = False

    def _on_pv_done(self, n_ok: int, n_total: int):
        bad = n_total - n_ok
        self._set_status(f"{n_ok} of {n_total} PVs connected"
                         + (f" — {bad} not reachable (wrong name, IOC down, or not on this "
                            "network)" if bad else ""),
                         "#e8c44a" if bad else "#2ca02c")

    # ── Copy to other files ───────────────────────────────────────────────────

    def _on_copy_to_files(self):
        if self._path is None:
            return
        items = self._items()
        rows = self._selected_rows()
        sel = [items[r] for r in rows if items[r]["kind"] == "attr"]
        if not sel:
            self._set_status("Select the attribute rows to copy first.", "#e8c44a")
            return
        others = [p for p in af.list_attribute_files(self._path.parent) if p != self._path]
        if not others:
            self._set_status("There are no other attribute files in this folder.", "#e8c44a")
            return
        dlg = _CopyDialog(others, len(sel), self)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.chosen():
            return
        report = []
        for target in dlg.chosen():
            try:
                merged, added, replaced = af.merge_into(af.parse(target.read_text("utf-8")), sel)
                af.write_atomic(target, af.serialize(merged))
                report.append(f"{target.name}: {added} added, {replaced} replaced")
            except Exception as e:
                report.append(f"{target.name}: FAILED ({e})")
        self._set_status("Copied — " + "; ".join(report), "#2ca02c")

    # ── Save ──────────────────────────────────────────────────────────────────

    def _on_save(self) -> bool:
        if self._path is None:
            return False
        self._validate_timer.stop()
        items = self._items()
        problems = af.validate(items)
        errs = [(i, m) for i, (lvl, m) in problems.items() if lvl == "error"]
        if errs:
            i, m = errs[0]
            if QMessageBox.question(
                    self, "Save with errors?",
                    f"{len(errs)} row(s) have errors (first: row {i + 1}: {m}).\n"
                    "Save anyway?") != QMessageBox.StandardButton.Yes:
                return False
        try:
            if af.file_stamp(self._path) != self._stamp:
                if QMessageBox.question(
                        self, "File changed on disk",
                        f"{self._path.name} was modified by someone else (or another "
                        "program) since you opened it.\nOverwrite it with your version?"
                ) != QMessageBox.StandardButton.Yes:
                    return False
            bak = af.write_atomic(self._path, af.serialize(items))
            self._stamp = af.file_stamp(self._path)
        except Exception as e:
            QMessageBox.critical(self, "Save failed", str(e))
            return False
        self._set_dirty(False)
        self._set_status(f"✓ Saved {self._path.name}"
                         + (f" (backup: {Path(bak).name})" if bak else "")
                         + ".  Re-load the attributes file in the detector IOC for it to "
                           "take effect.", "#2ca02c")
        return True

    def closeEvent(self, ev):
        if self._dirty:
            r = QMessageBox.question(
                self, "Unsaved changes",
                f"Save the changes to {self._path.name}?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel)
            if r == QMessageBox.StandardButton.Cancel or (
                    r == QMessageBox.StandardButton.Save and not self._on_save()):
                ev.ignore()
                return
        if self._checker is not None and self._checker.isRunning():
            self._checker.wait(5000)
        super().closeEvent(ev)


_EDITOR: AttributeEditorDialog | None = None


def show_editor(detectors: dict | None = None, select: str | None = None,
                path: str | Path | None = None, apply_prefix: bool = False) -> AttributeEditorDialog:
    """Show the (single) attribute editor window.

    *detectors* = detectors known from the Devices & Plans table, *select* = detector to
    open, *path* = a file/folder to open, *apply_prefix* = set the XRF prefix in the table."""
    global _EDITOR
    if _EDITOR is None:
        _EDITOR = AttributeEditorDialog(parent=None)
    ed = _EDITOR
    if detectors is not None:
        ed.set_detectors(detectors)
    ed.show()
    ed.raise_()
    ed.activateWindow()
    if path:
        ed.open_path(path)
    if select:
        ed.select_detector(select, apply_prefix=apply_prefix)
    return ed
