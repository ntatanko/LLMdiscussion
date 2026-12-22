"""Round orchestration, live event fan-out, and chat-folder protection."""
from __future__ import annotations

import asyncio
import functools
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import themes as T
from .backends.agy_cli import AgyBackend
from .backends.base import MAX_ARG_PROMPT, Backend, TurnRequest, kill_proc
from .backends.claude_cli import ClaudeBackend
from .prompts import (synthesis_access, approx_tokens, build_digest_prompt, build_synthesis_prompt, build_turn_prompt,
                      effective_access, pasted_files, prompt_sections, role_label, savers, system_prompt, transcript)
from .helpers import (BRIEF, build_review_prompt, build_scout_prompt, files_signature, helpers, parse_change, parse_review,
                      scout_access, scout_needed)
from .roles import SYNTH_TEMPLATES
from .sandbox import SANDBOX, empty_stage, finish_stage, prepare_stage

BACKENDS: dict[str, Backend] = {"claude": ClaudeBackend(), "agy": AgyBackend()}
GIT_ID = ["-c", "user.name=LLM Discussion", "-c", "user.email=llm-discussion@localhost"]


class _Procs(set):
    """The running CLIs of a chat. One that starts just after Stop was pressed is ended at once."""

    def __init__(self, h: "Hub"):
        super().__init__()
        self.h = h

    def add(self, proc) -> None:
        super().add(proc)
        if self.h.cancelled:
            kill_proc(proc)


@dataclass
class Hub:
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    task: asyncio.Task | None = None
    procs: set = field(default_factory=set)
    live: dict[str, dict] = field(default_factory=dict)  # turn_id -> streaming state
    cancelled: bool = False
    held: bool = False  # its files are being changed (see hold)
    activity: str = ""
    def __post_init__(self):
        self.procs = _Procs(self)

    claude_limited: set = field(default_factory=set)  # {"claude"} once the claude CLI hit its limit in this job

    def publish(self, ev: dict) -> None:
        for q in list(self.subscribers):
            q.put_nowait(ev)

    def __setattr__(self, name, value):
        # what the chat is doing is shown on every page: tell the open pages when it changes
        changed = name == "activity" and value != getattr(self, "activity", None)
        super().__setattr__(name, value)
        if changed and "subscribers" in self.__dict__:
            self.publish({"type": "activity", "text": value})

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()


HUBS: dict[str, Hub] = {}


class Busy(Exception):
    """A job runs in the chat, or its files are being changed. Its text is shown to the user (HTTP 409)."""


def hub(slug: str) -> Hub:
    return HUBS.setdefault(slug, Hub())


# Jobs start on the event loop, file changes run in worker threads: this makes "is it free?" and
# "now it's mine" one step for both.
_CLAIM = threading.Lock()


def _check_free(h: Hub) -> None:
    if h.busy:
        raise Busy("a round is running; stop it or wait")
    if h.held:
        raise Busy("files of this chat are being added or changed; try again in a moment")


def _claims(start):
    @functools.wraps(start)
    def wrapper(*args, **kwargs):
        with _CLAIM:
            return start(*args, **kwargs)
    return wrapper


@contextmanager
def hold(slugs: list[str]):
    """While the files of these chats change, no round or helper can start in them, and no other file
    change either. Raises Busy when one of them is in use."""
    hubs = [hub(s) for s in slugs]
    with _CLAIM:
        for h in hubs:
            _check_free(h)
        for h in hubs:
            h.held = True
    try:
        yield
    finally:
        for h in hubs:
            h.held = False


def recover_interrupted() -> None:
    """A server restart kills running jobs; reopen those chats for a decision."""
    for t in T.list_themes():
        if t["status"] == "running":
            T.update_theme(t["slug"], lambda th: th.update(
                status="awaiting_decision",
                notice="The server restarted while a round was running; the unfinished turn was lost. Press Continue to finish the round."))


# ---------- git protection ----------

def snapshot(slug: str, msg: str) -> None:
    d = T.theme_dir(slug)
    if T.git(d, "status", "--porcelain").stdout.strip():
        T.git(d, "add", "-A")
        T.git(d, *GIT_ID, "commit", "-qm", msg)


def enforce_access(slug: str, access: str, label: str) -> list[str]:
    """Read-only modes: revert anything a model changed. Full mode: commit it.

    In the Docker sandbox models only ever see a per-turn copy, so in read-only
    modes nothing they do can reach the real chat folder: any change there is
    the moderator's own and must not be reverted.
    """
    if SANDBOX and access != "full":
        return []
    d = T.theme_dir(slug)
    changed = [ln[3:] for ln in T.git(d, "status", "--porcelain").stdout.splitlines() if ln.strip()]
    if not changed:
        return []
    if access == "full":
        T.git(d, "add", "-A")
        T.git(d, *GIT_ID, "commit", "-qm", f"Changes by {label}")
    else:
        T.git(d, "reset", "--hard", "-q")
        T.git(d, "clean", "-fdq")
    return changed


# ---------- turns ----------

def participant_snapshot(p: dict) -> dict:
    return {k: p.get(k) for k in ("id", "name", "backend", "model", "effort", "role")} | {
        "role_label": role_label(p)}


LIMIT_PATTERNS = re.compile(
    # 429 only as an HTTP status, not any "429" (e.g. "line 429" in a stack trace)
    r"usage limit|limit reached|hit your limit|rate[ _-]?limit|too many requests|"
    r"(?:status|http|error|code)[\s:=\"']{0,4}429\b|\b429 too many|quota exceeded|"
    # Google's wording (RESOURCE_EXHAUSTED, "Resource has been exhausted"): expected, not yet seen from agy
    r"resource[_ ](?:has been )?exhausted|quota (?:has been )?(?:exhausted|reached)|exceeded your (?:current )?quota|out of quota|"
    r"credit balance|out of (?:extra )?usage|weekly limit|5-hour limit|session limit",
    re.I,
)
# Claude family -> agy's Claude family to use when the subscription limit is hit (agy has no Haiku or Fable)
AGY_CLAUDE_FALLBACK = {"opus": "opus", "sonnet": "sonnet", "haiku": "sonnet", "fable": "opus"}


def is_limit_error(err: str | None, data: dict | None = None) -> bool:
    if (data or {}).get("api_error_status") == 429:
        return True
    return bool(err) and bool(LIMIT_PATTERNS.search(err))


def _fallback_plan(theme: dict, model: str, prompt_bytes: int = 0) -> tuple[str | None, str | None]:
    """(agy model family to use, reason not to). Checked only after a limit error.

    Refuses when agy has no matching model, or when the Antigravity quota of that
    model's group is already at or above the chat's limit (default 80% used), or when the prompt is
    over agy's argument limit: Claude takes it over stdin, agy would read it from a file for ~6x the tokens.
    """
    from .backends.agy_cli import agy_usage_cached, family_used_pct

    fam = fallback_model(model)
    if not fam:
        return None, "agy offers no matching Claude model"
    if prompt_bytes > MAX_ARG_PROMPT:
        return None, (f"the prompt is {prompt_bytes // 1000} KB; over {MAX_ARG_PROMPT // 1000} KB agy needs about "
                      f"{OVERFLOW_READ:g}x the tokens. Pin fewer files, or continue when the Claude limit resets")
    max_used = int(theme.get("fallback_max_used", 80))
    used = family_used_pct(agy_usage_cached(), fam)
    if used is not None and used >= max_used:
        return None, f"Antigravity quota for {fam} is {used}% used (limit for fallback: {max_used}%)"
    return fam, None


