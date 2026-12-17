# EasyBluesky — Claude Context

## Commit rules

- **Never** add `Co-Authored-By:` trailers to commit messages. GitHub parses them as
  co-authorship and lists Claude as a contributor on the project page.

EasyBluesky is a PyQt6 desktop GUI for controlling a Bluesky/ophyd beamline via the
bluesky-queueserver. It targets synchrotron beamlines (current user: ASWAXS beamline,
`Pil300K` Pilatus area detector). The app runs locally on a Mac; the RE Manager runs
remotely on a Linux beamline computer (`chem_epics` user).

## Architecture

```
Mac (local app)                    Linux beamline computer (remote)
─────────────────                  ─────────────────────────────────
easy_bluesky/ (PyQt6 GUI)   SSH    bluesky-queueserver v0.0.25
  main.py          ──────────────→   start-re-manager (procServ-managed)
  worker.py (ZMQ)  ←── ZMQ ──────   ports: ctrl=60615, info=60625
  ssh_manager.py   ──SSH log tail──  log: /tmp/re-manager-<slug>.log
                                     startup: ~/.easy_bluesky/scripts/re_startup_mongo.py
                                     devices: ~/.easy_bluesky/scripts/devices_ASWAXS.py
                                              ~/.easy_bluesky/scripts/devices_sim.py (sim)
```

## Key files

| File | Purpose |
|---|---|
| `easy_bluesky/main.py` | Main window, tab setup, signal wiring |
| `easy_bluesky/worker.py` | `ZMQWorker` — background thread: polls RE Manager status, drains console, emits Qt signals |
| `easy_bluesky/ssh_manager.py` | SSH-based start/stop of remote RE Manager via paramiko |
| `easy_bluesky/queue_manager.py` | Queue list, history list, plan detail panel |
| `easy_bluesky/experiments_tab.py` | Experiment creation, plan log, data browser |
| `easy_bluesky/connection_settings.py` | Profile schema, settings file `~/.easy_bluesky/connection.json` |
| `easy_bluesky/config.py` | Path constants (`EXPERIMENTS_DIR`, `ACTIVE_EXPERIMENT_FILE`, etc.) |
| `easy_bluesky/devices_plans_tab.py` | Available Devices tree + Available Plans panel |
| `easy_bluesky/sim_generator.py` | Parses real devices file → generates `devices_sim.py` |
| `easy_bluesky/scripts/re_startup_mongo.py` | Remote RE Manager startup script — auto-uploaded on every restart |

## Connection settings (local only, never committed)

Stored at `~/.easy_bluesky/connection.json`. Key fields per profile:

```json
{
  "profiles": [{
    "name": "Default",
    "host": "<beamline-host>",
    "ssh_user": "<user>",
    "ssh_key_path": "~/.ssh/id_ed25519",
    "conda_env": "easy-bluesky",
    "conda_path": "~/anaconda3",
    "devices_file": "devices_ASWAXS.py",
    "control_port": 60615,
    "info_port": 60625,
    "procserv_port": 60635,
    "epics_ca_addr_list": "",
    "epics_ca_auto_addr_list": true
  }]
}
```

- **No passwords ever** — SSH key auth only.
- `devices_file` is a bare filename (e.g. `devices_ASWAXS.py`) — resolved relative to
  `~/.easy_bluesky/scripts/` on the remote machine. Absolute paths also work.
- `epics_ca_addr_list` / `epics_ca_auto_addr_list` set `EPICS_CA_ADDR_LIST` /
  `EPICS_CA_AUTO_ADDR_LIST` in the local process before pyepics initialises libca.
  Applied by `apply_epics_env()` in `connection_settings.py` at startup and on
  settings change.

## Remote RE Manager lifecycle

`ssh_manager.restart_re_manager()`:
1. Opens SSH, detects remote `$HOME`, creates `~/.easy_bluesky/scripts/` if needed.
2. SFTPs the local `re_startup_mongo.py` and `user_group_permissions.yaml` from the
   **package** `easy_bluesky/scripts/` to the remote scripts dir (always uploads latest).
3. If `~/.easy_bluesky/scripts/devices_sim.py` exists locally, SFTPs it to remote too
   (auto-syncs without a separate "Copy to Remote?" step).
4. Writes a launcher shell script to `/tmp/_easy_bluesky_<slug>.sh` via SFTP.
   The launcher exports `EASY_BLUESKY_DEVICES_FILE=<devices_file>` before starting
   `start-re-manager`.
5. **Stop** (separate SSH channel): kills by pid file + `pkill -f start-re-manager`.
   The channel may self-terminate (pkill matches the ssh bash process) — that's expected.
6. `time.sleep(2)` between stop and start.
7. **Start** (fresh SSH channel): launches via `procServ` (preferred) or `nohup+setsid`.

## Simulation profile (`devices_sim.py`)

- **Generate**: `File → Generate Sim Devices` parses the active profile's real devices
  file (e.g. `devices_ASWAXS.py`) and writes `~/.easy_bluesky/scripts/devices_sim.py`.
  If the active profile already points at `devices_sim.py` (circular), the generator
  searches other profiles and the scripts directory for a non-sim devices file.
- **Upload**: The generated file is SFTPed to the remote immediately (dialog) and also
  auto-uploaded on every subsequent RE Manager restart.
- **Devices file**: the sim profile's `devices_file` must be `devices_sim.py` (not
  `device_sim.py` — note the `s`).
- **SynGauss caveat**: do **not** use `noise='poisson'` in `SynGauss` calls. Newer
  numpy returns a 1-element array from `random_state.poisson(..., 1)` and `int()` fails.
  The generator omits `noise=` entirely.

