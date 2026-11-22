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


def _head_from_files() -> str:
    """Short commit read straight from ``.git`` (no git executable needed); "" if none."""
    for d in [Path(__file__).resolve().parent, *Path(__file__).resolve().parents]:
        git = d / ".git"
        if git.is_file():                       # worktree / submodule: "gitdir: <path>"
            try:
                git = (d / git.read_text().split("gitdir:", 1)[1].strip()).resolve()
            except Exception:
                return ""
        if git.is_dir():
            try:
                head = (git / "HEAD").read_text().strip()
                if not head.startswith("ref:"):
                    return head[:7]
                ref = head.split(None, 1)[1]
                p = git / ref
                if p.is_file():
                    return p.read_text().strip()[:7]
                for line in (git / "packed-refs").read_text().splitlines():
                    if line.endswith(" " + ref):
                        return line.split()[0][:7]
            except Exception:
                pass
            return ""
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
    else:
        info["commit"] = _head_from_files()     # git missing from PATH, or not a checkout
    short = f"v{info['version']}"
    if info["commit"]:
        short += f" · {info['commit']}{'+' if info['dirty'] else ''}"
    lines = [f"EasyBluesky {info['version']}"]
    if info["commit"]:
        extra = ", ".join(x for x in (info["branch"], info["date"]) if x)
        lines.append(f"Commit {info['commit']}" + (f" ({extra})" if extra else ""))
        if info["dirty"]:
            lines.append("Uncommitted local changes")
    else:
        lines.append("Commit unknown: this copy has no .git folder "
                     "(not a clone or editable install)")
    info["short"], info["tooltip"] = short, "\n".join(lines)
    _CACHE = info
    return info
