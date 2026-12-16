"""Beamline settings snapshots: save many PVs at one energy, restore them later.

Qt-free core (GUI: ``settings_tab.py``).  Everything here takes and returns plain dicts /
lists so a CLI or an agent interface can use it later.

Data (one MongoDB database per connection profile, so each beamline profile has its own):

    beamline_settings_pvs   one document ``{"_id": "pv_list", "entries": [...], "energy_pv": "", "groups": [...]}``
                            (``groups`` = the profile's group names in restore order; editable)
    beamline_settings       one document per snapshot (``pvs`` holds the values)
    beamline_settings_log   who saved / restored / edited what, and when

A PV-list entry is ``{"pv", "label", "group", "restore", "device", "signal"}``.
``restore`` False = saved and compared, never written back (readbacks, status, limits ...).

Restoring writes to the beamline.  ``plan_restore`` only compares; ``apply_restore`` is the only
function that writes, groups run one after the other in ``group_order`` (e.g. mono, then mirrors,
then amplifier gains), the PVs inside a group in parallel, each put waits for completion.
"""
from __future__ import annotations

import getpass
import json
import math
import re
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GROUPS = ["Mono", "Mirror", "Ion chamber / BPM amplifier", "Slits", "Undulator", "Other"]

# Substrings (lower case) that suggest a group.  First match in this order wins.
_GROUP_RULES = [
    ("Slits",       ("slit",)),
    ("Undulator",   ("undulator", "taper", "harmonic")),     # + whole words, see _GROUP_WORDS
    ("Mirror",      ("mirror", "hfm", "vfm", "_mir", "mir_", "bender", "kb_", "_kb")),
    ("Mono",        ("mono", "dcm", "bragg", "energy", "crystal", "monochrom", "hrm")),
    ("Ion chamber / BPM amplifier",
                    ("sr570", "sens", "gain", "ionch", "ion_ch", "ic_", "bpm", "amplifier",
                     "preamp", "femto", "keithley", "offset", "i0", "i_0")),
]

# Whole-word hints (split on anything that is not a letter or digit): short names that would
# give false matches as substrings ("und" in "round").
_GROUP_WORDS = [
    ("Undulator", ("und", "ugap")),
]

# Never written back by default (still saved and compared).
_READBACK_TOKENS = ("readback", "rbv", "dmov", "movn", "msta", "done_move", "is_moving",
                    "motor_status", "severity", "alarm")
_NO_RESTORE_TOKENS = ("set_use", ".set", "motor_stop", ".stop", "home", "homf", "homr", "tweak",
                      "twf", "twr", "jog", "limit", ".hlm", ".llm", ".dhlm", ".dllm", "calibrat")
_READONLY_SUFFIXES = (".rbv", ":rbv", "_rbv", ".dmov", ".movn", ".msta", ".rrbv", ".stat", ".sevr")

AUDIT_FILE = Path.home() / ".easy_bluesky" / "beamline_settings_audit.jsonl"


class SettingsError(Exception):
    """Database / configuration problem the GUI should show as a message."""


# ── PV list helpers ───────────────────────────────────────────────────────────

def guess_group(device: str = "", signal: str = "", pv: str = "", classname: str = "") -> str:
    text = f"{device} {signal} {pv} {classname}".lower()
    for group, tokens in _GROUP_RULES:
        if any(t in text for t in tokens):
            return group
    words = set(re.split(r"[^a-z0-9]+", text))      # last resort: whole-word hints
    for group, hints in _GROUP_WORDS:
        if words & set(hints):
            return group
    return "Other"


def default_restore(signal: str = "", pv: str = "") -> bool:
    """False for readbacks, status and 'dangerous' motor-record fields (SET, STOP, HOME, jog,
    limits, tweak); True for everything else."""
    sig = (signal or "").lower()
    low = (pv or "").lower()
    if low.endswith(_READONLY_SUFFIXES):
        return False
    if any(t in sig for t in _READBACK_TOKENS):
        return False
    if any(t in sig for t in _NO_RESTORE_TOKENS) or any(t in low for t in (".set", ".stop", ".homf",
                                                                           ".homr", ".twf", ".twr",
                                                                           ".jogf", ".jogr", ".hlm",
                                                                           ".llm", ".dhlm", ".dllm")):
        return False
    return True


