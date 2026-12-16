"""easy_bluesky_common.py — shared RE-side helpers for EasyBluesky.

Uploaded next to re_startup_mongo.py on every RE Manager restart, so plan files
never carry their own copy of the scan-number logic.

Scan numbers
------------
The app stamps ``md["scan_num"]`` when a plan is queued.  That number can be stale
when the queueserver re-queues a finished plan (loop mode).  A number is *stale*
when a finished run already used it.  Everything below works on files in the
experiment directory (shared with the app over NFS):

    scan_nums.jsonl    one {"scan_num", "uid"} line per started run (written by re_startup_mongo)
    queued_scans.jsonl numbers reserved by the app at queue time (+ replacements made here)
    scans_log.json     one entry per finished run (legacy entries have no scan_num)
    plans_log.jsonl    the app's plan log

Plan origins
------------
Every plan upload made by the app ends with a call to ``record_plan_upload`` (appended
to the uploaded code), so the RE side knows which computer, user and source file a plan
came from.  Records are kept in memory and appended to ``plan_uploads.jsonl`` (default
``~/.easy_bluesky/plan_uploads.jsonl``, override with ``EASY_BLUESKY_PLAN_LOG``);
``get_plan_origins`` in re_startup_mongo.py hands them to every client.

Expected events (progress bar total)
------------------------------------
The Experiments tab shows "N / total events" and a time estimate when the run's start
document carries ``num_events`` (else bluesky's ``num_points``, which counts scan *points*).
Every plan states its total the same way:

    @expects_events(lambda a: a.num * a.num_frame)      # formula over the plan arguments
    def my_scan(detectors, *args, num, num_frame=1, md=None): ...

    md = declare_events(md, len(energy_values))          # total only known inside the body
    yield from open_run(md=md)

``eb_plan(events=...)`` does both the scan number and the total.  re_startup_mongo.py warns in
the console when a run starts without a total and when the declared and actual counts differ.

Use ``@eb_plan`` on plans that need the final number before ``open_run`` (e.g. to
build a file name).  Plans that only pass ``md`` on to a scan need nothing: the
RE preprocessor in re_startup_mongo.py corrects the number at ``open_run``.
"""

import functools
import inspect
import json
import os
import time
from types import SimpleNamespace


def exp_dir_from_md(md: dict) -> str:
    """RE-side experiment directory: remote_exp_dir, then exp_dir, then a local fallback."""
    md = md or {}
    return (md.get("remote_exp_dir") or md.get("exp_dir")
            or os.path.expanduser("~/.easy_bluesky/data"))


def _jsonl(path):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except Exception:
        return


def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def used_scan_nums(exp_dir: str) -> set:
    """Scan numbers already consumed by a started run in this experiment."""
    used = set()
    for e in _jsonl(os.path.join(exp_dir, "scan_nums.jsonl")):
        n = _as_int(e.get("scan_num"))
        if n is not None:
            used.add(n)
    for e in _jsonl(os.path.join(exp_dir, "plans_log.jsonl")):
        n = _as_int(e.get("scan_num"))
        if n is not None:
            used.add(n)
    # scans_log.json is a JSON list; entries written before scan_num was stored
    # count as having used 1..N (what the old len(entries)+1 counter produced).
    legacy = 0
    try:
        with open(os.path.join(exp_dir, "scans_log.json"), encoding="utf-8") as fh:
            entries = json.load(fh)
        for e in entries if isinstance(entries, list) else []:
            n = _as_int(e.get("scan_num")) if isinstance(e, dict) else None
            if n is None:
                legacy += 1
            else:
                used.add(n)
    except Exception:
        pass
    used.update(range(1, legacy + 1))
    return used


def reserved_scan_nums(exp_dir: str) -> set:
    out = set()
    for e in _jsonl(os.path.join(exp_dir, "queued_scans.jsonl")):
        n = _as_int(e.get("scan_num"))
        if n is not None:
            out.add(n)
    return out


