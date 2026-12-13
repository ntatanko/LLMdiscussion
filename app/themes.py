"""Chat folders: chat.json + context/ + rounds/ + synthesis outputs.

(Internally a chat is still called a "theme" in code.)

Layout of chats/<slug>/:
  chat.json             settings and status (app-owned)
  context/              files the user added
  work/                 scratch area models may write to in full-agent mode
  rounds/round-NN.json  authoritative turn data (app-owned)
  rounds/round-NN.md    human-readable copy, regenerated on every change
  rounds/digest.md      optional compressed history
  summary.md, decision.md, action-items.md   synthesis outputs
The folder is a git repo tracking context/ and work/ so model edits can be
reverted (read-only modes) or reviewed (full-agent mode).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .convert import original_of

ROOT = Path(__file__).resolve().parent.parent
THEMES_DIR = Path(os.environ.get("LLMD_CHATS_DIR") or ROOT / "chats")
# In Docker, where the chats folder lives on the host (for display only).
HOST_CHATS_DIR = os.environ.get("LLMD_HOST_CHATS_DIR") or ""


def display_path(p: Path) -> str:
    if HOST_CHATS_DIR:
        try:
            return str(Path(HOST_CHATS_DIR) / Path(p).relative_to(THEMES_DIR))
        except ValueError:
            pass
    return str(p)
META = "chat.json"

GITIGNORE = """# app-owned files: never snapshotted or reverted
/chat.json
/rounds/
/summary.md
/decision.md
/action-items.md
/*.pdf
/project
.DS_Store
"""


class NotFound(KeyError):
    """No such chat, project or preset (HTTP 404). Its own class, so a KeyError from a bug isn't a 404."""


def ignore_path(d: Path, line: str) -> None:
    """Add a line to a chat's .gitignore and commit it: an uncommitted change there would be
    undone by the revert after a read-only turn."""
    gi = d / ".gitignore"
    if not gi.exists():
        return
    if line not in gi.read_text().split():
        gi.write_text(gi.read_text().rstrip("\n") + f"\n{line}\n")
    if git(d, "status", "--porcelain", "--", ".gitignore").stdout.strip():
        git(d, "add", ".gitignore")
        git(d, "-c", "user.name=LLM Discussion", "-c", "user.email=llm-discussion@localhost",
            "commit", "-qm", "Update .gitignore", "--", ".gitignore")


def migrate_legacy() -> None:
    """Move pre-rename data: themes/ -> chats/, theme.json -> chat.json."""
    old = THEMES_DIR.parent / "themes"
    if old.is_dir() and old != THEMES_DIR:
        THEMES_DIR.mkdir(exist_ok=True)
        for p in old.iterdir():
            if p.is_dir() and not (THEMES_DIR / p.name).exists():
                p.rename(THEMES_DIR / p.name)
        if not any(x for x in old.iterdir() if x.name != ".gitkeep"):
            for x in old.iterdir():
                x.unlink()
            old.rmdir()
    if THEMES_DIR.is_dir():
        for p in THEMES_DIR.iterdir():
            if (p / "theme.json").exists() and not (p / META).exists():
                (p / "theme.json").rename(p / META)
                gi = p / ".gitignore"
                if gi.exists():
                    gi.write_text(gi.read_text().replace("/theme.json", "/chat.json"))
            try:
                ignore_path(p, "/*.pdf")
                if (p / "project").is_symlink():
                    ignore_path(p, "/project")
            except (OSError, UnicodeError) as e:  # one odd .gitignore must not keep the app from starting
                warn_once(f"{p.name}: .gitignore not updated: {e}")


def slugify(title: str) -> str:
    s = re.sub(r"[^\w\s-]", "", title, flags=re.U).strip().lower()
    s = re.sub(r"[\s_-]+", "-", s)[:60].strip("-")
    return s or "theme"


# The app's JSON files are replaced as a whole (write_json). On a folder shared with Docker Desktop a
# file can look missing for an instant while that happens, so "not there" is checked a few times.
_RETRY_S = 0.01


def present(p: Path, tries: int = 6) -> bool:
    for i in range(tries):
        if p.exists():
            return True
        if i < tries - 1:
            time.sleep(_RETRY_S)
    return False


_RAISE = object()


def read_json(p: Path, default=_RAISE, tries: int = 6):
    """Read a JSON file that may be replaced at this very moment. default: returned when it doesn't exist."""
    for i in range(tries):
        try:
            return json.loads(p.read_text())
        except (FileNotFoundError, ValueError) as e:
            if i < tries - 1:
                time.sleep(_RETRY_S)
            elif default is not _RAISE and isinstance(e, FileNotFoundError):
                return default
            else:
                raise


def write_json(p: Path, data) -> None:
    """Replace the file in one step: a reader gets the old or the new version, never half of one."""
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    tmp.replace(p)


def theme_dir(slug: str) -> Path:
    d = (THEMES_DIR / slug).resolve()
    if d.parent != THEMES_DIR.resolve() or not d.is_dir() or not present(d / META):
        raise NotFound(slug)
    return d


def default_participants() -> list[dict]:
    from .roles import ROLES

    return [
        {"id": uuid.uuid4().hex[:8], "name": "Claude", "backend": "claude", "model": "claude-opus-5-5",
         "effort": "high", "role": "proposer", "role_prompt": ROLES["proposer"]["prompt"]},
        {"id": uuid.uuid4().hex[:8], "name": "Gemini", "backend": "agy", "model": "gemini-4-neon",
         "effort": "high", "role": "critic", "role_prompt": ROLES["critic"]["prompt"]},
    ]


def git(d: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True)


def create_theme(title: str, brief: str = "") -> dict:
    THEMES_DIR.mkdir(exist_ok=True)
    base = slugify(title)
    slug, i = base, 2
    while (THEMES_DIR / slug).exists():
        slug, i = f"{base}-{i}", i + 1
    d = THEMES_DIR / slug
    for sub in ("context", "work", "rounds"):
        (d / sub).mkdir(parents=True)
    (d / "context" / ".keep").write_text("")
    (d / "work" / ".keep").write_text("")
    theme = {
        "slug": slug,
        "title": title,
        "brief": brief,
        "instructions": "",
        "file_added": {},
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "access": "readonly",
        "pinned": [],
        "participants": default_participants(),
        "status": "idle",
        "digest_upto": 0,
        "turn_timeout_s": 1200,
    }
    save_theme(theme)
    (d / ".gitignore").write_text(GITIGNORE)
    git(d, "init", "-q")
    git(d, "add", "-A")
    git(d, "-c", "user.name=LLM Discussion", "-c", "user.email=llm-discussion@localhost",
        "commit", "-qm", "Create chat")
    return theme


TRASH = ".trash"


def trash_theme(slug: str) -> Path:
    """Move a chat folder to chats/.trash/<slug>-<timestamp> (recoverable by moving it back)."""
    d = theme_dir(slug)
    trash = THEMES_DIR / TRASH
    trash.mkdir(exist_ok=True)
    dest = trash / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"
    d.rename(dest)
    return dest


def load_theme(slug: str) -> dict:
    d = theme_dir(slug)
    # the folder name is the chat's id: a folder restored or copied under another name must not
    # write into the chat it came from
    return read_json(d / META) | {"slug": d.name}


# chat.json is written by API routes (thread pool) and by running jobs (event loop). Each
# write uses its own temp file, and changes are made under a per-chat lock on a freshly
# loaded copy (update_theme), so one writer can't wipe out another's change.
_THEME_LOCKS: dict[str, threading.RLock] = {}
_THEME_LOCKS_GUARD = threading.Lock()


def theme_lock(slug: str) -> threading.RLock:
    with _THEME_LOCKS_GUARD:
        return _THEME_LOCKS.setdefault(slug, threading.RLock())


def save_theme(theme: dict) -> None:
    d = THEMES_DIR / theme["slug"]
    with theme_lock(theme["slug"]):
        write_json(d / META, theme)


def update_theme(slug: str, change) -> dict:
    """Load chat.json, apply change(theme) and save it, all under the chat's lock. Returns the theme."""
    with theme_lock(slug):
        theme = load_theme(slug)
        change(theme)
        save_theme(theme)
        return theme


_WARNED: set[str] = set()


def warn_once(msg: str) -> None:
    if msg not in _WARNED:
        _WARNED.add(msg)
        print(f"warning: {msg}", flush=True)


def list_themes() -> list[dict]:
    out = []
    if not THEMES_DIR.exists():
        return out
    for p in sorted(THEMES_DIR.iterdir()):
        f = p / META
        if not p.name.startswith(".") and p.is_dir() and present(f):
            try:
                t = read_json(f)
                out.append({"slug": p.name, "title": t["title"], "status": t["status"],
                            "created": t.get("created", ""), "rounds": len(list_round_numbers(p)),
                            "project": t.get("project")})
            except (OSError, ValueError, KeyError, TypeError) as e:
                warn_once(f"chat {p.name} left out of the list: {META} is not readable ({type(e).__name__}: {e})")
    out.sort(key=lambda t: t["created"], reverse=True)
    return out


# ---------- rounds ----------

def list_round_numbers(d: Path) -> list[int]:
    nums = []
    for f in (d / "rounds").glob("round-*.json"):
        m = re.match(r"round-(\d+)\.json$", f.name)
        if m:
            nums.append(int(m.group(1)))
    # a round that is being saved right now may be missing from the listing; its .md file tells
    for f in (d / "rounds").glob("round-*.md"):
        m = re.match(r"round-(\d+)\.md$", f.name)
        if m and int(m.group(1)) not in nums and present(f.with_suffix(".json")):
            nums.append(int(m.group(1)))
    return sorted(nums)


def load_rounds(slug: str) -> list[dict]:
    d = theme_dir(slug)
    return [read_json(d / "rounds" / f"round-{n:02d}.json") for n in list_round_numbers(d)]


BACKUPS_KEPT = 10  # per round


def backup_round(slug: str, n: int, why: str) -> Path | None:
    """Copy round n's JSON to rounds/.bak/ before an edit or delete (rounds/ is not in git).
    Keeps the newest BACKUPS_KEPT copies."""
    src = theme_dir(slug) / "rounds" / f"round-{n:02d}.json"
    if not present(src):
        return None
    bak = src.parent / ".bak"
    bak.mkdir(exist_ok=True)
    dst = bak / f"round-{n:02d}.{time.strftime('%Y%m%d-%H%M%S')}.{uuid.uuid4().hex[:4]}.{why}.json"
    dst.write_bytes(src.read_bytes())
    # per round, so a round you edit often can't push out the only backup of another
    for old in sorted(bak.glob(f"round-{n:02d}.*.json"), key=lambda f: f.stat().st_mtime)[:-BACKUPS_KEPT]:
        old.unlink()
    return dst


def save_round(slug: str, rnd: dict, theme: dict | None = None) -> None:
    d = theme_dir(slug)
    f = d / "rounds" / f"round-{rnd['n']:02d}.json"
    write_json(f, rnd)
    (d / "rounds" / f"round-{rnd['n']:02d}.md").write_text(render_round_md(rnd))


def file_block(rel: str, text: str) -> str:
    """A pasted file, framed so its text can't close the frame early and pass as our instructions:
    a '</file' inside the file is broken up. Prompts say text inside <file> tags is data."""
    safe = re.sub(r"</(file)", r"<\\/\1", text, flags=re.I)
    return f"<file path=\"{rel}\">\n{safe}\n</file>"


def cut_off(t: dict) -> bool:
    """A turn with some text and an error: the answer stopped part-way. Moderator edits count as complete."""
    return bool(t.get("text") and t.get("error") and not t.get("edited"))


def note_author(rnd: dict) -> str:
    """Who wrote a round's note. A model-written one must not pass for the moderator's word."""
    return "Facilitator (model-written)" if rnd.get("note_source") == "facilitator" else "Moderator"


def demote_headings(text: str, by: int = 2) -> str:
    """Headings in an answer go below the transcript's own (# round, ## participant): '# X' -> '### X'.
    Fenced code is left as it is (a '# comment' there is no heading); level 6 is the smallest."""
    out, fence = [], ""
    for line in text.split("\n"):
        m = re.match(r"\s{0,3}(`{3,}|~{3,})", line)
        if m and (not fence or m[1][0] == fence[0] and len(m[1]) >= len(fence)):
            fence = "" if fence else m[1]
        elif not fence:
            h = re.match(r"( {0,3})(#{1,6})(?=\s|$)", line)
            if h:
                line = h[1] + "#" * min(6, len(h[2]) + by) + line[h.end():]
        out.append(line)
    return "\n".join(out)


def render_round_md(rnd: dict) -> str:
    lines = [f"# Round {rnd['n']} ({rnd['order']})", ""]
    if rnd.get("note"):
        lines += [f"> **{note_author(rnd)}:** {rnd['note']}", ""]
    for t in rnd["turns"]:
        p = t["participant"]
        flag = (" — *dropped*" if t.get("dropped") else " — *edited by moderator*" if t.get("edited")
                else " — *cut off*" if cut_off(t) else "")
        lines += [
            f"## {p['name']} · {p.get('role_label', p.get('role', ''))}{flag}",
            f"<!-- backend={p['backend']} model={p['model']} effort={p['effort']} "
            f"tokens_in={t.get('usage', {}).get('input_tokens', '')} "
            f"tokens_out={t.get('usage', {}).get('output_tokens', '')} -->",
            "",
            demote_headings(t["text"] + f"\n\n**[cut off: {t['error']}]**") if cut_off(t)
            else demote_headings(t.get("text") or "") or (f"*Error: {t['error']}*" if t.get("error") else ""),
            "",
        ]
    v = rnd.get("review") or {}
    parts = [(label, v[k]) for k, label in (("agreed", "Agreed"), ("open", "Open"), ("minor", "Minor"),
                                            ("outside", "Needs input from outside"), ("questions", "Questions for the next round"))
             if v.get(k)]
    if parts or v.get("converged") is not None:
        lines += ["## Round review", ""]
        if v.get("converged") is not None:
            lines += [f"**{'Converged' if v['converged'] else 'Not converged'}.** {v.get('reason', '')}".rstrip(), ""]
        for label, text in parts:
            lines += [f"**{label}**", "", text, ""]
    return "\n".join(lines)


# ---------- context files ----------

def safe_context_path(slug: str, rel: str) -> Path:
    base = (theme_dir(slug) / "context").resolve()
    p = (base / rel).resolve()
    if base not in p.parents:  # context/ itself is not a file either
        raise ValueError("path outside context/")
    return p


def list_files(slug: str) -> list[dict]:
    """The chat's files, plus its project's shared files as project/context/... (area 'project')."""
    d = theme_dir(slug)
    out = []
    for sub, area in (("context", "context"), ("work", "work"), ("project/context", "project")):
        base = d / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.name not in (".keep", ".DS_Store"):
                f = {"path": str(p.relative_to(d)), "size": p.stat().st_size, "area": area}
                root = base.parent  # the chat folder, or its project's
                if area != "work" and (o := original_of(root, str(p.relative_to(root)))):
                    f["original"] = f"project/{o}" if area == "project" else o
                out.append(f)
    return out


LIST_BY_FOLDER = 60  # more files than this are listed by folder: the list goes into every prompt
LIST_MAX = 12_000    # and above this many bytes, big folders only with a few of their names


def file_listing(files: list[dict]) -> str:
    """The files as a Markdown list for prompts; a long list is grouped by folder to save tokens."""
    if len(files) <= LIST_BY_FOLDER:
        return "\n".join(f"- `{f['path']}` ({f['size']:,} bytes)" for f in files)
    dirs: dict[str, list[str]] = {}
    for f in files:
        d, _, name = f["path"].rpartition("/")
        big = f" ({f['size'] // 1024} KB)" if f["size"] >= 10_240 else ""
        dirs.setdefault(d, []).append(name + big)
    lines = {d: f"- `{d}/`: {', '.join(names)}" for d, names in dirs.items()}
    if sum(map(nbytes, lines.values())) <= LIST_MAX:
        return "\n".join(lines.values())
    lines = {d: f"- `{d}/`: {len(names)} files ({', '.join(names[:3])}, ...)" if len(names) > 5 else lines[d]
             for d, names in dirs.items()}
    # still too long: every added folder (context/app, project/context/lib, ...) gets its share of the space,
    # small ones first, so a big one can't push the others out
    groups: dict[str, list[str]] = {}
    for d in lines:
        parts = d.split("/")
        groups.setdefault("/".join(parts[:3 if parts[0] == "project" else 2]), []).append(d)
    left, shown = LIST_MAX, {}
    by_size = sorted(groups, key=lambda g: sum(nbytes(lines[d]) for d in groups[g]))
    for i, g in enumerate(by_size):
        share, used, out = left // (len(by_size) - i), 0, []
        for k, d in enumerate(groups[g]):
            if out and used + nbytes(lines[d]) > share:
                rest = groups[g][k:]
                out.append(f"- `{g}/`: and {len(rest)} more folders with {sum(len(dirs[r]) for r in rest)} files "
                           "(list them with your tools if you have them)")
                break
            out.append(lines[d])
            used += nbytes(lines[d])
        left = max(0, left - used)
        shown[g] = out
    return "\n".join(ln for g in groups for ln in shown[g])


def project_info(theme: dict) -> dict | None:
    """The chat's project settings (title, instructions, pinned), read through its project link."""
    if not theme.get("project"):
        return None
    try:
        return read_json(theme_dir(theme["slug"]) / "project" / "project.json")
    except (OSError, ValueError, KeyError):
        return None  # link broken (project deleted by hand): behave as a plain chat


def project_pins(theme: dict) -> list[str]:
    """The project's pinned files, as paths in the chat (project/context/...)."""
    pr = project_info(theme)
    return [f"project/{p}" for p in (pr or {}).get("pinned", [])]


def standing_instructions(theme: dict) -> str:
    """Project instructions (shared by every chat of the project) followed by this chat's own."""
    own = (theme.get("instructions") or "").strip()
    pr = project_info(theme)
    shared = ((pr or {}).get("instructions") or "").strip()
    if not shared:
        return own
    parts = [f"From the project \"{pr['title']}\" (shared by all its chats):\n{shared}"]
    if own:
        parts.append(f"For this chat:\n{own}")
    return "\n\n".join(parts)


def nbytes(text: str) -> int:
    """Size in UTF-8 bytes, the unit of every size limit: it tracks tokens in any script
    (Cyrillic is 2 bytes and about half a token per character)."""
    return len(text.encode())


_TEXT_CACHE: dict[tuple, str] = {}
_TEXT_CACHE_MAX = 128
_TEXT_CACHE_LOCK = threading.Lock()


def read_text_for_prompt(path: Path, limit: int = 400_000) -> str:
    """File text for prompts. Cached by path, size and mtime: PDF extraction is slow and this
    runs on every chat load, estimate and round."""
    try:
        st = path.stat()
    except OSError:
        return _read_text(path, limit)
    key = (str(path.resolve()), st.st_size, st.st_mtime_ns, limit)
    with _TEXT_CACHE_LOCK:
        if key in _TEXT_CACHE:
            return _TEXT_CACHE[key]
    text = _read_text(path, limit)  # slow for PDFs: outside the lock
    with _TEXT_CACHE_LOCK:
        if len(_TEXT_CACHE) >= _TEXT_CACHE_MAX:
            _TEXT_CACHE.pop(next(iter(_TEXT_CACHE)))
        _TEXT_CACHE[key] = text
    return text


def _read_text(path: Path, limit: int) -> str:
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader

            text = "\n\n".join((pg.extract_text() or "") for pg in PdfReader(str(path)).pages)
        except Exception as e:  # noqa: BLE001
            return f"[could not extract PDF text: {e}]"
    else:
        with path.open("rb") as f:  # never load a huge log or a binary whole: this runs per file and turn
            head = f.read(4096)
            if b"\x00" in head:
                return "[binary file: not pasted; open it with your tools if supported]"
            raw = head + f.read(4 * limit)  # a UTF-8 character is at most 4 bytes
            unread = max(0, os.fstat(f.fileno()).st_size - len(raw))
        text = raw.decode(errors="replace")
        if unread:
            return text[:limit] + f"\n\n[... truncated, about {len(text) - limit + unread} more characters ...]"
    if len(text) > limit:
        text = text[:limit] + f"\n\n[... truncated, {len(text) - limit} more characters ...]"
    return text


OUTPUT_NAMES = ("summary.md", "decision.md", "action-items.md", "rounds/digest.md")
# a document saved under a name of the moderator's: a plain .md file next to chat.json
_DOC_NAME = re.compile(r"[^\W_][\w.-]{0,79}\.md")


HISTORY = "rounds/discussion.md"  # the whole discussion, made from the rounds when it is read
_ROUND_DOC = re.compile(r"rounds/round-(\d{2,3})\.md")


def is_output_name(name: str) -> bool:
    return (name in OUTPUT_NAMES or name == HISTORY or bool(_ROUND_DOC.fullmatch(name))
            or (bool(_DOC_NAME.fullmatch(name)) and ".." not in name))


def history_text(slug: str, n: int | None = None) -> str | None:
    """The discussion as Markdown, made fresh from the rounds (so edits and drops show): one round, or all."""
    rounds = [r for r in load_rounds(slug) if n is None or r["n"] == n]
    if not rounds:
        return None
    return "\n\n---\n\n".join(render_round_md(r).strip() for r in rounds) + "\n"


def output_name(wanted: str, default: str) -> str:
    """The moderator's name for a document, made a safe file name: 'Summary after round 3' ->
    'Summary-after-round-3.md'. ValueError when nothing usable is left."""
    stem = re.sub(r"\.md$", "", wanted.strip(), flags=re.I)
    stem = re.sub(r"[^\w.-]+", "-", stem).strip("-._")[:80].strip("-._")
    if not stem:
        if wanted.strip():
            raise ValueError("use letters or digits in the name")
        return default
    name = stem + ".md"
    if not is_output_name(name) or name == "rounds/digest.md":
        raise ValueError("use letters or digits in the name")
    return name


def list_outputs(theme: dict) -> list[str]:
    """The documents in the chat folder, newest first: every <name>.md next to chat.json, also one moved
    back by hand after a delete. Newest by when the app wrote it, else by the file's own time."""
    d = theme_dir(theme["slug"])
    by = theme.get("outputs_by") or {}
    found = []
    for f in d.glob("*.md"):
        if f.is_file() and is_output_name(f.name):
            at = (by.get(f.name) or {}).get("at") or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime))
            found.append((at, f.name))
    return [n for _, n in sorted(found, reverse=True)]


DELETED_OUTPUTS = "rounds/.bak/outputs"
_DELETED = re.compile(r"(\d{8})-(\d{6})-(.+\.md)")


def deleted_outputs(slug: str) -> list[dict]:
    """Deleted documents, newest first: [{file, name, at}], file as it is in rounds/.bak/outputs/."""
    out = []
    for f in (theme_dir(slug) / DELETED_OUTPUTS).glob("*.md"):
        m = _DELETED.fullmatch(f.name)
        if m and f.is_file() and is_output_name(m[3]):
            d, t = m[1], m[2]
            out.append({"file": f.name, "name": m[3], "at": f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}"})
    return sorted(out, key=lambda x: x["file"][:15], reverse=True)


def restore_output(slug: str, file: str) -> str:
    """Move a deleted document (and its PDF) back under its own name, or <name>-restored.md when that is
    taken. Returns the name. ValueError when there is no such deleted document."""
    hit = next((x for x in deleted_outputs(slug) if x["file"] == file), None)
    if not hit:
        raise ValueError("no such deleted document")
    d, bak = theme_dir(slug), theme_dir(slug) / DELETED_OUTPUTS
    taken = {f.name.lower() for f in d.iterdir()}
    stem, k = hit["name"][:-3], 1
    name = hit["name"]
    while name.lower() in taken or f"{name[:-3]}.pdf".lower() in taken:
        name = f"{stem}-restored{'' if k == 1 else f'-{k}'}.md"
        k += 1
    (bak / file).replace(d / name)
    pdf = bak / (file[:-3] + ".pdf")
    if pdf.is_file():
        pdf.replace(d / (name[:-3] + ".pdf"))
    return name


def purge_output(slug: str, file: str) -> list[str]:
    """Erase a deleted document and its PDF for good. Returns the files removed; ValueError if unknown."""
    if not any(x["file"] == file for x in deleted_outputs(slug)):
        raise ValueError("no such deleted document")
    bak = theme_dir(slug) / DELETED_OUTPUTS
    gone = []
    for f in (bak / file, bak / (file[:-3] + ".pdf")):
        if f.is_file():
            f.unlink()
            gone.append(f.name)
    return gone


def read_output(slug: str, name: str) -> str | None:
    if not is_output_name(name):
        raise ValueError(name)
    if name == HISTORY:
        return history_text(slug)
    m = _ROUND_DOC.fullmatch(name)
    if m:
        return history_text(slug, int(m[1]))
    p = theme_dir(slug) / name
    return p.read_text() if p.exists() else None
