# EasyBluesky: A Graphical Interface for Bluesky-based Beamline Control at Synchrotron Facilities

**Jiajun Tian and Mrinal Bera**

*NSF's ChemMatCARS, Pritzker School of Molecular Engineering, University of Chicago, IL-60439, USA*

---

## Abstract

The Bluesky ecosystem provides a powerful framework for data acquisition at synchrotron
beamlines, but operating it requires Python and command-line skills that many beamline
scientists and most users do not have. We present EasyBluesky, an open-source desktop
application that exposes the Bluesky queue-server through a graphical interface and
manages the workflow around it: SSH-based start-up of the remote RunEngine Manager,
device monitoring, plan composition with a Scratch-style block editor, queue control, live
one- and two-dimensional visualisation with peak statistics, curve fitting and data
browsing. A simulation mode generated from the real hardware description allows plans to
be tested before beam time. Every plan is stamped with experiment, sample and proposal
metadata at queue time; scan numbers stay unique across loop cycles, aborted plans and
several clients; and a baseline stream records the position of every positioner for each
scan. A self-describing HDF5 export with an offline viewer carries the data to the
experimenter's own computer. For shared beamlines, operator locking and client visibility
make concurrent use safe. Device-specific viewers for area detectors and multi-channel
analysers show how the application is extended. EasyBluesky is written in Python with
PyQt6 or PySide6 and is freely available at https://github.com/nayanbera/easy-bluesky
[**confirm licence: BSD-3-Clause in the repository, GPL-3.0-or-later in the earlier draft**].

**Keywords:** beamline control, data acquisition, Bluesky, graphical user interface,
Python, queue-server, synchrotron, EPICS

---

## 1. Introduction

The Bluesky ecosystem (Allan *et al.*, 2019) has become a community standard for
synchrotron data acquisition. Its run engine orchestrates hardware through ophyd device
abstractions (Brookhaven National Laboratory, 2014) and records provenance-rich metadata
in a streaming data model, and the bluesky-queueserver (Caswell *et al.*, 2021) exposes the
run engine over a ZMQ network interface so that it can be controlled from any machine on
the network.

Adopting Bluesky and operating it day to day nevertheless demands skills that most people
at a beamline lack, and the two main groups lack them for different reasons. **Beamline
scientists** know the instrument but must translate that knowledge into software: every
motor, scaler and detector described as an ophyd device, scan procedures written as Python
generator plans with correct staging and cleanup, and the queue-server deployed, started on
the right host and restarted after every change. **Beamline users** are experts in their
samples, not in the hardware; a mistyped argument can move the wrong axis, and a
command-line environment is an obstacle on a short allocation of beam time. They still need
to define scans, queue them for several samples, judge the data as it arrives, and leave with
data unambiguously attributed to the right sample, proposal and safety form.

A further gap, common to both groups, is visualisation. Bluesky concentrates on acquisition;
it offers no integrated way to watch a scan evolve away from an IPython session, to inspect
peak positions while a scan is running, to fit earlier scans, or to browse an experiment's
stored data afterwards. Beamlines therefore assemble separate tools for control, plotting,
browsing and bookkeeping. Existing graphical tools for Bluesky, such as the Bluesky Widgets
library and PyDM-based displays, are typically tied to a facility's configuration
[**related-work check and citations needed**].

EasyBluesky (version [**0.2.0 in the earlier draft; 0.1.2 in `pyproject.toml`**]) provides the
whole chain in one package that an end user can install and point at any queue-server over
SSH. For beamline scientists it manages the RunEngine Manager lifecycle without a terminal,
uploads device and plan files, generates a simulated copy of the hardware, and records
metadata consistently. For users it offers form- and block-based plan definition, a live
device monitor, safeguards against mis-filed data, and one interface for acquisition,
visualisation, analysis and export. It was developed at the ASWAXS beamline
[*your beamline details*] and is available for adoption elsewhere.

---

## 2. Software Description

### 2.1 Architecture

EasyBluesky is a client–server system (Fig. 1): all hardware interaction happens on a
beamline computer, and the graphical application runs on the experimenter's workstation.
Four channels connect them: ZMQ for queue-server control, status polling and live
documents; SSH for process lifecycle and log streaming; EPICS Channel Access (CA) for
low-latency device readback directly from the control system; and MongoDB for run storage
and browsing. All blocking operations run in worker threads, so the Qt main thread handles
only widget updates.

![Figure 1](figures/fig1_architecture.png)

