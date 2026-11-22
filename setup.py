"""setup.py — only adds a build step that records the git commit in the installed package.

All metadata lives in pyproject.toml.  ``pip install .`` or ``pip install git+https://…``
builds from a checkout, so the commit can be written into ``easy_bluesky/_build_info.py``
of the built copy; ``easy_bluesky.version_info`` shows it in the status bar.
"""

import subprocess
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

HERE = Path(__file__).resolve().parent


def _git(*args):
    try:
        r = subprocess.run(["git", "-C", str(HERE), *args], capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


class build_py_with_commit(build_py):
    def run(self):
        super().run()
        commit = _git("rev-parse", "--short", "HEAD")
        if not commit:
            return
        info = {
            "commit": commit,
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "date": _git("log", "-1", "--format=%cd", "--date=format:%Y-%m-%d %H:%M"),
            "dirty": bool(_git("status", "--porcelain", "--untracked-files=no")),
        }
        out = Path(self.build_lib) / "easy_bluesky" / "_build_info.py"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("# generated at build time by setup.py\nINFO = %r\n" % (info,))


setup(cmdclass={"build_py": build_py_with_commit})
