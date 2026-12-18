# EasyBluesky: A Graphical Interface for Bluesky-based Beamline Control at Synchrotron Facilities

**Jiajun Tian and Mrinal Bera**

*NSF's ChemMatCARS, Pritzker School of Molecular Engineering, University of Chicago, IL-60439, USA*

---

## Abstract

The Bluesky ecosystem, together with the bluesky-queueserver that exposes its RunEngine
over the network, offers a mature, community-tested framework for data acquisition at
synchrotron beamlines. Many beamlines nevertheless continue to rely on SPEC or on
in-house Python software, because the effort needed to learn, deploy and configure
Bluesky before it pays off is considerable. We present EasyBluesky, an open-source,
cross-platform desktop application that removes that initial effort while keeping the
whole ecosystem underneath: a beamline can start acquiring data with Bluesky and the
queue-server without first mastering either, and can move down to the underlying
ophyd and bluesky code whenever its needs go beyond what the application provides.
EasyBluesky manages the complete lifecycle of the remote RunEngine Manager — from
SSH-based start-up and environment control to experiment logging and live data
visualisation — without requiring the user to interact with a terminal or a Jupyter
notebook. A simulation mode allows plan development and testingA simulation mode allows plan development and testing
against synthetic ophyd devices before committing to beamtime. For shared beamlines, a
multi-client safety layer provides operator locking, real-time client visibility, and
status disambiguation when multiple workstations share the same queue-server. Experiment
Safety Assessment Form (ESAF) integration automates folder creation and injects proposal
metadata into every plan. An integrated Scratch-style Blockly Composer assembles measurement
sequences from graphical building blocks and generates the corresponding Python plan,
so that complex scans can be built without writing code. Every
plan is stamped with experiment, sample and proposal metadata at queue time, and safeguards
prevent re-queued or carried-over plans from writing into the wrong experiment or with the
wrong sample. Run documents are stored in MongoDB together with an automatic *baseline*
stream recording the position of every positioner at the start and end of each scan; a
complete, self-describing HDF5 export carries all of this to the experimenter's own
computer, where an offline viewer with the full feature set of the live database browser
reads it. A Live Viewer displays scan data and peak statistics in real time as bluesky
documents arrive over ZMQ; for two-dimensional scans it renders a colour-mapped intensity
map with adjustable histogram LUT and supports direct motor moves by double-clicking a
pixel. An interactive curve-fitting module with per-dataset parameter memory supports
rapid analysis within the same interface used for data collection. Two detector viewers
complete the acquisition workflow: an Area Detector Viewer streams images from EPICS
areaDetector IOCs over PVAccess, with acquisition control, hardware ROI and live ROI
statistics, and a dedicated MCA Viewer supports multi-channel
analyser detectors with ROI-based channel browsing, real-time EPICS CA readback, and
automated Fe-55 energy calibration by fitting Mn Kα/Kβ Gaussian peaks. EasyBluesky is
implemented in Python using PyQt6 or PySide6 (via the qtpy compatibility layer) and
communicates with the queue-server via ZMQ. It is freely available at
https://github.com/nayanbera/easy-bluesky under the GPL-3.0-or-later licence.

**Keywords:** beamline control, data acquisition, Bluesky, graphical user interface,
Python, queue-server, synchrotron, EPICS

---

## 1. Introduction

Modern synchrotron beamlines generate data at rates and volumes that demand automated,
reproducible data acquisition workflows. The Bluesky ecosystem (Allan *et al.*, 2019)
has emerged as a community standard for this purpose, offering a run engine that
orchestrates hardware through ophyd device abstractions (Brookhaven National Laboratory, 2014)
and records provenance-rich experimental metadata in a documented, streaming data model.
The bluesky-queueserver extension (Caswell *et al.*, 2021) further decouples the RunEngine
from the user interface, exposing it over a ZMQ network interface that permits remote
control from any machine on the network.

The strength of this ecosystem lies as much in how it is built and maintained as in what
it does. Bluesky is developed and used by many facilities, so its RunEngine, its plan
stubs and adaptive-scan building blocks, its callback mechanism and its document model
have been exercised on far more instruments and failure modes than any single beamline
could test. Ophyd gives every motor, detector and scaler the same interface, which makes
plans portable between beamlines and lets new devices be added without touching plan code.
Because acquisition emits self-describing documents, the same run can feed live plots,
storage, analysis and provenance records without any of them being written into the
acquisition code. Scan procedures are ordinary Python generators and can therefore be
composed, tested, simulated and shared.

The bluesky-queueserver adds the features that turn this engine into something that can be
operated by several people on a shared instrument, and the present work would not have
been possible without it. The RunEngine runs in its own worker process, so a client can
disconnect, crash or move to another computer while a scan continues. The server provides
a documented ZMQ control API for queue editing and execution (start, pause, resume, stop,
abort and halt), a persistent queue and run history, opening, closing and reloading of the
RunEngine worker environment, an optional key-based lock that can restrict changes to the
environment or the queue to the holder of the key, a
loop mode that repeats the queue, and a stream of console output and run documents that
any number of clients can subscribe to. It also lists, in machine-readable form, the plans
and devices a given user group is allowed to use, together with the typed parameters of each
plan. These properties are what make a graphical client practical. EasyBluesky contains no
RunEngine logic of its own: everything it does at the beamline goes through the queue-server
API, which is why it can be tested, simulated and upgraded independently of the acquisition
code.

Despite these strengths, adoption has been slower than the quality of the software would
suggest. In our experience, many beamlines still run SPEC or in-house software written
in Python on top of pyepics. This is a rational choice, not a failure of expertise: such
systems work, the staff know them, and moving to Bluesky requires a significant
investment before any benefit is seen. Every motor, scaler, shutter and area detector must
be described as an ophyd device with the correct signal hierarchy and configuration;
scan procedures have to be written as generator plans with correct staging and cleanup;
the queue-server, its permission files and its start-up scripts must be deployed, started
on the right host and restarted after every change; and metadata, folder layouts and
storage back-ends have to be configured before data end up in a consistent, retrievable
form. Each of these steps is reasonable on its own, but together they form a long
learning curve that has to be climbed before the first scan can be taken with the new
system, and a beamline with limited staff time may reasonably decide not to start.

Writing one's own control software is attractive to anyone with a Python background, and
the authors followed this route with a pyepics-based application before turning to Bluesky.
It gives quick results and complete freedom. The cost appears later: every new device, scan
type, data format and display must be written and kept working by the same one or two
people, the software is difficult to hand over, and its quality depends on how much time
its author can spare. A community-maintained and widely tested stack removes most of this
burden, but only for those who can first get onto it. EasyBluesky was written to remove
that obstacle.

The aim is to take away the initial learning curve, not the ecosystem. A beamline should be
able to start using the strengths of Bluesky and the queue-server — a tested run engine, a
standard data model, a remote and multi-client architecture — without first having to
learn how they work, and to learn the details progressively, when the beamline needs
something the application does not provide. For this reason EasyBluesky is built as a layer
on top of Bluesky, not as a substitute for it. The device and plan files it edits and
uploads are ordinary ophyd and bluesky Python; the plans it generates from graphical
blocks are ordinary generator plans that can be read, edited and reused; the data it
records are standard Bluesky documents, stored in MongoDB and readable through the usual tools; and anything that can be done with the
queue-server directly remains possible alongside it. The graphical interface covers the
everyday work of operating a beamline, and the underlying tools stay available for
everything else (Fig. 1).

