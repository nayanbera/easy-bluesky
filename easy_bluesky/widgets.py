"""widgets.py — Reusable Qt widgets: ParamForm and PlanDialog."""

import csv
import json
from qtpy.QtWidgets import (
    QWidget, QDialog, QDialogButtonBox, QFormLayout, QScrollArea,
    QListWidget, QListWidgetItem, QComboBox, QLineEdit, QDoubleSpinBox, QSizePolicy,
    QSpinBox, QCheckBox, QLabel, QVBoxLayout, QHBoxLayout, QGroupBox,
    QAbstractItemView, QMessageBox, QPushButton, QFileDialog,
    QTreeView, QTreeWidget, QTreeWidgetItem,
)
from qtpy.QtCore import Qt
from qtpy.QtGui import QBrush, QColor


class NoScrollSpinBox(QSpinBox):
    def wheelEvent(self, event):
        event.ignore()


class NoScrollDoubleSpinBox(QDoubleSpinBox):
    def wheelEvent(self, event):
        event.ignore()


def _list_filter(lst) -> "QWidget":
    """Row with a search box (hides non-matching rows of *lst*, selection kept) and a Clear button."""
    row = QWidget()
    row.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    rl = QHBoxLayout(row)
    rl.setContentsMargins(0, 0, 0, 0)
    rl.setSpacing(4)
    box = QLineEdit()
    box.setPlaceholderText("Filter…")
    box.setClearButtonEnabled(True)

    def _apply(text):
        t = text.strip().lower()
        for i in range(lst.count()):
            it = lst.item(i)
            it.setHidden(bool(t) and t not in it.text().lower())
    box.textChanged.connect(_apply)
    rl.addWidget(box, 1)
    clr = QPushButton("✕ Clear")
    clr.setToolTip("Deselect everything")
    clr.clicked.connect(lst.clearSelection)
    rl.addWidget(clr)
    return row


class MultiSelectWidget(QWidget):
    """
    Multi-select QListWidget with a live summary label below showing
    which items are currently selected.  Drop-in replacement for
    the raw QListWidget used for detectors and similar device lists.
    """

    def __init__(self, items: list, max_height: int = 120, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        self._list = QListWidget()
        self._list.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection)
        self._list.setMaximumHeight(max_height)
        for item in items:
            self._list.addItem(QListWidgetItem(item))
        self._list.itemSelectionChanged.connect(self._update_summary)
        lay.addWidget(_list_filter(self._list))
        lay.addWidget(self._list)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(4)
        self._summary = QLabel("None selected")
        self._summary.setStyleSheet(
            "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")
        self._summary.setWordWrap(True)
        self._summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._summary.setMaximumHeight(52)
        foot.addWidget(self._summary, 1)
        lay.addLayout(foot)

    def _update_summary(self):
        selected = [self._list.item(i).text()
                    for i in range(self._list.count())
                    if self._list.item(i).isSelected()]
        if selected:
            self._summary.setText("✓  " + ",   ".join(selected))
            self._summary.setStyleSheet(
                "color: #2ca02c; font-size: 11px; font-weight: bold; padding: 1px 2px;")
        else:
            self._summary.setText("None selected")
            self._summary.setStyleSheet(
                "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")

    # ── proxy methods so callers that used QListWidget directly still work ──────

    def count(self) -> int:
        return self._list.count()

    def item(self, i: int):
        return self._list.item(i)

    def selectedItems(self) -> list:
        return self._list.selectedItems()

    def itemSelectionChanged(self):
        return self._list.itemSelectionChanged