def fallback_model(model: str) -> str | None:
    """agy model family for a claude CLI model: the same model if agy has it, else agy's newest of the
    nearest family, so models newer than this code fall back sensibly too."""
    from .backends.agy_cli import list_agy_families
    from .models import version

    have = [f["id"] for f in list_agy_families()]
    if model in have:
        return model
    known = [(v, mid) for mid in have if (v := version(mid))]
    v = version(model)
    want = AGY_CLAUDE_FALLBACK.get(v[0], "sonnet") if v else "sonnet"
    for family in (want, "sonnet", "opus"):
        best = max(((ver, mid) for (fam, ver), mid in known if fam == family), default=None)
        if best:
            return best[1]
    return None


async def _attempt(h: Hub, tid: str, backend: str, req: TurnRequest, turn: dict) -> None:
    """One CLI run; fills turn text/error/usage and streams events to the UI."""
    streamed: list[str] = []
    turn["text"], turn["error"], turn["usage"] = "", None, {}
    if h.cancelled:  # Stop was pressed while this call was being set up
        turn["error"] = "Cancelled"
        return
    if backend == "agy" and len(req.prompt.encode()) > MAX_ARG_PROMPT:
        turn["prompt_via_file"] = True  # read from a file in parts: several times the tokens (shown on the card)
    try:
        async for ev in BACKENDS[backend].stream(req, h.procs):
            if ev.kind == "text":
                streamed.append(ev.text)
                h.live[tid]["text"] += ev.text
                h.publish({"type": "delta", "turn_id": tid, "text": ev.text})
            elif ev.kind == "tool":
                turn["tools"].append(ev.text)
                h.live[tid]["tools"].append(ev.text)
                h.publish({"type": "tool", "turn_id": tid, "text": ev.text})
            elif ev.kind == "done":
                turn["text"] = (ev.text or "".join(streamed)).strip()
                turn["usage"] = ev.data
            elif ev.kind == "error":
                turn["error"] = ev.text
                turn["usage"] = ev.data
                turn["text"] = "".join(streamed).strip()
    except Exception as e:  # noqa: BLE001
        turn["error"] = f"{type(e).__name__}: {e}"
        turn["text"] = "".join(streamed).strip()
    if not turn["error"] and not turn["text"].strip():
        # e.g. agy in plan mode tried a shell command, got it blocked, and ended without an answer
        shell = any(x.startswith("run_command") for x in turn["tools"])
        turn["error"] = "Empty answer" + (": it tried a shell command, which is blocked outside Full agent"
                                          if shell else "")
    if h.cancelled and turn["error"]:  # the CLI was killed by Stop: that is the reason, not its exit code
        turn["error"] = "Cancelled"
    # never keep a secret in a transcript, even if a model or CLI echoed it
    for k in ("text", "error"):
        if turn.get(k):
            turn[k] = scrub_secrets(turn[k])


# Claude models in agy reach for the shell even when told it is blocked; agy then ends the turn with no answer.
NO_SHELL = ("\n\nTool rule for this turn: there is no shell. Never call run_command: it is refused and ends your turn "
            "without an answer. To look into files use only grep_search, find_by_name, list_dir and view_file.")
SHELL_RETRY = ("\n\nYour previous attempt at this turn called run_command, which ended it without an answer. Answer now; "
               "if you need a file, use only grep_search, find_by_name, list_dir or view_file.")


def _for_agy(prompt: str, model: str, access: str) -> str:
    return prompt + NO_SHELL if access == "readonly" and model.startswith("claude") else prompt


def _blocked_by_shell(turn: dict) -> bool:
    return (turn["error"] or "").startswith("Empty answer: it tried a shell command")


async def _attempt_agy(h: Hub, tid: str, req: TurnRequest, turn: dict) -> None:
    """_attempt through agy; a turn that ended empty because of a shell command gets one more try."""
    from dataclasses import replace

    await _attempt(h, tid, "agy", req, turn)
    if req.access == "full" or h.cancelled or not _blocked_by_shell(turn):
        return
    first = turn["usage"]
    turn["tools"].append("It tried a shell command and ended without an answer: asking once more")
    seen = len(turn["tools"])
    h.publish({"type": "reset", "turn_id": tid, "text": turn["tools"][-1]})
    h.live[tid]["text"] = ""
    before, turn["tools"] = turn["tools"], []  # so only this attempt's own tools explain an empty answer
    await _attempt(h, tid, "agy", replace(req, prompt=req.prompt + SHELL_RETRY), turn)
    turn["tools"] = before[:seen] + turn["tools"]
    for k in ("input_tokens", "fresh_input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens"):
        if first.get(k):  # both calls were paid for
            turn["usage"][k] = (turn["usage"].get(k) or 0) + first[k]


def scrub_secrets(text: str) -> str:
    import os

    for var in ("CLAUDE_CODE_OAUTH_TOKEN",):
        val = os.environ.get(var)
        if val and len(val) >= 16 and val in text:
            text = text.replace(val, f"[{var} removed]")
    return text


def _save_prompt(chat_dir, round_n: int, p: dict, tid: str, prompt: str, access: str) -> dict:
    """Keep the exact prompt a model got (rounds/prompts/, app-owned and not in git),
    with its size per section, so you can see what each answer was based on."""
    import hashlib

    who = re.sub(r"[^A-Za-z0-9]+", "-", p["name"]).strip("-").lower() or "model"
    rel = f"rounds/prompts/{f'round-{round_n:02d}' if round_n else 'helper'}-{who}-{tid}.md"
    f = chat_dir / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(prompt)
    return {"file": rel, "chars": len(prompt), "approx_tokens": approx_tokens(prompt), "access": access,
            "sha1": hashlib.sha1(prompt.encode()).hexdigest()[:12], "sections": prompt_sections(prompt)}