def make_entry(pv: str, label: str = "", group: str = "", device: str = "", signal: str = "",
               restore: bool | None = None, classname: str = "") -> dict:
    pv = pv.strip()
    return {
        "pv": pv,
        "label": label or (f"{device}.{signal}" if device and signal else pv),
        "group": group or guess_group(device, signal, pv, classname),
        "restore": default_restore(signal, pv) if restore is None else bool(restore),
        "device": device,
        "signal": signal,
    }


def candidates_from_pv_map(pv_map: dict, classes: dict | None = None) -> list[dict]:
    """Flatten the Devices-tab PV map ``{device: {signal: pv}}`` into entry dicts (one per PV,
    internal ``__...`` keys skipped, duplicates dropped), each with a suggested group."""
    classes = classes or {}
    out, seen = [], set()
    for dev in sorted(pv_map or {}):
        if dev.startswith("__") or not isinstance(pv_map[dev], dict):
            continue
        for sig in sorted(pv_map[dev]):
            pv = pv_map[dev][sig]
            if not isinstance(pv, str) or not pv or pv in seen:
                continue
            seen.add(pv)
            out.append(make_entry(pv, device=dev, signal=sig, classname=classes.get(dev, "")))
    return out


def clean_entries(entries) -> list[dict]:
    """Drop blank / duplicate PVs, fill missing fields."""
    out, seen = [], set()
    for e in entries or []:
        pv = str(e.get("pv", "")).strip()
        if not pv or pv in seen:
            continue
        seen.add(pv)
        out.append(make_entry(pv, e.get("label", ""), e.get("group", ""), e.get("device", ""),
                              e.get("signal", ""), e.get("restore", True)))
    return out


def normalize_groups(groups=None, entries=()) -> list[str]:
    """The profile's group list: given order, no blanks / duplicates, 'Other' always present, and
    every group an entry uses.  ``None`` / empty -> the standard groups."""
    out = []
    for g in (groups or GROUPS):
        g = str(g).strip()
        if g and g not in out:
            out.append(g)
    for e in entries or []:
        g = (e.get("group") or "Other").strip() or "Other"
        if g not in out:
            out.append(g)
    if "Other" not in out:
        out.append("Other")
    return out


def group_order(entries, groups=None) -> list[str]:
    """Groups of ``entries`` in restore order: the profile's group list first (``groups``,
    default the standard list), then any group not on that list as they appear."""
    present = [e.get("group") or "Other" for e in entries]
    order = [g for g in (groups or GROUPS) if g in present]
    for g in present:
        if g not in order:
            order.append(g)
    return order


def rename_groups(entries, mapping: dict, deleted=()) -> list[dict]:
    """Entries with groups renamed per ``mapping`` {old: new}; groups in ``deleted`` -> 'Other'."""
    out = []
    for e in entries:
        g = e.get("group") or "Other"
        g = "Other" if g in deleted else mapping.get(g, g)
        out.append({**e, "group": g})
    return out


# ── Import / export / templates ───────────────────────────────────────────────

LIST_FORMAT = "easy_bluesky_pv_list"


def export_config(cfg: dict, profile: str = "") -> dict:
    """The PV list as a self-describing dict (write it with json.dump): a template other
    profiles, computers or colleagues can import."""
    entries = clean_entries(cfg.get("entries", []))
    return {"format": LIST_FORMAT, "version": 1, "profile": profile,
            "exported": time.strftime("%Y-%m-%d %H:%M:%S"), "user": _user(),
            "energy_pv": (cfg.get("energy_pv") or "").strip(),
            "groups": normalize_groups(cfg.get("groups"), entries), "entries": entries}


def import_config(data) -> dict:
    """Validate an exported dict -> {"entries", "energy_pv", "groups"}.  Raises SettingsError."""
    if not isinstance(data, dict) or data.get("format") != LIST_FORMAT:
        raise SettingsError("This is not an EasyBluesky PV-list file (export one from the PV list editor).")
    if int(data.get("version", 1)) > 1:
        raise SettingsError("This PV list was written by a newer EasyBluesky; update the app to read it.")
    entries = clean_entries(data.get("entries", []))
    return {"entries": entries, "energy_pv": str(data.get("energy_pv", "")).strip(),
            "groups": normalize_groups(data.get("groups"), entries)}


