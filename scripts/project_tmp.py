#!/usr/bin/env python3
"""Resolve umcp's disposable temp/cache root for Make and shell workflows."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile

PROJECT = "umcp"


def absolute(path: str | None) -> pathlib.Path | None:
    if not path:
        return None
    value = pathlib.Path(path).expanduser()
    if not value.is_absolute():
        raise ValueError(f"temp override must be absolute: {path!r}")
    return value


def usable(path: pathlib.Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path.is_dir() and os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


def main() -> int:
    base_override = absolute(os.environ.get("PROJECT_TMP_BASE"))
    root_override = absolute(os.environ.get("PROJECT_TMP_ROOT"))
    if root_override is not None and root_override.name != PROJECT:
        raise ValueError(f"PROJECT_TMP_ROOT must end in /{PROJECT}")
    if base_override is not None:
        base_root = base_override / PROJECT
        if root_override is not None and root_override != base_root:
            raise ValueError("PROJECT_TMP_BASE and PROJECT_TMP_ROOT select different roots")
        root = root_override or base_root
    elif root_override is not None:
        root = root_override
    else:
        if os.environ.get("CI"):
            candidates = [absolute(os.environ.get("RUNNER_TEMP")), absolute(os.environ.get("ORIGINAL_TMPDIR"))]
        else:
            candidates = [pathlib.Path("/workspace/tmp"), absolute(os.environ.get("ORIGINAL_TMPDIR"))]
        candidates.append(pathlib.Path(tempfile.gettempdir()))
        root = next((candidate / PROJECT for candidate in candidates if candidate and usable(candidate)), None)
        if root is None:
            raise ValueError("no writable temporary base found")
    if not usable(root):
        raise ValueError(f"temporary root is not writable: {root}")
    print(root)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as exc:
        print(f"project_tmp.py: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