## Available Devices tab

`devices_plans_tab.py` — `DevicesPlansTab`:

### Tree columns
`["Device / Signal", "Class", "Value", "Units", "Description", "Tweak"]`

- **Class**: ophyd classname from `devices_allowed()` (e.g. `EpicsMotor`, `SynAxis`).
- **Value / Units**: live CA readback via pyepics DBR_CTRL subscriptions (real mode) or
  polled via `read_devices_status()` every 2 s (sim mode).
- **Description**: EPICS `.DESC` field, fetched by subscribing to `{record_base}.DESC`.
  Field suffixes are stripped before appending `.DESC` — e.g. `IOC:M1.RBV` →
  `IOC:M1.DESC`, not `IOC:M1.RBV.DESC`.
- **Tweak**: motor devices (`user_setpoint` signal present) get `[◀][step][▶]` inline
  widget. Mouse-wheel on the step spinbox is disabled.

### EPICS monitoring flow (real mode)
1. `update_devices(devices)` populates group/device rows, then auto-emits
   `fetch_pvnames_requested` → `worker.fetch_device_pvnames()`.
2. `_PVNamesReader` calls `get_device_pvnames()` in the RE environment via
   `function_execute` and emits `pv_names_ready(pv_map)`.
3. `setup_epics_monitors(pv_map)` adds signal sub-rows and starts CA subscriptions.
4. CA callbacks (`value_changed`, `connection_changed`, `desc_changed`) update tree
   cells. Units and descriptions are also cached to
   `~/.easy_bluesky/device_metadata.json` for reuse in sim mode.

### Live PV updates toggle + auto-pause
`DevicesPlansTab` header checkbox **Live PV updates** (shown only when real EPICS PVs exist) plus auto-pause:
- Paused = `_epics_monitor.clear()` (all CA subscriptions + DESC PVs closed → no CA traffic/callbacks/GUI updates);
  resume = `setup()` again from `_active_epics_map` (no `function_execute` round trip), then the 4 s stuck-PV fallback re-arms.
- `_ca_wanted()` = checkbox on **and** `isVisible()`. `showEvent`/`hideEvent` call `_apply_ca_state()` (not the
  `set_tab_active` hook, which only fires on tab switches and only gates sim polling). Manual off suspends at once;
  hidden tab suspends after a 3 s grace (`_auto_pause_timer`) so quick tab flicks don't reconnect everything.
- While paused: Value cells show `⏸ <old value>` (grey) / `⏸ paused`; on resume they become `○ Connecting…` until a fresh
  value arrives. `_on_pv_changed/_connected/_desc_changed` ignore late queued callbacks (`_ca_suspended`).
- **Tweak safety**: ◀/▶ on EPICS motors refuse to step while the device is in `_stale_devs` (filled on suspend,
  cleared by the first fresh readback) — otherwise a click would step from a stale position.
- Not covered: AD/MCA/XRF viewers, PV watchdog and velocity lookups open their own CA connections.

### Sim monitoring flow
Triggered when `pv_map` has zero total PVs (all devices are `ophyd.sim` objects):
1. `setup_epics_monitors` detects sim mode, adds Tweak widgets for `SynAxis` devices,
   starts a 2-second `QTimer`.
2. On each tick, `poll_sim_values_requested` → `worker.read_devices_status()` →
   `_DeviceStatusReader` calls `read_devices_status()` in the RE environment.
3. `update_sim_values(readings)` fills the Value column from the readings dict, and
   populates Units / Description from the cached `device_metadata.json` if available.
4. Tweak buttons emit `set_sim_device_requested(dev_name, value)` →
   `worker.set_sim_device()` → calls `set_sim_device(name, value)` in the RE
   environment via `function_execute` (blocks until `device.set().wait()` completes).

### Search
A search bar above the tree filters device rows by name, class, or description as the
user types. Group headers hide when all their children are filtered out.

### State reset
`update_devices({})` (empty devices — e.g. RE Manager crash) stops the sim timer,
clears CA subscriptions, resets the status label, and disables the Reconnect button.

## `re_startup_mongo.py` functions

Callable via `function_execute` from the app:

| Function | Purpose |
|---|---|
| `get_device_pvnames()` | Returns `{dev_name: {sig_name: pvname}}` for all EPICS signals |
| `read_devices_status()` | Returns `{dev_name: {connected, kind, reading, error}}` — used by sim monitor |
| `set_sim_device(name, value)` | Calls `device.set(value).wait()` on a sim device — used by sim tweak |
| `get_device_pvnames()` | Used to detect sim mode (returns empty dicts for ophyd.sim devices) |

## `re_startup_mongo.py` subscriptions (in order)

1. `suitcase.jsonl` via `RunRouter` — writes JSONL run files
2. `BestEffortCallback` — prints live scan table to stdout/log
3. ZMQ PUB socket on port 60630 — for Live Viewer tab

## Console output (RE console tab)

bluesky-queueserver v0.0.25 does **not** forward worker stdout to ZMQ.
Fix: `_SSHLogTailer` in `worker.py` runs `tail -n 50 -f <log_file>` over SSH and
drains lines into the console widget via a `Queue`. The poll loop drains both ZMQ and
SSH tailer on every tick.

`BestEffortCallback` is subscribed in `re_startup_mongo.py` so live scan tables appear
in the log and therefore in the RE console widget.

## Data flow