_CSV_COLUMNS = ["group", "label", "pv", "restore"]


def entries_to_csv(entries) -> str:
    """CSV with columns group,label,pv,restore (edit in a spreadsheet, import back)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(_CSV_COLUMNS)
    for e in clean_entries(entries):
        w.writerow([e["group"], e["label"], e["pv"], "yes" if e["restore"] else "no"])
    return buf.getvalue()


def entries_from_csv(text: str) -> list[dict]:
    """Entries from CSV.  Header names (case-insensitive): pv (required), label, group, restore
    (yes/no/1/0/true/false; default = the usual default for that PV).  Without a header a
    single column is read as PV names."""
    import csv
    import io
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return []
    head = [c.strip().lower() for c in rows[0]]
    if "pv" in head:
        idx = {name: head.index(name) for name in _CSV_COLUMNS if name in head}
        body = rows[1:]
    elif len(head) == 1:
        idx, body = {"pv": 0}, rows
    else:
        raise SettingsError("CSV needs a header row with at least a 'pv' column "
                            "(optional: group, label, restore).")
    out = []
    for r in body:
        def cell(name):
            i = idx.get(name)
            return r[i].strip() if i is not None and i < len(r) else ""
        pv = cell("pv")
        if not pv:
            continue
        flag = cell("restore").lower()
        restore = None if not flag else flag in ("1", "yes", "y", "true", "on", "x")
        out.append(make_entry(pv, cell("label"), cell("group"), restore=restore))
    return clean_entries(out)


def save_list_file(path, cfg: dict, profile: str = "") -> None:
    """Write the PV list: ``.csv`` -> spreadsheet columns, anything else -> JSON template."""
    path = Path(path)
    if path.suffix.lower() == ".csv":
        path.write_text(entries_to_csv(cfg.get("entries", [])), encoding="utf-8")
    else:
        path.write_text(json.dumps(export_config(cfg, profile), indent=2), encoding="utf-8")


def load_list_file(path) -> dict:
    """Read a PV list written by ``save_list_file`` -> {"entries", "energy_pv", "groups"}."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise SettingsError(f"Cannot read {path}: {exc}") from exc
    if path.suffix.lower() == ".csv":
        entries = entries_from_csv(text)
        return {"entries": entries, "energy_pv": "", "groups": normalize_groups(None, entries)}
    try:
        return import_config(json.loads(text))
    except json.JSONDecodeError as exc:
        raise SettingsError(f"{path.name} is not valid JSON: {exc}") from exc


def merge_configs(base: dict, incoming: dict, mode: str = "merge") -> dict:
    """``replace``: the incoming list.  ``merge``: keep ``base``, add incoming PVs that are not in
    it (by PV name), union of groups (base order first), keep the base energy PV if it has one."""
    if mode == "replace":
        entries = clean_entries(incoming.get("entries", []))
        return {"entries": entries, "energy_pv": incoming.get("energy_pv", ""),
                "groups": normalize_groups(incoming.get("groups"), entries)}
    have = {e["pv"] for e in base.get("entries", [])}
    entries = clean_entries(list(base.get("entries", []))
                            + [e for e in incoming.get("entries", []) if e.get("pv") not in have])
    groups = list(base.get("groups") or GROUPS)
    groups += [g for g in (incoming.get("groups") or []) if g not in groups]
    return {"entries": entries, "energy_pv": base.get("energy_pv") or incoming.get("energy_pv", ""),
            "groups": normalize_groups(groups, entries)}


def copy_list_to_store(target_store, cfg: dict, mode: str = "merge", profile: str = "") -> dict:
    """Write ``cfg`` into another profile's database (merge or replace); returns the saved config."""
    merged = merge_configs(target_store.load_config(), cfg, mode)
    target_store.save_config(merged["entries"], merged["energy_pv"], groups=merged["groups"])
    log_event(target_store, "import_pv_list", mode=mode, source_profile=profile, n_pv=len(merged["entries"]))
    return target_store.load_config()


# ── Values ────────────────────────────────────────────────────────────────────

def jsonable(v):
    """numpy / bytes -> plain python so the value can go into MongoDB."""
    try:
        import numpy as np
        if isinstance(v, np.generic):
            return v.item()
        if isinstance(v, np.ndarray):
            return [jsonable(x) for x in v.tolist()]
    except ImportError:
        pass
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    return v


