"""Beamline Settings tab: save / restore many PVs per energy (GUI for beamline_settings.py).

One-click snapshot of the PV list (mono, mirrors, amplifier gains / offsets / units, slits ...),
stored in the profile's MongoDB; restore writes the saved values back over Channel Access after a
comparison and an explicit confirmation.
"""
from __future__ import annotations

import time

from qtpy.QtCore import Qt, QThread, Signal
from qtpy.QtGui import QColor
from qtpy.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QInputDialog, QListWidget, QListWidgetItem, QSplitter, QTableWidget, QTableWidgetItem, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import beamline_settings as bs

_AMBER, _RED, _GREY, _GREEN = QColor("#e8a33d"), QColor("#e05050"), QColor("#888888"), QColor("#4caf50")


class _Job(QThread):
    """Run ``fn(progress)`` off the GUI thread."""
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(int, int, str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._fn(self.progress.emit))
        except Exception as exc:                       # shown to the user, never silent
            self.failed.emit(str(exc) or type(exc).__name__)


_KEY = Qt.ItemDataRole.UserRole + 1          # sort key stored on an item (numbers sort as numbers)


class _SortItem(QTableWidgetItem):
    """Table item that sorts by an explicit key (energy, time, count ...) instead of its text."""

    def __lt__(self, other):
        a, b = self.data(_KEY), other.data(_KEY)
        if a is None or b is None:
            return self.text().lower() < other.text().lower()
        try:
            return a < b
        except TypeError:
            return str(a) < str(b)


def _ro(text, color=None, align=None, key=None):
    it = _SortItem(text)
    it.setData(_KEY, key if key is not None else text.lower())
    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
    if color is not None:
        it.setForeground(color)
    if align is not None:
        it.setTextAlignment(align)
    return it


def _when(t) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(t)))
    except (TypeError, ValueError):
        return ""


# ── Groups dialog ─────────────────────────────────────────────────────────────

