"""Separate per-agent state while keeping old state.json files available for recovery."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def state_path(agent: str, value: str | Path | None, env_path: Path | None = None) -> Path:
    path = Path(value or "state.json").expanduser()
    if path.name == "state.json":
        path = path.with_name(f"state.{agent}.json")
    # A shell and a service can start in different working directories.
    # Keep custom paths as supplied, but anchor the default beside its config.
    if env_path is not None and path == Path(f"state.{agent}.json"):
        return env_path.absolute().parent / path
    return path


def read_channels(path: Path, agent: str) -> tuple[dict[str, dict[str, Any]], bool]:
    """Read the agent file, or import just its channels on first use."""
    legacy = path.with_name("state.json")
    migrate = path.name == f"state.{agent}.json" and not path.exists() and legacy.is_file()
    source = legacy if migrate else path
    if not source.is_file():
        return {}, False
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, False
    channels = data.get("channels") if isinstance(data, dict) else None
    if not isinstance(channels, dict):
        return {}, False

    # Both original writers saved their ID key even when a channel was reset.
    # Do not import a model/workdir from a record owned only by the other CLI.
    id_key = "thread_id" if agent == "codex" else "conversation_id"
    records = {
        cid: entry for cid, entry in channels.items()
        if isinstance(entry, dict) and (not migrate or id_key in entry)
    }
    return records, migrate