class PositionListWidget(QWidget):
    """
    Widget for entering a List[float] parameter (e.g. list_scan positions).
    Accepts comma-separated values directly, or generates a linspace.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self._edit = QLineEdit()
        self._edit.setPlaceholderText("e.g.  1.0, 2.5, 3.0, 5.5  (comma-separated)")
        edit_row = QHBoxLayout()
        edit_row.setSpacing(4)
        edit_row.addWidget(self._edit, 1)
        btn_csv = QPushButton("CSV…")
        btn_csv.setFixedWidth(52)
        btn_csv.setToolTip("Load the values from a CSV file (one column of numbers; "
                           "a header row is skipped, you choose the column if there are several)")
        btn_csv.clicked.connect(self._load_csv)
        edit_row.addWidget(btn_csv)
        lay.addLayout(edit_row)

        gen_row = QHBoxLayout()
        gen_row.setSpacing(4)
        gen_row.addWidget(QLabel("linspace:"))
        self._ls_start = NoScrollDoubleSpinBox()
        self._ls_start.setRange(-1e9, 1e9)
        self._ls_start.setDecimals(4)
        self._ls_stop = NoScrollDoubleSpinBox()
        self._ls_stop.setRange(-1e9, 1e9)
        self._ls_stop.setDecimals(4)
        self._ls_stop.setValue(1.0)
        self._ls_num = NoScrollSpinBox()
        self._ls_num.setRange(2, 100000)
        self._ls_num.setValue(11)
        btn_gen = QPushButton("Fill")
        btn_gen.setFixedWidth(44)
        btn_gen.setToolTip("Generate evenly spaced positions")
        btn_gen.clicked.connect(self._generate)
        for _sp in (self._ls_start, self._ls_stop, self._ls_num):
            _sp.setMinimumWidth(56)   # explicit minimum: the default hint is very wide
        gen_row.addWidget(self._ls_start, 2)
        gen_row.addWidget(QLabel("→"))
        gen_row.addWidget(self._ls_stop, 2)
        gen_row.addWidget(QLabel("×"))
        gen_row.addWidget(self._ls_num, 1)
        gen_row.addWidget(btn_gen)
        lay.addLayout(gen_row)

    def _load_csv(self):
        from qtpy.QtWidgets import QFileDialog, QInputDialog, QMessageBox
        path, _ = QFileDialog.getOpenFileName(
            self, "Load values from CSV", "", "CSV files (*.csv *.txt);;All files (*)")
        if not path:
            return
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                rows = [r for r in csv.reader(f) if any(c.strip() for c in r)]
        except Exception as exc:
            QMessageBox.warning(self, "CSV", f"Could not read file:\n{exc}")
            return

        def _num(x):
            try:
                return float(x)
            except ValueError:
                return None

        header = None
        if rows and any(_num(c.strip()) is None for c in rows[0] if c.strip()):
            header, rows = rows[0], rows[1:]
        ncols = max((len(r) for r in rows), default=0)
        col = 0
        if ncols > 1:
            names = [(header[i].strip() if header and i < len(header) and header[i].strip()
                      else f"column {i + 1}") for i in range(ncols)]
            choice, ok = QInputDialog.getItem(self, "CSV column", "Use values from:", names, 0, False)
            if not ok:
                return
            col = names.index(choice)
        vals = [_num(r[col].strip()) for r in rows if col < len(r)]
        vals = [v for v in vals if v is not None]
        if not vals:
            QMessageBox.warning(self, "CSV", "No numeric values found in that column.")
            return
        self._edit.setText(", ".join(f"{v:.8g}" for v in vals))

    def _generate(self):
        start = self._ls_start.value()
        stop  = self._ls_stop.value()
        n     = self._ls_num.value()
        if n < 2:
            return
        step = (stop - start) / (n - 1)
        pts  = [start + i * step for i in range(n)]
        self._edit.setText(", ".join(f"{p:.6g}" for p in pts))

    def get_value(self):
        text = self._edit.text().strip()
        if not text:
            return None
        try:
            return [float(x.strip()) for x in text.split(",") if x.strip()]
        except ValueError:
            return None

    def populate(self, val):
        if isinstance(val, (list, tuple)):
            self._edit.setText(", ".join(str(v) for v in val))
        elif val is not None:
            self._edit.setText(str(val))

class ScanArgsWidget(QWidget):
    """
    Motor selector for scan plans.
    Top: multi-select list of available motors.
    Bottom: start/stop fields appear for each selected motor.
    Outputs flat list [motor1, start1, stop1, motor2, start2, stop2, ...].
    """

    def __init__(self, devices, parent=None):
        super().__init__(parent)
        self.devices = list(devices) if devices else []
        self._spinboxes = {}   # motor_name -> (start_spin, stop_spin)
        self._row_widgets = {} # motor_name -> row QWidget
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        lay.addWidget(QLabel("Select motors:"))

        self._motor_list = QListWidget()
        self._motor_list.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection)
        self._motor_list.setMaximumHeight(100)
        for d in self.devices:
            self._motor_list.addItem(QListWidgetItem(d))
        self._motor_list.itemSelectionChanged.connect(self._on_selection_changed)
        lay.addWidget(_list_filter(self._motor_list))
        lay.addWidget(self._motor_list)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(4)
        self._motor_summary = QLabel("None selected")
        self._motor_summary.setStyleSheet(
            "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")
        self._motor_summary.setWordWrap(True)
        self._motor_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._motor_summary.setMaximumHeight(52)
        foot.addWidget(self._motor_summary, 1)
        lay.addLayout(foot)

        # Container for start/stop rows
        self._rows_container = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 2, 0, 0)
        self._rows_layout.setSpacing(2)
        lay.addWidget(self._rows_container)

        # Pre-build one hidden row per device so spinboxes are stable objects
        for d in self.devices:
            start_spin = NoScrollDoubleSpinBox()
            start_spin.setRange(-1e9, 1e9)
            start_spin.setDecimals(4)
            start_spin.setSingleStep(0.1)

            stop_spin = NoScrollDoubleSpinBox()
            stop_spin.setRange(-1e9, 1e9)
            stop_spin.setDecimals(4)
            stop_spin.setSingleStep(0.1)
            stop_spin.setValue(1.0)

            self._spinboxes[d] = (start_spin, stop_spin)

            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(0, 0, 0, 0)
            row_lay.setSpacing(4)
            lbl = QLabel(f"{d}:")
            lbl.setMinimumWidth(80)
            row_lay.addWidget(lbl)
            row_lay.addWidget(QLabel("start"))
            row_lay.addWidget(start_spin, 2)
            row_lay.addWidget(QLabel("stop"))
            row_lay.addWidget(stop_spin, 2)

            self._row_widgets[d] = row
            self._rows_layout.addWidget(row)
            row.hide()

    def _on_selection_changed(self):
        selected = {self._motor_list.item(i).text()
                    for i in range(self._motor_list.count())
                    if self._motor_list.item(i).isSelected()}
        for motor, row in self._row_widgets.items():
            row.setVisible(motor in selected)
        if selected:
            self._motor_summary.setText("✓  " + ",   ".join(sorted(selected)))
            self._motor_summary.setStyleSheet(
                "color: #2ca02c; font-size: 11px; font-weight: bold; padding: 1px 2px;")
        else:
            self._motor_summary.setText("None selected")
            self._motor_summary.setStyleSheet(
                "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")

    def populate(self, flat_args):
        """Pre-fill from [motor1, start1, stop1, motor2, ...]."""
        triplets = [flat_args[i:i + 3] for i in range(0, len(flat_args) - 2, 3)]
        for triplet in triplets:
            motor, start, stop = str(triplet[0]), triplet[1], triplet[2]
            for i in range(self._motor_list.count()):
                if self._motor_list.item(i).text() == motor:
                    self._motor_list.item(i).setSelected(True)
            if motor in self._spinboxes:
                s, e = self._spinboxes[motor]
                try:
                    s.setValue(float(start))
                    e.setValue(float(stop))
                except (TypeError, ValueError):
                    pass

    def get_value(self):
        """Return [motor1, start1, stop1, ...] in device-list order, or None."""
        result = []
        for d in self.devices:
            if self._row_widgets.get(d, None) and self._row_widgets[d].isVisible():
                s, e = self._spinboxes[d]
                result.extend([d, s.value(), e.value()])
        return result if result else None


class MvArgsWidget(QWidget):
    """
    Motor selector for mv/mvr plans.
    One position spinbox per selected motor.
    Outputs flat list [motor1, pos1, motor2, pos2, ...].
    """

    def __init__(self, devices, label="position", parent=None):
        super().__init__(parent)
        self.devices = list(devices) if devices else []
        self._label = label
        self._spinboxes = {}    # motor_name -> spinbox
        self._row_widgets = {}  # motor_name -> row QWidget
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        lay.addWidget(QLabel("Select motors:"))

        self._motor_list = QListWidget()
        self._motor_list.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection)
        self._motor_list.setMaximumHeight(100)
        for d in self.devices:
            self._motor_list.addItem(QListWidgetItem(d))
        self._motor_list.itemSelectionChanged.connect(self._on_selection_changed)
        lay.addWidget(_list_filter(self._motor_list))
        lay.addWidget(self._motor_list)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(4)
        self._motor_summary = QLabel("None selected")
        self._motor_summary.setStyleSheet(
            "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")
        self._motor_summary.setWordWrap(True)
        self._motor_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._motor_summary.setMaximumHeight(52)
        foot.addWidget(self._motor_summary, 1)
        lay.addLayout(foot)

        self._rows_container = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 2, 0, 0)
        self._rows_layout.setSpacing(2)
        lay.addWidget(self._rows_container)

        for d in self.devices:
            spin = NoScrollDoubleSpinBox()
            spin.setRange(-1e9, 1e9)
            spin.setDecimals(4)
            spin.setSingleStep(0.1)

            self._spinboxes[d] = spin

            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(0, 0, 0, 0)
            row_lay.setSpacing(4)
            lbl = QLabel(f"{d}:")
            lbl.setMinimumWidth(80)
            row_lay.addWidget(lbl)
            row_lay.addWidget(QLabel(self._label))
            row_lay.addWidget(spin, 2)

            self._row_widgets[d] = row
            self._rows_layout.addWidget(row)
            row.hide()

    def _on_selection_changed(self):
        selected = {self._motor_list.item(i).text()
                    for i in range(self._motor_list.count())
                    if self._motor_list.item(i).isSelected()}
        for motor, row in self._row_widgets.items():
            row.setVisible(motor in selected)
        if selected:
            self._motor_summary.setText("✓  " + ",   ".join(sorted(selected)))
            self._motor_summary.setStyleSheet(
                "color: #2ca02c; font-size: 11px; font-weight: bold; padding: 1px 2px;")
        else:
            self._motor_summary.setText("None selected")
            self._motor_summary.setStyleSheet(
                "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")

    def populate(self, flat_args):
        """Pre-fill from [motor1, pos1, motor2, pos2, ...]."""
        pairs = [flat_args[i:i + 2] for i in range(0, len(flat_args) - 1, 2)]
        for pair in pairs:
            motor, pos = str(pair[0]), pair[1]
            for i in range(self._motor_list.count()):
                if self._motor_list.item(i).text() == motor:
                    self._motor_list.item(i).setSelected(True)
            if motor in self._spinboxes:
                try:
                    self._spinboxes[motor].setValue(float(pos))
                except (TypeError, ValueError):
                    pass

    def get_value(self):
        """Return [motor1, pos1, ...] in device-list order, or None."""
        result = []
        for d in self.devices:
            if self._row_widgets.get(d, None) and self._row_widgets[d].isVisible():
                result.extend([d, self._spinboxes[d].value()])
        return result if result else None


class GridScanArgsWidget(QWidget):
    """
    Motor selector for grid_scan-style plans.
    Each axis has its own start / stop / num, producing:
      [motor1, start1, stop1, num1, motor2, start2, stop2, num2, ...]
    """

    def __init__(self, devices, parent=None):
        super().__init__(parent)
        self.devices      = list(devices) if devices else []
        self._spinboxes   = {}   # motor -> (start, stop, num)
        self._row_widgets = {}   # motor -> row QWidget
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        lay.addWidget(QLabel("Select motors (each axis has its own num):"))

        self._motor_list = QListWidget()
        self._motor_list.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection)
        self._motor_list.setMaximumHeight(100)
        for d in self.devices:
            self._motor_list.addItem(QListWidgetItem(d))
        self._motor_list.itemSelectionChanged.connect(self._on_selection_changed)
        lay.addWidget(_list_filter(self._motor_list))
        lay.addWidget(self._motor_list)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(4)
        self._motor_summary = QLabel("None selected")
        self._motor_summary.setStyleSheet(
            "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")
        self._motor_summary.setWordWrap(True)
        self._motor_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._motor_summary.setMaximumHeight(52)
        foot.addWidget(self._motor_summary, 1)
        lay.addLayout(foot)

        self._rows_container = QWidget()
        self._rows_layout    = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 2, 0, 0)
        self._rows_layout.setSpacing(2)
        lay.addWidget(self._rows_container)

        for d in self.devices:
            start_spin = NoScrollDoubleSpinBox()
            start_spin.setRange(-1e9, 1e9)
            start_spin.setDecimals(4)
            start_spin.setSingleStep(0.1)

            stop_spin = NoScrollDoubleSpinBox()
            stop_spin.setRange(-1e9, 1e9)
            stop_spin.setDecimals(4)
            stop_spin.setSingleStep(0.1)
            stop_spin.setValue(1.0)

            num_spin = NoScrollSpinBox()
            num_spin.setRange(2, 999999)
            num_spin.setValue(11)

            self._spinboxes[d] = (start_spin, stop_spin, num_spin)

            row = QWidget()
            rl  = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(4)
            lbl = QLabel(f"{d}:")
            lbl.setMinimumWidth(80)
            rl.addWidget(lbl)
            rl.addWidget(QLabel("start"))
            rl.addWidget(start_spin, 2)
            rl.addWidget(QLabel("stop"))
            rl.addWidget(stop_spin, 2)
            rl.addWidget(QLabel("num"))
            rl.addWidget(num_spin, 1)

            self._row_widgets[d] = row
            self._rows_layout.addWidget(row)
            row.hide()

    def _on_selection_changed(self):
        selected = {self._motor_list.item(i).text()
                    for i in range(self._motor_list.count())
                    if self._motor_list.item(i).isSelected()}
        for motor, row in self._row_widgets.items():
            row.setVisible(motor in selected)
        if selected:
            self._motor_summary.setText("✓  " + ",   ".join(sorted(selected)))
            self._motor_summary.setStyleSheet(
                "color: #2ca02c; font-size: 11px; font-weight: bold; padding: 1px 2px;")
        else:
            self._motor_summary.setText("None selected")
            self._motor_summary.setStyleSheet(
                "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")

    def populate(self, flat_args):
        """Pre-fill from [motor1, start1, stop1, num1, motor2, ...]."""
        quartets = [flat_args[i:i + 4] for i in range(0, len(flat_args) - 3, 4)]
        for q in quartets:
            motor, start, stop, num = str(q[0]), q[1], q[2], q[3]
            for i in range(self._motor_list.count()):
                if self._motor_list.item(i).text() == motor:
                    self._motor_list.item(i).setSelected(True)
            if motor in self._spinboxes:
                s, e, n = self._spinboxes[motor]
                try:
                    s.setValue(float(start))
                    e.setValue(float(stop))
                    n.setValue(int(num))
                except (TypeError, ValueError):
                    pass

    def get_value(self):
        """Return [motor1, start1, stop1, num1, ...] in selection order."""
        result = []
        for d in self.devices:
            if self._row_widgets.get(d) and self._row_widgets[d].isVisible():
                s, e, n = self._spinboxes[d]
                result.extend([d, s.value(), e.value(), n.value()])
        return result if result else None


class ListScanArgsWidget(QWidget):
    """
    Widget for list_scan-style plans: alternating (motor, [positions]) pairs.

    Each selected motor gets a line-edit for comma-separated positions.
    A CSV import button lets users load multi-column position tables where
    each column header matches a motor name.

    pair_mode=False (default): Output: [motor1, [p1, p2, ...], motor2, ...]
    pair_mode=True  (bluesky annotated list_scan): Output: [[motor1, [p1, ...]],
        [motor2, [p1, ...]]] — each pair is a 2-element list, as the queueserver's
        pydantic model (Sequence[Tuple[Device, Sequence]]) requires.
    """

    def __init__(self, devices, pair_mode=False, parent=None):
        super().__init__(parent)
        self.devices      = list(devices) if devices else []
        self._pair_mode   = pair_mode
        self._edits       = {}        # motor_name → QLineEdit
        self._row_widgets = {}        # motor_name → row QWidget
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        lay.addWidget(QLabel("Select motors:"))

        self._motor_list = QListWidget()
        self._motor_list.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection)
        self._motor_list.setMaximumHeight(90)
        for d in self.devices:
            self._motor_list.addItem(QListWidgetItem(d))
        self._motor_list.itemSelectionChanged.connect(self._on_selection_changed)
        lay.addWidget(_list_filter(self._motor_list))
        lay.addWidget(self._motor_list)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(4)
        self._motor_summary = QLabel("None selected")
        self._motor_summary.setStyleSheet(
            "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")
        self._motor_summary.setWordWrap(True)
        self._motor_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._motor_summary.setMaximumHeight(52)
        foot.addWidget(self._motor_summary, 1)
        lay.addLayout(foot)

        btn_csv = QPushButton("Load from CSV…")
        btn_csv.setToolTip(
            "CSV with a header row of motor names.\n"
            "Each column = positions for that motor.")
        btn_csv.clicked.connect(self._load_csv)
        lay.addWidget(btn_csv)

        self._rows_container = QWidget()
        self._rows_layout    = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 2, 0, 0)
        self._rows_layout.setSpacing(2)
        lay.addWidget(self._rows_container)

        for d in self.devices:
            edit = QLineEdit()
            edit.setPlaceholderText("1.0, 2.5, 3.0  (comma-separated)")
            self._edits[d] = edit

            row = QWidget()
            rl  = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(4)
            lbl = QLabel(f"{d}:")
            lbl.setMinimumWidth(80)
            rl.addWidget(lbl)
            rl.addWidget(edit, 1)

            self._row_widgets[d] = row
            self._rows_layout.addWidget(row)
            row.hide()

    def _on_selection_changed(self):
        selected = {self._motor_list.item(i).text()
                    for i in range(self._motor_list.count())
                    if self._motor_list.item(i).isSelected()}
        for motor, row in self._row_widgets.items():
            row.setVisible(motor in selected)
        if selected:
            self._motor_summary.setText("✓  " + ",   ".join(sorted(selected)))
            self._motor_summary.setStyleSheet(
                "color: #2ca02c; font-size: 11px; font-weight: bold; padding: 1px 2px;")
        else:
            self._motor_summary.setText("None selected")
            self._motor_summary.setStyleSheet(
                "color: #888; font-size: 11px; font-style: italic; padding: 1px 2px;")

    def _load_csv(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Positions from CSV", "",
            "CSV files (*.csv);;All files (*)")
        if not path:
            return
        try:
            # utf-8-sig strips BOM automatically; BOM is common in CSVs from
            # Excel/Numbers and would corrupt the first column header otherwise.
            with open(path, newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                cols: dict = {}
                for row in reader:
                    for key, val in row.items():
                        clean_key = key.strip().lstrip("﻿")
                        cols.setdefault(clean_key, []).append(val.strip())

            device_set   = set(self.devices)
            matched_info = []   # "motor (N pts)"
            unrecognized = []   # column names with no exact match

            for col_name, values in cols.items():
                if col_name in device_set:
                    for i in range(self._motor_list.count()):
                        if self._motor_list.item(i).text() == col_name:
                            self._motor_list.item(i).setSelected(True)
                    clean = [v for v in values if v]
                    self._edits[col_name].setText(", ".join(clean))
                    matched_info.append(f"{col_name} ({len(clean)} pts)")
                else:
                    unrecognized.append(col_name)

            if matched_info:
                msg = "Loaded: " + ", ".join(matched_info)
                if unrecognized:
                    msg += (
                        "\n\nIgnored (no exact motor-name match):\n"
                        + ", ".join(unrecognized)
                    )
                QMessageBox.information(self, "CSV Import", msg)
            else:
                QMessageBox.warning(
                    self, "CSV Import",
                    "No CSV column header exactly matched a motor name.\n\n"
                    f"CSV columns : {', '.join(cols.keys())}\n"
                    f"Motor names : {', '.join(self.devices)}\n\n"
                    "Headers must match motor names exactly (case-sensitive)."
                )
        except Exception as e:
            QMessageBox.critical(self, "CSV Error", str(e))

    def populate(self, args):
        """Pre-fill from either flat [motor1, [p1,...], motor2, [...], ...]
        or pair [[motor1, [p1,...]], [motor2, [...]], ...] format."""
        # Detect pair format: first element is a list/tuple of 2 items
        if args and isinstance(args[0], (list, tuple)) and len(args[0]) == 2:
            pairs = args
        else:
            # flat format — regroup into pairs
            pairs = []
            i = 0
            while i + 1 < len(args):
                pairs.append((args[i], args[i + 1]))
                i += 2
        for pair in pairs:
            motor     = str(pair[0])
            positions = pair[1]
            for j in range(self._motor_list.count()):
                if self._motor_list.item(j).text() == motor:
                    self._motor_list.item(j).setSelected(True)
            if motor in self._edits:
                if isinstance(positions, (list, tuple)):
                    self._edits[motor].setText(
                        ", ".join(str(p) for p in positions))
                else:
                    self._edits[motor].setText(str(positions))

    def get_value(self):
        """Return motor-position data in selection order, or None.
        pair_mode=False: [motor1, [p1, p2, ...], motor2, [...], ...]
        pair_mode=True:  [[motor1, [p1, ...]], [motor2, [...]], ...]
        """
        result = []
        for d in self.devices:
            row = self._row_widgets.get(d)
            if not (row and row.isVisible()):
                continue
            text = self._edits[d].text().strip()
            if not text:
                continue
            try:
                positions = [float(x.strip()) for x in text.split(",") if x.strip()]
                if positions:
                    if self._pair_mode:
                        result.append([d, positions])
                    else:
                        result.extend([d, positions])
            except ValueError:
                pass
        return result if result else None


_GRID_PLAN_NAMES = {"grid_scan", "rel_grid_scan"}

class ParamForm(QWidget):
    def __init__(self, params, devices, plan_name="", parent=None):
        super().__init__(parent)
        self.params     = params
        self._plan_name = plan_name.lower()
        devices = devices or {}
        self.devices   = sorted(devices.keys())
        self.motors    = sorted(k for k, v in devices.items()
                                if isinstance(v, dict) and v.get("is_movable", False))
        self.detectors = sorted(k for k, v in devices.items()
                                if isinstance(v, dict) and v.get("is_readable", False))
        self.widgets = {}
        self._build()

    def _build(self):
        layout = QFormLayout(self)
        layout.setSpacing(10)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)   # no sideways scrolling

        for p in self.params:
            name     = p["name"]
            ann      = p.get("annotation", {})
            typ      = ann.get("type", "") if isinstance(ann, dict) else str(ann)
            default  = p.get("default", None)
            desc     = p.get("description", "")
            optional = default is not None

            # Skip internal params
            if name in ("md", "cycler"):
                continue

            label = QLabel(f"{'[opt] ' if optional else ''}{name}")
            tip = self._param_tooltip(name, typ, default, desc, optional)
            label.setToolTip(tip)
            if optional:
                label.setStyleSheet("color: #888;")

            widget = self._make_widget(name, typ, default, p)
            if widget:
                widget.setToolTip(tip)     # children without a tooltip of their own inherit it
                self.widgets[name] = widget
                layout.addRow(label, widget)

    @staticmethod
    def _param_tooltip(name, typ, default, desc, optional) -> str:
        """Rich-text tooltip (wraps long text): name, type, default and the docstring text."""
        from html import escape
        head = f"<b>{escape(name)}</b>"
        if typ:
            head += f" &nbsp;<i>{escape(str(typ))}</i>"
        head += (f"<br><span style='color:#888'>default: {escape(str(default))}</span>"
                 if optional else "<br><span style='color:#888'>required</span>")
        doc = " ".join(str(desc or "").split())
        body = f"<br><br>{escape(doc)}" if doc else ""
        return f"<div style='white-space:normal'>{head}{body}</div>"

    # ── Widget factory helpers ─────────────────────────────────────────────────

    def _make_device_list(self, default=None):
        """Multi-select list for detectors / readable devices."""
        items = self.detectors or self.devices
        w = MultiSelectWidget(items)
        if default:
            sel = default if isinstance(default, list) else [default]
            for i in range(w.count()):
                if w.item(i).text() in sel:
                    w.item(i).setSelected(True)
            w._update_summary()
        return w

    def _make_device_combo(self, default=None):
        """Single-select combo for motors / movable devices."""
        items = self.motors or self.devices
        w = QComboBox()
        w.addItems(["-- select --"] + items)
        if default:
            idx = w.findText(str(default))
            if idx >= 0:
                w.setCurrentIndex(idx)
        return w

    def _make_widget(self, name, typ, default, param):
        convert = param.get("convert_device_names", False)
        kind    = param.get("kind", {}).get("name", "POSITIONAL_OR_KEYWORD")
        n       = name.lower()

        # Callable params (e.g. per_step) can't be represented in a GUI
        if "callable" in typ.lower():
            return None

        # ── VAR_POSITIONAL motor args ─────────────────────────────────────────────
        # mv / mvr:   plan name is "mv" or "mvr"
        #             → MvArgsWidget        (motor, position) pairs
        # list_scan:  annotation contains "list[" OR plan name contains "list"
        #             → ListScanArgsWidget  (motor, [positions]) pairs
        # grid_scan:  plan name contains "grid"
        #             → GridScanArgsWidget  (motor, start, stop, num) per axis
        # scan:       everything else
        #             → ScanArgsWidget      (motor, start, stop) per axis
        #
        # Custom plans with unannotated *args fall back to name-based detection.
        _plan_lc = self._plan_name.lower()
        _is_plain_scan = (
            not typ
            and "scan" in _plan_lc
            and "grid" not in _plan_lc
            and "list" not in _plan_lc
        )
        if kind == "VAR_POSITIONAL" and (
            "__MOVABLE__" in typ
            or n in ("args",)
            or _is_plain_scan
        ):
            motor_list = self.motors or self.devices
            if self._plan_name in ("mv", "mvr"):
                lbl = "delta" if self._plan_name == "mvr" else "position"
                return MvArgsWidget(motor_list, label=lbl)
            is_list = (
                "list[" in typ.lower()
                or (
                    "list" in self._plan_name
                    and "grid" not in self._plan_name
                )
            )
            if is_list:
                # Built-in bluesky list_scan annotates *args as
                # Sequence[Tuple[Device, Sequence]] — queueserver pydantic
                # validation requires pairs [[motor, [pos,...]], ...] rather
                # than the flat [motor, [pos,...], ...] format.
                pair_mode = "tuple" in typ.lower()
                return ListScanArgsWidget(motor_list, pair_mode=pair_mode)
            is_grid = (self._plan_name in _GRID_PLAN_NAMES
                       or "grid" in self._plan_name)
            if is_grid:
                return GridScanArgsWidget(motor_list)
            return ScanArgsWidget(motor_list)

        # ── Classify the annotation ──────────────────────────────────────────────
        _list_types     = ("List[", "Sequence[", "list[")
        _readable_types = ("__READABLE__", "Readable", "readable", "Detector")
        _movable_types  = ("__MOVABLE__", "__SETTABLE__", "Movable", "movable",
                           "Motor", "Device", "ophyd")
        is_list_ann     = any(t in typ for t in _list_types)
        is_readable_ann = any(t in typ for t in _readable_types)
        is_movable_ann  = any(t in typ for t in _movable_types)

        # ── List[Movable] / List[Motor] → ScanArgsWidget (motor, start, stop rows)
        _mot_names = ("motors", "movables", "axes", "positioners", "actuators")
        if (is_list_ann and is_movable_ann and not is_readable_ann) or \
           (n in _mot_names and not typ):
            return ScanArgsWidget(self.motors or self.devices)

        # ── List[Readable] / List[Detector] → multi-select device list ──────────
        is_det_name = (n in ("detectors", "dets", "det", "readables", "readable",
                             "detectors_list", "detector_list", "det_list")
                       or n.endswith("_detectors") or n.endswith("_dets"))
        if is_readable_ann or (convert and is_list_ann) or (is_det_name and not typ):
            return self._make_device_list(default)

        # ── List[float] / List[int] → position list widget ──────────────────────
        # Must come BEFORE the float/int check because "float" in "List[float]".
        if is_list_ann and not is_readable_ann and not is_movable_ann:
            if "float" in typ or "int" in typ:
                return PositionListWidget()

        # ── Float / int — check BEFORE device fallbacks to avoid mis-routing ────
        if typ in ("float", "int") or "float" in typ or "int" in typ:
            if "int" in typ and "float" not in typ:
                w = NoScrollSpinBox()
                w.setRange(-999999, 999999)
                if default not in (None, "None"):
                    try:
                        w.setValue(int(default))
                    except Exception:
                        pass
            else:
                w = NoScrollDoubleSpinBox()
                w.setRange(-999999.0, 999999.0)
                w.setDecimals(4)
                w.setSingleStep(0.1)
                if default not in (None, "None"):
                    try:
                        w.setValue(float(default))
                    except Exception:
                        pass
            return w

        # ── Numeric heuristics by name when no annotation ────────────────────────
        if not typ:
            if n in ("num", "num_points", "npts", "steps", "n_points", "num_steps",
                     "num_images", "nframes", "n"):
                w = NoScrollSpinBox()
                w.setRange(1, 999999)
                if default not in (None, "None"):
                    try:
                        w.setValue(int(default))
                    except Exception:
                        pass
                return w
            if n in ("start", "stop", "step", "delay", "exposure", "exposure_time",
                     "sleep_time", "wait_time", "count_time", "dwell", "speed",
                     "velocity", "position", "pos", "value", "val"):
                w = NoScrollDoubleSpinBox()
                w.setRange(-1e9, 1e9)
                w.setDecimals(4)
                w.setSingleStep(0.1)
                if default not in (None, "None"):
                    try:
                        w.setValue(float(default))
                    except Exception:
                        pass
                return w

        # ── Single device (motor / movable) ──────────────────────────────────────
        is_mot_name = (n in ("motor", "movable", "device", "flyer",
                             "axis", "positioner", "actuator")
                       or n.endswith("_motor") or n.endswith("_movable"))
        if (is_movable_ann and not is_list_ann) or \
           (convert and not is_list_ann) or \
           (is_mot_name and not typ):
            return self._make_device_combo(default)

        # ── Bool ─────────────────────────────────────────────────────────────────
        if typ == "bool":
            w = QCheckBox()
            if default not in (None, "None"):
                w.setChecked(bool(default))
            return w

        # ── Enum / literal ───────────────────────────────────────────────────────
        if "Literal" in typ:
            import re
            opts = re.findall(r"'([^']+)'", typ)
            w = QComboBox()
            w.addItems(opts)
            return w

        # ── Generic fallback ─────────────────────────────────────────────────────
        w = QLineEdit()
        w.setPlaceholderText(typ or "value")
        if default not in (None, "None"):
            w.setText(str(default))
        return w

    def set_values(self, args, kwargs):
        """Pre-fill form widgets from existing args/kwargs."""
        arg_iter = iter(args)
        for p in self.params:
            name = p["name"]
            if name in ("md", "cycler") or name not in self.widgets:
                continue
            kind = p.get("kind", {}).get("name", "POSITIONAL_OR_KEYWORD")
            w = self.widgets[name]
            if kind == "VAR_POSITIONAL":
                remaining = list(arg_iter)  # consume all remaining positional args
                if isinstance(w, (ScanArgsWidget, MvArgsWidget, GridScanArgsWidget, ListScanArgsWidget)) and remaining:
                    w.populate(remaining)
                continue  # arg_iter exhausted; KEYWORD_ONLY params may still follow
            elif kind == "KEYWORD_ONLY":
                val = kwargs.get(name)
            else:
                val = next(arg_iter, kwargs.get(name))
            if val is None:
                continue
            self._set_widget(w, val)

    def _set_widget(self, w, val):
        if isinstance(w, PositionListWidget):
            w.populate(val)
            return
        if isinstance(w, MultiSelectWidget):
            items = val if isinstance(val, list) else [val]
            for i in range(w.count()):
                w.item(i).setSelected(w.item(i).text() in items)
            w._update_summary()
            return
        if isinstance(w, QListWidget):
            items = val if isinstance(val, list) else [val]
            for i in range(w.count()):
                w.item(i).setSelected(w.item(i).text() in items)
        elif isinstance(w, QComboBox):
            idx = w.findText(str(val))
            if idx >= 0:
                w.setCurrentIndex(idx)
        elif isinstance(w, QDoubleSpinBox):
            try:
                w.setValue(float(val))
            except (TypeError, ValueError):
                pass
        elif isinstance(w, QSpinBox):
            try:
                w.setValue(int(val))
            except (TypeError, ValueError):
                pass
        elif isinstance(w, QCheckBox):
            w.setChecked(bool(val))
        elif isinstance(w, QLineEdit):
            w.setText(json.dumps(val) if not isinstance(val, str) else val)

    def get_values(self):
        """Return (args, kwargs) for the plan."""
        args   = []
        kwargs = {}
        for p in self.params:
            name = p["name"]
            if name in ("md", "cycler"):
                continue
            if name not in self.widgets:
                continue
            w    = self.widgets[name]
            kind = p.get("kind", {}).get("name", "POSITIONAL_OR_KEYWORD")
            if kind == "VAR_POSITIONAL":
                val = w.get_value() if isinstance(w, (ScanArgsWidget, MvArgsWidget, GridScanArgsWidget, ListScanArgsWidget)) else self._read_widget(w, p)
                if val:
                    args.extend(val)
            elif kind == "KEYWORD_ONLY":
                val = self._read_widget(w, p)
                # timeout <= 0 means "use plan default" (None/unlimited)
                if name == "timeout" and isinstance(val, (int, float)) and val <= 0:
                    val = None
                if val is not None:
                    kwargs[name] = val
            else:
                val = self._read_widget(w, p)
                if val is not None:
                    args.append(val)
        return args, kwargs

    def _read_widget(self, w, param):
        convert = param.get("convert_device_names", False)
        ann     = param.get("annotation", {})
        typ     = ann.get("type", "") if isinstance(ann, dict) else str(ann)

        if isinstance(w, PositionListWidget):
            return w.get_value()

        if isinstance(w, (MultiSelectWidget, QListWidget)):
            selected = [item.text() for item in w.selectedItems()]
            return selected if selected else None

        if isinstance(w, QComboBox):
            v = w.currentText()
            if v == "-- select --":
                return None
            return v

        if isinstance(w, QDoubleSpinBox):
            return w.value()

        if isinstance(w, QSpinBox):
            return w.value()

        if isinstance(w, QCheckBox):
            return w.isChecked()

        if isinstance(w, QLineEdit):
            v = w.text().strip()
            if not v:
                return None
            try:
                return json.loads(v)
            except Exception:
                return v

        return None

# ══════════════════════════════════════════════════════════════════════════════
#  ADD/EDIT PLAN DIALOG
class PlanDialog(QDialog):
    def __init__(self, plans, devices, item=None, parent=None):
        super().__init__(parent)
        self.plans   = plans
        self.devices = devices
        self.item    = item
        self.result_item = None
        self.setWindowTitle("Edit Plan" if item else "Add Plan")
        self.setMinimumSize(640, 680)
        self._build()
        if item:
            self._populate(item)

    # ── build ──────────────────────────────────────────────────────────────────

    def _build(self):
        layout = QVBoxLayout(self)

        # ── Plan browser ───────────────────────────────────────────────────────
        filter_row = QHBoxLayout()
        self._plan_search = QLineEdit()
        self._plan_search.setPlaceholderText("Search plans…")
        self._plan_search.textChanged.connect(self._apply_plan_filter)
        filter_row.addWidget(self._plan_search, 1)

        self._plan_type_filter = QComboBox()
        self._plan_type_filter.addItems(["All Types", "Bluesky", "Profile", "Session"])
        self._plan_type_filter.setFixedWidth(100)
        self._plan_type_filter.currentTextChanged.connect(self._apply_plan_filter)
        filter_row.addWidget(self._plan_type_filter)
        layout.addLayout(filter_row)

        self._plan_tree = QTreeWidget()
        self._plan_tree.setColumnCount(3)
        self._plan_tree.setHeaderLabels(["Plan", "Type", "Description"])
        self._plan_tree.header().setStretchLastSection(True)
        self._plan_tree.header().resizeSection(0, 180)
        self._plan_tree.header().resizeSection(1, 72)
        self._plan_tree.setRootIsDecorated(False)
        self._plan_tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._plan_tree.setFixedHeight(110)
        self._plan_tree.currentItemChanged.connect(self._on_tree_selection)
        layout.addWidget(self._plan_tree)
        self._populate_plan_tree()

        # ── Description / source ───────────────────────────────────────────────
        self.desc_label = QLabel("")
        self.desc_label.setWordWrap(True)
        self.desc_label.setStyleSheet("color: #888; font-size: 12px; padding: 4px;")
        layout.addWidget(self.desc_label)

        self._source_label = QLabel("")
        self._source_label.setWordWrap(True)
        self._source_label.setStyleSheet(
            "color: #666; font-size: 11px; padding: 2px 4px;"
            "border-top: 1px solid #333;")
        self._source_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._source_label)

        # ── Param form ─────────────────────────────────────────────────────────
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.form_widget = QWidget()
        self.scroll.setWidget(self.form_widget)
        layout.addWidget(self.scroll, 1)

        # ── Metadata ───────────────────────────────────────────────────────────
        meta_grp = QGroupBox("Metadata (optional)")
        meta_lay = QFormLayout(meta_grp)
        self.meta_edit = QLineEdit()
        self.meta_edit.setPlaceholderText('{"sample": "Si", "comment": "test"}')
        meta_lay.addRow("md (JSON):", self.meta_edit)
        layout.addWidget(meta_grp)

        # ── Buttons ────────────────────────────────────────────────────────────
        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        # Select first visible item
        self._select_first_visible()

    # ── Plan tree helpers ──────────────────────────────────────────────────────

    def _populate_plan_tree(self) -> None:
        try:
            from .plans_manager import (get_catalog, PLAN_COLORS, PLAN_TYPE_LABELS,
                                        PLAN_TYPE_BUILTIN, PLAN_TYPE_PROFILE,
                                        PLAN_TYPE_SESSION)
            cat = get_catalog()
        except Exception:
            cat = None
            PLAN_COLORS = {}
            PLAN_TYPE_LABELS = {}
            PLAN_TYPE_BUILTIN = "builtin"
            PLAN_TYPE_PROFILE = "profile"
            PLAN_TYPE_SESSION = "session"

        TYPE_ORDER = {PLAN_TYPE_BUILTIN: 0, PLAN_TYPE_PROFILE: 1, PLAN_TYPE_SESSION: 2}
        sorted_names = sorted(
            self.plans.keys(),
            key=lambda n: (
                TYPE_ORDER.get(cat.get_type(n) if cat else PLAN_TYPE_PROFILE, 1),
                n.lower(),
            ),
        )
        self._plan_tree.clear()
        for name in sorted_names:
            info  = self.plans[name]
            ptype = cat.get_type(name) if cat else PLAN_TYPE_PROFILE
            color = PLAN_COLORS.get(ptype, "#cccccc")
            label = PLAN_TYPE_LABELS.get(ptype, ptype)
            desc  = info.get("description", "")
            brush = QBrush(QColor(color))
            it = QTreeWidgetItem([name, label, desc])
            for col in range(3):
                it.setForeground(col, brush)
            self._plan_tree.addTopLevelItem(it)

    def _apply_plan_filter(self) -> None:
        text       = self._plan_search.text().lower()
        type_label = self._plan_type_filter.currentText()
        for i in range(self._plan_tree.topLevelItemCount()):
            it = self._plan_tree.topLevelItem(i)
            name_match = (not text or
                          text in it.text(0).lower() or
                          text in it.text(2).lower())
            type_match = (type_label == "All Types" or
                          it.text(1) == type_label)
            it.setHidden(not (name_match and type_match))
        # If the current selection is now hidden, pick the first visible item
        cur = self._plan_tree.currentItem()
        if cur and cur.isHidden():
            self._select_first_visible()

    def _select_first_visible(self) -> None:
        for i in range(self._plan_tree.topLevelItemCount()):
            it = self._plan_tree.topLevelItem(i)
            if not it.isHidden():
                self._plan_tree.setCurrentItem(it)
                return

    def _on_tree_selection(self, current, _prev) -> None:
        if current:
            self._on_plan_changed(current.text(0))

    # ── Plan change ────────────────────────────────────────────────────────────

    def _on_plan_changed(self, name):
        if name not in self.plans:
            return
        info = self.plans[name]
        self.desc_label.setText(info.get("description", ""))
        try:
            from .plans_manager import get_catalog, PLAN_TYPE_LABELS, PLAN_COLORS
            cat = get_catalog()
            if cat:
                src   = cat.get_source(name)
                ptype = cat.get_type(name)
                color = PLAN_COLORS.get(ptype, "#888")
                label = PLAN_TYPE_LABELS.get(ptype, ptype)
                from html import escape as _esc
                from .plan_provenance import describe_origin
                from .plans_manager import PLAN_TYPE_BUILTIN
                origin = _esc(describe_origin(cat.get_origin(name),
                                              ptype == PLAN_TYPE_BUILTIN)).replace("\n", "<br>")
                head = f'<span style="color:{color}">■ {label}</span>'
                if src:
                    head += f' &nbsp; Source: <tt>{_esc(src)}</tt>'
                self._source_label.setText(f"{head}<br>{origin}")
            else:
                self._source_label.setText("")
        except Exception:
            self._source_label.setText("")
        params = info.get("parameters", [])
        self.param_form = ParamForm(params, self.devices, plan_name=name)
        self.form_widget.deleteLater()
        self.form_widget = self.param_form
        self.scroll.setWidget(self.form_widget)

    def _populate(self, item):
        name = item.get("name", "")
        found = False
        for i in range(self._plan_tree.topLevelItemCount()):
            it = self._plan_tree.topLevelItem(i)
            if it.text(0) == name:
                # Block signals so setCurrentItem doesn't trigger _on_plan_changed
                # via currentItemChanged — we call it explicitly below to guarantee
                # param_form is built before set_values runs.
                self._plan_tree.blockSignals(True)
                self._plan_tree.setCurrentItem(it)
                self._plan_tree.scrollToItem(it)
                self._plan_tree.blockSignals(False)
                found = True
                break
        if found and name in self.plans:
            self._on_plan_changed(name)
        if not hasattr(self, "param_form"):
            # Plan not in the allowed list (RE environment closed, or plan removed/renamed)
            self.desc_label.setText(
                f"⚠ Plan '{name}' is not available in the RE Manager — pick a plan from the list.")
            return
        args   = item.get("args", [])
        kwargs = {k: v for k, v in item.get("kwargs", {}).items() if k != "md"}
        self.param_form.set_values(args, kwargs)
        md = item.get("kwargs", {}).get("md", {})
        if md:
            self.meta_edit.setText(json.dumps(md))

    def _on_accept(self):
        cur = self._plan_tree.currentItem()
        plan_name = cur.text(0) if cur else ""
        if plan_name not in self.plans:
            QMessageBox.warning(self, "Error", "Select a valid plan")
            return

        # Validate required positional detector params before submitting
        _det_names = {"detectors", "dets", "det", "readables", "readable", "detectors_list"}
        for p in self.param_form.params:
            pname = p.get("name", "")
            kind  = p.get("kind", {}).get("name", "POSITIONAL_OR_KEYWORD")
            if kind != "POSITIONAL_OR_KEYWORD":
                continue
            if pname.lower() not in _det_names:
                continue
            w = self.param_form.widgets.get(pname)
            if isinstance(w, (MultiSelectWidget, QListWidget)):
                selected = [item.text() for item in w.selectedItems()]
                if not selected:
                    QMessageBox.warning(
                        self, "Missing detectors",
                        f"Please select at least one detector for '{pname}'."
                    )
                    return

        args, kwargs = self.param_form.get_values()

        # Parse metadata
        md_text = self.meta_edit.text().strip()
        if md_text:
            try:
                kwargs["md"] = json.loads(md_text)
            except Exception:
                QMessageBox.warning(self, "Invalid JSON", "Metadata must be valid JSON")
                return

        self.result_item = {
            "name":      plan_name,
            "args":      args,
            "kwargs":    kwargs,
            "item_type": "plan",
        }
        if self.item and "item_uid" in self.item:
            self.result_item["item_uid"] = self.item["item_uid"]

        self.accept()
