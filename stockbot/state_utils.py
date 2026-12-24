"""Atomic file persistence helpers for trading state and token caches."""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Optional


def atomic_write_json(
    path: str,
    payload: Any,
    chmod_mode: Optional[int] = None,
    ensure_ascii: bool = False,
    indent: int = 2,
) -> None:
    """Atomically write JSON to ``path`` using temp file + fsync + os.replace."""
    if not path:
        return
    abs_path = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    base = os.path.basename(abs_path)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{base}.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=indent, ensure_ascii=ensure_ascii)
            f.flush()
            os.fsync(f.fileno())
        if chmod_mode is not None:
            try:
                os.chmod(tmp_path, chmod_mode)
            except OSError:
                pass
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