- The local app injects `exp_dir` (the active experiment's local path) into every
  plan's `md` kwargs before adding it to the queue.
- `re_startup_mongo._jsonl_factory` reads `doc["exp_dir"]` from the start document
  and writes run JSONL files into `<exp_dir>/runs/`. This works over NFS/shared
  filesystems. Falls back to `~/.easy_bluesky/data/runs/` on the remote machine
  when the path is inaccessible.
- The experiments tab `update_history` reads the queue server history API, matches
  completed plans to JSONL run files via `_find_run_file_for_entry`, and appends
  entries to `<exp_dir>/plans_log.jsonl`.

## Queue list — move up/down (experiments_tab.py)

▲/▼ buttons (next to Remove), Alt+Up/Alt+Down on the list, and *Move up/down* in the context menu call `_step_selected(±1)`. `_plan_step_moves(uids, selected, delta)` (pure) returns `[(uid, new_index)]`, processed from the leading edge so a selected block moves as a block and items already at the top/bottom stay; each move is a `worker.move_item(uid, index)` (same API as drag-reorder). Disabled while loop mode is active; sets `_needs_renumber`.

## Beamline Settings tab (snapshots of PVs per energy)

`settings_tab.py` (GUI) over `beamline_settings.py` (Qt-free core; dicts/lists only, injectable `backend` and `store`).
- **Data** lives in the profile's own MongoDB database (so per beamline profile, shared by every client): `beamline_settings_pvs`
  (`{"_id":"pv_list","entries":[...],"energy_pv"}`), `beamline_settings` (one doc per snapshot, `pvs` = saved values),
  `beamline_settings_log` (save / restore / edit / delete: who, when, what was written). The same events are also appended to
  `~/.easy_bluesky/beamline_settings_audit.jsonl`.
- **PV list editor**: picks from the Devices PV map (`main._settings_pv_map`: live map, else the worker's saved copy) or a typed PV name;
  each entry has a group and a *restore* flag. The group list is editable per profile and stored in the config doc (`groups`, in restore
  order; defaults Mono, Mirror, Ion chamber / BPM amplifier, Slits, Undulator, Other): **Groups…** (add / rename / delete / reorder;
  deleting moves PVs to 'Other', which always exists) and **New group…** in the editor; a name typed into a row is added too.
  `guess_group` suggests a group from device/signal/PV text. The restore flag (`default_restore`: off for readbacks, status, SET/STOP/HOME/jog/limits).
- **Templates / copying the PV list**: editor *Export…* writes the list (entries, groups, energy PV) as JSON (`format: easy_bluesky_pv_list`) or
  CSV (`group,label,pv,restore`); *Import…* reads either and merges (adds PVs not present) or replaces what is in the editor (stored only on
  *Save*). The tab's *Copy list to profile…* writes the list into another profile's database (`copy_list_to_store`, merge or replace, logged
  as `import_pv_list` there). Core: `export_config / import_config / save_list_file / load_list_file / merge_configs`.
- **Sorting / partial restore**: the snapshot table, the detail table and the editor's available-PV tree sort by clicking a header (Qt sorting with
  `_SortItem`/`_KEY`: energy, time and counts sort numerically, groups by restore order, status puts differences first; the user's sort survives a
  refresh). The editor's chosen-PV table holds widgets, so a header click re-builds it in the new order (`_sort_table`) and that order is what is
  saved. Restoring only some PVs: select rows in the detail table -> *Restore selected PVs…* (`_restore(only=...)`, others listed but unticked);
  the restore dialog also has Select All / None / only-group. The editor keeps the chosen list **ordered by group** (restore order): on open and after
  every add / import / Apply group / New group / Groups… (`_group_sort`, a stable sort, so the order inside a group and new PVs at the end of their
  group are kept); editing a row's group box directly does not move the row until the next such action.
- **Save** = `capture_snapshot` (all PVs read together, energy from the energy PV, editable in the dialog). **Restore** = `plan_restore`
  (compare only) -> `RestoreDialog` (lists every PV that will change, per-row checkbox, explicit confirmation) -> `apply_restore`
  (groups sequentially in `group_order`, PVs of a group in parallel, `caput(wait=True)` then a read-back check; "stop after current
  group"). Blocked while a plan/queue runs (`main._settings_busy_reason`). Snapshots are never interpolated; "Go to energy" only finds
  the nearest one.
- Written directly over Channel Access from the GUI computer (decision: not through the RE Manager).

## Queue Manager — history list

`queue_manager.py` — `QueueManager`:

- **Single-click** on a history item populates `detail_text` via `_on_history_selection` (same as queue list).
- **Double-click** (`_requeue_from_history_dialog`): if plan name is in `self.plans` → opens `PlanDialog` for editing; if not (RE environment closed or plan not allowed) → shows a Yes/No prompt and adds the original item directly via `worker.add_item`.
- **Right-click context menu**: `Edit & Re-queue` (PlanDialog), `Re-queue directly` (`_direct_requeue` — adds original item, no dialog), `View Details` (opens `RunDetailDialog`).
- `RunDetailDialog` has its own Re-queue button that also opens `PlanDialog`.

## MongoDB Browser — notes

`mongo_browser.py` — `MongoDataBrowserTab`:

### Experiment filter
- `set_active_experiment(exp_dir)` is called by `main._on_experiment_changed`. It unchecks "All runs" and calls `_fetch_runs`.
- `_RunListFetcher` query strategy: if `run_uids` (from `plans_log.jsonl`) are non-empty → filter by UID only (no regex, to avoid matching other experiments with the same folder name). Fallback (empty log): `exp_dir` regex on the last two path components.

### Derivative transform
- Bottom bar (below plot, beside crosshair label): `Log Y | ± Errors | Deriv: [— / dy/dx / d²y/dx²]`
- Implemented via `np.gradient` (central differences) — result has the same N points at the same x positions, no shift.
- Applied in `_auto_plot` after normalization and before log transform.
- Error propagation: exact central-difference formula `σ_dy[i] = √(σ[i+1]² + σ[i−1]²) / (x[i+1] − x[i−1])`; 2nd order iterates the formula.
- Fit overlays: raw fit data cached in `_fit_items_cache`; `_auto_plot` clears stale fit items from the plot and redraws from cache with the current log/deriv settings on every replot.

### Peak stats and move dialog
- When a single curve is plotted, `_auto_plot` calls `_compute_peak_stats` (title) and `_compute_peak_values` (numeric cen/com). Yellow (#ffdd00) and cyan (#00ccff) dotted `pg.InfiniteLine` markers are added to the plot and stored in `self._stat_lines`. Values are cached in `self._cen_val` / `self._com_val`.
- Double-click on the plot opens `_ask_move_position(...)` (module-level helper) instead of the old Yes/No `QMessageBox`. The dialog offers Clicked position, CEN (if not None), COM, and Cancel.

## Experiments tab — scan numbering

- **`_next_scan_num_for(exp_path)`** (module-level): reads `max(scan_num)` from both
  `plans_log.jsonl` and `queued_scans.jsonl` fresh on every plan addition, returns
  `max + 1`. No in-memory counter — eliminates drift when multiple clients share the
  same RE Manager. `_base_next_scan_num` is removed.
- **`queued_scans.jsonl`**: written by `_inject_metadata` at queue time with
  `{item_uid, scan_num, name, client_host, queued_at}`. Reservation persists even if
  the plan is later removed from the queue (intentional gap, same as an aborted scan).
- **scan_num injection**: `_inject_metadata` calls `_next_scan_num_for(exp_path)`,
  locks `scan_num` into `md`, then updates the "Next scan:" label. `custom_plans.py`
  reads `md.get("scan_num") or _scan_num_from_log(dir)`.
- **`_load_plan_log`**: reads max scan_num from stored values only — does **not**
  rewrite `plans_log.jsonl` on load. Old experiments with existing scan_nums are fully
  backward-compatible (values read as-is, no renumbering).
- **`_offer_queue_metadata_update` removed**: queue items always run with the submitter's
  metadata. Switching active experiments no longer offers to rewrite queued plans.
- **"Now Running" banner**: `update_running_item` shows **green** for own plans, **amber**
  (`#3a2e00` / `#e8c44a`) when `md.get("client_host") != socket.gethostname()`. Logs
  a one-time console warning per foreign plan UID.
- **`update_history` foreign-experiment warning**: logs a one-time console message when
  a completed history item references a different experiment directory (silently skipped).
- **Start queue guard**: `update_re_status` checks `manager_state == "idle"` in
  addition to `re_state` before enabling `btn_q_start`.
- **directoryChanged NOT connected to `_update_next_scan_label`**: `_load_plan_log` no
  longer rewrites `plans_log.jsonl`, so the old reset loop is gone.
- **`custom_plans.py` is uploaded manually** — never auto-deploy it; the user uploads
  it to the remote machine themselves.

## MongoDB Browser — curve fitting

- **Per-dataset fit memory**: `_saved_fit_states: dict` maps
  `fit_key → {model_name, bg_name, params}`. Key = `(sorted UIDs, stream, x_field,
  sorted y_fields)`. On dialog open with saved state, `QTimer.singleShot(0, _run_fit)`
  auto-runs the fit to restore the full results table and curve overlay.

## Peak stats in 1D viewers (Live Viewer, MongoDB Browser, HDF5 Viewer)

### Vertical marker lines
When exactly one curve is plotted, two dotted `pg.InfiniteLine` markers are drawn:
- **Yellow (#ffdd00)**: centroid (`cen`) — FWHM half-maximum crossing midpoint. Only shown when peak shape is clear enough to compute FWHM.
- **Cyan (#00ccff)**: center of mass (`COM`) — always shown.

Each line has a floating label with the numeric value.

`_compute_peak_values(x, y)` (module-level in `mongo_browser.py` and `hdf5_viewer.py`) returns `(cen_or_None, com)` as floats. `_compute_peak_stats(x, y)` (existing) returns the formatted title string.

State:
- `self._stat_lines: list` — holds the `InfiniteLine` objects; cleared on plot reset/clear or when multiple curves are shown.
- `self._cen_val: float | None` and `self._com_val: float | None` — cached in `LiveViewer` and `MongoDataBrowserTab` for use by the move dialog.

### Double-click move dialog
`_ask_move_position(parent, motor_name, x_clicked, cen, com, x_field)` (module-level in `live_viewer.py` and `mongo_browser.py`):
- Replaces the old Yes/No `QMessageBox` in `_on_plot_clicked`.
- Shows a `QDialog` with buttons: **Clicked position**, **CEN** (yellow, if not None), **COM** (cyan, if not None), **Cancel**.
- Returns the chosen `float` or `None`.

### Default Y selection
All three viewers now select only the **first** non-motor numeric signal on first load (no saved selection). Previously they selected all non-motor signals, producing cluttered multi-curve plots. Saved selections are restored when switching between runs/scans.

## Server-side loop mode (experiments_tab.py + main.py)

`queue_mode_set({"loop": True})` makes the queueserver re-queue each completed plan at the back automatically.

### Key state variables (ExperimentsTab)
- `_server_loop_active: bool` — True while loop mode is enabled via the UI checkbox.
- `_server_loop_n_cycles: int` — 0 = infinite; >0 = finite cycle count.
- `_server_loop_cycle_size: int` — number of plans in one cycle (captured when Start is clicked).
- `_server_loop_history_start: int` — `items_in_history` at loop start; used to count completed cycles.
- `_loop_patched_uids: set` — UIDs already assigned a fresh scan_num in this loop run; prevents double-patching.

### Scan_num patching (pair-comparison, update_compact_queue)
The server appends re-queued plans with their original (lower) scan_num. Detection strategy for N ≥ 2 plans: if `sn_entries[-2].sn > sn_entries[-1].sn`, the last item is the stale re-queued copy → assign `prev_sn + 1`. For N = 1 (single-plan loop), falls back to checking `_logged_scan_nums`. Race-condition-free — no disk reads.

### Loop stop rule (update_re_status)
The loop is switched off (`queue_mode_set({"loop": False})`, `_clear_loop_state`) as soon as `max(started, stopped) + queued runs >= n_cycles * cycle_size`
(`done`/started runs are counted from the ZMQ stop/start docs: `_loop_stopped_uids`/`_loop_started_uids`; only plans that open a run count, motion-only plans are skipped in `cycle_size` and the queue term, see `_loop_queued_runs`). After that the server adds no more re-queued copies and the queue drains by itself (no queue
clearing). Waiting for the last plan to *finish* is too late: the server re-queues it and starts another plan first (one extra scan).

### Abort scan_num renumber
After abort the server pushes the plan back to the queue front with the same scan_num. `on_scan_stop_doc` sets `_needs_renumber = True` and schedules `QTimer.singleShot(1500, self._renumber_queue)` for `exit_status in ("abort", "fail")`. The 1.5 s delay closes the race where `queue_updated` fires before the ZMQ stop doc (leaving `_needs_renumber` unconsumed). `_renumber_queue()` clears `_needs_renumber` itself at call time.

### main.py guards
Three call sites in main.py previously called `queue_mode_set({"loop": False})` unconditionally before `queue_start()` (leftover from client-side loop). Each is now guarded with `if not self.experiments_tab._server_loop_active:` — `_on_start_requested`, `_retry_start_queue`, and the `_loop_mode_reset_pending` idle block.

### RE-side stale scan_num fix (single-plan loops, re-queued/aborted plans)
The GUI cannot patch a single-plan loop: the server's re-queued copy starts before any queue poll sees it. The RE machine
therefore replaces a *stale* number (already used by a started run) at run time:
- `scripts/easy_bluesky_common.py` (uploaded on every RE restart with `re_startup_mongo.py`): `used_scan_nums`,
  `fresh_scan_num(md)`, `@eb_plan`. Used = `scan_nums.jsonl` ∪ `plans_log.jsonl` ∪ `scans_log.json` (entries without `scan_num`
  count as 1..N). Stale/missing → `max(used ∪ reserved)+1`, appended to `queued_scans.jsonl`. Out-of-order runs keep their number.
- `re_startup_mongo.py`: `_scan_num_preprocessor` rewrites `scan_num` in `open_run` (only if md has `_queue_plan_name`; kill switch
  `EASY_BLUESKY_SCANNUM_FIX=0`); `_ScanLogCallback` appends `{scan_num, uid}` to `scan_nums.jsonl` at run start and stores `scan_num`
  in `scans_log.json`.
- Files in the experiment folder: `queued_scans.jsonl` (reservations: GUI at queue time, RE replacements; `_inject_metadata` takes
  `max(_next_scan_num, max reserved+1)`), `scan_nums.jsonl` (used, uid → number). The plan log takes the number from
  `scan_nums.jsonl` via `_actual_scan_num(exp, run_uids)`, falling back to the queued md value.
- `custom_plans.py` uses `_resolve_scan_num` (falls back to the old behaviour if the helper module is missing); new plan files start from
  `scripts/custom_plans_template.py`. `custom_plans.py` is still uploaded manually. Untested against a live queueserver: verify on the sim profile.

## Queue progress bar (experiments_tab.py)

The queue bar uses ZMQ document counts, not poll-loop state:
- `_queue_in_progress: bool` — set `True` on first `on_scan_started()` ZMQ call; cleared on `_queue_truly_done`.
- `_queue_total_events: int` — accumulated sum of `num_points` from all ZMQ start docs.
- `_queue_started_plans: int` — count of plans that have started.
- `_queue_done_events: int`, `_queue_done_plans: int` — driven by `on_scan_stopped()` (ZMQ stop doc), not poll loop.
- `on_scan_stopped()`: called via `live_viewer.scan_stopped` signal; adds `_completed_points` to `_queue_done_events`, increments `_queue_done_plans`.
- `_queue_truly_done` guard in `update_re_status()`:
  `manager_state=="idle" AND _queue_in_progress AND _queue_started_plans>0 AND _queue_done_plans>=_queue_started_plans AND not _current_queue_items`
  Prevents false resets during the brief inter-plan gap where `bluesky-queueserver` reports `"idle"`.
- `update_compact_queue()` no longer resets queue counters.
- **Loop mode overrides**: `_update_progress_bars` checks `_server_loop_active` first. Infinite loop (`n_cycles==0`) → bar hidden. Finite loop → bar shows `"Loop: cycle X / N  (Y / Z plans)"` instead of event counts.

- **Total for the plan bar = start doc `num_events`, else `num_points`** (`live_viewer._on_doc`). Bluesky's `num_points` counts scan *points*;
  plans that take several frames per point (`rel_scan_w_time_n_delay`, `list_scan_w_time_n_delay`, the ASWAXS energy core) set
  `md["num_events"] = points × frames`, otherwise the bar overflows and the estimate is too short.
- **Uniform way to state it** (`scripts/easy_bluesky_common.py`): `@expects_events(lambda a: a.num * a.num_frame)` (formula over the
  plan arguments, defaults applied, `*args` = `a.args`; keeps the signature; put it closest to the `def`), `eb_plan(events=...)` (same plus
  scan number) and `declare_events(md, n)` for a total only known inside the body. A bad formula prints a message and never stops the scan.
  `re_startup_mongo._ScanLogCallback` warns in the RE console when a run starts without a total and when declared != actual events;
  the bar extends instead of overflowing when more events arrive. Template: `scripts/custom_plans_template.py`.
- **Plans that call `open_run(md=md)` by hand must set `md.setdefault("num_points", <expected events>)`** before it (one event per
  `trigger_and_read`). Without it the plan bar has no total (falls back to the average duration, "running longer than typical").
  Events are still counted and the stall watchdog works (a start doc alone marks the plan as running; `_pending_start_seen`).
  The watchdog waits max(30 s, 5×mean gap, 2×longest gap, 60 s once data flows) before warning.

## worker.py — background history fetch

- `_history_fetch_loop()`: daemon thread that waits on `threading.Event` (`_history_fetch_event`), calls `self.rm.history_get()`, emits `history_updated`.
- Triggered by: `items_in_history` count change, running item UID change, 2.5 s delayed refetch after plan end, periodic fallback every 30 poll ticks.
- `_last_running_uid`: `None` on reconnect (sentinel) so first poll always triggers a history fetch — catches plans that completed during sleep/disconnect.
- **`status_expiration_period` stays at default (0.5 s)** — do NOT set it to 3600. With a stale expiration, `queue_get()`/`history_get()` use cached `plan_queue_uid`/`plan_history_uid` and return stale data even when plans complete.

## Visual Composer — Statistics block

`KIND_STATS` (`plan_builder.py`) is a container: it wraps scan block(s) in
`bpp.subs_decorator(PeakStats(x, y))`, then sets `<prefix>_cen/_com/_max/_max_y/_min/_min_y/_fwhm`
variables (None when not computable) for later blocks. Optional `move_to` (cen/com/max/min) +
`motor` appends a guarded `bps.mv`. `x` must be the event-data field name (e.g. `fipi2_setpoint`).
`bpp`/`PeakStats` imports are added to the generated header only when a Stats block is present.

## Blockly Composer (Plan Builder tab "🧩 Blockly Composer")

Scratch-style block editor: Google Blockly 13.4 (vendored in `easy_bluesky/blockly_web/vendor`, Apache-2.0,
no CDN — `media: 'media/'` keeps icons offline) inside a `QWebEngineView` (`blockly_composer.py`).
- Needs `PyQt6-WebEngine` (extra: `pip install -e .[blockly]`). `main.py` imports `QtWebEngineWidgets`
  **before** `QApplication` is created (Qt requirement); without it the tab shows an install hint.
- `blockly_web/blocks.js`: custom `eb_*` blocks + Python generators (`yield from bps.*`); `app.js`:
  toolbox/theme/bridge. Qt↔JS via `QWebChannel` (`_Bridge.onReady/onChanged/editCode`; JS API `EB.load/save/
  setDevices/setColors/setCode/clear`). Zelos renderer; colours follow the app palette.
- Statistics block = `PeakStats` wrapped in a nested `def` with `nonlocal <all workspace variables>`
  (Blockly pre-declares variables at the top of the plan). Stat results: `<prefix>_cen/_com/...` via the
  `eb_stat_value` reporter. Core Blockly 13 has no multiline field → `CodeField` opens a Qt code dialog.
- Saved as `.ebplan` with `"format": "blockly"`; classic composer files have `"nodes"` and are not
  interchangeable. Code assembly shares `assemble_plan_code()` with the classic composer.
- **Scan blocks** (`eb_scan`, `eb_grid_scan`, `eb_count`) forward `md=md` so queue-injected metadata
  (`exp_dir`, `scan_num`) reaches the run. **Run plan** (`eb_plan_call`) builds its parameter inputs from the
  RE Manager plan spec (`_plan_params()` → `EB.devices.planParams`); specs are stored in the block's
  `extraState`, so saved workspaces load without the plan list. Required params unplugged → warning.
- **Validation** (`validate()` in `app.js`): warning icons for devices not loaded / not movable, Statistics
  `x` not matching the scanned motor, orphan statistic prefixes, For-each var/motor count mismatch, missing
  required plan params. Count shown in the bottom label (`onChanged` 3rd arg = warnings JSON).
- **Classic import**: `ebplan_import.classic_to_blockly()` converts classic `.ebplan` nodes (Load .ebplan on the
  Blockly tab accepts both); unmappable blocks (plan with per-step actions) become Python blocks. The classic
  Visual Composer UI was removed; `FlowNode` and its code generators remain in `plan_builder.py` only for this importer.
- Headless testing: `QTWEBENGINE_CHROMIUM_FLAGS="--no-sandbox --disable-gpu --disable-gpu-compositing"` +
  `QT_QPA_PLATFORM=offscreen`, wait for `_ready`, `widget.grab()` renders the canvas.

## Known issues / non-obvious decisions

- **`pkill` self-kill**: `pkill -f start-re-manager` matches the bash process running
  the SSH command (pattern appears in cmdline). Fix: stop and start use two separate
  `exec_command` channels; the stop channel may die early, which is harmless.

- **Device list empty after env open**: `_load_plans_devices()` was only called on
  connect, not when env transitions from closed→idle. Fix: `poll()` tracks
  `_prev_env_state` and calls `_load_plans_devices()` on the `closed→idle` transition.

- **`devices_file` path**: use a bare filename (e.g. `devices_ASWAXS.py`), not a full
  path. The startup script resolves it relative to `~/.easy_bluesky/scripts/`.
  Absolute paths also work (via `importlib.util.spec_from_file_location`).

- **Area detector priming**: `hdf1` plugin must be warmed up once per IOC session
  before scanning. Add `prime_detector(Pil300K)` to the queue and run it first.
  (Defined in `re_startup_mongo.py`.)

- **Plan summary display**: `_plan_summary()` is duplicated in `queue_manager.py` and
  `experiments_tab.py` (both as `@staticmethod`). Changes must be made in both files.

- **DESC subscription field stripping**: `_EPICSMonitor` strips any field suffix from
  a PV name before appending `.DESC`. `IOC:M1.RBV` → `IOC:M1.DESC`. Without this,
  `IOC:M1.RBV.DESC` is an invalid CA address and the DESC column stays empty.

- **`_desc_map` is a list**: multiple signals on the same record share one DESC PV.
  `_desc_map` maps `desc_pvname → list[(dev_name, sig_name)]`, not a single tuple.

- **Sim profile `devices_file` typo**: profile must have `"devices_file": "devices_sim.py"`
  (with the `s`). A typo (`device_sim.py`) causes RE Manager to fail with ImportError
  and AVAILABLE DEVICES to be empty.

- **ADSimDetector first-connection timeout**: ophyd's `wait_for_connection` defaults to
  1 second. A freshly started ADSimDetector IOC may take longer to answer even though
  `caget` works. Fix: `re_startup_mongo.py` monkey-patches all signal classes that
  directly define `wait_for_connection` (checked with `vars(cls)`) to use 15 s.
  Must patch subclasses individually — patching `EpicsSignalBase` alone is bypassed by
  `EpicsSignal`/`EpicsSignalRO` which each define their own override.

- **ADSimDetector IOC on a different machine from RE Manager**: `os.makedirs` in
  `set_areadetector_hdf` creates the directory on the RE Manager machine. If the IOC
  runs on a separate host, that directory doesn't exist there. Fix: put
  `det.hdf1.prefix + "CreateDirectory"` PV to `-5` via `epics.caput` so the IOC
  creates the path from its own filesystem.

- **HDF file path in EPICS plugins requires trailing `/`**: without it the AD HDF5
  plugin treats the last path component as a filename prefix, not a directory.
  `set_areadetector_hdf` `else` branch adds `"/"` to `os.path.join(...)`.

- **`FileStoreHDF5IterativeWrite.make_filename()` overwrites file_path/file_name**:
  the base implementation generates a UUID for `file_name` and uses
  `write_path_template` (empty string) for `file_path`, discarding what
  `set_areadetector_hdf` just set. Fix: override `make_filename()` in `MyHDF5Plugin`
  to read the current PV values instead:
  ```python
  def make_filename(self):
      write_path = self.file_path.get(as_string=True)
      read_path  = self.read_path_template or write_path
      fn         = self.file_name.get(as_string=True)
      return fn, read_path, write_path
  ```

- **`Capture` PV unsupported in Single write mode**: `HDF5Plugin` default `stage_sigs`
  includes `capture = 1`. In `file_write_mode = 'Single'`, pressing Capture gives
  "ERROR: capture not supported in Single mode". Fix: pop `capture` and `num_capture`
  from `stage_sigs` in `_setup_aswaxs_area_detector`.

- **`file_template` default not applied at startup**: `_safe_put` runs once at RE
  Manager start; if the IOC isn't ready, it fails silently and the ADCore default
  (`%s%s_%6.6d.h5`) persists. Fix: put `file_template` in `stage_sigs` instead so it
  is set reliably before every scan.

## Running locally

```bash
pip install -e .
python -m easy_bluesky
# or
./launch.sh
```

- **Add Plan dialog from the Blockly Composer**: "➕ Add Plan dialog…" builds a synthetic plan spec from the
  Plan Parameters table and opens `PlanDialog`. OK uploads the generated code (`worker.upload_script`, session-only),
  reloads plans, then emits `add_plan_requested` → `ExperimentsTab.queue_plan_item` (injects metadata, queues).
- **Plan device parameters in blocks**: device dropdowns (set attribute / stage / unstage / shutter …) also list the plan
  parameters typed `Movable`/`Readable`/`List[...]` (`EB.devices.paramNames/listParams`, pushed by `_push_devices`).
  Picking a list parameter (e.g. `detectors`) makes stage/unstage/set-attribute act on every device in the list
  (`bps.stage_all(*detectors)`, `bps.mv(*[x for _d in detectors for x in (_d.cam.acquire_time, v)])`).
- **Run block**: Actions has a `run` container (`bps.open_run(md=md)` … `bps.close_run()`) for manual runs around
  `trigger & read`; validation warns on scan blocks inside it (scans open their own run). Legacy separate open/close blocks still load.

## Saving data: MongoDB + HDF5 export (no local run files)
- The app writes **no** run files and has **no** local data viewer or sync (Local Data tab, `run_sync.py`, the sync thread and the
  run-dir / run-file warnings were removed). Past runs are viewed in the **MongoDB Browser** (live source) or the **HDF5 Viewer**
  (an exported file).
- **Backup**: the RE machine still writes `<remote_exp_dir>/runs/<uid>.jsonl` (`_jsonl_run_factory` in re_startup_mongo.py:
  `remote_exp_dir/runs` → `exp_dir/runs` → emergency `~/.easy_bluesky/data/runs`). Quiet safety net for profiles without
  MongoDB; nothing in the app syncs or warns about it. `check_run_dir()` still exists in the startup script, unused.
- **Export HDF5** (Experiments tab, MongoDB Browser buttons): `hdf5_export.py` — `run_from_mongo(db, uid)` or
  `run_from_jsonl(path)` (used when no MongoDB is configured; reads `<exp>/runs/*.jsonl` over the shared folder) +
  `write_run(grp, run)`. One `scan_NNNN` group per run: legacy flat primary datasets, `streams/<name>/` (all streams incl.
  baseline, with `data_keys` attrs), attrs `start_doc`/`stop_doc`/`peak_stats`/`streams` (JSON). `read_streams`/`read_docs` read it.
- **HDF5 Viewer** = `HDF5BrowserTab` (`hdf5_browser.py`), a subclass of `MongoDataBrowserTab` that swaps only the data source
  (`_fetch_runs`, `_schedule_data_fetch`, `_on_run_double_clicked`, exports copy scan groups), so it has every MongoDB Browser
  feature. Old exports (flat datasets only) still open with the primary stream.

## Baseline stream (positioner values at scan start/end)
- `re_startup_mongo.py` appends `_baseline_preprocessor` to `RE.preprocessors`: bluesky's `baseline_wrapper` reads **all
  connected positioners** (`PositionerBase` or settable + `.position`, incl. nested ones; `_collect_positioners`) right after
  `open_run` and before `close_run` into a `baseline` stream (2 events). Saved in MongoDB (and the backup JSONL) like any stream. Disable with
  env `EASY_BLUESKY_BASELINE=0`; per plan via `md["baseline"]=False` (Experiments tab "Record baseline" checkbox, stored in ui_prefs, injected by `_build_metadata`). Takes effect after an RE Manager restart (script re-upload).
- Everything that reads run documents must ignore non-primary streams: `run_docs.PrimaryOnly` (app readers: live viewer, JSONL
  parsers, queue manager table, progress counter; exports keep all streams) and the `skip` sets in the RE-side callbacks (console table, PeakStats, scans log).
- MongoDB Browser → **Baseline…** (`_BaselineDialog`): signal × (run start/end) table, filter, setpoints toggle, "only rows that
  differ", copy.

## Plan upload provenance (where/when a plan was uploaded)
`script_upload` carries no sender information, so the app tags every upload itself and the RE worker keeps the answer for all clients.
- **Recording.** `worker.upload_script(code, source=…)` / `upload_scripts(codes, sources=[…])` append a call to `easy_bluesky_common.record_plan_upload(names, host, user, source)` (built by `plan_provenance.with_provenance`; names = top-level non-underscore functions). `source` is the **full file path** (local path, `remote:<file>` for a file open from the RE computer, `<plan editor, unsaved>`, `<Blockly Composer: name>`). Records live in memory in the worker and are appended to `~/.easy_bluesky/plan_uploads.jsonl` on the RE host (`EASY_BLUESKY_PLAN_LOG` overrides); the file is reloaded when the worker restarts. `ssh_manager.write_remote_plan_file` appends a record for plan files saved to the RE computer (SFTP).
- **Reading.** `get_plan_origins()` in `re_startup_mongo.py` (called with `function_execute`, like `get_device_pvnames`; never while a plan is executing) returns `{plan: origin}`: a plan defined in a real file reports `file`, `file_mtime` (+ `saved_by`), a script_upload plan reports `host/user/source/time` (+ `previous` when a different host/source replaced it). Needs an RE Manager restart; older setups just show "origin not recorded".
- **Client.** `worker.request_plan_origins()` → `plan_origins_ready` → `main._on_plan_origins` → `PlanCatalog.set_origins` → `DevicesPlansTab.refresh_plan_origins` (columns *Uploaded from* / *Updated*, row tooltip, detail panel). `PlanDialog` shows the origin under the source line. Requested on `plans_updated`, `pv_names_ready` and after every upload.
- **Overwrite warning.** Before editor upload, save-and-upload, Blockly *Add Plan* and remote save the app calls `worker.fetch_plan_origins()` (blocking) and `plan_provenance.confirm_overwrite` lists existing plans that this computer did not upload itself (other computer, file-based, Bluesky library, unknown origin); replacing your own earlier upload is silent. The automatic re-upload of local plan folders on env open asks only for plans last uploaded from *another* computer and skips the declined files.

## Design rule: keep features CLI- and agent-ready

A CLI (`easy-bluesky …`) and an AI-agent interface (MCP server) are planned (not started). So every new
feature should be easy to wrap later:
- Put the logic in **Qt-free** functions/modules (no widgets, dialogs or signals); GUI classes only call them and
  handle display (see `attribute_file.py`, `xrf_attributes.py`).
- Inputs/outputs are JSON-serialisable (dicts, lists, paths); no Qt types in the interface.
- Confirmations (overwrite, "are you sure") are parameters or return values (`dry_run`, `force`, "needs confirmation"),
  not a `QMessageBox` inside the logic.
- Writes to the beamline or files are explicit, backed up where possible, and logged (who/what/when).
- Planned shape: headless core `easy_bluesky/core/` shared by GUI, CLI and MCP server; read-only by default,
  writes behind an explicit flag, plan allow-list, `--dry-run`, audit log, human confirmation before queue start.
