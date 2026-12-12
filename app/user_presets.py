"""Presets the user saved from a chat's participants.

Kept in one JSON file next to the chats (chats/.presets.json), so they survive
container rebuilds and every chat sees the same list. A saved preset holds the
whole lineup: name, role, role prompt, CLI, model and effort of each seat.
"""
from __future__ import annotations

import re
import time

from . import themes as T

FIELDS = ("name", "backend", "model", "effort", "role", "role_prompt")
MAX_PRESETS = 100


def _file():
    return T.THEMES_DIR / ".presets.json"


def list_presets() -> dict:
    try:
        return T.read_json(_file(), {}, tries=3)
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    T.THEMES_DIR.mkdir(exist_ok=True)
    T.write_json(_file(), data)


def save_preset(label: str, participants: list[dict]) -> dict:
    """Save (or overwrite one with the same name) and return the stored preset."""
    label = label.strip()
    if not label:
        raise ValueError("preset name is empty")
    data = list_presets()
    pid = next((k for k, v in data.items() if v["label"].lower() == label.lower()), None)
    if pid is None:
        if len(data) >= MAX_PRESETS:
            raise ValueError(f"at most {MAX_PRESETS} saved presets")
        base = "u-" + (re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40] or "preset")
        pid, i = base, 2
        while pid in data:
            pid, i = f"{base}-{i}", i + 1
    data[pid] = {"label": label, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "participants": [{k: p.get(k, "") for k in FIELDS} for p in participants]}
    _write(data)
    return {"id": pid, **data[pid]}


def delete_preset(pid: str) -> None:
    data = list_presets()
    if pid not in data:
        raise T.NotFound(pid)
    del data[pid]
    _write(data)