**Figure 1.** Architecture of the EasyBluesky client–server system. The desktop application
runs on the experimenter's workstation and communicates with the bluesky-queueserver on a
beamline Linux computer through four channels: (i) ZMQ REQ/REP sockets for queue operations
and 1 Hz status polling, plus a ZMQ SUB socket that feeds the Live Viewer with run documents;
(ii) SSH (Paramiko, key pairs only) for lifecycle commands, SFTP upload of the startup
script, helper module, permissions and devices files, and streaming of the RE Manager log;
(iii) EPICS CA subscriptions from the local machine to the control system; (iv) MongoDB,
which holds every run document including the baseline stream and is queried by the MongoDB
Browser and the HDF5 export. For shared beamlines an operator lock and client heartbeat
files are kept on the remote machine.

A background thread polls the queue-server at about 1 Hz and emits typed Qt signals only
when the state changes, so that every interface component updates reactively. Run
documents reach the Live Viewer through a separate subscriber, independent of the poll loop.
SSH uses key-pair authentication only; on each RunEngine Manager restart EasyBluesky
uploads the startup script, its shared helper module and the permission files, so the
remote always runs the current version. EPICS monitoring uses pyepics subscriptions whose
callbacks are coalesced in a short timer, so rapid PV changes cause one repaint.

The startup script registers two RunEngine preprocessors and three subscriptions. The
preprocessors add the *baseline* stream (Section 3.2) and resolve stale scan numbers
(Section 3.2). The subscriptions write every document to MongoDB, keep a per-run JSONL
backup in the experiment directory on the RE machine, and publish documents to the Live
Viewer. The client itself writes no run files; it keeps only a lightweight `plans_log.jsonl`
index of completed runs, and portable copies of the data are made by HDF5 export.

### 2.2 Connection Profiles and Manager Lifecycle

Connection parameters are stored as named profiles in `~/.easy_bluesky/connection.json`:
host, SSH key, conda environment, queue-server ports, devices file and EPICS network
settings. Switching profiles takes one click, and no passwords are stored. A *local*
profile starts the RunEngine Manager as a subprocess on the same machine, and a
*simulation* profile pairs a manager with a generated simulated devices file (Section 3.3).
A startup dialog greys out profiles that are already open in another window.

For a remote profile the restart sequence is: stop the existing process by its PID file,
wait for the ports to be released, upload the startup script, helper module and devices
file, and start `start-re-manager` under `procServ` so that it restarts after a crash. The
RE Manager log is streamed back over SSH into a console widget, giving the same visibility
as a terminal.

---

## 3. Key Features

### 3.1 Queue Management

Queue management shares the Experiments tab with experiment logging (Fig. 2). Plans are
chosen from those registered in the RunEngine environment and configured through
dynamically generated forms. Items can be reordered by drag and drop, edited in place
(keeping their reserved scan number) or removed. Each row summarises the plan on one line
and a tooltip lists every argument and the injected metadata. Below the queue, the **Plans
Log** lists the completed scans of the active experiment with search, re-queuing and HDF5
export, and **RE History** shows the full RunEngine Manager history.

**Auto-start** starts the queue as soon as the first plan is added. The **Loop** control uses
the queue-server's native loop mode, in which the server moves each finished plan to the
back of the queue. Because the server re-queues a plan the moment it finishes, a client that
waits for the last plan to end would see one extra scan start. EasyBluesky therefore counts
started and finished runs from the ZMQ start and stop documents, which arrive without the
delay of the queue history, and switches the loop off as soon as finished, running and
already queued plans add up to the requested number of cycles; the queue then drains without
further re-queuing. A loop interrupted by Stop Queue, Abort or a failed plan resumes with its
count when the queue is restarted. **Skip**, **Stop Queue** and **Ignore Failures** drop the
current plan, halt after the running plan, or continue past a failed plan.

<!-- IMAGE: figures/fig2_experiments.png — assemble from fig2_panels/a_main.png and f_esaf.png -->

