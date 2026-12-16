"""main.py — MainWindow and application entry point."""

import sys

# On Windows (Python 3.8+) PATH is not searched for DLLs.  Pre-load EPICS
# DLLs from their exact conda paths using ctypes before any other import.
# os.add_dll_directory() alone is not enough when a conflicting system-EPICS
# DLL is already in memory; ctypes.WinDLL with a full path locks in the
# correct version so p4p and pyepics both use the conda-forge build.
if sys.platform == "win32":
    import os as _os, ctypes as _ctypes
    _lib_bin = _os.path.join(sys.prefix, "Library", "bin")
    for _dll_dir in [
        _lib_bin,
        _os.path.join(sys.prefix, "Library", "mingw-w64", "bin"),
        _os.path.join(sys.prefix, "DLLs"),
        _os.path.join(sys.prefix, "bin"),
    ]:
        if _os.path.isdir(_dll_dir):
            try:
                _os.add_dll_directory(_dll_dir)
            except Exception:
                pass
    for _dll in ["Com.dll", "pvData.dll", "pvAccess.dll", "pvAccessCA.dll", "pvaClient.dll"]:
        _dll_path = _os.path.join(_lib_bin, _dll)
        if _os.path.isfile(_dll_path):
            try:
                _ctypes.WinDLL(_dll_path)
            except Exception:
                pass
    del _os, _ctypes, _lib_bin

import time
import threading
from datetime import datetime
from pathlib import Path
from qtpy.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPushButton, QStatusBar, QTabWidget,
    QTextBrowser, QToolBar, QVBoxLayout, QWidget,
)
from qtpy.QtCore import Qt, QThread, QTimer, Signal
# Qt WebEngine (Blockly Composer) must be imported before QApplication exists.
try:
    from qtpy import QtWebEngineWidgets as _QtWebEngineWidgets  # noqa: F401
except ImportError:
    pass

from .config import APP_NAME, ACCENT
from .connection_settings import (
    load_connection, save_connection, make_zmq_addrs,
    get_active_profile, get_active_profile_name, set_active_profile_name,
    ConnectionDialog, is_local_host,
    profile_slug, delete_profile, restore_profile,
    purge_old_deleted, find_free_ports, _all_used_ports,
    apply_epics_env,
)
from .sim_generator import generate_sim_script
from .themes import (
    build_stylesheet, build_palette, load_saved_theme, save_theme,
    theme_names, THEMES,
)
from .worker import ZMQWorker
from .registry import fetch_registry, merge_into_profiles, probe_all_instances
from .re_control_bar import REControlBar
from .plan_builder import PlanBuilder
from .experiments_tab import ExperimentsTab, _same_experiment as _same_exp_dirs
from .devices_plans_tab import DevicesPlansTab
from .pv_watchdog import PVWatchdogTab
from .mongo_browser import MongoDataBrowserTab
from .hdf5_browser import HDF5BrowserTab
from .settings_tab import BeamlineSettingsTab
from .re_console import REConsoleWidget
from .ai_assistant import AIAssistantWindow


# ── Single-instance guard (one app per profile) ────────────────────────────────

class SingleInstanceGuard:
    """Uses QLocalServer to enforce one app instance per profile name."""

    def __init__(self):
        self._server = None
        self._current_name = None

    def try_acquire(self, profile_name: str) -> bool:
        """Try to claim exclusive lock for profile. Returns True if acquired."""
        try:
            from qtpy.QtNetwork import QLocalServer, QLocalSocket
        except ImportError:
            return True  # QtNetwork not available — skip locking

        name = f"easy-bluesky-{profile_slug(profile_name)}"

        # Check if another instance already holds this lock
        sock = QLocalSocket()
        sock.connectToServer(name)
        already_held = sock.waitForConnected(200)
        sock.close()
        if already_held:
            return False

        # Release previous lock (profile switch)
        if self._server:
            self._server.close()
            from qtpy.QtNetwork import QLocalServer as _LS
            _LS.removeServer(self._current_name or "")

        from qtpy.QtNetwork import QLocalServer
        QLocalServer.removeServer(name)  # clean stale socket from crash
        self._server = QLocalServer()
        if not self._server.listen(name):
            return False
        self._current_name = name
        return True

    def release(self):
        try:
            from qtpy.QtNetwork import QLocalServer
            if self._server:
                self._server.close()
            if self._current_name:
                QLocalServer.removeServer(self._current_name)
        except Exception:
            pass
        self._server = None
        self._current_name = None

    def locked_profiles(self, profile_names: list) -> set:
        """Return names of profiles locked by OTHER instances (not this one)."""
        try:
            from qtpy.QtNetwork import QLocalSocket
        except ImportError:
            return set()
        locked = set()
        for name in profile_names:
            slug_name = f"easy-bluesky-{profile_slug(name)}"
            if slug_name == self._current_name:
                continue  # we hold this one
            sock = QLocalSocket()
            sock.connectToServer(slug_name)
            if sock.waitForConnected(100):
                sock.close()
                locked.add(name)
            sock.close()
        return locked


# ── Profile picker dialog helpers ──────────────────────────────────────────────

class _DeleteConfirmDialog(QDialog):
    """Require the user to type the profile name exactly before deleting."""

    def __init__(self, profile_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Delete Profile")
        self.setMinimumWidth(400)
        layout = QVBoxLayout(self)

        msg = QLabel(
            f"This will delete profile <b>{profile_name}</b>.<br>"
            "It can be recovered from <i>Restore Deleted…</i> for 30 days."
        )
        msg.setWordWrap(True)
        layout.addWidget(msg)
        layout.addSpacing(8)

        layout.addWidget(QLabel(f"Type  <b>{profile_name}</b>  to confirm:"))
        self._input = QLineEdit()
        self._input.setPlaceholderText(profile_name)
        layout.addWidget(self._input)

        btn_row = QHBoxLayout()
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        self._btn_delete = QPushButton("Delete")
        self._btn_delete.clicked.connect(self.accept)
        self._btn_delete.setEnabled(False)
        self._btn_delete.setStyleSheet("color: #d62728; font-weight: bold;")
        btn_row.addStretch()
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self._btn_delete)
        layout.addLayout(btn_row)

        self._profile_name = profile_name
        self._input.textChanged.connect(
            lambda t: self._btn_delete.setEnabled(t == self._profile_name)
        )


class _NewProfileDialog(QDialog):
    """Mini dialog to create a new profile from the picker."""

    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New Profile")
        self.setMinimumWidth(380)
        self._settings = settings
        self.profile_name = ""
        layout = QVBoxLayout(self)

        form = QFormLayout()
        form.setHorizontalSpacing(12)

        self._name = QLineEdit()
        self._name.setPlaceholderText("e.g. ASWAXS, SURF, Local Sim")
        form.addRow("Name:", self._name)

        self._is_local = QCheckBox("Local (runs on this computer)")
        form.addRow("", self._is_local)

        self._devices = QLineEdit("devices.py")
        form.addRow("Devices file:", self._devices)

        layout.addLayout(form)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _on_accept(self):
        name = self._name.text().strip()
        if not name:
            QMessageBox.warning(self, "Required", "Please enter a profile name.")
            return
        if any(p.get("name") == name for p in self._settings.get("profiles", [])):
            QMessageBox.warning(self, "Duplicate", f"A profile named '{name}' already exists.")
            return

        used = _all_used_ports(self._settings)
        start = (max(used) + 1) if used else 60615
        ports = find_free_ports(4, start, used)

        new_profile = {
            "name": name,
            "devices_file": self._devices.text().strip() or "devices.py",
            "is_local": self._is_local.isChecked(),
            "control_port":  ports[0] if len(ports) > 0 else 60700,
            "info_port":     ports[1] if len(ports) > 1 else 60701,
            "doc_port":      ports[2] if len(ports) > 2 else 60702,
            "procserv_port": ports[3] if len(ports) > 3 else 60703,
        }
        self._settings.setdefault("profiles", []).append(new_profile)
        self.profile_name = name
        self.accept()


