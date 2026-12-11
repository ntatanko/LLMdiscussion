"""Projects: a group of chats that share files and instructions, each with its own discussion.

Layout (inside the chats folder):
  .projects/<slug>/project.json   title, instructions, pinned files
  .projects/<slug>/context/       shared files
  <chat>/project -> ../.projects/<slug>   a relative symlink in every chat of the project

The symlink is the whole integration: everything that reads a chat's files (prompts, the
Scout, the advisor, the estimate, each turn's copy of the chat) sees the shared files as
project/context/..., and the files exist once. themes.py reads project.json through the link.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import themes as T

PROJECTS = ".projects"
META = "project.json"
LINK = "project"  # name of the symlink in a chat folder

_LOCK = threading.RLock()


def projects_root() -> Path:
    return T.THEMES_DIR / PROJECTS


def project_dir(slug: str) -> Path:
    root = projects_root().resolve()
    d = (root / slug).resolve()
    if d.parent != root or not (d / META).exists():
        raise KeyError(slug)
    return d


def load_project(slug: str) -> dict:
    return json.loads((project_dir(slug) / META).read_text())


def save_project(p: dict) -> None:
    d = projects_root() / p["slug"]
    with _LOCK:
        tmp = d / f".{META}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(p, indent=2, ensure_ascii=False))
        tmp.replace(d / META)


def create_project(title: str, instructions: str = "") -> dict:
    root = projects_root()
    root.mkdir(parents=True, exist_ok=True)
    base = T.slugify(title)
    with _LOCK:
        slug, i = base, 2
        while (root / slug).exists():
            slug, i = f"{base}-{i}", i + 1
        d = root / slug
        (d / "context").mkdir(parents=True)
        p = {"slug": slug, "title": title, "instructions": instructions, "pinned": [],
             "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
        save_project(p)
    return p


def update_project(slug: str, change) -> dict:
    with _LOCK:
        p = load_project(slug)
        change(p)
        save_project(p)
        return p


def project_files(slug: str) -> list[dict]:
    base = project_dir(slug) / "context"
    return [{"path": str(f.relative_to(base.parent)), "size": f.stat().st_size}
            for f in sorted(base.rglob("*")) if f.is_file() and f.name not in (".keep", ".DS_Store")]


def safe_file(slug: str, rel: str) -> Path:
    """A path inside the project's context/ (rel like 'context/x.md' or 'x.md')."""
    base = (project_dir(slug) / "context").resolve()
    p = (base / rel.removeprefix("context/")).resolve()
    if base != p and base not in p.parents:
        raise ValueError("path outside the project's context/")
    return p


def chats_of(slug: str) -> list[str]:
    return [t["slug"] for t in T.list_themes() if t.get("project") == slug]


def list_projects() -> list[dict]:
    root = projects_root()
    if not root.is_dir():
        return []
    chats = T.list_themes()
    out = []
    for d in sorted(root.iterdir()):
        if (d / META).exists():
            p = json.loads((d / META).read_text())
            out.append({"slug": p["slug"], "title": p["title"], "created": p.get("created", ""),
                        "chats": [t["slug"] for t in chats if t.get("project") == p["slug"]]})
    out.sort(key=lambda p: p["created"], reverse=True)
    return out


def set_chat_project(chat: str, slug: str | None) -> dict:
    """Put a chat into a project (slug), or take it out (None). Returns the chat's settings."""
    if slug is not None:
        project_dir(slug)  # KeyError if unknown
    d = T.theme_dir(chat)
    link = d / LINK
    if link.exists() and not link.is_symlink():
        raise ValueError(f"the chat already has a folder named '{LINK}'")

    def change(theme):
        if link.is_symlink():
            link.unlink()
        if theme.get("project") != slug:  # pins of the old project's files no longer resolve
            theme["pinned"] = [x for x in theme.get("pinned", []) if not x.startswith(f"{LINK}/")]
        if slug is None:
            theme.pop("project", None)
        else:
            os.symlink(os.path.relpath(projects_root() / slug, d), link)
            theme["project"] = slug
    theme = T.update_theme(chat, change)
    gi = d / ".gitignore"  # the shared files are not this chat's to snapshot or revert
    if slug is not None and gi.exists() and f"/{LINK}" not in gi.read_text().split():
        gi.write_text(gi.read_text().rstrip("\n") + f"\n/{LINK}\n")
    return theme


def delete_project(slug: str) -> list[str]:
    """Take every chat out of the project, then move the project to chats/.trash. Returns the chats."""
    d = project_dir(slug)
    chats = chats_of(slug)
    for c in chats:
        set_chat_project(c, None)
    trash = T.THEMES_DIR / ".trash" / "projects"
    trash.mkdir(parents=True, exist_ok=True)
    shutil.move(str(d), str(trash / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"))
    return chats