def values_equal(a, b, rel: float = 1e-6, abs_: float = 1e-4) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, (list, tuple)) or isinstance(b, (list, tuple)):
        a, b = list(a if isinstance(a, (list, tuple)) else [a]), list(b if isinstance(b, (list, tuple)) else [b])
        return len(a) == len(b) and all(values_equal(x, y, rel, abs_) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if math.isnan(a) and math.isnan(b):
            return True
        return math.isclose(a, b, rel_tol=rel, abs_tol=abs_)
    return a == b


def format_value(v, string: str | None = None) -> str:
    if v is None:
        return "—"
    if string and string != str(v):
        return f"{string}  ({v})"
    if isinstance(v, float):
        return f"{v:.6g}"
    if isinstance(v, list):
        return "[" + ", ".join(format_value(x) for x in v[:6]) + (" …]" if len(v) > 6 else "]")
    return str(v)


# ── Channel Access backend (replaceable in tests) ─────────────────────────────

class EpicsBackend:
    """Reads and writes through pyepics.  ``read`` connects all PVs together so a few hundred
    PVs take about one connection timeout, not one each."""

    def read(self, names, timeout: float = 3.0) -> dict:
        import epics
        names = list(dict.fromkeys(names))
        pvs = [epics.PV(n, auto_monitor=False, connection_timeout=timeout) for n in names]
        out = {}
        try:
            deadline = time.time() + timeout
            for pv in pvs:
                pv.wait_for_connection(timeout=max(0.05, deadline - time.time()))
            for n, pv in zip(names, pvs):
                if not pv.connected:
                    out[n] = {"connected": False, "value": None, "string": None, "units": ""}
                    continue
                val = pv.get(timeout=timeout, use_monitor=False)
                string = None
                if getattr(pv, "type", "") in ("enum", "time_enum", "ctrl_enum", "char", "time_char",
                                               "ctrl_char"):
                    try:
                        string = pv.get(as_string=True, timeout=timeout, use_monitor=False)
                    except Exception:
                        string = None
                out[n] = {"connected": val is not None, "value": jsonable(val), "string": string,
                          "units": getattr(pv, "units", "") or ""}
        finally:
            for pv in pvs:
                try:
                    pv.disconnect()
                except Exception:
                    pass
        return out

    def write(self, name: str, value, timeout: float = 60.0) -> tuple[bool, str]:
        import epics
        try:
            rc = epics.caput(name, value, wait=True, timeout=timeout)
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        if rc == 1:
            return True, ""
        return False, "not connected" if rc is None else "put did not complete (timeout?)"


# ── Snapshots ─────────────────────────────────────────────────────────────────

def capture_snapshot(entries, backend, name: str, energy_keV: float | None = None,
                     energy_pv: str = "", comment: str = "", profile: str = "",
                     timeout: float = 3.0) -> dict:
    """Read every PV of the list (and the energy PV) and return a snapshot document."""
    entries = clean_entries(entries)
    if not entries:
        raise SettingsError("The PV list is empty - add PVs first (Edit PV list).")
    names = [e["pv"] for e in entries]
    if energy_pv and energy_pv not in names:
        names.append(energy_pv)
    read = backend.read(names, timeout)
    if energy_keV is None and energy_pv:
        v = (read.get(energy_pv) or {}).get("value")
        if isinstance(v, (int, float)):
            energy_keV = float(v)
    pvs = []
    for e in entries:
        r = read.get(e["pv"]) or {}
        pvs.append({**{k: e[k] for k in ("pv", "label", "group", "restore", "device", "signal")},
                    "value": r.get("value"), "string": r.get("string"),
                    "units": r.get("units", ""), "connected": bool(r.get("connected"))})
    return {
        "name": name.strip(), "energy_keV": energy_keV, "energy_pv": energy_pv,
        "comment": comment.strip(), "time": time.time(), "user": _user(), "host": socket.gethostname(),
        "profile": profile, "pvs": pvs, "n_pv": len(pvs),
        "n_unread": sum(1 for p in pvs if not p["connected"]),
    }


def nearest_snapshot(snapshots, energy_keV: float):
    """(snapshot, delta_eV) of the saved energy closest to ``energy_keV``, or (None, None)."""
    best, best_d = None, None
    for s in snapshots:
        e = s.get("energy_keV")
        if not isinstance(e, (int, float)):
            continue
        d = abs(e - energy_keV)
        if best_d is None or d < best_d:
            best, best_d = s, d
    return (best, (best["energy_keV"] - energy_keV) * 1000.0) if best else (None, None)


def plan_restore(snapshot_pvs, current: dict, only_changed: bool = True) -> list[dict]:
    """Compare a snapshot with the live values.  Nothing is written.

    Row: {pv,label,group,saved,saved_string,current,current_string,units,status,wanted,restore}
    status  "same" | "differs" | "unreadable" (cannot read it now) | "not saved" (it could not
            be read when the snapshot was taken)
    wanted  the PV-list flag "restore" (False = readback / status, never written)
    restore True = will be written (wanted, and different from now unless ``only_changed`` is off)
    """
    rows = []
    for p in snapshot_pvs:
        cur = current.get(p["pv"]) or {}
        saved, cv = p.get("value"), cur.get("value")
        if not p.get("connected", True) or saved is None:
            status = "not saved"
        elif not cur.get("connected", False) or cv is None:
            status = "unreadable"
        elif values_equal(saved, cv):
            status = "same"
        else:
            status = "differs"
        wanted = bool(p.get("restore", True))
        writable = status == "differs" or (status == "same" and not only_changed)
        rows.append({
            "pv": p["pv"], "label": p.get("label", p["pv"]), "group": p.get("group") or "Other",
            "saved": saved, "saved_string": p.get("string"),
            "current": cv, "current_string": cur.get("string"), "units": p.get("units", ""),
            "status": status, "wanted": wanted, "restore": wanted and writable,
        })
    return rows


def apply_restore(rows, backend, order=None, stop=None, progress=None, timeout: float = 60.0,
                  workers: int = 8, verify: bool = True) -> list[dict]:
    """Write the rows with ``restore`` True.  Groups in ``order``; within a group in parallel.

    ``stop()`` -> True stops before the next group (a put already running cannot be cancelled).
    ``progress(done, total, text)`` is called after every PV.
    Returns one result per row: {pv, group, ok, message, written, after}.
    """
    todo = [r for r in rows if r.get("restore")]
    order = list(order or group_order([{"group": r["group"]} for r in todo]))
    for r in todo:
        if r["group"] not in order:
            order.append(r["group"])
    results, done, total = [], 0, len(todo)

    def _one(r):
        ok, msg = backend.write(r["pv"], r["saved"], timeout)
        after = None
        if ok and verify:
            back = backend.read([r["pv"]], 3.0).get(r["pv"]) or {}
            after = back.get("value")
            if after is not None and not values_equal(r["saved"], after):
                ok, msg = False, f"written, but it reads {format_value(after)}"
        return {"pv": r["pv"], "group": r["group"], "ok": ok, "message": msg,
                "written": r["saved"], "after": after}

    for g in order:
        batch = [r for r in todo if r["group"] == g]
        if not batch:
            continue
        if stop is not None and stop():
            results += [{"pv": r["pv"], "group": g, "ok": False, "message": "stopped before this group",
                         "written": r["saved"], "after": None} for r in batch]
            continue
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(batch)))) as ex:
            for res in ex.map(_one, batch):
                results.append(res)
                done += 1
                if progress:
                    progress(done, total, f"{g}: {res['pv']}")
    return results