class _RestoreDialog(QDialog):
    """Show deleted profiles and let the user pick one to restore."""

    def __init__(self, deleted_profiles: list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Restore Deleted Profile")
        self.setMinimumWidth(420)
        self.selected_entry = None
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Select a profile to restore:"))
        self._list = QListWidget()
        for entry in reversed(deleted_profiles):  # most recent first
            name = entry.get("name", "Unknown")
            ts = entry.get("_deleted_at", "")
            try:
                dt = datetime.fromisoformat(ts)
                ts_str = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                ts_str = ts[:16]
            item = QListWidgetItem(f"{name}  — deleted {ts_str}")
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self._list.addItem(item)
        layout.addWidget(self._list)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._ok = btns.button(QDialogButtonBox.StandardButton.Ok)
        self._ok.setText("Restore")
        self._ok.setEnabled(False)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        self._list.currentItemChanged.connect(
            lambda cur, _: self._ok.setEnabled(cur is not None)
        )
        self._list.itemDoubleClicked.connect(lambda _: self._on_accept())

    def _on_accept(self):
        item = self._list.currentItem()
        if item:
            self.selected_entry = item.data(Qt.ItemDataRole.UserRole)
            self.accept()


# ── Profile picker ─────────────────────────────────────────────────────────────

class ProfilePickerDialog(QDialog):
    """
    Startup dialog — user picks which profile to launch.

    Locked profiles (held by another running instance) are shown greyed out
    with "(already running)" and cannot be selected.
    """

    def __init__(self, settings: dict, guard: SingleInstanceGuard, parent=None):
        super().__init__(parent)
        self.setWindowTitle("EasyBluesky — Select Profile")
        self.setMinimumWidth(480)
        self.setMinimumHeight(300)
        self._settings = settings
        self._guard = guard
        self.selected_profile = None

        profiles = settings.get("profiles", [])
        self._locked = guard.locked_profiles([p.get("name", "") for p in profiles])

        self._build_ui()
        self._populate_list()

    def _build_ui(self):
        layout = QVBoxLayout(self)

        lbl = QLabel("Select a profile to launch:")
        layout.addWidget(lbl)

        self._list = QListWidget()
        self._list.setMinimumHeight(160)
        self._list.itemDoubleClicked.connect(self._on_launch)
        self._list.currentItemChanged.connect(self._on_selection_changed)
        layout.addWidget(self._list)

        # Bottom button row
        btn_row = QHBoxLayout()

        self._btn_restore = QPushButton("Restore Deleted…")
        self._btn_restore.clicked.connect(self._on_restore)
        btn_row.addWidget(self._btn_restore)

        self._btn_new = QPushButton("New Profile")
        self._btn_new.clicked.connect(self._on_new)
        btn_row.addWidget(self._btn_new)

        self._btn_delete = QPushButton("Delete")
        self._btn_delete.clicked.connect(self._on_delete)
        self._btn_delete.setEnabled(False)
        btn_row.addWidget(self._btn_delete)

        btn_row.addStretch()

        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)

        self._btn_launch = QPushButton("Launch")
        self._btn_launch.clicked.connect(self._on_launch)
        self._btn_launch.setDefault(True)
        self._btn_launch.setEnabled(False)
        btn_row.addWidget(self._btn_launch)

        layout.addLayout(btn_row)

        self._btn_restore.setEnabled(bool(self._settings.get("deleted_profiles", [])))

    def _populate_list(self):
        self._list.clear()
        profiles = self._settings.get("profiles", [])
        first_selectable = None
        for p in profiles:
            name = p.get("name", "Unknown")
            is_local = p.get("is_local", False)
            locked = name in self._locked

            if locked:
                label = f"{name}  (already running)"
            elif is_local:
                label = f"{name}  [LOCAL]"
            else:
                label = name

            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, name)

            if locked:
                item.setFlags(
                    item.flags()
                    & ~Qt.ItemFlag.ItemIsEnabled
                    & ~Qt.ItemFlag.ItemIsSelectable
                )
                item.setForeground(Qt.GlobalColor.gray)
            elif first_selectable is None:
                first_selectable = item

            self._list.addItem(item)

        if first_selectable:
            self._list.setCurrentItem(first_selectable)

    def _on_selection_changed(self, current, previous):
        enabled = (
            current is not None
            and bool(current.flags() & Qt.ItemFlag.ItemIsEnabled)
        )
        self._btn_launch.setEnabled(enabled)
        self._btn_delete.setEnabled(enabled)

    def _on_launch(self):
        item = self._list.currentItem()
        if not item or not (item.flags() & Qt.ItemFlag.ItemIsEnabled):
            return
        name = item.data(Qt.ItemDataRole.UserRole)
        for p in self._settings.get("profiles", []):
            if p.get("name") == name:
                self.selected_profile = p
                break
        if self.selected_profile:
            self.accept()

    def _on_delete(self):
        item = self._list.currentItem()
        if not item:
            return
        name = item.data(Qt.ItemDataRole.UserRole)
        profiles = self._settings.get("profiles", [])
        if len(profiles) <= 1:
            QMessageBox.warning(self, "Cannot Delete", "Cannot delete the last profile.")
            return

        dlg = _DeleteConfirmDialog(name, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        delete_profile(self._settings, name)
        save_connection(self._settings)
        self._refresh()

    def _on_new(self):
        dlg = _NewProfileDialog(self._settings, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        save_connection(self._settings)
        self._refresh()
        # Select the new profile
        for i in range(self._list.count()):
            item = self._list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == dlg.profile_name:
                self._list.setCurrentItem(item)
                break

    def _on_restore(self):
        deleted = self._settings.get("deleted_profiles", [])
        if not deleted:
            return
        dlg = _RestoreDialog(deleted, self)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selected_entry:
            return
        restore_profile(self._settings, dlg.selected_entry)
        save_connection(self._settings)
        self._refresh()

    def _refresh(self):
        profiles = self._settings.get("profiles", [])
        self._locked = self._guard.locked_profiles([p.get("name", "") for p in profiles])
        self._populate_list()
        self._btn_restore.setEnabled(bool(self._settings.get("deleted_profiles", [])))


# ── First-run helper ───────────────────────────────────────────────────────────

def _create_first_run_profile(settings: dict):
    """Create a 'Local Sim' profile for first-time users with no profiles."""
    from .worker import _get_scripts_dir
    scripts_dir = _get_scripts_dir()
    devices_sim = scripts_dir / "devices_sim.py"
    if not devices_sim.exists():
        try:
            generate_sim_script(scripts_dir / "re_startup_mongo.py", devices_sim)
        except Exception:
            pass

    ports = find_free_ports(4, 60615)
    profile = {
        "name": "Local Sim",
        "devices_file": "devices_sim.py",
        "is_local": True,
        "control_port":  ports[0] if len(ports) > 0 else 60615,
        "info_port":     ports[1] if len(ports) > 1 else 60625,
        "doc_port":      ports[2] if len(ports) > 2 else 60630,
        "procserv_port": ports[3] if len(ports) > 3 else 60635,
    }
    settings["profiles"] = [profile]
    set_active_profile_name(settings, "Local Sim")
    settings.setdefault("deleted_profiles", [])


# ── Help dialog ───────────────────────────────────────────────────────────────

_HELP_CSS = """
body  { font-family: -apple-system, sans-serif; font-size: 13px;
        margin: 12px 16px; line-height: 1.55; }
h2    { color: #1f77b4; margin-top: 0; border-bottom: 1px solid #444;
        padding-bottom: 4px; }
h3    { color: #aaa; margin-bottom: 4px; margin-top: 14px; }
code  { background: #2d2d2d; color: #e8c07d; padding: 1px 5px;
        border-radius: 3px; font-size: 12px; }
pre   { background: #2d2d2d; color: #ccc; padding: 8px 10px;
        border-radius: 4px; font-size: 12px; white-space: pre-wrap; }
table { border-collapse: collapse; width: 100%; margin-top: 8px; }
th    { background: #1f77b4; color: white; padding: 5px 8px;
        text-align: left; font-weight: bold; }
td    { padding: 4px 8px; border-bottom: 1px solid #333; vertical-align: top; }
tr:nth-child(even) td { background: #252525; }
.tip  { background: #1a2e1a; border-left: 3px solid #2ca02c;
        padding: 6px 10px; border-radius: 3px; margin: 8px 0; }
.warn { background: #2e1a1a; border-left: 3px solid #d62728;
        padding: 6px 10px; border-radius: 3px; margin: 8px 0; }
"""

_QUICK_START_HTML = """
<h2>Getting Started — New User Tutorial</h2>

<p>EasyBluesky is a desktop GUI for controlling a Bluesky/ophyd beamline via the
bluesky-queueserver (RE Manager).  Your client machine (Windows or Mac) talks to a
Linux beamline computer over SSH and ZMQ.  This tutorial walks you through
first-time setup to running your first experiment.</p>

<h3>Step 1 — Configure the connection</h3>
<p>Open <b>File → Connection Settings</b>.</p>
<table>
<tr><th>Field</th><th>What to enter</th></tr>
<tr><td><b>Host</b></td><td>IP address or hostname of the beamline computer
    (e.g. <code>164.54.169.92</code>)</td></tr>
<tr><td><b>SSH user</b></td><td>Your Linux account on the beamline computer
    (e.g. <code>chem_epics</code>)</td></tr>
<tr><td><b>SSH key path</b></td><td>Leave as default (<code>~/.ssh/id_ed25519</code>)
    or click <b>Setup SSH Key…</b> to generate and install one automatically</td></tr>
<tr><td><b>Conda environment</b></td><td>Name of the conda env that contains
    <code>start-re-manager</code>, e.g. <code>easy-bluesky</code></td></tr>
<tr><td><b>Conda path</b></td><td>Path to conda on the remote machine,
    e.g. <code>~/anaconda3</code></td></tr>
</table>
<div class="tip"><b>SSH Key Setup (one-time):</b> Click <b>Setup SSH Key…</b>,
enter your Linux password when prompted — it is used once and never stored.
The key is installed on the remote machine automatically.
Then click <b>Test SSH Connection</b> to confirm it works.</div>

<h3>Step 2 — Configure a profile</h3>
<p>In the <b>Profiles</b> section of Connection Settings, select or create a profile
for your beamline.  Each profile has its own ports and devices file.</p>
<table>
<tr><th>Field</th><th>Typical value</th></tr>
<tr><td><b>Name</b></td><td>A short label, e.g. <code>ASWAXS</code></td></tr>
<tr><td><b>Devices file</b></td><td>e.g. <code>devices_ASWAXS.py</code></td></tr>
<tr><td><b>Control port</b></td><td><code>60615</code> (default)</td></tr>
<tr><td><b>Info port</b></td><td><code>60625</code> (default)</td></tr>
</table>
<p>Click <b>Auto-assign Ports</b> if you are not sure which ports are free.
Click <b>OK</b> to save.</p>
<div class="warn"><b>Common mistake:</b> Leaving the Info port at a wrong value
(e.g. 60616 instead of 60625) means the RE Console never receives output
and the app keeps thinking the manager is unresponsive.</div>

<h3>Step 3 — Start the RE Manager</h3>
<p>Select your profile in the toolbar dropdown, then click the
<b>Restart RE Manager</b> button (recycle icon).  The app will:</p>
<ol>
<li>SSH into the beamline computer</li>
<li>Kill any existing RE Manager process</li>
<li>Upload the latest startup scripts</li>
<li>Start a fresh RE Manager instance</li>
</ol>
<p>Watch the <b>RE Console</b> tab — you should see the manager starting up
and loading your devices file within 10–20 seconds.</p>
<div class="tip">If you see <code>start-re-manager: not found</code>, the
Conda environment or path is wrong.  Double-check Step 1.</div>

<h3>Step 4 — Connect</h3>
<p>Once the RE Manager is running, click <b>Connect</b> in the toolbar.
The status indicator turns green and shows <b>disconnected → idle</b>.</p>
<p>Then click <b>Open Env</b>.  This loads your devices into the RE environment.
Wait for the status to show <b>idle</b> — devices are now ready.</p>
<div class="tip">Open the <b>Devices &amp; Plans</b> tab to confirm your motors
and detectors appear with live values.  If the list is empty, check the
RE Console for import errors in your devices file.</div>

<h3>Step 5 — Create an experiment</h3>
<p>Go to the <b>Experiments</b> tab and click <b>New Experiment</b>.
Give it a name and choose a save folder.  All run data from this session
is stored there as JSONL files.</p>

<h3>Step 6 — Add plans to the queue</h3>
<p>Go to the <b>Queue Manager</b> tab:</p>
<ol>
<li>Choose a plan from the dropdown (e.g. <code>count</code>, <code>scan</code>)</li>
<li>Fill in the parameters — detectors, motors, positions, number of points</li>
<li>Click <b>Add to Queue</b></li>
<li>Repeat to build up a sequence of plans</li>
</ol>
<div class="tip">Use the <b>Plan Builder</b> tab for more complex sequences.
The Visual Composer lets you drag blocks (Move, Scan, Sleep…) into a sequence
and generates the Python code automatically.</div>

<h3>Step 7 — Run the queue</h3>
<p>Click <b>▶ Start</b> in the toolbar.  Plans execute one by one.
The RE Console shows live output including the scan table from
BestEffortCallback.</p>
<table>
<tr><th>Button</th><th>Action</th></tr>
<tr><td><b>⏸ Pause</b></td><td>Pause after the current point finishes</td></tr>
<tr><td><b>▶▶ Resume</b></td><td>Continue from where it paused</td></tr>
<tr><td><b>■ Stop</b></td><td>Stop cleanly after the current plan</td></tr>
<tr><td><b>✕ Abort</b></td><td>Abort immediately (devices may be left mid-move)</td></tr>
</table>

<h3>Step 8 — View your data</h3>
<p>In the <b>Experiments</b> tab, completed runs appear in the history panel
on the right.  Click a run to see its metadata and detector readings.
Data files are saved to your experiment folder and can be opened with any
JSONL-aware tool or the built-in <b>HDF5 Viewer</b> tab (for area detector data).</p>

<h3>Troubleshooting</h3>
<table>
<tr><th>Symptom</th><th>Likely cause</th><th>Fix</th></tr>
<tr><td>Status stuck at "closed"</td><td>Devices file has a Python error</td>
    <td>Check RE Console, fix the error, click Restart RE Manager</td></tr>
<tr><td>Devices list empty</td><td>Wrong devices file or import error</td>
    <td>Check File → Edit Devices File; fix import errors</td></tr>
<tr><td>Connection fails immediately</td><td>RE Manager not running or wrong ports</td>
    <td>Click Restart RE Manager; verify ports in Connection Settings</td></tr>
<tr><td>RE Console blank</td><td>Wrong Info port</td>
    <td>Set Info port to 60625 in Connection Settings</td></tr>
<tr><td>SSH restart fails</td><td>SSH key not installed or wrong user</td>
    <td>Re-run Setup SSH Key… in Connection Settings</td></tr>
</table>
"""

_COMPOSER_HTML = """
<h2>Visual Composer</h2>
<p>Drag blocks from the <b>Block Palette</b> onto the <b>Main Sequence</b>
or <b>Per-Step Sequence</b>.  Edit parameters in <b>Block Properties</b>
on the right.  The generated plan code updates live.
Click <b>→ Send to Code Editor</b> to review and upload.</p>

<h3>Typical scan workflow</h3>
<pre>Main:      Set Exposure → Set AD File → Scan
Per-step:  Open Shutter → Trigger &amp; Read → Close Shutter → Sleep</pre>

<h3>All scan block types</h3>
<table>
<tr><th>Block</th><th>Bluesky call</th><th>Notes</th></tr>
<tr><td><b>Scan</b></td><td><code>bp.scan</code></td>
    <td>Single motor: parametric. Multi-motor: comma-separate motors and
    start/stop — each motor gets its own range.</td></tr>
<tr><td><b>Relative Scan</b></td><td><code>bp.rel_scan</code></td>
    <td>Same as Scan but positions are relative to current motor position.</td></tr>
<tr><td><b>Grid Scan</b></td><td><code>bp.grid_scan</code></td>
    <td>2-D (or N-D) grid. Comma-separate motors/starts/stops/nums.
    Optional <i>Energy inner axis</i> field.</td></tr>
<tr><td><b>List Scan</b></td><td><code>bp.list_scan</code></td>
    <td>Explicit position list. Optional <i>Energy inner loop</i>
    (nested for-loop: spatial outer, energy scan inner).</td></tr>
<tr><td><b>Adaptive Scan</b></td><td><code>bp.adaptive_scan</code></td>
    <td>Intelligent step sizing. Set <i>target_field</i> to the detector
    reading name, e.g. <code>Pil300K_stats1_total</code>.</td></tr>
<tr><td><b>Fly Scan</b></td><td><code>bp.fly</code></td>
    <td>Continuous acquisition. If motor is set, prepends velocity config
    and move-to-start before the fly call.</td></tr>
<tr><td><b>Count</b></td><td><code>bp.count</code></td>
    <td>Fixed-position acquisition.</td></tr>
</table>

<h3>Flow blocks</h3>
<table>
<tr><th>Block</th><th>What it generates</th></tr>
<tr><td><b>Repeat N Times</b></td>
    <td>Wraps the entire Main Sequence in <code>for _i in range(n):</code>.
    Composable with other Flow blocks.</td></tr>
<tr><td><b>For Each Position</b></td>
    <td>Self-contained loop: move motor to each position, then count.
    Includes its own detector/num/delay fields.</td></tr>
<tr><td><b>Custom Python</b></td>
    <td>Injects raw Python at that position in the sequence.
    Edit in the multiline code editor in Block Properties.</td></tr>
</table>

<h3>Multi-motor start/stop</h3>
<p>Enter comma-separated values in the <b>Start</b> and <b>Stop</b>
fields — one value per motor.  If you enter fewer values than motors,
the last value is repeated for remaining motors.</p>
<pre>Motors : coll_x, coll_y
Start  : 0.0, 10.0
Stop   : 5.0, 20.0   →   bp.scan(dets, coll_x, 0.0, 5.0, coll_y, 10.0, 20.0, 11)</pre>

<h3>Energy inner loop</h3>
<p>In a <b>Grid Scan</b> or <b>List Scan</b> block, set the
<i>Energy motor</i>, <i>Energy start/stop/num</i> fields.
Leave <i>Energy motor</i> blank to skip the energy loop.</p>
<ul>
<li><b>Grid Scan + energy</b> — appended as the innermost (fastest-varying)
    <code>bp.grid_scan</code> axis.</li>
<li><b>List Scan + energy</b> — nested for-loop (spatial outer,
    <code>bp.scan</code> over energy at each position).</li>
</ul>
"""

_SHORTCUTS_HTML = """
<h2>Keyboard Shortcuts</h2>

<h3>Visual Composer — sequence lists</h3>
<table>
<tr><th>Key / Action</th><th>Effect</th></tr>
<tr><td><code>Del</code></td><td>Remove selected block</td></tr>
<tr><td>Drag row</td><td>Reorder blocks within a list</td></tr>
<tr><td>Drag from palette</td><td>Insert block at drop position</td></tr>
<tr><td>Double-click palette item</td><td>Append to last active sequence</td></tr>
<tr><td><b>Add to Main ↑</b> button</td><td>Append selected palette block to Main</td></tr>
<tr><td><b>Add to Per-Step ↓</b> button</td><td>Append selected palette block to Per-Step</td></tr>
</table>

<h3>Code Editor</h3>
<table>
<tr><th>Key</th><th>Effect</th></tr>
<tr><td><code>Ctrl+Space</code></td><td>Trigger autocomplete</td></tr>
<tr><td><code>Tab</code></td><td>Insert 4 spaces (smart tab stop)</td></tr>
<tr><td><code>Shift+Tab</code></td><td>Remove one indent level</td></tr>
<tr><td><code>Backspace</code></td><td>Smart backspace — removes a full 4-space block</td></tr>
<tr><td><code>Enter</code> after <code>:</code></td><td>Auto-indent next line</td></tr>
</table>

<h3>Queue Manager</h3>
<table>
<tr><th>Key / Action</th><th>Effect</th></tr>
<tr><td>Double-click queue item</td><td>View plan details</td></tr>
<tr><td><b>▶ Start</b></td><td>Start the queue (requires an open experiment)</td></tr>
<tr><td><b>✕ Abort</b></td><td>Abort running plan (prompts confirmation)</td></tr>
</table>

<h3>Global</h3>
<table>
<tr><th>Menu / Action</th><th>Effect</th></tr>
<tr><td><b>File → Connection Settings</b></td><td>Configure host, profiles, SSH key</td></tr>
<tr><td><b>File → Edit Devices File</b></td><td>Edit ophyd device definitions in-app</td></tr>
<tr><td><b>View → Theme</b></td><td>Switch between Dark / Light / Midnight themes</td></tr>
<tr><td><b>Help → Quick Start</b></td><td>This help dialog</td></tr>
</table>
"""

_MULTI_HOST_HTML = """
<h2>Multi-Host Registry</h2>

<p>The multi-host registry lets several RE Managers — potentially running on different
Linux machines — be discovered and managed from any EasyBluesky client on the network.
No server process is required: the registry is a single JSON file stored on a
designated host, read and written over SSH.</p>

<h3>How it works</h3>
<table>
<tr><th>Component</th><th>What it does</th></tr>
<tr><td><b>Registry file</b></td>
    <td>A <code>~/.easy_bluesky/registry.json</code> on one designated host
    (the "registry host") lists every RE Manager instance — its name, host,
    ports, and devices file.</td></tr>
<tr><td><b>Auto-discovery</b></td>
    <td>At startup the app SSH-reads the registry, TCP-probes each instance in
    parallel, and auto-connects to the last-used profile if it is running.
    The whole operation happens in the background — the UI stays responsive.</td></tr>
<tr><td><b>Profile merge</b></td>
    <td>Instances in the registry are merged into your local profile list.
    Existing profiles matched by name have their host and ports updated;
    new instances are added as new profiles.</td></tr>
<tr><td><b>Registry Admin</b></td>
    <td>Open <b>File → Registry Admin…</b> to add, edit, or remove instances.
    The dialog is password-protected; the password hash is stored in the registry
    file — never transmitted over the wire.</td></tr>
</table>

<h3>Step 1 — Open Registry Admin</h3>
<p>Click <b>File → Registry Admin…</b>.  No prior configuration is needed.</p>
<p>If the registry host has not been set up yet, the dialog opens a
<b>Setup page</b> that asks for:</p>
<table>
<tr><th>Field</th><th>Example</th><th>Notes</th></tr>
<tr><td><b>Registry host / IP</b></td><td><code>164.54.169.92</code></td>
    <td>The machine that stores <code>registry.json</code>.  Usually the same
    machine that runs the RE Managers, but any SSH-reachable host works.</td></tr>
<tr><td><b>SSH user</b></td><td><code>chem_epics</code></td>
    <td>The Linux username on that machine.  Must have key-based SSH access.</td></tr>
<tr><td><b>SSH key path</b></td><td><code>~/.ssh/id_ed25519</code></td>
    <td>Your private key.  The matching public key must be in
    <code>~/.ssh/authorized_keys</code> on the registry host.</td></tr>
</table>
<p>Click <b>Connect →</b>.  These settings are saved to your local profile so
future sessions go straight to the loading step.</p>
<div class="tip">You can also set the registry host later in
<b>File → Connection Settings → Registry</b>, or change it directly inside
the Registry Admin editor page.</div>

<h3>Step 2 — Create the registry and set a password</h3>
<ol>
<li>After a successful SSH connection, if no registry exists you will be
    asked to create an admin password — this is stored as a hash in
    <code>registry.json</code> and never leaves the registry host.</li>
<li>If a registry already exists you are prompted for the existing password.</li>
</ol>
<div class="warn">The password is hashed with PBKDF2-SHA256 (200&thinsp;000 iterations)
and stored in <code>registry.json</code>.  EasyBluesky never stores or transmits the
plaintext password.</div>

<h3>Step 3 — Add RE Manager instances</h3>
<p>Inside the Registry Admin window click <b>+ Add Instance</b> and fill in:</p>
<table>
<tr><th>Field</th><th>Notes</th></tr>
<tr><td><b>Name</b></td>
    <td>Short identifier, e.g. <code>ASWAXS</code>.  Must be unique.
    Profiles are matched to registry instances by name.</td></tr>
<tr><td><b>Host</b></td>
    <td>Hostname or IP of the machine that will run this RE Manager.
    Can be different from the registry host.</td></tr>
<tr><td><b>Control port / Info port</b></td>
    <td>ZMQ ports for the RE Manager.  Click <b>Auto-assign Ports</b> to pick
    free ports via SSH automatically.</td></tr>
<tr><td><b>Devices file</b></td>
    <td>Bare filename (e.g. <code>devices_ASWAXS.py</code>) relative to
    <code>~/.easy_bluesky/scripts/</code> on the remote host, or an absolute path.</td></tr>
<tr><td><b>Conda env / path</b></td>
    <td>The conda environment that contains <code>start-re-manager</code>.
    Leave blank if it is on <code>$PATH</code>.</td></tr>
</table>
<p>Click <b>Save Registry</b> to write the updated file to the registry host over SFTP.</p>

<h3>Step 4 — Connect from any client machine</h3>
<ol>
<li>Open EasyBluesky on any machine on the network.</li>
<li>Set the same <b>Registry host</b>, <b>SSH user</b>, and <b>SSH key path</b>
    in Connection Settings.</li>
<li>Restart the app (or it auto-discovers at startup).  Available instances appear
    in the profile dropdown with a live running/stopped indicator.</li>
<li>Select the profile and click <b>Connect</b>.</li>
</ol>
<div class="tip">SSH key auth is used for all operations — no passwords are typed
or stored.  Each client machine needs its public key installed on the registry host
(and on any separate RE Manager hosts).<br>
Use <b>Setup SSH Key…</b> in Connection Settings to generate and install a key
in one step.</div>

<h3>Per-profile host override</h3>
<p>In Connection Settings, each profile has an optional <b>Host override</b> field.
Set this when a profile's RE Manager runs on a <i>different</i> machine than the
global SSH host.  The override is used for:</p>
<ul>
<li>ZMQ connection addresses</li>
<li>SSH restart / stop commands</li>
<li>Log tail (RE Console)</li>
<li>Port auto-assignment via SSH</li>
</ul>
<p>Leave it blank to inherit the global <b>Host</b> setting.</p>

<h3>Architecture diagram</h3>
<pre>
  Client A (Windows/Mac)             Linux beamline network
  ──────────────────────             ──────────────────────
  EasyBluesky                        registry-host
    File → Registry Admin  ─── SSH ─→  ~/.easy_bluesky/registry.json
    startup auto-discovery ─── SSH ─→  (reads registry, probes ports)

  Client B (Windows/Mac)             re-host-1
  ──────────────────────             ─────────
  EasyBluesky                        RE Manager (profile: ASWAXS)
    profile: ASWAXS  ──── ZMQ ────→   ctrl port 60615
                     ──── ZMQ ────→   info port 60625

                                    re-host-2
                                    ─────────
                                    RE Manager (profile: SAXS)
                                      ctrl port 60715
                                      info port 60725
</pre>

<h3>registry.json format</h3>
<pre>{
  "version": 1,
  "admin_password_hash": "pbkdf2:sha256:&lt;salt&gt;:&lt;hash&gt;",
  "instances": [
    {
      "name":          "ASWAXS",
      "host":          "beamline-pc.example.org",
      "control_port":  60615,
      "info_port":     60625,
      "procserv_port": 60635,
      "devices_file":  "devices_ASWAXS.py",
      "conda_env":     "easy-bluesky",
      "conda_path":    "~/anaconda3",
      "description":   "Wide-angle SAXS beamline"
    }
  ]
}</pre>
"""

_ABOUT_HTML = """
<h2>EasyBluesky</h2>
<p>A Qt desktop GUI (PyQt6/PySide6 via qtpy) for controlling Bluesky/ophyd beamlines via the
<b>bluesky-queueserver</b> (ZMQ transport).</p>

<table>
<tr><td><b>Version</b></td><td>{version}</td></tr>
<tr><td><b>Python</b></td><td>≥ 3.10</td></tr>
<tr><td><b>UI toolkit</b></td><td>PyQt6 / PySide6 (via qtpy)</td></tr>
<tr><td><b>License</b></td><td>BSD 3-Clause</td></tr>
<tr><td><b>Source</b></td>
    <td><a href="https://github.com/nayanbera/easy-bluesky">
    github.com/nayanbera/easy-bluesky</a></td></tr>
</table>

<h3>Key dependencies</h3>
<table>
<tr><th>Package</th><th>Purpose</th></tr>
<tr><td><code>bluesky-queueserver-api</code></td><td>ZMQ client API</td></tr>
<tr><td><code>bluesky</code></td><td>Plan protocols and helpers</td></tr>
<tr><td><code>ophyd</code></td><td>Device abstractions</td></tr>
<tr><td><code>paramiko</code></td><td>SSH management of remote RE Manager</td></tr>
<tr><td><code>pyqtgraph</code></td><td>Live Viewer plots</td></tr>
<tr><td><code>suitcase-jsonl</code></td><td>JSONL run file I/O</td></tr>
</table>

<h3>Acknowledgements</h3>
<p>EasyBluesky is developed at <b>NSF's ChemMatCARS, Sector&nbsp;15</b> at the
Advanced Photon Source (APS), Argonne National Laboratory (ANL).</p>
<p>NSF's ChemMatCARS is supported by the Divisions of Chemistry (CHE) and
Materials Research (DMR), National Science Foundation, under grant number
<b>NSF/CHE-2335833</b>.</p>
<p style="color:#888; margin-top:8px;">
Developed with assistance from
<a href="https://claude.ai">Claude</a> (Anthropic).</p>
"""


def _about_html() -> str:
    try:
        from .version_info import get_version_info
        vi = get_version_info()
        text = vi["version"] + (
            f" &nbsp;(commit {vi['commit']}{', local changes' if vi['dirty'] else ''}, {vi['date']})"
            if vi["commit"] else "")
    except Exception:
        text = "?"
    return _ABOUT_HTML.replace("{version}", text)


class _HelpDialog(QDialog):
    """Tabbed help / documentation dialog.  Non-modal so it stays open."""

    _TABS = [
        ("Quick Start",        _QUICK_START_HTML),
        ("Visual Composer",    _COMPOSER_HTML),
        ("Keyboard Shortcuts", _SHORTCUTS_HTML),
        ("Multi-Host Registry",_MULTI_HOST_HTML),
        ("About",              _about_html()),
    ]

    def __init__(self, parent=None, start_tab: int = 0):
        super().__init__(parent)
        self.setWindowTitle("EasyBluesky Help")
        self.setMinimumSize(700, 540)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 8)

        self._tabs = QTabWidget()
        for title, html in self._TABS:
            browser = QTextBrowser()
            browser.setOpenExternalLinks(True)
            browser.document().setDefaultStyleSheet(_HELP_CSS)
            browser.setHtml(html)
            self._tabs.addTab(browser, title)
        lay.addWidget(self._tabs, 1)

        btn_close = QPushButton("Close")
        btn_close.setFixedWidth(90)
        btn_close.clicked.connect(self.hide)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(btn_close)
        row.setContentsMargins(0, 0, 12, 0)
        lay.addLayout(row)

        self._tabs.setCurrentIndex(start_tab)

    def show_tab(self, index: int):
        self._tabs.setCurrentIndex(index)
        self.show()
        self.raise_()
        self.activateWindow()


# ── Startup discovery worker ───────────────────────────────────────────────────

class _DiscoveryWorker(QThread):
    """Background thread: fetch registry via SSH then TCP-probe all instances."""
    done   = Signal(list)   # list of instance dicts with extra 'running' key
    failed = Signal(str)

    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self._settings = settings

    def run(self):
        try:
            reg       = fetch_registry(self._settings)
            instances = reg.get("instances", [])
            running   = probe_all_instances(instances)
            result    = [{**inst, "running": running.get(inst.get("name", ""), False)}
                         for inst in instances]
            self.done.emit(result)
        except Exception as e:
            self.failed.emit(str(e))


# ── Operator lock checker ─────────────────────────────────────────────────────

class _OperatorLockChecker(QThread):
    """Background thread: read the operator lock file from the remote machine."""
    result = Signal(dict)   # holder dict; empty dict means lock is free

    def __init__(self, settings: dict, profile: dict, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._profile  = profile

    def run(self):
        from .ssh_manager import read_operator_lock
        holder = read_operator_lock(self._settings, self._profile) or {}
        self.result.emit(holder)


def _ai_settings(conn: dict) -> dict:
    return {
        "provider":          conn.get("ai_provider", "anthropic"),
        "anthropic_api_key": conn.get("anthropic_api_key", ""),
        "ai_base_url":       conn.get("ai_base_url", ""),
        "ai_api_key":        conn.get("ai_api_key", ""),
        "ai_model":          conn.get("ai_model", ""),
    }


# ── Main window ────────────────────────────────────────────────────────────────

class MainWindow(QMainWindow):
    # Emitted on the main thread; queued delivery runs connect() on worker_thread.
    _connect_requested  = Signal(str, str)  # ctrl_addr, info_addr
    # Safe cross-thread → main thread delivery for background SSH threads.
    _thread_log          = Signal(str)
    _thread_reconnect    = Signal()          # triggers auto-reconnect from SSH thread
    _thread_lock_claimed = Signal(bool)      # operator lock claim result from background thread
    _multi_client_signal = Signal(str)       # IP list from background multi-client check
    _clients_updated     = Signal(list)      # live client IP list for toolbar chip
    _startup_clients_ready = Signal(list)   # result of startup client check
    _lock_polled         = Signal(dict)      # lock file contents from 30 s poll thread

    def __init__(self, guard: SingleInstanceGuard = None):
        super().__init__()
        self.setWindowTitle("EasyBluesky")
        self.setMinimumSize(1200, 800)
        screen = QApplication.primaryScreen()
        if screen:
            ag = screen.availableGeometry()
            self.resize(min(ag.width() - 80, 1600), min(ag.height() - 60, 1000))
        else:
            self.resize(1440, 900)
        self._current_theme = load_saved_theme()
        self._conn_settings = load_connection()
        self._guard = guard
        self._operator_lock_claimed = False   # True when we hold the remote lock
        self._operator_lock_holder: dict = {} # holder info when another computer holds it
        self._startup_experiment_shown = False   # show experiment dialog only once
        import socket as _sock
        self._my_hostname = _sock.gethostname()
        self._clients_timer = QTimer(self)
        self._clients_timer.setInterval(30_000)
        self._clients_timer.timeout.connect(self._poll_clients_async)
        self._clients_ssh_profile: dict = {}  # profile snapshot for client polling
        self._auto_start_enabled      = False
        self._prev_queue_len          = 0      # for auto-start detection
        self._prev_queue_running      = False  # last known queue_running from status
        self._loop_mode_reset_pending = True   # reset server loop mode on first idle status
        self._last_status             : dict  = {}
        self._detached_tabs: dict = {}        # widget → (QMainWindow, orig_index, title)
        self.worker = ZMQWorker()
        self._setup_ui()
        self._setup_worker()
        self._start_discovery_or_connect()
        self.apply_theme(self._current_theme)

    def _setup_ui(self):
        self.setStyleSheet(build_stylesheet(self._current_theme))

        self.tabs = QTabWidget()
        self.tabs.setTabPosition(QTabWidget.TabPosition.North)

        from .plans_manager import PlanCatalog, set_global_catalog
        self._plan_catalog = PlanCatalog()
        set_global_catalog(self._plan_catalog)

        self.experiments_tab    = ExperimentsTab(self.worker)
        self.plan_builder       = PlanBuilder(self.worker)
        self.devices_plans_tab  = DevicesPlansTab()
        self.devices_plans_tab.set_plan_catalog(self._plan_catalog)
        self.watchdog_tab       = PVWatchdogTab()
        self.mongo_browser      = MongoDataBrowserTab(self._conn_settings)
        self.hdf5_viewer        = HDF5BrowserTab(self._conn_settings)
        self.settings_tab       = BeamlineSettingsTab(
            self._conn_settings,
            pv_map_provider=self._settings_pv_map,
            classes_provider=lambda: getattr(self.devices_plans_tab, "_device_classes", {}),
            busy_check=self._settings_busy_reason)
        self.experiments_tab.update_settings(self._conn_settings)
        # Set initial profile so _load_active_experiment reads the right slot.
        initial_profile = get_active_profile_name(self._conn_settings)
        self.experiments_tab._active_profile = initial_profile
        self.re_console         = REConsoleWidget()

        # AI assistant window (created here; shown lazily on button click)
        _slug = profile_slug(initial_profile)
        self.ai_window = AIAssistantWindow(
            self.experiments_tab, _slug, _ai_settings(self._conn_settings), parent=self
        )

        self.tabs.addTab(self.experiments_tab,   "🧪  Experiments")
        # Large plan / queue time-left read-out in the top-right corner, visible on every tab
        self.tabs.setCornerWidget(self.experiments_tab.eta_panel, Qt.Corner.TopRightCorner)
        self.tabs.addTab(self.plan_builder,      "🔧  Plan Builder")
        self.tabs.addTab(self.devices_plans_tab, "🔬  Devices & Plans")
        self.tabs.addTab(self.settings_tab,      "⚙  Beamline Settings")
        self.tabs.addTab(self.watchdog_tab,      "🔭  PV Watchdog")
        self.tabs.addTab(self.mongo_browser,     "📊  MongoDB Browser")
        self.tabs.addTab(self.hdf5_viewer,       "🗄  HDF5 Viewer")
        self.tabs.addTab(self.re_console,        "🖥  RE Console")


        self.tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabs.tabBar().customContextMenuRequested.connect(self._on_tab_context_menu)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        # Snapshot of original widget order — used when reinserting detached tabs
        self._tab_order = [self.tabs.widget(i) for i in range(self.tabs.count())]

        self.re_bar = REControlBar()

        central = QWidget()
        vlay = QVBoxLayout(central)
        vlay.setContentsMargins(0, 0, 0, 0)
        vlay.setSpacing(0)
        vlay.addWidget(self.re_bar)
        vlay.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        self._build_menu()

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.conn_label = QLabel("⬤  Connecting...")
        self.conn_label.setStyleSheet("color: #ffcc00;")
        self.status_bar.addPermanentWidget(self.conn_label)
        try:
            from .version_info import get_version_info
            _vi = get_version_info()
            self.version_label = QLabel(_vi["short"])
            self.version_label.setToolTip(_vi["tooltip"])
            self.version_label.setStyleSheet(
                "color: " + ("#e8c44a" if _vi["dirty"] else "#999") + "; padding: 0 8px;")
            self.status_bar.addPermanentWidget(self.version_label)
        except Exception:
            pass
        ctrl_addr, _, _ = make_zmq_addrs(self._conn_settings)
        self.status_bar.showMessage("EasyBluesky  |  ZMQ: " + ctrl_addr)

        profiles = self._conn_settings.get("profiles", [])
        names = [p.get("name", "") for p in profiles]
        active = get_active_profile_name(self._conn_settings)
        self.re_bar.update_profiles(names, active)

    def _build_menu(self):
        from qtpy.QtGui import QActionGroup
        menubar = self.menuBar()

        file_menu = menubar.addMenu("File")
        act_conn = file_menu.addAction("Connection Settings…")
        act_conn.triggered.connect(self._on_connection_settings)
        act_reg = file_menu.addAction("Registry Admin…")
        act_reg.triggered.connect(self._on_registry_admin)
        file_menu.addSeparator()
        act_edit_dev = file_menu.addAction("Edit Devices File…")
        act_edit_dev.triggered.connect(self._on_edit_devices)
        act_edit_attr = file_menu.addAction("Edit Detector Attribute Files…")
        act_edit_attr.triggered.connect(self._on_edit_attribute_files)
        act_dl_plans = file_menu.addAction("Download Plans from RE Computer…")
        act_dl_plans.triggered.connect(self._on_download_plans)
        act_gen_sim = file_menu.addAction("Generate Sim Devices…")
        act_gen_sim.triggered.connect(self._on_generate_sim_script)
        file_menu.addSeparator()
        self._recent_menu = file_menu.addMenu("Recent Experiments")
        self._refresh_recent_menu()
        file_menu.addSeparator()
        act_open_h5 = file_menu.addAction("Open HDF5 Export…")
        act_open_h5.triggered.connect(self._on_open_hdf5)

        view_menu = menubar.addMenu("View")
        theme_menu = view_menu.addMenu("Theme")

        self._theme_actions = {}
        group = QActionGroup(self)
        group.setExclusive(True)
        for name in theme_names():
            act = theme_menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(name == self._current_theme)
            act.triggered.connect(lambda checked, n=name: self.apply_theme(n))
            group.addAction(act)
            self._theme_actions[name] = act

        tools_menu = menubar.addMenu("Tools")
        act_ad  = tools_menu.addAction("AD Viewer…")
        act_xrf = tools_menu.addAction("XRF Viewer (PyMCA)…")
        act_ad.triggered.connect(self._on_tools_ad_viewer)
        act_xrf.triggered.connect(self._on_tools_xrf_viewer)

        self._help_dialog = None

        help_menu = menubar.addMenu("Help")
        act_qs    = help_menu.addAction("Quick Start…")
        act_vc    = help_menu.addAction("Visual Composer Guide…")
        act_kb    = help_menu.addAction("Keyboard Shortcuts…")
        act_mh    = help_menu.addAction("Multi-Host Registry…")
        help_menu.addSeparator()
        act_about = help_menu.addAction("About EasyBluesky")

        act_qs.triggered.connect(lambda: self._open_help(0))
        act_vc.triggered.connect(lambda: self._open_help(1))
        act_kb.triggered.connect(lambda: self._open_help(2))
        act_mh.triggered.connect(lambda: self._open_help(3))
        act_about.triggered.connect(lambda: self._open_help(4))

    def _open_help(self, tab: int = 0):
        if self._help_dialog is None:
            self._help_dialog = _HelpDialog(self)
        self._help_dialog.show_tab(tab)

    def _on_tools_ad_viewer(self):
        self.devices_plans_tab.open_ad_viewer_from_menu()

    def _on_tools_xrf_viewer(self):
        self.devices_plans_tab.open_xrf_viewer_from_menu()

    def _refresh_recent_menu(self):
        self._recent_menu.clear()
        try:
            recent = self.experiments_tab.get_recent_experiments(10)
        except Exception:
            return
        if not recent:
            self._recent_menu.addAction("(none)").setEnabled(False)
            return
        for path, info in recent:
            name    = info.get("name", Path(path).name)
            created = info.get("created", "")[:10]
            label   = f"{name}  ({created})" if created else name
            act = self._recent_menu.addAction(label)
            act.triggered.connect(
                lambda checked, p=path, i=info:
                    self.experiments_tab.load_experiment(p, i)
            )

    def apply_theme(self, name: str):
        if name not in THEMES:
            return
        self._current_theme = name
        if hasattr(self, "_theme_actions"):
            for n, act in self._theme_actions.items():
                act.setChecked(n == name)
        self.setStyleSheet(build_stylesheet(name))
        QApplication.instance().setPalette(build_palette(name))
        self.re_bar.apply_theme(name)
        save_theme(name)
        self.status_bar.showMessage(f"Theme: {name}", 2000)

    def _setup_worker(self):
        self.worker_thread = QThread()
        self.worker.moveToThread(self.worker_thread)

        self.worker.connected.connect(self._on_connected)
        self.worker.disconnected.connect(self._on_disconnected)
        self.worker.error_occurred.connect(self._on_error)
        self.worker.re_manager_started.connect(self._on_re_manager_started)
        self._thread_log.connect(self._log)
        self._thread_reconnect.connect(self._auto_reconnect_mode)
        self._thread_lock_claimed.connect(self._on_lock_claimed)
        self._multi_client_signal.connect(self._show_multiple_clients_warning)
        self._clients_updated.connect(self.re_bar.update_clients)
        self._startup_clients_ready.connect(self._on_startup_clients_ready)
        self._lock_polled.connect(self._on_lock_polled)
        self.re_bar.lock_chip_clicked.connect(self._on_lock_chip_clicked)

        self.worker.status_updated.connect(self.re_bar.update_status)
        self.worker.queue_updated.connect(
            lambda items: self.re_bar.update_queue_count(len(items))
        )

        self.worker.history_updated.connect(self.experiments_tab.update_history)
        self.worker.history_updated.connect(self.experiments_tab.update_re_history_display)
        self.worker.scan_start_doc.connect(self.experiments_tab.on_scan_start_doc)
        self.worker.scan_stop_doc.connect(self.experiments_tab.on_scan_stop_doc)
        self.worker.queue_updated.connect(self.experiments_tab.update_compact_queue)

        self.worker.plans_updated.connect(self.devices_plans_tab.update_plans)
        self.worker.plan_origins_ready.connect(self._on_plan_origins)
        self.worker.devices_updated.connect(self.devices_plans_tab.update_devices)
        self.worker.pv_names_ready.connect(self.devices_plans_tab.setup_epics_monitors)
        self.worker.pv_names_ready.connect(self.experiments_tab.set_pv_map)
        self.worker.pv_names_cached.connect(self.devices_plans_tab.on_pv_names_cached)
        self.worker.pv_names_error.connect(self.devices_plans_tab.on_pv_names_error)
        self.devices_plans_tab.fetch_pvnames_requested.connect(self.worker.fetch_device_pvnames)
        self.devices_plans_tab.reload_devices_requested.connect(self.worker.reload_plans_devices)
        self.devices_plans_tab.poll_sim_values_requested.connect(self.worker.read_devices_status)
        self.devices_plans_tab.set_sim_device_requested.connect(self.worker.set_sim_device)
        self.worker.device_readings_updated.connect(self.devices_plans_tab.update_sim_values)
        self.worker.sim_device_set_done.connect(self.devices_plans_tab.on_sim_device_set_done)

        self.worker.console_updated.connect(self._on_console_line)
        self.worker.connected.connect(self.re_console.on_connected)
        self.worker.disconnected.connect(self.re_console.on_disconnected)
        self.worker.disconnected.connect(self.devices_plans_tab.on_disconnected)
        self.re_console.diagnose_requested.connect(self._on_console_diagnose)

        self.worker.plans_updated.connect(self.experiments_tab.set_plans)
        self.worker.devices_updated.connect(self.experiments_tab.set_devices)

        # Upload local plans after pv_names_ready (not on env_opened directly).
        # env_opened fires at the same moment fetch_device_pvnames() submits a
        # function_execute task; the RE Manager is busy until that task finishes.
        # pv_names_ready fires only after function_execute returns, so the manager
        # is guaranteed idle — safe to script_upload without races or retries.
        self._reupload_after_open = False
        self.worker.env_opened.connect(self._on_env_opened_schedule_reupload)
        self.worker.pv_names_ready.connect(self._on_pv_names_ready_reupload)
        # Also trigger if pv_names errors out (RE Manager still idle after error)
        self.worker.pv_names_error.connect(self._on_pv_names_error_reupload)

        # Cross-panel sync: both PlanFileTreePanel instances share the same
        # plans_config.json, so a change in either must refresh the other and
        # route upload/remove actions through PlanBuilder (which owns the logic).
        _dp_panel = self.devices_plans_tab._plan_file_panel
        _pb_panel = self.plan_builder._file_panel

        # Adding a folder in Devices_Plans → env restart + refresh PlanBuilder tree
        _dp_panel.local_plans_added.connect(self.plan_builder._on_local_plans_added)
        _dp_panel.local_plans_added.connect(_pb_panel._refresh)
        # Removing a folder in Devices_Plans → env restart + refresh PlanBuilder tree
        _dp_panel.local_plans_removed.connect(self.plan_builder._on_local_plans_removed)
        _dp_panel.local_plans_removed.connect(lambda _: _pb_panel._refresh())

        # Adding/removing a folder in PlanBuilder → refresh Devices_Plans tree
        _pb_panel.local_plans_added.connect(_dp_panel._refresh)
        _pb_panel.local_plans_removed.connect(lambda _: _dp_panel._refresh())

        self.plan_builder.add_plan_requested.connect(self.experiments_tab.queue_plan_item)

        # Loading indicator: show spinner in Available Plans header while uploading
        self.plan_builder.plans_uploading.connect(
            self.devices_plans_tab.show_plan_loading)

        self.devices_plans_tab.plan_file_open_requested.connect(
            self._on_plan_file_open)

        self.worker.plans_updated.connect(self._on_plans_updated)
        self.worker.devices_updated.connect(self._on_devices_updated)

        self.experiments_tab.start_requested.connect(self._on_start_requested)
        self.experiments_tab.pause_requested.connect(self._on_pause_requested)
        self.experiments_tab.resume_requested.connect(self._on_resume_requested)
        self.experiments_tab.abort_requested.connect(self._on_abort_requested)
        self.experiments_tab.skip_requested.connect(self._on_skip_requested)
        self.experiments_tab.queue_stop_requested.connect(self._on_queue_stop_requested)

        self.worker.status_updated.connect(self.experiments_tab.update_re_status)
        self.worker.running_item_updated.connect(self.experiments_tab.update_running_item)
        self.worker.running_item_updated.connect(self.mongo_browser.set_running_item)
        self.experiments_tab.live_viewer.scan_point_completed.connect(
            self.experiments_tab.on_scan_point_completed)
        self.experiments_tab.live_viewer.scan_total_points.connect(
            self.experiments_tab.on_scan_started)
        self.experiments_tab.live_viewer.scan_stopped.connect(
            self.experiments_tab.on_scan_stopped)
        self.experiments_tab.live_viewer.scan_start_doc.connect(
            self.experiments_tab.on_scan_start_doc)
        self.experiments_tab.live_viewer.scan_stop_doc.connect(
            self.experiments_tab.on_scan_stop_doc)
        self.worker.disconnected.connect(self.experiments_tab.on_disconnected)

        self.experiments_tab.auto_start_toggled.connect(self._on_auto_start_toggled)
        self.worker.status_updated.connect(self._on_status_for_loop_and_autostart)
        self.worker.queue_updated.connect(self._on_queue_for_autostart)

        self.re_bar.open_env_requested.connect(self._on_open_env_requested)
        self.re_bar.close_env_requested.connect(self._on_close_env_requested)
        self.re_bar.start_manager_requested.connect(self._on_start_manager_requested)
        self.re_bar.stop_manager_requested.connect(self._on_stop_manager_requested)
        self.re_bar.reconnect_requested.connect(self._on_reconnect_requested)
        self.re_bar.profile_changed.connect(self._on_profile_changed)
        self.re_bar.ai_requested.connect(self.ai_window.show_or_raise)
        self.experiments_tab.experiment_changed.connect(self._on_experiment_changed)
        self.experiments_tab.experiment_changed.connect(
            lambda runs_dir: self.ai_window.notify_experiment_changed(
                str(Path(runs_dir).parent) if runs_dir else ""
            )
        )
        self.experiments_tab.scan_completed.connect(self.mongo_browser.refresh)
        self.mongo_browser.move_requested.connect(self._on_mongo_move_requested)
        self.experiments_tab.live_viewer.move_requested.connect(self._on_mongo_move_requested)
        self.mongo_browser.move_2d_requested.connect(self._on_map_move_2d_requested)
        self.experiments_tab.live_viewer.move_2d_requested.connect(self._on_map_move_2d_requested)
        self.hdf5_viewer.move_2d_requested.connect(self._on_map_move_2d_requested)
        self.hdf5_viewer.move_requested.connect(self._on_mongo_move_requested)

        self._connect_requested.connect(self.worker.connect)

        # PV Watchdog
        self.worker.status_updated.connect(self.watchdog_tab.on_status_updated)
        self.worker.connected.connect(self.watchdog_tab.on_connected)
        self.worker.disconnected.connect(self.watchdog_tab.on_disconnected)
        self.watchdog_tab.pause_requested.connect(self._on_watchdog_pause)
        self.watchdog_tab.resume_requested.connect(self._on_watchdog_resume)
        self.watchdog_tab.pump_action_requested.connect(self.worker.pump_action)
        self.worker.pump_action_done.connect(self.watchdog_tab.on_pump_action_done)
        self.watchdog_tab.log_message.connect(self._on_console_line)

        self.worker_thread.start()
        self._setup_sleep_wake_detection()

    def _connect(self):
        # Only start poll thread here when discovery didn't already start it.
        # (_start_discovery_or_connect starts the thread before discovery runs.)
        if not getattr(self, "_discovery", None):
            poll_thread = threading.Thread(target=self.worker.poll, daemon=True)
            poll_thread.start()
        QTimer.singleShot(100, self._do_connect)

    def _do_connect(self):
        ctrl, info, _ = make_zmq_addrs(self._conn_settings)
        # Emit signal — Qt queues delivery to worker_thread's event loop so
        # the TCP pre-check + ZMQ status() call runs there, not on the main
        # thread, keeping the UI responsive.
        self._connect_requested.emit(ctrl, info)

    # ── Worker signal handlers ─────────────────────────────────────────────────

    def _on_connected(self):
        self.conn_label.setText("⬤  Connected")
        self.conn_label.setStyleSheet("color: #2ca02c;")
        ctrl_addr, _, doc_addr = make_zmq_addrs(self._conn_settings)
        self.status_bar.showMessage("Connected to RE Manager at " + ctrl_addr)
        profile = get_active_profile(self._conn_settings)
        self._log(f"[{self._ts()}] ✓ Connected to '{profile.get('name', 'Default')}' "
                  f"RE Manager at {ctrl_addr}")
        self._plan_catalog.clear()
        self.plan_builder.set_profile(self._conn_settings)
        self.devices_plans_tab.set_profile(self._conn_settings)
        _all_names = [p.get("name", "") for p in self._conn_settings.get("profiles", [])]
        self.watchdog_tab.update_profiles(_all_names)
        self.watchdog_tab.load_for_profile(profile.get("name", "Default"))
        self.experiments_tab.live_viewer.restart_zmq(doc_addr)
        # If this is an SSH-managed instance, tail the procServ log file so
        # that worker stdout (startup script output, plan progress) reaches the
        # RE Console regardless of whether the manager publishes to ZMQ.
        profile   = get_active_profile(self._conn_settings)
        use_local = profile.get("is_local", False) or is_local_host(self._conn_settings)
        if not use_local:
            from .ssh_manager import _instance_files
            _, log_file, _ = _instance_files(profile.get("name", "Default"))
            self.worker.start_log_tail(self._conn_settings, log_file)
            self._check_operator_lock_async()
            self._clients_ssh_profile = profile
            self._start_clients_poll()
            if not self._startup_experiment_shown:
                self._startup_experiment_shown = True
                QTimer.singleShot(0, self._startup_sequence)
        else:
            self._clients_timer.stop()
            if not self._startup_experiment_shown:
                self._startup_experiment_shown = True
                QTimer.singleShot(0,
                    self.experiments_tab.prompt_experiment_on_startup)

    def _on_re_manager_started(self, pid):
        self.conn_label.setText("⬤  RE Manager starting…")
        self.conn_label.setStyleSheet("color: #ffcc00;")
        self.status_bar.showMessage(
            f"RE Manager started (PID {pid}) — click Reconnect when ready"
        )
        self.re_bar.set_disconnected()

    # ── Operator lock helpers ──────────────────────────────────────────────────

    def _check_operator_lock_async(self):
        """Launch a background thread to read the remote operator lock file."""
        profile = get_active_profile(self._conn_settings)
        checker = _OperatorLockChecker(self._conn_settings, profile, self)
        checker.result.connect(self._on_lock_checked)
        checker.start()

    def _check_multiple_clients_async(self):
        """Warn (non-blocking) if more than one client IP is connected to the RE Manager."""
        import threading
        from .connection_settings import get_active_profile as _gap

        profile      = _gap(self._conn_settings)
        ctrl_port    = profile.get("control_port", 60615)
        info_port    = profile.get("info_port",    60625)
        settings     = self._conn_settings

        def _run():
            from .ssh_manager import get_zmq_clients
            ips = get_zmq_clients(settings, ctrl_port, info_port)
            try:
                if len(ips) > 1:
                    ip_list = ", ".join(ips)
                    self._thread_log.emit(
                        f"[{self._ts()}] ⚠ Multiple clients connected to RE Manager: {ip_list}"
                    )
                    self._multi_client_signal.emit(ip_list)
            except RuntimeError:
                pass  # window already closed

        threading.Thread(target=_run, daemon=True).start()

    def _startup_sequence(self):
        """Run client check in background, then show experiment dialog."""
        import threading
        from .connection_settings import get_active_profile as _gap

        profile   = _gap(self._conn_settings)
        ctrl_port = profile.get("control_port", 60615)
        info_port = profile.get("info_port",    60625)
        settings  = self._conn_settings

        def _run():
            from .ssh_manager import list_clients, register_client
            register_client(settings, profile, self._my_hostname)
            ips = list_clients(settings, profile, ctrl_port, info_port)
            try:
                self._startup_clients_ready.emit(ips)
            except RuntimeError:
                pass  # window already closed

        threading.Thread(target=_run, daemon=True).start()

    def _on_startup_clients_ready(self, ips: list):
        """Called on main thread with the startup client list."""
        self._clients_updated.emit(ips)
        if len(ips) > 1:
            ip_list = ", ".join(ips)
            self._thread_log.emit(
                f"[{self._ts()}] ⚠ Multiple clients connected: {ip_list}"
            )
            # No modal dialog — the clients chip and lock chip in the toolbar
            # already communicate multi-client state without blocking the UI.
        self.experiments_tab.prompt_experiment_on_startup()

    def _startup_experiment_fallback(self):
        """Fallback: show experiment dialog if startup sequence never fired."""
        if not self._startup_experiment_shown:
            self._startup_experiment_shown = True
            self.experiments_tab.prompt_experiment_on_startup()

    def _start_clients_poll(self):
        """Register our client file and start the 30 s refresh timer."""
        import threading
        settings = self._conn_settings
        profile  = self._clients_ssh_profile
        hostname = self._my_hostname

        def _reg():
            from .ssh_manager import register_client
            register_client(settings, profile, hostname)

        threading.Thread(target=_reg, daemon=True).start()
        self._poll_clients_async()          # immediate first read
        self._clients_timer.start()

    def _poll_clients_async(self):
        """Re-read the client list in a background thread and update the chip."""
        import threading
        settings     = self._conn_settings
        profile      = self._clients_ssh_profile
        ctrl_port    = profile.get("control_port", 60615)
        info_port    = profile.get("info_port",    60625)

        def _run():
            import json as _json, socket as _socket
            from .ssh_manager import list_clients, read_operator_lock
            try:
                local_ip = _socket.gethostbyname(_socket.gethostname())
            except Exception:
                local_ip = "unknown"
            hb = _json.dumps({"host": self._my_hostname, "ip": local_ip})
            # Heartbeat refresh + client list in one SSH connection
            ips = list_clients(settings, profile, ctrl_port, info_port,
                               heartbeat_payload=hb)
            # Re-read the lock file to detect takeover by another client
            try:
                holder = read_operator_lock(settings, profile) or {}
            except Exception:
                holder = {}
            try:
                self._clients_updated.emit(ips)
                self._lock_polled.emit(holder)
                # Log only when the client set changes (new joiner)
                new_ips = set(ips) - getattr(self, "_prev_client_ips", set())
                foreign_new = [ip for ip in new_ips if ip not in self._my_known_ips]
                if foreign_new:
                    ip_list = ", ".join(ips)
                    self._thread_log.emit(
                        f"[{self._ts()}] ⚠ New client joined: {', '.join(foreign_new)} "
                        f"(all clients: {ip_list})"
                    )
                self._prev_client_ips = set(ips)
            except RuntimeError:
                pass  # window already closed before SSH call returned

        threading.Thread(target=_run, daemon=True).start()

    def _unregister_client_async(self):
        """Remove our heartbeat file in a background thread on disconnect."""
        import threading
        settings = self._conn_settings
        profile  = self._clients_ssh_profile
        hostname = self._my_hostname

        def _rm():
            from .ssh_manager import unregister_client
            unregister_client(settings, profile, hostname)

        threading.Thread(target=_rm, daemon=True).start()

    @property
    def _my_known_ips(self):
        """Best-effort set of our own IPs — used to filter the 'others' list."""
        import socket
        ips = set()
        try:
            ips.add(socket.gethostbyname(socket.gethostname()))
        except Exception:
            pass
        return ips

    def _show_multiple_clients_warning(self, ip_list: str):
        """Show a warning dialog when multiple RE Manager clients are detected."""
        msg = QMessageBox(self)
        msg.setWindowTitle("Multiple Clients Connected")
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setText(
            f"<b>More than one computer is connected to the RE Manager.</b><br><br>"
            f"Connected clients: <b>{ip_list}</b><br><br>"
            "Commands from both clients share the same queue and environment. "
            "Coordinate with the other operator to avoid conflicts."
        )
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.exec()

    def _on_lock_checked(self, holder: dict):
        """Called on the main thread with the operator lock file contents."""
        import socket
        from datetime import datetime, timezone

        # Treat locks older than 4 hours as stale (abandoned session).
        if holder:
            try:
                since = datetime.fromisoformat(holder.get("since", ""))
                if since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)
                age_h = (datetime.now(timezone.utc) - since).total_seconds() / 3600
                if age_h > 4:
                    holder = {}
            except Exception:
                pass

        my_host = socket.gethostname()
        if not holder:
            # Lock is free — claim it silently
            self._claim_lock_async()
        elif holder.get("host") == my_host:
            # We already hold it (reconnect / profile switch)
            self._operator_lock_claimed = True
            self._operator_lock_holder = {}
            self._update_lock_ui()
        else:
            # Another computer holds the lock
            self._operator_lock_claimed = False
            self._operator_lock_holder = holder
            self._update_lock_ui()
            self._show_lock_conflict_dialog(holder)

    def _show_lock_conflict_dialog(self, holder: dict):
        host  = holder.get("host", "unknown")
        since = holder.get("since", "")[:16].replace("T", " ")
        msg = (
            f"<b>{host}</b> has been operating this profile "
            f"since <b>{since} UTC</b>.<br><br>"
            f"<b>Adding plans, Start queue, Pause, Resume, Abort, "
            f"Restart RE Manager</b> and <b>Stop RE Manager</b> are all blocked "
            f"until you take control.<br><br>"
            f"<b>Warning:</b> {host} will <u>not</u> be notified if you take control. "
            f"Make sure the operator at {host} has stopped before proceeding."
        )
        dlg = QMessageBox(self)
        dlg.setWindowTitle("Profile in Use by Another Computer")
        dlg.setText(msg)
        dlg.setIcon(QMessageBox.Icon.Warning)
        btn_take = dlg.addButton("Take Control", QMessageBox.ButtonRole.AcceptRole)
        dlg.addButton("Continue (all queue controls blocked)", QMessageBox.ButtonRole.RejectRole)
        dlg.exec()
        if dlg.clickedButton() is btn_take:
            self._claim_lock_async()
        else:
            self._log(
                f"[{self._ts()}] ⚠ Queue control and Restart/Stop RE Manager blocked "
                f"({host} is active operator) — use 'Take Control' to unlock"
            )

    def _claim_lock_async(self):
        """Claim the operator lock in a background thread."""
        settings = self._conn_settings
        profile  = get_active_profile(settings)

        def _claim():
            from .ssh_manager import claim_operator_lock
            ok, msg = claim_operator_lock(settings, profile)
            try:
                self._thread_lock_claimed.emit(ok)
                if not ok:
                    self._thread_log.emit(f"[{self._ts()}] ⚠ Could not claim operator lock: {msg}")
            except RuntimeError:
                pass  # window already closed

        threading.Thread(target=_claim, daemon=True).start()

    def _on_lock_claimed(self, ok: bool):
        self._operator_lock_claimed = ok
        if ok:
            self._operator_lock_holder = {}
            self._log(f"[{self._ts()}] ✓ Operator lock claimed for this session")
        self._update_lock_ui()

    def _update_lock_ui(self):
        """Sync the lock chip and worker.locked_out with the current lock state."""
        settings  = self._conn_settings
        profile   = get_active_profile(settings)
        is_local  = profile.get("is_local", False) or is_local_host(settings)
        holder    = self._operator_lock_holder.get("host", "")
        self.re_bar.update_lock_chip(self._operator_lock_claimed, holder, is_local)
        if is_local:
            self.worker.locked_out = False
            self.worker.lock_holder = ""
        else:
            self.worker.locked_out  = not self._operator_lock_claimed
            self.worker.lock_holder = holder

    def _on_lock_polled(self, holder: dict):
        """Called every 30 s with the current lock file contents from the remote machine."""
        if not holder:
            # Lock file absent or unreadable — treat as free; only update if we lost
            return
        holder_host = holder.get("host", "")
        if holder_host and holder_host != self._my_hostname:
            # Someone else holds the lock
            if self._operator_lock_claimed:
                # We just lost control — notify the user
                self._operator_lock_claimed = False
                self._operator_lock_holder  = holder
                self._update_lock_ui()
                self._log(
                    f"[{self._ts()}] ⚠ Operator lock taken by {holder_host} — "
                    "adding plans and queue controls are now blocked."
                )
                QMessageBox.warning(
                    self, "Operator Control Lost",
                    f"<b>{holder_host}</b> has taken operator control.\n\n"
                    "Adding plans and queue controls are now blocked on this client.\n\n"
                    "Click the 🔒 lock icon in the toolbar to take control back.",
                )
            elif self._operator_lock_holder.get("host") != holder_host:
                # Holder changed while we were already locked out
                self._operator_lock_holder = holder
                self._update_lock_ui()
        elif holder_host == self._my_hostname and not self._operator_lock_claimed:
            # Lock file says we own it but our flag is False — re-sync
            self._operator_lock_claimed = True
            self._operator_lock_holder  = {}
            self._update_lock_ui()

    def _on_lock_chip_clicked(self):
        """User clicked the lock chip — show Take Control dialog or do nothing if already operator."""
        if self._operator_lock_claimed:
            return
        # Reuse the existing locked-out dialog logic
        self._locked_out_of_queue_control()

    def _locked_out_of_queue_control(self) -> bool:
        """Return True (and show a warning) when this client doesn't hold the operator lock.

        Only enforced for SSH-connected (non-local) profiles where the lock is meaningful.
        Offers a 'Take Control' button so the user can reclaim the lock without reconnecting.
        """
        settings  = self._conn_settings
        profile   = get_active_profile(settings)
        use_local = profile.get("is_local", False) or is_local_host(settings)
        if use_local:
            return False
        if self.worker.rm is None or self._operator_lock_claimed:
            return False
        other = self._operator_lock_holder.get("host", "another computer")
        dlg = QMessageBox(self)
        dlg.setWindowTitle("Action Blocked")
        dlg.setIcon(QMessageBox.Icon.Warning)
        dlg.setText(
            f"This action is blocked.<br><br>"
            f"<b>{other}</b> is currently the active operator and holds the control lock.<br><br>"
            f"Click <b>Take Control</b> to claim the lock (the operator at {other} will "
            f"<u>not</u> be notified), then retry the action."
        )
        btn_take   = dlg.addButton("Take Control", QMessageBox.ButtonRole.AcceptRole)
        dlg.addButton("Cancel",       QMessageBox.ButtonRole.RejectRole)
        dlg.exec()
        if dlg.clickedButton() is btn_take:
            self._claim_lock_async()
            self._log(
                f"[{self._ts()}] ⚠ Taking control from {other} — "
                f"retry the action in a moment once the lock is claimed"
            )
        return True

    def _on_disconnected(self):
        self.conn_label.setText("⬤  Disconnected")
        self.conn_label.setStyleSheet("color: #d62728;")
        self.re_bar.set_disconnected()
        self.worker.stop_log_tail()
        self._clients_timer.stop()
        self._unregister_client_async()
        profile = get_active_profile(self._conn_settings)
        self._log(f"[{self._ts()}] ✗ Disconnected from '{profile.get('name', 'Default')}' RE Manager")

    def _log(self, msg: str):
        self.experiments_tab.append_console(msg)

    def _on_plan_file_open(self, tier: str, name_or_path: str) -> None:
        """Open a plan file in the Code Editor and switch to the Plan Builder tab."""
        self.tabs.setCurrentWidget(self.plan_builder)
        self.plan_builder.open_file(tier, name_or_path)

    def _on_error(self, msg):
        self.conn_label.setText("⬤  Error")
        self.conn_label.setStyleSheet("color: #ff7f0e;")
        self.conn_label.setToolTip(msg)
        self._log(f"[ERROR] {msg}")

    def _on_console_line(self, text: str):
        """Forward console text to the RE Console widget and inject diagnostic hints."""
        self.re_console.append(text)
        self.experiments_tab.write_console_log(text)
        # Detect the most common mis-configuration: start-re-manager not on PATH
        # because conda_env / conda_path are not set in Connection Settings.
        if "start-re-manager" in text and "not found" in text:
            self.re_console.append(
                "[EasyBluesky] ⚠ start-re-manager not found on the remote host.\n"
                "  → Open File → Connection Settings and set:\n"
                "      Conda Environment  (e.g. easy-bluesky)\n"
                "      Conda Path         (e.g. ~/anaconda3 or ~/miniconda3)\n"
                "  Then click ‘Restart RE Manager’ to try again.\n"
            )

    def _on_plans_updated(self, plans):
        self.plan_builder.update_plans(plans)
        # Where/when each plan was uploaded (answered by get_plan_origins in the RE worker).
        self.worker.request_plan_origins()

    def _on_plan_origins(self, origins: dict):
        from .plans_manager import get_catalog
        cat = get_catalog()
        if cat is not None:
            cat.set_origins(origins)
        self.devices_plans_tab.refresh_plan_origins()

    def _on_devices_updated(self, devices):
        self.plan_builder.update_devices(devices)

    def _on_env_opened_schedule_reupload(self, from_closed: bool):
        if from_closed:
            self._reupload_after_open = True

    def _settings_pv_map(self) -> dict:
        """PV names of the Devices list for the Beamline Settings PV picker (live map, else the
        copy saved on disk by the worker)."""
        pv_map = getattr(self.devices_plans_tab, "_active_epics_map", None) or {}
        if not pv_map:
            try:
                pv_map = self.worker._load_pv_names_cache() or {}
            except Exception:
                pv_map = {}
        return pv_map

    def _settings_busy_reason(self) -> str:
        """Non-empty text = restoring beamline settings must not start now."""
        et = self.experiments_tab
        if et._re_state in ("running", "paused") or et._manager_state in (
                "executing_queue", "executing_plan", "starting_queue", "executing_task",
            "starting_task"):
            return ("A plan or the queue is running (or paused).  Wait until it has finished, or stop "
                    "it, before restoring beamline settings.")
        return ""

    def _on_pv_names_ready_reupload(self, _pv_map: dict):
        self.worker.request_plan_origins()
        if self._reupload_after_open:
            self._reupload_after_open = False
            self.plan_builder.reupload_local_plans()

    def _on_pv_names_error_reupload(self, msg: str):
        _m = msg.lower()
        if "must be in idle" in _m or "executing_task" in _m or "executing task" in _m:
            return  # transient race with sim poll — on_pv_names_error will retry
        if self._reupload_after_open:
            self._reupload_after_open = False
            self.plan_builder.reupload_local_plans()

    # ── RE control action handlers ─────────────────────────────────────────────

    def _ts(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    # ── Tab detach / reattach ───────────────────────────────────────────────

    def _on_tab_changed(self, index: int) -> None:
        active = self.tabs.widget(index) is self.devices_plans_tab
        self.devices_plans_tab.set_tab_active(active)

    def _on_tab_context_menu(self, pos):
        idx = self.tabs.tabBar().tabAt(pos)
        if idx < 0:
            return
        widget = self.tabs.widget(idx)
        menu = QMenu(self)
        if widget in self._detached_tabs:
            act = menu.addAction("Bring to front")
            act.triggered.connect(lambda: self._detached_tabs[widget][0].raise_())
        else:
            act = menu.addAction("Detach to window")
            act.triggered.connect(lambda: self._detach_tab(self.tabs.indexOf(widget)))
        menu.exec(self.tabs.tabBar().mapToGlobal(pos))

    def _detach_tab(self, index: int):
        if index < 0 or index >= self.tabs.count():
            return
        widget = self.tabs.widget(index)
        title  = self.tabs.tabText(index)
        self.tabs.removeTab(index)

        win = QMainWindow(flags=Qt.WindowType.Window)
        # Strip leading emoji/spaces for the window title bar
        clean = title.lstrip("🧪⚙🔧🔬🔭📊🗄🖥  ").strip()
        win.setWindowTitle(clean)
        win.resize(900, 650)

        tb = QToolBar("Controls", win)
        tb.setMovable(False)
        tb.setFloatable(False)
        from qtpy.QtGui import QAction
        act = QAction("↩  Re-attach to main window", win)
        act.triggered.connect(lambda: self._reattach_tab(widget))
        tb.addAction(act)
        win.addToolBar(tb)

        win.setCentralWidget(widget)
        widget.show()

        self._detached_tabs[widget] = (win, index, title)

        def _on_win_close(event):
            self._reattach_tab(widget)
            event.accept()
        win.closeEvent = _on_win_close

        win.show()

    def _reattach_tab(self, widget):
        if widget not in self._detached_tabs:
            return
        win, _orig_index, title = self._detached_tabs.pop(widget)
        win.takeCentralWidget()  # removes without deleting the widget
        win.hide()
        win.deleteLater()

        # Insert at the position dictated by the original tab order:
        # find the first still-attached widget that originally came after this one.
        insert_at = self.tabs.count()
        if widget in self._tab_order:
            pos = self._tab_order.index(widget)
            for w in self._tab_order[pos + 1:]:
                idx = self.tabs.indexOf(w)
                if idx >= 0:
                    insert_at = idx
                    break

        self.tabs.insertTab(insert_at, widget, title)
        self.tabs.setCurrentIndex(insert_at)

    def _on_start_requested(self):
        if self._locked_out_of_queue_control():
            return
        ready, reason = self.experiments_tab.is_ready_to_run()
        if not ready:
            QMessageBox.warning(self, "Cannot Start Queue", reason)
            return
        # Multi-experiment guard: warn if queue has plans from a different experiment
        active_exp = self.experiments_tab._active_exp_path
        if active_exp:
            queue_items = self.experiments_tab._current_queue_items
            manager_state = self._last_status.get("manager_state", "")
            if manager_state != "executing_queue":
                foreign_items = [
                    it for it in queue_items
                    if (it.get("kwargs") or {}).get("md", {}).get("exp_dir")
                    and not _same_exp_dirs(
                        (it.get("kwargs") or {}).get("md", {}).get("exp_dir"),
                        active_exp,
                    )
                ]
                if foreign_items:
                    other_exp = (foreign_items[0].get("kwargs") or {}).get("md", {}).get("exp_dir", "")
                    other_name = Path(other_exp).name if other_exp else "unknown"
                    msg_box = QMessageBox(self)
                    msg_box.setWindowTitle("Experiment Mismatch")
                    msg_box.setText(
                        f"The queue contains plans from experiment '{other_name}'.\n\n"
                        "Start the queue anyway, or cancel to review?"
                    )
                    btn_start  = msg_box.addButton("Start Anyway", QMessageBox.ButtonRole.AcceptRole)
                    btn_cancel = msg_box.addButton("Cancel",        QMessageBox.ButtonRole.RejectRole)
                    msg_box.setDefaultButton(btn_cancel)
                    msg_box.exec()
                    if msg_box.clickedButton() != btn_start:
                        return
        # Sample guard: queued plans carry the sample they were queued with
        if active_exp:
            manager_state = self._last_status.get("manager_state", "")
            mism = self.experiments_tab.queued_sample_mismatches() if manager_state != "executing_queue" else []
            if mism:
                mb = QMessageBox(self)
                mb.setIcon(QMessageBox.Icon.Warning)
                mb.setWindowTitle("Sample Mismatch")
                mb.setText(self.experiments_tab.format_sample_mismatch(
                    mism, self.experiments_tab._sample_name)
                    + "\n\nThe data will be saved with the sample metadata stored in each plan.")
                b_upd = mb.addButton("Use current sample && Start", QMessageBox.ButtonRole.AcceptRole)
                b_go  = mb.addButton("Start anyway", QMessageBox.ButtonRole.AcceptRole)
                b_no  = mb.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
                mb.setDefaultButton(b_no)
                mb.exec()
                if mb.clickedButton() is b_no or mb.clickedButton() is None:
                    return
                if mb.clickedButton() is b_upd:
                    self.experiments_tab.apply_current_sample_to_queue(mism)
        self.devices_plans_tab.pause_sim_poll()
        # Ensure loop mode matches checkbox state before start
        if not self.experiments_tab._server_loop_active:
            mode_ok, mode_msg = self.worker.queue_mode_set({"loop": False})
            if not mode_ok:
                self._log(f"[{self._ts()}] ⚠ queue_mode_set loop=False failed: {mode_msg}")
        ok, msg = self.worker.queue_start()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Start queue: {msg}")
        if not ok:
            _m = msg.lower()
            if "busy" in _m or "executing_task" in _m or "executing task" in _m:
                self._start_retry_deadline = time.monotonic() + 90.0
                self._start_retry_last_log  = time.monotonic()
                mstate = self.worker.last_manager_state()
                self._log(f"[{self._ts()}]   ↻ RE Manager busy (state: {mstate}) — retrying every 5 s for up to 90 s…")
                QTimer.singleShot(5000, self._retry_start_queue)
            else:
                self.devices_plans_tab.resume_sim_poll()
                QMessageBox.warning(self, "Cannot Start Queue", f"Start queue failed:\n{msg}")
            return
        self._on_queue_start_success()

    def _retry_start_queue(self):
        elapsed = time.monotonic() - (getattr(self, "_start_retry_deadline", time.monotonic()) - 90.0)
        if time.monotonic() > getattr(self, "_start_retry_deadline", 0.0):
            self.devices_plans_tab.resume_sim_poll()
            self._log(f"[{self._ts()}] ✗ Queue start timed out — RE Manager still busy after 90 s")
            QMessageBox.warning(self, "Cannot Start Queue",
                                "RE Manager is still busy after 90 s.\n"
                                "Check the RE Console tab for the current state.")
            return
        if not self.experiments_tab._server_loop_active:
            mode_ok, mode_msg = self.worker.queue_mode_set({"loop": False})
            if not mode_ok:
                self._log(f"[{self._ts()}] ⚠ queue_mode_set loop=False failed: {mode_msg}")
        ok, msg = self.worker.queue_start()
        if not ok:
            _m = msg.lower()
            if "busy" in _m or "executing_task" in _m or "executing task" in _m:
                # Log a status line at most every 10 s to avoid console spam
                since_log = time.monotonic() - getattr(self, "_start_retry_last_log", 0.0)
                if since_log >= 10.0:
                    mstate = self.worker.last_manager_state()
                    self._log(f"[{self._ts()}]   ↻ still waiting for RE Manager (state: {mstate}, {elapsed:.0f}s elapsed)…")
                    self._start_retry_last_log = time.monotonic()
                QTimer.singleShot(5000, self._retry_start_queue)
            else:
                self.devices_plans_tab.resume_sim_poll()
                mstate = self.worker.last_manager_state()
                self._log(f"[{self._ts()}] ✗ Start queue (retry, {elapsed:.0f}s, state: {mstate}): {msg}")
                QMessageBox.warning(self, "Cannot Start Queue", f"Start queue failed:\n{msg}")
            return
        self._log(f"[{self._ts()}] ✓ Start queue succeeded after {elapsed:.0f}s")
        self._on_queue_start_success()

    def _on_queue_start_success(self):
        self.devices_plans_tab.resume_sim_poll()
        history_count = self._last_status.get("items_in_history", 0)
        total_items   = len(self.experiments_tab._current_queue_items)
        self.experiments_tab.on_queue_started(history_count, total_items)

    def _on_pause_requested(self):
        if self._locked_out_of_queue_control():
            return
        ok, msg = self.worker.re_pause()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Pause: {msg}")

    def _on_resume_requested(self):
        if self._locked_out_of_queue_control():
            return
        ok, msg = self.worker.re_resume()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Resume: {msg}")

    def _on_watchdog_pause(self):
        ok, msg = self.worker.re_pause(option="immediate")
        self._log(f"[{self._ts()}] [Watchdog] {'✓' if ok else '✗'} Pause immediate: {msg}")
        if not ok:
            # RE not running (between plans) — stop the queue so next plan doesn't start
            ok2, msg2 = self.worker.queue_stop()
            self._log(f"[{self._ts()}] [Watchdog] {'✓' if ok2 else '✗'} Queue stop: {msg2}")

    def _on_watchdog_resume(self):
        ok, msg = self.worker.re_resume()
        self._log(f"[{self._ts()}] [Watchdog] {'✓' if ok else '✗'} Resume: {msg}")

    def _on_abort_requested(self):
        if self._locked_out_of_queue_control():
            return
        msg_text = "Abort the currently running plan?"
        r = QMessageBox.question(self, "Abort", msg_text)
        if r != QMessageBox.StandardButton.Yes:
            return
        ok, msg = self.worker.re_abort()
        if ok:
            self._log(f"[{self._ts()}] ✓ Abort: {msg}")
            return
        if "not paused" in msg.lower():
            # bluesky-queueserver v0.0.25 requires the RE to be paused before re_abort
            # while the queue is executing — auto-pause immediately then retry.
            self._log(f"[{self._ts()}]   → pausing RE before abort…")
            ok_p, msg_p = self.worker.re_pause(option="immediate")
            self._log(f"[{self._ts()}] {'✓' if ok_p else '✗'} Pause (pre-abort): {msg_p}")
            if ok_p:
                self._abort_deadline = time.monotonic() + 15.0
                QTimer.singleShot(500, self._abort_after_pause)
            else:
                self._log(f"[{self._ts()}] ✗ Abort: could not pause RE — {msg_p}")
        else:
            self._log(f"[{self._ts()}] ✗ Abort: {msg}")

    def _abort_after_pause(self):
        ok, msg = self.worker.re_abort()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Abort: {msg}")
        if not ok and time.monotonic() < getattr(self, "_abort_deadline", 0.0):
            if "not paused" in msg.lower() or "busy" in msg.lower():
                QTimer.singleShot(500, self._abort_after_pause)
            # else: unexpected error — already logged, stop retrying

    def _on_skip_requested(self):
        """Stop current plan cleanly; experiments_tab auto-restarts queue when idle."""
        ok, msg = self.worker.re_stop()
        if ok:
            self._log(f"[{self._ts()}] ✓ Skip: {msg}")
            return
        if "not paused" in msg.lower():
            self._log(f"[{self._ts()}]   → pausing RE before skip…")
            ok_p, msg_p = self.worker.re_pause(option="immediate")
            self._log(f"[{self._ts()}] {'✓' if ok_p else '✗'} Pause (pre-skip): {msg_p}")
            if ok_p:
                self._skip_deadline = time.monotonic() + 15.0
                QTimer.singleShot(500, self._skip_after_pause)
            else:
                self._log(f"[{self._ts()}] ✗ Skip: could not pause RE — {msg_p}")
                self.experiments_tab._skip_requested = False
        else:
            self._log(f"[{self._ts()}] ✗ Skip: {msg}")
            self.experiments_tab._skip_requested = False

    def _skip_after_pause(self):
        ok, msg = self.worker.re_stop()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Skip: {msg}")
        if not ok and time.monotonic() < getattr(self, "_skip_deadline", 0.0):
            if "not paused" in msg.lower() or "busy" in msg.lower():
                QTimer.singleShot(500, self._skip_after_pause)
                return
        if not ok:
            self.experiments_tab._skip_requested = False

    def _on_queue_stop_requested(self):
        """Let current plan finish then stop the queue."""
        ok, msg = self.worker.queue_stop()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Stop Queue: {msg}")

    # ── Auto-start and loop handlers ──────────────────────────────────────────

    def _on_auto_start_toggled(self, enabled: bool) -> None:
        self._auto_start_enabled = enabled
        w = self.experiments_tab.chk_auto_start
        if w.isChecked() != enabled:
            w.blockSignals(True)
            w.setChecked(enabled)
            w.blockSignals(False)


    def _on_queue_for_autostart(self, items: list) -> None:
        n = len(items)
        if (self._auto_start_enabled
                and n > 0
                and self._prev_queue_len == 0
                and self._last_status.get("manager_state", "") != "executing_queue"):
            status = self._last_status
            env_state = status.get("worker_environment_state", "")
            if not env_state:
                env_state = "idle" if status.get("worker_environment_exists") else "closed"
            re_state = status.get("re_state", "idle")
            if re_state in ("", "idle") and env_state not in ("", "closed"):
                self._on_start_requested()
        self._prev_queue_len = n

    def _on_status_for_loop_and_autostart(self, status: dict) -> None:
        self._last_status = status
        queue_running = status.get("manager_state", "") == "executing_queue"

        if queue_running:
            # Detect stuck-loop: executing_queue but queue is empty and nothing running.
            # queueserver v0.0.25 in server-side loop mode stays in this state
            # indefinitely after all pre-populated plans complete.  Stop it automatically.
            queue_empty     = not self.experiments_tab._current_queue_items
            nothing_running = not self.experiments_tab._current_running_item
            if queue_empty and nothing_running:
                self._stuck_loop_count = getattr(self, "_stuck_loop_count", 0) + 1
                if self._stuck_loop_count == 3:
                    self._log(f"[{self._ts()}] ⚠ Queue stuck in server-side loop mode — stopping")
                    self.worker.queue_stop()
                    QTimer.singleShot(1000, self.worker.request_history_fetch)
                    QTimer.singleShot(3000, self.worker.request_history_fetch)
            else:
                self._stuck_loop_count = 0
        else:
            self._stuck_loop_count = 0
            # Clear any server-side loop mode that may have been left by a previous
            # session or an ac3a999-era run.  Called once after connect (flag starts
            # True) and once after each queue run finishes (but not if loop is still active).
            if self._loop_mode_reset_pending and self.worker:
                self._loop_mode_reset_pending = False
                if not self.experiments_tab._server_loop_active:
                    ok, msg = self.worker.queue_mode_set({"loop": False})
                    if not ok:
                        self._log(f"[{self._ts()}] ⚠ Reset server loop mode on idle: {msg}")

        if self._prev_queue_running and not queue_running:
            # Queue just finished — request history fetches so completed plans are
            # logged promptly.  Multiple delayed calls ensure the server has fully
            # committed the last plan's result before we call history_get().
            self._loop_mode_reset_pending = True  # reset loop mode after next idle tick
            if self.worker:
                QTimer.singleShot(500,  self.worker.request_history_fetch)
                QTimer.singleShot(2500, self.worker.request_history_fetch)
                QTimer.singleShot(5000, self.worker.request_history_fetch)

        self._prev_queue_running = queue_running

    def _on_open_env_requested(self):
        ok, msg = self.worker.open_environment()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Open environment: {msg}")

    def _on_close_env_requested(self):
        ok, msg = self.worker.close_environment()
        if ok:
            self._log(f"[{self._ts()}] ✓ Close environment: {msg}")
        elif "foreground task" in msg.lower() or "task execution is in progress" in msg.lower():
            r = QMessageBox.question(
                self, "Plan Running",
                "A plan or task is currently running.\n\n"
                "Abort it and close the environment?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if r == QMessageBox.StandardButton.Yes:
                ab_ok, ab_msg = self.worker.re_abort()
                self._log(f"[{self._ts()}] {'✓' if ab_ok else '✗'} Abort: {ab_msg}")
                if ab_ok:
                    QTimer.singleShot(1500, self._close_env_after_abort)
        else:
            self._log(f"[{self._ts()}] ✗ Close environment: {msg}")

    def _close_env_after_abort(self):
        ok, msg = self.worker.close_environment()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Close environment: {msg}")

    def _on_start_manager_requested(self):
        settings = self._conn_settings
        profile = get_active_profile(settings)
        use_local = profile.get("is_local", False) or is_local_host(settings)
        if use_local:
            ok = self.worker.start_re_manager(profile)
            if ok:
                self._log(
                    f"[{self._ts()}] ✓ RE Manager (profile: {profile['name']}) "
                    f"starting — reconnecting in 5 s…"
                )
                QTimer.singleShot(5000, self._auto_reconnect_mode)
            else:
                self._log(f"[{self._ts()}] ✗ Start RE Manager failed")
        else:
            # Only enforce operator lock when connected to a live RE Manager.
            # If disconnected the RE Manager is not running — no active operator
            # exists, so SSH-starting it should never be blocked.
            if self.worker.rm is not None and not self._operator_lock_claimed:
                other = self._operator_lock_holder.get("host", "another computer")
                QMessageBox.warning(
                    self, "Restart Blocked",
                    f"Restart RE Manager is blocked.\n\n"
                    f"{other} is currently the active operator.\n\n"
                    f"Reconnect and choose 'Take Control' to enable this operation.",
                )
                return
            host = settings["host"]
            self._log(
                f"[{self._ts()}] SSH → restarting RE Manager "
                f"(profile: {profile['name']}) on {host}…"
            )
            threading.Thread(
                target=self._ssh_restart_remote,
                args=(settings,),
                daemon=True,
            ).start()

    def _on_stop_manager_requested(self):
        settings = self._conn_settings
        profile = get_active_profile(settings)
        use_local = profile.get("is_local", False) or is_local_host(settings)
        if use_local:
            self.worker.stop_re_manager()
            self.worker.disconnect()
            self._log(f"[{self._ts()}] RE Manager stopped")
        else:
            if self.worker.rm is not None and not self._operator_lock_claimed:
                other = self._operator_lock_holder.get("host", "another computer")
                QMessageBox.warning(
                    self, "Stop Blocked",
                    f"Stop RE Manager is blocked.\n\n"
                    f"{other} is currently the active operator.\n\n"
                    f"Reconnect and choose 'Take Control' to enable this operation.",
                )
                return
            host = settings["host"]
            self._log(f"[{self._ts()}] SSH → stopping RE Manager on {host}…")
            threading.Thread(
                target=self._ssh_stop_remote,
                args=(settings, profile),
                daemon=True,
            ).start()

    def _ssh_stop_remote(self, settings: dict, profile: dict):
        from .ssh_manager import stop_re_manager
        ok, msg = stop_re_manager(settings, profile)
        try:
            self._thread_log.emit(f"[{self._ts()}] {'✓' if ok else '✗'} {msg}")
            if ok:
                self.worker.disconnect()
        except RuntimeError:
            pass  # window already closed

    def _ssh_restart_remote(self, settings: dict):
        from .ssh_manager import restart_re_manager, wait_for_port
        profile = get_active_profile(settings)
        ok, msg = restart_re_manager(settings, profile)
        ts = self._ts()
        try:
            if not ok:
                self._thread_log.emit(f"[{ts}] ✗ SSH restart failed: {msg}")
                return
            self._thread_log.emit(f"[{ts}] ✓ {msg} — waiting for port to open…")
            ctrl, _, _ = make_zmq_addrs(settings)
            port = int(ctrl.rsplit(":", 1)[-1])
            ready = wait_for_port(settings["host"], port, timeout=30)
            if ready:
                self._thread_log.emit(f"[{self._ts()}] Port {port} open — reconnecting…")
                self._thread_reconnect.emit()
            else:
                self._thread_log.emit(
                    f"[{self._ts()}] ✗ RE Manager did not open port {port} within 30 s"
                )
        except RuntimeError:
            pass  # window already closed

    def _auto_reconnect(self):
        self._log(f"[{self._ts()}] Auto-reconnecting…")
        ctrl, info, doc = make_zmq_addrs(self._conn_settings)
        ok = self.worker.connect(zmq_control=ctrl, zmq_info=info, zmq_doc=doc)
        if ok:
            self.experiments_tab.live_viewer.restart_zmq(doc)
            self._log(f"[{self._ts()}] ✓ Connected")
        else:
            self.re_bar.set_disconnected()
            self._log(f"[{self._ts()}] ✗ Still starting — click Reconnect when ready")

    def _auto_reconnect_mode(self):
        ctrl, info, doc = make_zmq_addrs(self._conn_settings)
        self._log(f"[{self._ts()}] Auto-reconnecting to {ctrl}…")
        ok = self.worker.connect(zmq_control=ctrl, zmq_info=info, zmq_doc=doc)
        if ok:
            self._log(f"[{self._ts()}] ✓ Connected")
            self.experiments_tab.live_viewer.restart_zmq(doc)
        else:
            self.re_bar.set_disconnected()
            self._log(f"[{self._ts()}] ✗ Still starting — click Reconnect when ready")

    def _on_reconnect_requested(self):
        self._log(f"[{self._ts()}] Reconnecting to RE Manager…")
        ctrl, info, doc = make_zmq_addrs(self._conn_settings)
        ok = self.worker.connect(zmq_control=ctrl, zmq_info=info, zmq_doc=doc)
        if ok:
            self.experiments_tab.live_viewer.restart_zmq(doc)
            self._log(f"[{self._ts()}] ✓ Reconnected")
        else:
            self.re_bar.set_disconnected()
            self._log(f"[{self._ts()}] ✗ Reconnect failed — RE Manager may still be starting")

    # ── Sleep / wake detection ─────────────────────────────────────────────────

    def _setup_sleep_wake_detection(self):
        """Detect system sleep/wake via a periodic timer.
        If the timer fires more than 20 s late the system was asleep.
        Works on macOS and Windows without platform-specific dependencies."""
        self._wake_check_time = time.time()
        self._wake_timer = QTimer(self)
        self._wake_timer.setInterval(5_000)
        self._wake_timer.timeout.connect(self._check_for_wake)
        self._wake_timer.start()

    def _check_for_wake(self):
        now = time.time()
        gap = now - self._wake_check_time - 5.0   # excess over expected 5 s interval
        self._wake_check_time = now
        if gap > 20.0:
            self._log(f"[{self._ts()}] System woke from sleep — reconnecting in 5 s…")
            QTimer.singleShot(5_000, self._reconnect_after_wake)

    def _reconnect_after_wake(self):
        if self.worker.rm is not None:
            return   # still connected — nothing to do
        if not self._conn_settings:
            return
        self._auto_reconnect()

    def _on_profile_changed(self, name: str):
        # Block switch if another instance already holds this profile
        if self._guard and not self._guard.try_acquire(name):
            QMessageBox.warning(
                self, "Profile In Use",
                f"Profile '{name}' is already open in another window on this computer."
            )
            # Revert combo to current profile
            current = get_active_profile_name(self._conn_settings)
            profiles = self._conn_settings.get("profiles", [])
            names = [p.get("name", "") for p in profiles]
            self.re_bar.update_profiles(names, current)
            return

        # Reset operator lock state — will be re-checked after connect
        self._operator_lock_claimed = False
        self._operator_lock_holder  = {}

        set_active_profile_name(self._conn_settings, name)
        save_connection(self._conn_settings)
        ctrl, info, doc = make_zmq_addrs(self._conn_settings)
        self._log(f"[{self._ts()}] Switching to profile '{name}' → {ctrl}")
        ok = self.worker.connect(zmq_control=ctrl, zmq_info=info, zmq_doc=doc)
        if ok:
            self._log(f"[{self._ts()}] ✓ Connected to profile '{name}'")
        else:
            self._log(
                f"[{self._ts()}] ✗ Profile '{name}' RE Manager not running at {ctrl}\n"
                f"              not running — click Start RE Mgr to start it"
            )
            self.re_bar.set_disconnected()
        self.experiments_tab.live_viewer.restart_zmq(doc)
        self.mongo_browser.update_settings(self._conn_settings)
        self.settings_tab.update_settings(self._conn_settings)
        self.experiments_tab.update_settings(self._conn_settings)
        self.experiments_tab.set_profile(name)
        self.watchdog_tab.load_for_profile(name)
        self.ai_window.update_profile(profile_slug(name), _ai_settings(self._conn_settings))

    def _on_open_hdf5(self):
        from qtpy.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "Open HDF5 Archive", "", "HDF5 Files (*.h5 *.hdf5)"
        )
        if not path:
            return
        self.hdf5_viewer.load_file(path)
        for i in range(self.tabs.count()):
            if self.tabs.widget(i) is self.hdf5_viewer:
                self.tabs.setCurrentIndex(i)
                break

    def _on_console_diagnose(self):
        settings = self._conn_settings
        profile  = get_active_profile(settings)
        _, info, _ = make_zmq_addrs(settings)
        use_local  = profile.get("is_local", False) or is_local_host(settings)
        self.re_console.append("[EasyBluesky] Running console diagnostics…\n")
        threading.Thread(
            target=self._run_console_diagnostics,
            args=(settings, profile, info, use_local),
            daemon=True,
        ).start()

    def _run_console_diagnostics(self, settings, profile, info_addr, use_local):
        lines = []
        info_port    = profile.get("info_port", 60625)
        profile_name = profile.get("name", "Default")

        if not use_local:
            # SSH: check running process flags, port binding, and log tail
            try:
                from .ssh_manager import _get_client, _instance_files
                _, log_file, _ = _instance_files(profile_name)
                client = _get_client(settings)
                _, stdout, _ = client.exec_command(
                    f"ps -o pid,args -p $(pgrep -f 'start-re-manager') 2>/dev/null || "
                    f"ps aux | grep 'start-re-manager' | grep -v grep",
                    timeout=10,
                )
                proc = stdout.read().decode().strip()
                _, stdout2, _ = client.exec_command(
                    f"ss -tlnp 2>/dev/null | grep ':{info_port}' || "
                    f"netstat -tlnp 2>/dev/null | grep ':{info_port}'",
                    timeout=10,
                )
                port = stdout2.read().decode().strip()
                _, stdout3, _ = client.exec_command(
                    f"tail -n 40 {log_file} 2>/dev/null", timeout=10,
                )
                log_tail = stdout3.read().decode().strip()
                client.close()

                lines.append("[Diagnose] SSH process check:\n")
                lines.append(f"  {proc or '(start-re-manager not found in process list)'}\n")
                lines.append(f"[Diagnose] Port {info_port} on remote:\n")
                lines.append(f"  {port or f'(nothing bound to port {info_port})'}\n")

                if proc and "--zmq-publish-console ON" not in proc:
                    lines.append(
                        "  ✗ --zmq-publish-console ON not found in process args.\n"
                        "    Console output will not be published.\n"
                    )
                elif proc:
                    lines.append("  ✓ --zmq-publish-console ON is present.\n")

                lines.append(f"[Diagnose] RE Manager log — last 40 lines of {log_file}:\n")
                if log_tail:
                    for ln in log_tail.split("\n"):
                        lines.append(f"  {ln}\n")
                else:
                    lines.append(f"  (log file not found or empty)\n")
            except Exception as e:
                lines.append(f"[Diagnose] SSH check failed: {e}\n")

        # ZMQ live test — open environment before clicking Diagnose for best results
        lines.append(f"[Diagnose] ZMQ live test on {info_addr} (6 s):\n")
        zmq_result = self.worker.diagnose_console(info_addr, duration=6.0)
        lines.append(zmq_result)

        self.worker.console_updated.emit("".join(lines))

    def _on_edit_devices(self):
        from .devices_editor import DevicesEditorDialog
        dlg = DevicesEditorDialog(self._conn_settings, self)
        dlg.exec()

    def _on_edit_attribute_files(self):
        """Open the detector attribute (NDAttributes XML) editor."""
        self.devices_plans_tab._open_attribute_editor()

    def _on_download_plans(self):
        """Save the source of every plan in the RE Manager to a local folder."""
        from qtpy.QtWidgets import QFileDialog
        base = QFileDialog.getExistingDirectory(
            self, "Choose a folder for the downloaded plans", str(Path.home()))
        if not base:
            return
        self._plan_download_base = base
        try:
            self.worker.plan_sources_ready.disconnect(self._on_plan_sources_ready)
        except (TypeError, RuntimeError):
            pass
        self.worker.plan_sources_ready.connect(self._on_plan_sources_ready)
        self.statusBar().showMessage("Downloading plans from the RE computer…", 5000)
        self.worker.fetch_plan_sources()

    def _on_plan_sources_ready(self, ok: bool, result):
        try:
            self.worker.plan_sources_ready.disconnect(self._on_plan_sources_ready)
        except (TypeError, RuntimeError):
            pass
        if not ok or not isinstance(result, dict) or "files" not in result:
            errs = "; ".join((result or {}).get("errors", [])) if isinstance(result, dict) else str(result)
            QMessageBox.warning(
                self, "Download Plans",
                "Could not get the plans from the RE Manager.\n\n"
                f"{errs or 'Is the RE environment open? Has the RE Manager been restarted with the latest startup script?'}")
            return
        from datetime import datetime as _dt
        prof = get_active_profile_name(self._conn_settings) or "re"
        target = Path(self._plan_download_base) / f"{profile_slug(prof)}_plans_{_dt.now():%Y%m%d_%H%M%S}"
        try:
            for rel, text in result["files"].items():
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
            lines = [f"Plans downloaded {_dt.now():%Y-%m-%d %H:%M:%S} from profile '{prof}'", ""]

            def _origin(o):
                if not o:
                    return "origin not recorded"
                when = ""
                try:
                    when = _dt.fromtimestamp(float(o.get("time"))).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass
                return (f"uploaded {when} from {o.get('host', '?')} ({o.get('user', '?')}), "
                        f"source {o.get('source', '?')}")

            for name, info in sorted(result["plans"].items()):
                lines.append(f"{name}\n    file:   {info['file']}"
                             + (f"   (RE computer path {info['path']})" if info.get("path") else "")
                             + f"\n    origin: {_origin(info.get('origin'))}")
            if result["missing"]:
                lines += ["", "SOURCE NOT AVAILABLE (uploaded before source archiving was active -",
                          "ask the person/computer below to re-upload or send the file):"]
                for m in result["missing"]:
                    lines.append(f"{m['name']}\n    origin: {_origin(m.get('origin'))}")
            target.mkdir(parents=True, exist_ok=True)
            (target / "MANIFEST.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception as e:
            QMessageBox.warning(self, "Download Plans", f"Could not write the plans: {e}")
            return
        n_files, n_plans, n_missing = len(result["files"]), len(result["plans"]), len(result["missing"])
        msg = (f"Saved {n_plans} plan(s) in {n_files} file(s) to:\n{target}\n\n"
               "MANIFEST.txt lists where each plan came from.")
        if n_missing:
            msg += (f"\n\n{n_missing} plan(s) have no stored source "
                    f"({', '.join(m['name'] for m in result['missing'][:8])}"
                    f"{'…' if n_missing > 8 else ''}). They were uploaded before archiving was active; "
                    "see MANIFEST.txt for who uploaded them.")
        QMessageBox.information(self, "Download Plans", msg)

    def _on_generate_sim_script(self):
        from easy_bluesky.worker import _get_scripts_dir
        scripts_dir  = _get_scripts_dir()
        sim_devices  = scripts_dir / "devices_sim.py"

        # Pick the real hardware devices file as source.  If the active profile
        # already points at devices_sim.py (circular), search other profiles and
        # the local scripts dir for any non-sim devices file first.
        profile       = get_active_profile(self._conn_settings)
        devices_fname = profile.get("devices_file", "devices.py")

        _SIM_NAMES = {"devices_sim.py", "devices_sim"}
        if devices_fname in _SIM_NAMES or not (scripts_dir / devices_fname).exists():
            # Try other profiles
            devices_fname = ""
            for p in self._conn_settings.get("profiles", []):
                fn = p.get("devices_file", "")
                if fn and fn not in _SIM_NAMES and (scripts_dir / fn).exists():
                    devices_fname = fn
                    break
            if not devices_fname:
                # Scan scripts dir for any devices_*.py that isn't the sim file
                for candidate in sorted(scripts_dir.glob("devices_*.py")):
                    if candidate.name not in _SIM_NAMES:
                        devices_fname = candidate.name
                        break

        real_script = scripts_dir / devices_fname if devices_fname else None
        if not real_script or not real_script.exists():
            real_script = scripts_dir / "re_startup_mongo.py"
        if not real_script.exists():
            QMessageBox.warning(self, "Not Found",
                f"No hardware devices file found in:\n{scripts_dir}\n\n"
                "Open 'Edit Devices File' for a real-hardware profile to cache "
                "the remote devices file locally, then try again.")
            return
        try:
            out = generate_sim_script(real_script, sim_devices)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to generate sim devices file:\n{e}")
            return

        msg = (
            f"Simulated devices file written to:\n{out}\n\n"
            f"Review and edit as needed.\n\n"
            f"To use simulation, open Connection Settings and create or edit a profile "
            f"with 'Devices file' set to 'devices_sim.py'."
        )

        settings = self._conn_settings
        profile = get_active_profile(settings)
        if not profile.get("is_local", False) and not is_local_host(settings):
            r = QMessageBox.question(
                self, "Copy to Remote?",
                f"Copy the devices file to the remote RE Manager host?\n\n"
                f"  {settings['host']}:~/.easy_bluesky/scripts/devices_sim.py",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if r == QMessageBox.StandardButton.Yes:
                ok, sftp_msg = self._sftp_upload_sim_script(sim_devices, settings)
                msg += f"\n\n{'✓' if ok else '✗'} {sftp_msg}"

        QMessageBox.information(self, "Sim Devices Generated", msg)

    def _sftp_upload_sim_script(self, local_path, settings: dict) -> tuple:
        try:
            from .ssh_manager import _get_client
            client = _get_client(settings)
            sftp = client.open_sftp()
            remote_path = ".easy_bluesky/scripts/devices_sim.py"
            try:
                sftp.stat(".easy_bluesky/scripts")
            except FileNotFoundError:
                try:
                    sftp.stat(".easy_bluesky")
                except FileNotFoundError:
                    sftp.mkdir(".easy_bluesky")
                sftp.mkdir(".easy_bluesky/scripts")
            sftp.put(str(local_path), remote_path)
            sftp.close()
            client.close()
            return True, f"Copied to {settings['host']}:~/{remote_path}"
        except Exception as e:
            return False, f"SFTP upload failed: {e}"

    # ── registry admin ─────────────────────────────────────────────────────────

    def _on_registry_admin(self):
        from .registry_admin import RegistryAdminWindow
        dlg = RegistryAdminWindow(self._conn_settings, parent=self)
        dlg.exec()

    # ── startup discovery ──────────────────────────────────────────────────────

    def _start_discovery_or_connect(self):
        """Run registry discovery then auto-connect; fall back to direct connect."""
        registry_host = (
            self._conn_settings.get("registry_host", "").strip()
            or self._conn_settings.get("host", "")
        )
        ssh_ready = bool(
            registry_host
            and self._conn_settings.get("ssh_user", "")
            and self._conn_settings.get("ssh_key_path", "")
        )
        if not ssh_ready:
            # No registry configured — connect immediately as before
            self._connect()
            return

        self.status_bar.showMessage(
            f"Discovering instances on {registry_host}…"
        )
        self._discovery = _DiscoveryWorker(self._conn_settings, parent=self)
        self._discovery.done.connect(self._on_discovery_done)
        self._discovery.failed.connect(self._on_discovery_failed)
        self._discovery.start()
        # Start the poll loop now so the UI is live while discovery runs
        poll_thread = threading.Thread(target=self.worker.poll, daemon=True)
        poll_thread.start()

    def _on_discovery_done(self, instances: list):
        if not instances:
            self.status_bar.showMessage("Registry returned no instances.")
            QTimer.singleShot(100, self._do_connect)
            return

        # Merge discovered instances into local profiles
        profiles = self._conn_settings.get("profiles", [])
        profiles, added, updated = merge_into_profiles(profiles, instances)
        self._conn_settings["profiles"] = profiles
        save_connection(self._conn_settings)

        # Update the profile combo
        names  = [p.get("name", "") for p in profiles]
        active = get_active_profile_name(self._conn_settings)
        self.re_bar.update_profiles(names, active)

        running_names = [i["name"] for i in instances if i.get("running")]
        n_run = len(running_names)
        n_tot = len(instances)
        self.status_bar.showMessage(
            f"Registry: {n_tot} instance(s) found, {n_run} running"
            + (f"  |  merged {added} new, {updated} updated" if added or updated else "")
        )

        # Auto-connect if the active profile is running
        active_running = any(
            i["name"] == active and i.get("running") for i in instances
        )
        if active_running:
            QTimer.singleShot(100, self._do_connect)
        else:
            # TCP probe can return false negatives (firewall, transient) so we
            # always attempt to connect; only log if the profile isn't in the
            # registry at all (a genuine misconfiguration worth flagging).
            if active not in [i["name"] for i in instances]:
                self._log(
                    f"[EasyBluesky] Profile '{active}' not found in registry — "
                    f"attempting connect anyway"
                )
            QTimer.singleShot(200, self._do_connect)

    def _on_discovery_failed(self, msg: str):
        self._log(f"[EasyBluesky] Registry discovery failed: {msg}")
        self.status_bar.showMessage("Registry unavailable — connecting directly")
        QTimer.singleShot(100, self._do_connect)

    def _on_connection_settings(self):
        dlg = ConnectionDialog(self)
        if dlg.exec() != ConnectionDialog.DialogCode.Accepted:
            return
        self._conn_settings = dlg.get_settings()
        apply_epics_env(self._conn_settings)
        ctrl, info, doc = make_zmq_addrs(self._conn_settings)
        self.status_bar.showMessage(f"Reconnecting to {self._conn_settings['host']}…")
        ok = self.worker.connect(zmq_control=ctrl, zmq_info=info, zmq_doc=doc)
        if ok:
            self._log(f"[{self._ts()}] ✓ Connected to {self._conn_settings['host']}")
        else:
            self.re_bar.set_disconnected()
            self._log(f"[{self._ts()}] ✗ Connection failed — check host and ports")
        self.experiments_tab.live_viewer.restart_zmq(doc)
        profiles = self._conn_settings.get("profiles", [])
        names = [p.get("name", "") for p in profiles]
        active = get_active_profile_name(self._conn_settings)
        self.re_bar.update_profiles(names, active)
        self.mongo_browser.update_settings(self._conn_settings)
        self.settings_tab.update_settings(self._conn_settings)
        self.experiments_tab.update_settings(self._conn_settings)
        _all_names = [p.get("name", "") for p in self._conn_settings.get("profiles", [])]
        self.watchdog_tab.update_profiles(_all_names)
        self.watchdog_tab.load_for_profile(active)
        self.ai_window.update_profile(profile_slug(active), _ai_settings(self._conn_settings))

    def _on_experiment_changed(self, runs_dir: str):
        self._log(f"[{self._ts()}] ✓ Active experiment changed → {runs_dir}")
        self._refresh_recent_menu()
        exp_dir = str(Path(runs_dir).parent)
        self.mongo_browser.set_active_experiment(exp_dir)

    def _on_mongo_move_requested(self, motor: str, position: float):
        if not self.worker:
            return
        self._pending_mv = {"name": "mv", "args": [motor, position],
                            "kwargs": {}, "item_type": "plan"}
        ok, msg = self.worker.execute_item(self._pending_mv)
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Move {motor} → {position}: {msg}")
        if not ok:
            _m = msg.lower()
            if "busy" in _m or "executing_task" in _m or "executing task" in _m:
                self._mv_retry_deadline = time.monotonic() + 90.0
                mstate = self.worker.last_manager_state()
                self._log(f"[{self._ts()}]   ↻ RE Manager busy (state: {mstate}) — retrying mv every 2 s for up to 90 s…")
                QTimer.singleShot(2000, self._retry_mv)
            else:
                QMessageBox.warning(self, "Move Failed", msg)

    def _on_map_move_2d_requested(self, x_motor: str, x_val: float,
                                   y_motor: str, y_val: float):
        """Execute mv(x_motor, x_val, y_motor, y_val) from a 2D map double-click."""
        if not self.worker:
            return
        item = {"name": "mv",
                "args": [x_motor, x_val, y_motor, y_val],
                "kwargs": {}, "item_type": "plan"}
        ok, msg = self.worker.execute_item(item)
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} "
                  f"Move {x_motor}→{x_val:.6g}, {y_motor}→{y_val:.6g}: {msg}")
        if not ok:
            _m = msg.lower()
            if "busy" in _m or "executing_task" in _m or "executing task" in _m:
                self._pending_mv = item
                self._mv_retry_deadline = time.monotonic() + 90.0
                mstate = self.worker.last_manager_state()
                self._log(f"[{self._ts()}]   ↻ RE Manager busy (state: {mstate}) — retrying for up to 90 s…")
                QTimer.singleShot(2000, self._retry_mv)
            else:
                QMessageBox.warning(self, "Move Failed", msg)

    def _retry_mv(self):
        if not self.worker or not hasattr(self, "_pending_mv"):
            return
        elapsed = time.monotonic() - (self._mv_retry_deadline - 90.0)
        if time.monotonic() > self._mv_retry_deadline:
            self._log(f"[{self._ts()}] ✗ Move timed out — RE Manager still busy after 90 s")
            QMessageBox.warning(self, "Move Failed",
                                "RE Manager is still busy after 90 s.\n"
                                "Check the RE Console tab for the current state.")
            return
        ok, msg = self.worker.execute_item(self._pending_mv)
        mstate = self.worker.last_manager_state()
        self._log(f"[{self._ts()}] {'✓' if ok else '✗'} Move retry ({elapsed:.0f}s, state: {mstate}): {msg}")
        if not ok:
            _m = msg.lower()
            if "busy" in _m or "executing_task" in _m or "executing task" in _m:
                QTimer.singleShot(2000, self._retry_mv)
            else:
                QMessageBox.warning(self, "Move Failed", msg)

    def closeEvent(self, event):
        # Hide any detached tab windows before teardown
        for widget, (win, _idx, _title) in list(self._detached_tabs.items()):
            win.hide()
            win.setCentralWidget(QWidget())
            win.deleteLater()
        self._detached_tabs.clear()
        self.devices_plans_tab.close_all_viewers()
        self.experiments_tab.close_detached_windows()
        self.worker.stop()
        profile   = get_active_profile(self._conn_settings)
        use_local = profile.get("is_local", False) or is_local_host(self._conn_settings)
        # Stop RE Manager only if the active profile is local
        if use_local:
            self.worker.stop_re_manager()
        # Remove our client heartbeat file
        if not use_local and self._clients_ssh_profile:
            try:
                from .ssh_manager import unregister_client
                unregister_client(self._conn_settings, self._clients_ssh_profile,
                                  self._my_hostname)
            except Exception:
                pass
        # Release the remote operator lock if we hold it
        if self._operator_lock_claimed and not use_local:
            try:
                from .ssh_manager import release_operator_lock
                release_operator_lock(self._conn_settings, profile)
            except Exception:
                pass
            self._operator_lock_claimed = False
        # Release local profile lock
        if self._guard:
            self._guard.release()
        self.worker_thread.quit()
        self.worker_thread.wait(2000)
        event.accept()


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    # Suppress paramiko's internal transport-thread tracebacks (banner/connection
    # reset errors are caught by our callers; the raw traceback on stderr is noise).
    import logging as _logging
    _logging.getLogger("paramiko.transport").setLevel(_logging.CRITICAL)

    app = QApplication(sys.argv)
    app.setApplicationName("EasyBluesky")
    app.setStyle("Fusion")
    app.setPalette(build_palette(load_saved_theme()))

    # Ensure scripts directory exists
    from .worker import _get_scripts_dir
    _get_scripts_dir()

    settings = load_connection()
    apply_epics_env(settings)   # must run before pyepics initialises libca

    # Auto-create a Local Sim profile on very first run
    if not settings.get("profiles"):
        _create_first_run_profile(settings)
        save_connection(settings)

    # Remove deleted profiles older than 30 days
    purge_old_deleted(settings)

    # Show profile picker
    guard = SingleInstanceGuard()
    picker = ProfilePickerDialog(settings, guard)
    if picker.exec() != QDialog.DialogCode.Accepted or not picker.selected_profile:
        sys.exit(0)

    selected = picker.selected_profile
    set_active_profile_name(settings, selected["name"])
    save_connection(settings)

    win = MainWindow(guard=guard)
    win.show()

    # Auto-start RE Manager for local profiles
    if selected.get("is_local", False):
        QTimer.singleShot(800, win._on_start_manager_requested)

    # Fallback: if _on_connected fires and sets the flag first this is a no-op;
    # if the app starts disconnected, this ensures the dialog still appears.
    QTimer.singleShot(5000, win._startup_experiment_fallback)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
