"""Which Claude models the app offers, kept up to date while it runs.

The list has three sources, in this order:
- CLAUDE_MODELS in backends/claude_cli.py: always offered, and the first one is the UI's default;
- what the installed `claude` CLI reports about itself (no prompt is sent, so it costs no tokens).
  The CLI only knows the models of its own version;
- models the user added by name, each tested with one short call first.

The last two are kept in chats/.models.json, so a failed check or a restart loses nothing.
(agy's models are read by backends/agy_cli.py; refresh() asks both CLIs.)
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import themes as T
from .backends import agy_cli
from .backends.base import TurnRequest
from .backends.claude_cli import CLAUDE_EFFORTS, CLAUDE_MODELS, ClaudeBackend
from .sandbox import agent_session, cli_kwargs, wrap_cmd

CHECK_EVERY_S = 6 * 3600
MAX_ADDED = 50
MODEL_ID = re.compile(r"claude-[a-z0-9]+(?:-[a-z0-9]+)*")
_VERSION = re.compile(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?")
_FILE_LOCK = threading.Lock()  # around each load + save of the file
_CHECK_LOCK = threading.Lock()  # one check at a time


def version(model: str) -> tuple[str, tuple[int, int]] | None:
    """'claude-opus-5-6' -> ('opus', (5, 6)); None for a name of another form."""
    m = _VERSION.fullmatch(model)
    return (m[1], (int(m[2]), int(m[3] or 0))) if m else None


def label_of(model: str) -> str:
    v = version(model)
    if not v:
        return model
    major, minor = v[1]
    return f"Claude {v[0].capitalize()} {major}{f'.{minor}' if minor else ''}"


def is_older(model: str) -> bool:
    """Below every version of its family that the app lists itself."""
    v = version(model)
    known = [k[1] for m in CLAUDE_MODELS if (k := version(m["id"])) and v and k[0] == v[0]]
    return bool(known) and v[1] < min(known)


# ---------- the saved list ----------

def _file() -> Path:
    return T.THEMES_DIR / ".models.json"


def _load() -> dict:
    try:
        d = T.read_json(_file(), {}, tries=3)
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    for k in ("cli", "added"):
        d[k] = [m for m in d.get(k) or [] if isinstance(m, dict) and MODEL_ID.fullmatch(str(m.get("id")))]
    return d


def _update(change) -> None:
    with _FILE_LOCK:
        d = _load()
        change(d)
        T.THEMES_DIR.mkdir(parents=True, exist_ok=True)
        T.write_json(_file(), d)


def claude_models() -> list[dict]:
    """[{id, label, efforts, older, added}]: the app's own, then new ones, then older ones."""
    d = _load()
    added = {m["id"] for m in d["added"]}
    reported = {m["id"]: m for m in d["cli"]}
    out: dict[str, dict] = {}
    for m in [*CLAUDE_MODELS, *d["cli"], *d["added"]]:
        mid = m["id"]
        if mid in out:
            continue
        # the CLI's own answer about efforts wins; an empty list means the model has no effort setting
        efforts = reported[mid].get("efforts") if mid in reported else CLAUDE_EFFORTS
        out[mid] = {"id": mid, "label": m.get("label") or label_of(mid), "efforts": efforts or ["default"],
                    "older": is_older(mid), "added": mid in added}
    return sorted(out.values(), key=lambda m: m["older"])  # stable: the order above is kept otherwise


# ---------- asking the CLI ----------