# ── Storage ───────────────────────────────────────────────────────────────────

def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return ""


def _strip_id(doc: dict | None) -> dict | None:
    if doc is None:
        return None
    doc = dict(doc)
    if "_id" in doc:
        doc["id"] = str(doc.pop("_id"))
    return doc


class MemoryStore:
    """In-memory store with the same API as ``MongoStore`` (tests, dry runs)."""

    def __init__(self):
        self._cfg, self._snaps, self._log = {"entries": [], "energy_pv": "", "groups": list(GROUPS)}, {}, []

    def load_config(self) -> dict:
        cfg = json.loads(json.dumps(self._cfg))
        cfg["groups"] = normalize_groups(cfg.get("groups"), cfg["entries"])
        return cfg

    def save_config(self, entries, energy_pv: str = "", user: str = "", groups=None) -> None:
        entries = clean_entries(entries)
        self._cfg = {"entries": entries, "energy_pv": energy_pv.strip(),
                     "groups": normalize_groups(groups, entries)}

    def list_snapshots(self) -> list[dict]:
        out = [{k: v for k, v in s.items() if k != "pvs"} for s in self._snaps.values()]
        return sorted(out, key=lambda s: (s.get("energy_keV") is None, s.get("energy_keV") or 0, s.get("time", 0)))

    def get_snapshot(self, sid: str) -> dict | None:
        s = self._snaps.get(sid)
        return json.loads(json.dumps(s)) if s else None

    def add_snapshot(self, doc: dict) -> str:
        sid = uuid.uuid4().hex
        self._snaps[sid] = {**json.loads(json.dumps(doc)), "id": sid}
        return sid

    def update_snapshot(self, sid: str, fields: dict) -> None:
        self._snaps[sid].update(fields)

    def delete_snapshot(self, sid: str) -> None:
        self._snaps.pop(sid, None)

    def log(self, event: dict) -> None:
        self._log.append(event)


