"""Container mode: run model CLIs as unprivileged users on a per-turn copy.

Enabled with LLMD_SANDBOX=1 (set in the Docker image). The server runs as root
inside the container; each CLI turn runs as its own unprivileged user in
/work/turns/<turn-id>, a copy of the chat folder it can read but not modify:

- claude runs as "claudeagent" (HOME /home/claude),
- agy runs as "agent" (HOME /home/agent).

Both homes are mode 700, so neither CLI can read the other's login or state.
They share only the group "agents", used for the writable work/ folder in
full-agent mode; new or changed files there are merged back into the real chat
folder after the turn. The real chat folders live under /data (mode 700, root),
which no agent user can reach.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import stat
import threading
from contextlib import contextmanager
from pathlib import Path

SANDBOX = os.environ.get("LLMD_SANDBOX") == "1"
USERS = {
    "claude": os.environ.get("LLMD_CLAUDE_USER", "claudeagent"),
    "agy": os.environ.get("LLMD_AGY_USER", "agent"),
}
GROUP = os.environ.get("LLMD_AGENT_GROUP", "agents")
STAGE_ROOT = Path(os.environ.get("LLMD_STAGE_DIR", "/work/turns"))
# per-user state dirs that are volumes (their contents may come from an older image)
AUTH_DIRS = {"claude": ".claude", "agy": ".gemini"}


def _backend_of(cmd: list[str]) -> str:
    return "claude" if Path(cmd[0]).name == "claude" else "agy"


def _ids(backend: str) -> tuple[int, int, str, str]:
    """(uid, shared gid, home, user name) of the user that runs this backend."""
    import grp
    import pwd

    pw = pwd.getpwnam(USERS[backend])
    return pw.pw_uid, grp.getgrnam(GROUP).gr_gid, pw.pw_dir, pw.pw_name


# Each CLI gets a minimal environment: the shared basics plus only its own
# variables. Above all, CLAUDE_CODE_OAUTH_TOKEN never reaches agy turns.
BASE_ENV = {"PATH", "LANG", "LANGUAGE", "TZ", "TERM", "DISABLE_AUTOUPDATER", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}
BASE_PREFIXES = ("LC_",)
# Exact names, never prefixes: a stray ANTHROPIC_API_KEY or GEMINI_API_KEY in .env would
# switch the CLI from your subscription to the paid API. agy signs in with the files in
# its own home, so it needs nothing extra. Add names here only on purpose.
BACKEND_ENV = {
    "claude": {"CLAUDE_CODE_OAUTH_TOKEN"},
    "agy": set(),
}
# Variables that bill an API key instead of the subscription; logged once if set, never passed on.
PAID_API_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY")


def agent_env(backend: str, environ: dict | None = None) -> dict:
    """The environment a CLI turn sees: basics + its own backend's exact variables only."""
    environ = os.environ if environ is None else environ
    own = BASE_ENV | BACKEND_ENV.get(backend, set())
    return {k: v for k, v in environ.items() if k in own or k.startswith(BASE_PREFIXES)}


def cli_kwargs(backend: str) -> dict:
    """Extra subprocess kwargs (that backend's user environment); no-op outside the container."""
    if not SANDBOX:
        return {}
    _, _, home, user = _ids(backend)
    env = agent_env(backend)
    env.update(HOME=home, USER=user, LOGNAME=user)
    return {"env": env}


def wrap_cmd(cmd: list[str], backend: str | None = None) -> list[str]:
    """Prefix a CLI command so it runs as its backend's user (asyncio can't switch users itself).

    umask 002 keeps files the CLI writes in work/ group-writable, so a fallback
    attempt by the other CLI in the same turn can still edit them.
    """
    if not SANDBOX:
        return cmd
    uid, gid, _, _ = _ids(backend or _backend_of(cmd))
    return ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--",
            "sh", "-c", 'umask 002; exec "$@"', "sh", *cmd]


def ensure_homes() -> None:
    """Startup: each user owns its home and state volume; homes are private (700)."""
    if not SANDBOX:
        return
    for backend, sub in AUTH_DIRS.items():
        uid, gid, home, _ = _ids(backend)
        os.chmod(home, 0o700)
        state = Path(home) / sub
        state.mkdir(exist_ok=True)
        for root, dirs, files in os.walk(state):
            for name in [root, *(os.path.join(root, f) for f in files)]:
                if os.lstat(name).st_uid != uid:
                    os.lchown(name, uid, gid)


def _open_nofollow(base: Path, rel: str) -> int:
    """Open base/rel for reading without following a symlink anywhere below base: each folder
    is opened with O_NOFOLLOW relative to the previous one. The stage is writable by the
    model, so a file swapped for a link after hashing can't make us copy a root-only file."""
    parts = Path(rel).parts
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(ffd).st_mode):
        os.close(ffd)
        raise OSError(f"not a regular file: {rel}")
    return ffd


