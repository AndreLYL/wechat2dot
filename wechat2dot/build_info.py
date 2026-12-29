"""Identify the code actually loaded by the worker, including source installs."""

import hashlib
from pathlib import Path

from . import __version__


def runtime_build():
    root = Path(__file__).resolve().parent.parent
    digest = hashlib.sha256()
    for package in ("wechat2dot", "wechat_dot_bridge"):
        for source in sorted((root / package).rglob("*.py")):
            if "node_modules" not in source.parts and not source.is_symlink():
                digest.update(source.relative_to(root).as_posix().encode("utf-8"))
                digest.update(b"\0")
                digest.update(source.read_bytes())
    return {"version": __version__, "code": digest.hexdigest()[:12]}