class MongoStore:
    CFG, SNAP, LOG = "beamline_settings_pvs", "beamline_settings", "beamline_settings_log"

    def __init__(self, db):
        self._db = db

    def load_config(self) -> dict:
        doc = self._db[self.CFG].find_one({"_id": "pv_list"}) or {}
        entries = clean_entries(doc.get("entries", []))
        return {"entries": entries, "energy_pv": doc.get("energy_pv", ""),
                "groups": normalize_groups(doc.get("groups"), entries)}

    def save_config(self, entries, energy_pv: str = "", user: str = "", groups=None) -> None:
        entries = clean_entries(entries)
        self._db[self.CFG].replace_one(
            {"_id": "pv_list"},
            {"_id": "pv_list", "entries": entries, "energy_pv": energy_pv.strip(),
             "groups": normalize_groups(groups, entries),
             "modified": time.time(), "modified_by": user or _user()},
            upsert=True)

    def list_snapshots(self) -> list[dict]:
        docs = [_strip_id(d) for d in self._db[self.SNAP].find({}, {"pvs": 0})]
        return sorted(docs, key=lambda s: (s.get("energy_keV") is None, s.get("energy_keV") or 0, s.get("time", 0)))

    def get_snapshot(self, sid: str) -> dict | None:
        return _strip_id(self._db[self.SNAP].find_one({"_id": _oid(sid)}))

    def add_snapshot(self, doc: dict) -> str:
        return str(self._db[self.SNAP].insert_one(dict(doc)).inserted_id)

    def update_snapshot(self, sid: str, fields: dict) -> None:
        self._db[self.SNAP].update_one({"_id": _oid(sid)}, {"$set": fields})

    def delete_snapshot(self, sid: str) -> None:
        self._db[self.SNAP].delete_one({"_id": _oid(sid)})

    def log(self, event: dict) -> None:
        self._db[self.LOG].insert_one(dict(event))


def _oid(sid: str):
    from bson import ObjectId
    try:
        return ObjectId(sid)
    except Exception:
        return sid


def connect(host: str, port: int, db_name: str, timeout_ms: int = 5000) -> MongoStore:
    """MongoStore for a profile's database (the same one that holds the runs)."""
    if not db_name:
        raise SettingsError("This profile has no MongoDB database (File > Connection Settings).")
    try:
        import pymongo
    except ImportError as exc:
        raise SettingsError("pymongo is not installed (pip install pymongo).") from exc
    try:
        client = pymongo.MongoClient(host or "localhost", int(port or 27017),
                                     serverSelectionTimeoutMS=timeout_ms)
        client.admin.command("ping")
    except Exception as exc:
        raise SettingsError(f"Cannot reach MongoDB at {host or 'localhost'}:{port}: {exc}") from exc
    return MongoStore(client[db_name])


def log_event(store, action: str, **info) -> None:
    """Audit entry in MongoDB and in ~/.easy_bluesky/beamline_settings_audit.jsonl."""
    event = {"time": time.time(), "user": _user(), "host": socket.gethostname(), "action": action, **info}
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, default=str) + "\n")
    except OSError:
        pass
    try:
        store.log(event)
    except Exception:
        pass