**Figure 2.** The Experiments tab. *(a)* Main window: the RE control bar (RunEngine state,
environment, profile, connected-clients and operator-lock chips), the active experiment and
history sub-tabs (left), the queue with its controls and the RE console (centre), and the
Live Viewer (right). Each queued plan carries its scan number (#N). *(b)* ESAF picker dialog
(Section 3.5).

### 3.2 Experiment, Scan-number and Data Management

Measurements are organised into named experiments, each a directory holding the plans log,
the description and the RE console log. The directory as seen by the RE machine
(`remote_exp_dir`) is derived by exchanging the profile's local data root for its remote
data root, so that both machines address the same shared folder. The MongoDB Browser
filters automatically to the active experiment using the run UIDs in the plans log, and
supports overlay plotting with automatic detection of common axes.

**Scan numbers.** A scan number is reserved when a plan is queued: `md["scan_num"]` comes
from a counter that advances monotonically, so the queue shows the number a plan will carry
and file names, MongoDB records and the plans log agree. The counter is derived from the
plans log, an in-session counter and a reservation file (`queued_scans.jsonl`) in the shared
experiment folder, so that two clients queuing into one experiment never receive the same
number. A reserved number becomes stale when the queue-server re-queues a looped plan, or
puts an aborted plan back, with the number it has already used. The number is therefore
checked again on the RE machine when the run opens. The startup script records the number of
every run it starts (`scan_nums.jsonl`), and a RunEngine preprocessor compares the
`scan_num` in each `open_run` message with these records; only if a finished run has used it
is it replaced by the next number above all used and reserved numbers. Unused reservations
are never altered, so plans that run in a different order keep their numbers. The
preprocessor acts only on runs queued by EasyBluesky, never raises, and can be disabled with
an environment variable. The same check is available to plan files through a small helper
module, for plans that need the final number before the run opens, for example to name a
detector file. The plans log, the *Now running* banner and the queue take the number a run
actually used from its start document.

**Metadata integrity.** Every plan carries the experiment and remote directories, sample
name and description, ESAF fields, submitting host, scan number and a baseline switch, all
assigned at queue time. Because queued plans execute later, three safeguards prevent
mis-filed data. Re-queuing from any history view replaces the stored paths, host and scan
number with those of the active experiment. Switching experiment while plans are queued asks
whether to move them. Starting the queue warns if queued plans belong to another experiment
or carry a different sample, and offers to apply the current sample, start unchanged, or
cancel.

**Baseline stream.** The RunEngine reads all connected positioners, including nested
components, just after each run opens and again before it closes, and stores them as a
second event stream, `baseline`. The record documents the full instrument configuration,
including motors that are not scanned, and drift during the scan appears as a difference
between the two events. The stream can be switched off per plan or globally; all live
consumers ignore non-primary streams, and the MongoDB Browser shows the values in a
filterable signal-by-(start/end) table.

**Export and offline viewing.** The application deliberately writes no local copy during
acquisition: HDF5 files lack journaling and are vulnerable to interrupted writes and
unreliable network file locking. Experimenters instead export runs on demand to a single
HDF5 file with one group per scan, read from MongoDB or, for profiles without a database,
from the backup run files. The file holds every stream, the complete start and stop
documents, stored peak statistics and per-signal PV, units and data type, plus flat
primary-stream datasets for generic HDF5 tools. The HDF5 Viewer is the MongoDB Browser with
its data source exchanged for such a file, so every function works offline.

### 3.3 Device Monitoring and Simulation

The Devices tab shows all devices of the RunEngine environment as a tree with class, live
value, units and description (Fig. 3). Values come from EPICS CA subscriptions that carry
value and units in one message; descriptions come from each record's `.DESC` field. Motor
devices carry an inline tweak widget (◀ step ▶). Because every subscription costs network
traffic and GUI updates, a **Live PV updates** checkbox closes all subscriptions at once and
re-opens them from the cached PV map, and the same happens automatically when the tab is
hidden; while paused, the tweak buttons refuse to move a motor until a fresh readback has
arrived, so a click can never start from a stale position.

<!-- IMAGE: figures/fig3_devices.png — from fig2_panels/c_devices.png -->

**Figure 3.** The Devices & Plans tab with the device tree, inline tweak widgets, search bar
and the **Live PV updates** checkbox.

*File → Generate Sim Devices* parses the real devices file and writes a `devices_sim.py` with
ophyd `SynAxis` and `SynGauss` surrogates for each motor and detector. A profile pointing at
it runs plans against the synthetic devices through the full Bluesky pipeline, producing run
documents of the same structure as real data, for training and for checking complex
sequences before beam time.

### 3.4 Plan Development

A code editor with syntax highlighting manages local plan directories that are uploaded to
the RunEngine environment; adding one triggers a reload cycle (close, upload, reopen) so new
plans become available without manual steps. The **Blockly Composer** assembles measurement
sequences from Scratch-style blocks without writing Python (Fig. 4). It is built on Google
Blockly [*add reference*], bundled for offline use in an embedded Qt WebEngine view. The
toolbox offers motion, actions (set attribute, stage, trigger and read, sleep, a manual-run
container), scans, loops including a *for each* over motor positions, logic, maths and
variables, a Python category for code that has no block, and a **Run plan** block whose
typed parameter sockets are generated from the plan specification returned by the RunEngine
Manager. A **Statistics** container wraps scan blocks in a `PeakStats` callback and exposes
centroid, centre of mass, maximum, minimum and FWHM, optionally followed by a guarded move,
so a coarse scan can be followed automatically by a finer scan on the fitted peak. The
generated Python plan is shown in the editor and can be edited; the **Add Plan** dialog
uploads it for the session and queues it with the same metadata injection as any plan. A live
validator flags devices that are not loaded or not movable, mismatched variables and
unplugged required parameters.

<!-- IMAGE: figures/fig4_plan_authoring.png — from fig2_panels/d_code_editor.png and e_blockly.png -->

**Figure 4.** Plan authoring. *(a)* Code editor with the Plan Files manager. *(b)* Blockly
Composer with a sequence of scan, loop and Statistics blocks; the generated Python is shown
in the editor.

### 3.5 ESAF Integration

Where beam time is issued through structured proposal and safety systems, transcribing
metadata by hand costs effort and invites errors. EasyBluesky reads Experiment Safety
Assessment Form (ESAF) records through a bundled FastAPI server (MongoDB or SQLite backend),
local PDF parsing, or manual entry (Fig. 2b). Selecting an ESAF creates the experiment
folder in a standard hierarchy and registers PI, proposal title, ESAF identifier, users and
institution, which are injected into the `md` of every plan and so appear in MongoDB, the
backup files and HDF5 exports. The ESAF format is specific to the Advanced Photon Source,
but the pattern, a form-based picker feeding a folder hierarchy and metadata injection,
transfers to any facility with a structured proposal system.

### 3.6 Multi-client Safety

The queue-server protocol does not restrict the number of simultaneous ZMQ clients, so
concurrent operation from, say, a scientist's desktop and a user's laptop risks conflicting
commands. An **operator lock** file on the remote machine is written on connect and read by
every client. A client joining while another host holds it can claim exclusive control, with
an explicit warning that the incumbent is not notified, or continue in observer mode, where
it may view devices, browse data and monitor the scan but cannot issue commands that affect
the hardware. Locks older than four hours are treated as abandoned. A **connected-clients
chip** shows the live client count, green for a sole operator and amber when sharing, with
each client's address on hover. The list combines short-lived heartbeat files written by each
client with the open TCP connections to the queue-server ports seen by `ss -tn`; the two
sources cover clients that are quiet and clients that missed a heartbeat. At start-up these
checks run before the experiment dialog, so users know of any co-operator before choosing a
folder.

The queue-server reports `executing_task` whenever any client calls `function_execute`,
including routine device polling from a second client. EasyBluesky tracks the tasks it
starts itself, and shows an amber **BUSY (ext)** chip, after a short debounce, when the
activity is external; this keeps the Start button from being disabled by sub-second polls
from another client.

### 3.7 Live Visualisation and Analysis

The Live Viewer renders data as run documents arrive over ZMQ, independently of the queue
poll loop (Fig. 5). For 1D scans the scan motor is detected from the `hints` of the start
document, the plot updates at every event, and peak statistics (centroid, FWHM, centre of
mass) with marker lines are recomputed during the scan, so the operator can judge peak
position while it runs. Double-clicking a point on the completed curve offers to move the
motor there (`bps.mv`), which lets a coarse survey be followed by a targeted measurement
without re-entering coordinates. For two-motor scans the viewer switches to a colour-mapped
pixel map with an adjustable histogram look-up table, and double-clicking a pixel moves both
motors. A *Centerline* tool fits a Gaussian profile across a region of interest, for example
to locate a microfluidic channel before a SAXS or WAXS sequence.

The MongoDB Browser and HDF5 Viewer provide interactive fitting built on lmfit (Newville
*et al.*, 2014): five peak models, four step models, four background polynomials and six
minimisers, with multi-peak models and automatic initial guesses. Fit parameters are
remembered per dataset, keyed by run UIDs, stream and axes, and re-opening the dialog
restores and re-runs the fit. First and second derivatives use central differences with
propagated errors, and fit overlays follow the derivative and log-Y transforms.

<!-- IMAGE: figures/fig5_live_data.png — from fig2_panels/ (1D live, g_map2d, curve-fit dialog) -->

**Figure 5.** Live data and analysis. *(a)* Live Viewer in 1D mode during a `rel_scan`, with
centroid (yellow) and centre-of-mass (cyan) markers and peak statistics in the title.
*(b)* 2D map with the histogram look-up table open. *(c)* Curve-fitting dialog with a fitted
peak and the table of parameters and uncertainties.

---

## 4. Extending EasyBluesky with Device Viewers

Detector-specific displays are added as device viewers. The application contains viewers for
EPICS area detectors, multi-channel analysers and X-ray fluorescence spectrum detectors;
they are built in, not loaded at run time, but they follow one convention that another
facility can copy for its own hardware:

1. a *detection function* inspects a device's PV map and class name and decides whether the
   viewer applies (for example, an area detector is recognised by the `cam1:` prefix of its
   signals, and an MCA record by the `R<n>` ROI count PVs of its device);
2. a *window class* implements the display, with its data source in a worker thread so that
   the interface never blocks;
3. a small *settings file* in `~/.easy_bluesky/` stores per-device configuration such as PV
   prefixes, calibration and display choices; and
4. the *Devices tab* adds a context-menu entry and button for matching devices.

Because a viewer works from the PV map that the RunEngine already reports, a new viewer needs
no change to the queue, the metadata or the data path.

The **Area Detector Viewer** (Fig. 6a) streams images from an areaDetector IOC over
PVAccess. A background thread owns the `p4p` client context, the interface thread keeps only
the newest frame, and a display timer renders at most one frame per tick, so a fast detector
never makes the interface lag. It offers acquisition control over Channel Access, logarithmic
scale, colormaps, a bad-pixel mask, reinterpretation of the gap and dead-pixel sentinels of
Dectris detectors, and a draggable ROI synchronised with the detector's hardware ROI plugin,
with live ROI statistics. The **MCA Viewer** (Fig. 6b) displays a spectrum from an EPICS MCA
record with ROI bands from the device's ROI PVs and a linear energy calibration that can be
derived automatically from an Fe-55 source by fitting the Mn Kα and Kβ lines
(5895.0 and 6490.4 eV). Settings for each device are stored in the settings file and restored
on the next session.

<!-- IMAGE: figures/fig6_detector_viewers.png — from fig2_panels/ (AD viewer, h_mca) -->

**Figure 6.** Device viewers. *(a)* Area Detector Viewer with a live Pilatus 300K image, ROI
and ROI statistics. *(b)* MCA Viewer with ROI bands, the Fe-55 calibration panel after
auto-fit, and the HDF-file status panel.

---

## 5. Application at the ASWAXS Beamline

EasyBluesky was developed and is in use at the ASWAXS beamline [*full beamline description*],
which uses a Pilatus 300K area detector (Dectris Ltd) controlled through an ophyd
`EpicsAreaDetector` device. [*Add 2–3 sentences describing a representative experiment, for
example a SAXS or WAXS scan, the number of plans queued and the data volume, and include the
scan data figure here.*] The RunEngine Manager ran on a dedicated Linux workstation and was
controlled from a laptop over the facility network [*latency claim: add a measurement or
remove*].

---

## 6. Conclusions

EasyBluesky gives beamline scientists and users a self-contained graphical interface to the
Bluesky queue-server that requires no Python knowledge to operate. It combines RunEngine
lifecycle management, device monitoring, plan composition, queue control, live visualisation,
analysis and export in one application, and its simulation mode allows preparation and
training without beam time. Data integrity is addressed where graphical operation could
otherwise introduce errors: metadata are stamped on every plan, stale scan numbers are
replaced on the RE machine, mismatched samples and experiments are flagged before the queue
starts, a baseline stream records the instrument state for every scan, and an HDF5 export
with an offline viewer carries annotated data home without touching the acquisition path.
Operator locking and client visibility make shared operation safe, and the device-viewer
convention shows how facility-specific displays can be added.

EasyBluesky is open source and designed for facilities running bluesky-queueserver
[**minimum version to be confirmed**]. It was developed and tested at the ASWAXS beamline at
NSF's ChemMatCARS (Sector 15, Advanced Photon Source) and against simulated environments;
it assumes SSH access to the RE machine and, for the optional features, EPICS and MongoDB.
Source code and installation instructions are at https://github.com/nayanbera/easy-bluesky.

---

## Acknowledgements

[*Funding sources, beamline staff contributions, facility acknowledgement.*]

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

Newville, M., Stensitzki, T., Allen, D. B. & Ingargiola, A. (2014). LMFIT: Non-linear
least-square minimization and curve-fitting for Python. *Zenodo*.
https://doi.org/10.5281/zenodo.11813

<!-- Uncited references kept in easy_bluesky_jsr_draft.md (PyZMQ, Paramiko, pyepics, Qt, qtpy, SciPy)
     are omitted here; cite them in the text and restore them after checking authors and years. -->
