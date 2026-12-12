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
             ".terraform", "dist", "build", "target", "deriveddata", "pods", "coverage"],
    "secret_dirs": [".ssh", ".aws", ".gnupg", ".kube", ".azure", ".docker"],  # also when one of them is the chosen folder
    # examples (.env.example, secrets.sample.yaml) are fine, except for key files
    "secret": r"^((?!(.*\.)?(example|sample|template)(\.|$))(\.env(\..*)?|\.envrc|.+\.env|.*\.(tfstate|tfvars)(\.(backup|json))?"
              r"|secrets?(\..+)?\.(json|ya?ml|toml|env)|(.*[._-])?credentials([._-].*)?\.(json|ya?ml|toml|ini)|credentials"
              r"|client_secret.*\.json|service[-_]?account.*\.json|kubeconfig(\..+)?)"
              r"|.*\.(pem|key|p8|p12|pfx|ppk|jks|keystore|kdbx|ovpn)|id_(rsa|dsa|ecdsa|ed25519)(?!\.pub$)([._-].+)?"
              r"|\.npmrc|\.pypirc|[._]netrc|\.pgpass|\.my\.cnf|\.dockercfg|\.git-credentials|\.htpasswd|\.vault-token|\.app-secret)$",
    "binary": r"\.(png|jpe?g|gif|webp|bmp|ico|tiff?|heic|psd|mp3|wav|ogg|flac|m4a|mp4|mov|avi|mkv|webm|woff2?|ttf|otf|eot"
              r"|zip|gz|tgz|bz2|xz|7z|rar|jar|war|class|o|a|so|dylib|dll|exe|bin|pyc|pyd|wasm|db|sqlite3?|parquet|npy|npz"
              r"|pth?|onnx|h5|pkl|dmg|iso)$",
    "generated": r"^(package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|pipfile\.lock"
                 r"|cargo\.lock|composer\.lock|gemfile\.lock|go\.sum|.*\.min\.(js|css)|.*\.map|\.ds_store|thumbs\.db)$",
    "max_file": 2_000_000,
    "office": r"\.(docx|pptx|xlsx|xlsm)$",  # mostly pictures, which the conversion drops: these may be bigger
    "max_office": 20_000_000,
    "max_files": 3000,
    "max_total": 60_000_000,
}
DOCS = CV.OFFICE | {".pdf"}  # binary, but worth keeping
WHY = {"dirs": "dependencies, build output and version control", "secret": "may hold passwords or keys",
       "generated": "lock files and generated files", "big": "over 2 MB (Office files: over 20 MB)", "ignored": "listed in .gitignore",
       "binary": "pictures and other binary files"}


class BadFolder(ValueError):
    """Shown to the user; nothing was changed."""


def skip_reason(rel: str, size: int = 0) -> str | None:
    """Why this path (folder/sub/name) is left out, as a key of WHY. The chosen folder itself may be named
    like build output, but not like a folder of keys. The page has the same function (folderSkip)."""
    parts = rel.lower().split("/")
    if ".git" in parts or any(p in RULES["dirs"] for p in parts[1:-1]):
        return "dirs"
    if any(p in RULES["secret_dirs"] for p in parts[:-1]):
        return "secret"
    for k in ("secret", "generated", "binary"):
        if re.search(RULES[k], parts[-1]):
            return k
    limit = RULES["max_office"] if re.search(RULES["office"], parts[-1]) else RULES["max_file"]
    return "big" if size > limit else None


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
            data = b"" if why else f.read(RULES["max_office"] + 1)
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
        for top in tops:  # compare first: the swap below does all folders or none
            dest = base / "context" / top.name
            old, new = _hashes(dest) if dest.is_dir() else {}, _hashes(top)
            changed = sorted(k for k, h in new.items() if old.get(k) != h)
            replaced = dest.is_dir()
            folders.append({"path": f"context/{top.name}/", "files": len(new), "changed": changed, "replaced": replaced})
        try:
            _swap(stage, base, [top.name for top in tops], keep_old)
        except OSError as e:
            raise BadFolder(f"the folder could not be saved ({e.strerror or e}); nothing was changed") from e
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


def _swap(stage: Path, base: Path, names: list[str], keep_old) -> None:
    """Move stage/{context,originals}/<name> into base, for every name. What was there goes to keep_old,
    or away. If a move fails, everything is put back as it was."""
    undo, old = [], []
    try:
        for name, sub in ((n, s) for n in names for s in ("context", CV.ORIGINALS)):
            new, dest, bak = stage / sub / name, base / sub / name, stage / "old" / sub / name
            if dest.is_dir():
                bak.parent.mkdir(parents=True, exist_ok=True)
                dest.rename(bak)
                undo.append((bak, dest))
                old.append(bak)
            if new.is_dir():
                dest.parent.mkdir(exist_ok=True)
                new.rename(dest)
                undo.append((dest, new))
    except OSError:
        for now, before in reversed(undo):
            now.rename(before)
        raise
    for bak in old:
        if keep_old:
            keep_old(bak)
        else:
            shutil.rmtree(bak)


def new_paths(folder: dict) -> list[str]:
    """What to name as new in the next round: the changed files, or just the folder when they are many."""
    if len(folder["changed"]) > 10:
        return [folder["path"]]
    return [folder["path"] + c for c in folder["changed"]]
