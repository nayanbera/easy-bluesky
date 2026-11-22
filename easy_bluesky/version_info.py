"""version_info.py — which EasyBluesky is this?  Package version plus the git commit.

The commit is read once at start-up from the checkout the code runs from (an editable
install or a clone); an installed copy without a ``.git`` folder shows only the version.
"""

import subprocess
from pathlib import Path

_CACHE = None


def _git(*args) -> str:
    try:
        r = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), *args],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def package_version() -> str:
    try:
        from importlib.metadata import version
        return version("easy-bluesky")
    except Exception:
        from . import __version__
        return __version__


def get_version_info() -> dict:
    """{"version", "commit", "dirty", "date", "branch", "short", "tooltip"}."""
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    info = {"version": package_version(), "commit": "", "dirty": False,
            "date": "", "branch": ""}
    if _git("rev-parse", "--is-inside-work-tree") == "true":
        info["commit"] = _git("rev-parse", "--short", "HEAD")
        info["date"] = _git("log", "-1", "--format=%cd", "--date=format:%Y-%m-%d %H:%M")
        info["branch"] = _git("rev-parse", "--abbrev-ref", "HEAD")
        info["dirty"] = bool(_git("status", "--porcelain", "--untracked-files=no", "--", "."))
    short = f"v{info['version']}"
    if info["commit"]:
        short += f" · {info['commit']}{'+' if info['dirty'] else ''}"
    lines = [f"EasyBluesky {info['version']}"]
    if info["commit"]:
        lines.append(f"Commit {info['commit']} ({info['branch']}), {info['date']}")
        if info["dirty"]:
            lines.append("Uncommitted local changes")
    else:
        lines.append("Not running from a git checkout")
    info["short"], info["tooltip"] = short, "\n".join(lines)
    _CACHE = info
    return info