class GroupsDialog(QDialog):
    """Add, rename, delete and reorder the groups.  The order is the order in which a restore
    writes them.  'Other' always exists; deleting a group moves its PVs to 'Other'."""

    def __init__(self, groups, counts, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Groups")
        self.resize(420, 420)
        self._counts = counts
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Groups, in restore order (top is written first).\n"
                             "Double-click a name to rename it."))
        self.list = QListWidget()
        for g in groups:
            self._add_item(g, g)
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        for text, slot in (("Add…", self._add), ("Delete", self._delete),
                           ("▲", lambda: self._move(-1)), ("▼", lambda: self._move(1))):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _add_item(self, text, orig):
        it = QListWidgetItem(text)
        it.setData(Qt.ItemDataRole.UserRole, orig)
        n = self._counts.get(orig, 0) if orig else 0
        it.setToolTip(f"{n} PV(s) in this group" if orig else "new group")
        if text == "Other":
            it.setToolTip("Always present: the group for PVs without another group")
        else:
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
        self.list.addItem(it)
        return it

    def _names(self):
        return [self.list.item(i).text().strip() for i in range(self.list.count())]

    def _add(self):
        name, ok = QInputDialog.getText(self, "New group", "Group name:")
        name = name.strip()
        if not ok or not name:
            return
        if name in self._names():
            QMessageBox.information(self, "Groups", f"‘{name}’ already exists.")
            return
        self.list.setCurrentItem(self._add_item(name, None))

    def _delete(self):
        it = self.list.currentItem()
        if it is None:
            return
        if it.text() == "Other":
            QMessageBox.information(self, "Groups", "‘Other’ cannot be deleted.")
            return
        n = self._counts.get(it.data(Qt.ItemDataRole.UserRole), 0)
        if n and QMessageBox.question(
                self, "Delete group", f"{n} PV(s) are in ‘{it.text()}’; they will move to ‘Other’.  Delete the group?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.list.takeItem(self.list.row(it))

    def _move(self, d):
        r = self.list.currentRow()
        if r < 0 or not 0 <= r + d < self.list.count():
            return
        it = self.list.takeItem(r)
        self.list.insertItem(r + d, it)
        self.list.setCurrentRow(r + d)

    def _ok(self):
        names = self._names()
        if any(not n for n in names) or len(set(names)) != len(names):
            QMessageBox.warning(self, "Groups", "Group names must be non-empty and unique.")
            return
        if "Other" not in names:
            QMessageBox.warning(self, "Groups", "‘Other’ must stay in the list.")
            return
        self.accept()

    def result(self):
        """(groups in order, {old name: new name} for renamed groups, set of deleted group names)."""
        names, mapping, kept = [], {}, set()
        for i in range(self.list.count()):
            it = self.list.item(i)
            new, orig = it.text().strip(), it.data(Qt.ItemDataRole.UserRole)
            names.append(new)
            if orig:
                kept.add(orig)
                if new != orig:
                    mapping[orig] = new
        deleted = {g for g in self._counts if g not in kept}
        return names, mapping, deleted


# ── PV list editor ────────────────────────────────────────────────────────────

class PVListEditor(QDialog):
    """Choose the PVs to save: pick from the Devices list or type a name; set group / restore flag."""

    def __init__(self, entries, energy_pv, candidates, backend, groups=None, parent=None, profile=""):
        super().__init__(parent)
        self.setWindowTitle("Beamline settings - PV list")
        self.resize(1150, 640)
        self._profile_name = profile
        self._groups = bs.normalize_groups(groups, entries)
        self._backend = backend
        self._candidates = candidates
        self._jobs = []
        root = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Energy PV (tags each snapshot):"))
        self.energy_pv = QComboBox()
        self.energy_pv.setEditable(True)
        self.energy_pv.setMinimumWidth(320)
        self.energy_pv.setToolTip("PV that reads the energy in keV, e.g. the mono energy readback.\n"
                                  "Read when you save a snapshot; you can still edit the value there.")
        top.addWidget(self.energy_pv)
        top.addStretch()
        root.addLayout(top)

        split = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(split, 1)

        # left: Devices list
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(QLabel("<b>Available PVs</b> (from the Devices list)"))
        row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search device / signal / PV…")
        self.search.textChanged.connect(self._fill_tree)
        row.addWidget(self.search, 1)
        self.grp_filter = QComboBox()
        self.grp_filter.addItems(["All groups"] + self._groups)
        self.grp_filter.currentIndexChanged.connect(self._fill_tree)
        row.addWidget(self.grp_filter)
        lv.addLayout(row)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["Device / signal", "PV", "Suggested group"])
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSortingEnabled(True)                  # click a header to sort devices / signals
        self.tree.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemDoubleClicked.connect(lambda *_: self._add_selected())
        lv.addWidget(self.tree, 1)
        if not candidates:
            hint = QLabel("No device PVs available yet - connect to the RE Manager and open the "
                          "environment, or add PVs by name below.")
            hint.setWordWrap(True)
            hint.setStyleSheet("color:#e8a33d;")
            lv.addWidget(hint)
        b = QHBoxLayout()
        self.btn_add = QPushButton("Add selected →")
        self.btn_add.clicked.connect(self._add_selected)
        self.btn_add_shown = QPushButton("Add all shown →")
        self.btn_add_shown.clicked.connect(self._add_shown)
        b.addWidget(self.btn_add)
        b.addWidget(self.btn_add_shown)
        b.addStretch()
        lv.addLayout(b)
        manual = QHBoxLayout()
        self.manual = QLineEdit()
        self.manual.setPlaceholderText("Add a PV by name, e.g. 15IDC:A1sens_num.VAL")
        self.manual.returnPressed.connect(self._add_manual)
        manual.addWidget(self.manual, 1)
        bm = QPushButton("Add PV")
        bm.clicked.connect(self._add_manual)
        manual.addWidget(bm)
        lv.addLayout(manual)
        split.addWidget(left)

        # right: chosen list
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        self.lbl_count = QLabel("")
        rv.addWidget(self.lbl_count)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Restore", "Group", "Label", "PV", "Conn."])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        h = self.table.horizontalHeader()
        h.setSectionsClickable(True)
        h.setToolTip("Click a header to sort the list (the new order is what gets saved)")
        h.sectionClicked.connect(self._sort_table)
        self._sort_col, self._sort_order = -1, Qt.SortOrder.AscendingOrder
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        rv.addWidget(self.table, 1)
        r1 = QHBoxLayout()
        for text, slot in (("Remove", self._remove), ("▲", lambda: self._move(-1)),
                           ("▼", lambda: self._move(1)), ("Check connections", self._check)):
            btn = QPushButton(text)
            btn.clicked.connect(slot)
            r1.addWidget(btn)
        r1.addStretch()
        b_imp = QPushButton("Import…")
        b_imp.setToolTip("Load a PV list from a file (JSON exported from here, or a CSV with the columns "
                         "group, label, pv, restore).  Nothing is stored until you press Save.")
        b_imp.clicked.connect(self._import)
        b_exp = QPushButton("Export…")
        b_exp.setToolTip("Write this list to a file: JSON (a template for other profiles or computers) or "
                         "CSV (edit in a spreadsheet).  Works on what you see here, saved or not.")
        b_exp.clicked.connect(self._export)
        r1.addWidget(b_imp)
        r1.addWidget(b_exp)
        rv.addLayout(r1)
        r2 = QHBoxLayout()
        r2.addWidget(QLabel("Set group of selected:"))
        self.set_group = QComboBox()
        self.set_group.setEditable(True)
        self.set_group.addItems(self._groups)
        r2.addWidget(self.set_group)
        bg = QPushButton("Apply")
        bg.clicked.connect(self._apply_group)
        r2.addWidget(bg)
        bn = QPushButton("New group…")
        bn.setToolTip("Create a group (for parameters not covered by the standard groups) and put the "
                      "selected rows in it")
        bn.clicked.connect(self._new_group)
        r2.addWidget(bn)
        bm = QPushButton("Groups…")
        bm.setToolTip("Add, rename, delete and reorder groups (the order is the restore order)")
        bm.clicked.connect(self._manage_groups)
        r2.addWidget(bm)
        r2.addSpacing(14)
        br = QPushButton("Restore on/off")
        br.setToolTip("Toggle the Restore flag of the selected rows.\n"
                      "Rows with Restore off are saved and compared but never written back.")
        br.clicked.connect(self._toggle_restore)
        r2.addWidget(br)
        r2.addStretch()
        rv.addLayout(r2)
        split.addWidget(right)
        split.setSizes([480, 650])

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        for e in entries:
            self._append(e)
        self.energy_pv.setEditText(energy_pv or "")
        self._group_sort()
        self._fill_tree()
        self._count()

    # --- left side
    def _chosen_pvs(self) -> set:
        return {self.table.item(r, 3).text() for r in range(self.table.rowCount())}

    def _fill_tree(self, *_):
        self.tree.setSortingEnabled(False)                 # no re-sort per inserted row
        self.tree.clear()
        text = self.search.text().strip().lower()
        gfilter = self.grp_filter.currentText()
        have = self._chosen_pvs()
        by_dev: dict = {}
        for c in self._candidates:
            if c["pv"] in have:
                continue
            if gfilter != "All groups" and c["group"] != gfilter:
                continue
            if text and text not in f"{c['device']} {c['signal']} {c['pv']}".lower():
                continue
            by_dev.setdefault(c["device"], []).append(c)
        for dev, items in by_dev.items():
            top = QTreeWidgetItem([dev, "", ""])
            top.setFlags(top.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self.tree.addTopLevelItem(top)
            for c in items:
                child = QTreeWidgetItem([c["signal"], c["pv"], c["group"]])
                child.setData(0, Qt.ItemDataRole.UserRole, c)
                top.addChild(child)
            top.setExpanded(bool(text) or gfilter != "All groups")
        self.tree.setSortingEnabled(True)                  # applies the header's current sort

    def _selected_candidates(self):
        out = []
        for it in self.tree.selectedItems():
            c = it.data(0, Qt.ItemDataRole.UserRole)
            if c:
                out.append(c)
        return out

    def _add_selected(self):
        for c in self._selected_candidates():
            self._append(c)
        self._group_sort()
        self._fill_tree()
        self._count()

    def _add_shown(self):
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for j in range(top.childCount()):
                self._append(top.child(j).data(0, Qt.ItemDataRole.UserRole))
        self._group_sort()
        self._fill_tree()
        self._count()

    def _add_manual(self):
        pv = self.manual.text().strip()
        if pv and pv not in self._chosen_pvs():
            self._append(bs.make_entry(pv))
            self.manual.clear()
            self._group_sort()
            self._fill_tree()
            self._count()

    # --- right side
    def _group_combo(self, group):
        cb = QComboBox()
        cb.setEditable(True)
        cb.addItems(self._groups)
        cb.setCurrentText(group or "Other")
        return cb

    def _row_groups(self) -> list:
        return [self.table.cellWidget(r, 1).currentText().strip() or "Other"
                for r in range(self.table.rowCount())]

    def _refresh_group_widgets(self, row_groups=None):
        """Rebuild every group drop-down from self._groups (rows keep / get ``row_groups``)."""
        row_groups = row_groups if row_groups is not None else self._row_groups()
        for r, g in enumerate(row_groups):
            cb = self.table.cellWidget(r, 1)
            cb.blockSignals(True)
            cb.clear()
            cb.addItems(self._groups)
            cb.setCurrentText(g)
            cb.blockSignals(False)
        cur = self.set_group.currentText()
        self.set_group.clear()
        self.set_group.addItems(self._groups)
        self.set_group.setCurrentText(cur if cur in self._groups else self._groups[0])
        f = self.grp_filter.currentText()
        self.grp_filter.blockSignals(True)
        self.grp_filter.clear()
        self.grp_filter.addItems(["All groups"] + self._groups)
        self.grp_filter.setCurrentText(f if f in self._groups else "All groups")
        self.grp_filter.blockSignals(False)
        self._fill_tree()

    def _manage_groups(self):
        # a group typed straight into a row is a real group too: list it before editing
        self._groups = bs.normalize_groups(self._groups, [{"group": g} for g in self._row_groups()])
        counts = {}
        for g in self._row_groups():
            counts[g] = counts.get(g, 0) + 1
        dlg = GroupsDialog(self._groups, counts, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        names, mapping, deleted = dlg.result()
        rows = bs.rename_groups([{"group": g} for g in self._row_groups()], mapping, deleted)
        self._groups = bs.normalize_groups(names)
        self._refresh_group_widgets([r["group"] for r in rows])
        self._group_sort()

    def _new_group(self):
        name, ok = QInputDialog.getText(self, "New group", "Group name:")
        name = name.strip()
        if not ok or not name:
            return
        if name not in self._groups:
            self._groups.append(name)
            self._refresh_group_widgets()
        self.set_group.setCurrentText(name)
        for r in self._rows():
            self.table.cellWidget(r, 1).setCurrentText(name)
        self._group_sort()

    def _append(self, e):
        if e["pv"] in self._chosen_pvs():
            return
        r = self.table.rowCount()
        self.table.insertRow(r)
        chk = QCheckBox()
        chk.setChecked(bool(e.get("restore", True)))
        holder = QWidget()
        hl = QHBoxLayout(holder)
        hl.setContentsMargins(8, 0, 0, 0)
        hl.addWidget(chk)
        self.table.setCellWidget(r, 0, holder)
        self.table.setCellWidget(r, 1, self._group_combo(e.get("group")))
        self.table.setItem(r, 2, QTableWidgetItem(e.get("label") or e["pv"]))
        pv_item = QTableWidgetItem(e["pv"])
        pv_item.setData(Qt.ItemDataRole.UserRole, {"device": e.get("device", ""), "signal": e.get("signal", "")})
        self.table.setItem(r, 3, pv_item)
        self.table.setItem(r, 4, _ro(""))

    def _count(self):
        self.lbl_count.setText(f"<b>PVs to save</b>: {self.table.rowCount()}")
        pvs = [self.table.item(r, 3).text() for r in range(self.table.rowCount())]
        cur = self.energy_pv.currentText()
        self.energy_pv.blockSignals(True)
        self.energy_pv.clear()
        self.energy_pv.addItems(pvs)
        self.energy_pv.setEditText(cur)
        self.energy_pv.blockSignals(False)

    def _rows(self):
        return sorted({i.row() for i in self.table.selectedIndexes()})

    def _conn_marks(self) -> dict:
        return {self.table.item(r, 3).text(): self.table.item(r, 4).text() for r in range(self.table.rowCount())
                if self.table.item(r, 4) is not None and self.table.item(r, 4).text()}

    def _rebuild(self, entries, conn=None, selected=None):
        """Re-create the table rows in the given order, keeping the connection marks and selection."""
        conn = conn if conn is not None else self._conn_marks()
        selected = set(selected or ())
        self.table.setRowCount(0)
        for e in entries:
            self._append(e)
        for r in range(self.table.rowCount()):
            pv = self.table.item(r, 3).text()
            t = conn.get(pv)
            if t:
                self.table.setItem(r, 4, _ro(t, _GREEN if t == "✓" else _RED, Qt.AlignmentFlag.AlignCenter))
        sm = self.table.selectionModel()
        for r in range(self.table.rowCount()):
            if self.table.item(r, 3).text() in selected:
                sm.select(self.table.model().index(r, 0), sm.SelectionFlag.Select | sm.SelectionFlag.Rows)

    def _selected_pvs(self) -> set:
        return {self.table.item(r, 3).text() for r in self._rows()}

    def _group_sort(self):
        """Keep the list ordered by group, in the restore order.  Stable: the order inside a group
        (and any sort the user applied within it) is kept; new PVs go to the end of their group."""
        gidx = {g: i for i, g in enumerate(self._groups)}
        entries = self.entries()
        entries.sort(key=lambda e: gidx.get(e["group"], len(gidx)))
        self._rebuild(entries, selected=self._selected_pvs())
        self._sort_col, self._sort_order = 1, Qt.SortOrder.AscendingOrder
        self.table.horizontalHeader().setSortIndicator(1, Qt.SortOrder.AscendingOrder)
        self.table.horizontalHeader().setSortIndicatorShown(True)

    def _sort_table(self, col: int):
        """Sort the chosen list by a column (click again to reverse).  The table holds widgets, so
        it is re-built in the new order; the saved list keeps that order."""
        order = (Qt.SortOrder.DescendingOrder
                 if self._sort_col == col and self._sort_order == Qt.SortOrder.AscendingOrder
                 else Qt.SortOrder.AscendingOrder)
        conn = self._conn_marks()
        entries = self.entries()
        gidx = {g: i for i, g in enumerate(self._groups)}
        keys = {
            0: lambda e: (not e["restore"], e["label"].lower()),                   # restore on first
            1: lambda e: (gidx.get(e["group"], 99), e["label"].lower()),           # in restore order
            2: lambda e: e["label"].lower(),
            3: lambda e: e["pv"].lower(),
            4: lambda e: (conn.get(e["pv"], "") != "✓", conn.get(e["pv"], "") == "", e["pv"].lower()),
        }
        entries.sort(key=keys.get(col, keys[2]), reverse=(order == Qt.SortOrder.DescendingOrder))
        self._rebuild(entries, conn, self._selected_pvs())
        self._sort_col, self._sort_order = col, order
        self.table.horizontalHeader().setSortIndicator(col, order)
        self.table.horizontalHeader().setSortIndicatorShown(True)

    def _remove(self):
        for r in reversed(self._rows()):
            self.table.removeRow(r)
        self._fill_tree()
        self._count()

    def _move(self, d):
        rows = self._rows()
        if not rows:
            return
        entries = self.entries()
        if d < 0 and rows[0] == 0 or d > 0 and rows[-1] == len(entries) - 1:
            return
        order = list(range(len(entries)))
        for r in (rows if d < 0 else reversed(rows)):
            order[r], order[r + d] = order[r + d], order[r]
        self._rebuild([entries[i] for i in order], selected={entries[i]["pv"] for i in rows})

    def _apply_group(self):
        g = self.set_group.currentText().strip() or "Other"
        for r in self._rows():
            self.table.cellWidget(r, 1).setCurrentText(g)
        self._group_sort()

    def _toggle_restore(self):
        rows = self._rows()
        if not rows:
            return
        chks = [self.table.cellWidget(r, 0).findChild(QCheckBox) for r in rows]
        new = not all(c.isChecked() for c in chks)
        for c in chks:
            c.setChecked(new)

    def _check(self):
        names = [self.table.item(r, 3).text() for r in range(self.table.rowCount())]
        if not names:
            return
        job = _Job(lambda _p: self._backend.read(names, 3.0), self)
        self._jobs.append(job)

        def _done(res):
            for r in range(self.table.rowCount()):
                ok = bool((res.get(self.table.item(r, 3).text()) or {}).get("connected"))
                self.table.setItem(r, 4, _ro("✓" if ok else "✗", _GREEN if ok else _RED,
                                             Qt.AlignmentFlag.AlignCenter))
        job.done.connect(_done)
        job.failed.connect(lambda m: QMessageBox.warning(self, "PV check", m))
        job.finished.connect(lambda j=job: self._jobs.remove(j) if j in self._jobs else None)
        job.start()

    def entries(self) -> list[dict]:
        out = []
        for r in range(self.table.rowCount()):
            meta = self.table.item(r, 3).data(Qt.ItemDataRole.UserRole) or {}
            out.append({
                "pv": self.table.item(r, 3).text().strip(),
                "label": self.table.item(r, 2).text().strip(),
                "group": self.table.cellWidget(r, 1).currentText().strip() or "Other",
                "restore": self.table.cellWidget(r, 0).findChild(QCheckBox).isChecked(),
                "device": meta.get("device", ""), "signal": meta.get("signal", ""),
            })
        return bs.clean_entries(out)

    def current_config(self) -> dict:
        return {"entries": self.entries(), "energy_pv": self.result_energy_pv(),
                "groups": self.result_groups()}

    def apply_config(self, cfg: dict) -> None:
        """Show ``cfg`` ({"entries","energy_pv","groups"}) in the editor (not stored yet)."""
        entries = bs.clean_entries(cfg.get("entries", []))
        self._groups = bs.normalize_groups(cfg.get("groups"), entries)
        self.table.setRowCount(0)
        for e in entries:
            self._append(e)
        self._count()
        self.energy_pv.setEditText(cfg.get("energy_pv") or "")
        self._refresh_group_widgets()
        self._group_sort()

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Export PV list", "pv_list.json", "PV list template (*.json);;Spreadsheet (*.csv)")
        if not path:
            return
        try:
            bs.save_list_file(path, self.current_config(), self._profile_name)
        except (OSError, bs.SettingsError) as exc:
            QMessageBox.warning(self, "Export", f"Could not write the file:\n{exc}")
            return
        self.lbl_count.setText(f"<b>PVs to save</b>: {self.table.rowCount()} &nbsp; "
                               f"<span style='color:#4caf50'>exported to {path}</span>")

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import PV list", "", "PV list (*.json *.csv);;All files (*)")
        if not path:
            return
        try:
            incoming = bs.load_list_file(path)
        except bs.SettingsError as exc:
            QMessageBox.warning(self, "Import", str(exc))
            return
        mode = "replace"
        if self.table.rowCount():
            box = QMessageBox(self)
            box.setWindowTitle("Import PV list")
            box.setText(f"The file has {len(incoming['entries'])} PVs; the editor already has "
                        f"{self.table.rowCount()}.")
            b_merge = box.addButton("Merge (add new PVs)", QMessageBox.ButtonRole.AcceptRole)
            b_repl = box.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is b_merge:
                mode = "merge"
            elif clicked is b_repl:
                mode = "replace"
            else:
                return
        before = self.table.rowCount()
        merged = bs.merge_configs(self.current_config(), incoming, mode)
        self.apply_config(merged)
        added = len(merged["entries"]) - (before if mode == "merge" else 0)
        self.lbl_count.setText(f"<b>PVs to save</b>: {self.table.rowCount()} &nbsp; "
                               f"<span style='color:#e8a33d'>imported {added} PV(s) - press Save to keep</span>")

    def result_energy_pv(self) -> str:
        return self.energy_pv.currentText().strip()

    def result_groups(self) -> list[str]:
        """Group list in order, including any group typed straight into a row."""
        return bs.normalize_groups(self._groups, self.entries())


# ── Save dialog ───────────────────────────────────────────────────────────────

class SaveDialog(QDialog):
    def __init__(self, doc, parent=None, show_info=True):
        super().__init__(parent)
        self.setWindowTitle("Save beamline settings")
        self.resize(520, 300)
        lay = QVBoxLayout(self)
        e = doc.get("energy_keV")
        n_un = doc["n_unread"]
        if show_info:
            info = f"{doc['n_pv'] - n_un} of {doc['n_pv']} PVs read."
            if n_un:
                bad = [p["pv"] for p in doc["pvs"] if not p["connected"]]
                info += f"  <span style='color:#e05050'>{n_un} could not be read</span> (saved as missing): " \
                        + ", ".join(bad[:6]) + (" …" if len(bad) > 6 else "")
            lbl = QLabel(info)
            lbl.setWordWrap(True)
            lay.addWidget(lbl)
        self.name = QLineEdit(doc.get("name") or (f"{e:.4f} keV" if isinstance(e, (int, float)) else ""))
        self.energy = QDoubleSpinBox()
        self.energy.setDecimals(5)
        self.energy.setRange(0.0, 200.0)
        self.energy.setSuffix(" keV")
        self.energy.setSpecialValueText("unknown")
        self.energy.setValue(float(e) if isinstance(e, (int, float)) else 0.0)
        self.energy.wheelEvent = lambda ev: ev.ignore()
        self.comment = QLineEdit(doc.get("comment", ""))
        self.comment.setPlaceholderText("e.g. Au L3 edge, I0 = 1 uA/V, Rh-coated mirror at 3 mrad")
        for text, w in (("Name:", self.name), ("Energy:", self.energy), ("Comment:", self.comment)):
            row = QHBoxLayout()
            lab = QLabel(text)
            lab.setFixedWidth(70)
            row.addWidget(lab)
            row.addWidget(w, 1)
            lay.addLayout(row)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _ok(self):
        if not self.name.text().strip():
            QMessageBox.warning(self, "Name", "Give the snapshot a name.")
            return
        self.accept()

    def values(self):
        e = self.energy.value()
        return self.name.text().strip(), (e if e > 0 else None), self.comment.text().strip()


# ── Restore dialog ────────────────────────────────────────────────────────────

class RestoreDialog(QDialog):
    """Shows exactly what will be written; writes only after the explicit confirmation."""

    def __init__(self, snap, rows, backend, order, busy_check, parent=None, preselect=None):
        super().__init__(parent)
        self.setWindowTitle(f"Restore '{snap.get('name', '')}'")
        self.resize(980, 600)
        self._preselect = set(preselect) if preselect is not None else None   # None = every changed PV
        self._snap, self._rows, self._backend, self._order = snap, rows, backend, order
        self._busy_check = busy_check
        self._job = None
        self.results = None
        self._stop = False
        lay = QVBoxLayout(self)
        e = snap.get("energy_keV")
        head = QLabel(f"<b>{snap.get('name', '')}</b> &nbsp; {f'{e:.4f} keV' if isinstance(e, (int, float)) else ''}"
                      f" &nbsp; saved {_when(snap.get('time'))} by {snap.get('user', '?')}")
        lay.addWidget(head)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        lay.addWidget(self.summary)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Write", "Group", "Label", "PV", "Now", "→ Saved"])
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for c in (0, 1, 4, 5):
            h.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        lay.addWidget(self.table, 1)
        sel = QHBoxLayout()
        sel.addWidget(QLabel("Select:"))
        for text, pred in (("All", lambda r: True), ("None", lambda r: False)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, p=pred: self._set_checks(p))
            sel.addWidget(b)
        sel.addSpacing(12)
        sel.addWidget(QLabel("only group:"))
        self.grp_pick = QComboBox()
        self.grp_pick.addItems([g for g in order if any(r["group"] == g and r["restore"] for r in rows)])
        sel.addWidget(self.grp_pick)
        bg = QPushButton("Go")
        bg.setToolTip("Tick only the PVs of this group")
        bg.clicked.connect(lambda: self._set_checks(lambda r: r["group"] == self.grp_pick.currentText()))
        sel.addWidget(bg)
        sel.addStretch()
        lay.addLayout(sel)
        self.chk_all = QCheckBox("Also show PVs that are already at the saved value or are not written back")
        self.chk_all.toggled.connect(self._fill)
        lay.addWidget(self.chk_all)

        self.bar = QProgressBar()
        self.bar.setVisible(False)
        lay.addWidget(self.bar)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)

        row = QHBoxLayout()
        self.btn_write = QPushButton("")
        self.btn_write.clicked.connect(self._confirm_and_write)
        self.btn_stop = QPushButton("Stop after current group")
        self.btn_stop.setVisible(False)
        self.btn_stop.clicked.connect(self._request_stop)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.reject)
        row.addWidget(self.btn_write)
        row.addWidget(self.btn_stop)
        row.addStretch()
        row.addWidget(self.btn_close)
        lay.addLayout(row)
        self._fill()

    def _fill(self, *_):
        show_all = self.chk_all.isChecked()
        self._shown = [r for r in self._rows if show_all or r["restore"]]
        self.table.setRowCount(0)
        for r in self._shown:
            i = self.table.rowCount()
            self.table.insertRow(i)
            if r["wanted"] and r["status"] == "differs":
                chk = QCheckBox()
                chk.setChecked(r["pv"] in self._preselect if self._preselect is not None else r["restore"])
                chk.toggled.connect(self._recount)
                holder = QWidget()
                hl = QHBoxLayout(holder)
                hl.setContentsMargins(10, 0, 0, 0)
                hl.addWidget(chk)
                self.table.setCellWidget(i, 0, holder)
            else:
                self.table.setItem(i, 0, _ro({"same": "—", "unreadable": "no conn.", "not saved": "not saved"}
                                              .get(r["status"], "not written"), _GREY))
            col = _AMBER if r["status"] == "differs" else (_RED if r["status"] == "unreadable" else None)
            self.table.setItem(i, 1, _ro(r["group"]))
            self.table.setItem(i, 2, _ro(r["label"]))
            self.table.setItem(i, 3, _ro(r["pv"]))
            self.table.setItem(i, 4, _ro(bs.format_value(r["current"], r["current_string"]), col))
            self.table.setItem(i, 5, _ro(bs.format_value(r["saved"], r["saved_string"]), col))
        self._recount()

    def _set_checks(self, pred):
        for i, r in enumerate(self._shown):
            holder = self.table.cellWidget(i, 0)
            if holder is not None:
                holder.findChild(QCheckBox).blockSignals(True)
                holder.findChild(QCheckBox).setChecked(bool(pred(r)))
                holder.findChild(QCheckBox).blockSignals(False)
        self._recount()

    def _selected(self):
        out = []
        for i, r in enumerate(self._shown):
            holder = self.table.cellWidget(i, 0)
            if holder is not None and holder.findChild(QCheckBox).isChecked():
                out.append({**r, "restore": True})
        return out

    def _recount(self, *_):
        sel = self._selected()
        n_diff = sum(1 for r in self._rows if r["status"] == "differs" and r["wanted"])
        n_unread = sum(1 for r in self._rows if r["status"] == "unreadable")
        txt = f"{n_diff} of {len(self._rows)} PVs differ from the saved values."
        if n_unread:
            txt += f"  <span style='color:#e05050'>{n_unread} cannot be read now and will not be written.</span>"
        self.summary.setText(txt)
        self.btn_write.setText(f"Write {len(sel)} PV{'s' if len(sel) != 1 else ''} to the beamline…")
        self.btn_write.setEnabled(bool(sel) and self._job is None and self.results is None)

    def _confirm_and_write(self):
        why = self._busy_check() if self._busy_check else ""
        if why:
            QMessageBox.warning(self, "Cannot restore now", why)
            return
        sel = self._selected()
        groups = []
        for g in self._order:
            n = sum(1 for r in sel if r["group"] == g)
            if n:
                groups.append(f"{g}: {n}")
        ans = QMessageBox.warning(
            self, "Write to the beamline",
            f"This writes {len(sel)} PVs to the beamline, in this order:\n\n  " + "\n  ".join(groups) +
            "\n\nMotors will move.  Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._stop = False
        self.btn_write.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.btn_stop.setVisible(True)
        self.chk_all.setEnabled(False)
        self.bar.setVisible(True)
        self.bar.setRange(0, len(sel))
        self.bar.setValue(0)
        self._job = _Job(lambda prog: bs.apply_restore(
            sel, self._backend, self._order, stop=lambda: self._stop,
            progress=lambda d, t, tx: prog(d, t, tx)), self)
        self._job.progress.connect(lambda d, t, tx: (self.bar.setValue(d), self.status.setText(f"Writing… {tx}")))
        self._job.done.connect(self._finished)
        self._job.failed.connect(lambda m: self._finished(None, m))
        self._job.start()

    def _request_stop(self):
        self._stop = True
        self.btn_stop.setEnabled(False)
        self.status.setText("Stopping after the current group…")

    def _finished(self, results, error=""):
        self._job = None
        self.btn_stop.setVisible(False)
        self.btn_close.setEnabled(True)
        self.results = results or []
        if error:
            self.status.setText(f"<span style='color:#e05050'>Restore failed: {error}</span>")
            return
        bad = [r for r in self.results if not r["ok"]]
        if bad:
            self.status.setText(
                f"<span style='color:#e05050'><b>{len(bad)} of {len(self.results)} PVs failed:</b></span> "
                + "; ".join(f"{r['pv']} ({r['message']})" for r in bad[:6]) + (" …" if len(bad) > 6 else ""))
        else:
            self.status.setText(f"<span style='color:#4caf50'><b>All {len(self.results)} PVs written and "
                                f"verified.</b></span>")
        failed = {r["pv"]: r for r in bad}
        for i, r in enumerate(self._shown):
            holder = self.table.cellWidget(i, 0)
            if holder is None or r["pv"] not in {x["pv"] for x in self.results}:
                continue
            self.table.removeCellWidget(i, 0)
            f = failed.get(r["pv"])
            self.table.setItem(i, 0, _ro("✗ " + f["message"][:24] if f else "✓ written",
                                         _RED if f else _GREEN))
        self.btn_write.setEnabled(False)


# ── The tab ───────────────────────────────────────────────────────────────────

class BeamlineSettingsTab(QWidget):
    """Snapshots of beamline PVs per energy: save, compare with live values, restore."""

    def __init__(self, settings: dict, pv_map_provider=None, classes_provider=None,
                 busy_check=None, backend=None, parent=None):
        super().__init__(parent)
        self._settings = settings or {}
        self._pv_map_provider = pv_map_provider or (lambda: {})
        self._classes_provider = classes_provider or (lambda: {})
        self._busy_check = busy_check
        self._backend = backend or bs.EpicsBackend()
        self._store = None
        self._cfg = {"entries": [], "energy_pv": "", "groups": list(bs.GROUPS)}
        self._snaps: list[dict] = []
        self._detail = None              # full snapshot shown on the right
        self._rows: list[dict] = []
        self._jobs: list[_Job] = []
        self._token = 0
        self._build()
        self._populate_profiles()

    # --- UI
    def _build(self):
        root = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Profile:"))
        self.profile_combo = QComboBox()
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        bar.addWidget(self.profile_combo)
        self.db_label = QLabel("")
        self.db_label.setStyleSheet("color:#888;")
        bar.addWidget(self.db_label)
        bar.addStretch()
        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.clicked.connect(self.refresh)
        bar.addWidget(self.btn_refresh)
        root.addLayout(bar)

        act = QHBoxLayout()
        self.btn_save = QPushButton("💾  Save current settings…")
        self.btn_save.setToolTip("Read every PV on the list and store it as a snapshot at the current energy")
        self.btn_save.clicked.connect(self._save)
        self.btn_restore = QPushButton("⟲  Restore selected…")
        self.btn_restore.setToolTip("Compare the selected snapshot with the beamline, then write it back "
                                    "after confirmation")
        self.btn_restore.clicked.connect(lambda *_: self._restore())
        self.btn_edit = QPushButton("✎  Edit PV list…")
        self.btn_edit.clicked.connect(self._edit_pvs)
        self.btn_copy = QPushButton("Copy list to profile…")
        self.btn_copy.setToolTip("Copy this profile's PV list (and groups) into another profile's database")
        self.btn_copy.clicked.connect(self._copy_to_profile)
        self.btn_delete = QPushButton("Delete")
        self.btn_delete.clicked.connect(self._delete)
        self.btn_rename = QPushButton("Edit name / comment…")
        self.btn_rename.clicked.connect(self._edit_meta)
        for b in (self.btn_save, self.btn_restore, self.btn_edit, self.btn_copy, self.btn_rename,
                  self.btn_delete):
            act.addWidget(b)
        act.addSpacing(20)
        act.addWidget(QLabel("Go to energy:"))
        self.go_energy = QDoubleSpinBox()
        self.go_energy.setDecimals(4)
        self.go_energy.setRange(0.0, 200.0)
        self.go_energy.setSuffix(" keV")
        self.go_energy.wheelEvent = lambda ev: ev.ignore()
        act.addWidget(self.go_energy)
        bf = QPushButton("Find nearest")
        bf.clicked.connect(self._find_nearest)
        act.addWidget(bf)
        act.addStretch()
        root.addLayout(act)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        split = QSplitter(Qt.Orientation.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        self.snap_table = QTableWidget(0, 6)
        self.snap_table.setHorizontalHeaderLabels(["Energy (keV)", "Name", "Comment", "Saved", "By", "PVs"])
        self.snap_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.snap_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.snap_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.snap_table.setSortingEnabled(True)            # click a header to sort
        self.snap_table.horizontalHeader().setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        h = self.snap_table.horizontalHeader()
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for c in (0, 1, 3, 4, 5):
            h.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.snap_table.itemSelectionChanged.connect(self._on_snapshot_selected)
        self.snap_table.itemDoubleClicked.connect(lambda *_: self._restore())
        lv.addWidget(self.snap_table)
        split.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.detail_title = QLabel("Select a snapshot")
        row.addWidget(self.detail_title, 1)
        self.chk_diff = QCheckBox("Only differences")
        self.chk_diff.toggled.connect(self._fill_detail)
        row.addWidget(self.chk_diff)
        self.btn_restore_sel = QPushButton("Restore selected PVs…")
        self.btn_restore_sel.setToolTip("Select rows below (Ctrl/Shift-click), then restore only those PVs.\n"
                                        "You still see the comparison and confirm before anything is written.")
        self.btn_restore_sel.clicked.connect(self._restore_selected_pvs)
        row.addWidget(self.btn_restore_sel)
        bc = QPushButton("Compare with live")
        bc.clicked.connect(self._compare_live)
        row.addWidget(bc)
        rv.addLayout(row)
        self.detail = QTableWidget(0, 6)
        self.detail.setHorizontalHeaderLabels(["Group", "Label", "PV", "Saved", "Now", "Status"])
        self.detail.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.detail.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.detail.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.detail.setSortingEnabled(True)                # click a header to sort
        self.detail.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)   # none yet
        self.detail.itemSelectionChanged.connect(self._enable)
        dh = self.detail.horizontalHeader()
        dh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        dh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for c in (0, 3, 4, 5):
            dh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        rv.addWidget(self.detail, 1)
        split.addWidget(right)
        split.setSizes([560, 760])
        root.addWidget(split, 1)
        self._enable()

    def _enable(self):
        ok = self._store is not None
        has_sel = self._selected_id() is not None
        self.btn_save.setEnabled(ok)
        self.btn_edit.setEnabled(ok)
        self.btn_copy.setEnabled(ok)
        self.btn_refresh.setEnabled(self.profile_combo.count() > 0)
        for b in (self.btn_restore, self.btn_delete, self.btn_rename):
            b.setEnabled(ok and has_sel)
        self.btn_restore_sel.setEnabled(ok and has_sel and bool(self._detail_selected_pvs()))

    def _say(self, text, color="#888888"):
        self.status.setText(f"<span style='color:{color}'>{text}</span>")

    # --- jobs
    def _run(self, fn, done, failed=None, busy_text=""):
        job = _Job(fn, self)
        self._jobs.append(job)
        if busy_text:
            self._say(busy_text)
        job.done.connect(done)
        job.failed.connect(failed or (lambda m: self._say(f"⚠ {m}", "#e05050")))
        job.finished.connect(lambda j=job: self._jobs.remove(j) if j in self._jobs else None)
        job.start()
        return job

    # --- profiles / store
    def update_settings(self, settings: dict):
        self._settings = settings or {}
        self._populate_profiles()

    def _populate_profiles(self):
        active = self._settings.get("active_profile", "")
        profiles = [p for p in self._settings.get("profiles", []) if (p.get("mongo_db") or "").strip()]
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        idx = 0
        for i, p in enumerate(profiles):
            self.profile_combo.addItem(p["name"], userData=p)
            if p["name"] == active:
                idx = i
        self.profile_combo.blockSignals(False)
        if not profiles:
            self._store = None
            self.db_label.setText("No profile has a MongoDB database (File > Connection Settings).")
            self._enable()
            return
        self.profile_combo.setCurrentIndex(idx)
        self._on_profile_changed(idx)

    def _profile(self) -> dict:
        return self.profile_combo.currentData() or {}

    def _on_profile_changed(self, _i=None):
        p = self._profile()
        host, port, db = p.get("mongo_host", "") or "localhost", p.get("mongo_port", 27017), p.get("mongo_db", "")
        self.db_label.setText(f"{db} @ {host}:{port}")
        self._store = None
        self._snaps, self._detail, self._rows = [], None, []
        self.snap_table.setRowCount(0)
        self.detail.setRowCount(0)
        self._enable()
        if db:
            self._run(lambda _p: bs.connect(host, port, db),
                      self._on_connected, busy_text="Connecting to MongoDB…")

    def _on_connected(self, store):
        self._store = store
        self.refresh()

    def refresh(self):
        if self._store is None:
            self._on_profile_changed()
            return
        store = self._store

        def _load(_p):
            return store.load_config(), store.list_snapshots()
        self._run(_load, self._on_loaded, busy_text="Loading snapshots…")

    def _on_loaded(self, res):
        self._cfg, self._snaps = res
        self._fill_snapshots()
        n = len(self._cfg["entries"])
        msg = f"{len(self._snaps)} snapshot(s), {n} PV(s) on the list"
        if not n:
            msg += " - use ‘Edit PV list…’ to choose the PVs to save"
        self._say(msg)
        self._enable()

    def _fill_snapshots(self, select_id=None):
        self.snap_table.blockSignals(True)
        self.snap_table.setSortingEnabled(False)           # rows must not move while filling
        self.snap_table.setRowCount(0)
        for s in self._snaps:
            r = self.snap_table.rowCount()
            self.snap_table.insertRow(r)
            e = s.get("energy_keV")
            has_e = isinstance(e, (int, float))
            first = _ro(f"{e:.4f}" if has_e else "—", align=Qt.AlignmentFlag.AlignRight
                        | Qt.AlignmentFlag.AlignVCenter, key=float(e) if has_e else float("inf"))
            first.setData(Qt.ItemDataRole.UserRole, s["id"])
            self.snap_table.setItem(r, 0, first)
            n_un = s.get("n_unread", 0)
            self.snap_table.setItem(r, 1, _ro(s.get("name", "")))
            self.snap_table.setItem(r, 2, _ro(s.get("comment", "")))
            self.snap_table.setItem(r, 3, _ro(_when(s.get("time")), key=float(s.get("time") or 0)))
            self.snap_table.setItem(r, 4, _ro(s.get("user", "")))
            self.snap_table.setItem(r, 5, _ro(f"{s.get('n_pv', 0)}" + (f" ({n_un} unread)" if n_un else ""),
                                              _AMBER if n_un else None, key=int(s.get("n_pv", 0) or 0)))
        self.snap_table.setSortingEnabled(True)            # re-applies the header's sort order
        if select_id:
            for r in range(self.snap_table.rowCount()):
                if self.snap_table.item(r, 0).data(Qt.ItemDataRole.UserRole) == select_id:
                    self.snap_table.selectRow(r)
                    break
        self.snap_table.blockSignals(False)
        self._on_snapshot_selected()

    def _detail_selected_pvs(self) -> set:
        sel = self.detail.selectionModel()
        if sel is None:
            return set()
        return {self.detail.item(i.row(), 2).text() for i in sel.selectedRows() if self.detail.item(i.row(), 2)}

    def _selected_id(self):
        rows = self.snap_table.selectionModel().selectedRows() if self.snap_table.selectionModel() else []
        if not rows:
            return None
        it = self.snap_table.item(rows[0].row(), 0)
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    # --- selection / detail / live compare
    def _on_snapshot_selected(self):
        self._enable()
        sid = self._selected_id()
        self._detail, self._rows = None, []
        self.detail.setRowCount(0)
        if sid is None or self._store is None:
            self.detail_title.setText("Select a snapshot")
            return
        store, self._token = self._store, self._token + 1
        token = self._token

        def _load(_p):
            snap = store.get_snapshot(sid)
            names = [p["pv"] for p in snap["pvs"]]
            return snap, self._backend.read(names, 3.0)

        def _done(res):
            if token != self._token:
                return
            snap, cur = res
            self._detail = snap
            self._rows = bs.plan_restore(snap["pvs"], cur)
            self._fill_detail()
        self.detail_title.setText("Loading…")
        self._run(_load, _done)

    def _compare_live(self):
        self._on_snapshot_selected()

    def _fill_detail(self, *_):
        snap = self._detail
        if not snap:
            return
        e = snap.get("energy_keV")
        n_diff = sum(1 for r in self._rows if r["status"] == "differs")
        self.detail_title.setText(
            f"<b>{snap.get('name', '')}</b>  {f'{e:.4f} keV' if isinstance(e, (int, float)) else ''}   "
            f"- {n_diff} differ from now" + (f"<br><i>{snap['comment']}</i>" if snap.get("comment") else ""))
        order = bs.group_order(snap["pvs"], self._cfg.get("groups"))
        rows = sorted(self._rows, key=lambda r: order.index(r["group"]) if r["group"] in order else 99)
        if self.chk_diff.isChecked():
            rows = [r for r in rows if r["status"] != "same"]
        self.detail.setSortingEnabled(False)
        self.detail.setRowCount(0)
        _rank = {"differs": 0, "unreadable": 1, "not saved": 2, "same": 3}
        for r in rows:
            i = self.detail.rowCount()
            self.detail.insertRow(i)
            text, col = {
                "same": ("✓ same", _GREEN), "differs": ("≠ differs", _AMBER),
                "unreadable": ("? no connection", _RED), "not saved": ("— not saved", _GREY)}[r["status"]]
            if r["status"] == "differs" and not r["wanted"]:
                text, col = "≠ differs (not restored)", _GREY
            self.detail.setItem(i, 0, _ro(r["group"], key=order.index(r["group"]) if r["group"] in order else 99))
            self.detail.setItem(i, 1, _ro(r["label"]))
            self.detail.setItem(i, 2, _ro(r["pv"]))
            self.detail.setItem(i, 3, _ro(bs.format_value(r["saved"], r["saved_string"]),
                                          key=r["saved"] if isinstance(r["saved"], (int, float)) else None))
            self.detail.setItem(i, 4, _ro(bs.format_value(r["current"], r["current_string"]),
                                          col if r["status"] == "differs" else None,
                                          key=r["current"] if isinstance(r["current"], (int, float)) else None))
            self.detail.setItem(i, 5, _ro(text, col, key=_rank.get(r["status"], 9)))
        self.detail.setSortingEnabled(True)

    def _find_nearest(self):
        e = self.go_energy.value()
        snap, d = bs.nearest_snapshot(self._snaps, e)
        if snap is None:
            self._say("No snapshot has an energy yet.", "#e8a33d")
            return
        for r in range(self.snap_table.rowCount()):
            if self.snap_table.item(r, 0).data(Qt.ItemDataRole.UserRole) == snap["id"]:
                self.snap_table.selectRow(r)
                break
        self._say(f"Nearest to {e:.4f} keV: <b>{snap['name']}</b> at {snap['energy_keV']:.4f} keV "
                  f"({d:+.0f} eV).  Snapshots are never interpolated.",
                  "#e8a33d" if abs(d) > 50 else "#4caf50")

    # --- actions
    def _edit_pvs(self):
        if self._store is None:
            return
        pv_map = self._pv_map_provider() or {}
        cands = bs.candidates_from_pv_map(pv_map, self._classes_provider() or {})
        dlg = PVListEditor(self._cfg["entries"], self._cfg["energy_pv"], cands, self._backend,
                           self._cfg.get("groups"), self, profile=self._profile().get("name", ""))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        entries, epv, groups = dlg.entries(), dlg.result_energy_pv(), dlg.result_groups()
        store = self._store

        def _save(_p):
            store.save_config(entries, epv, groups=groups)
            bs.log_event(store, "edit_pv_list", profile=self._profile().get("name", ""), n_pv=len(entries),
                         energy_pv=epv, groups=groups)
            return store.load_config()

        def _done(cfg):
            self._cfg = cfg
            self._say(f"PV list saved: {len(cfg['entries'])} PV(s).", "#4caf50")
        self._run(_save, _done, busy_text="Saving PV list…")

    def _copy_to_profile(self):
        if self._store is None:
            return
        if not self._cfg["entries"]:
            self._say("This profile's PV list is empty - nothing to copy.", "#e8a33d")
            return
        cur = self._profile().get("name", "")
        others = [p for p in self._settings.get("profiles", [])
                  if (p.get("mongo_db") or "").strip() and p.get("name") != cur]
        if not others:
            QMessageBox.information(self, "Copy PV list",
                                    "No other profile has a MongoDB database (File > Connection Settings).")
            return
        name, ok = QInputDialog.getItem(self, "Copy PV list", f"Copy the PV list of ‘{cur}’ to profile:",
                                        [p["name"] for p in others], 0, False)
        if not ok:
            return
        target = next(p for p in others if p["name"] == name)
        box = QMessageBox(self)
        box.setWindowTitle("Copy PV list")
        box.setText(f"Copy {len(self._cfg['entries'])} PVs to profile ‘{name}’?\n\n"
                    "PV names belong to a beamline: check them in the other profile afterwards.")
        b_merge = box.addButton("Merge (add new PVs)", QMessageBox.ButtonRole.AcceptRole)
        b_repl = box.addButton("Replace its list", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_merge:
            mode = "merge"
        elif clicked is b_repl:
            mode = "replace"
        else:
            return
        cfg = dict(self._cfg)
        host, port, db = target.get("mongo_host", "") or "localhost", target.get("mongo_port", 27017), target["mongo_db"]

        def _copy(_p):
            store = bs.connect(host, port, db)
            return bs.copy_list_to_store(store, cfg, mode, profile=cur)

        self._run(_copy, lambda saved: self._say(
            f"Copied to ‘{name}’ ({mode}): its list now has {len(saved['entries'])} PV(s).", "#4caf50"),
            busy_text=f"Copying to ‘{name}’…")

    def _save(self):
        if self._store is None:
            return
        entries, epv = self._cfg["entries"], self._cfg["energy_pv"]
        if not entries:
            self._say("The PV list is empty - use ‘Edit PV list…’ first.", "#e8a33d")
            return
        profile = self._profile().get("name", "")
        self.btn_save.setEnabled(False)

        def _capture(_p):
            return bs.capture_snapshot(entries, self._backend, "", energy_pv=epv, profile=profile)

        def _done(doc):
            self._enable()
            dlg = SaveDialog(doc, self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self._say("Not saved.")
                return
            doc["name"], doc["energy_keV"], doc["comment"] = dlg.values()
            store = self._store

            def _store(_p):
                sid = store.add_snapshot(doc)
                bs.log_event(store, "save", profile=profile, snapshot=sid, name=doc["name"],
                             energy_keV=doc["energy_keV"], n_pv=doc["n_pv"], n_unread=doc["n_unread"])
                return sid, store.list_snapshots()

            def _stored(res):
                sid, self._snaps = res
                self._fill_snapshots(select_id=sid)
                self._say(f"Saved ‘{doc['name']}’ ({doc['n_pv']} PVs).", "#4caf50")
            self._run(_store, _stored, busy_text="Saving…")

        self._run(_capture, _done, failed=lambda m: (self._enable(), self._say(f"⚠ {m}", "#e05050")),
                  busy_text=f"Reading {len(entries)} PVs…")

    def _restore_selected_pvs(self):
        pvs = self._detail_selected_pvs()
        if pvs:
            self._restore(only=pvs)

    def _restore(self, only=None):
        """Restore the selected snapshot; ``only`` = set of PV names to pre-select (others stay listed
        but unticked)."""
        if not isinstance(only, (set, frozenset, list, tuple)):
            only = None                       # e.g. the bool 'checked' sent by a clicked signal
        sid = self._selected_id()
        if not sid or self._detail is None:
            return
        why = self._busy_check() if self._busy_check else ""
        if why:
            QMessageBox.warning(self, "Cannot restore now", why)
            return
        # fresh comparison, so the dialog shows the values as they are now
        snap, store = self._detail, self._store

        def _read(_p):
            return self._backend.read([p["pv"] for p in snap["pvs"]], 3.0)

        def _done(cur):
            rows = bs.plan_restore(snap["pvs"], cur)
            if only is not None:
                chosen = [r for r in rows if r["pv"] in only]
                todo = [r for r in chosen if r["restore"]]
                skipped = len(chosen) - len(todo)
                if not todo:
                    self._say(f"Nothing to restore: the {len(chosen)} selected PV(s) are already at the saved "
                              "value, cannot be read, or have Restore switched off.", "#e8a33d")
                    return
                if skipped:
                    self._say(f"{skipped} of the {len(chosen)} selected PV(s) are not listed: already at the "
                              "saved value or not restored.", "#e8a33d")
            dlg = RestoreDialog(snap, rows, self._backend,
                                bs.group_order(snap["pvs"], self._cfg.get("groups")), self._busy_check, self,
                                preselect=only)
            dlg.exec()
            if dlg.results is not None:
                bad = [r for r in dlg.results if not r["ok"]]
                bs.log_event(store, "restore", profile=self._profile().get("name", ""), snapshot=sid,
                             name=snap.get("name", ""), energy_keV=snap.get("energy_keV"),
                             n_written=len(dlg.results) - len(bad), n_failed=len(bad),
                             failed=[{"pv": r["pv"], "message": r["message"]} for r in bad],
                             written=[{"pv": r["pv"], "value": r["written"]} for r in dlg.results if r["ok"]])
                self._say(f"Restore of ‘{snap.get('name', '')}’: {len(dlg.results) - len(bad)} written, "
                          f"{len(bad)} failed.", "#e05050" if bad else "#4caf50")
            self._on_snapshot_selected()
        self._run(_read, _done, busy_text="Reading the current values…")

    def _delete(self):
        sid = self._selected_id()
        if not sid:
            return
        name = next((s.get("name", "") for s in self._snaps if s["id"] == sid), "")
        if QMessageBox.question(self, "Delete snapshot", f"Delete the snapshot ‘{name}’?",
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        store = self._store

        def _del(_p):
            store.delete_snapshot(sid)
            bs.log_event(store, "delete", profile=self._profile().get("name", ""), snapshot=sid, name=name)
            return store.list_snapshots()

        def _done(snaps):
            self._snaps = snaps
            self._fill_snapshots()
            self._say(f"Deleted ‘{name}’.")
        self._run(_del, _done)

    def _edit_meta(self):
        sid = self._selected_id()
        s = next((x for x in self._snaps if x["id"] == sid), None)
        if not s:
            return
        doc = {"name": s.get("name", ""), "energy_keV": s.get("energy_keV"), "comment": s.get("comment", ""),
               "n_pv": s.get("n_pv", 0), "n_unread": 0, "pvs": []}
        dlg = SaveDialog(doc, self, show_info=False)
        dlg.setWindowTitle("Edit snapshot")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, energy, comment = dlg.values()
        store = self._store

        def _upd(_p):
            store.update_snapshot(sid, {"name": name, "energy_keV": energy, "comment": comment})
            bs.log_event(store, "edit_snapshot", snapshot=sid, name=name, energy_keV=energy)
            return store.list_snapshots()

        def _done(snaps):
            self._snaps = snaps
            self._fill_snapshots(select_id=sid)
        self._run(_upd, _done)
