"""A record, written beside each output workbook, of exactly what produced it."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any


def engine_identity() -> dict[str, str | None]:
    """Report the installed package version and, from a checkout, its commit."""
    try:
        version: str | None = metadata.version("conversion-agent")
    except metadata.PackageNotFoundError:
        version = "unknown"
    try:
        completed = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        git_sha = completed.stdout.strip() if completed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        git_sha = None
    return {"version": version, "git_sha": git_sha or None}


def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def manifest_path(output_path: Path) -> Path:
    return output_path.with_name(output_path.name + ".manifest.json")


def write_manifest(output_path: Path, document: dict[str, Any]) -> Path:
    path = manifest_path(output_path)
    stamped = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **document}
    path.write_text(json.dumps(stamped, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path