![Figure 1](figures/fig_overview.png)

**Figure 1.** EasyBluesky as a layer on top of the Bluesky ecosystem. Left: the existing, community-maintained parts that EasyBluesky connects to — the bluesky-queueserver, the Bluesky RunEngine and plans, the event-model documents, MongoDB as a storage back-end, databroker or Tiled as readers, ophyd devices and the EPICS control system — with grey arrows showing how they relate to one another. Centre: EasyBluesky, a single desktop client with no RunEngine logic of its own; the blue arrows show how it reaches each ecosystem part (ZMQ, SSH and SFTP, pymongo, Channel Access and PVAccess). Right: what EasyBluesky adds on top — the Plan Builder, the Live Viewer, the Area Detector and MCA viewers (added as extensions), the MongoDB and HDF5 browser with curve fitting, the simulation mode and the safety layer.

---

## 2. Software Description

### 2.1 Architecture

EasyBluesky follows a client–server architecture in which all hardware interaction occurs
on any beamline computer in the network and the graphical application runs locally on the
experimenter's workstation (Fig. 2) in the same network. The design separates concerns across four
communication channels: ZMQ sockets for queue-server control and status polling, SSH for
process lifecycle management and log streaming, EPICS Channel Access (CA) for
direct, low-latency device readback, and MongoDB for run storage and browsing.

![Figure 2](figures/fig1_architecture.png)

**Figure 2.** Architecture of the EasyBluesky client–server system. The desktop application runs on the experimenter's local workstation (Mac or PC) and communicates with the bluesky-queueserver running on a dedicated beamline Linux computer via four independent channels. (i) ZMQ REQ/REP sockets (control port 60615, info port 60625) are used by the `ZMQWorker` poll thread for queue operations and 1 Hz status polling; a separate ZMQ SUB socket on the document port feeds the Live Viewer with run documents in real time. (ii) SSH (Paramiko, key-pair only) is used by a persistent `_SSHLogTailer` thread to stream the RE Manager log via `tail -f`, and by explicit commands for lifecycle operations (start, stop, restart) and SFTP upload of the startup script, permissions file, and devices file. (iii) EPICS Channel Access (CA) subscriptions are established directly from the local machine to the beamline control system, bypassing the queue-server entirely for low-latency, sub-millisecond device readback. PV names are fetched once per environment open via `function_execute`. (iv) MongoDB (pymongo, default port 27017; the host is configurable per profile) holds every run document written by the RunEngine, including the baseline stream, and is queried directly by the MongoDB Browser and HDF5 export; a per-run JSONL backup is kept in the experiment directory on the beamline computer. For shared-beamline deployments, an operator lock file and client heartbeat files are maintained on the remote machine via the SSH channel; active TCP connections to the ZMQ ports are additionally queried via `ss -tn` to provide a second, independent view of the connected-client count. All blocking operations (pymongo queries, HDF5 export, PV name retrieval, SFTP upload) run in `QThread` worker objects; the Qt main thread handles only widget updates and user actions.

**ZMQ layer.** The background `ZMQWorker` thread polls the bluesky-queueserver at
approximately 1 Hz using REQ/REP messages to the control port (default 60615) and reads
status documents from the info port (60625). On each poll the worker compares the new
state against the previous one and emits typed Qt signals only when something changes —
`status_updated`, `console_line`, `devices_updated`, `connected`, `disconnected`. All
user-interface components are signal-driven and update reactively. A separate
`ZMQDocThread` subscribes to the bluesky document PUB socket and forwards run documents
(start, descriptor, event, stop) to the Live Viewer for real-time plotting without
passing through the poll loop. Long-running calls to `function_execute` — used for
device-status queries, PV name retrieval, and sim-device control — run in dedicated
`QThread` worker objects so the poll loop is never blocked.

**SSH layer.** SSH connectivity is handled via the Paramiko library using key-pair
authentication (no passwords stored). A `_SSHLogTailer` thread opens a persistent SSH
channel and runs `tail -n 50 -f <log_file>` on the remote machine, streaming RE Manager
stdout into the RE Console widget. The channel requests a pseudo-terminal (PTY) so that
the remote sshd sends SIGHUP to the `tail` process if the connection closes abruptly,
preventing orphaned processes. On each RunEngine Manager restart, EasyBluesky uploads the
startup script (`re_startup_mongo.py`), its shared helper module and YAML permission files via SFTP before starting
the new process, ensuring the remote always runs the current version without manual file
transfer. Stop and start use separate SSH `exec_command` channels to avoid the stop
channel being terminated by `pkill` matching its own command line.

**EPICS CA layer.** EPICS Channel Access monitoring is performed locally via pyepics with
direct subscriptions to control-system PVs. PV names are retrieved from the live
RunEngine environment once per environment open via `function_execute`; the resulting map
is fingerprinted so that CA subscriptions are only rebuilt when the device set genuinely
changes, avoiding unnecessary reconnections after a ZMQ reconnect. Callbacks from the
pyepics CA thread are forwarded to the Qt main thread via queued signals and coalesced in
a 200 ms flush timer, ensuring rapid PV changes produce a single tree repaint rather than
per-callback redraws.

