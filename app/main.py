"""FastAPI app: REST for themes/files/turns, SSE for live rounds, static UI."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import runner
from . import themes as T
from .backends.agy_cli import agy_usage_cached, list_agy_families
from .backends.claude_cli import CLAUDE_EFFORTS
from .model_info import EFFORT_INFO, info_for
from .helpers import DEFAULT_HELPERS, scout_needed, apply_change
from .prompts import DEFAULT_SAVERS
from .sandbox import PAID_API_VARS, SANDBOX, clear_stages, ensure_homes
from .roles import PRESETS, ROLES, SYNTH_TEMPLATES
from . import user_presets as UP
from . import advisor as ADV
from . import projects as PJ
from . import convert as CV
from . import folders as FO
from . import models as MO

WEB = Path(__file__).resolve().parent.parent / "web"


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_homes()
    clear_stages()  # turn folders left by a crash or restart
    print(f"Open {login_url()} once in this browser to sign in "
          f"(the token is also in chats/{SECRET_FILE}).", flush=True)
    paid = [v for v in PAID_API_VARS if os.environ.get(v)]
    if paid:
        print(f"note: {', '.join(paid)} set but not passed to the CLIs (they use your subscriptions)", flush=True)
    T.migrate_legacy()
    runner.recover_interrupted()
    await asyncio.to_thread(list_agy_families)  # warm the model cache
    checks = asyncio.create_task(_check_models())
    yield
    checks.cancel()


async def _check_models() -> None:
    """Ask the CLIs for their models at the start and every few hours, so new ones show up by themselves."""
    while True:
        try:
            found = await asyncio.to_thread(MO.refresh)
            for line in [f"new model: {m}" for m in found["new"]] + [f"model check: {e}" for e in found["errors"]]:
                print(line, flush=True)
        except Exception as e:  # e.g. a full disk: the next check may work
            print(f"model check failed: {e}", flush=True)
        await asyncio.sleep(MO.CHECK_EVERY_S)


app = FastAPI(title="LLM Discussion", lifespan=lifespan)


@app.exception_handler(ValueError)
async def bad_path(request: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(runner.Busy)
async def busy_chat(request: Request, exc: runner.Busy):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(T.NotFound)
async def no_theme(request: Request, exc: T.NotFound):
    return JSONResponse({"detail": f"not found: {exc}"}, status_code=404)


def locked(route):
    """Run a sync route that changes chat.json under the chat's lock, from load to save,
    so a running job's update can't be overwritten with a stale copy (and vice versa)."""
    import functools

    @functools.wraps(route)
    def wrapper(*args, **kwargs):
        with T.theme_lock(kwargs["slug"]):
            return route(*args, **kwargs)
    return wrapper


def _theme_or_404(slug: str) -> dict:
    try:
        return T.load_theme(slug)
    except KeyError:
        raise HTTPException(404, "chat not found")


def _not_busy(slug: str) -> None:
    runner._check_free(runner.hub(slug))  # Busy becomes a 409, see busy_chat


# ---------- catalog ----------

@app.get("/api/catalog")
async def catalog(refresh: bool = False):
    fams = await asyncio.to_thread(list_agy_families, refresh)
    claude = MO.claude_models()
    return {
        "backends": {
            "claude": {"label": "Claude (claude CLI)",
                       "models": [{**m, "info": info_for(m["id"])} for m in claude],
                       "efforts": {m["id"]: m["efforts"] for m in claude},
                       "all_efforts": CLAUDE_EFFORTS},
            "agy": {"label": "Antigravity (agy CLI)",
                    "models": [{"id": f["id"], "label": f["label"], "info": info_for(f["id"])} for f in fams],
                    "efforts": {f["id"]: (f["efforts"] or ["default"]) for f in fams}},
        },
        "models_checked": MO.checked(),
        "effort_info": EFFORT_INFO,
        "token_saver_defaults": DEFAULT_SAVERS,
        "helper_defaults": DEFAULT_HELPERS,
        "roles": ROLES,
        "presets": PRESETS,
        "user_presets": UP.list_presets(),
        "templates": {k: {"label": v["label"], "file": v["file"]} for k, v in SYNTH_TEMPLATES.items()},
        "themes_dir": T.display_path(T.THEMES_DIR),
        "sandbox": SANDBOX,
        "folder_rules": FO.RULES,
        "advisor_default": ADV.DEFAULT_ADVISOR,
    }


@app.post("/api/models/refresh")
def refresh_models():
    """Ask both CLIs for their models now. Costs no tokens."""
    return MO.refresh()


class NewModel(BaseModel):
    model: str = Field(min_length=1, max_length=100)


@app.post("/api/models")
def add_model(body: NewModel):
    """Offer a Claude model the CLI doesn't list yet, after one short test call."""
    return MO.add(body.model)


@app.delete("/api/models/{model}")
def remove_model(model: str):
    MO.remove(model)
    return {"ok": True}


