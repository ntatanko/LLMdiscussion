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
from .convert import original_of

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
        raise T.NotFound(slug)
    return d


def load_project(slug: str) -> dict:
    d = project_dir(slug)
    return json.loads((d / META).read_text()) | {"slug": d.name}  # the folder name is the id, as for chats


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
    out = []
    for f in sorted(base.rglob("*")):
        if f.is_file() and f.name not in (".keep", ".DS_Store"):
            rel = str(f.relative_to(base.parent))
            o = original_of(base.parent, rel)
            out.append({"path": rel, "size": f.stat().st_size} | ({"original": o} if o else {}))
    return out


def safe_file(slug: str, rel: str) -> Path:
    """A path inside the project's context/ (rel like 'context/x.md' or 'x.md')."""
    base = (project_dir(slug) / "context").resolve()
    p = (base / rel.removeprefix("context/")).resolve()
    if base not in p.parents:
        raise ValueError("path outside the project's context/")
    return p


def trash_file(slug: str, f: Path) -> Path | None:
    """Move a shared file or folder to chats/.trash/project-files/<project>/ before it is deleted or replaced
    (a project has no git history)."""
    if not f.exists():
        return None
    dest = T.THEMES_DIR / T.TRASH / "project-files" / slug
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"{f.stem}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}{f.suffix}"
    shutil.move(str(f), str(out))
    return out


def note_new_files(slug: str, rels: list[str], replaced: tuple | list = ()) -> None:
    """Flag files added to the project as new for the next round of each of its chats that has started.
    replaced: folders (context/app/) that were just replaced: earlier marks inside them are dropped."""
    for c in chats_of(slug):
        nums = T.list_round_numbers(T.theme_dir(c))

        def note(theme):
            old = {p: n for p, n in (theme.get("file_added") or {}).items()
                   if not any(p.startswith(f"{LINK}/{r}") for r in replaced)}
            theme["file_added"] = old | ({f"{LINK}/{r}": nums[-1] + 1 for r in rels} if nums else {})
        T.update_theme(c, note)


def prune_chats(slug: str) -> None:
    """After shared files went away or were renamed: the chats drop their pins and "new file" marks for them."""
    for c in chats_of(slug):
        have = [f["path"] for f in T.list_files(c)]
        there = lambda p: not p.startswith(f"{LINK}/") or p in have or (  # noqa: E731
            p.endswith("/") and any(h.startswith(p) for h in have))

        def prune(theme):
            theme["pinned"] = [p for p in theme.get("pinned", []) if there(p)]
            theme["file_added"] = {p: n for p, n in (theme.get("file_added") or {}).items() if there(p)}
        T.update_theme(c, prune)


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
            try:
                p = json.loads((d / META).read_text())
                out.append({"slug": d.name, "title": p["title"], "created": p.get("created", ""),
                            "chats": [t["slug"] for t in chats if t.get("project") == d.name]})
            except (OSError, ValueError, KeyError, TypeError) as e:
                T.warn_once(f"project {d.name} left out of the list: {META} is not readable ({type(e).__name__}: {e})")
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
            theme["file_added"] = {x: n for x, n in (theme.get("file_added") or {}).items() if not x.startswith(f"{LINK}/")}
        if slug is None:
            theme.pop("project", None)
        else:
            os.symlink(os.path.relpath(projects_root() / slug, d), link)
            theme["project"] = slug
    theme = T.update_theme(chat, change)
    if slug is not None:
        T.ignore_path(d, f"/{LINK}")  # the shared files are not this chat's to snapshot or revert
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