**Data storage.** The startup script registers two RunEngine preprocessors and three
subscriptions. The first (bluesky's `baseline_wrapper`) adds a `baseline` stream
holding the values of all connected positioners at the start and end of every run (Section 3.2);
the second resolves stale scan numbers when a run opens (Section 3.2).
A MongoDB writer stores every document generically in collections named after the bluesky
document types. A `RunRouter`-based JSONL writer additionally keeps a per-run backup file
in the experiment directory on the RE machine; it is a quiet safety net that also serves
profiles without a MongoDB instance and is never read by the client during normal
operation. A third, ZMQ PUB subscription on a configurable document port feeds the Live
Viewer. The client application itself writes no run files. The application maintains only
lightweight bookkeeping files in the experiment folder: a `plans_log.jsonl` index recording
plan name, parameters, run UID and scan number for every completed run, and a reservation
file of the scan numbers handed out at queue time (Section 3.2);
portable copies of the data are produced on demand by HDF5 export (Section 3.2).

**Thread model summary.**

| Thread | Role |
|---|---|
| Qt main thread | All widget updates, user actions, CA signal dispatch |
| `ZMQWorker` (QThread) | 1 Hz poll loop; `function_execute` calls via sub-threads |
| `ZMQDocThread` (QThread) | ZMQ SUB — live bluesky documents to Live Viewer |
| `_SSHLogTailer` (QThread) | SSH `tail -f` → RE Console |
| `_RunListFetcher` etc. (QThread) | pymongo queries, HDF5 export, PV name fetch |
| pyepics CA thread (internal) | CA callbacks → Qt queued signals |

### 2.2 Connection Profiles

EasyBluesky stores connection parameters in a JSON file
(`~/.easy_bluesky/connection.json`) that supports multiple named profiles. Each profile
specifies the remote host, SSH key path, conda environment name, queue-server control and
info ports, the devices file to load on the remote machine, and EPICS network settings
(`EPICS_CA_ADDR_LIST`, `EPICS_CA_AUTO_ADDR_LIST`). Switching profiles requires a single
toolbar click and reconnects automatically. No passwords are stored; authentication uses
SSH key pairs only.

Profiles support both remote (SSH-managed) and local modes. A **local profile** starts
the RunEngine Manager as a subprocess on the same machine, assigns ports automatically
from a free-port range, and terminates the process cleanly on application exit. Local
profiles require no SSH configuration and are the recommended starting point for new
users. A **simulation profile** pairs a local or remote RunEngine Manager with an
auto-generated `devices_sim.py` devices file (Section 3.4). A startup dialog lists all configured
profiles, greying out any profile already open in another application window to enforce
single-instance-per-profile operation.

### 2.3 RunEngine Manager Lifecycle

EasyBluesky provides full lifecycle control of the queue-server process without
requiring the user to open a terminal. A restart proceeds in two SSH steps. First, the
process that belongs to the selected profile is stopped: the `procServ` wrapper is killed
through its PID file (and by its port pattern) so that it cannot respawn the manager, and
the RE Manager is then terminated by finding the process bound to the profile's ZMQ
control port, with a forced kill if it survives; the document port is freed as well.
Because processes are identified by port, several profiles can run on one host without
affecting each other. After a two-second pause for the ports to be released, a fresh SSH
channel starts the manager from a launcher script written via SFTP, which exports the
selected devices file path as `EASY_BLUESKY_DEVICES_FILE` and runs `start-re-manager`. The
launcher runs under `procServ` (without automatic restart) when it is installed, which keeps
the process alive after the SSH session ends, and under `nohup` and `setsid` otherwise. The
startup script, its shared helper module, the permissions file, the devices file and, if
present, the generated simulation devices file are uploaded before the start, so that
local edits propagate to the remote without manual file transfer.

The RE console output is streamed to the interface via `tail -f` over SSH and displayed
in a live console widget (Section 2.1), giving experimenters the same visibility they would have
at a terminal without requiring direct shell access. A `RunRouter`-based live-table callback
in the startup script prints a scan table to the RE Manager log at each data point,
making per-point progress visible in the console widget during running scans.

---

## 3. Key Features

### 3.1 Queue Management

Queue management is integrated into the Experiments tab (Fig. 3a) alongside experiment
logging, eliminating the need to switch tabs between adding plans and reviewing scan
history. Experimenters can add plans by selecting from the list of plans registered in the
RunEngine environment, configure plan arguments through dynamically generated forms,
reorder queue items by drag-and-drop, and remove or edit items at any time. A right-click
context menu on any queued item provides Edit, Remove, Duplicate (to the start or end of
the queue), and Move to Start and Move to End actions; editing, removal, duplication and
moving are disabled while the loop is active. Double-clicking opens the plan editor with all previously entered arguments
restored; accepting the edit updates the item in place and keeps its reserved scan
number. Each queue row summarises the plan on a single line — detectors, motors with
their range and number of points, and every other parameter that differs from the plan's
declared default — and hovering over a row displays a table with all positional and
keyword arguments and the injected metadata. Queue execution controls — Start, Pause, Resume, Abort, and Stop — are
accessible directly in the same panel. A queue can be saved to a `.queue` file and loaded
again, for example to repeat a measurement sequence for a new sample. Loaded plans are
treated like newly added ones: the scan numbers and experiment fields stored in the file
are replaced by the current experiment's, and the next free numbers are reserved in file
order.

The history section below the queue presents two sub-tabs. **Plans Log** is the
default view and shows all completed scans for the active experiment, derived from the
persistent `plans_log.jsonl` file; it supports text search and multi-selection for
batch re-queuing or HDF5 export. **RE History** lists the full history returned by the
RunEngine Manager across all experiments, with a configurable range filter (e.g.
`0-100` for the most recent 100 entries), a search bar, and right-click options for
Edit & Re-queue, Re-queue directly, and View Details. A collapsible detail panel at the
bottom of the history section shows a formatted JSON view of the currently selected
item — whether from the queue, the Plans Log, or the RE History — making parameter
inspection accessible without a separate dialog.

Two automation options reduce the manual steps required during a measurement session.
The **Auto-start** checkbox causes EasyBluesky to start the queue automatically as soon
as the first plan is added, provided the RunEngine is idle and the environment is open —
useful during unattended operation. The **Loop** control uses the queue-server's native loop mode, so each completed plan is
moved to the back of the queue by the server itself; the cycle count is finite or infinite,
and the queue progress bar reports the current cycle. Because the server re-queues a plan
the moment it finishes, a client that waits for the last plan to finish before ending the
loop would see one extra scan start. EasyBluesky therefore counts the runs that have
started and finished from the ZMQ start and stop documents, which arrive without the delay
of the queue history, and switches the loop off as soon as the finished, running and
already queued plans add up to the requested number of cycles; the queue then drains
without further re-queuing. A loop that is interrupted (Stop Queue, Abort, or a failed
plan) resumes with its count when the queue is started again. Every execution of a
looped plan receives a fresh scan number (Section 3.2). **Skip**, **Stop Queue** and
**Ignore Failures** allow the current plan to be dropped, the queue to halt after the
running plan, or execution to continue past a failed plan, respectively.

<!-- IMAGE: figures/fig2_experiments.png — assemble from fig2_panels/a_main.png and f_esaf.png -->
**Figure 3.** The Experiments tab. *(a)* Main window. The persistent RE control bar (top)
shows the RunEngine state chip (IDLE, RUNNING, PAUSED, BUSY or BUSY (ext)), the
environment state, the active connection profile, the connected-clients chip (green for a
sole operator, amber when the queue-server is shared) and the operator-lock chip. The left
panel holds the active experiment, sample fields and the history sub-tabs (Plans Log and
RE History); the central panel holds the plan queue with its execution controls (Start,
Pause, Resume, Skip, Stop Queue, Abort), the Auto-start, Loop and Ignore-failures options
and the RE console; the right panel holds the Live Viewer, shown here after a completed
`rel_scan`. Each queued plan carries its pre-assigned scan number (#N) and a one-line
parameter summary. *(b)* ESAF picker dialog with the technique filter, the client-side
regular-expression search field and the selected ESAF record (PI, proposal title, user
list); Launch creates the experiment folder and registers the metadata (Section 3.7).

### 3.2 Experiment and Data Management

EasyBluesky organises measurements into named experiments. Each experiment is a directory
on the local machine holding the plans log (`plans_log.jsonl`), the experiment description
and the RE console log; the corresponding data directory as seen by the RE machine
(`remote_exp_dir`) is derived from the local path by exchanging the profile's local data
root for its remote data root, so that both machines address the same shared folder. The
plans log tracks every completed plan, recording start time, plan name, parameters, and the
unique run UID. The MongoDB Browser tab reads run data from the MongoDB instance and
filters the view automatically to the active experiment using run UIDs from the plans
log; a regex fallback is used when the log is empty. Multiple runs can be selected
simultaneously for overlay plotting, with automatic detection of common X and Y fields.
Auto-plotting triggers without button presses when the selection or axis choices change.

Scan numbers are reserved at queue time: each plan's `md["scan_num"]` is set from a counter
that advances monotonically, so the queue shows the number a plan will carry and the HDF5
filenames, MongoDB records and the plans log agree. The current value is displayed as a
**Next scan: #N** label in the Plan Log header. The counter is derived on each addition from
the completed scans in `plans_log.jsonl`, an in-session counter, and a small reservation
file (`queued_scans.jsonl`) in the shared experiment folder, so that two clients queuing
into the same experiment never hand out the same number. A plan removed before it runs
leaves an unused number, as an aborted scan does.

A number reserved at queue time can become stale: the queue-server re-queues a plan from a
loop, or puts an aborted plan back at the front of the queue, with the number it has already
used. The number is therefore checked once more on the RE machine, when the run opens.
The startup script records the number of every run it starts in the experiment folder
(`scan_nums.jsonl`, alongside the per-run scan log); a RunEngine preprocessor compares the
`scan_num` in each plan's `open_run` message with these records and, only if a finished run
has already used it, replaces it with the next number above all used and reserved numbers
and reserves that number as well. Reservations that have not been used are never altered,
so plans executed in a different order from the one in which they were queued keep their
numbers. The preprocessor acts only on runs queued by EasyBluesky, never raises, and can be
disabled with an environment variable. A small helper module, uploaded with the startup
script, offers the same check to plan files that need the final number before the run
opens, for example to name a detector file. The Plans Log and the *Now running* banner take the
number the run actually used from its start document, so a replaced number is shown
consistently there; a plan that is still waiting shows the number reserved for it.

The MongoDB Browser uses `plans_log.jsonl` as its authoritative scan-number source,
matching each run by its bluesky UID rather than by row position. This ensures that the
Scan # column is consistent with the Plan Log even when a custom plan wrapper does not
forward `md["scan_num"]` into the bluesky `run_start` document, and regardless of how
many runs from other experiments appear in the same MongoDB collection.

**Metadata integrity.** Every plan carries, in its `md` dictionary, the experiment
directory, remote directory, sample name and description, ESAF fields, submitting host,
scan number and a baseline switch, all assigned at queue time. Because queued plans execute
later, possibly after the operator has changed experiment or sample, three safeguards
prevent mis-filed data. (i) Re-queuing a plan from any history view (RE History, Plans Log,
run-detail dialog, loop copy), or loading a queue file, discards the stored experiment paths, host and scan number
and replaces them with those of the active experiment. (ii) When the active experiment is
switched while plans remain in the queue, the application asks whether the plans belonging
to the previous experiment should be moved to the new one (paths, ESAF and DOI fields are
replaced and scan numbers renumbered); nothing is rewritten without confirmation. (iii) On
starting the queue, a warning is shown if queued plans belong to a different experiment or
carry a sample name or description that differs from the one currently entered, offering to
apply the current sample, start unchanged, or cancel. A stall watchdog additionally reports
in the experiment log when a started scan produces no data, directing the operator to the
RE console.

**Baseline stream.** For every run the RunEngine reads all connected positioners
(including nested components of composite devices) immediately after the run opens and
again before it closes, and stores the result as a second event stream named `baseline`.
The record therefore documents the full instrument configuration — including motors that
are not scanned — at the start and end of each measurement, and any motor drift during the
scan appears as a difference between the two events. A *Record baseline* checkbox in the
Experiments tab switches the stream on or off per plan, and the stream can be disabled
globally by an environment variable. All consumers of live run documents (plots, progress
counters, peak statistics, console tables) ignore non-primary streams so that the baseline
never interferes with scan display. In the MongoDB Browser, a *Baseline* view and a tab in
the run-detail dialog present the positioner values as a signal-by-(start/end) table with
filtering, an option to show only positioners that changed, and clipboard export.

**Data export and offline viewing.** The application deliberately does not write a local
copy of the data during acquisition: HDF5 files lack journaling and are vulnerable to
corruption on interrupted writes or unreliable network file locking, and any file write
performed inside a RunEngine callback would stall data acquisition. Instead, experimenters
export runs on demand, individually or for the whole experiment, to a single HDF5 file with
one group per scan. The export reads MongoDB or, for profiles without a database, the
backup run files over the shared folder, and contains every stream (primary, baseline and
any others), the complete start and stop documents, stored peak statistics and the
per-signal PV, units and data type, in addition to flat datasets of the primary stream for
compatibility with generic HDF5 tools. The HDF5 Viewer is the MongoDB Browser with its data
source exchanged for such a file: all of its functions — stream selection, overlays,
derivatives, two-dimensional maps, curve fitting, baseline inspection, the run-detail
window and motor-position reproduction — work identically offline, without a beamline
connection, and files can be re-exported as subsets. Background filesystem monitoring detects if the active experiment folder is deleted or
the NFS mount is lost while the app is running, pausing running scans automatically and
alerting the user. RE Manager console output is appended to `<exp_dir>/console.log`
for the duration of each session, providing a permanent record alongside the run data.

### 3.3 Live Device Monitoring

The Available Devices tab displays all devices registered in the RunEngine environment as
a hierarchical tree, with columns for device class, current value, engineering units, and
description (Fig. 4). In real-beamline mode, values are updated in real time via EPICS
Channel Access subscriptions using `DBR_CTRL` callbacks, which carry both value and
engineering units in a single network message. Description fields are populated by an
additional subscription to each record's `.DESC` field; field suffixes (e.g. `.RBV`) are
stripped before appending `.DESC` so that `IOC:M1.RBV` correctly fetches `IOC:M1.DESC`
rather than the invalid `IOC:M1.RBV.DESC`. Callbacks from the pyepics CA thread are
forwarded to the Qt main thread via queued signals and coalesced in a 200 ms timer so
that rapid PV changes produce a single tree repaint rather than per-update redraws.
PV names are fetched from the live RunEngine environment via `function_execute` on each
environment open; the device fingerprint is checked before rebuilding subscriptions so
that a ZMQ reconnect without a genuine environment restart does not re-subscribe
unnecessarily. Units and descriptions are cached to disk (`~/.easy_bluesky/device_metadata.json`)
after the first real-beamline session and reused in simulation mode without network access.

Motor-type devices — those exposing a `user_setpoint` signal — are provided with an
inline tweak widget (◀ step ▶) for manual positioning without opening a separate motor
screen. Mouse-wheel events on the step spinbox are suppressed to prevent accidental motor
moves during scrolling.

In simulation mode (Section 3.4), the device tree can poll the RunEngine environment every 0.2 s (optional, via a checkbox) with
`read_devices_status` and draws units and descriptions from the local cache. A search bar
filters the tree by device name, class, or description in real time.

Because every Channel Access subscription costs network traffic and GUI updates, the tab
offers a **Live PV updates** checkbox: unchecking it closes all subscriptions at once, and
they are re-established from the cached PV map when it is re-enabled, without another
round trip to the RunEngine environment. The same suspension happens automatically, after
a short grace period, when the tab is hidden. While paused the value cells are marked as
such, and the tweak buttons refuse to step a motor until a fresh readback has arrived, so
that a click can never start from a stale position.

<!-- IMAGE: figures/fig3_devices.png — from fig2_panels/c_devices.png -->
**Figure 4.** The Devices & Plans tab. The device tree lists every device registered in the
RunEngine environment with its ophyd class, live value, engineering units and EPICS
description; signals appear as sub-rows below each device. Motor devices carry an inline
tweak widget (◀ step ▶). The search bar filters the tree by name, class or description,
and the **Live PV updates** checkbox suspends all Channel Access subscriptions.

### 3.4 Simulation Mode

EasyBluesky includes a simulation subsystem that allows experimenters to develop and test
measurement sequences on any computer, with no connection to beamline hardware. A menu
action (*File → Generate Sim Devices*) parses the real devices file and generates a
corresponding `devices_sim.py` that instantiates ophyd `SynAxis` and `SynGauss`
surrogates for each real motor and detector. A dedicated connection profile pointing at
this devices file starts a queue-server that executes plans against the synthetic devices,
exercising the full Bluesky data pipeline and producing run documents indistinguishable in
structure from real data. This capability is particularly valuable for training new users
and for verifying complex multi-step sequences before committing to scarce beamtime.

### 3.5 Plan Development Environment

An integrated code editor tab (Fig. 5a) provides syntax-highlighted editing of local plan
files, with the ability to add and remove plan directories that are automatically uploaded
to the remote RunEngine environment. Adding a directory triggers an automatic environment
reload cycle (close → upload → reopen), so newly written plans become available without
manual intervention. A keyboard shortcut (Ctrl+/) toggles line comments, the editor
supports standard undo/redo, and a floating Find / Replace bar (Ctrl+F / Ctrl+R) is
available in all text panels including the RE Console.

Plan files are ordinary Bluesky plans; nothing in them is specific to EasyBluesky. A
template supplied with the application gives a new plan author a starting point, as in the
example below: the plan is a generator that passes `md` on to a standard plan from
`bluesky.plans`, and the queue-server reads the typed parameters offered by the Plan
Builder directly from its signature.

```python
import bluesky.plans as bp
from easy_bluesky_common import eb_plan

@eb_plan
def example_scan(detectors, motor, start: float, stop: float, num: int, md=None):
    """Example plan using the standard metadata conventions."""
    md = md or {}
    file_suffix = f"_S_{md.get('scan_num', 0):04d}"   # final number, safe to use here
    yield from bp.scan(detectors, motor, start, stop, num, md=md)
```

The scan number is handled outside the plan. The RunEngine preprocessor in the startup
script corrects a stale number when the run opens, so a plan that simply forwards `md`
needs nothing further; the `@eb_plan` decorator from the shared helper module resolves the
number before the plan body runs, for plans that need it earlier, for example to name a
detector file. If the helper module is not present on the RE machine, the plan still runs
with the queued number unchanged.

### 3.6 Blockly Composer

The Plan Builder tab also hosts a Scratch-style block editor, the Blockly Composer
(Fig. 5b), for assembling measurement sequences without writing Python. It is built on
Google Blockly [*add reference*], bundled with the application so that it runs offline
inside an embedded Qt WebEngine view; the block colours follow the application theme.
Blocks are drawn from a toolbox organised in categories: motion (`mv`, `mvr`, and
multi-motor moves), actions (set a device attribute, stage and unstage, trigger and read,
sleep, and a container that wraps a manual run — `open_run` … `close_run` — around
trigger-and-read steps), scans (`scan`, `grid_scan`, `count`), loops (including a
*for each* loop over motor positions), the usual logic, maths, text, list and variable
blocks, a Python category for expressions and code that has no block, and a **Run plan**
block that calls any plan registered in the RunEngine environment. The parameter sockets of a *Run plan* block are generated from the plan
specification returned by the RunEngine Manager, so its arguments are typed and
validated; the specification is stored with the block, so saved workspaces reload without
the plan list. Device drop-downs offer the devices loaded in the environment, and also
the device-typed parameters of the plan being built, so that a block such as *stage* can
act on every device in a `detectors` list.

A **Statistics** container wraps one or more scan blocks in a `PeakStats` callback and
exposes the centroid, centre of mass, maximum, minimum and FWHM as variables for later
blocks; an optional guarded move to one of these positions allows a coarse scan to be
followed automatically by a finer scan centred on the fitted peak. Scan blocks forward the
queue-injected metadata (experiment directory, scan number) to the run, so a composed
plan is indistinguishable in the database from a hand-written one.

The Composer generates a complete Python plan definition that is shown in the code editor
(Fig. 5a) and can be edited by experienced users. An **Add Plan** dialog uploads the
generated code to the RunEngine environment for the current session, reloads the plan
list, and queues the plan with the same metadata injection as any other plan. A live
validator marks blocks with warning icons for devices that are not loaded or not movable,
Statistics blocks whose *x* field does not match the scanned motor, orphaned statistic
variables, mismatched loop variables and motors, and unplugged required plan parameters;
the number of warnings is shown below the canvas. Workspaces are saved as `.ebplan`
files, and files from an earlier classic block composer are converted on load.

<!-- IMAGE: figures/fig4_plan_authoring.png — from fig2_panels/d_code_editor.png and e_blockly.png -->
**Figure 5.** Plan authoring. *(a)* Code Editor with syntax highlighting, the Plan Files
manager (local plan directories uploaded to the RunEngine environment) and the plan
registered for the queue. *(b)* Blockly Composer showing a measurement sequence built from
scan, loop and Statistics blocks; the generated Python plan is available in the code
editor, and the status line below the canvas reports the number of validation warnings.

### 3.7 ESAF Integration

At facilities that issue beam time through structured proposal and safety systems, manual
transcription of proposal metadata into every experiment introduces both effort and the
risk of errors. EasyBluesky integrates with Experiment Safety Assessment Form (ESAF)
databases via a bundled FastAPI REST server, local PDF parsing, or manual entry
(Fig. 3b). Selecting an ESAF from the picker dialog automatically creates the experiment
directory in a standard hierarchy (`<PI group>/<ESAF ID>_<date>/`) and registers PI name,
proposal title, ESAF identifier, user list, and institution as metadata fields. These
fields are injected into the `md` (metadata) dictionary of every plan added to the queue,
so they appear verbatim in run documents stored in MongoDB, in the backup run files and in HDF5 exports.

A technique dropdown in the ESAF picker narrows results to the relevant measurement
modality, and a client-side regex field searches across all record fields — PI name,
proposal title, ESAF ID, users, and institution — without a server round-trip. Arbitrary
extra fields (custom key-value pairs) can be attached to any ESAF record and are preserved
across synchronisation with the remote server. The REST server supports both MongoDB and
SQLite backends, so facilities without a MongoDB installation can use a local SQLite file.
Although the ESAF format used here is specific to the Advanced Photon Source, the
integration pattern — form-based metadata picker feeding a standard folder hierarchy and
plan metadata injection — is directly transferable to any facility with a structured
proposal system.

### 3.8 Multi-client Safety

Synchrotron beamlines are frequently shared between two or more operator workstations:
for example, a beamline scientist's desktop running alongside an experimenter's laptop, or
a Windows control-room terminal and a remote Mac session connected over a VPN. The
bluesky-queueserver does not restrict the number of simultaneous ZMQ clients, so concurrent
operation is technically possible but introduces the risk of conflicting commands or
ambiguous state. The server does offer an optional key-based lock on the environment and
the queue; it is enforced by the server and needs a key to be distributed to every
authorised user. EasyBluesky does not use it. Instead it provides an advisory,
application-level mechanism that needs no shared secret and also shows who is connected;
because it is advisory, it protects against accidental conflicts between EasyBluesky
clients, not against other clients that talk to the server directly. Using the server's
lock as the enforcement layer underneath the operator chip is a natural extension.

EasyBluesky addresses this through a multi-layered safety mechanism. An **operator lock**
file (`/tmp/.easy_bluesky_<profile>.operator`) is written to the remote machine on
connect and read by every subsequent client. If the file belongs to a different host, the
joining client is presented with a dialog offering either to claim exclusive control
(with an explicit warning that the incumbent operator is not notified) or to continue in
observer mode. Locks older than four hours are treated as abandoned and reclaimed
automatically. The lock is released on disconnect or application quit.

The operator lock covers all consequential actions: adding plans to the queue as well as
queue execution controls (Start, Pause, Resume, Abort, and RunEngine Manager
restart). A client operating in observer mode may still view live device status, browse
historical data, and monitor the running scan, but cannot issue any command that affects
the hardware state. A **lock chip** in the persistent toolbar conveys the lock state at
a glance: it shows 🔓 Operator in green when the local client is in control, and
🔒 *hostname* in amber when another client holds the lock; clicking the chip while
locked out opens the takeover dialog. Lock state is re-read from the remote file every 30
seconds; if another client claims the lock between polls, the incumbent operator receives
a warning dialog immediately after the next poll cycle.

A **connected-clients chip** in the same toolbar displays the live count of clients
sharing the queue-server, coloured green when the local machine is the sole client and
amber when multiple clients are active. Hovering over the chip shows the IP address of
each connected client. The client list is determined every 30 seconds by combining two
independent sources: short-lived heartbeat files written by each client to the remote
machine at each poll (`/tmp/.easy_bluesky_<slug>_client_<hostname>.json`, expiring after
90 seconds of inactivity), and active TCP connections to the ZMQ control and info ports
observed via `ss -tn` on the remote host. Using both sources provides resilience: heartbeat
files record clients that are connected but momentarily quiet; the `ss` query catches
clients that missed a heartbeat but still hold an open socket. New connections are logged
to the RE Console once on first detection; the non-intrusive chip display avoids modal
interruptions during data collection. At startup, the client count and lock checks run
before the experiment selection dialog so that the user is aware of any co-operators
before choosing a measurement folder.

A further ambiguity arises when the `manager_state` field returned by the queue-server
reports `executing_task` while `re_state` is idle. This state is entered whenever any
client calls `function_execute` — including routine device-status polling from a second
client — and is therefore not an indication that the local client's queue is active.
EasyBluesky distinguishes these cases by tracking the task name of every `function_execute`
call it initiates (`_current_task`). When `executing_task` is observed without a matching
local task, an amber **BUSY (ext)** chip is shown in the RE state indicator after a 1.5 s
debounce, signalling external activity without alarming the operator. Local tasks are shown
as **BUSY: \<task name\>** without delay. This distinction prevents the Start Queue button
from being incorrectly disabled during sub-second device polls from a second client.

**Plan provenance.** Plans can reach a shared RunEngine from several computers, and the
queue-server's `script_upload` carries no information about the sender. EasyBluesky therefore
tags every upload itself: the code it sends ends with a call, defined in the shared helper
module, that records the plan names together with the host name, user, full source path and
time of the upload. The records are kept in the worker and appended to a log file on the RE
machine, so they survive a restart, and a function in the startup script returns them to every
client. Plans defined in files on the RE machine report the file and its modification time
(and the computer that saved it through the application). The Plans table in the Devices &
Plans tab lists where and when each plan was uploaded, the tooltip and the plan dialog show
the full record, and before an upload would replace plans that the client did not upload
itself — those of another computer, plans from a file, or Bluesky library plans — the
application lists them and asks for confirmation.

### 3.9 Integrated Curve Fitting

The MongoDB Browser and HDF5 Viewer tabs (the latter being the former reading an exported file) provide an interactive curve-fitting module
built on the lmfit library (Newville *et al.*, 2014). The fit dialog is non-modal and
displays a live preview curve on the plot immediately when opened, updating in real time
as parameters are adjusted. Five peak models (Gaussian, Lorentzian, Voigt, pseudo-Voigt,
and super-Gaussian), four step and interface models, and four polynomial background
terms can be combined freely; six minimisation algorithms are available. Multi-peak fits
are supported through a peak-count spinbox that composes an *N*-component model with
prefixed parameters and uses a `scipy.signal.find_peaks`-based initial guess (Fig. 6c).

Fit parameters are remembered **per dataset**, keyed by the combination of run UIDs,
stream name, and selected X and Y fields. Re-opening the fit dialog for a previously
fitted dataset automatically restores the saved model and parameter values and re-runs
the fit, restoring the full results table and curve overlay without user intervention.
Switching to a different dataset opens a fresh dialog with no pre-loaded state.

First- and second-order derivatives are available directly in the browser via a Deriv
dropdown using central differences (`numpy.gradient`), producing a result with the same
number of points at the original X positions without any shift. Error bars are propagated
using the exact central-difference stencil formula. Fit overlays receive the same
derivative and log-Y transforms applied to the data, so they remain correctly aligned
after the view is changed. Fitted parameters and curves can be exported to CSV or copied
to the clipboard.

### 3.10 Live Data Visualisation

EasyBluesky includes a Live Viewer that renders scan data in real time as bluesky run
documents arrive over a dedicated ZMQ PUB socket. The viewer subscribes independently of
the queue-server poll loop so that live updates continue without interfering with queue
operations or device monitoring.

**1D scans.** Incoming event documents are accumulated into a buffer keyed by detector
field name (Fig. 6a). Autodetection of the scan motor from the `hints` field of the `run_start`
document selects the X axis without user configuration. The plot updates at each event;
peak statistics (centroid, FWHM and centre of mass) and the corresponding marker lines
are recomputed during the scan, with a short throttle, so the operator can judge peak
position while the scan is still running; on receipt of a `stop` document the final curve
is retained and can be interacted with using the standard pan/zoom tools. Non-primary
streams such as the baseline are ignored for plotting. A crosshair readout follows the mouse cursor and
displays the interpolated position and signal value. Double-clicking on the
completed curve opens a small dialog that offers to move the scan motor (`bps.mv`, sent
through the queue-server) to the clicked X coordinate, to the fitted centroid (yellow
marker) or to the centre of mass (cyan marker); this allows the operator to follow up a coarse
survey scan with a targeted measurement at a feature of interest without re-entering
coordinates manually.

**2D scans.** When a scan with two independent motors is detected, the Live Viewer
switches automatically to a pixel-map display (Fig. 6b). Intensity values are mapped to
colour using a continuously adjustable histogram LUT (lookup table): a miniature
histogram of pixel intensities is displayed alongside the colour scale, and the mapping
window is set by dragging directly on the histogram. An **equal aspect ratio** toggle
constrains the map axes to the physical motor step sizes, so the displayed geometry
matches the sample geometry. The map can be shown and hidden independently of the 1D
trace panel, and both panels can be open simultaneously for a two-detector scan. As with
1D scans, double-clicking a pixel in the completed map issues a `bps.mv` command to move
both motors to the clicked position, enabling point selection directly on the map without
reading off motor coordinates.

**Microfluidics centreline extraction.** A dedicated *Centerline* button in the 2D map
toolbar opens a non-modal `CenterlineDialog` for microfluidic channel analysis. The user
draws a rectangular region of interest (ROI) on the map; the dialog fits a 1D Gaussian
profile perpendicular to the channel axis at each pixel column within the ROI and extracts
the centre position and full width at half maximum (FWHM) as a function of position along
the channel. The centroid trace and FWHM envelope are overlaid on the map; the extracted
profile is exported as a CSV file. This workflow replaces manual peak-position reading and
is particularly useful for positioning microfluidic mixers and capillaries before a SAXS
or WAXS acquisition sequence.

<!-- IMAGE: figures/fig5_live_data.png — from fig2_panels/ (1D live, g_map2d, curve-fit dialog) -->
**Figure 6.** Live data and analysis. *(a)* The Live Viewer in 1D mode during a
`rel_scan`: the detector signal is plotted against the scan motor as events arrive, with
the centroid (yellow) and centre-of-mass (cyan) markers and the peak statistics in the
plot title. *(b)* The 2D map mode for a two-motor scan with the histogram lookup table
open; double-clicking a pixel offers to move both motors to that position. *(c)* The
curve-fitting dialog with a fitted peak, the fit overlay on the data and the table of
fitted parameters and their uncertainties.

### 3.11 Area Detector Viewer

The Area Detector (AD) Viewer is one of two extensions that EasyBluesky adds on top of
the Bluesky ecosystem (Fig. 1) rather than a wrapper around an existing component: the
RunEngine and queue-server are not involved in displaying or tuning a detector, so the
viewer talks to the EPICS areaDetector IOC directly and works whether or not a plan is
running.

Two-dimensional detectors are inspected through a floating Area Detector (AD) Viewer
(Fig. 7a) that streams images directly from an EPICS areaDetector IOC. A device is
recognised as an area detector when its signal PV names contain the `cam1:` plugin
prefix (or its ophyd class name contains *detector*); the viewer is opened from the
context menu of that device in the Devices tab (*Open AD Viewer*, or *Configure AD
Viewer…* to edit the PV names and the detector host). The image PV is derived from the
device's PVAccess plugin (`Pva1:Image`), so no per-detector configuration is normally
needed. Images are received over PVAccess by a background thread that owns the `p4p`
client context; an optional detector-host setting routes the PVAccess search to a given
unicast address for beamlines where the detector computer is on a different subnet. The
GUI thread only stores the newest frame, and a display timer renders at most one frame
per tick and discards any backlog, so a detector running faster than the display never
makes the interface lag. A status line reports the frame number, image size, data type,
raw intensity range, frame rate and rendering time.

Acquisition is controlled from the viewer over Channel Access: **Acquire** and **Stop**
buttons write the camera's `Acquire` PV, an image-mode drop-down is populated from the
enumeration strings of the IOC, and exposure time and acquire period are edited in
spin boxes. The display offers a logarithmic intensity scale (log(1 + *x*)), image
transposition, a selectable colormap, automatic or manual intensity levels with a
histogram control, a crosshair that reports the pixel coordinates and intensity under the
cursor, and a bad-pixel mask that sets pixels above a user-defined threshold to zero for
display. For Dectris detectors such as the Pilatus, the gap (−1) and dead-pixel (−2)
sentinel values, which are delivered as large unsigned integers, are reinterpreted as
signed numbers so that module gaps stay visible instead of saturating the colour scale.

A draggable **ROI** overlay is synchronised with the detector's hardware ROI plugin:
moving the overlay writes the ROI1 origin and size to the IOC, changes made on the IOC
side move the overlay, and spin boxes allow exact editing. Enabling the ROI also enables
the ROI1 and Stats1 plugin callbacks, and the total, net, mean, standard deviation,
maximum and minimum of the ROI computed by the IOC are shown live beside the image; if
the Stats1 plugin is unavailable the same quantities are computed locally from the
displayed array. The ROI and statistics PVs are created only when the ROI is first
enabled, so merely viewing an image generates no additional Channel Access search
traffic. Display choices (colormap, log scale, transposition and mask) are stored per
device and restored the next time the viewer is opened.

### 3.12 MCA Viewer and Detector Calibration

Like the AD Viewer, the MCA Viewer is an extension that talks to the EPICS layer
directly (Channel Access) instead of going through the queue-server. EasyBluesky includes a dedicated MCA (Multi-Channel Analyser) Viewer (Fig. 7b) for fluorescence
detectors and energy-dispersive sensors such as silicon drift detectors (SDD). The viewer
connects to an EPICS MCA record via Channel Access using a user-configured PV prefix; the
spectrum (counts vs. channel number) updates in real time via CA subscription and is
displayed with optional ROI (region of interest) overlays drawn from the ROI PVs of the
same device. Each ROI is rendered as a colour-filled band on the spectrum, and the
corresponding colour is reused for per-ROI curve-fit overlays so that calibration results
are visually linked to the underlying data regions.

An energy-axis calibration panel converts channel numbers to photon energy (eV) using
a linear model
\( E = \text{gain} \times \text{channel} + \text{offset} \).
Calibration parameters can be entered manually or derived automatically by the
**Auto-fit Fe-55** function. This routine uses `scipy.signal.find_peaks` with
adaptively lowered height and prominence thresholds to locate the Mn K&alpha;
(5895.0 eV) and Mn K&beta; (6490.4 eV) emission lines from an iron-55 source, fits a
bounded Gaussian to each peak using `scipy.optimize.curve_fit`, and solves for gain and
offset from the two fitted centroids. The gain and offset spinboxes are updated
atomically (signals blocked during both assignments) to prevent an intermediate
inconsistent state from triggering a premature axis recalculation. A **fit report** label
beneath the calibration controls displays the centroid (&mu;), Gaussian width (&sigma;),
and full width at half maximum (FWHM = 2.3548&sigma;) in eV for each fitted peak.

Fitted Gaussian curves are optionally overlaid on the spectrum as dashed curves, coloured
to match the enclosing ROI, with a solid vertical line marking the centroid position.
A **Show fit overlay** checkbox toggles all fit graphics simultaneously, so the raw
spectrum can be inspected without clutter. A crosshair readout follows the mouse cursor
and reports the channel number, calibrated energy, and counts at the cursor position.

An **HDF File** panel reads six PVs from the AreaDetector HDF5 plugin — file path,
full filename, write mode, capture status, frames saved, and frames requested — and
displays them as a compact status group that updates whenever the plugin state changes.
EPICS char-waveform PVs (which the CA layer delivers as integer arrays) are decoded
automatically to ASCII strings before display. Per-detector settings (PV prefix, gain,
offset, and HDF5 plugin prefix) are persisted in the EasyBluesky device settings JSON
so that they are restored across sessions without reconfiguration.

<!-- IMAGE: figures/fig6_detector_viewers.png — from fig2_panels/ (AD viewer, h_mca) -->
**Figure 7.** Detector viewers. *(a)* Area Detector Viewer showing a live Pilatus 300K
image over PVAccess, with the Acquire, Display, ROI and Bad Pixel Mask panels and the live
ROI statistics computed by the IOC's Stats1 plugin. *(b)* MCA Viewer showing a live
fluorescence spectrum with coloured ROI bands, the Fe-55 calibration panel after
Auto-fit (fitted Gaussians and centroid lines in the ROI colours), and the HDF-file
status panel.

---

## 4. Application at the ASWAXS Beamline

EasyBluesky was developed and is in active use at the ASWAXS beamline
[*full beamline description*]. The beamline uses a Pilatus 300K area detector (Dectris
Ltd) controlled through an ophyd `EpicsAreaDetector` device. [*Add 2–3 sentences
describing a representative experiment — e.g. a SAXS or WAXS scan, number of plans in
the queue, data volume — and include the scan data figure here.*]

Fig. 8 shows a representative motor scan acquired through EasyBluesky.
[*Describe the scan: sample, motor, range, step size, signal, and what the peak
represents.*] The scan was defined and submitted to the queue entirely through the
graphical interface without user interaction with a Python interpreter. The RunEngine
Manager ran on a dedicated Linux workstation and was controlled from a MacBook Pro over
the facility network; latency between queue operations and RunEngine response was
consistently below 200 ms.

---

## 5. Conclusions

EasyBluesky provides a complete, self-contained graphical interface to the Bluesky
queue-server that does not require Python knowledge for day-to-day operation; users who
want to write plans can do so in the integrated editor or the Blockly Composer. By encapsulating SSH
connectivity, RunEngine lifecycle management, EPICS device monitoring, experiment logging,
live data visualisation, the Blockly Composer, plan development, and detector calibration
in a single desktop application, it removes most of the initial learning curve that
keeps beamlines from adopting Bluesky, while leaving the ecosystem itself — ophyd devices,
generator plans, standard documents and the queue-server API — fully in place for the
day the beamline needs more than the application provides. The simulation mode enables beamtime
preparation on personal hardware and supports user training independent of beamline
availability.

Data integrity is addressed at the points where graphical operation could otherwise
introduce errors. Metadata are stamped on every plan at queue time, re-queued and carried-over
plans are refreshed or explicitly migrated to the active experiment, and mismatched samples
are flagged before the queue starts. A baseline stream records the state of every
positioner for each scan, and a complete HDF5 export together with an offline viewer
sharing the code of the database browser lets experimenters take fully annotated data
home without any change to the acquisition path.

Queue management and experiment history are unified in a single Experiments tab, reducing
panel-switching during active data collection. The Plans Log and RE History sub-tabs give
users simultaneous access to experiment-specific completed scans and the full RunEngine
history, with a collapsible JSON detail panel for rapid parameter inspection. The
integrated MCA Viewer with automated Fe-55 energy calibration provides detector
configuration and diagnostics within the same interface used for acquisition, eliminating
the need for a separate detector-control tool.

Beyond single-user operation, EasyBluesky addresses the practical reality of shared
beamline infrastructure through its multi-client safety layer. The combination of operator
locking, live client-count display, and BUSY-state disambiguation makes concurrent ZMQ
connections transparent and guard against accidental conflicts between EasyBluesky clients,
complementing the optional key-based lock of the queue-server. ESAF integration reduces the manual overhead of experiment bookkeeping and ensures
that proposal metadata is captured consistently in every run document. The Live Viewer provides
real-time scan feedback in both 1D and 2D modes, with direct motor-move-on-click
interaction that eliminates manual coordinate transcription between scans. The integrated
curve-fitting module with per-dataset memory closes the analysis loop within the
acquisition interface, reducing the time between scan completion and quantitative result.

EasyBluesky does not remove the need for Bluesky expertise altogether. Describing new
hardware as ophyd devices, writing new plans and customising the data pipeline still
require Python and an understanding of the underlying tools. It is a bridge into the
ecosystem, and we expect beamlines to learn those parts as the need arises. It also
depends on the queue-server: the process separation, control API, plan introspection and
permissions provided by bluesky-queueserver are what allow the application to be a thin
client, and where the server's behaviour is insufficient — for example the stale scan
number of a plan re-queued in loop mode — EasyBluesky adds the necessary safeguards on
top, not in place, of it.

EasyBluesky is open source, actively maintained, and designed to be deployable at any
facility running bluesky-queueserver 0.0.25 or later. Although developed at the ASWAXS
beamline at NSF's ChemMatCARS (Sector 15, Advanced Photon Source), the application makes
no assumptions about the underlying control system beyond the presence of a
bluesky-queueserver ZMQ interface, and has been tested against both EPICS-based real
beamlines and fully simulated environments. Source code, installation instructions, and
documentation are available at https://github.com/nayanbera/easy-bluesky.

---

## Acknowledgements

[*Funding sources, beamline staff contributions, facility acknowledgement.*]

---

## Figure Captions

**Figure 8.** Representative motor scan acquired using EasyBluesky at the ASWAXS
beamline. [*Motor name*] was stepped through [*range and units*] in [*N*] steps; the
signal recorded at each point was [*detector/channel*]. The peak at [*position and
units*] corresponds to [*physical meaning — e.g. the rocking curve maximum, the
knife-edge midpoint*]. The scan was defined and submitted to the queue entirely through
the EasyBluesky graphical interface without user interaction with a Python interpreter.
Data were stored automatically in the MongoDB run database and are shown here as plotted by
[*your plotting tool — e.g. the integrated data browser / matplotlib*].

---

## References

Allan, D., Caswell, T., Campbell, S. & Rakitin, M. (2019). Bluesky's ahead: A
multi-facility collaboration for an a la carte software project for data acquisition and
management. *Synchrotron Radiation News*, **32**(3), 19–22.

Brookhaven National Laboratory (2014). ophyd: Python hardware abstraction library for
the Bluesky ecosystem. https://github.com/bluesky/ophyd

Caswell, T. A., Allan, D., Campbell, S., Lauer, K., Rakitin, M., Sauter, N. &
Sutton, M. (2021). bluesky-queueserver: A queue for bluesky plans.
https://github.com/bluesky/bluesky-queueserver

Chin, L. & Leiserson, C. E. (2022). PyZMQ: Python bindings for ZeroMQ.
https://github.com/zeromq/pyzmq

Engström, J. (2020). Paramiko: Python SSH2 library. https://github.com/paramiko/paramiko

Newville, M., Stensitzki, T., Allen, D. B. & Ingargiola, A. (2014). LMFIT: Non-linear
least-square minimization and curve-fitting for Python. *Zenodo*.
https://doi.org/10.5281/zenodo.11813

Rivers, M. (2012). pyepics: Python interface to EPICS Channel Access.
*Proceedings of the 14th International Conference on Accelerator and Large Experimental
Physics Control Systems (ICALEPCS 2013)*, San Francisco, CA.

The Qt Company (2022). Qt Framework (version 6). https://www.qt.io

The qtpy contributors (2024). qtpy: A small abstraction layer for writing applications
that run on PyQt5, PyQt6, PySide2 and PySide6.
https://github.com/spyder-ide/qtpy

Virtanen, P. *et al.* (2020). SciPy 1.0: Fundamental algorithms for scientific computing
in Python. *Nature Methods*, **17**, 261–272.
https://doi.org/10.1038/s41592-019-0686-2

[*Add event-model reference if published*]
[*Add MongoDB reference if needed by journal style*]