def query_claude() -> list[dict]:
    """The models the installed claude CLI lists, with their efforts. Raises RuntimeError when it doesn't say."""
    cmd = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
           "--setting-sources", ""]
    ask = json.dumps({"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}})
    for obj in _run(cmd, ask + "\n", 40):
        if obj.get("type") != "control_response":
            continue
        # only the models are read: the same answer also holds account details
        resp = (obj.get("response") or {}).get("response") or {}
        out: dict[str, dict] = {}
        for m in resp.get("models") or []:
            mid = str(m.get("resolvedModel") or m.get("value") or "")  # "opus" -> "claude-opus-5-5"
            if MODEL_ID.fullmatch(mid) and mid not in out:
                efforts = [e for e in CLAUDE_EFFORTS if e in (m.get("supportedEffortLevels") or [])]
                out[mid] = {"id": mid, "label": label_of(mid), "efforts": efforts}
        if out:
            return list(out.values())
    raise RuntimeError("the claude CLI didn't list its models")


def _run(cmd: list[str], stdin: str, timeout: float) -> list[dict]:
    """Run the claude CLI outside any chat; returns the JSON objects it printed."""
    try:
        with agent_session("claude", sweep=False):
            out = subprocess.run(wrap_cmd(cmd, "claude"), input=stdin, capture_output=True, text=True,
                                 timeout=timeout, cwd=tempfile.gettempdir(), **cli_kwargs("claude")).stdout
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"the claude CLI didn't answer within {timeout:g} s")
    except OSError as e:
        raise RuntimeError(f"can't run the claude CLI: {e.strerror or e}")
    objs = []
    for line in out.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    return objs


def refresh() -> dict:
    """Ask both CLIs now. {"new": [labels], "errors": [text]}. A failed check keeps the last list."""
    with _CHECK_LOCK:
        new, errors = [], []
        before = {m["id"] for m in claude_models()}
        try:
            found = query_claude()
        except RuntimeError as e:
            errors.append(f"Claude: {e}")
        else:
            _update(lambda d: d.update(cli=found, checked=time.time()))
            new += [m["label"] for m in claude_models() if m["id"] not in before and not m["older"]]
        old = {f["id"] for f in agy_cli.list_agy_families()}
        fams, ok = agy_cli.refresh_agy_families()
        if not ok:
            errors.append("agy: it didn't list its models")
        elif old:  # the first list after a start is not news
            new += [f["label"] for f in fams if f["id"] not in old]
        return {"new": new, "errors": errors}


def checked() -> float | None:
    """When the claude CLI last listed its models (Unix time)."""
    return _load().get("checked")


# ---------- added by name ----------

def try_model(model: str) -> None:
    """One short call with this model. Raises ValueError when it can't be used."""
    from .runner import is_limit_error

    cmd, prompt = ClaudeBackend().build_cmd(
        TurnRequest("Reply with OK", Path(tempfile.gettempdir()), model, "low", "paste"), "")
    try:
        objs = _run(cmd, (prompt or b"").decode(), 90)
    except RuntimeError as e:
        raise ValueError(f"{model} wasn't added: {e}")
    res = next((o for o in reversed(objs) if o.get("type") == "result"), None)
    if res and not res.get("is_error") and model in (res.get("modelUsage") or {}):
        return
    if res and res.get("api_error_status") == 404:
        raise ValueError(f"{model} wasn't added: it doesn't exist, or your account has no access to it")
    text = str((res or {}).get("result") or "no answer")[:300]
    if is_limit_error(text, res):
        raise ValueError(f"{model} wasn't added: your Claude limit is reached, so it can't be tested now")
    raise ValueError(f"{model} wasn't added, the test call failed: {text}")


def add(model: str) -> dict:
    """Test a model by its full name and offer it from now on."""
    model = model.strip().lower()
    if not MODEL_ID.fullmatch(model) or len(model) > 80:
        raise ValueError("Give the model's full name, for example claude-opus-5-6")
    have = next((m for m in claude_models() if m["id"] == model), None)
    if have:
        return have
    if len(_load()["added"]) >= MAX_ADDED:
        raise ValueError(f"at most {MAX_ADDED} added models")
    try_model(model)

    def put(d):
        if model not in {m["id"] for m in d["added"]}:
            d["added"].append({"id": model, "label": label_of(model)})
    _update(put)
    return next(m for m in claude_models() if m["id"] == model)


def remove(model: str) -> None:
    """Take back an added model. Chats that use it keep it."""
    if model not in {m["id"] for m in _load()["added"]}:
        raise T.NotFound(model)
    _update(lambda d: d.update(added=[m for m in d["added"] if m["id"] != model]))