class PresetSeat(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    backend: Literal["claude", "agy"]
    model: str
    effort: str
    role: str
    role_prompt: str = ""


class NewPreset(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    participants: list[PresetSeat] = Field(min_length=2, max_length=6)


@app.get("/api/presets")
def get_presets():
    return UP.list_presets()


@app.post("/api/presets")
def add_preset(body: NewPreset):
    """Save the given lineup as a preset; a preset with the same name is overwritten."""
    return UP.save_preset(body.label, [p.model_dump() for p in body.participants])


@app.delete("/api/presets/{pid}")
def remove_preset(pid: str):
    UP.delete_preset(pid)
    return {"ok": True}


@app.get("/api/quota")
async def quota(refresh: bool = False):
    """agy quota per model group, cached for 60 s (refresh=true forces a new read)."""
    return await asyncio.to_thread(agy_usage_cached, 60, refresh)


# ---------- themes ----------

class NewTheme(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    brief: str = ""
    project: str | None = None  # create the chat inside this project


class Participant(BaseModel):
    id: str
    name: str
    backend: Literal["claude", "agy"]
    model: str
    effort: str
    role: str
    role_prompt: str = ""


class DigestModel(BaseModel):
    backend: Literal["claude", "agy"]
    model: str
    effort: str = "low"


class TokenSavers(BaseModel):
    lean_system: bool | None = None
    auto_paste_kb: int | None = Field(default=None, ge=0, le=2000)
    auto_digest: bool | None = None
    digest_threshold: int | None = Field(default=None, ge=500, le=500_000)
    keep_rounds: int | None = Field(default=None, ge=0, le=20)
    digest_model: DigestModel | None = None


class ScoutSettings(BaseModel):
    enabled: bool | None = None
    backend: Literal["claude", "agy"] | None = None
    model: str | None = None
    effort: str | None = None
    max_words: int | None = Field(default=None, ge=200, le=10_000)
    brief_only: bool | None = None


class ReviewSettings(BaseModel):
    facilitator: bool | None = None
    judge: bool | None = None
    stop_on_converge: bool | None = None
    backend: Literal["claude", "agy"] | None = None
    model: str | None = None
    effort: str | None = None


class HelperSettings(BaseModel):
    scout: ScoutSettings | None = None
    review: ReviewSettings | None = None


class ThemeUpdate(BaseModel):
    title: str | None = None
    brief: str | None = None
    access: Literal["readonly", "paste", "full"] | None = None
    pinned: list[str] | None = None
    participants: list[Participant] | None = Field(default=None, min_length=2, max_length=6)
    turn_timeout_s: int | None = Field(default=None, ge=60, le=7200)
    instructions: str | None = Field(default=None, max_length=50_000)
    advisor_note: str | None = Field(default=None, max_length=10_000)  # for the setup advisor only
    next_goal: str | None = Field(default=None, max_length=10_000)  # what a continuation after the rounds so far is for
    round_plan: list[list[str]] | None = None  # default plan for the bottom bar (a preset can set it)
    web_search: bool | None = None
    claude_fallback: bool | None = None
    fallback_max_used: int | None = Field(default=None, ge=0, le=100)
    token_savers: TokenSavers | None = None
    helpers: HelperSettings | None = None


@app.get("/api/themes")
def get_themes():
    out = T.list_themes()
    for t in out:  # what a running chat is doing, for the sidebar and project pages
        h = runner.HUBS.get(t["slug"])
        if h and h.busy and h.activity:
            t["activity"] = h.activity
    return out


@app.post("/api/themes")
def post_theme(body: NewTheme):
    if body.project:
        _project_or_404(body.project)
        with runner.hold([_project_key(body.project)]):  # not while its shared files change or it is deleted
            return PJ.set_chat_project(T.create_theme(body.title.strip(), body.brief)["slug"], body.project)
    return T.create_theme(body.title.strip(), body.brief)


@app.get("/api/themes/{slug}")
def get_theme(slug: str):
    theme = _theme_or_404(slug)
    h = runner.hub(slug)
    return {
        "theme": theme,
        "rounds": (rounds := T.load_rounds(slug)),
        "resume": None if h.busy else runner.resumable(theme, rounds),  # the last round stopped part-way
        "files": T.list_files(slug),
        "path": T.display_path(T.theme_dir(slug)),
        "busy": h.busy,
        "activity": h.activity,
        "live": list(h.live.values()),
        "outputs": T.list_outputs(theme),  # what is in the folder, not only what the app wrote
        "deleted_outputs": T.deleted_outputs(slug),
        "has_digest": (T.theme_dir(slug) / "rounds" / "digest.md").exists(),
        "brief_stale": scout_needed(theme, T.theme_dir(slug)),
        "project": T.project_info(theme),
    }


@app.delete("/api/themes/{slug}")
def delete_theme(slug: str):
    """Move the chat to chats/.trash (not a permanent delete)."""
    _theme_or_404(slug)
    with runner.hold([slug]):
        dest = T.trash_theme(slug)
        runner.HUBS.pop(slug, None)
    return {"ok": True, "trashed_to": T.display_path(dest)}


@app.put("/api/themes/{slug}")
@locked
def put_theme(slug: str, body: ThemeUpdate):
    theme = _theme_or_404(slug)
    upd = body.model_dump(exclude_none=True)
    if "token_savers" in upd:  # merge, so the UI can send one field at a time
        upd["token_savers"] = {**(theme.get("token_savers") or {}), **upd["token_savers"]}
    if "helpers" in upd:
        cur = theme.get("helpers") or {}
        upd["helpers"] = {k: {**(cur.get(k) or {}), **(upd["helpers"].get(k) or {})}
                          for k in {*cur, *upd["helpers"]}}
    if ("participants" in upd or "access" in upd) and runner.hub(slug).busy:
        raise HTTPException(409, "a round is running; stop it or wait")
    if "pinned" in upd:  # only files the app lists: a pinned file's text goes into prompts
        have = {f["path"] for f in T.list_files(slug)}
        upd["pinned"] = [x for x in dict.fromkeys(upd["pinned"]) if x in have]
    theme.update(upd)
    T.save_theme(theme)
    return theme


# ---------- files ----------

def _save_uploads(base: Path, files: list[UploadFile], path_for, before=lambda dest: None) -> tuple[list[str], list[str]]:
    """Write uploaded files into base/context; path_for(name) is the checked target. Office files become
    Markdown (see convert.py). Returns the context/... paths, and warnings about files left as they are."""
    saved, warnings = [], []
    for f in files:
        name = Path(f.filename or "file").name  # flatten client paths
        dest = path_for(name)
        if dest.is_dir():
            raise HTTPException(400, f"there is already a folder named {name!r}")
        # written elsewhere first, then moved in: a round that starts meanwhile never sees half a file
        tmp = T.THEMES_DIR / T.TRASH / "uploads" / uuid.uuid4().hex
        tmp.parent.mkdir(parents=True, exist_ok=True)
        try:
            with tmp.open("wb") as out:
                shutil.copyfileobj(f.file, out)
            before(dest)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        rel, ext = f"context/{name}", Path(name).suffix.lower()
        if ext in CV.OFFICE:
            try:
                rel = CV.convert_in_place(base, rel, before)
            except CV.CantConvert as e:
                warnings.append(f"{e}. It was added as it is, but models can't read it.")
        elif ext in CV.OLD_OFFICE:
            warnings.append(f"{name}: models can't read this old format. Save it as {CV.OLD_OFFICE[ext]} and add that.")
        saved.append(rel)
    return saved, warnings


# the upload routes are plain functions, so FastAPI runs their copying in a worker thread
@app.post("/api/themes/{slug}/files")
def upload(slug: str, files: list[UploadFile], pin: bool = Form(False)):
    """Add files to context/. Files added after round 1 are flagged as new for the next round."""
    _theme_or_404(slug)
    with runner.hold([slug]):
        return _upload(slug, files, pin)


def _upload(slug: str, files: list[UploadFile], pin: bool) -> dict:
    runner.snapshot(slug, "Moderator changes")  # a file edited by hand may be about to be replaced
    saved, warnings = _save_uploads(T.theme_dir(slug), files, lambda name: T.safe_context_path(slug, name))
    rounds = T.load_rounds(slug)

    def note_files(theme):
        if rounds:
            theme.setdefault("file_added", {}).update({p: rounds[-1]["n"] + 1 for p in saved})
        if pin:
            theme["pinned"] = list(dict.fromkeys([*theme.get("pinned", []), *saved]))
    T.update_theme(slug, note_files)
    runner.snapshot(slug, f"Add {', '.join(saved)}")
    return {"saved": saved, "warnings": warnings}


async def _folder_form(request: Request, add):
    """Read a folder upload (files, and their paths as a JSON list) and run add(items) in a thread."""
    # more files than a form may normally have; the paths of all of them are one big field
    async with request.form(max_files=FO.RULES["max_files"], max_fields=10, max_part_size=4_000_000) as form:
        files = [f for f in form.getlist("files") if not isinstance(f, str)]
        try:
            paths = json.loads(form.get("paths") or "")
        except (TypeError, ValueError):
            paths = None
        if not isinstance(paths, list) or len(paths) != len(files) or not all(isinstance(p, str) for p in paths):
            raise HTTPException(400, "the folder upload is incomplete")
        try:
            r = await asyncio.to_thread(add, [(p, f.file) for p, f in zip(paths, files)])
        except FO.BadFolder as e:
            raise HTTPException(400, str(e))
    return {"folders": [{**f, "changed": len(f["changed"])} for f in r["folders"]], "warnings": r["warnings"],
            "skipped": {k: {"why": FO.WHY[k], "count": len(v), "examples": v[:5]} for k, v in r["skipped"].items()}}


def _in_folder(path: str, folder: str) -> bool:
    return path.startswith(folder.rstrip("/") + "/")


@app.post("/api/themes/{slug}/folder")
async def upload_folder(slug: str, request: Request):
    """Add a folder with its subfolders as context/<folder>/, or replace it with its current version."""
    _theme_or_404(slug)
    _not_busy(slug)

    def add(items):
        with runner.hold([slug]):
            return swap_in(items)

    def swap_in(items):
        d = T.theme_dir(slug)
        runner.snapshot(slug, "Moderator changes")  # the version being replaced stays in the git history
        r = FO.add_folders(d, items)
        nums = T.list_round_numbers(d)

        def note(theme):
            have = {f["path"] for f in T.list_files(slug)}
            theme["pinned"] = [p for p in theme.get("pinned", []) if p in have]
            added = theme.setdefault("file_added", {})
            for fo in r["folders"]:
                for k in [k for k in added if _in_folder(k, fo["path"])]:
                    del added[k]
                if nums:
                    added.update({p: nums[-1] + 1 for p in FO.new_paths(fo)})
        T.update_theme(slug, note)
        runner.snapshot(slug, "Add " + ", ".join(fo["path"] for fo in r["folders"]))
        return r
    return await _folder_form(request, add)


class ConvertBody(BaseModel):
    path: str


def _convertible(p: Path, path: str) -> None:
    if not p.is_file():
        raise HTTPException(404, "no such file")
    if not CV.can_convert(path):
        raise HTTPException(400, "only Word, PowerPoint, Excel, HTML and PDF files can be converted")


@app.post("/api/themes/{slug}/convert")
def convert_file(slug: str, body: ConvertBody):
    """Turn a file in context/ into Markdown; the original moves to originals/."""
    _theme_or_404(slug)
    with runner.hold([slug]):
        return _convert(slug, body)


def _convert(slug: str, body: ConvertBody) -> dict:
    if not body.path.startswith("context/"):
        raise HTTPException(400, "only files in context/ can be converted here")
    p = T.safe_context_path(slug, body.path.removeprefix("context/"))
    _convertible(p, body.path)
    d = T.theme_dir(slug)
    old = str(p.relative_to(d.resolve()))
    runner.snapshot(slug, "Moderator changes")
    try:
        new = CV.convert_in_place(d, old)
    except CV.CantConvert as e:
        raise HTTPException(400, str(e))
    nums = T.list_round_numbers(d)

    def swap(theme):
        theme["pinned"] = list(dict.fromkeys(new if x == old else x for x in theme.get("pinned", [])))
        theme.setdefault("file_added", {}).pop(old, None)
        if nums:
            theme["file_added"][new] = nums[-1] + 1
    T.update_theme(slug, swap)
    runner.snapshot(slug, f"Convert {old} to Markdown")
    return {"path": new}


@app.delete("/api/themes/{slug}/files")
@locked
def delete_file(slug: str, path: str):
    theme = _theme_or_404(slug)
    with runner.hold([slug]):
        return _delete_file(slug, theme, path)


def _delete_file(slug: str, theme: dict, path: str) -> dict:
    if not path.startswith("context/"):
        raise HTTPException(400, "only files in context/ can be deleted here")
    p = T.safe_context_path(slug, path.removeprefix("context/"))
    runner.snapshot(slug, "Moderator changes")  # so the history has the file as it was
    if p.is_file():
        orig = CV.original_of(T.theme_dir(slug), path)
        p.unlink()
        if orig:
            (T.theme_dir(slug) / orig).unlink()
    elif p.is_dir():
        shutil.rmtree(p)
        shutil.rmtree(T.theme_dir(slug) / CV.ORIGINALS / p.relative_to(T.theme_dir(slug) / "context"), ignore_errors=True)
    gone = lambda x: x == path or _in_folder(x, path)  # noqa: E731
    theme["pinned"] = [x for x in theme.get("pinned", []) if not gone(x)]
    theme["file_added"] = {k: v for k, v in (theme.get("file_added") or {}).items() if not gone(k)}
    T.save_theme(theme)
    runner.snapshot(slug, f"Remove {path}")
    return {"ok": True}


TEXT_VIEW = {".md", ".txt", ".json", ".csv", ".log", ".py", ".js", ".ts", ".yaml", ".yml", ".toml", ".sh", ".html",
             ".htm", ".svg", ".xml", ".css"}  # markup too: shown as source text, so it can't run
IMAGE_VIEW = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


@app.get("/api/themes/{slug}/raw")
def raw_file(slug: str, path: str):
    d = T.theme_dir(slug).resolve()
    p = (d / path).resolve()
    roots = [d]
    if (d / PJ.LINK).is_symlink():  # the project's shared files, reached through the chat's link
        roots += [(d / PJ.LINK / sub).resolve() for sub in ("context", CV.ORIGINALS)]
    if not any(r in p.parents for r in roots) or not p.is_file() or ".git" in p.parts:
        raise HTTPException(404)
    return _serve_file(p)


@app.get("/api/projects/{pslug}/raw")
def project_raw(pslug: str, path: str):
    _project_or_404(pslug)
    try:
        if path.startswith(f"{CV.ORIGINALS}/"):
            root = (PJ.project_dir(pslug) / CV.ORIGINALS).resolve()
            p = (root.parent / path).resolve()
            if root not in p.parents:
                raise ValueError(path)
        else:
            p = PJ.safe_file(pslug, path)
    except ValueError:
        raise HTTPException(404)
    if not p.is_file():
        raise HTTPException(404)
    return _serve_file(p)


def _serve_file(p: Path):
    # Files can come from models or the web. Anything the browser could run (HTML, SVG, ...)
    # is downloaded, never shown on the app's origin, where it could call the API.
    safe = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'"}
    ext = p.suffix.lower()
    if ext in TEXT_VIEW:  # show in the browser as plain text
        return FileResponse(p, media_type="text/plain; charset=utf-8", headers=safe)
    if ext in IMAGE_VIEW:
        return FileResponse(p, media_type=IMAGE_VIEW[ext], headers=safe | {"Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'"})
    if ext == ".pdf":  # the browser's PDF viewer runs apart from the page; CSP sandbox would block it
        return FileResponse(p, media_type="application/pdf", headers={"X-Content-Type-Options": "nosniff"})
    if ext not in CV.OFFICE:  # other code and text (.c, .rs, Makefile, ...) is shown as text too
        with p.open("rb") as f:
            if b"\0" not in f.read(4096):
                return FileResponse(p, media_type="text/plain; charset=utf-8", headers=safe)
    return FileResponse(p, media_type="application/octet-stream", filename=p.name, headers=safe)


@app.get("/api/themes/{slug}/outputs/{name:path}")
def output(slug: str, name: str):
    try:
        text = T.read_output(slug, name)
    except ValueError:
        raise HTTPException(400)
    if text is None:
        raise HTTPException(404)
    return {"name": name, "text": text}


# ---------- running ----------

class RunBody(BaseModel):
    rounds: int = Field(1, ge=1, le=20)
    order: Literal["sequential", "parallel"] = "sequential"  # used only when plan is empty
    plan: list[list[str]] = Field(default_factory=list)  # steps in order; ids in a step run in parallel
    note: str = ""
    files: Literal["all", "none"] = "all"  # "none": leave the context files out (transcript only)


@app.post("/api/themes/{slug}/run")
async def run(slug: str, body: RunBody):
    theme = _theme_or_404(slug)
    if len(theme["participants"]) < 2:
        raise HTTPException(400, "need at least two participants")
    plan = runner.normalize_plan(theme, body.plan, body.order)
    if not plan:
        raise HTTPException(400, "the round plan has no participants")
    await asyncio.to_thread(T.update_theme, slug, lambda th: th.update(round_plan=plan))  # remembered as the default for the next run
    try:
        runner.start_rounds(slug, body.rounds, plan, body.note.strip(), body.files)
    except runner.Busy as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


class ResumeBody(BaseModel):
    more: bool = True  # after this round, also run the rounds that were left from the stopped run


@app.post("/api/themes/{slug}/resume")
async def resume(slug: str, body: ResumeBody):
    """Continue the last round where it stopped (a limit, Stop, or the app was closed)."""
    _theme_or_404(slug)
    try:
        runner.start_resume(slug, body.more)
    except runner.Busy as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/themes/{slug}/estimate")
async def estimate(slug: str, body: RunBody):
    """Rough tokens and calls for running this plan, plus Antigravity quota warnings."""
    theme = _theme_or_404(slug)
    return await asyncio.to_thread(runner.estimate, theme, body.rounds, body.plan, body.note.strip(), body.files)


class SynthBody(BaseModel):
    template: Literal["summary", "decision", "actions"] = "summary"
    participant_id: str | None = None
    backend: Literal["claude", "agy"] | None = None
    model: str | None = None
    effort: str | None = None
    extra: str = ""
    name: str = Field("", max_length=200)  # file name of the document; empty: the template's own


@app.post("/api/themes/{slug}/synthesize")
async def synthesize(slug: str, body: SynthBody):
    theme = _theme_or_404(slug)
    if body.participant_id:
        if not any(p["id"] == body.participant_id for p in theme["participants"]):
            raise HTTPException(400, "unknown participant")
    elif not body.backend or not body.model:
        raise HTTPException(400, "pick a participant, or a backend and a model")
    elif body.backend == "claude" and body.model not in {m["id"] for m in MO.claude_models()}:
        raise HTTPException(400, f"unknown claude model {body.model!r}")
    elif body.backend == "agy" and body.model not in {m["id"] for m in await asyncio.to_thread(list_agy_families)}:
        raise HTTPException(400, f"unknown agy model {body.model!r}")
    try:
        name = T.output_name(body.name, SYNTH_TEMPLATES[body.template]["file"])
        # names differing only in case are one file on macOS and Windows: replace the existing one under its own name
        name = next((o for o in T.list_outputs(theme) if o.lower() == name.lower()), name)
    except ValueError as e:
        raise HTTPException(400, f"File name: {e}")
    try:
        runner.start_synthesis(slug, body.model_dump(), body.template, body.extra.strip(), name)
    except runner.Busy as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


class DigestBody(BaseModel):
    upto: int = Field(ge=1)
    participant_id: str | None = None
    backend: Literal["claude", "agy"] | None = None
    model: str | None = None
    effort: str | None = None


@app.post("/api/themes/{slug}/digest")
async def digest(slug: str, body: DigestBody):
    _theme_or_404(slug)
    try:
        runner.start_digest(slug, body.model_dump(), body.upto)
    except runner.Busy as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/themes/{slug}/pdf")
def pdf(slug: str, name: str = "summary.md"):
    """Render an output document to <name>.pdf in the chat folder and download it."""
    theme = _theme_or_404(slug)
    if not T.is_output_name(name):
        raise HTTPException(400, "unknown document")
    text = T.read_output(slug, name)
    if text is None:
        raise HTTPException(404, "document not written yet")
    from .pdf import PdfUnavailable, render_pdf

    out = T.theme_dir(slug) / (Path(name).stem + ".pdf")  # rounds/discussion.md -> discussion.pdf
    try:
        render_pdf(text, theme, out)
    except PdfUnavailable as e:
        raise HTTPException(501, str(e))
    return FileResponse(out, media_type="application/pdf", filename=f"{slug}-{out.name}")


def _zip_response(filename: str, theme: dict, texts: list[tuple[str, str]], pdfs: list[tuple[str, str, Path | None]],
                  progress: bool) -> Response:
    """A zip of texts (path in the zip, text) and PDFs (path in the zip, markdown, file to keep or None).

    progress: stream one JSON line per finished PDF, {"done", "total"}, then {"size"} and the zip itself;
    {"error"} instead when it fails. Otherwise the zip is the whole answer."""
    import io
    import tempfile
    import zipfile

    from . import pdf as P

    def build():
        buf = io.BytesIO()
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for where, text in texts:
                z.writestr(where, text)
            outs = [(keep or Path(tmp) / f"{i}.pdf", where, text) for i, (where, text, keep) in enumerate(pdfs)]
            if outs:
                yield {"done": 0, "total": len(outs)}
            for i, _ in enumerate(P.render_many([(text, out) for out, _, text in outs], theme)):
                yield {"done": i + 1, "total": len(outs)}
            for out, where, _ in outs:
                z.write(out, where)
        yield buf.getvalue()

    if progress:
        def stream():
            try:
                for x in build():
                    if isinstance(x, bytes):
                        yield json.dumps({"size": len(x)}).encode() + b"\n"
                        yield x
                    else:
                        yield json.dumps(x).encode() + b"\n"
            except Exception as e:  # the answer has started, so the status can't say it any more
                yield json.dumps({"error": str(e) or type(e).__name__}).encode() + b"\n"
        return StreamingResponse(stream(), media_type="application/octet-stream")
    try:
        data = [x for x in build() if isinstance(x, bytes)][0]
    except P.PdfUnavailable as e:
        raise HTTPException(501, str(e))
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _texts_or_404(slug: str, names: list[str]) -> dict[str, str]:
    texts = {n: T.read_output(slug, n) for n in names}
    for n, text in texts.items():
        if text is None:
            raise HTTPException(404, f"{n} not found")
    return texts


class PdfsBody(BaseModel):
    names: list[str] = Field(min_length=1, max_length=50)
    progress: bool = False


@app.post("/api/themes/{slug}/pdfs")
def pdfs(slug: str, body: PdfsBody):
    """Render several documents to PDF (each also saved in the chat folder) and download them as one zip."""
    theme = _theme_or_404(slug)
    names = list(dict.fromkeys(body.names))
    if any(not T.is_output_name(n) or n.startswith("rounds/") for n in names):
        raise HTTPException(400, "unknown document")
    files = [(Path(n).stem + ".pdf", text) for n, text in _texts_or_404(slug, names).items()]
    return _zip_response(f"{slug}-pdfs.zip", theme, [], [(f, text, T.theme_dir(slug) / f) for f, text in files], body.progress)


class ArchiveBody(BaseModel):
    names: list[str] = Field(min_length=1, max_length=500)
    formats: list[Literal["md", "pdf"]] = Field(default=["md", "pdf"], min_length=1, max_length=2)
    progress: bool = False


def archive_path(name: str) -> str:
    """Where a document goes in the zip: reports/, history/ (whole discussion, rounds) or other/ (digest)."""
    if name == T.HISTORY or re.fullmatch(r"rounds/round-\d{2,3}\.md", name):
        return "history/" + Path(name).name
    if name.startswith("rounds/"):
        return "other/" + Path(name).name
    return "reports/" + name


@app.post("/api/themes/{slug}/archive")
def archive(slug: str, body: ArchiveBody):
    """Download documents (reports, the discussion and its rounds, the digest) as one zip, as Markdown, PDF
    or both. The PDFs are made in a temporary folder: nothing is added to the chat folder."""
    theme = _theme_or_404(slug)
    names = list(dict.fromkeys(body.names))
    if any(not T.is_output_name(n) for n in names):
        raise HTTPException(400, "unknown document")
    files = [(archive_path(n), text) for n, text in _texts_or_404(slug, names).items()]
    return _zip_response(f"{slug}-documents.zip", theme, files if "md" in body.formats else [],
                         [(w[:-3] + ".pdf", text, None) for w, text in files] if "pdf" in body.formats else [], body.progress)


@app.delete("/api/themes/{slug}/outputs/{name:path}")
@locked
def delete_output(slug: str, name: str):
    """Delete a document: it and its PDF move to rounds/.bak/outputs/. Moved back into the chat folder (under
    its own name), it is listed again."""
    theme = _theme_or_404(slug)
    _not_busy(slug)  # not while a synthesis may be writing it
    if not T.is_output_name(name) or name.startswith("rounds/") or name not in T.list_outputs(theme):
        raise HTTPException(404, "no such document")
    d = T.theme_dir(slug)
    bak = d / "rounds" / ".bak" / "outputs"
    bak.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    kept = []
    for f in (d / name, d / (Path(name).stem + ".pdf")):
        if f.is_file():
            f.replace(bak / f"{stamp}-{f.name}")
            kept.append(f"rounds/.bak/outputs/{stamp}-{f.name}")
    theme["outputs"] = [o for o in theme.get("outputs") or [] if o != name]  # who wrote it stays, for a restore
    T.save_theme(theme)
    return {"ok": True, "moved_to": kept}


class RestoreBody(BaseModel):
    file: str = Field(max_length=300)  # as listed in deleted_outputs


@app.post("/api/themes/{slug}/outputs-restore")
@locked
def restore_output(slug: str, body: RestoreBody):
    """Move a deleted document back into the chat folder; returns the name it got."""
    theme = _theme_or_404(slug)
    _not_busy(slug)
    try:
        name = T.restore_output(slug, body.file)
    except ValueError as e:
        raise HTTPException(404, str(e))
    if name not in (theme.get("outputs") or []):
        theme.setdefault("outputs", []).append(name)
    by = theme.get("outputs_by") or {}
    old = body.file[16:]  # who wrote it, kept from before the delete
    if name != old and old in by:
        by[name] = by[old]
    T.save_theme(theme)
    return {"ok": True, "name": name}


@app.post("/api/themes/{slug}/outputs-purge")
@locked
def purge_output(slug: str, body: RestoreBody):
    """Erase a deleted document for good (it can't be restored afterwards)."""
    _theme_or_404(slug)
    _not_busy(slug)
    try:
        return {"ok": True, "removed": T.purge_output(slug, body.file)}
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.delete("/api/themes/{slug}/digest")
@locked
def drop_digest(slug: str):
    theme = _theme_or_404(slug)
    theme["digest_upto"] = 0
    T.save_theme(theme)
    return {"ok": True}


@app.post("/api/themes/{slug}/scout")
async def scout(slug: str):
    """Run (or refresh) the Scout's brief now."""
    _theme_or_404(slug)
    try:
        runner.start_scout(slug)
    except runner.Busy as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


class SuggestBody(BaseModel):
    backend: Literal["claude", "agy"] = ADV.DEFAULT_ADVISOR["backend"]
    model: str = ADV.DEFAULT_ADVISOR["model"]
    effort: str = ADV.DEFAULT_ADVISOR["effort"]
    answers: list[dict] | None = None  # [{q, a}]: new answers; earlier ones are remembered
    fresh: bool = False  # start over instead of revising the last suggestion (the answers still count)


@app.post("/api/themes/{slug}/suggest")
async def suggest(slug: str, body: SuggestBody):
    """Ask a model to suggest the whole setup from the topic and files (runs in the background)."""
    _theme_or_404(slug)
    answers = [{"q": str(a.get("q", ""))[:2000], "a": str(a.get("a", ""))[:5000]} for a in body.answers or []]
    try:
        runner.start_advisor(slug, {"backend": body.backend, "model": body.model, "effort": body.effort}, answers,
                             fresh=body.fresh)
    except runner.Busy as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.get("/api/themes/{slug}/suggestion")
def get_suggestion(slug: str):
    _theme_or_404(slug)
    p = T.theme_dir(slug) / ADV.SUGGESTION
    return T.read_json(p, None, tries=3)


@app.delete("/api/themes/{slug}/suggestion")
def drop_suggestion(slug: str):
    _theme_or_404(slug)
    (T.theme_dir(slug) / ADV.SUGGESTION).unlink(missing_ok=True)
    return {"ok": True}


class SugParticipant(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    backend: Literal["claude", "agy"]
    model: str
    effort: str
    role: str
    role_prompt: str = Field(default="", max_length=20_000)
    why: str = ""


class SugRound(BaseModel):
    steps: list[list[str]]
    goal: str = Field(default="", max_length=5000)


class SuggestionEdit(BaseModel):
    at: str | None = None  # which suggestion was edited: a newer one must not get these edits
    discussion_questions: list[str] = Field(default=[], max_length=50)
    moderator_facts: list[str] = Field(default=[], max_length=50)
    instructions: str = Field(default="", max_length=50_000)
    participants: list[SugParticipant] = Field(default=[], min_length=2, max_length=6)
    rounds: list[SugRound] = Field(default=[], max_length=20)
    pause_after: int = Field(default=1, ge=1, le=10)
    synthesis_by: str = ""


@app.put("/api/themes/{slug}/suggestion")
@locked
def edit_suggestion(slug: str, body: SuggestionEdit):
    """Save the moderator's edits to the suggestion. The chat's settings change only when it is applied."""
    _theme_or_404(slug)
    p = T.theme_dir(slug) / ADV.SUGGESTION
    sug = T.read_json(p, None, tries=3)
    if not sug:
        raise HTTPException(404, "no suggestion")
    if sug.get("at") != body.at:
        raise HTTPException(409, "there is a newer suggestion; this edit was for the earlier one")
    try:
        ADV.edit(sug, body.model_dump(exclude_unset=True))
    except ValueError as e:
        raise HTTPException(400, str(e))
    T.write_json(p, sug)
    return sug


class ApplyBody(BaseModel):
    parts: list[str]
    answers: list[dict] | None = None


@app.post("/api/themes/{slug}/suggestion/apply")
@locked
def apply_suggestion(slug: str, body: ApplyBody):
    """Write the chosen parts of the saved suggestion into the chat settings."""
    theme = _theme_or_404(slug)
    p = T.theme_dir(slug) / ADV.SUGGESTION
    if not T.present(p):
        raise HTTPException(404, "no suggestion")
    if {"participants", "access"} & set(body.parts):
        _not_busy(slug)
    sug = T.read_json(p)
    # every answer so far, also to questions this suggestion no longer asks
    answers = ADV.merge_answers(sug, body.answers)
    notes: list[str] = []
    theme = ADV.apply(theme, sug, body.parts, answers, notes)
    done = theme.pop("_applied_parts")
    if "rounds" in done:
        theme["suggested_from"] = len(T.load_rounds(slug))  # its round 1 is the next one to run
    T.save_theme(theme)
    sug["applied"] = sorted(set(sug.get("applied", [])) | set(done))
    sug["apply_notes"] = notes
    T.write_json(p, sug)
    return theme


@app.post("/api/themes/{slug}/cancel")
async def cancel(slug: str):
    return {"cancelled": runner.cancel(slug)}


@app.post("/api/themes/{slug}/reopen")
@locked
def reopen(slug: str):
    theme = _theme_or_404(slug)
    _not_busy(slug)
    theme["status"] = "awaiting_decision"
    T.save_theme(theme)
    return theme


class TurnEdit(BaseModel):
    text: str | None = None
    dropped: bool | None = None


@app.put("/api/themes/{slug}/rounds/{n}/turns/{tid}")
@locked
def edit_turn(slug: str, n: int, tid: str, body: TurnEdit):
    _theme_or_404(slug)
    _not_busy(slug)
    rnd = next((r for r in T.load_rounds(slug) if r["n"] == n), None)
    turn = next((t for t in (rnd or {}).get("turns", []) if t["id"] == tid), None)
    if not turn:
        raise HTTPException(404, "turn not found")
    if body.text is not None and body.text != turn["text"]:
        turn.setdefault("original_text", turn["text"])
        turn["text"] = body.text
        turn["edited"] = body.text != turn["original_text"]
    if body.dropped is not None:
        turn["dropped"] = body.dropped
    T.backup_round(slug, n, "edit")
    T.save_round(slug, rnd)
    # a digested round reaches prompts only through the digest: drop it so the edit takes effect
    # (the next run sends the full transcript, or rebuilds the digest if auto digest is on)
    T.update_theme(slug, lambda th: th.update(digest_upto=0) if th.get("digest_upto", 0) >= n else None)
    return turn


@app.post("/api/themes/{slug}/rounds/{n}/change")
@locked
def apply_panel_change(slug: str, n: int):
    """Apply the Round reviewer's suggested change to the panel, for the round after the last one."""
    _theme_or_404(slug)
    _not_busy(slug)
    rounds = T.load_rounds(slug)
    change = ((rounds[-1].get("review") or {}).get("change") if rounds and rounds[-1]["n"] == n else None)
    if not change or change.get("applied"):
        raise HTTPException(400, "there is no open suggestion for the next round")

    def put(theme: dict) -> None:
        change["plan"] = apply_change(theme, change)
    try:
        theme = T.update_theme(slug, put)
    except ValueError as e:
        raise HTTPException(409, f"The suggestion no longer fits: {e}.")
    change["applied"] = True
    T.save_round(slug, rounds[-1])
    return theme


@app.delete("/api/themes/{slug}/rounds/{n}")
@locked
def delete_round(slug: str, n: int):
    """Only the last round can be deleted (to re-run it)."""
    _theme_or_404(slug)
    _not_busy(slug)
    rounds = T.load_rounds(slug)
    if not rounds or rounds[-1]["n"] != n:
        raise HTTPException(400, "only the last round can be deleted")
    d = T.theme_dir(slug) / "rounds"
    T.backup_round(slug, n, "deleted")  # rounds/ isn't in git: keep a copy in rounds/.bak/
    (d / f"round-{n:02d}.json").unlink(missing_ok=True)
    (d / f"round-{n:02d}.md").unlink(missing_ok=True)
    for f in (d / "prompts").glob(f"round-{n:02d}-*.md"):
        f.unlink()
    theme = T.load_theme(slug)
    if theme.get("digest_upto", 0) >= n:
        theme["digest_upto"] = 0
        T.save_theme(theme)
    return {"ok": True}


@app.get("/api/themes/{slug}/events")
async def events(slug: str, request: Request):
    _theme_or_404(slug)
    h = runner.hub(slug)
    q: asyncio.Queue = asyncio.Queue()
    h.subscribers.add(q)

    async def gen():
        try:
            yield f"data: {json.dumps({'type': 'hello', 'busy': h.busy, 'live': list(h.live.values())})}\n\n"
            while not await request.is_disconnected():
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            h.subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- projects ----------

def _project_or_404(pslug: str) -> dict:
    try:
        return PJ.load_project(pslug)
    except KeyError:
        raise HTTPException(404, "project not found")


class NewProject(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    instructions: str = Field(default="", max_length=50_000)


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    instructions: str | None = Field(default=None, max_length=50_000)
    pinned: list[str] | None = None


class ChatProject(BaseModel):
    project: str | None = None  # None: take the chat out of its project


@app.get("/api/projects")
def get_projects():
    return PJ.list_projects()


@app.post("/api/projects")
def post_project(body: NewProject):
    return PJ.create_project(body.title.strip(), body.instructions)


@app.get("/api/projects/{pslug}")
def get_project(pslug: str):
    p = _project_or_404(pslug)
    return {"project": p, "files": PJ.project_files(pslug),
            "chats": [t for t in T.list_themes() if t.get("project") == pslug],
            "path": T.display_path(PJ.project_dir(pslug))}


@app.put("/api/projects/{pslug}")
def put_project(pslug: str, body: ProjectUpdate):
    _project_or_404(pslug)
    upd = body.model_dump(exclude_none=True)
    if "title" in upd:
        upd["title"] = upd["title"].strip()
    if "pinned" in upd:
        have = {f["path"] for f in PJ.project_files(pslug)}
        upd["pinned"] = [x for x in dict.fromkeys(upd["pinned"]) if x in have]
    return PJ.update_project(pslug, lambda p: p.update(upd))


@app.delete("/api/projects/{pslug}")
def delete_project(pslug: str):
    """Chats leave the project (they keep their own files and discussions); the project goes to chats/.trash."""
    _project_or_404(pslug)
    with _hold_project(pslug):
        return {"ungrouped": PJ.delete_project(pslug)}


def _project_not_busy(pslug: str) -> None:
    busy = [c for c in PJ.chats_of(pslug) if runner.hub(c).busy]
    if busy:
        raise HTTPException(409, f"a round is running in {', '.join(busy)}; stop it or wait")


def _project_key(pslug: str) -> str:
    return f"{PJ.PROJECTS}/{pslug}"  # the project's own entry among the chats' hubs; no chat can have this name


def _hold_project(pslug: str):
    """No round starts in any chat of the project while its shared files change (see runner.hold)."""
    _project_not_busy(pslug)  # names the chat
    return runner.hold([_project_key(pslug), *PJ.chats_of(pslug)])


@app.post("/api/projects/{pslug}/files")
def project_upload(pslug: str, files: list[UploadFile], pin: bool = Form(False)):
    """Add shared files. A replaced file goes to chats/.trash, and chats that have started see the new ones as new."""
    _project_or_404(pslug)
    with _hold_project(pslug):
        return _project_upload(pslug, files, pin)


def _project_upload(pslug: str, files: list[UploadFile], pin: bool) -> dict:
    saved, warnings = _save_uploads(PJ.project_dir(pslug), files, lambda name: PJ.safe_file(pslug, name),
                                    lambda dest: PJ.trash_file(pslug, dest))
    PJ.note_new_files(pslug, saved)
    if pin:
        PJ.update_project(pslug, lambda p: p.update(pinned=list(dict.fromkeys([*p.get("pinned", []), *saved]))))
    return {"saved": saved, "warnings": warnings}


@app.post("/api/projects/{pslug}/folder")
async def project_upload_folder(pslug: str, request: Request):
    """The same for shared files; a replaced folder goes to chats/.trash/project-files/."""
    _project_or_404(pslug)
    _project_not_busy(pslug)

    def add(items):
        with _hold_project(pslug):
            return swap_in(items)

    def swap_in(items):
        r = FO.add_folders(PJ.project_dir(pslug), items, lambda old: PJ.trash_file(pslug, old))
        have = {f["path"] for f in PJ.project_files(pslug)}
        PJ.update_project(pslug, lambda p: p.update(pinned=[x for x in p.get("pinned", []) if x in have]))
        PJ.prune_chats(pslug)
        PJ.note_new_files(pslug, [p for fo in r["folders"] for p in FO.new_paths(fo)],
                          [fo["path"] for fo in r["folders"]])
        return r
    return await _folder_form(request, add)


@app.post("/api/projects/{pslug}/convert")
def project_convert_file(pslug: str, body: ConvertBody):
    """The same for a shared file. Chats of the project that pinned it keep it pinned."""
    _project_or_404(pslug)
    with _hold_project(pslug):
        return _project_convert(pslug, body)


def _project_convert(pslug: str, body: ConvertBody) -> dict:
    try:
        p = PJ.safe_file(pslug, body.path)
    except ValueError:
        raise HTTPException(400, "path outside the project's context/")
    _convertible(p, body.path)
    d = PJ.project_dir(pslug)
    old = str(p.relative_to(d))
    try:
        new = CV.convert_in_place(d, old, lambda f: PJ.trash_file(pslug, f))
    except CV.CantConvert as e:
        raise HTTPException(400, str(e))

    def swap(holder, a, b):
        holder["pinned"] = list(dict.fromkeys(b if x == a else x for x in holder.get("pinned", [])))
    PJ.update_project(pslug, lambda pr: swap(pr, old, new))
    for c in PJ.chats_of(pslug):
        T.update_theme(c, lambda th: swap(th, f"{PJ.LINK}/{old}", f"{PJ.LINK}/{new}"))
    PJ.prune_chats(pslug)
    PJ.note_new_files(pslug, [new])
    return {"path": new}


@app.delete("/api/projects/{pslug}/files")
def project_delete_file(pslug: str, path: str):
    """Take a shared file out of the project; it is moved to chats/.trash/project-files/."""
    _project_or_404(pslug)
    with _hold_project(pslug):
        return _project_delete_file(pslug, path)


def _project_delete_file(pslug: str, path: str) -> dict:
    try:
        p = PJ.safe_file(pslug, path)
    except ValueError:
        raise HTTPException(400, "path outside the project's context/")
    rel = str(p.relative_to(PJ.project_dir(pslug)))
    orig, was_dir = CV.original_of(PJ.project_dir(pslug), rel), p.is_dir()
    PJ.trash_file(pslug, p)
    if orig:
        PJ.trash_file(pslug, PJ.project_dir(pslug) / orig)
    elif was_dir:
        PJ.trash_file(pslug, PJ.project_dir(pslug) / CV.ORIGINALS / rel.removeprefix("context/"))
    PJ.update_project(pslug, lambda pr: pr.update(pinned=[x for x in pr.get("pinned", [])
                                                           if x != rel and not _in_folder(x, rel)]))
    PJ.prune_chats(pslug)
    return {"ok": True}


@app.put("/api/themes/{slug}/project")
def put_chat_project(slug: str, body: ChatProject):
    """Move a chat into a project, to another one, or out of it."""
    old = _theme_or_404(slug).get("project")
    if body.project:
        _project_or_404(body.project)
    try:  # not while the shared files of either project are being changed
        with runner.hold([slug, *{_project_key(p) for p in (old, body.project) if p}]):
            return PJ.set_chat_project(slug, body.project or None)
    except ValueError as e:
        raise HTTPException(400, str(e))


# Only a browser on this machine may talk to the app. The Host check stops DNS rebinding
# (a web page whose domain is re-pointed at 127.0.0.1); the Origin check on writes stops
# other sites, and other local servers on another port, from posting to the API.
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "[::1]"} | {
    h.strip().lower() for h in os.environ.get("LLMD_ALLOWED_HOSTS", "").split(",") if h.strip()}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _hostname(netloc: str) -> str:
    """'localhost:8765' -> 'localhost', '[::1]:8765' -> '[::1]'."""
    netloc = netloc.strip().lower()
    if netloc.startswith("["):
        return netloc.split("]")[0] + "]"
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


def request_refusal(method: str, headers, path: str = "/api/") -> str | None:
    """Why this request must be refused, or None. headers: a case-insensitive mapping."""
    host = headers.get("host", "")
    if _hostname(host) not in ALLOWED_HOSTS:
        return f"Host {host!r} not allowed (set LLMD_ALLOWED_HOSTS to add one)"
    if method.upper() in SAFE_METHODS:
        # reads too: a page on another local port counts as "same-site" and would get the
        # SameSite=Strict cookie, so API reads from anywhere but this app are refused
        if path.startswith("/api/") and headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            return "Cross-site request refused"
        return None
    origin = headers.get("origin")
    if origin is not None:
        if urlsplit(origin).netloc.lower() != host.strip().lower():
            return f"Origin {origin!r} does not match this app"
    elif headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        return "Cross-site request refused"
    return None


# The Host/Origin checks can't tell your browser from a process inside the container: an agy
# turn can run shell commands and reach the server on 127.0.0.1. So every API call also needs
# a secret cookie. The secret lives in chats/.app-secret (root-only in the container, mode 600);
# you get the cookie once by opening the link the server prints at startup.
SESSION_COOKIE = "ld_session"
SECRET_FILE = ".app-secret"
NO_AUTH = os.environ.get("LLMD_NO_AUTH") == "1"  # local development only


MIN_SECRET = 32


def app_secret() -> str:
    """The sign-in secret; made (or remade, if empty or short) as a random 43-character token."""
    import secrets

    f = T.THEMES_DIR / SECRET_FILE
    try:
        s = f.read_text().strip()
        if len(s) >= MIN_SECRET:
            return s
        f.unlink()  # empty or too short to be safe: make a new one (old links stop working)
    except FileNotFoundError:
        pass
    f.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass  # another request made it first
    s = f.read_text().strip()
    if len(s) < MIN_SECRET:
        raise RuntimeError(f"{f} is too short; delete it and restart")
    return s


def login_url() -> str:
    return f"http://localhost:{os.environ.get('LLMD_PORT', '8765')}/?token={app_secret()}"


def _authorized(request: Request) -> bool:
    import hmac

    if NO_AUTH:
        return True
    got = request.cookies.get(SESSION_COOKIE, "")
    return bool(got) and hmac.compare_digest(got.encode(), app_secret().encode())


@app.middleware("http")
async def local_only(request: Request, call_next):
    import hmac

    why = request_refusal(request.method, request.headers, request.url.path)
    if why:
        return JSONResponse({"detail": why}, status_code=403)
    token = request.query_params.get("token")
    if token is not None and request.url.path == "/" and request.method == "GET":
        if not token or not hmac.compare_digest(token.encode(), app_secret().encode()):
            return JSONResponse({"detail": "Wrong token"}, status_code=403)
        from fastapi.responses import RedirectResponse

        resp = RedirectResponse("/", status_code=303)  # drop the token from the address bar
        resp.set_cookie(SESSION_COOKIE, token, max_age=400 * 86400, httponly=True, samesite="strict", path="/")
        return resp
    if request.url.path.startswith("/api/") and not _authorized(request):
        return JSONResponse({"detail": "not signed in", "login": True}, status_code=401)
    return await call_next(request)


APP_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
           "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


@app.middleware("http")
async def no_stale_ui(request: Request, call_next):
    """Browsers may reuse app.js/style.css or API answers from their cache after an
    update; make them always revalidate (ETags keep unchanged files cheap)."""
    resp = await call_next(request)
    resp.headers.setdefault("Cache-Control", "no-cache")
    # the app's own pages: scripts only from this server, no remote images or connections, so text
    # in a model's answer can't call out (file views set their own stricter policy)
    resp.headers.setdefault("Content-Security-Policy", APP_CSP)
    return resp


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
