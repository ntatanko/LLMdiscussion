"""Add a whole folder (usually code) to a chat or project, as context/<folder>/..., subfolders kept.

The browser sends the files: the app can't open a path on the computer itself (in Docker it doesn't
see it). Left out, and reported: version control, dependencies and build output, files the folder's
own .gitignore covers, likely secrets, lock files, binaries and very big files. The page applies
RULES before sending, so node_modules is never uploaded; everything is checked here again.

Adding the same folder again replaces it.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from . import convert as CV
from . import themes as T

# sent to the page too (GET /api/catalog); the patterns must work in Python and in JavaScript,
# and are matched against the lower-case name
RULES = {
    "dirs": [".git", ".hg", ".svn", "node_modules", "bower_components", ".venv", "venv", "__pycache__", "site-packages",
             ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".gradle", ".idea", ".vs", ".next", ".nuxt", ".cache",
             ".terraform", "dist", "build", "target", "deriveddata", "pods", "coverage", ".ssh", ".aws", ".gnupg"],
    "secret": r"^(\.env(?!\.(example|sample|template)$)(\..*)?|.*\.(pem|key|p12|pfx|jks|keystore|kdbx)|id_(rsa|dsa|ecdsa|ed25519)"
              r"|\.npmrc|\.pypirc|\.netrc|\.git-credentials|\.htpasswd|credentials(\.json)?|\.app-secret|secrets?\.(json|ya?ml|toml|env))$",
    "generated": r"^(package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|pipfile\.lock"
                 r"|cargo\.lock|composer\.lock|gemfile\.lock|go\.sum|.*\.min\.(js|css)|.*\.map|\.ds_store|thumbs\.db)$",
    "max_file": 2_000_000,
    "max_files": 3000,
    "max_total": 60_000_000,
}
DOCS = CV.OFFICE | {".pdf"}  # binary, but worth keeping
WHY = {"dirs": "dependencies, build output and version control", "secret": "may hold passwords or keys",
       "generated": "lock files and generated files", "big": "over 2 MB", "ignored": "listed in .gitignore",
       "binary": "pictures and other binary files"}


class BadFolder(ValueError):
    """Shown to the user; nothing was changed."""


def skip_reason(rel: str, size: int = 0) -> str | None:
    """Why this path (folder/sub/name) is left out, as a key of WHY. The chosen folder itself is never skipped."""
    parts = rel.lower().split("/")
    if ".git" in parts or any(p in RULES["dirs"] for p in parts[1:-1]):
        return "dirs"
    for k in ("secret", "generated"):
        if re.search(RULES[k], parts[-1]):
            return k
    return "big" if size > RULES["max_file"] else None


def _clean(rel: str) -> str:
    parts = rel.replace("\\", "/").split("/")
    if len(parts) < 2 or any(p in ("", ".", "..") or "\0" in p for p in parts):
        raise BadFolder(f"bad path in the folder: {rel[:200]!r}")
    return "/".join(parts)


def _hashes(d: Path) -> dict[str, str]:
    return {str(p.relative_to(d)): hashlib.sha1(p.read_bytes()).hexdigest() for p in d.rglob("*") if p.is_file()}


def add_folders(base: Path, items: list[tuple[str, object]], keep_old=None) -> dict:
    """Put the files into base/context/<folder>/ (base: a chat or project folder).
    items: (path starting with the folder's name, open binary file).
    keep_old(path): takes the folder that is being replaced; None: it is deleted.
    Returns {folders: [{path, files, changed, replaced}], skipped: {reason: [paths]}, warnings}."""
    if len(items) > RULES["max_files"]:
        raise BadFolder(f"{len(items)} files is too many (the limit is {RULES['max_files']}). Add a smaller folder.")
    skipped: dict[str, list[str]] = {}
    warnings: list[str] = []
    stage = T.THEMES_DIR / T.TRASH / "uploads" / uuid.uuid4().hex
    ctx = stage / "context"
    ctx.mkdir(parents=True)
    try:
        total = 0
        for rel, f in items:
            rel = _clean(rel)
            why = skip_reason(rel)
            data = b"" if why else f.read(RULES["max_file"] + 1)
            why = why or skip_reason(rel, len(data))
            if not why and b"\0" in data[:4096] and Path(rel).suffix.lower() not in DOCS:
                why = "binary"
            if why:
                skipped.setdefault(why, []).append(rel)
                continue
            total += len(data)
            if total > RULES["max_total"]:
                raise BadFolder(f"the folder has more than {RULES['max_total'] // 1_000_000} MB of files. Add a smaller folder.")
            dest = ctx / rel
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            except OSError as e:
                raise BadFolder(f"can't save {rel[:200]!r}: {e.strerror}") from e
        tops = sorted(p for p in ctx.iterdir() if p.is_dir())
        for top in tops:
            for rel in _ignored(top):
                (top / rel).unlink(missing_ok=True)
                skipped.setdefault("ignored", []).append(f"{top.name}/{rel}")
            for p in sorted(top.rglob("*")):
                if p.suffix.lower() in CV.OFFICE and p.is_file():
                    try:
                        CV.convert_in_place(stage, str(p.relative_to(stage)))
                    except CV.CantConvert as e:
                        warnings.append(f"{e}. It was added as it is, but models can't read it.")
        tops = [t for t in tops if any(p.is_file() for p in t.rglob("*"))]
        if not tops:
            raise BadFolder("there is nothing to add: every file in the folder is left out (" +
                            "; ".join(WHY[k] for k in skipped) + ")" if skipped else "the folder is empty")
        for top in tops:
            if (base / "context" / top.name).is_file():
                raise BadFolder(f"there is already a file named {top.name!r}")
        folders = []
        for top in tops:
            dest = base / "context" / top.name
            old, new = _hashes(dest) if dest.is_dir() else {}, _hashes(top)
            changed = sorted(k for k, h in new.items() if old.get(k) != h)
            replaced = dest.is_dir()
            for sub in ("context", CV.ORIGINALS):
                _swap(stage, base, sub, top.name, keep_old)
            folders.append({"path": f"context/{top.name}/", "files": len(new), "changed": changed, "replaced": replaced})
        return {"folders": folders, "skipped": skipped, "warnings": warnings}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _ignored(top: Path) -> list[str]:
    """Files the folder's own .gitignore files (nested ones too) cover."""
    if not any(top.rglob(".gitignore")):
        return []
    try:
        T.git(top, "init", "-q")
        out = subprocess.run(["git", "-C", str(top), "ls-files", "-o", "-i", "--exclude-standard", "-z"], capture_output=True)
        return [p for p in out.stdout.decode(errors="surrogateescape").split("\0") if p and not p.startswith(".git/")]
    finally:
        shutil.rmtree(top / ".git", ignore_errors=True)


def _swap(stage: Path, base: Path, sub: str, name: str, keep_old) -> None:
    """Move stage/<sub>/<name> to base/<sub>/<name>; what was there goes to keep_old, or away."""
    new, dest, bak = stage / sub / name, base / sub / name, stage / f"old-{sub}-{name}"
    had = dest.is_dir()
    if had:
        dest.rename(bak)
    if new.is_dir():
        try:
            dest.parent.mkdir(exist_ok=True)
            new.rename(dest)
        except OSError:
            if had:
                bak.rename(dest)
            raise
    if had and keep_old:
        named = bak.with_name(name)
        bak.rename(named)
        keep_old(named)


def new_paths(folder: dict) -> list[str]:
    """What to name as new in the next round: the changed files, or just the folder when they are many."""
    if len(folder["changed"]) > 10:
        return [folder["path"]]
    return [folder["path"] + c for c in folder["changed"]]
