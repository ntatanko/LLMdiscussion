"""Antigravity CLI backend (Gemini, and anything else `agy models` lists)."""
from __future__ import annotations

import re
import subprocess

from ..sandbox import agent_session, cli_kwargs, wrap_cmd
from .base import Backend, Event, TurnRequest

EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
ORDER = ["low", "medium", "high", "xhigh", "max"]
_cache: list[dict] | None = None
_failed_at = 0.0  # when `agy models` last gave nothing (e.g. before `agy login`): retried after a minute
RETRY_EMPTY_S = 60


def refresh_agy_families() -> tuple[list[dict], bool]:
    """(the families, whether agy answered this time: if not, they are the last ones it listed)."""
    global _failed_at

    _failed_at = 0.0
    fams = list_agy_families(refresh=True)
    return fams, not _failed_at


def list_agy_families(refresh: bool = False) -> list[dict]:
    """Group `agy models` ids like gemini-4-neon-high into families with efforts."""
    global _cache, _failed_at
    import time

    if _cache is not None and not refresh:
        return _cache
    if _cache is None and not refresh and time.time() - _failed_at < RETRY_EMPTY_S:
        return []
    try:
        with agent_session("agy", sweep=False):
            out = subprocess.run(wrap_cmd(["agy", "models"]), capture_output=True, text=True, timeout=60,
                                 **cli_kwargs("agy")).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    fams: dict[str, dict] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        mid, label = parts[0].strip(), parts[1].strip()
        m = EFFORT_SUFFIX.search(mid)
        if m:
            fam, eff = mid[: m.start()], m.group(1)
            flabel = re.sub(r"\s*\((Low|Medium|High|XHigh|Max)\)$", "", label)
        else:
            fam, eff, flabel = mid, "", label
        f = fams.setdefault(fam, {"id": fam, "label": flabel, "efforts": []})
        if eff:
            f["efforts"].append(eff)
    for f in fams.values():
        f["efforts"].sort(key=ORDER.index)
    if not fams:  # a failed call is not a real answer: don't cache it, and keep a good list we had
        _failed_at = time.time()
        return _cache or []
    _cache = list(fams.values())
    return _cache


def resolve_model(family: str, effort: str) -> str:
    fam = next((f for f in list_agy_families() if f["id"] == family), None)
    if fam and fam["efforts"]:
        if effort not in fam["efforts"]:
            want = ORDER.index(effort) if effort in ORDER else 0  # the nearest one offered; the lower of two
            effort = min(fam["efforts"], key=lambda e: (abs(ORDER.index(e) - want), ORDER.index(e)))
        return f"{family}-{effort}"
    return family


class AgyBackend(Backend):
    name = "agy"

    def build_cmd(self, req: TurnRequest, prompt_arg: str):
        cmd = [
            "agy", f"--print={prompt_arg}",
            "--output-format", "stream-json",
            "--model", resolve_model(req.model, req.effort),
            "--disable-slash-commands",
            "--add-dir", str(req.cwd),
        ]
        # Without a mode, headless agy runs shell commands (tested). Plan mode still reads files in the
        # folder and answers, but blocks shell commands, reads outside the folder and URL fetches
        # (tested; web search stays allowed): use it whenever the chat isn't Full agent.
        cmd += ["--mode", "accept-edits" if req.access == "full" else "plan"]
        return cmd, None

    def parse_line(self, obj: dict) -> list[Event]:
        ev = obj.get("event")
        if ev == "step_update":
            su = obj.get("step_update", {})
            if "text_delta" in su:
                return [Event("text", su["text_delta"])]
            if su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
                params = (su.get("tool_info") or {}).get("parameters") or {}
                detail = params.get("Path") or params.get("Query") or params.get("CommandLine") or params.get("query") or ""
                return [Event("tool", f"{su.get('tool_name')} {detail}".strip()), Event("text", "\n\n")]
            return []
        if ev == "result":
            r = obj.get("result", {})
            usage = r.get("usage", {}) or {}
            fresh = usage.get("input_tokens", 0) or 0  # agy reports uncached input here...
            cread = usage.get("cache_read_tokens", 0) or 0  # ...and cache reads separately (checked per step)
            data = {
                "input_tokens": fresh + cread,  # everything the model read
                "fresh_input_tokens": fresh,
                "cache_read_tokens": cread,
                "cache_write_tokens": 0,
                "output_tokens": (usage.get("output_tokens", 0) or 0) + (usage.get("thinking_tokens", 0) or 0),
                "thinking_tokens": usage.get("thinking_tokens", 0) or 0,
                "duration_s": r.get("duration_seconds", 0),
            }
            if r.get("status") != "SUCCESS":
                return [Event("error", r.get("error") or r.get("status", "error"), data)]
            return [Event("done", r.get("response", ""), data)]
        return []


def agy_usage() -> dict:
    """Quota per model group from `agy usage --json` (fractions remaining + reset times)."""
    import json

    try:
        with agent_session("agy", sweep=False):
            out = subprocess.run(wrap_cmd(["agy", "usage", "--json"]), capture_output=True, text=True,
                                 timeout=60, **cli_kwargs("agy")).stdout
        data = json.loads(out)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return {"ok": False, "error": f"agy usage failed: {e}", "groups": []}
    if data.get("status") != "SUCCESS":
        return {"ok": False, "error": data.get("error") or data.get("response") or "agy usage failed", "groups": []}
    cmd = (data.get("command") or {}).get("data") or {}
    groups = []
    for g in cmd.get("groups", []):
        models = (g.get("description") or "").split(":", 1)[-1].strip()
        groups.append({
            "name": g.get("name", ""),
            "models": [m.strip() for m in models.split(",") if m.strip()],
            "buckets": [{"window": b.get("window"), "remaining": b.get("remaining_fraction"),
                         "reset_time": b.get("reset_time"), "description": b.get("description", "")}
                        for b in g.get("buckets", [])],
        })
    return {"ok": True, "groups": groups, "note": cmd.get("description", "")}


_usage_cache: dict = {"at": 0.0, "data": None}


def agy_usage_cached(max_age: float = 60, refresh: bool = False) -> dict:
    """agy_usage(), re-read at most every max_age seconds."""
    import time

    if refresh or _usage_cache["data"] is None or time.time() - _usage_cache["at"] > max_age:
        _usage_cache["data"] = agy_usage()
        _usage_cache["at"] = time.time()
    return {**_usage_cache["data"], "fetched": _usage_cache["at"]}


def family_used_pct(usage: dict, family: str) -> int | None:
    """Highest used % over the quota windows of the group that holds this model family
    (e.g. "claude-opus-5-5" is "Claude Opus 5.5"), or None if agy didn't say."""
    def norm(name: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")

    for g in usage.get("groups", []):
        if any(norm(m) == family for m in g.get("models", [])):
            left = [b["remaining"] for b in g.get("buckets", []) if isinstance(b.get("remaining"), (int, float))]
            return round(100 * (1 - min(left))) if left else None
    return None