async def _turn_or_error(slug: str, theme: dict, p: dict, round_n: int, prompt: str, access: str,
                         stage: int = 0) -> dict:
    """run_turn for a round: a failure of the app itself (e.g. disk full while copying the chat) becomes
    this participant's error, so the other turns of a parallel step still finish and are saved."""
    tid = uuid.uuid4().hex[:10]
    try:
        return await run_turn(slug, theme, p, round_n, prompt, access, stage=stage, tid=tid,
                              web=bool(theme.get("web_search")))
    except Exception as e:  # noqa: BLE001
        h = hub(slug)
        turn = {"id": tid, "stage": stage, "participant": participant_snapshot(p), "text": "",
                "error": scrub_secrets(f"{type(e).__name__}: {e}"), "usage": {}, "tools": [],
                "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
        h.live.pop(tid, None)
        h.publish({"type": "turn_end", "round": round_n, "turn": turn})
        return turn


async def run_turn(slug: str, theme: dict, p: dict, round_n: int, prompt: str, access: str,
                   stage: int = 0, allow_fallback: bool = True, tid: str | None = None, web: bool = False) -> dict:
    """web: let the model search the web. Only participants get it: helpers and the synthesis work from the chat."""
    h = hub(slug)
    tid = tid or uuid.uuid4().hex[:10]
    snap = participant_snapshot(p)
    if p["backend"] == "agy":
        prompt = _for_agy(prompt, p["model"], access)
    h.live[tid] = {"turn_id": tid, "round": round_n, "stage": stage, "participant": snap, "text": "", "tools": [],
                   "since": time.time()}  # the page shows how long it has been at it
    h.publish({"type": "turn_start", **h.live[tid]})
    started = time.time()
    turn = {"id": tid, "stage": stage, "participant": snap, "text": "", "error": None, "usage": {},
            "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "tools": []}
    chat_dir = T.theme_dir(slug)
    turn["prompt"] = await asyncio.to_thread(_save_prompt, chat_dir, round_n, p, tid, prompt, access)
    stage_dir, baseline = None, {}
    if SANDBOX:  # copying the chat can take a while with big files: keep it off the event loop
        stage_dir, baseline = await (asyncio.to_thread(empty_stage, tid) if access == "paste"
                                     else asyncio.to_thread(prepare_stage, chat_dir, access, tid))
    timeout = float(theme.get("turn_timeout_s", 1200))
    sysp = system_prompt(access, web) if savers(theme)["lean_system"] else None
    # helpers (Scout, Round reviewer, Digest) pass allow_fallback=False: cheap housekeeping
    # must not spend Antigravity quota on a bigger model
    want_fb = allow_fallback and p["backend"] == "claude" and theme.get("claude_fallback", True)
    completed = False
    try:
        skip_claude = want_fb and "claude" in h.claude_limited  # the account hit its limit earlier in this job
        if h.cancelled:  # Stop was pressed while this turn was being set up: don't start the CLI
            turn["error"] = "Cancelled"
        elif not skip_claude:
            req = TurnRequest(prompt=prompt, cwd=stage_dir or chat_dir, model=p["model"], effort=p["effort"],
                              access=access, timeout_s=timeout, web=web, system_prompt=sysp)
            await (_attempt_agy(h, tid, req, turn) if p["backend"] == "agy"
                   else _attempt(h, tid, p["backend"], req, turn))
        hit = not h.cancelled and (skip_claude or (want_fb and is_limit_error(turn["error"], turn["usage"])))
        fb_model = blocked = None
        if hit and not h.cancelled:
            h.claude_limited.add("claude")
            fb_model, blocked = await asyncio.to_thread(_fallback_plan, theme, p["model"], len(prompt.encode()))
            if blocked:
                turn["error"] = f"Claude CLI limit reached; not falling back to agy: {blocked}"
                turn["fallback_skipped"] = blocked
                h.publish({"type": "error", "message": f"{p['name']}: {turn['error']}"})
                fb_model = None
        if fb_model and not h.cancelled:
            reason = "Claude CLI limit already reached in this run" if skip_claude else (turn["error"] or "")[:300]
            note = f"Claude CLI limit reached: retrying via agy ({fb_model})"
            h.live[tid]["text"] = ""
            h.publish({"type": "reset", "turn_id": tid, "text": note})
            turn["tools"].append(note)
            if stage_dir and not skip_claude:
                # Claude may have half-written drafts before hitting its limit: agy starts from a fresh copy
                old_stage = stage_dir
                stage_dir, baseline = await (asyncio.to_thread(empty_stage, f"{tid}-fb") if access == "paste"
                                             else asyncio.to_thread(prepare_stage, chat_dir, access, f"{tid}-fb"))
                await asyncio.to_thread(finish_stage, old_stage, chat_dir, "paste")  # removes it, merges nothing
            req = TurnRequest(prompt=_for_agy(prompt, fb_model, access), cwd=stage_dir or chat_dir, model=fb_model,
                              effort=p["effort"], access=access, timeout_s=timeout, web=web, system_prompt=sysp)
            await _attempt_agy(h, tid, req, turn)
            from .backends.agy_cli import resolve_model

            turn["fallback"] = {"from": "claude CLI", "to": "agy", "model": resolve_model(fb_model, p["effort"]),
                                "reason": reason}
        completed = True
    finally:
        if stage_dir:
            # a failed, cancelled or crashed turn may have left half-written drafts: don't merge them into work/
            ok = completed and not turn["error"] and not h.cancelled
            if access == "full" and not ok:
                turn["work_not_merged"] = True
            merged = await asyncio.to_thread(finish_stage, stage_dir, chat_dir, access if ok else "paste",
                                             baseline, p["name"])
            if merged["conflicts"]:
                # another turn in this step changed the same file: this turn's version was kept beside it
                turn["file_conflicts"] = merged["conflicts"]
            if merged.get("too_big"):
                turn["files_too_big"] = merged["too_big"]
            if merged.get("refused"):
                turn["files_refused"] = merged["refused"]
    if h.cancelled and (is_limit_error(turn["error"]) or not turn["error"] and not turn["text"]):
        turn["error"] = "Cancelled"
    turn["usage"].setdefault("duration_s", round(time.time() - started, 1))
    turn["usage"]["wall_s"] = round(time.time() - started, 1)
    h.live.pop(tid, None)
    h.publish({"type": "turn_end", "round": round_n, "turn": turn})
    return turn


def _digest(slug: str, theme: dict) -> str | None:
    return T.read_output(slug, "rounds/digest.md") if theme.get("digest_upto") else None


def normalize_plan(theme: dict, plan: list[list[str]] | None, order: str = "sequential") -> list[list[str]]:
    """Steps of participant ids. Steps run in order; ids inside a step run in parallel."""
    ids = [p["id"] for p in theme["participants"]]
    if not plan:
        return [ids] if order == "parallel" else [[i] for i in ids]
    seen: set[str] = set()
    out = []
    for step in plan:
        step = [i for i in step if i in ids and i not in seen]
        seen.update(step)
        if step:
            out.append(step)
    return out


def plan_order(plan: list[list[str]]) -> str:
    if len(plan) == 1 and len(plan[0]) > 1:
        return "parallel"
    return "sequential" if all(len(s) == 1 for s in plan) else "mixed"


def unfinished(theme: dict, rnd: dict) -> list[tuple[int, list[str]]]:
    """What a stopped round still needs: (step number, ids of the participants without a full answer).
    Empty once the round was reviewed. A turn the moderator dropped or rewrote counts as done."""
    if rnd.get("review"):
        return []
    here = {p["id"] for p in theme["participants"]}
    done = {t["participant"]["id"] for t in rnd["turns"]
            if t.get("dropped") or (t.get("text") and (t.get("edited") or not t.get("error")))}
    todo = [(k, [i for i in step if i in here and i not in done]) for k, step in enumerate(rnd.get("plan") or [], start=1)]
    return [(k, ids) for k, ids in todo if ids]


def resumable(theme: dict, rounds: list[dict]) -> dict | None:
    """The last round, if it stopped part-way: for the Continue button."""
    todo = unfinished(theme, rounds[-1]) if rounds else []
    if not todo:
        return None
    r = rounds[-1]
    return {"n": r["n"], "steps": [ids for _, ids in todo], "rounds_left": r.get("rounds_left", 0)}


def _put_turn(rnd: dict, t: dict) -> None:
    """Add an answer to the round, in place of the same participant's failed one when the round is continued."""
    pid = t["participant"]["id"]
    old = next((i for i, x in enumerate(rnd["turns"]) if x["participant"]["id"] == pid), None)
    if old is None:
        rnd["turns"].append(t)
    elif t["text"] or not rnd["turns"][old]["text"]:  # a cut-off answer is worth more than none
        rnd["turns"][old] = t


async def _run_batch(slug: str, n_rounds: int, plan: list[list[str]], note: str, files: str = "all",
                     resume: bool = False) -> None:
    """resume: the first of the n_rounds is the last saved round, which goes on where it stopped."""
    h = hub(slug)
    theme = T.load_theme(slug)
    link = T.theme_dir(slug) / "project"
    if link.is_symlink() and not link.exists():
        h.publish({"type": "error", "message": "This chat's project folder is missing (deleted?): its shared "
                   "files and instructions are left out. Use the chat's Project menu to remove or change it."})
    # a "files left out" run reads only the transcript, so it doesn't need (or pay for) a brief
    if files != "none" and await asyncio.to_thread(scout_needed, theme, T.theme_dir(slug)):
        try:
            await _run_scout(slug)
        except Exception as e:  # noqa: BLE001 - the discussion can go on without a brief
            h.publish({"type": "error", "message": f"Scout failed, continuing without a brief: {e}"})
    next_note, note_source = note, "moderator"
    stop_reason = ""
    for i in range(n_rounds):
        if h.cancelled:  # checked first: a digest after Stop would be paid for nothing
            break
        resuming = resume and i == 0
        if not resuming:
            await _maybe_auto_digest(slug)
        if h.cancelled:
            break
        theme = T.load_theme(slug)
        rounds = T.load_rounds(slug)
        if resuming:
            rnd = rounds.pop()
            n, steps, todo = rnd["n"], rnd["plan"], dict(unfinished(theme, rnd))
            T.backup_round(slug, n, "continue")  # keeps the failed answers that are replaced below
            for key in ("ended", "stopped_limit"):
                rnd.pop(key, None)
            if theme.get("digest_upto", 0) >= n:  # a digest of the half-done round would hide the rest of it
                theme = T.update_theme(slug, lambda th: th.update(digest_upto=0))
        else:
            n = (rounds[-1]["n"] + 1) if rounds else 1
            steps = normalize_plan(theme, plan)
            if not steps:
                raise RuntimeError("the round plan has no participants")
            todo = dict(enumerate(steps, start=1))
            rnd = {"n": n, "order": plan_order(steps), "plan": steps, "note": next_note,
                   "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "turns": []}
            if next_note and note_source != "moderator":
                rnd["note_source"] = note_source
            if files == "none":
                rnd["files"] = "none"
        rnd["rounds_left"] = n_rounds - 1 - i  # so continuing a stopped round can also finish the run
        next_note, note_source = "", "moderator"
        T.save_round(slug, rnd)
        h.publish({"type": "round_start", "round": rnd})
        await asyncio.to_thread(snapshot, slug, f"Before {'continuing ' if resuming else ''}round {n}")
        d = T.theme_dir(slug)
        # read-only chats with all files pasted run without tools (reads file text: off the event loop)
        access = "paste" if files == "none" else await asyncio.to_thread(effective_access, theme, d)
        digest = _digest(slug, theme)
        by_id = {p["id"]: p for p in theme["participants"]}

        for k, step in enumerate(steps, start=1):
            if h.cancelled or stop_reason:
                break
            if k not in todo:  # answered before the round stopped
                continue
            h.activity = (f"Running discussion round {n}" + (f", step {k} of {len(steps)}" if len(steps) > 1 else "")
                          + (f" ({i + 1} of {n_rounds} in this run)" if n_rounds > 1 else ""))
            members = [by_id[pid] for pid in todo[k]]
            # only earlier steps: a continued step may already have the answers given in parallel with these
            visible = [t for t in rnd["turns"] if not t.get("dropped") and t["stage"] < k]
            prompts = await asyncio.to_thread(lambda: [
                build_turn_prompt(theme, d, p, rounds, n, rnd["note"], visible, digest,
                                  peers=[by_id[i]["name"] for i in step if i in by_id and i != p["id"]], files=files,
                                  note_source=rnd.get("note_source", "moderator"))
                for p in members
            ])
            if access == "full" and not SANDBOX and len(members) > 1:
                # outside Docker all turns write into the same folder, so parallel Full-agent
                # turns run one after another (same prompts, so the answers stay independent)
                results = [await _turn_or_error(slug, theme, p, n, pr, access, stage=k) for p, pr in zip(members, prompts)]
            else:
                results = await asyncio.gather(*[
                    _turn_or_error(slug, theme, p, n, pr, access, stage=k) for p, pr in zip(members, prompts)])
            label = members[0]["name"] if len(members) == 1 else f"step {k}"
            changed = await asyncio.to_thread(enforce_access, slug, access, f"{label} in round {n}")
            for t in results:
                if t.get("fallback_skipped") or is_limit_error(t["error"], t["usage"]):
                    who = t["participant"]["name"]
                    if t.get("fallback"):
                        stop_reason = f"{who} hit the Claude CLI limit, and the agy fallback hit its limit too"
                    elif t["participant"]["backend"] == "claude":
                        stop_reason = f"{who} hit the Claude CLI limit and couldn't fall back"
                    else:
                        stop_reason = f"{who} hit the Antigravity limit"
                if changed:
                    t["file_changes"] = changed
                    t["file_changes_reverted"] = access != "full"
                    t["file_changes_shared"] = len(members) > 1
                _put_turn(rnd, t)
            T.save_round(slug, rnd)
        rnd["ended"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        T.save_round(slug, rnd)
        if stop_reason:
            # as the estimate warns: the rest of the run would only answer an empty turn
            rnd["stopped_limit"] = stop_reason
            T.save_round(slug, rnd)
        h.publish({"type": "round_end", "round": rnd})
        if stop_reason:
            h.publish({"type": "error", "message": f"Run stopped: {stop_reason}. The remaining steps and rounds "
                       "were not run. Press Continue when the limit resets; the answers so far are kept. To go on now, first "
                       "change the model or the fallback in Setup."})
            break
        if h.cancelled:
            break
        review = await _review_round(slug, rnd)
        more = i < n_rounds - 1
        if review and more and review.get("converged") and helpers(T.load_theme(slug))["review"]["stop_on_converge"]:
            rnd["stopped_early"] = n_rounds - 1 - i  # rounds skipped
            T.save_round(slug, rnd)
            h.publish({"type": "round_end", "round": rnd})
            break
        if review and review.get("next_note") and helpers(T.load_theme(slug))["review"]["facilitator"]:
            next_note, note_source = review["next_note"], "facilitator"


def _require_ok(h: Hub, t: dict, what: str) -> None:
    """Helpers and synthesis save their output only when the turn finished cleanly.

    After a timeout, crash or cancel the turn keeps its partial text; saving that
    would feed a truncated brief/digest/summary into later rounds.
    """
    if t["error"] or h.cancelled or not t["text"]:
        why = t["error"] or ("cancelled" if h.cancelled else "empty answer")
        kept = f" ({len(t['text'])} chars of partial output discarded)" if t["text"] else ""
        raise RuntimeError(f"{what} not saved: {why}{kept}")


def _helper_participant(spec: dict, name: str) -> dict:
    return {"id": name.lower(), "name": name, "backend": spec["backend"], "model": spec["model"],
            "effort": spec.get("effort", "low"), "role": "custom"}


async def _run_scout(slug: str) -> None:
    """Scout reads the context (pasted when it fits, else with tools) and writes context/brief.md
    (pinned for all participants)."""
    h = hub(slug)
    theme = T.load_theme(slug)
    spec = helpers(theme)["scout"]
    h.activity = "Scout is reading the files"
    d = T.theme_dir(slug)
    access = await asyncio.to_thread(scout_access, theme, d)
    # taken before the files are read: one added or changed while the Scout works makes the brief stale
    sig = await asyncio.to_thread(files_signature, theme)
    prompt = await asyncio.to_thread(build_scout_prompt, theme, int(spec.get("max_words", 1500)), access)
    t = await run_turn(slug, theme, _helper_participant(spec, "Scout"), 0, prompt, access, allow_fallback=False)
    await asyncio.to_thread(enforce_access, slug, access, "scout")
    _require_ok(h, t, "Scout brief")
    d = T.theme_dir(slug)
    (d / BRIEF).write_text(t["text"].strip() + "\n")

    def note_brief(theme):
        theme["pinned"] = list(dict.fromkeys([*theme.get("pinned", []), BRIEF]))
        theme["brief_sig"] = sig
        theme.setdefault("scout_log", []).append({"by": f"{spec['backend']}/{spec['model']}",
                                                  "usage": t.get("usage", {}),
                                                  "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    await asyncio.to_thread(T.update_theme, slug, note_brief)
    await asyncio.to_thread(snapshot, slug, "Scout brief")
    h.publish({"type": "output", "file": BRIEF})


async def _review_round(slug: str, rnd: dict) -> dict | None:
    """Facilitator and/or convergence judge after a round, in one cheap call."""
    theme = T.load_theme(slug)
    spec = helpers(theme)["review"]
    if not (spec["facilitator"] or spec["judge"]) or not any(t.get("text") for t in rnd["turns"]):
        return None
    h = hub(slug)
    h.activity = f"Reviewing round {rnd['n']}"
    try:
        prompt = await asyncio.to_thread(build_review_prompt, theme, T.theme_dir(slug), T.load_rounds(slug),
                                         _digest(slug, theme), spec["facilitator"], spec["judge"])
        t = await run_turn(slug, theme, _helper_participant(spec, "Reviewer"), 0, prompt, "paste",
                           allow_fallback=False)
        await asyncio.to_thread(enforce_access, slug, "paste", "review")
    except Exception as e:  # noqa: BLE001
        h.publish({"type": "error", "message": f"Round review failed: {e}"})
        return None
    if t["error"] or not t["text"]:
        if t["error"]:
            h.publish({"type": "error", "message": f"Round review not used: {t['error']}"})
        return None
    review = parse_review(t["text"]) | {"by": f"{spec['backend']}/{spec['model']}", "usage": t.get("usage", {})}
    change = review.pop("change", "")
    if change and not review.get("converged"):
        change = parse_change(theme, T.load_rounds(slug), change)
        if change:
            review["change"] = change
    rnd["review"] = review
    T.save_round(slug, rnd)
    h.publish({"type": "round_end", "round": rnd})
    return review


@_claims
def start_scout(slug: str) -> None:
    h = hub(slug)
    _check_free(h)
    h.cancelled = False
    h.activity = "Scout is reading the files"
    h.task = asyncio.create_task(_job(slug, lambda: _run_scout(slug), "awaiting_decision"))


async def _run_advisor(slug: str, spec: dict, answers: list[dict] | None, fresh: bool = False) -> None:
    """Setup advisor: reads the topic and files, saves a checked suggestion to rounds/setup-suggestion.json."""
    import json

    from . import advisor as A
    from .backends.agy_cli import list_agy_families
    from .backends.claude_cli import CLAUDE_EFFORTS
    from .models import claude_models

    h = hub(slug)
    theme = T.load_theme(slug)
    d = T.theme_dir(slug)
    h.activity = "Suggesting the setup"
    fams = await asyncio.to_thread(list_agy_families, False)
    used = {p["model"] for p in theme["participants"]}  # an older model is suggested only if the chat has it
    models = A.catalog_models([m for m in claude_models() if not m["older"] or m["id"] in used], CLAUDE_EFFORTS, fams)
    prev_path = d / A.SUGGESTION
    last = T.read_json(prev_path, None, tries=3)
    answers = A.merge_answers(last, answers)  # every answer so far, not only the newest ones
    # "Suggest again" starts over, but still knows the answers; an update also revises the last suggestion
    previous = None if fresh or not (answers or (theme.get("advisor_note") or "").strip()) else last
    if previous and int(previous.get("continues_after") or 0) != len(T.load_rounds(slug)):
        previous = None  # made for another point of the chat (e.g. the setup before round 1): start over
    prompt, access = await asyncio.to_thread(A.build_advisor_prompt, theme, models, answers, previous,
                                           spec["backend"])
    # like the other helpers: never spend Antigravity quota on a Claude limit
    t = await run_turn(slug, theme, _helper_participant(spec, "Advisor"), 0, prompt, access, allow_fallback=False)
    await asyncio.to_thread(enforce_access, slug, access, "advisor")
    if t["text"]:  # keep what was paid for, even if the call then failed
        (d / A.RAW_ANSWER).parent.mkdir(exist_ok=True)
        (d / A.RAW_ANSWER).write_text(t["text"])
    _require_ok(h, t, "Setup suggestion")
    try:
        raw = A.parse_json(t["text"])
        sug = A.normalize(raw, models, [f["path"] for f in T.list_files(slug)], answers)
    except Exception as e:  # noqa: BLE001 - any odd shape: keep the answer, report, don't crash
        raise RuntimeError(f"Setup suggestion not usable ({type(e).__name__}: {e}). "
                           f"The answer is saved in {A.RAW_ANSWER}.") from e
    after = len(T.load_rounds(slug))
    if after:  # a continuation: apply() keeps the topic's first block and adds one for this goal
        sug |= {"continues_after": after, "next_goal": (theme.get("next_goal") or "").strip()}
    sug |= {"by": f"{spec['backend']}/{spec['model']}", "usage": t.get("usage", {}),
            "fallback": t.get("fallback"), "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "answers": answers, "revised": previous is not None}
    prev_path.parent.mkdir(exist_ok=True)
    T.write_json(prev_path, sug)
    h.publish({"type": "suggestion"})


@_claims
def start_advisor(slug: str, spec: dict, answers: list[dict] | None = None, fresh: bool = False) -> None:
    h = hub(slug)
    _check_free(h)
    h.cancelled = False
    status = T.load_theme(slug).get("status", "idle")  # suggesting doesn't change where the chat is
    h.activity = "Suggesting the setup"  # set now, so the first refresh shows progress
    h.task = asyncio.create_task(_job(slug, lambda: _run_advisor(slug, spec, answers, fresh), status, status))


async def _job(slug: str, coro_factory, final_status: str, failed_status: str = "awaiting_decision") -> None:
    h = hub(slug)
    def start(theme):
        theme["status"] = "running"
        theme.pop("notice", None)
    await asyncio.to_thread(T.update_theme, slug, start)  # may wait for a route that holds the chat's lock
    h.publish({"type": "status", "status": "running"})
    status = final_status
    try:
        # commit the moderator's own edits first, so no revert later in this job can lose them
        await asyncio.to_thread(snapshot, slug, "Moderator changes")
        await coro_factory()
    except Exception as e:  # noqa: BLE001
        h.publish({"type": "error", "message": f"{type(e).__name__}: {e}"})
        status = failed_status
    finally:
        for proc in list(h.procs):  # a CLI still running after the job failed has nobody to read its answer
            kill_proc(proc)
        end = failed_status if h.cancelled and status == "finished" else status
        await asyncio.to_thread(T.update_theme, slug, lambda theme: theme.update(status=end))
        h.cancelled = False  # the activity stays until the next job sets its own: pages read it only while busy
        h.live.clear()
        h.claude_limited.clear()
        h.publish({"type": "status", "status": end})


@_claims
def start_rounds(slug: str, n_rounds: int, plan: list[list[str]], note: str, files: str = "all") -> None:
    h = hub(slug)
    _check_free(h)
    h.cancelled = False
    # said before the job starts, so no page shows a bare "Running" (the steps then say more)
    h.activity = f"Running discussion round {len(T.list_round_numbers(T.theme_dir(slug))) + 1}"
    h.task = asyncio.create_task(
        _job(slug, lambda: _run_batch(slug, n_rounds, plan, note, files), "awaiting_decision"))


@_claims
def start_resume(slug: str, more: bool = True) -> None:
    """Go on with the last round where it stopped; more: then also run the rounds left from that run."""
    h = hub(slug)
    _check_free(h)
    rounds = T.load_rounds(slug)
    info = resumable(T.load_theme(slug), rounds)
    if not info:
        raise ValueError("the last round has nothing left to continue")
    h.cancelled = False
    h.activity = f"Continuing discussion round {info['n']}"
    r = rounds[-1]
    h.task = asyncio.create_task(_job(slug, lambda: _run_batch(
        slug, 1 + (info["rounds_left"] if more else 0), r["plan"], "", r.get("files", "all"), resume=True), "awaiting_decision"))


def _pick(theme: dict, spec: dict) -> dict:
    if spec.get("participant_id"):
        p = next(p for p in theme["participants"] if p["id"] == spec["participant_id"])
        return {**p}
    return {"id": "synth", "name": spec.get("name") or "Rapporteur", "backend": spec["backend"],
            "model": spec["model"], "effort": spec.get("effort", "high"), "role": "custom"}


@_claims
def start_synthesis(slug: str, spec: dict, template: str, extra: str, name: str | None = None) -> None:
    h = hub(slug)
    _check_free(h)
    h.cancelled = False
    tpl = SYNTH_TEMPLATES[template]
    out = name or tpl["file"]
    h.activity = f"Generating {tpl['label'].lower()}" + ("" if out == tpl["file"] else f" {out}")

    async def go():
        theme = T.load_theme(slug)
        p = _pick(theme, spec) | {"name": f"{_pick(theme, spec)['name']} — synthesis"}
        prompt = await asyncio.to_thread(build_synthesis_prompt, theme, T.theme_dir(slug), T.load_rounds(slug),
                                         tpl["prompt"], extra)
        access = await asyncio.to_thread(synthesis_access, theme, T.theme_dir(slug))
        t = await run_turn(slug, theme, p, 0, prompt, access)
        await asyncio.to_thread(enforce_access, slug, access, "synthesis")
        _require_ok(h, t, out)
        # who wrote it is kept in chat.json: the document itself doesn't mention models
        (T.theme_dir(slug) / out).write_text(t["text"].strip() + "\n")
        def note_output(theme):
            theme.setdefault("outputs", [])
            theme.setdefault("outputs_by", {})[out] = {
                "backend": t["participant"]["backend"], "model": t["participant"]["model"],
                "effort": t["participant"]["effort"], "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "template": template, "after_round": len(T.load_rounds(slug))}
            if out not in theme["outputs"]:
                theme["outputs"].append(out)
        await asyncio.to_thread(T.update_theme, slug, note_output)
        h.publish({"type": "output", "file": out, "document": True})

    h.task = asyncio.create_task(_job(slug, go, "finished"))


@_claims
def start_digest(slug: str, spec: dict, upto: int) -> None:
    h = hub(slug)
    _check_free(h)
    h.cancelled = False
    h.activity = f"Compressing rounds 1–{upto}"
    h.task = asyncio.create_task(_job(slug, lambda: _digest_to(slug, spec, upto), "awaiting_decision"))


async def _digest_to(slug: str, spec: dict, upto: int) -> None:
    """Write rounds/digest.md covering rounds 1..upto (incrementally from the previous digest)."""
    h = hub(slug)
    theme = T.load_theme(slug)
    prev_upto = theme.get("digest_upto", 0)
    prev = _digest(slug, theme)
    p = _pick(theme, spec) | {"name": "Digest"}
    h.activity = f"Compressing rounds 1–{upto}"
    prompt = build_digest_prompt(theme, T.load_rounds(slug), upto, prev, prev_upto)
    t = await run_turn(slug, theme, p, 0, prompt, "paste", allow_fallback=False)
    await asyncio.to_thread(enforce_access, slug, "paste", "digest")
    _require_ok(h, t, "Digest")
    (T.theme_dir(slug) / "rounds" / "digest.md").write_text(t["text"] + "\n")
    def note_digest(theme):
        theme["digest_upto"] = upto
        theme.setdefault("digest_log", []).append({"upto": upto, "by": f"{p['backend']}/{p['model']}",
                                                   "usage": t.get("usage", {}),
                                                   "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    await asyncio.to_thread(T.update_theme, slug, note_digest)
    h.publish({"type": "output", "file": "rounds/digest.md"})


def auto_digest_upto(theme: dict, rounds: list[dict], digest: str | None) -> int:
    """Round number to digest up to before the next round, or 0 when not needed."""
    s = savers(theme)
    if not s["auto_digest"] or not rounds:
        return 0
    prev_upto = theme.get("digest_upto", 0) if digest else 0
    upto = rounds[-1]["n"] - max(0, int(s["keep_rounds"]))
    if upto <= prev_upto:
        return 0
    hist = transcript(rounds, digest, prev_upto, rounds[-1]["n"] + 1)
    return upto if approx_tokens(hist) > int(s["digest_threshold"]) else 0


async def _maybe_auto_digest(slug: str) -> None:
    theme = T.load_theme(slug)
    upto = auto_digest_upto(theme, T.load_rounds(slug), _digest(slug, theme))
    if upto:
        try:
            await _digest_to(slug, savers(theme)["digest_model"], upto)
        except Exception as e:  # noqa: BLE001 - a failed digest must not stop the discussion
            hub(slug).publish({"type": "error", "message": f"Automatic digest failed, continuing with the full history: {e}"})


def cancel(slug: str) -> bool:
    h = hub(slug)
    if not h.busy:
        return False
    h.cancelled = True
    for proc in list(h.procs):
        kill_proc(proc)
    return True


# ---------- pre-run estimate ----------

# Fixed input each CLI adds on top of our prompt (rough, from measured turns).
OVERHEAD = {"claude_lean": 800, "claude_full": 15_000, "agy": 10_000}
DEFAULT_ANSWER_TOKENS = 600
QUOTA_WARN_PCT = 80
# Reading files with tools: every tool call re-sends the whole conversation, so a first look
# costs a multiple of the files' size. Measured in review 2 (~65k tokens of files): ~220-290k
# input per participant in its first round, ~60-80k later, and ~1.2M for the Scout.
READ_FIRST, READ_LATER, SCOUT_READ = 3.5, 0.5, 18.0
# agy gets its prompt as one command-line argument; above base.MAX_ARG_PROMPT bytes it has to read
# it from a file in parts instead. Measured in review 3: ~6x the prompt's tokens (85-100k-token
# prompts cost 476k and 775k input). Pinned files above PIN_WARN_KB are pasted into every call.
OVERFLOW_READ = 6.0
PIN_WARN_KB = 150
DIGEST_RATIO = 0.25  # the digest prompt asks for 20-30% of the original length


def _tool_read_tokens(theme: dict, d, pasted: list[str]) -> int:
    """Rough tokens of the files a model would read with tools (not pasted, not the Scout's brief).
    From file sizes, so it stays cheap: no PDF extraction here."""
    tok = 0
    for f in T.list_files(theme["slug"]):
        if f["path"] in pasted or f["path"] == BRIEF:
            continue
        tok += f["size"] // (40 if f["path"].lower().endswith(".pdf") else 4)
    return tok


def estimate(theme: dict, n_rounds: int, plan: list[list[str]], note: str = "", files: str = "all") -> dict:
    """Rough input tokens and model calls for the next run, plus Antigravity quota warnings.

    The first round's prompts are built for real; later answers are assumed to be as
    long as the average answer so far, and automatic digests are played through round by
    round. Tool reads (read-only chats with files that aren't pasted) are a rough guess from
    the file sizes.
    """
    slug = theme["slug"]
    d = T.theme_dir(slug)
    rounds = T.load_rounds(slug)
    steps = normalize_plan(theme, plan)
    by_id = {p["id"]: p for p in theme["participants"]}
    access = "paste" if files == "none" else effective_access(theme, d)
    hs = helpers(theme)
    need_scout = files != "none" and scout_needed(theme, d)
    if need_scout and access == "readonly" and hs["scout"].get("brief_only"):
        access = "paste"  # the Scout writes its brief first; participants then use only that
    pasted = pasted_files(theme, d)[0]
    file_tok = _tool_read_tokens(theme, d, pasted) if access in ("readonly", "full") or need_scout else 0
    reads = 0
    digest = _digest(slug, theme)
    answers = [approx_tokens(t["text"]) for r in rounds for t in r["turns"] if t.get("text") and not t.get("dropped")]
    avg = round(sum(answers) / len(answers)) if answers else DEFAULT_ANSWER_TOKENS
    lean = savers(theme)["lean_system"]
    # what each participant's latest comparable turn read on top of its prompt: CLI overhead and tool reads
    measured: dict[str, int] = {}
    now = {p["id"]: p["backend"] for p in theme["participants"]}
    had_turn: set[str] = set()
    for r in rounds:
        if (r.get("files") or "all") != files:
            continue  # a round without the files says nothing about one with them, and vice versa
        for t in r["turns"]:
            pid, u, pr = t["participant"]["id"], t.get("usage") or {}, t.get("prompt") or {}
            if not u.get("input_tokens") or pr.get("access", access) != access or t["participant"]["backend"] != now.get(pid) \
                    or t.get("fallback") or t.get("prompt_via_file"):
                continue  # another CLI or way of reading the prompt: no guide for the next turn
            extra = max(0, int(u["input_tokens"]) - int(pr.get("approx_tokens") or 0))
            if access in ("readonly", "full") and pid not in had_turn:
                # a first look at the files reads much more than later ones (see READ_FIRST)
                over = OVERHEAD["agy"] if now[pid] == "agy" else OVERHEAD["claude_lean" if lean else "claude_full"]
                extra = over + round(max(0, extra - over) * READ_LATER / READ_FIRST)
            had_turn.add(pid)
            measured[pid] = extra
    n = (rounds[-1]["n"] + 1) if rounds else 1
    per: dict[str, dict] = {}
    by_backend = {"claude": 0, "agy": 0}
    calls = 0
    claude_calls: dict[str, int] = {}
    overflow: set[str] = set()
    per_round = sum(len(s) for s in steps)

    def helper_call(key: str, name: str, spec: dict, prompt_tok: int) -> None:
        """Count one call of a helper whose prompt is pasted (reviewer, digest)."""
        nonlocal calls, reads
        be = spec["backend"]
        tok = prompt_tok + (OVERHEAD["agy"] if be == "agy" else OVERHEAD["claude_lean" if lean else "claude_full"])
        if be == "agy" and prompt_tok * 4 > MAX_ARG_PROMPT:
            reads += round(tok * (OVERFLOW_READ - 1))
            tok = round(tok * OVERFLOW_READ)
            overflow.add(name)
        e = per.setdefault(key, {"name": name, "backend": be, "model": spec["model"], "tokens": 0})
        e["tokens"] += tok
        by_backend[be] += tok
        calls += 1
        if be == "claude":
            ck = f"{spec['model']}|{spec.get('effort', 'low')}"
            claude_calls[ck] = claude_calls.get(ck, 0) + 1

    # the history each round carries: the digest plus the rounds after it, which auto digest folds in
    sv = savers(theme)
    dig_upto = theme.get("digest_upto", 0) if digest else 0
    dig_tok = approx_tokens(digest or "")
    sizes = {r["n"]: approx_tokens(transcript([r], None, 0, r["n"] + 1)) for r in rounds if r["n"] > dig_upto}
    hist0 = dig_tok + sum(sizes.values())
    digests = 0
    review_on = hs["review"]["facilitator"] or hs["review"]["judge"]
    for i in range(n_rounds):
        upto = n + i - 1 - max(0, int(sv["keep_rounds"]))
        if sv["auto_digest"] and upto > dig_upto and dig_tok + sum(sizes.values()) > int(sv["digest_threshold"]):
            old = dig_tok + sum(v for k, v in sizes.items() if k <= upto)
            helper_call("_digest", "Digest", _pick(theme, sv["digest_model"]), old + 200)
            digests += 1
            dig_tok, dig_upto = round(old * DIGEST_RATIO), upto
            sizes = {k: v for k, v in sizes.items() if k > upto}
        grown = dig_tok + sum(sizes.values()) - hist0  # compared with the prompt built for real below
        seen_before = 0
        for step in steps:
            for pid in step:
                p = by_id[pid]
                if pid not in per:  # build the real prompt once (round 1 of this run, no answers yet this round)
                    peers = [by_id[q]["name"] for q in step if q != pid]
                    text = build_turn_prompt(theme, d, p, rounds, n, note, [], digest, peers=peers, files=files)
                    per[pid] = {"name": p["name"], "backend": p["backend"], "model": p["model"],
                                "base": approx_tokens(text), "bytes": len(text.encode()), "tokens": 0}
                over = OVERHEAD["agy"] if p["backend"] == "agy" else OVERHEAD["claude_lean" if lean else "claude_full"]
                tok = per[pid]["base"] + over + avg * seen_before + grown
                if p["backend"] == "agy" and per[pid]["bytes"] + 4 * (avg * seen_before + grown) > MAX_ARG_PROMPT:
                    extra_read = round(tok * (OVERFLOW_READ - 1))  # read from a file in parts
                    tok += extra_read
                    reads += extra_read
                    overflow.add(p["name"])
                if pid in measured:
                    tok += max(0, measured[pid] - over)
                elif access in ("readonly", "full") and file_tok:
                    r_tok = round(file_tok * (READ_FIRST if i == 0 else READ_LATER))
                    tok += r_tok
                    reads += r_tok
                per[pid]["tokens"] += tok
                by_backend[p["backend"]] += tok
                calls += 1
                if p["backend"] == "claude":  # the Claude limit is the one most likely to bite
                    ck = f"{p['model']}|{p['effort']}"
                    claude_calls[ck] = claude_calls.get(ck, 0) + 1
            seen_before += len(step)
        sizes[n + i] = avg * per_round
        if review_on:
            helper_call("_review", "Round reviewer", hs["review"], dig_tok + sum(sizes.values()) + 400)
    extra = []
    if need_scout:
        calls += 1
        sc = hs["scout"]
        pasted_scout = scout_access(theme, d) == "paste"
        scout_tok = _tool_read_tokens(theme, d, [])  # the Scout sees every file, pinned ones too
        s_read = scout_tok if pasted_scout else round(scout_tok * SCOUT_READ)  # pasted once vs tool reads
        if pasted_scout:
            sp = build_scout_prompt(theme, int(sc.get("max_words", 1500)), "paste")  # built for real: exact size
            scout_tok = s_read = approx_tokens(sp)
            if sc["backend"] == "agy" and T.nbytes(sp) > MAX_ARG_PROMPT:
                s_read = round(scout_tok * OVERFLOW_READ)  # agy reads the pasted prompt from a file
                overflow.add("Scout")
        s_tok = s_read + (OVERHEAD["agy"] if sc["backend"] == "agy"
                          else OVERHEAD["claude_lean" if lean else "claude_full"])
        if s_read != scout_tok:
            reads += s_read - (scout_tok if pasted_scout else 0)
        per["_scout"] = {"name": "Scout", "backend": sc["backend"], "model": sc["model"], "tokens": s_tok}
        by_backend[sc["backend"]] = by_backend.get(sc["backend"], 0) + s_tok
        extra.append("Scout brief")
        if sc["backend"] == "claude":
            ck = f"{sc['model']}|{sc['effort']}"
            claude_calls[ck] = claude_calls.get(ck, 0) + 1
    if review_on:
        extra.append(f"round review ×{n_rounds}")
    if digests:
        extra.append("digest" + (f" ×{digests}" if digests > 1 else ""))
    # quota of every Antigravity model this run may use (agy participants and helpers, and Claude fallback)
    from .backends.agy_cli import agy_usage_cached, family_used_pct

    usage = agy_usage_cached()
    fams = {p["model"] for p in per.values() if p["backend"] == "agy"}
    panel_fams = {p["model"] for k, p in per.items() if p["backend"] == "agy" and not k.startswith("_")}
    if theme.get("claude_fallback", True):  # helpers never fall back
        fb_fams = {f for f in (fallback_model(p["model"]) for k, p in per.items()
                               if p["backend"] == "claude" and not k.startswith("_")) if f}
    else:
        fb_fams = set()
    fb_max = int(theme.get("fallback_max_used", 80))
    quota, warnings, notes = [], [], []
    if theme.get("web_search"):
        notes.append("Web search is on: searches add tokens that aren't counted here until a round has run with them")
    big = [p["name"] for k, p in per.items() if p["backend"] == "claude" and p.get("bytes", 0) > MAX_ARG_PROMPT]
    if big and fb_fams:  # same rule as _fallback_plan
        notes.append(f"{', '.join(big)}: prompt over {MAX_ARG_PROMPT // 1000} KB. Fine for the claude CLI, but at a Claude "
                     "limit the run stops instead of falling back to agy")
    if overflow:
        warnings.append(f"{', '.join(sorted(overflow))}: prompt over agy's {MAX_ARG_PROMPT // 1000} KB command-line limit, "
                        f"so agy reads it from a file (~{OVERFLOW_READ:g}x the tokens). Pin fewer files for Gemini.")
    pins = [] if files == "none" else list(theme.get("pinned", [])) + T.project_pins(theme)
    pin_kb = sum(f["size"] for f in T.list_files(slug) if f["path"] in pins) // 1024
    if pin_kb > PIN_WARN_KB:
        warnings.append(f"Pinned files total {pin_kb} KB, pasted into every call: pin only what each round needs.")
    fb_over = []  # fallback models at the chat's limit: one warning for all of them
    for fam in sorted(fams | fb_fams):
        used = family_used_pct(usage, fam)
        if used is None:
            continue
        quota.append({"model": fam, "used": used})
        if fam in fams and used >= QUOTA_WARN_PCT:
            warnings.append(f"Antigravity quota for {fam} ({'participant' if fam in panel_fams else 'helper'}) is {used}% used")
        if fam in fb_fams and used >= fb_max:
            fb_over.append(used)
    if fb_over:  # same rule as _fallback_plan: at the chat's limit the fallback is refused
        warnings.append(f"Antigravity quota for Claude models is {max(fb_over)}% used: at your {fb_max}% limit, "
                        "so a Claude limit will stop the run instead of falling back")
    return {"calls": calls, "input_tokens": sum(by_backend.values()), "by_backend": by_backend,
            "per_participant": [{k: v for k, v in p.items() if k not in ("base", "bytes")} for p in per.values()],
            "helpers": extra, "avg_answer_tokens": avg, "tool_reads": access in ("readonly", "full"),
            "read_tokens": reads,
            "claude_calls": [{"model": k.split("|")[0], "effort": k.split("|")[1], "calls": v}
                             for k, v in sorted(claude_calls.items(), key=lambda kv: -kv[1])],
            "measured": bool(measured),
            "quota": quota, "warnings": warnings, "notes": notes, "quota_ok": usage.get("ok", False)}
