"""Container mode: run model CLIs as an unprivileged user on a per-turn copy.

Enabled with LLMD_SANDBOX=1 (set in the Docker image). The server runs as root
inside the container; each CLI turn runs as LLMD_AGENT_USER ("agent") in
/work/turns/<turn-id>, a copy of the chat folder that the agent can read but
not modify. In full-agent mode only work/ is writable, and new or changed files
there are copied back to the real chat folder after the turn. The real chat
folders live under /data (mode 700, root), which the agent cannot reach.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

SANDBOX = os.environ.get("LLMD_SANDBOX") == "1"
AGENT = os.environ.get("LLMD_AGENT_USER", "agent")
STAGE_ROOT = Path(os.environ.get("LLMD_STAGE_DIR", "/work/turns"))


def _agent_ids() -> tuple[int, int, str]:
    import pwd

    pw = pwd.getpwnam(AGENT)
    return pw.pw_uid, pw.pw_gid, pw.pw_dir


# Each CLI gets a minimal environment: the shared basics plus only its own
# variables. Above all, CLAUDE_CODE_OAUTH_TOKEN never reaches agy turns.
BASE_ENV = {"PATH", "LANG", "LANGUAGE", "TZ", "TERM", "DISABLE_AUTOUPDATER", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}
BASE_PREFIXES = ("LC_",)
BACKEND_PREFIXES = {
    "claude": ("CLAUDE_", "ANTHROPIC_"),
    "agy": ("GEMINI_", "GOOGLE_", "AGY_", "ANTIGRAVITY_"),
}


def agent_env(backend: str, environ: dict | None = None) -> dict:
    """The environment a CLI turn sees: basics + its own backend's variables only."""
    environ = os.environ if environ is None else environ
    own = BASE_PREFIXES + BACKEND_PREFIXES.get(backend, ())
    return {k: v for k, v in environ.items() if k in BASE_ENV or k.startswith(own)}


def cli_kwargs(backend: str) -> dict:
    """Extra subprocess kwargs (the agent's environment); no-op outside the container."""
    if not SANDBOX:
        return {}
    _, _, home = _agent_ids()
    env = agent_env(backend)
    env.update(HOME=home, USER=AGENT, LOGNAME=AGENT)
    return {"env": env}


def wrap_cmd(cmd: list[str]) -> list[str]:
    """Prefix a CLI command so it runs as the agent user (asyncio can't switch users itself)."""
    if not SANDBOX:
        return cmd
    uid, gid, _ = _agent_ids()
    return ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--", *cmd]


def prepare_stage(src: Path, access: str, turn_id: str) -> Path:
    stage = STAGE_ROOT / turn_id
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(src, stage, ignore=shutil.ignore_patterns(".git"), symlinks=False)
    for root, dirs, files in os.walk(stage):
        os.chown(root, 0, 0)
        os.chmod(root, 0o755)
        for f in files:
            p = os.path.join(root, f)
            os.chown(p, 0, 0)
            os.chmod(p, 0o644)
    if access == "full":
        uid, gid, _ = _agent_ids()
        work = stage / "work"
        work.mkdir(exist_ok=True)
        for root, dirs, files in os.walk(work):
            os.chown(root, uid, gid)
            for f in files:
                os.chown(os.path.join(root, f), uid, gid)
    return stage


def finish_stage(stage: Path, dst: Path, access: str) -> None:
    """Full mode: merge new/changed files from the stage's work/ back. Then drop the stage."""
    try:
        if access == "full":
            work = stage / "work"
            for p in work.rglob("*"):
                if p.is_file() and not p.is_symlink():
                    target = dst / "work" / p.relative_to(work)
                    if not target.exists() or target.read_bytes() != p.read_bytes():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(p, target)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