def _copy_from_stage(work: Path, rel: str, target: Path) -> str:
    """Copy one draft out of the stage safely; returns the hash of what was copied."""
    h = hashlib.sha1()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.merge-tmp")
    with os.fdopen(_open_nofollow(work, rel), "rb") as src, tmp.open("wb") as dst:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            h.update(chunk)
            dst.write(chunk)
    tmp.replace(target)
    return h.hexdigest()


def _hash(p: Path) -> str:
    h = hashlib.sha1()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _work_hashes(work: Path) -> dict[str, str]:
    if not work.is_dir():
        return {}
    return {str(p.relative_to(work)): _hash(p) for p in work.rglob("*") if p.is_file() and not p.is_symlink()}


# Not copied into a turn's folder: git history, and the app's own records. The transcript
# is already in the prompt; rounds/ would grow every round and show agy the saved prompts.
STAGE_SKIP_TOP = {".git", "rounds", "chat.json", "originals"}  # originals: models get the converted .md


def _stage_ignore(top: str):
    def ignore(d: str, names: list[str]) -> set[str]:
        if os.path.samefile(d, top):
            skip = STAGE_SKIP_TOP
        else:
            skip = {".git", "originals"} if os.path.normpath(d) == os.path.join(os.path.normpath(top), "project") else {".git"}
        # a link whose target is gone (e.g. a chat restored after its project was deleted)
        # would make copytree fail the whole turn: leave it out
        return {n for n in names if n in skip
                or (os.path.islink(os.path.join(d, n)) and not os.path.exists(os.path.join(d, n)))}
    return ignore


def prepare_stage(src: Path, access: str, turn_id: str) -> tuple[Path, dict[str, str]]:
    """Copy the chat for one turn. Returns (stage dir, hashes of work/ files at the start)."""
    stage = STAGE_ROOT / turn_id
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(src, stage, ignore=_stage_ignore(str(src)), symlinks=False)
    for root, dirs, files in os.walk(stage):
        os.chown(root, 0, 0)
        os.chmod(root, 0o755)
        for f in files:
            p = os.path.join(root, f)
            os.chown(p, 0, 0)
            os.chmod(p, 0o644)
    if (src / "rounds" / "digest.md").is_file():
        # after a digest the prompt carries only a summary of the early rounds: give the model the
        # rounds' Markdown files (read-only) so it can check the original wording
        (stage / "rounds").mkdir()
        for f in sorted((src / "rounds").glob("round-*.md")):
            shutil.copyfile(f, stage / "rounds" / f.name)
            os.chown(stage / "rounds" / f.name, 0, 0)
            os.chmod(stage / "rounds" / f.name, 0o644)
        os.chown(stage / "rounds", 0, 0)
        os.chmod(stage / "rounds", 0o755)
    work = stage / "work"
    work.mkdir(exist_ok=True)
    baseline = _work_hashes(work)
    if access == "full":
        import grp

        gid = grp.getgrnam(GROUP).gr_gid
        for root, dirs, files in os.walk(work):
            os.chown(root, 0, gid)
            os.chmod(root, 0o2775)
            for f in files:
                os.chown(os.path.join(root, f), 0, gid)
                os.chmod(os.path.join(root, f), 0o664)
    return stage, baseline


def clear_stages() -> None:
    """Startup: remove turn folders a crash or restart left behind (no turn can be running)."""
    if SANDBOX and STAGE_ROOT.is_dir():
        for p in STAGE_ROOT.iterdir():
            shutil.rmtree(p, ignore_errors=True)


def empty_stage(turn_id: str) -> tuple[Path, dict[str, str]]:
    """Paste-only turns: the prompt already holds everything, so the CLI gets an
    empty working folder instead of a copy of the whole chat."""
    stage = STAGE_ROOT / turn_id
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    os.chmod(stage, 0o755)
    return stage, {}