def _append_jsonl(path: str, obj: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")
    except Exception:
        pass


def record_used(exp_dir: str, scan_num, uid: str = "") -> None:
    """Mark *scan_num* as consumed by the run *uid* (called when the run starts)."""
    n = _as_int(scan_num)
    if n is not None and exp_dir:
        _append_jsonl(os.path.join(exp_dir, "scan_nums.jsonl"),
                      {"scan_num": n, "uid": uid, "time": time.time()})


def fresh_scan_num(md: dict, exp_dir: str = None):
    """Return the scan number this run should use.

    The queued ``md["scan_num"]`` is kept unless a finished run already used it (or
    none was given); then the next free number is taken and reserved so neither the
    app nor another client hands it out again.  Never raises: on any error the
    queued number is returned unchanged.
    """
    md = md or {}
    queued = _as_int(md.get("scan_num"))
    try:
        d = exp_dir or exp_dir_from_md(md)
        used = used_scan_nums(d)
        if queued is not None and queued not in used:
            return queued
        new = max(used | reserved_scan_nums(d), default=0) + 1
        _append_jsonl(os.path.join(d, "queued_scans.jsonl"),
                      {"scan_num": new, "name": md.get("_queue_plan_name", ""),
                       "client_host": "re-manager", "queued_at": time.time()})
        return new
    except Exception:
        return queued


def declare_events(md, n):
    """Return a copy of ``md`` with ``md["num_events"] = n`` (events the run will produce).

    For plans that only know their total inside the body.  Ignored when ``n`` is not a
    positive number, so a failed calculation never stops a scan.
    """
    md = dict(md or {})
    try:
        n = int(n)
    except (TypeError, ValueError):
        return md
    if n >= 1:
        md["num_events"] = n
    return md


def _set_events_from_formula(bound, events) -> None:
    """Evaluate ``events(args)`` on the bound plan arguments and store it in md (in place)."""
    if events is None:
        return
    try:
        if "md" not in bound.arguments and "md" not in bound.signature.parameters:
            return                                   # plan has no md parameter
        args = SimpleNamespace(**bound.arguments)    # a.num, a.num_frame, a.args, ...
        md = declare_events(bound.arguments.get("md"), events(args))
        bound.arguments["md"] = md
    except Exception as exc:                         # a bad formula must never stop a scan
        print(f"[easy_bluesky_common] could not work out the expected events: {exc}")


def _wrap_plan(fn, events=None, scan_num=False):
    sig = inspect.signature(fn)

    @functools.wraps(fn)                             # keeps the signature the queueserver reads
    def wrapper(*args, **kwargs):
        try:
            bound = sig.bind_partial(*args, **kwargs)
            bound.apply_defaults()
            if scan_num:
                md = dict(bound.arguments.get("md") or {})
                md["scan_num"] = fresh_scan_num(md)
                bound.arguments["md"] = md
            _set_events_from_formula(bound, events)
            args, kwargs = bound.args, bound.kwargs
        except Exception:
            pass
        return (yield from fn(*args, **kwargs))

    return wrapper


def eb_plan(fn=None, *, events=None):
    """Decorator for plans: resolve ``md["scan_num"]`` before the plan body runs and,
    optionally, state the expected number of events (progress bar total).

        @eb_plan                                            # scan number only
        @eb_plan(events=lambda a: len(a.energies) * a.num_frame)

    Keeps the plan's signature (queueserver reads parameters from it) and stays a
    generator function.
    """
    def deco(f):
        return _wrap_plan(f, events=events, scan_num=True)
    return deco(fn) if fn is not None else deco


def expects_events(events):
    """Decorator: state a plan's expected number of events from its arguments.

        @expects_events(lambda a: a.num * a.num_frame)

    ``events`` receives a namespace of the plan's arguments (defaults applied; ``*args`` is
    ``a.args``) and returns the number of events the run will produce (one per
    ``trigger_and_read``).  Sets ``md["num_events"]`` before the body runs.  Does not touch
    the scan number, so it is safe to add to plans that resolve it themselves.
    Put it closest to the ``def`` (below ``@parameter_annotation_decorator``).
    """
    def deco(f):
        return _wrap_plan(f, events=events, scan_num=False)
    return deco


# ── Plan upload provenance ───────────────────────────────────────────────────

_PLAN_ORIGINS: dict = {}
_ORIGINS_LOADED = False


def plan_log_path() -> str:
    return (os.environ.get("EASY_BLUESKY_PLAN_LOG")
            or os.path.join(os.path.expanduser("~"), ".easy_bluesky", "plan_uploads.jsonl"))


def _apply_upload(names, e: dict) -> None:
    """Fold one upload record into the in-memory registry (latest wins; the previous
    upload from a different host or source is kept as ``previous``)."""
    for n in names:
        rec = {"host": e.get("host", ""), "user": e.get("user", ""),
               "source": e.get("source", ""), "time": e.get("time")}
        prev = _PLAN_ORIGINS.get(n)
        if prev:
            if (prev.get("host"), prev.get("source")) != (rec["host"], rec["source"]):
                rec["previous"] = {k: prev.get(k) for k in ("host", "user", "source", "time")}
            elif prev.get("previous"):
                rec["previous"] = prev["previous"]
        _PLAN_ORIGINS[n] = rec


def _load_plan_origins() -> None:
    global _ORIGINS_LOADED
    if _ORIGINS_LOADED:
        return
    _ORIGINS_LOADED = True
    for e in _jsonl(plan_log_path()):
        _apply_upload(e.get("names") or [], e)


def record_plan_upload(names, host: str = "", user: str = "", source: str = "") -> None:
    """Remember that *names* were uploaded from *host* (by *user*, from *source*)."""
    try:
        _load_plan_origins()
        e = {"time": time.time(), "host": host, "user": user, "source": source,
             "names": list(names)}
        _apply_upload(e["names"], e)
        _append_jsonl(plan_log_path(), e)
    except Exception:
        pass


def plan_origins() -> dict:
    """{plan_name: {host, user, source, time[, previous]}} for every recorded upload."""
    try:
        _load_plan_origins()
    except Exception:
        pass
    return {k: dict(v) for k, v in _PLAN_ORIGINS.items()}


# ── Plan source archive (download all plans from the RE computer) ─────────────
#
# Plans sent with script_upload exist only in the worker's memory and Python cannot
# give their source back (co_filename is "<string>").  So every script the worker
# executes is saved here, and collect_plan_sources() can later hand the text of every
# live plan back to the app.  Plans uploaded before this was installed have no saved
# source and are reported as missing.

def plan_source_dir() -> str:
    return (os.environ.get("EASY_BLUESKY_PLAN_SOURCES")
            or os.path.join(os.path.expanduser("~"), ".easy_bluesky", "plan_sources"))


def _defined_names(code: str) -> list:
    import ast
    try:
        tree = ast.parse(code)
    except Exception:
        return []
    return [n.name for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def archive_uploaded_script(script) -> str:
    """Save an uploaded script (once per distinct content).  Returns the file or ''."""
    import hashlib
    try:
        if not isinstance(script, str) or not script.strip():
            return ""
        d = plan_source_dir()
        os.makedirs(d, exist_ok=True)
        h = hashlib.sha1(script.encode("utf-8", "replace")).hexdigest()[:10]
        for f in os.listdir(d):
            if f.endswith(f"_{h}.py"):
                return os.path.join(d, f)
        path = os.path.join(d, f"{time.strftime('%Y%m%d_%H%M%S')}_{h}.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(script)
        return path
    except Exception:
        return ""


def install_script_capture() -> bool:
    """Make the queue-server worker archive every script_upload it executes successfully."""
    import sys
    try:
        mod = sys.modules.get("bluesky_queueserver.manager.worker")
        if mod is None:
            import bluesky_queueserver.manager.worker as mod
        orig = getattr(mod, "load_script_into_existing_nspace", None)
        if orig is None or getattr(orig, "_eb_capture", False):
            return False

        @functools.wraps(orig)
        def wrapper(*args, **kwargs):
            result = orig(*args, **kwargs)           # raises on a failing script: not archived
            archive_uploaded_script(kwargs.get("script"))
            return result

        wrapper._eb_capture = True
        mod.load_script_into_existing_nspace = wrapper
        return True
    except Exception:
        return False


def _archived_scripts() -> list:
    """[(filename, text, defined_names)] oldest first."""
    d = plan_source_dir()
    out = []
    try:
        for f in sorted(os.listdir(d)):
            if not f.endswith(".py"):
                continue
            try:
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    text = fh.read()
            except Exception:
                continue
            out.append((f, text, _defined_names(text)))
    except Exception:
        pass
    return out


def collect_plan_sources(ns: dict) -> dict:
    """The source of every user plan in namespace *ns*.

    Returns {"files": {relpath: text}, "plans": {name: {kind, file, origin}},
    "missing": [{"name", "origin"}]}.  A plan defined in a real file (kind "file") is
    read from that file; one from script_upload (kind "upload") comes from the newest
    archived script that defines it; otherwise it is "missing".
    """
    files, plans, missing = {}, {}, []
    try:
        origins = plan_origins()
    except Exception:
        origins = {}
    archive = _archived_scripts()
    for name, obj in sorted(ns.items()):
        if name.startswith("_") or not callable(obj):
            continue
        try:
            fn = inspect.unwrap(obj)
        except Exception:
            fn = obj
        if not inspect.isgeneratorfunction(fn):
            continue
        if (getattr(obj, "__module__", "") or "").startswith("bluesky."):
            continue
        code = getattr(fn, "__code__", None)
        path = getattr(code, "co_filename", "") or ""
        origin = origins.get(name)
        if path and os.path.isfile(path):
            if "site-packages" in path or "/lib/python" in path:
                continue                              # a library, not a user plan
            rel = "files/" + os.path.basename(path)
            if rel not in files:
                try:
                    with open(path, encoding="utf-8") as fh:
                        files[rel] = fh.read()
                except Exception:
                    missing.append({"name": name, "origin": origin})
                    continue
            plans[name] = {"kind": "file", "file": rel, "path": path, "origin": origin}
            continue
        hit = None
        for fname, text, defined in archive:          # newest definition wins
            if name in defined:
                hit = (fname, text)
        if hit is None:
            missing.append({"name": name, "origin": origin})
            continue
        rel = "uploaded/" + hit[0]
        files[rel] = hit[1]
        plans[name] = {"kind": "upload", "file": rel, "path": "", "origin": origin}
    return {"files": files, "plans": plans, "missing": missing}

