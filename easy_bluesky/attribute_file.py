"""Read, validate and write areaDetector NDAttributes XML files (``*_Attributes.xml``).

A file is a flat list of ``<Attribute .../>`` elements and ``<!--section comments-->``::

    <Attributes>
      <!--Beamline motors-->
      <Attribute name="Sx" type="EPICS_PV" source="15IDD:maxv9.RBV" dbrtype="DBR_NATIVE" description="..."/>
    </Attributes>

The file is represented as a list of items::

    {"kind": "attr",    "fields": {"name": ..., "type": ..., "source": ..., ...}}
    {"kind": "comment", "text": "Beamline motors"}

Unknown XML attributes of an <Attribute> are kept (in ``fields``) and written back.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import quoteattr

FIELD_ORDER = ("name", "type", "source", "dbrtype", "datatype", "addr", "description")
REQUIRED    = ("name", "type", "source")
TYPES       = ("EPICS_PV", "PARAM", "FUNCTION", "CONSTANT")
DBR_TYPES   = ("DBR_NATIVE", "DBR_STRING", "DBR_CHAR", "DBR_SHORT", "DBR_ENUM",
               "DBR_LONG", "DBR_FLOAT", "DBR_DOUBLE")
DATATYPES   = ("INT", "DOUBLE", "STRING")
BACKUP_DIR  = Path.home() / ".easy_bluesky" / "attr_backups"

_PV_OK = re.compile(r"^[A-Za-z0-9_:.\-\[\]<>{}$#;,/+%@|~ ]+$")


def new_attr(**fields) -> dict:
    base = {"name": "", "type": "EPICS_PV", "source": "", "dbrtype": "DBR_NATIVE",
            "description": ""}
    base.update(fields)
    return {"kind": "attr", "fields": base}


def new_comment(text: str = "New section") -> dict:
    return {"kind": "comment", "text": text}


def parse(text: str) -> list:
    """Parse the XML text into items.  Raises ValueError on a file that is not an
    ``<Attributes>`` document (e.g. the HDF5 ``layout.xml``)."""
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    try:
        root = ET.fromstring(text.encode("utf-8"), parser=parser)
    except ET.ParseError as e:
        raise ValueError(f"not valid XML: {e}") from e
    if root.tag != "Attributes":
        raise ValueError(f"not an attributes file (root element is <{root.tag}>)")
    items = []
    for el in root:
        if el.tag is ET.Comment:
            items.append({"kind": "comment", "text": el.text or ""})
        elif el.tag == "Attribute":
            items.append({"kind": "attr", "fields": dict(el.attrib)})
        else:
            raise ValueError(f"unsupported element <{el.tag}>")
    return items


def _ordered(fields: dict) -> list:
    known = [k for k in FIELD_ORDER if k in fields]
    rest = [k for k in fields if k not in FIELD_ORDER]
    return known + rest


def serialize(items: list) -> str:
    """Items -> XML text (one element per line, fixed attribute order)."""
    lines = ['<?xml version="1.0" ?>', "<Attributes>"]
    for it in items:
        if it["kind"] == "comment":
            txt = it["text"].replace("--", "- -")      # '--' is not allowed in comments
            lines.append(f"  <!--{txt}-->")
            continue
        f = it["fields"]
        parts = []
        for k in _ordered(f):
            v = f[k]
            if v == "" and k not in REQUIRED:          # drop empty optional fields
                continue
            parts.append(f"{k}={quoteattr(str(v))}")
        lines.append("  <Attribute " + " ".join(parts) + "/>")
    lines.append("</Attributes>")
    return "\n".join(lines) + "\n"


def validate(items: list) -> dict:
    """Return {item_index: (level, message)} with level 'error' or 'warn'."""
    problems: dict = {}
    seen: dict = {}
    for i, it in enumerate(items):
        if it["kind"] != "attr":
            continue
        f = it["fields"]
        name = f.get("name", "").strip()
        typ, src = f.get("type", ""), f.get("source", "").strip()
        errors, warns = [], []
        if not name:
            errors.append("name is empty")
        elif not re.match(r"^[A-Za-z0-9_]+$", name):
            warns.append("name should only contain letters, digits and '_' "
                         "(it becomes a data key)")
        if name in seen:
            warns.append(f"duplicate name (first at row {seen[name] + 1}): only one of "
                         "them ends up in the data")
        elif name:
            seen[name] = i
        if typ not in TYPES:
            errors.append(f"unknown type '{typ}'")
        if not src and typ != "CONSTANT":
            errors.append("source is empty")
        elif typ == "EPICS_PV" and src and not _PV_OK.match(src):
            warns.append("PV name has unusual characters")
        if typ == "EPICS_PV" and f.get("dbrtype") and f["dbrtype"] not in DBR_TYPES:
            warns.append(f"unknown dbrtype '{f['dbrtype']}'")
        if errors or warns:
            problems[i] = ("error" if errors else "warn", "; ".join(errors + warns))
    return problems


def is_attribute_file(path) -> bool:
    """True if *path* is an ``<Attributes>`` XML file (cheap check on the root tag)."""
    try:
        head = Path(path).read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return False
    return re.search(r"<Attributes\b", head) is not None


def list_attribute_files(folder) -> list:
    """Attribute XML files in *folder*, sorted by name."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.glob("*.xml") if is_attribute_file(p)),
                  key=lambda p: p.name.lower())


def file_stamp(path) -> tuple:
    st = Path(path).stat()
    return (st.st_mtime_ns, st.st_size)


def backup_file(path) -> Path:
    path = Path(path)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"{path.name}.{datetime.now():%Y%m%d_%H%M%S_%f}"
    shutil.copy2(path, dest)
    return dest


def write_atomic(path, text: str, backup: bool = True) -> str | None:
    """Write *text* to *path* (temp file + rename).  Returns the backup path or None."""
    path = Path(path)
    bak = str(backup_file(path)) if backup and path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".attrs_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        if path.exists():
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
    return bak


def merge_into(items: list, new_attrs: list) -> tuple:
    """Add/replace attributes (by name) in *items*; returns (items, n_added, n_replaced).
    Replaced entries keep their position; new ones are appended at the end."""
    items = [dict(it, fields=dict(it["fields"])) if it["kind"] == "attr" else dict(it)
             for it in items]
    index = {it["fields"].get("name"): i for i, it in enumerate(items) if it["kind"] == "attr"}
    added = replaced = 0
    for a in new_attrs:
        name = a["fields"].get("name")
        if name in index:
            items[index[name]]["fields"] = dict(a["fields"])
            replaced += 1
        else:
            items.append({"kind": "attr", "fields": dict(a["fields"])})
            index[name] = len(items) - 1
            added += 1
    return items, added, replaced