def _who(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower() or "model"


MERGE_MAX_BYTES = 50 * 1024 * 1024  # larger drafts are not copied back from a turn


def _in_git(rel: str) -> bool:
    return any(part.lower() == ".git" for part in Path(rel).parts)  # lower: macOS ignores case


def _free_name(real: Path, rel: str, who: str, h: str) -> Path:
    """Where to keep a conflicting draft: <name>.<who><ext>, then -2, -3... An earlier copy is never
    overwritten, unless it has the same content. If the draft's folder is a file here, the path is flattened."""
    target = real / rel
    if any((real / up).exists() and not (real / up).is_dir() for up in Path(rel).parents):
        target = real / rel.replace("/", "__")
    i = 1
    while True:
        alt = target.with_name(f"{target.stem}.{who}{'' if i == 1 else f'-{i}'}{target.suffix}")
        if not os.path.lexists(alt) or (alt.is_file() and _hash(alt) == h):
            return alt
        i += 1


def merge_work(work: Path, real: Path, baseline: dict[str, str], who: str) -> dict:
    """Three-way merge of one turn's work/ into the chat's work/, against the state at turn start.

    - A file this turn changed is copied back if nobody else changed it meanwhile;
      otherwise it is saved next to it as <name>.<who><ext> (then -2, -3...) and reported as a conflict.
    - A file this turn deleted is deleted only if nobody else changed it meanwhile.
    So parallel turns can't silently overwrite each other's drafts.
    """
    report: dict = {"written": [], "deleted": [], "conflicts": [], "too_big": []}
    now = _work_hashes(work)
    # deletions first, so a draft can replace a file by a folder of the same name (and back)
    for rel, h0 in sorted(baseline.items()):
        if rel not in now and not _in_git(rel):
            target = real / rel
            if target.is_file() and _hash(target) == h0:
                target.unlink()
                report["deleted"].append(f"work/{rel}")
                for up in target.relative_to(real).parents:  # folders this turn emptied and removed
                    if str(up) == "." or (work / up).is_dir() or any((real / up).iterdir()):
                        break
                    (real / up).rmdir()
    for rel, h in sorted(now.items()):
        if baseline.get(rel) == h:
            continue  # untouched by this turn
        if _in_git(rel):  # a planted .git (hooks, config) must not reach the real folder
            report.setdefault("refused", []).append(f"work/{rel}")
            continue
        if (work / rel).stat().st_size > MERGE_MAX_BYTES:
            report["too_big"].append(f"work/{rel}")  # a runaway draft must not fill the disk
            continue
        target = real / rel
        cur = _hash(target) if target.is_file() else None
        if cur == h:
            continue  # the same content is already there
        # a folder where this file goes, or a file where its folder goes
        clash = target.is_dir() or any((real / up).exists() and not (real / up).is_dir() for up in Path(rel).parents)
        if cur == baseline.get(rel) and not clash:  # unchanged since the turn started (or still absent)
            try:
                _copy_from_stage(work, rel, target)
            except OSError:
                continue  # swapped for a link or removed meanwhile: skip it
            report["written"].append(f"work/{rel}")
        else:
            alt = _free_name(real, rel, _who(who), h)
            try:
                _copy_from_stage(work, rel, alt)
            except OSError:
                continue
            report["conflicts"].append(f"work/{rel} → work/{alt.relative_to(real)}")
    return report


_MERGE_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _merge_lock(chat: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _MERGE_LOCKS.setdefault(str(chat.resolve()), threading.Lock())


def finish_stage(stage: Path, dst: Path, access: str, baseline: dict[str, str] | None = None,
                 who: str = "model") -> dict:
    """Full mode: merge this turn's work/ changes back (see merge_work). Then drop the stage."""
    try:
        if access != "full":
            return {"written": [], "deleted": [], "conflicts": []}
        with _merge_lock(dst):  # parallel turns finishing together: one merge at a time per chat
            return merge_work(stage / "work", dst / "work", baseline or {}, who)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


# ---------- leftover processes ----------
# A CLI's own process group is killed after each call (base.kill_proc), but a command a
# model starts with nohup or setsid leaves that group and would live on, e.g. polling the
# API between turns. So when a backend user has no call running any more, every process
# of that user is killed. Counted per user: parallel turns of the same CLI share a uid.
_ACTIVE: dict[str, int] = {}
_SWEEP_DUE: set[str] = set()  # a turn ended while another call of that user was still running
_ACTIVE_LOCK = threading.Lock()


def kill_user_processes(user: str, proc_root: str = "/proc", passes: int = 5) -> int:
    """SIGKILL every process owned by `user`. Returns how many were killed.

    Repeats the scan until a pass finds no new process (at most `passes` times), so a
    process that forks while the first pass runs doesn't survive it.
    """
    import pwd

    uid = pwd.getpwnam(user).pw_uid
    killed: set[int] = set()
    for _ in range(passes):
        new = 0
        for name in os.listdir(proc_root):
            if not name.isdigit() or int(name) == os.getpid() or int(name) in killed:
                continue
            try:
                if os.stat(os.path.join(proc_root, name)).st_uid != uid:
                    continue
                os.kill(int(name), signal.SIGKILL)
                killed.add(int(name))
                new += 1
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        if not new:
            break
    return len(killed)


@contextmanager
def agent_session(backend: str, sweep: bool = True):
    """Wrap every run of a CLI as its backend user (turns, `agy models`, `agy usage`).

    sweep=False for the short `agy models` / `agy usage` calls: no model runs in them, so they leave
    nothing behind, and a sweep after the 5-minute quota check would kill an `agy login` in progress.
    """
    if not SANDBOX:
        yield
        return
    with _ACTIVE_LOCK:
        _ACTIVE[backend] = _ACTIVE.get(backend, 0) + 1
    try:
        yield
    finally:
        with _ACTIVE_LOCK:  # held while killing: no new call of this user can start meanwhile
            _ACTIVE[backend] -= 1
            if sweep:
                _SWEEP_DUE.add(backend)
            if _ACTIVE[backend] == 0 and backend in _SWEEP_DUE:
                _SWEEP_DUE.discard(backend)
                n = kill_user_processes(USERS[backend])
                if n:
                    print(f"killed {n} leftover {backend} process(es) of user {USERS[backend]}", flush=True)
