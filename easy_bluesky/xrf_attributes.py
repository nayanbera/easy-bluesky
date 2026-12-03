"""Keep the PV prefix of the XRF detector in an areaDetector NDAttributes XML file current.

The file lists many PVs (motors, scalers, ...).  Only the attributes of the XRF detector --
names starting with ``XRF_`` -- carry the detector's IOC prefix, e.g.::

    <Attribute name="XRF_Gain" type="EPICS_PV" source="dp_dante1_xrd8:dante1:Gain_RBV" .../>
    <Attribute name="XRF_MCA_CalOffset" ... source="dp_dante1_xrd8:mca1.CALO" .../>

When a different detector comes from the pool the prefix changes (``dp_dante1_xrd8`` -> ...).
``replace_prefix`` swaps just that first ``:``-separated token in the XRF attributes and
leaves the rest of the file byte-for-byte unchanged (comments, other PVs, line endings).
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path

NAME_PREFIX = "XRF_"
BACKUP_DIR  = Path.home() / ".easy_bluesky" / "attr_backups"

_TAG_RE     = re.compile(r"<Attribute\b[^>]*>", re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_NAME_RE    = re.compile(r'\bname\s*=\s*"([^"]*)"')
_SOURCE_RE  = re.compile(r'(\bsource\s*=\s*")([^"]*)(")')


def ioc_prefix_from_mca(mca_prefix: str) -> str:
    """IOC prefix of an MCA record base: ``dp_dante1_xrd8:mca1`` -> ``dp_dante1_xrd8``."""
    p = (mca_prefix or "").strip().strip(":")
    return p.split(":", 1)[0] if ":" in p else p


def _xrf_tags(text: str, name_prefix: str = NAME_PREFIX):
    """Yield (match, name, source_match) for XRF attributes outside XML comments."""
    comments = [m.span() for m in _COMMENT_RE.finditer(text)]

    def in_comment(pos):
        return any(a <= pos < b for a, b in comments)

    for m in _TAG_RE.finditer(text):
        if in_comment(m.start()):
            continue
        tag = m.group(0)
        nm, sm = _NAME_RE.search(tag), _SOURCE_RE.search(tag)
        if nm and sm and nm.group(1).startswith(name_prefix):
            yield m, nm.group(1), sm


def find_prefixes(text: str, name_prefix: str = NAME_PREFIX) -> Counter:
    """Count the leading ``prefix:`` token of every XRF attribute source."""
    c: Counter = Counter()
    for _m, _name, sm in _xrf_tags(text, name_prefix):
        src = sm.group(2)
        if ":" in src:
            c[src.split(":", 1)[0]] += 1
    return c


def current_prefix(text: str, name_prefix: str = NAME_PREFIX) -> str | None:
    """The prefix the XRF attributes use now (the most common one), or None."""
    c = find_prefixes(text, name_prefix)
    return c.most_common(1)[0][0] if c else None


def replace_prefix(text: str, new: str, old: str | None = None,
                   name_prefix: str = NAME_PREFIX) -> tuple[str, int]:
    """Return (new_text, n_changed).  *old* defaults to the current XRF prefix.

    Only XRF attributes whose source starts with ``old:`` are touched."""
    new = new.strip().strip(":")
    if not new or ":" in new:
        raise ValueError("new prefix must be non-empty and contain no ':'")
    if old is None:
        old = current_prefix(text, name_prefix)
    if not old or old == new:
        return text, 0
    out, last, n = [], 0, 0
    for m, _name, sm in _xrf_tags(text, name_prefix):
        src = sm.group(2)
        if not src.startswith(old + ":"):
            continue
        tag = m.group(0)
        new_tag = (tag[:sm.start(2)] + new + src[len(old):] + tag[sm.end(2):])
        out.append(text[last:m.start()])
        out.append(new_tag)
        last = m.end()
        n += 1
    out.append(text[last:])
    return "".join(out), n


def backup_file(path: Path) -> Path:
    """Copy *path* to the local backup folder (not next to the file on a share)."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"{path.name}.{datetime.now():%Y%m%d_%H%M%S_%f}"
    shutil.copy2(path, dest)
    return dest


def update_file(path, new: str, old: str | None = None, backup: bool = True,
                name_prefix: str = NAME_PREFIX) -> dict:
    """Rewrite *path* with the XRF prefix changed.

    Returns {'old', 'new', 'changed', 'backup'}.  Nothing is written when there is
    nothing to change.  Line endings and encoding are preserved."""
    path = Path(path)
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    cur = old or current_prefix(text, name_prefix)
    new_text, n = replace_prefix(text, new, cur, name_prefix)
    res = {"old": cur, "new": new.strip().strip(":"), "changed": n, "backup": None}
    if n == 0:
        return res
    if backup:
        res["backup"] = str(backup_file(path))
    # Write next to the target and rename over it so a reader never sees a half-written file.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".xrfattr_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(new_text.encode("utf-8"))
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return res
