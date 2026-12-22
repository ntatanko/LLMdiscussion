import asyncio
import json
import pytest
from fastapi.testclient import TestClient

from app import runner
from app import themes as T
from app.backends.agy_cli import AgyBackend
from app.backends.claude_cli import ClaudeBackend
from app.prompts import build_turn_prompt, transcript


@pytest.fixture(autouse=True)
def tmp_themes(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "THEMES_DIR", tmp_path / "chats")
    # per-chat state and caches live in module globals: start every test clean, and never call the real agy
    runner.HUBS.clear()
    import app.backends.agy_cli as AC
    import app.sandbox as SB
    SB._ACTIVE.clear(); SB._SWEEP_DUE.clear()
    monkeypatch.setattr(AC, "_cache", [{"id": f, "label": f, "efforts": ["low", "medium", "high"]} for f in (
        "gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "claude-opus-5-5", "claude-sonnet-5-5")])
    monkeypatch.setattr(AC, "_failed_at", 0.0)
    monkeypatch.setattr(AC, "_usage_cache", {"at": 0.0, "data": None})
    monkeypatch.setattr(AC, "agy_usage", lambda: {"ok": False, "groups": []})
    import app.main as MA
    import app.models as MO

    async def no_checks():
        pass

    def no_cli(*a):
        raise RuntimeError("no CLI in tests")
    monkeypatch.setattr(MA, "_check_models", no_checks)
    monkeypatch.setattr(MO, "_run", no_cli)
    yield tmp_path / "chats"


def signed_in(app):
    """A test client with the session cookie (the API refuses requests without it)."""
    from app.main import SESSION_COOKIE, app_secret
    return TestClient(app, base_url="http://localhost", cookies={SESSION_COOKIE: app_secret()})


def turn(name, text, **kw):
    return {"id": name.lower(), "participant": {"id": name.lower(), "name": name, "backend": "claude",
            "model": "m", "effort": "high", "role": "critic", "role_label": "Critic"}, "text": text, **kw}


def test_create_and_roundtrip():
    t = T.create_theme("My Topic: Ünïcode!", "brief")
    assert t["slug"] == "my-topic-ünïcode"
    d = T.theme_dir(t["slug"])
    assert (d / "context").is_dir() and (d / ".git").is_dir()
    t["access"] = "paste"
    T.save_theme(t)
    assert T.load_theme(t["slug"])["access"] == "paste"
    assert T.create_theme("My Topic: Ünïcode!")["slug"].endswith("-2")


def test_transcript_skips_dropped_and_marks_edited():
    rounds = [{"n": 1, "order": "sequential", "note": "focus", "turns": [
        turn("Claude", "A1"), turn("Gemini", "B1", dropped=True)]},
        {"n": 2, "order": "sequential", "note": "", "turns": [turn("Claude", "A2 edited", edited=True)]}]
    tx = transcript(rounds, None, 0, 3)
    assert "A1" in tx and "B1" not in tx and "[edited by moderator]" in tx and "**Moderator:** focus" in tx
    # digest replaces round 1
    tx2 = transcript(rounds, "DIGEST", 1, 3)
    assert "DIGEST" in tx2 and "A1" not in tx2 and "A2 edited" in tx2


def test_prompt_sequential_vs_parallel():
    t = T.create_theme("x", "Is X better than Y?")
    d = T.theme_dir(t["slug"])
    (d / "context" / "notes.txt").write_text("PINNED-CONTENT")
    (d / "context" / "other.txt").write_text("unpinned")
    t["pinned"] = ["context/notes.txt"]
    p0, p1 = t["participants"]
    prev = [{"n": 1, "order": "parallel", "note": "", "turns": [turn("Claude", "R1")]}]
    cur = [turn("Claude", "CURRENT-TURN")]
    seq = build_turn_prompt(t, d, p1, prev, 2, "be brief", cur, None)
    assert "PINNED-CONTENT" in seq and "`context/other.txt`" in seq and "CURRENT-TURN" in seq
    assert "cross-review" in seq and "be brief" in seq and "Is X better than Y?" in seq
    par = build_turn_prompt(t, d, p1, prev, 2, "", [], None, peers=["Claude"])
    assert "CURRENT-TURN" not in par and "at the same time as Claude" in par


def test_instructions_and_new_files_in_prompt():
    t = T.create_theme("instr", "q")
    d = T.theme_dir(t["slug"])
    (d / "context" / "late.md").write_text("LATE")
    t["instructions"] = "Answer in Russian."
    t["file_added"] = {"context/late.md": 3}
    p = t["participants"][0]
    pr3 = build_turn_prompt(t, d, p, [], 3, "", [], None)
    assert "Answer in Russian." in pr3 and "Standing instructions" in pr3
    assert "added or updated these files for this round: `context/late.md`" in pr3
    pr4 = build_turn_prompt(t, d, p, [], 4, "", [], None)
    assert "added new files" not in pr4


def test_normalize_plan():
    t = T.create_theme("plan")
    a, b = (p["id"] for p in t["participants"])
    assert runner.normalize_plan(t, [], "parallel") == [[a, b]]
    assert runner.normalize_plan(t, [], "sequential") == [[a], [b]]
    assert runner.normalize_plan(t, [[b], [a, "ghost", b], []], "") == [[b], [a]]
    assert runner.plan_order([[a, b], [a]]) == "mixed"


def test_enforce_access_reverts_and_commits():
    t = T.create_theme("guard")
    d = T.theme_dir(t["slug"])
    (d / "context" / "keep.txt").write_text("orig")
    runner.snapshot(t["slug"], "add")
    (d / "context" / "keep.txt").write_text("tampered")
    (d / "new.txt").write_text("junk")
    (d / "rounds" / "round-01.json").write_text("{}")  # app-owned: must survive
    changed = runner.enforce_access(t["slug"], "readonly", "x")
    assert changed and (d / "context" / "keep.txt").read_text() == "orig"
    assert not (d / "new.txt").exists() and (d / "rounds" / "round-01.json").exists()
    (d / "work" / "draft.md").write_text("draft")
    assert runner.enforce_access(t["slug"], "full", "x") == ["work/draft.md"]
    assert (d / "work" / "draft.md").exists()
    assert T.git(d, "status", "--porcelain").stdout.strip() == ""


def test_parsers():
    c = ClaudeBackend()
    assert c.parse_line({"type": "stream_event", "event": {"type": "content_block_delta",
                         "delta": {"type": "text_delta", "text": "hi"}}})[0].text == "hi"
    done = c.parse_line({"type": "result", "subtype": "success", "result": "final", "usage": {
        "input_tokens": 1, "cache_read_input_tokens": 9, "output_tokens": 5}, "duration_api_ms": 10})[0]
    assert done.kind == "done" and done.text == "final" and done.data["input_tokens"] == 10
    a = AgyBackend()
    assert a.parse_line({"event": "step_update", "step_update": {"text_delta": "yo"}})[0].text == "yo"
    r = a.parse_line({"event": "result", "result": {"status": "ERROR", "error": "bad"}})[0]
    assert r.kind == "error" and r.text == "bad"


def test_api_edit_drop_and_files(monkeypatch):
    monkeypatch.setattr("app.main.list_agy_families", lambda *a: [])
    from app.main import app

    with signed_in(app) as cl:
        slug = cl.post("/api/themes", json={"title": "api"}).json()["slug"]
        r = cl.post(f"/api/themes/{slug}/files", files=[("files", ("a.md", b"hello"))])
        assert r.json()["saved"] == ["context/a.md"]
        T.save_round(slug, {"n": 1, "order": "sequential", "note": "", "turns": [turn("Claude", "orig")]})
        cl.post(f"/api/themes/{slug}/files", files=[("files", ("late.md", b"x"))], data={"pin": "true"})
        th = T.load_theme(slug)
        assert th["file_added"] == {"context/late.md": 2} and "context/late.md" in th["pinned"]
        assert cl.put(f"/api/themes/{slug}", json={"instructions": "Be terse."}).json()["instructions"] == "Be terse."
        (T.theme_dir(slug) / "summary.md").write_text("<!-- x -->\n# Sum\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nПривет")
        r = cl.get(f"/api/themes/{slug}/pdf", params={"name": "summary.md"})
        if r.status_code == 501:  # no pango on this machine (works in the Docker image)
            assert "pango" in r.json()["detail"]
        else:
            assert r.status_code == 200 and r.content[:4] == b"%PDF"
            assert (T.theme_dir(slug) / "summary.pdf").exists()
        assert cl.get(f"/api/themes/{slug}/pdf", params={"name": "../chat.json"}).status_code == 400
        r = cl.put(f"/api/themes/{slug}/rounds/1/turns/claude", json={"text": "new"}).json()
        assert r["edited"] and r["original_text"] == "orig"
        r = cl.put(f"/api/themes/{slug}/rounds/1/turns/claude", json={"dropped": True}).json()
        assert r["dropped"]
        md = (T.theme_dir(slug) / "rounds" / "round-01.md").read_text()
        assert "dropped" in md
        assert cl.put(f"/api/themes/{slug}", json={"participants": []}).status_code == 422
        assert cl.delete(f"/api/themes/{slug}/files", params={"path": "context/../chat.json"}).status_code == 400
        assert cl.get(f"/api/themes/{slug}/raw", params={"path": ".git/config"}).status_code == 404


def test_migrate_legacy(tmp_themes):
    old = tmp_themes.parent / "themes" / "old-topic"
    old.mkdir(parents=True)
    (old / "theme.json").write_text('{"slug": "old-topic", "title": "Old", "status": "idle"}')
    (old / ".gitignore").write_text("/theme.json\n/rounds/\n")
    T.migrate_legacy()
    new = tmp_themes / "old-topic"
    assert (new / "chat.json").exists() and not (tmp_themes.parent / "themes").exists()
    assert "/chat.json" in (new / ".gitignore").read_text()
    assert T.load_theme("old-topic")["title"] == "Old"


class FakeBackend:
    def __init__(self, events):
        self.events, self.calls = events, []

    async def stream(self, req, procs):
        from app.backends.base import Event

        self.calls.append(req.model)
        for kind, text, data in self.events:
            yield Event(kind, text, data)


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def _fallback_setup(monkeypatch, claude_events):
    monkeypatch.setattr("app.backends.agy_cli._cache", [
        {"id": "claude-opus-5-5", "label": "Opus", "efforts": ["low", "medium", "high"]},
        {"id": "claude-sonnet-5-5", "label": "Sonnet", "efforts": ["low", "medium", "high"]}])
    claude = FakeBackend(claude_events)
    agy = FakeBackend([("text", "from agy", {}), ("done", "from agy", {"input_tokens": 1})])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": claude, "agy": agy})
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": True, "groups": [
        {"name": "Claude", "models": ["Claude Opus 5.5", "Claude Sonnet 5.5"],
         "buckets": [{"window": "weekly", "remaining": 0.5}, {"window": "5h", "remaining": 0.9}]}]})
    t = T.create_theme("fb")
    p = t["participants"][0]  # Claude via claude CLI, opus, high
    return t, p, claude, agy


def test_fallback_on_limit(monkeypatch):
    t, p, claude, agy = _fallback_setup(monkeypatch, [
        ("text", "partial", {}), ("error", "Claude AI usage limit reached|1765400000", {})])
    p["effort"] = "max"
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "readonly"))
    assert turn["text"] == "from agy" and turn["error"] is None
    assert turn["fallback"]["model"] == "claude-opus-5-5-high"  # max clamps to agy's highest
    assert claude.calls == ["claude-opus-5-5"] and agy.calls == ["claude-opus-5-5"]
    # the same participant skips the claude CLI for the rest of this job
    turn2 = _run(runner.run_turn(t["slug"], t, p, 2, "prompt", "readonly"))
    assert claude.calls == ["claude-opus-5-5"] and turn2["fallback"]


def test_opus_5_6_is_offered_and_falls_back_to_opus_5_5(monkeypatch):
    from app.backends.claude_cli import CLAUDE_MODELS
    from app.model_info import info_for

    assert "claude-opus-5-6" in {m["id"] for m in CLAUDE_MODELS} and info_for("claude-opus-5-6")
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached|1765400000", {})])
    p["model"] = "claude-opus-5-6"
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "readonly"))
    assert turn["error"] is None and turn["text"] == "from agy"
    assert claude.calls == ["claude-opus-5-6"] and agy.calls == ["claude-opus-5-5"]


CLI_MODELS = [{"type": "system"}, {"type": "control_response", "response": {"response": {"account": {"email": "x"}, "models": [
    {"value": "default", "resolvedModel": "claude-opus-5-5", "supportedEffortLevels": ["low", "high"]},
    {"value": "opus", "resolvedModel": "claude-opus-5-5", "supportedEffortLevels": ["low", "high"]},
    {"value": "claude-opus-6", "supportedEffortLevels": ["high", "low", "odd"]},
    {"value": "claude-opus-4-6", "resolvedModel": "claude-opus-4-6", "supportedEffortLevels": ["low"]},
    {"value": "claude-haiku-4-5-20251001", "resolvedModel": "claude-haiku-4-5-20251001"},
    {"value": "sonnet[1m]"}]}}}]


def _agy_lists(monkeypatch, text):
    import types
    monkeypatch.setattr("app.backends.agy_cli.subprocess.run", lambda *a, **k: types.SimpleNamespace(stdout=text))


def test_model_check_adds_new_models_and_keeps_the_list_when_it_fails(monkeypatch):
    import app.models as MO

    _agy_lists(monkeypatch, "gemini-4-neon-low\tGemini Neon (Low)\ngemini-5-low\tGemini 5 (Low)\n")
    monkeypatch.setattr(MO, "_run", lambda *a: CLI_MODELS)
    assert MO.refresh() == {"new": ["Claude Opus 6", "Gemini 5"], "errors": []}  # older ones are no news
    ms = MO.claude_models()
    by = {m["id"]: m for m in ms}
    assert ms[0]["id"] == "claude-opus-5-5" and "claude-opus-5-6" in by and "sonnet[1m]" not in by
    assert by["claude-opus-6"]["efforts"] == ["low", "high"] and not by["claude-opus-6"]["older"]
    assert [m["id"] for m in ms if m["older"]] == ["claude-opus-4-6", "claude-haiku-4-5-20251001"] == [m["id"] for m in ms[-2:]]
    assert by["claude-haiku-4-5-20251001"]["efforts"] == ["default"] and by["claude-haiku-4-5-20251001"]["label"] == "Claude Haiku 4.5"
    assert "account" not in MO._file().read_text()
    assert MO.refresh()["new"] == []

    def fails(*a):
        raise RuntimeError("down")
    monkeypatch.setattr(MO, "_run", fails)
    _agy_lists(monkeypatch, "")
    assert MO.refresh() == {"new": [], "errors": ["Claude: down", "agy: it didn't list its models"]}
    assert MO.claude_models() == ms and MO.checked()
    from app.backends.agy_cli import list_agy_families
    assert "gemini-5" in {f["id"] for f in list_agy_families()}
    MO._file().write_text("{broken")
    assert MO.claude_models()[0]["id"] == "claude-opus-5-5"  # a damaged file must not stop the app


def test_add_and_remove_a_model_by_name(monkeypatch):
    import app.main as M
    import app.models as MO

    calls = []

    def cli(cmd, stdin, timeout):
        model = cmd[cmd.index("--model") + 1]
        calls.append(model)
        if model == "claude-opus-7":
            return [{"type": "result", "is_error": False, "result": "OK", "modelUsage": {model: {}}}]
        if model == "claude-opus-8":  # answered, but by another model
            return [{"type": "result", "is_error": False, "result": "OK", "modelUsage": {"claude-opus-5-5": {}}}]
        if model == "claude-opus-9":
            return [{"type": "result", "is_error": True, "result": "usage limit reached", "api_error_status": 429}]
        return [{"type": "result", "is_error": True, "result": "issue with the selected model", "api_error_status": 404}]
    monkeypatch.setattr(MO, "_run", cli)
    cl = signed_in(M.app)
    r = cl.post("/api/models", json={"model": " Claude-Opus-7 "})
    assert r.status_code == 200 and r.json()["label"] == "Claude Opus 7" and r.json()["added"]
    cat = cl.get("/api/catalog").json()["backends"]["claude"]
    assert "claude-opus-7" in {m["id"] for m in cat["models"]} and "xhigh" in cat["efforts"]["claude-opus-7"]
    assert cl.post("/api/models", json={"model": "claude-opus-5-5"}).status_code == 200 and calls == ["claude-opus-7"]  # known: no call
    for bad, why in (("opus", "full name"), ("--help", "full name"), ("claude-x; ls", "full name"), ("claude-opus-10", "doesn't exist"),
                     ("claude-opus-8", "failed"), ("claude-opus-9", "limit is reached")):
        r = cl.post("/api/models", json={"model": bad})
        assert r.status_code == 400 and why in r.json()["detail"], bad
    assert {m["id"] for m in MO.claude_models() if m["added"]} == {"claude-opus-7"}
    assert cl.delete("/api/models/claude-opus-7").status_code == 200
    assert cl.delete("/api/models/claude-opus-7").status_code == 404
    assert "claude-opus-7" not in {m["id"] for m in MO.claude_models()}
    assert TestClient(M.app, base_url="http://localhost").post("/api/models/refresh").status_code == 401


def test_fallback_model_prefers_the_same_model_then_the_newest_of_the_family(monkeypatch):
    fams = ["gemini-4-neon", "claude-opus-5-5", "claude-opus-6", "claude-sonnet-5-5"]
    monkeypatch.setattr("app.backends.agy_cli._cache", [{"id": f, "label": f, "efforts": ["low"]} for f in fams])
    got = {m: runner.fallback_model(m) for m in ("claude-opus-5-5", "claude-opus-5-6", "claude-fable-6", "claude-haiku-4-5-20251001", "claude-new-1")}
    assert got == {"claude-opus-5-5": "claude-opus-5-5", "claude-opus-5-6": "claude-opus-6", "claude-fable-6": "claude-opus-6",
                   "claude-haiku-4-5-20251001": "claude-sonnet-5-5", "claude-new-1": "claude-sonnet-5-5"}
    monkeypatch.setattr("app.backends.agy_cli._cache", [{"id": "gemini-4-neon", "label": "g", "efforts": []}])
    assert runner.fallback_model("claude-opus-5-5") is None


def test_a_model_without_effort_setting_gets_no_effort_flag():
    from pathlib import Path

    from app.backends.base import TurnRequest

    def cmd(effort):
        return ClaudeBackend().build_cmd(TurnRequest("hi", Path("."), "claude-haiku-4-5-20251001", effort, "paste"), "")[0]
    assert "--effort" not in cmd("default") and "--effort" in cmd("low")


def test_no_fallback_on_other_errors_or_when_disabled(monkeypatch):
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "claude exited with code 1: boom", {})])
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "readonly"))
    assert turn["error"].endswith("boom") and "fallback" not in turn and agy.calls == []
    t2, p2, claude2, agy2 = _fallback_setup(monkeypatch, [("error", "", {"api_error_status": 429})])
    t2["claude_fallback"] = False
    turn = _run(runner.run_turn(t2["slug"], t2, p2, 1, "prompt", "readonly"))
    assert "fallback" not in turn and agy2.calls == []
    assert runner.is_limit_error("", {"api_error_status": 429})
    assert runner.fallback_model("claude-haiku-5-5") == "claude-sonnet-5-5"


def test_auto_paste_and_effective_access():
    from app.prompts import effective_access, pasted_files

    t = T.create_theme("paste")
    d = T.theme_dir(t["slug"])
    (d / "context" / "a.md").write_text("A" * 1000)
    (d / "context" / "b.md").write_text("B" * 1000)
    paths, everything = pasted_files(t, d)
    assert everything and set(paths) == {"context/a.md", "context/b.md"}
    assert effective_access(t, d) == "paste"  # nothing left to open with tools
    (d / "context" / "b.md").write_text("B" * 2000)
    t["token_savers"] = {"auto_paste_kb": 1}  # 1 KB limit; pinned files don't count toward it
    t["pinned"] = ["context/a.md"]
    paths, everything = pasted_files(t, d)
    assert paths == ["context/a.md"] and not everything and effective_access(t, d) == "readonly"
    t["access"] = "full"
    assert effective_access(t, d) == "full"


def test_auto_digest_trigger_and_incremental_prompt():
    from app.prompts import build_digest_prompt

    t = T.create_theme("dig")
    big = "word " * 1500  # ~1.9k tokens per turn
    rounds = [{"n": n, "order": "sequential", "note": "", "turns": [turn("Claude", f"R{n} {big}")]} for n in range(1, 5)]
    t["token_savers"] = {"digest_threshold": 3000, "keep_rounds": 2}
    assert runner.auto_digest_upto(t, rounds, None) == 2       # digest 1-2, keep 3-4 in full
    t["token_savers"]["auto_digest"] = False
    assert runner.auto_digest_upto(t, rounds, None) == 0
    t["token_savers"]["auto_digest"] = True
    t["digest_upto"] = 2
    assert runner.auto_digest_upto(t, rounds, "short digest") == 0  # nothing new to fold in yet
    rounds.append({"n": 5, "order": "sequential", "note": "", "turns": [turn("Claude", f"R5 {big}")]})
    assert runner.auto_digest_upto(t, rounds, "short digest") == 3
    p = build_digest_prompt(t, rounds, 3, "PREV DIGEST", 2)
    assert "PREV DIGEST" in p and "R3 " in p and "R1 " not in p and "R4 " not in p


def test_lean_system_prompt_reaches_claude_cmd():
    from app.backends.base import TurnRequest
    from app.backends.claude_cli import ClaudeBackend
    from app.prompts import system_prompt
    from pathlib import Path

    req = TurnRequest("hi", Path("."), "claude-opus-5-5", "low", "paste", system_prompt=system_prompt("paste"))
    cmd, _ = ClaudeBackend().build_cmd(req, "hi")
    assert cmd[cmd.index("--system-prompt") + 1].startswith("You work for the human moderator")
    assert cmd[cmd.index("--tools") + 1] == ""


def test_delete_moves_chat_to_trash(monkeypatch, tmp_themes):
    monkeypatch.setattr("app.main.list_agy_families", lambda *a: [])
    from app.main import app

    with signed_in(app) as cl:
        slug = cl.post("/api/themes", json={"title": "to delete"}).json()["slug"]
        r = cl.delete(f"/api/themes/{slug}")
        assert r.status_code == 200
        assert not (tmp_themes / slug).exists()
        trashed = list((tmp_themes / ".trash").iterdir())
        assert len(trashed) == 1 and (trashed[0] / "chat.json").exists()
        assert all(t["slug"] != slug for t in cl.get("/api/themes").json())
        assert cl.delete(f"/api/themes/{slug}").status_code == 404


def test_parse_review():
    from app.helpers import parse_review

    r = parse_review("**CONVERGED:** yes\nREASON: positions settled.\nAGREED:\n- A\nOPEN:\n- B\nQUESTIONS:\n1. Claude, why?\n2. Gemini, cost?")
    assert r["converged"] is True and r["reason"] == "positions settled."
    assert r["agreed"] == "- A" and r["open"] == "- B" and r["questions"].startswith("1. Claude")
    assert parse_review("CONVERGED: no\nREASON: x")["converged"] is False


def test_review_lists_what_is_open_and_stops_asking_when_nothing_is():
    from app.helpers import parse_review

    r = parse_review("AGREED:\n- A\n**OPEN:**\n- B\n- C\n\n## OUTSIDE:\n* the client's rate\nQUESTIONS:\n1. Why B?\nCONVERGED: no\nREASON: B.")
    assert r["open"] == "- B\n- C" and r["outside"] == "* the client's rate" and r["questions"] == "1. Why B?"
    assert "1. Why B?" in r["next_note"] and "- C" in r["next_note"] and "rate" not in r["next_note"]
    assert r["converged"] is False and r["reason"] == "B."
    for none in ("none", "- none", "`none`", "None."):
        r = parse_review(f"OPEN:\n{none}\nOUTSIDE:\n- x\nQUESTIONS: {none}\nCONVERGED: yes\nREASON: done")
        assert not {"open", "questions", "next_note"} & r.keys() and r["outside"] == "- x"


def test_the_facilitator_gets_its_earlier_lists_back():
    from app.helpers import build_review_prompt

    t = T.create_theme("ledger")
    rounds = [{"n": n, "order": "sequential", "turns": [turn("A", "x")]} for n in (1, 2, 3)]
    args = (t, T.theme_dir(t["slug"]), rounds, None)
    assert "previous review" not in build_review_prompt(*args, True, True)
    rounds[0]["review"] = {"open": "- ECC", "minor": "- OTP", "outside": "- rate"}  # the review of round 2 failed: the last one counts
    p = build_review_prompt(*args, True, True)
    assert "OPEN:\n- ECC" in p and "MINOR:\n- OTP" in p and "OUTSIDE:\n- rate" in p and p.index("CONVERGED: yes or no") < p.index("QUESTIONS: 1 to 3")
    judge = build_review_prompt(*args, False, True)
    assert "- ECC" not in judge and "QUESTIONS:" not in judge


def test_scout_needed(tmp_themes):
    from app.helpers import BRIEF, files_signature, scout_needed

    t = T.create_theme("scout")
    d = T.theme_dir(t["slug"])
    assert not scout_needed(t, d)                      # disabled
    t["helpers"] = {"scout": {"enabled": True}}
    assert not scout_needed(t, d)                      # no files
    (d / "context" / "big.md").write_text("x" * 40_000)
    assert scout_needed(t, d)                          # large, no brief yet
    (d / BRIEF).write_text("# brief")
    t["brief_sig"] = files_signature(t)
    assert not scout_needed(t, d)                      # up to date
    (d / "context" / "big.md").write_text("y" * 41_000)
    assert scout_needed(t, d)                          # files changed
    (d / "context" / "big.md").write_text("small")
    assert not scout_needed(t, d)                      # small enough to paste


class ScriptedBackend:
    """Fake CLI: answers participants, and plays reviewer when the prompt is a round review."""
    def __init__(self, converge_after: int):
        self.calls, self.converge_after, self.reviews = [], converge_after, 0

    async def stream(self, req, procs):
        from app.backends.base import Event

        self.calls.append(req.prompt)
        if req.prompt.startswith("# Round review"):
            self.reviews += 1
            yes = "yes" if self.reviews >= self.converge_after else "no"
            text = f"CONVERGED: {yes}\nREASON: r{self.reviews}\nAGREED:\n- a\nOPEN:\n- o\nQUESTIONS:\n1. Q{self.reviews}?"
        else:
            text = "answer"
        yield Event("done", text, {"input_tokens": 10})


def test_reviewer_feeds_questions_and_stops_early(monkeypatch):
    be = ScriptedBackend(converge_after=2)
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    t = T.create_theme("review")
    t["helpers"] = {"review": {"facilitator": True, "judge": True, "stop_on_converge": True}}
    T.save_theme(t)
    plan = runner.normalize_plan(t, [], "sequential")
    _run(runner._run_batch(t["slug"], 5, plan, "first note"))
    rounds = T.load_rounds(t["slug"])
    assert [r["n"] for r in rounds] == [1, 2]            # stopped after the judge said yes in round 2
    assert rounds[0]["note"] == "first note" and "note_source" not in rounds[0]
    assert rounds[1]["note_source"] == "facilitator" and "Q1?" in rounds[1]["note"] and "- o" in rounds[1]["note"]
    assert rounds[1]["stopped_early"] == 3 and rounds[1]["review"]["converged"] is True
    assert any("Q1?" in p for p in be.calls if not p.startswith("# Round review"))  # participants saw it


def test_user_presets_api(monkeypatch):
    monkeypatch.setattr("app.main.list_agy_families", lambda *a: [])
    from app.main import app
    seat = {"name": "Claude", "backend": "claude", "model": "claude-sonnet-5-5", "effort": "high",
            "role": "critic", "role_prompt": "Be harsh."}
    with signed_in(app) as cl:
        assert cl.get("/api/presets").json() == {}
        assert cl.post("/api/presets", json={"label": "Mine", "participants": [seat]}).status_code == 422  # < 2 seats
        r = cl.post("/api/presets", json={"label": "My review", "participants": [seat, {**seat, "name": "G", "backend": "agy"}]}).json()
        assert r["id"] == "u-my-review" and len(r["participants"]) == 2 and "id" not in r["participants"][0]
        # same name (any case) overwrites instead of adding
        cl.post("/api/presets", json={"label": "my REVIEW", "participants": [seat, seat, seat]})
        ps = cl.get("/api/catalog").json()["user_presets"]
        assert list(ps) == ["u-my-review"] and len(ps["u-my-review"]["participants"]) == 3
        assert cl.delete("/api/presets/u-my-review").json() == {"ok": True}
        assert cl.delete("/api/presets/u-my-review").status_code == 404
        assert cl.get("/api/themes").json() == []  # the presets file is not a chat


def test_agent_env_keeps_secrets_per_backend():
    from app.sandbox import agent_env
    env = {"PATH": "/bin", "LANG": "C.UTF-8", "LC_ALL": "C", "CLAUDE_CODE_OAUTH_TOKEN": "secret",
           "ANTHROPIC_API_KEY": "k", "CLAUDE_X": "c", "GEMINI_API_KEY": "g", "GOOGLE_API_KEY": "g",
           "LLMD_SANDBOX": "1", "GPG_KEY": "x"}
    claude, agy = agent_env("claude", env), agent_env("agy", env)
    assert claude["CLAUDE_CODE_OAUTH_TOKEN"] == "secret"
    # exact names only: paid-API keys and look-alike prefixes never reach either CLI
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_X", "GEMINI_API_KEY", "GOOGLE_API_KEY"} & (claude.keys() | agy.keys())
    assert not any(k.startswith(("CLAUDE", "ANTHROPIC")) for k in agy)
    for e in (claude, agy):
        assert e["PATH"] == "/bin" and e["LC_ALL"] == "C" and "LLMD_SANDBOX" not in e and "GPG_KEY" not in e


def test_partial_helper_output_is_not_saved(monkeypatch):
    t = T.create_theme("partial")
    d = T.theme_dir(t["slug"])
    (d / "context" / "a.txt").write_text("hello")
    monkeypatch.setattr(runner, "BACKENDS", {"claude": FakeBackend([("text", "half a sum", {}), ("error", "Timed out", {})]),
                                             "agy": FakeBackend([])})
    spec = {"backend": "claude", "model": "claude-haiku-5-5", "effort": "low"}
    with pytest.raises(RuntimeError, match="not saved: Timed out .*partial output discarded"):
        _run(runner._digest_to(t["slug"], spec, 1))
    assert not (d / "rounds" / "digest.md").exists()
    with pytest.raises(RuntimeError, match="Scout brief not saved"):
        _run(runner._run_scout(t["slug"]))
    assert not (d / "context" / "brief.md").exists()


def test_job_commits_moderator_edits_before_revert(monkeypatch):
    t = T.create_theme("edits")
    d = T.theme_dir(t["slug"])
    (d / "context" / "notes.md").write_text("my manual edit")  # not uploaded, not committed

    async def job():
        runner.enforce_access(t["slug"], "readonly", "x")  # what a helper turn does afterwards

    _run(runner._job(t["slug"], job, "awaiting_decision"))
    assert (d / "context" / "notes.md").read_text() == "my manual edit"
    # in the sandbox read-only modes never revert the real folder
    monkeypatch.setattr(runner, "SANDBOX", True)
    (d / "context" / "notes.md").write_text("edited again")
    assert runner.enforce_access(t["slug"], "readonly", "x") == []
    assert (d / "context" / "notes.md").read_text() == "edited again"


def test_fallback_guards(monkeypatch):
    from app.backends.agy_cli import family_used_pct
    usage = {"groups": [{"models": ["Claude Opus 5.5"], "buckets": [{"remaining": 0.5}, {"remaining": 0.1}]}]}
    assert family_used_pct(usage, "claude-opus-5-5") == 90 and family_used_pct(usage, "gemini-4-neon") is None
    assert not runner.is_limit_error("Error: quota project not set")  # bare "quota" no longer matches
    assert runner.is_limit_error("Quota exceeded for this account")
    # over the chat's limit: no fallback, a clear error instead
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    t["fallback_max_used"] = 40  # Opus group is 50% used in the fake usage
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "readonly"))
    assert agy.calls == [] and "50% used" in turn["error"] and turn["fallback_skipped"]
    # helpers never fall back
    t["fallback_max_used"] = 80
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "paste", allow_fallback=False))
    assert agy.calls == [] and "limit reached" in turn["error"] and "fallback" not in turn


def test_merge_work_keeps_parallel_drafts(tmp_path):
    from app.sandbox import _work_hashes, merge_work
    real = tmp_path / "real"; real.mkdir()
    (real / "plan.md").write_text("v0"); (real / "old.md").write_text("old"); (real / "keep.md").write_text("k")
    base = _work_hashes(real)
    a, b = tmp_path / "a", tmp_path / "b"
    for st in (a, b):
        st.mkdir()
        for f in real.iterdir():
            (st / f.name).write_text(f.read_text())
    (a / "plan.md").write_text("A's plan"); (a / "old.md").unlink()
    (b / "plan.md").write_text("B's plan"); (b / "keep.md").unlink(); (b / "new.md").write_text("B new")
    ra = merge_work(a, real, base, "Claude")
    assert ra == {"written": ["work/plan.md"], "deleted": ["work/old.md"], "conflicts": [], "too_big": []}
    (real / "keep.md").write_text("edited meanwhile")  # someone else changed it: B's delete must not apply
    rb = merge_work(b, real, base, "Gemini 2")
    assert (real / "plan.md").read_text() == "A's plan" and (real / "plan.gemini-2.md").read_text() == "B's plan"
    assert rb["conflicts"] == ["work/plan.md → work/plan.gemini-2.md"] and rb["written"] == ["work/new.md"]
    assert rb["deleted"] == [] and (real / "keep.md").exists()


def test_files_signature_sees_same_size_edits():
    from app.helpers import files_signature
    t = T.create_theme("sig")
    f = T.theme_dir(t["slug"]) / "context" / "a.txt"
    f.write_text("aaaa")
    s1 = files_signature(t)
    f.write_text("bbbb")  # same size
    assert files_signature(t) != s1
    f.write_text("aaaa")
    assert files_signature(t) == s1


class SeeingBackend(FakeBackend):
    """FakeBackend that also records what the CLI would see in its working folder."""
    def __init__(self, events):
        super().__init__(events)
        self.seen = []

    async def stream(self, req, procs):
        self.seen.append(sorted(str(p.relative_to(req.cwd)) for p in req.cwd.rglob("*")))
        async for ev in super().stream(req, procs):
            yield ev


def test_cli_timeout_kills_the_process():
    import time
    from app.backends.base import Backend, TurnRequest

    class Sleepy(Backend):
        name = "sleepy"
        def build_cmd(self, req, prompt_arg):
            return ["sleep", "30"], None
        def parse_line(self, obj):
            return []

    class Procs(set):  # remembers the pid after the process is discarded
        def add(self, p):
            self.pid = p.pid
            super().add(p)
    procs = Procs()

    async def go(tmp):
        return [ev async for ev in Sleepy().stream(
            TurnRequest(prompt="x", cwd=tmp, model="m", effort="low", access="paste", timeout_s=1), procs)]

    import tempfile
    from pathlib import Path
    start = time.time()
    evs = _run(go(Path(tempfile.mkdtemp())))
    assert time.time() - start < 10
    assert [(e.kind, e.text) for e in evs] == [("error", "Timed out after 1 s")]
    import os
    with pytest.raises(ProcessLookupError):  # really gone, not only given up on
        os.kill(procs.pid, 0)


def test_parallel_step_survives_one_failure(monkeypatch):
    t = T.create_theme("par-fail")
    a, b = t["participants"]  # Claude (claude CLI), Gemini (agy)
    monkeypatch.setattr(runner, "BACKENDS", {
        "claude": FakeBackend([("error", "claude exited with code 1: boom", {})]),
        "agy": FakeBackend([("text", "Gemini answer", {}), ("done", "Gemini answer", {"input_tokens": 5})])})
    _run(runner._run_batch(t["slug"], 1, [[a["id"], b["id"]]], "go"))
    (rnd,) = T.load_rounds(t["slug"])
    by = {x["participant"]["id"]: x for x in rnd["turns"]}
    assert "boom" in by[a["id"]]["error"] and by[b["id"]]["text"] == "Gemini answer" and rnd.get("ended")
    # both prompts were saved, with their sections
    for x in rnd["turns"]:
        f = T.theme_dir(t["slug"]) / x["prompt"]["file"]
        assert f.exists() and "You" in x["prompt"]["sections"] and x["prompt"]["approx_tokens"] > 0


def test_paste_turn_gets_an_empty_folder(monkeypatch, tmp_path):
    import app.sandbox as SB
    t = T.create_theme("paste-stage")
    (T.theme_dir(t["slug"]) / "context" / "big.txt").write_text("x" * 1000)
    monkeypatch.setattr(runner, "SANDBOX", True)
    monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(SB, "GROUP", "staff")  # any existing group; chown needs root, so skip it
    monkeypatch.setattr(SB.os, "chown", lambda *a: None)
    be = SeeingBackend([("done", "ok", {})])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    p = t["participants"][0]
    _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "paste"))
    _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "readonly"))
    assert be.seen[0] == [] and "context/big.txt" in be.seen[1]
    assert not any((tmp_path / "turns").iterdir())  # stages are cleaned up


def test_estimate_counts_calls_and_warns(monkeypatch):
    t = T.create_theme("est")
    a, b = t["participants"]
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": True, "groups": [
        {"models": ["Gemini 4 Neon"], "buckets": [{"remaining": 0.15}]}]})
    e = runner.estimate(t, 2, [[a["id"]], [b["id"]]])
    assert e["calls"] == 4 and e["by_backend"]["claude"] > 0 and e["by_backend"]["agy"] > e["by_backend"]["claude"]
    assert e["warnings"] == ["Antigravity quota for gemini-4-neon (participant) is 85% used"]
    # later turns cost more: round 2 carries round 1's answers
    one = runner.estimate(t, 1, [[a["id"]], [b["id"]]])
    assert e["input_tokens"] > 2 * one["input_tokens"]


def test_advisor_checks_and_applies_a_suggestion(monkeypatch):
    from app import advisor as A

    t = T.create_theme("Advisor test", "Pick a database")
    d = T.theme_dir(t["slug"])
    (d / "context" / "req.md").write_text("Must handle 10k writes/s.")
    models = {"claude": {"claude-opus-5-5": ["low", "medium", "high"], "claude-haiku-5-5": ["low", "medium"]},
              "agy": {"gemini-4-neon": ["low", "high"]}}
    prompt, access = A.build_advisor_prompt(t, models)
    assert access == "paste" and "10k writes/s" in prompt and "`gemini-4-neon`" in prompt

    answer = """Here you go:
```json
{"summary": "Choose a DB.", "questions_for_moderator": ["Budget?"], "discussion_questions": ["Which DB?", "Why?"],
 "instructions": "Be brief.", "access": "paste", "pinned": ["context/req.md", "context/nope.md"],
 "participants": [
   {"name": "Architect", "backend": "claude", "model": "claude-opus-5-5", "effort": "xhigh", "role": "proposer", "why": "depth"},
   {"name": "Skeptic", "backend": "claude", "model": "gemini-4-neon", "effort": "high", "role": "critic"},
   {"name": "Checker", "backend": "agy", "model": "gpt-9", "effort": "low", "role": "wizard"}],
 "rounds": [{"steps": [["Architect", "Skeptic"], ["checker", "Ghost"]], "goal": "independent views"}],
 "pause_after": 2,
 "helpers": {"scout": {"enabled": true, "model": "claude-haiku-5-5", "effort": "max"}},
 "token_savers": {"auto_paste_kb": 99999},
 "synthesis": {"template": "decision", "by": "architect"}}
```"""
    sug = A.normalize(A.parse_json(answer), models, [f["path"] for f in T.list_files(t["slug"])])
    p = {x["name"]: x for x in sug["participants"]}
    assert p["Architect"]["effort"] == "high"                       # xhigh isn't offered: nearest valid
    assert p["Skeptic"]["backend"] == "agy"                         # model found under the other CLI
    assert p["Checker"]["role"] == "custom" and p["Checker"]["model"] == "gemini-4-neon"
    assert sug["pinned"] == ["context/req.md"] and sug["warnings"]
    assert sug["rounds"] == [{"steps": [["Architect", "Skeptic"], ["Checker"]], "goal": "independent views"}]
    assert sug["helpers"]["scout"]["effort"] == "medium" and sug["token_savers"]["auto_paste_kb"] == 2000
    assert sug["synthesis"] == {"template": "decision", "by": "Architect", "instruction": ""}

    sug["answers"] = [{"q": "Old question?", "a": "Old answer"}, {"q": "Skipped?", "a": ""}]  # from before a revision
    (d / A.SUGGESTION).write_text(__import__("json").dumps(sug))
    from app.main import app
    c = signed_in(app)
    assert c.get(f"/api/themes/{t['slug']}/suggestion").json()["summary"] == "Choose a DB."
    r = c.post(f"/api/themes/{t['slug']}/suggestion/apply",
               json={"parts": ["brief", "participants", "rounds", "helpers", "pinned"],
                     "answers": [{"q": "Budget?", "a": "Small"}]})
    th = r.json()
    assert [x["name"] for x in th["participants"]] == ["Architect", "Skeptic", "Checker"]
    ids = {x["name"]: x["id"] for x in th["participants"]}
    assert th["round_plan"] == [[ids["Architect"], ids["Skeptic"]], [ids["Checker"]]]
    assert th["suggested_rounds"][0]["note"] == "independent views" and th["suggested_pause"] == 2
    assert "1. Which DB?" in th["brief"] and "**Budget?** Small" in th["brief"] and "**Old question?** Old answer" in th["brief"]
    assert "Skipped?" not in th["brief"]
    assert th["helpers"]["scout"]["enabled"] and th["pinned"] == ["context/req.md"]
    assert th["instructions"] == ""                                  # not selected: unchanged
    # applying again replaces the added block instead of stacking it
    th = c.post(f"/api/themes/{t['slug']}/suggestion/apply", json={"parts": ["brief"]}).json()
    assert th["brief"].count("## Questions to answer") == 1 and th["brief"].count("Old answer") == 1
    assert c.delete(f"/api/themes/{t['slug']}/suggestion").status_code == 200
    assert c.get(f"/api/themes/{t['slug']}/suggestion").json() is None


def test_cut_off_answers_are_marked():
    from app.themes import render_round_md
    cut = turn("Claude", "Half an answ", error="Timed out after 1200 s")
    rnd = {"n": 1, "order": "sequential", "turns": [cut, turn("Gemini", "Fixed", error="x", edited=True),
                                                    turn("Haiku", "", error="crashed")]}
    tx = transcript([rnd], None, 0, 2)
    assert "Half an answ\n\n[cut off: Timed out after 1200 s]" in tx
    assert "[no answer: crashed]" in tx and "Fixed" in tx and "[cut off: x]" not in tx  # edits count as complete
    md = render_round_md(rnd)
    assert "Claude · Critic — *cut off*" in md and "**[cut off: Timed out after 1200 s]**" in md
    assert "[cut off: x]" not in md


def test_only_local_pages_may_use_the_api():
    from app.main import app, request_refusal
    ok = {"host": "localhost:8765"}
    assert request_refusal("GET", ok) is None and request_refusal("GET", {"host": "[::1]:8765"}) is None
    assert "Host" in request_refusal("GET", {"host": "evil.example:8765"})  # DNS rebinding
    assert request_refusal("POST", ok | {"origin": "http://localhost:8765"}) is None
    assert request_refusal("POST", ok | {"origin": "http://localhost:3000"})  # another local server
    assert request_refusal("POST", ok | {"origin": "https://evil.example"})
    assert request_refusal("POST", ok | {"sec-fetch-site": "cross-site"})
    assert request_refusal("POST", ok) is None  # curl, scripts: no browser headers
    with TestClient(app, base_url="http://evil.example") as cl:
        assert cl.get("/api/themes").status_code == 403
    with signed_in(app) as cl:
        assert cl.post("/api/themes", json={"title": "x"}, headers={"origin": "https://evil.example"}).status_code == 403


def test_failed_full_turn_is_not_merged(monkeypatch, tmp_path):
    import app.sandbox as SB
    t = T.create_theme("full-fail")
    monkeypatch.setattr(runner, "SANDBOX", True)
    monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(SB, "GROUP", "staff")
    monkeypatch.setattr(SB.os, "chown", lambda *a: None)
    seen = []
    real = runner.finish_stage
    monkeypatch.setattr(runner, "finish_stage", lambda st, dst, access, *a: seen.append(access) or real(st, dst, access, *a))
    p = t["participants"][0]
    for events in ([("text", "half", {}), ("error", "Timed out", {})], [("done", "ok", {})]):
        be = SeeingBackend(events)
        monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
        tr = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "full"))
        assert bool(tr.get("work_not_merged")) == bool(tr["error"])
    assert seen == ["paste", "full"]
    assert not any((tmp_path / "turns").iterdir())  # the failed stage is still removed


def test_advisor_runs_without_fallback_and_reports_unmatched_rounds(monkeypatch):
    from app import advisor as A
    t, _, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    with pytest.raises(RuntimeError, match="not saved"):
        _run(runner._run_advisor(t["slug"], A.DEFAULT_ADVISOR, None))
    assert claude.calls == ["claude-sonnet-5-5"] and agy.calls == []  # a helper never spends agy quota
    t = T.create_theme("adv-rounds")
    sug = {"rounds": [{"steps": [["Nobody"], ["Ghost"]], "goal": "g"}], "pause_after": 1}
    notes = []
    th = A.apply(t, sug, ["rounds"], None, notes)
    assert th.pop("_applied_parts") == [] and "suggested_rounds" not in th and "none of its names" in notes[0]
    name = t["participants"][0]["name"]
    notes = []
    th = A.apply(t, {**sug, "rounds": [{"steps": [[name, "Ghost"]], "goal": ""}]}, ["rounds"], None, notes)
    assert th.pop("_applied_parts") == ["rounds"] and th["round_plan"] == [[t["participants"][0]["id"]]]
    assert "Ghost" in notes[0]


def test_estimate_counts_tool_reads_and_the_scout(monkeypatch):
    t = T.create_theme("est-reads")
    d = T.theme_dir(t["slug"])
    (d / "context" / "big.py").write_text("x = 1\n" * 40_000)  # 240 KB: too big to paste
    t["access"] = "readonly"
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": False})
    plan = [[p["id"]] for p in t["participants"]]
    e = runner.estimate(t, 1, plan)
    assert e["read_tokens"] >= 2 * runner.READ_FIRST * 60_000 * 0.9 and e["input_tokens"] > e["read_tokens"]
    t["helpers"] = {"scout": {"enabled": True, "brief_only": True}}
    e2 = runner.estimate(t, 1, plan)
    assert "Scout brief" in e2["helpers"] and any(p["name"] == "Scout" for p in e2["per_participant"])
    assert e2["read_tokens"] == round(60_000 * runner.SCOUT_READ)  # participants use only the brief


def test_fallback_quota_warning_uses_the_chat_limit(monkeypatch):
    t = T.create_theme("est-fb")
    t["participants"] = [p for p in t["participants"] if p["backend"] == "claude"]
    t["participants"][0]["model"] = "claude-opus-5-5"
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": True, "groups": [
        {"models": ["Claude Opus 5.5"], "buckets": [{"remaining": 0.35}]}]})
    plan = [[t["participants"][0]["id"]]]
    t["fallback_max_used"] = 80
    assert runner.estimate(t, 1, plan)["warnings"] == []
    t["fallback_max_used"] = 60
    assert "your 60% limit" in runner.estimate(t, 1, plan)["warnings"][0]
    # two Claude models at the limit: still one warning
    t["participants"].append({**t["participants"][0], "id": "second", "name": "Second", "model": "claude-sonnet-5-5"})
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": True, "groups": [
        {"models": ["Claude Opus 5.5", "Claude Sonnet 5.5"], "buckets": [{"remaining": 0.12}]}]})
    e = runner.estimate(t, 1, [*plan, ["second"]])
    assert len(e["quota"]) == 2 and len(e["warnings"]) == 1 and "88% used" in e["warnings"][0]


def test_stage_skips_app_records_and_merge_refuses_links(tmp_path, monkeypatch):
    import app.sandbox as SB
    src = tmp_path / "chat"
    for rel in ("rounds/round-01.json", "chat.json", "context/rounds/notes.md", "work/a.md"):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text("x")
    monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(SB.os, "chown", lambda *a: None)
    stage, base = SB.prepare_stage(src, "readonly", "t1")
    assert not (stage / "rounds").exists() and not (stage / "chat.json").exists()
    assert (stage / "context/rounds/notes.md").exists() and base == {"a.md": SB._hash(src / "work/a.md")}
    # a draft swapped for a link (or a linked folder) is never followed out of the stage
    secret = tmp_path / "secret.txt"; secret.write_text("root only")
    work = stage / "work"
    (work / "sub").mkdir(); (work / "sub" / "f.md").write_text("draft")
    report_base = SB._work_hashes(work)
    (work / "sub" / "f.md").unlink(); (work / "sub" / "f.md").symlink_to(secret)
    (work / "b.md").symlink_to(secret)
    real = tmp_path / "real"; real.mkdir()
    r = SB.merge_work(work, real, {}, "m")
    assert not (real / "b.md").exists() and not (real / "sub" / "f.md").exists() and "work/a.md" in r["written"]
    import pytest as _pt
    with _pt.raises(OSError):
        SB._open_nofollow(work, "sub/f.md")
    (work / "sub" / "f.md").unlink(); (work / "sub").rmdir(); (work / "sub").symlink_to(tmp_path)
    with _pt.raises(OSError):
        SB._open_nofollow(work, "sub/secret.txt")
    assert report_base  # (hashes were taken before the swap)


def test_merges_of_one_chat_take_turns(tmp_path, monkeypatch):
    import threading
    import time as _t

    import app.sandbox as SB
    inside, peak = [0], [0]
    def slow_merge(*a):
        inside[0] += 1; peak[0] = max(peak[0], inside[0]); _t.sleep(0.05); inside[0] -= 1
        return {"written": [], "deleted": [], "conflicts": []}
    monkeypatch.setattr(SB, "merge_work", slow_merge)
    chat = tmp_path / "chat"; chat.mkdir()
    ths = []
    for i in range(4):
        st = tmp_path / f"s{i}"; st.mkdir()
        ths.append(threading.Thread(target=SB.finish_stage, args=(st, chat, "full", {}, "m")))
    [t.start() for t in ths]; [t.join() for t in ths]
    assert peak[0] == 1 and not any((tmp_path / f"s{i}").exists() for i in range(4))


def test_raw_files_that_could_run_are_not_served_as_pages():
    from app.main import app
    t = T.create_theme("raw")
    d = T.theme_dir(t["slug"]) / "context"
    for name in ("x.html", "x.svg", "x.bin", "x.png", "x.md"):
        (d / name).write_bytes(b"<script>alert(1)</script>" + (b"\0" if name == "x.bin" else b""))
    (d / "x.rs").write_text("fn main() {}")
    with signed_in(app) as cl:
        get = lambda n: cl.get(f"/api/themes/{t['slug']}/raw", params={"path": f"context/{n}"})
        for n in ("x.html", "x.svg", "x.md", "x.rs"):
            r = get(n)
            assert r.headers["content-type"].startswith("text/plain") and "sandbox" in r.headers["content-security-policy"]
        r = get("x.bin")
        assert r.headers["content-type"] == "application/octet-stream" and "attachment" in r.headers["content-disposition"]
        assert get("x.png").headers["content-type"] == "image/png"


def test_round_backups_before_edit_and_delete():
    from app.main import app
    t = T.create_theme("bak")
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [turn("Claude", "orig")]})
    with signed_in(app) as cl:
        base = f"/api/themes/{t['slug']}/rounds/1"
        assert cl.put(f"{base}/turns/claude", json={"text": "new"}).status_code == 200
        assert cl.delete(base).json() == {"ok": True}
    bak = sorted((T.theme_dir(t["slug"]) / "rounds" / ".bak").glob("*.json"))
    assert [b.name.split(".")[-2] for b in bak] in (["edit", "deleted"], ["deleted", "edit"])
    import json as _j
    texts = sorted(_j.loads(b.read_text())["turns"][0]["text"] for b in bak)
    assert texts == ["new", "orig"] and T.load_rounds(t["slug"]) == []


def test_advisor_survives_odd_json_and_429_needs_http_context():
    from app import advisor as A
    from app.backends.claude_cli import CLAUDE_EFFORTS, CLAUDE_MODELS
    models = A.catalog_models(CLAUDE_MODELS, CLAUDE_EFFORTS, [])
    for raw in ({"rounds": {"a": {"steps": {"x": ["A"]}}}}, {"rounds": "x", "participants": "y", "helpers": [1], "why": [2]},
                {"participants": {"1": {"name": "A"}, "2": {"name": "B"}}, "rounds": [{"steps": [["A"], "B"]}]}):
        A.normalize(raw, models, [])
    with pytest.raises(ValueError):
        A.parse_json("[1, 2]")
    assert not runner.is_limit_error("claude exited with code 1: File x.py, line 429, in run")
    assert runner.is_limit_error("API Error: 429 Too Many Requests") and runner.is_limit_error("HTTP status 429")


def test_text_cache_sees_changes(tmp_path):
    f = tmp_path / "a.txt"; f.write_text("one")
    assert T.read_text_for_prompt(f) == "one" and T.read_text_for_prompt(f) == "one"
    f.write_text("three")
    assert T.read_text_for_prompt(f) == "three"


def test_estimate_lists_claude_calls_by_model(monkeypatch):
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": False})
    t = T.create_theme("est-calls")
    plan = [[p["id"]] for p in t["participants"]]
    e = runner.estimate(t, 3, plan)
    cl = [p for p in t["participants"] if p["backend"] == "claude"]
    assert sum(c["calls"] for c in e["claude_calls"]) == 3 * len(cl)


def test_long_argv_prompt_goes_to_a_file(tmp_path):
    from app.backends.base import MAX_ARG_PROMPT, Backend, TurnRequest

    seen = []
    class ArgvBackend(Backend):  # like agy: the prompt is a command-line argument
        name = "agy"
        def build_cmd(self, req, prompt_arg):
            seen.append(prompt_arg)
            files = list((req.cwd / "rounds").glob(".prompt-overflow-*.md")) if (req.cwd / "rounds").exists() else []
            seen.append([f.read_text() == req.prompt for f in files])
            return ["true"], None
        def parse_line(self, obj):
            return []
    async def go(prompt):
        req = TurnRequest(prompt=prompt, cwd=tmp_path, model="m", effort="low", access="paste", timeout_s=10)
        return [e async for e in ArgvBackend().stream(req, set())]
    _run(go("short"))
    assert seen[0] == "short"
    seen.clear()
    _run(go("x" * (MAX_ARG_PROMPT + 1)))  # over Linux's 128 KiB per-argument cap
    assert len(seen[2]) < 500 and ".prompt-overflow-" in seen[2] and seen[3] == [True]
    assert not list((tmp_path / "rounds").glob(".prompt-overflow-*"))  # removed after the call


def test_api_needs_the_session_cookie(tmp_themes):
    from app.main import SESSION_COOKIE, app, app_secret
    with TestClient(app, base_url="http://localhost") as cl:
        r = cl.get("/api/themes")  # e.g. curl from an agy turn inside the container
        assert r.status_code == 401 and r.json()["login"]
        cl.cookies.set(SESSION_COOKIE, "guess")
        assert cl.get("/api/themes").status_code == 401
        cl.cookies.clear()
        assert cl.get("/", params={"token": "guess"}).status_code == 403
        r = cl.get("/", params={"token": app_secret()}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/"
        ck = r.headers["set-cookie"].lower()
        assert "httponly" in ck and "samesite=strict" in ck
        cl.cookies.set(SESSION_COOKIE, app_secret())
        assert cl.get("/api/themes").status_code == 200
    f = tmp_themes / ".app-secret"
    assert (f.stat().st_mode & 0o777) == 0o600 and app_secret() == f.read_text().strip()  # stable across restarts


def test_agy_never_runs_without_a_mode():
    from app.backends.base import TurnRequest
    from pathlib import Path as _P
    mode = lambda access: (lambda c: c[c.index("--mode") + 1])(
        AgyBackend().build_cmd(TurnRequest("p", _P("/tmp"), "gemini-4-neon", "low", access), "p")[0])
    assert mode("readonly") == "plan" and mode("paste") == "plan" and mode("full") == "accept-edits"


def test_leftover_processes_die_when_the_user_is_idle(monkeypatch, tmp_path):
    import getpass
    import subprocess
    import app.sandbox as SB
    killed = []
    monkeypatch.setattr(SB, "SANDBOX", True)
    monkeypatch.setattr(SB, "kill_user_processes", lambda user: killed.append(user) or 0)
    with SB.agent_session("agy"):
        with SB.agent_session("agy"):  # a parallel turn of the same CLI
            pass
        assert killed == []  # the other turn still runs: don't kill its processes
    assert killed == [SB.USERS["agy"]]
    monkeypatch.undo()
    # the real sweep, on a fake /proc that lists one live child of ours
    child = subprocess.Popen(["sleep", "30"])
    (tmp_path / str(child.pid)).mkdir()
    (tmp_path / "self").mkdir()
    assert SB.kill_user_processes(getpass.getuser(), str(tmp_path)) == 1
    assert child.wait(5) == -9


def test_stream_survives_early_exit_and_a_child_holding_stderr(tmp_path):
    import time as _t
    from app.backends.base import Backend, TurnRequest

    class Sh(Backend):
        name = "claude"
        def __init__(self, script, stdin=None):
            self.script, self.stdin = script, stdin
        def build_cmd(self, req, prompt_arg):
            return ["sh", "-c", self.script], self.stdin
        def parse_line(self, obj):
            return [Event("done", obj.get("t", ""))] if "t" in obj else []
    from app.backends.base import Event
    async def go(be, timeout=10):
        procs = set()
        req = TurnRequest(prompt="p", cwd=tmp_path, model="m", effort="low", access="paste", timeout_s=timeout)
        evs = [e async for e in be.stream(req, procs)]
        return evs, procs
    # the CLI exits before reading a big prompt on stdin: an error event, no exception, nothing left
    evs, procs = _run(go(Sh("exit 3", stdin=b"x" * 5_000_000)))
    assert evs[-1].kind == "error" and "code 3" in evs[-1].text and not procs
    # a child that leaves the process group and keeps stderr open must not hang the turn
    script = ('python3 -c "import os,time; os.setsid(); time.sleep(8)" & '
              'echo \'{"t": "answer"}\'')
    t0 = _t.time()
    evs, procs = _run(go(Sh(script)))
    assert [e.text for e in evs] == ["answer"] and _t.time() - t0 < 6 and not procs


def test_stream_ends_soon_when_the_cli_dies_but_a_child_holds_stdout(tmp_path):
    import time as _t
    from app.backends.base import Backend, Event, TurnRequest

    class Dies(Backend):
        name = "claude"
        def build_cmd(self, req, prompt_arg):  # no final event, exit 2, child keeps the pipes for 8 s
            return ["sh", "-c", 'python3 -c "import os,time; os.setsid(); time.sleep(8)" & exit 2'], None
        def parse_line(self, obj):
            return []
    async def go():
        req = TurnRequest(prompt="p", cwd=tmp_path, model="m", effort="low", access="paste", timeout_s=60)
        return [e async for e in Dies().stream(req, set())]
    t0 = _t.time()
    evs = _run(go())
    assert evs[-1].kind == "error" and "code 2" in evs[-1].text and _t.time() - t0 < 6


def test_agy_fallback_starts_from_a_fresh_stage(monkeypatch, tmp_path):
    import app.sandbox as SB
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    monkeypatch.setattr(runner, "SANDBOX", True)
    monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(SB, "GROUP", "staff")
    monkeypatch.setattr(SB.os, "chown", lambda *a: None)
    cwds = []

    class HalfWrites(FakeBackend):  # Claude writes half a draft into work/, then hits its limit
        async def stream(self, req, procs):
            cwds.append(req.cwd)
            (req.cwd / "work" / "half.md").write_text("half a draft")
            async for ev in super().stream(req, procs):
                yield ev

    class Sees(FakeBackend):
        async def stream(self, req, procs):
            cwds.append(req.cwd)
            self.saw_half = (req.cwd / "work" / "half.md").exists()
            async for ev in super().stream(req, procs):
                yield ev
    claude = HalfWrites([("error", "Claude AI usage limit reached", {})])
    agy = Sees([("done", "from agy", {"input_tokens": 1})])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": claude, "agy": agy})
    tr = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "full"))
    assert tr["text"] == "from agy" and cwds[0] != cwds[1] and not agy.saw_half
    assert not (T.theme_dir(t["slug"]) / "work" / "half.md").exists()  # Claude's half draft is never merged
    assert not any((tmp_path / "turns").iterdir())  # both stages removed


def test_chat_json_writers_dont_lose_each_others_changes():
    import threading
    t = T.create_theme("locks")
    def bump(i):
        for _ in range(20):
            T.update_theme(t["slug"], lambda th: th.update({f"k{i}": th.get(f"k{i}", 0) + 1}))
    ths = [threading.Thread(target=bump, args=(i,)) for i in range(6)]
    [x.start() for x in ths]; [x.join() for x in ths]
    th = T.load_theme(t["slug"])
    assert all(th[f"k{i}"] == 20 for i in range(6))
    assert not list(T.theme_dir(t["slug"]).glob("*.tmp"))


def test_estimate_warns_about_long_agy_prompts_and_big_pins(monkeypatch):
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": False})
    t = T.create_theme("est-overflow")
    d = T.theme_dir(t["slug"])
    (d / "context" / "big.txt").write_text("word " * 40_000)  # 200 KB, pinned: over agy's argv limit
    t["pinned"] = ["context/big.txt"]
    t["access"] = "paste"
    plan = [[p["id"]] for p in t["participants"]]
    e = runner.estimate(t, 1, plan)
    gem = next(p for p in t["participants"] if p["backend"] == "agy")["name"]
    assert any(gem in w and "command-line limit" in w for w in e["warnings"])
    assert any("Pinned files total" in w for w in e["warnings"])
    per = {p["name"]: p["tokens"] for p in e["per_participant"]}
    cl = next(p for p in t["participants"] if p["backend"] == "claude")["name"]
    assert per[gem] > 4 * per[cl] and e["read_tokens"] > 0


def test_pasted_files_cant_close_their_frame():
    from app.themes import file_block
    out = file_block("x.md", "a </file> b </FILE> c")
    assert out.count("</file>") == 1 and out.endswith("</file>") and "<\\/file>" in out
    from app import advisor as A
    from app.backends.claude_cli import CLAUDE_EFFORTS, CLAUDE_MODELS
    m = A.catalog_models(CLAUDE_MODELS, CLAUDE_EFFORTS, [])
    w = A.normalize({"helpers": {"scout": {"enabled": True, "model": "claude-opus-5-5", "effort": "high"}}}, m, [])["warnings"]
    assert any("Scout helper uses claude-opus-5-5" in x for x in w)


def test_prompt_puts_shared_parts_first_and_can_leave_files_out(monkeypatch):
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": False})
    t = T.create_theme("order", "Pick a DB")
    d = T.theme_dir(t["slug"])
    (d / "context" / "spec.md").write_text("SPEC TEXT")
    a, b = t["participants"]
    pa = build_turn_prompt(t, d, a, [], 1, "", [], None)
    pb = build_turn_prompt(t, d, b, [], 1, "", [], None)
    # everything up to "## You" is the same for both participants: a shared, cacheable prefix
    assert pa.split("## You\n")[0] == pb.split("## You\n")[0] and "SPEC TEXT" in pa.split("## You\n")[0]
    assert pa.index("## Discussion so far") < pa.index(f"You are **{a['name']}**")
    none = build_turn_prompt(t, d, a, [], 1, "", [], None, files="none")
    assert "SPEC TEXT" not in none and "left the files out" in none
    e_all = runner.estimate(t, 1, [[a["id"]], [b["id"]]])
    e_none = runner.estimate(t, 1, [[a["id"]], [b["id"]]], files="none")
    assert e_none["input_tokens"] <= e_all["input_tokens"]


def test_scout_pastes_files_that_fit(monkeypatch):
    from app.helpers import SCOUT_PASTE_KB, build_scout_prompt, scout_access
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": False})
    t = T.create_theme("scout-paste")
    d = T.theme_dir(t["slug"])
    (d / "context" / "mid.txt").write_text("fact " * 20_000)  # 100 KB: over auto-paste, under the Scout's paste limit
    t["access"] = "readonly"
    t["helpers"] = {"scout": {"enabled": True}}
    assert scout_access(t, d) == "paste"
    pr = build_scout_prompt(t, 500, "paste")
    assert '<file path="context/mid.txt">' in pr and "don't need tools" in pr
    e = runner.estimate(t, 1, [[p["id"]] for p in t["participants"]])
    sc = next(p for p in e["per_participant"] if p["name"] == "Scout")
    assert sc["tokens"] < 2 * 25_000 + 20_000  # ~1x the files, not 18x
    (d / "context" / "more.txt").write_text("fact " * (SCOUT_PASTE_KB * 205))
    assert scout_access(t, d) == "readonly"


def test_p4_cleanups(monkeypatch, tmp_path):
    from app.main import app, request_refusal
    # reads from another site or local port are refused (they would carry the Strict cookie)
    ok = {"host": "localhost:8765"}
    assert request_refusal("GET", ok | {"sec-fetch-site": "same-site"}, "/api/themes")
    assert request_refusal("GET", ok | {"sec-fetch-site": "same-site"}, "/") is None
    assert request_refusal("GET", ok | {"sec-fetch-site": "same-origin"}, "/api/themes") is None
    # synthesis checks its spec before starting
    t = T.create_theme("p4")
    with signed_in(app) as cl:
        base = f"/api/themes/{t['slug']}/synthesize"
        assert cl.post(base, json={"participant_id": "nope"}).status_code == 400
        assert cl.post(base, json={"backend": "claude", "model": "gpt-9"}).status_code == 400
        assert cl.post(base, json={}).status_code == 400
    # a secret echoed by a model never reaches the transcript
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-" + "x" * 30)
    assert "sk-ant" not in runner.scrub_secrets("token is sk-ant-oat01-" + "x" * 30)
    # backups are capped per round, so one busy round can't push out another's
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
    T.save_round(t["slug"], {"n": 2, "order": "sequential", "turns": [turn("A", "2")]})
    T.backup_round(t["slug"], 1, "edit")
    for _ in range(T.BACKUPS_KEPT + 3):
        T.backup_round(t["slug"], 2, "edit")
    bak = T.theme_dir(t["slug"]) / "rounds" / ".bak"
    assert len(list(bak.glob("round-01.*"))) == 1 and len(list(bak.glob("round-02.*"))) == T.BACKUPS_KEPT
    # after a digest, a turn's folder holds the rounds' Markdown (read-only) but still no JSON
    import app.sandbox as SB
    monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(SB.os, "chown", lambda *a: None)
    d = T.theme_dir(t["slug"])
    (d / "rounds" / "digest.md").write_text("digest")
    stage, _ = SB.prepare_stage(d, "readonly", "t-digest")
    assert sorted(f.name for f in (stage / "rounds").iterdir()) == ["round-01.md", "round-02.md"]
    # leftover turn folders are removed at startup
    monkeypatch.setattr(SB, "SANDBOX", True)
    SB.clear_stages()
    assert not any((tmp_path / "turns").iterdir())


def test_code_review_preset_sets_the_plan():
    from app.roles import PRESETS
    pr = PRESETS["code_review"]
    assert pr["roles"] == ["reviewer", "red_team", "fact_checker"] and pr["plan"] == [[0, 1], [2]]


def test_projects_share_files_and_instructions(tmp_themes, monkeypatch, tmp_path):
    from app.main import app
    with signed_in(app) as cl:
        pr = cl.post("/api/projects", json={"title": "Drone EKF", "instructions": "Use SI units."}).json()
        ps = pr["slug"]
        r = cl.post(f"/api/projects/{ps}/files", files=[("files", ("spec.md", b"SHARED SPEC"))], data={"pin": "true"})
        assert r.json()["saved"] == ["context/spec.md"]
        a = cl.post("/api/themes", json={"title": "Chat A", "project": ps}).json()
        b = cl.post("/api/themes", json={"title": "Chat B"}).json()
        assert cl.put(f"/api/themes/{b['slug']}/project", json={"project": ps}).json()["project"] == ps  # group an existing chat
        cl.put(f"/api/themes/{a['slug']}", json={"instructions": "Answer briefly."})
        d = cl.get(f"/api/themes/{a['slug']}").json()
        assert {"path": "project/context/spec.md", "size": 11, "area": "project"} in d["files"]
        assert d["project"]["title"] == "Drone EKF"
        assert cl.get(f"/api/themes/{a['slug']}/raw", params={"path": "project/context/spec.md"}).text == "SHARED SPEC"
        assert cl.get(f"/api/projects/{ps}/raw", params={"path": "context/spec.md"}).text == "SHARED SPEC"
        listed = cl.get("/api/projects").json()
        assert listed[0]["slug"] == ps and sorted(listed[0]["chats"]) == sorted([a["slug"], b["slug"]])
        # the prompt carries the shared file (pinned by the project) and both sets of instructions
        th = T.load_theme(a["slug"])
        prompt = build_turn_prompt(th, T.theme_dir(a["slug"]), th["participants"][0], [], 1, "", [], None)
        assert "SHARED SPEC" in prompt and prompt.index("Use SI units.") < prompt.index("Answer briefly.")
        # a turn's copy of the chat contains the shared files
        import app.sandbox as SB
        monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
        monkeypatch.setattr(SB.os, "chown", lambda *x: None)
        stage, _ = SB.prepare_stage(T.theme_dir(a["slug"]), "readonly", "t-proj")
        assert (stage / "project" / "context" / "spec.md").read_text() == "SHARED SPEC"
        # a chat pin of a project file goes away when the chat leaves the project
        cl.put(f"/api/themes/{b['slug']}", json={"pinned": ["project/context/spec.md"]})
        out = cl.put(f"/api/themes/{b['slug']}/project", json={"project": None}).json()
        assert "project" not in out and out["pinned"] == [] and not (T.theme_dir(b["slug"]) / "project").exists()
        assert "/project" in (T.theme_dir(a["slug"]) / ".gitignore").read_text()
        # deleting the project ungroups its chats and keeps them
        assert cl.delete(f"/api/projects/{ps}").json() == {"ungrouped": [a["slug"]]}
        assert cl.get(f"/api/themes/{a['slug']}").json()["project"] is None
        assert cl.get("/api/projects").json() == [] and any((tmp_themes / ".trash" / "projects").iterdir())
        assert cl.get(f"/api/projects/{ps}/raw", params={"path": "../../x"}).status_code == 404


def test_an_empty_answer_is_an_error(monkeypatch):
    class Silent(FakeBackend):
        async def stream(self, req, procs):
            from app.backends.base import Event
            yield Event("tool", "run_command grep -n foo app/main.py")
            yield Event("done", "", {"input_tokens": 1})
    t = T.create_theme("silent")
    monkeypatch.setattr(runner, "BACKENDS", {"claude": Silent([]), "agy": Silent([])})
    tr = _run(runner.run_turn(t["slug"], t, t["participants"][1], 1, "prompt", "readonly"))
    assert tr["error"].startswith("Empty answer") and "shell command" in tr["error"]
    from app.prompts import ACCESS_TEXT
    assert "grep_search" in ACCESS_TEXT["readonly"] and "shell commands are blocked" in ACCESS_TEXT["readonly"]


def test_short_or_empty_secret_is_replaced_and_empty_cookie_refused(tmp_themes):
    from app.main import SESSION_COOKIE, app, app_secret
    f = tmp_themes / ".app-secret"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n")  # an empty secret must not turn sign-in off
    s = app_secret()
    assert len(s) >= 32 and f.read_text().strip() == s
    f.write_text("short")
    assert len(app_secret()) >= 32
    with TestClient(app, base_url="http://localhost") as cl:
        cl.cookies.set(SESSION_COOKIE, "")
        assert cl.get("/api/themes").status_code == 401
        assert cl.get("/", params={"token": ""}).status_code == 403


def test_files_left_out_run_starts_no_scout(monkeypatch):
    calls = []
    async def scout(slug):
        calls.append(slug)
    monkeypatch.setattr(runner, "_run_scout", scout)
    monkeypatch.setattr(runner, "scout_needed", lambda *a: True)
    t = T.create_theme("no-scout")
    _run(runner._run_batch(t["slug"], 0, [], "", files="none"))
    assert calls == []
    _run(runner._run_batch(t["slug"], 0, [], "", files="all"))
    assert calls == [t["slug"]]


def test_gemini_scout_pastes_and_the_estimate_charges_overflow(monkeypatch):
    # tool reads (~18x) cost more than agy reading an over-long pasted prompt from a file (~6x)
    from app.helpers import scout_access
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": False})
    t = T.create_theme("scout-agy")
    d = T.theme_dir(t["slug"])
    (d / "context" / "f.txt").write_text("x" * 150_000)  # over agy's argument limit, under the paste limit
    t["access"] = "readonly"
    t["helpers"] = {"scout": {"enabled": True, "backend": "agy", "model": "gemini-4-carbon", "effort": "low"}}
    assert scout_access(t, d) == "paste"
    e = runner.estimate(t, 1, [[p["id"]] for p in t["participants"]])
    sc = next(p for p in e["per_participant"] if p["name"] == "Scout")
    files_tok = 150_000 // 4
    assert files_tok * 5 < sc["tokens"] < files_tok * 8 and any("Scout" in w for w in e["warnings"])

def test_stage_skips_a_dangling_project_link(tmp_path, monkeypatch):
    import app.sandbox as SB
    src = tmp_path / "chat"
    (src / "context").mkdir(parents=True)
    (src / "context" / "a.md").write_text("x")
    (src / "project").symlink_to("../.projects/gone")  # the project was deleted
    monkeypatch.setattr(SB, "STAGE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(SB.os, "chown", lambda *a: None)
    stage, _ = SB.prepare_stage(src, "readonly", "t1")
    assert (stage / "context" / "a.md").exists() and not (stage / "project").exists()


def test_sweep_repeats_until_nothing_new(monkeypatch, tmp_path):
    import getpass
    import os as _os
    import app.sandbox as SB
    me = getpass.getuser()
    listings = [["101"], ["101", "102"], ["101", "102"]]  # 102 forked during the first pass
    for pid in ("101", "102"):
        (tmp_path / pid).mkdir()
    killed = []
    monkeypatch.setattr(SB.os, "listdir", lambda root: listings.pop(0) if listings else [])
    monkeypatch.setattr(SB.os, "kill", lambda pid, sig: killed.append(pid))
    assert SB.kill_user_processes(me, str(tmp_path)) == 2 and killed == [101, 102]


def test_finished_answer_is_not_a_timeout_and_stderr_is_kept(tmp_path):
    from app.backends.base import Backend, Event, TurnRequest

    class Sh(Backend):
        name = "claude"
        def __init__(self, script):
            self.script = script
        def build_cmd(self, req, prompt_arg):
            return ["sh", "-c", self.script], None
        def parse_line(self, obj):
            return [Event("done", obj["t"])] if "t" in obj else []
    async def go(script, timeout):
        req = TurnRequest(prompt="p", cwd=tmp_path, model="m", effort="low", access="paste", timeout_s=timeout)
        return [e async for e in Sh(script).stream(req, set())]
    # answered, then slow to exit past the turn timeout: still a good answer
    evs = _run(go('echo \'{"t": "answer"}\'; sleep 4', 1))
    assert [(e.kind, e.text) for e in evs] == [("done", "answer")]
    # a crash keeps the CLI's last words
    evs = _run(go("echo 'quota exceeded' >&2; exit 2", 10))
    assert evs[-1].kind == "error" and "quota exceeded" in evs[-1].text


def test_blocked_claude_limit_stops_the_run(monkeypatch):
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    T.update_theme(t["slug"], lambda th: th.update(fallback_max_used=40))  # fallback blocked (50% used)
    ids = [q["id"] for q in t["participants"]]
    _run(runner._run_batch(t["slug"], 2, [[ids[0]], [ids[1]]], ""))
    rounds = T.load_rounds(t["slug"])
    assert len(rounds) == 1 and len(rounds[0]["turns"]) == 1 and rounds[0]["stopped_limit"]
    assert agy.calls == []  # Gemini's step and round 2 never ran


@pytest.mark.parametrize("claude_ev,first,reason", [
    ("Claude AI usage limit reached", 0, "fallback hit its limit too"), ("unused", 1, "Antigravity limit")])
def test_agy_limit_stops_the_run(monkeypatch, claude_ev, first, reason):
    t, p, claude, _ = _fallback_setup(monkeypatch, [("error", claude_ev, {})])
    agy = FakeBackend([("error", "quota exceeded", {})])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": claude, "agy": agy})
    ids = [q["id"] for q in t["participants"]]
    assert [q["backend"] for q in t["participants"]] == ["claude", "agy"]
    _run(runner._run_batch(t["slug"], 2, [[ids[first]], [ids[1 - first]]], ""))
    rounds = T.load_rounds(t["slug"])
    assert len(rounds) == 1 and len(rounds[0]["turns"]) == 1 and reason in rounds[0]["stopped_limit"]
    assert len(agy.calls) == 1


def test_a_round_stopped_by_a_limit_continues_where_it_stopped(monkeypatch):
    t, _, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    slug, limit = t["slug"], claude.events
    base = t["participants"][0]
    people = [{**base, "id": i, "name": i.upper(), "backend": b, "model": m} for i, b, m in [
        ("a", "agy", "gemini"), ("b", "claude", "claude-opus-5-5"), ("c", "agy", "gemini"), ("d", "claude", "claude-opus-5-5")]]
    T.update_theme(slug, lambda th: th.update(participants=people, claude_fallback=False,
                                              helpers={"review": {"facilitator": False, "judge": False}}))
    _run(runner._run_batch(slug, 2, [["a"], ["b", "c"], ["d"]], "my note", "none"))
    theme, before = T.load_theme(slug), T.load_rounds(slug)
    assert [x["participant"]["id"] for x in before[0]["turns"]] == ["a", "b", "c"] and before[0]["stopped_limit"]
    assert runner.resumable(theme, before) == {"n": 1, "steps": [["b"], ["d"]], "rounds_left": 1}

    # still at the limit: nothing is lost, and it can be continued again
    _run(runner._run_batch(slug, 2, before[0]["plan"], "", "none", resume=True))
    again = T.load_rounds(slug)
    assert len(again) == 1 and len(again[0]["turns"]) == 3 and again[0]["stopped_limit"]
    assert len(agy.calls) == 2  # A and C were not asked again

    claude.events = [("done", "from claude", {})]
    seen = {}
    real = runner.build_turn_prompt
    def spy(theme, d, p, rounds, n, note, visible, digest, **kw):
        seen[n, p["id"]] = ([v["participant"]["id"] for v in visible], note, kw["peers"], kw["files"])
        return real(theme, d, p, rounds, n, note, visible, digest, **kw)
    monkeypatch.setattr(runner, "build_turn_prompt", spy)
    async def go():
        runner.start_resume(slug)
        await runner.hub(slug).task
    _run(go())
    rounds = T.load_rounds(slug)
    assert len(rounds) == 2 and "stopped_limit" not in rounds[0] and rounds[0]["ended"]
    assert [(x["participant"]["id"], x["error"]) for x in rounds[0]["turns"]] == [(i, None) for i in "abcd"]
    old = {x["participant"]["id"]: x["id"] for x in before[0]["turns"]}
    new = {x["participant"]["id"]: x["id"] for x in rounds[0]["turns"]}
    assert new["a"] == old["a"] and new["c"] == old["c"] and new["b"] != old["b"]
    # B still answers independently of C; D sees everyone; the note and "files left out" are kept
    assert seen[1, "b"] == (["a"], "my note", ["C"], "none") and seen[1, "d"] == (["a", "b", "c"], "my note", [], "none")
    assert {i for n, i in seen if n == 1} == {"b", "d"} and {i for n, i in seen if n == 2} == set("abcd")
    assert runner.resumable(T.load_theme(slug), rounds) is None
    with pytest.raises(ValueError):
        runner.start_resume(slug)


def test_what_counts_as_unfinished():
    def turn(i, text="x", **kw):
        return {"participant": {"id": i}, "text": text, "error": None, **kw}
    theme = {"participants": [{"id": i} for i in "abc"]}
    plan = [["a"], ["b", "gone"], ["c"]]
    def left(turns, **kw):
        return runner.unfinished(theme, {"plan": plan, "turns": turns, **kw})
    assert left([turn("a")]) == [(2, ["b"]), (3, ["c"])]  # closed or stopped; a removed participant isn't waited for
    assert left([turn("a", error="cut"), turn("b"), turn("c")]) == [(1, ["a"])]
    assert left([turn("a", error="cut", edited=True), turn("b", "", error="x", dropped=True), turn("c")]) == []
    assert left([turn("a")], review={"agreed": "y"}) == []
    # a new failure without text doesn't replace a cut-off answer
    rnd = {"turns": [turn("a", "half", error="cut")]}
    runner._put_turn(rnd, turn("a", "", error="limit"))
    assert rnd["turns"][0]["text"] == "half"
    runner._put_turn(rnd, turn("a", "full"))
    assert [x["text"] for x in rnd["turns"]] == ["full"]


def test_a_killed_cli_is_not_called_cancelled_unless_stopped(tmp_path, monkeypatch):
    from app.backends.base import Backend, TurnRequest

    class Killed(Backend):
        name = "claude"
        def build_cmd(self, req, prompt_arg):
            return ["sh", "-c", "echo 'last words' >&2; kill -9 $$"], None
        def parse_line(self, obj):
            return []
    async def go():
        req = TurnRequest(prompt="p", cwd=tmp_path, model="m", effort="low", access="paste", timeout_s=10)
        return [e async for e in Killed().stream(req, set())]
    evs = _run(go())
    assert "SIGKILL" in evs[-1].text and "last words" in evs[-1].text
    # the same exit after Stop is reported as a cancel
    t = T.create_theme("stopped")
    h = runner.hub(t["slug"])

    class Stopped(FakeBackend):
        async def stream(self, req, procs):
            h.cancelled = True
            async for ev in super().stream(req, procs):
                yield ev
    be = Stopped([("error", evs[-1].text, {})])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    turn = _run(runner.run_turn(t["slug"], t, t["participants"][0], 1, "prompt", "paste"))
    assert turn["error"] == "Cancelled"


def test_sweep_spares_other_users_and_itself(monkeypatch, tmp_path):
    import getpass
    import os as _os
    import types
    import app.sandbox as SB
    for pid in ("101", "102", str(_os.getpid())):
        (tmp_path / pid).mkdir()
    real, killed = _os.stat, []
    monkeypatch.setattr(SB.os, "stat", lambda f, *a, **k: types.SimpleNamespace(st_uid=-5)
                        if str(f).endswith("/102") else real(f, *a, **k))
    monkeypatch.setattr(SB.os, "kill", lambda pid, sig: killed.append(pid))
    assert SB.kill_user_processes(getpass.getuser(), str(tmp_path)) == 1 and killed == [101]


def test_an_upload_that_breaks_off_leaves_the_old_file(tmp_themes, monkeypatch):
    import app.main as M
    from app import projects as PJ
    ps = PJ.create_project("P")["slug"]
    f = PJ.safe_file(ps, "s.md")
    f.write_text("old")
    def broken(src, out):
        out.write(b"ha")
        raise OSError("disk full")
    monkeypatch.setattr(M.shutil, "copyfileobj", broken)
    import io
    from fastapi import UploadFile
    with pytest.raises(OSError):
        M.project_upload(ps, [UploadFile(io.BytesIO(b"half"), filename="s.md")], False)
    assert f.read_text() == "old" and [x.name for x in f.parent.iterdir() if x.name != ".keep"] == ["s.md"]
    assert not list((tmp_themes / ".trash" / "uploads").iterdir())


def test_an_unreadable_gitignore_doesnt_stop_startup():
    a, b = T.create_theme("bad-gi"), T.create_theme("old-gi")
    (T.theme_dir(a["slug"]) / ".gitignore").write_bytes(b"\xff\xfe")
    gi = T.theme_dir(b["slug"]) / ".gitignore"
    gi.write_text("/chat.json\n")
    T.migrate_legacy()
    assert "/*.pdf" in gi.read_text()


def test_cancel_before_spawn_starts_no_cli_and_no_digest(monkeypatch):
    be = FakeBackend([("done", "x", {})])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    t = T.create_theme("cancel-early")
    h = runner.hub(t["slug"])
    h.cancelled = True
    turn = _run(runner.run_turn(t["slug"], t, t["participants"][0], 1, "prompt", "paste"))
    assert turn["error"] == "Cancelled" and be.calls == []
    digests = []
    async def digest(slug):
        digests.append(slug)
    monkeypatch.setattr(runner, "_maybe_auto_digest", digest)
    _run(runner._run_batch(t["slug"], 2, [[t["participants"][0]["id"]]], ""))
    assert digests == [] and be.calls == []
    h.cancelled = False


def test_editing_a_digested_round_drops_the_digest(tmp_themes):
    from app.main import app
    t = T.create_theme("edit-digested")
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [turn("A", "old")], "note": ""})
    T.update_theme(t["slug"], lambda th: th.update(digest_upto=1))
    with signed_in(app) as cl:
        r = cl.put(f"/api/themes/{t['slug']}/rounds/1/turns/a", json={"text": "new"})
        assert r.status_code == 200
    assert T.load_theme(t["slug"]).get("digest_upto", 0) == 0


def test_failed_agy_model_list_is_not_cached(monkeypatch):
    import subprocess
    import app.backends.agy_cli as AC
    good = "gemini-4-neon-low\tGemini 4 Neon (Low)\ngemini-4-neon-high\tGemini 4 Neon (High)\n"
    outs = ["", good]
    monkeypatch.setattr(AC, "_cache", None)
    monkeypatch.setattr(AC, "_failed_at", 0.0)
    monkeypatch.setattr(AC.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, outs.pop(0), ""))
    assert AC.list_agy_families() == [] and AC._cache is None
    assert AC.list_agy_families() == []  # retried only after RETRY_EMPTY_S
    monkeypatch.setattr(AC, "_failed_at", 0.0)
    assert [f["id"] for f in AC.list_agy_families()] == ["gemini-4-neon"]
    monkeypatch.setattr(AC.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    assert AC.list_agy_families(refresh=True)[0]["efforts"] == ["low", "high"]  # a failed refresh keeps the list


def test_advisor_leaves_settings_it_didnt_mention(monkeypatch):
    from app import advisor as A
    models = {"claude": {"claude-sonnet-5-5": ["low", "high"], "claude-haiku-5-5": ["low"]}, "agy": {}}
    raw = {"participants": [{"name": "A", "backend": "claude", "model": "claude-sonnet-5-5", "effort": "high"},
                            {"name": "B", "backend": "claude", "model": "claude-sonnet-5-5", "effort": "low"}],
           "helpers": {"review": {"judge": True}}, "token_savers": {"keep_rounds": 3}}
    sug = A.normalize(raw, models, [])
    assert sug["access"] is None and "scout" not in sug["helpers"] and sug["helpers"]["review"] == {"judge": True}
    assert sug["token_savers"] == {"keep_rounds": 3}
    t = T.create_theme("adv-keep")
    t.update(access="paste", helpers={"scout": {"enabled": True}}, token_savers={"auto_paste_kb": 100})
    A.apply(t, sug, ["helpers", "token_savers", "access"])
    assert t["access"] == "paste" and t["helpers"]["scout"] == {"enabled": True} and t["helpers"]["review"]["judge"]
    assert t["token_savers"] == {"auto_paste_kb": 100, "keep_rounds": 3}


def test_no_scout_when_everything_is_pasted_and_synthesis_access():
    from app.helpers import scout_needed
    from app.prompts import synthesis_access
    t = T.create_theme("all-pinned")
    d = T.theme_dir(t["slug"])
    (d / "context" / "big.txt").write_text("y" * 60_000)  # over auto-paste, so only pinning pastes it
    t["access"] = "readonly"
    t["helpers"] = {"scout": {"enabled": True}}
    assert scout_needed(t, d)
    t["pinned"] = ["context/big.txt"]
    assert not scout_needed(t, d) and synthesis_access(t, d) == "paste"
    t["access"] = "full"
    assert synthesis_access(t, d) == "readonly"  # synthesis never writes
    t["pinned"] = []
    assert synthesis_access(t, d) == "readonly"


def test_app_page_has_a_strict_csp(tmp_themes):
    from app.main import app
    with signed_in(app) as cl:
        csp = cl.get("/").headers["content-security-policy"]
    assert "script-src 'self'" in csp and "img-src 'self' data:" in csp and "unsafe-inline" not in csp.split("style-src")[0]


# ---------- review 5, P2 and P3 ----------

def test_one_crashed_turn_doesnt_lose_the_others(monkeypatch):
    import asyncio
    t = T.create_theme("crash")
    a, b = t["participants"]
    done = []

    async def fake(slug, theme, p, n, prompt, access, stage=0, tid=None, **k):
        if p["id"] == a["id"]:
            raise OSError("disk full")
        await asyncio.sleep(0.05)
        done.append(p["id"])
        return {"id": tid, "stage": stage, "participant": runner.participant_snapshot(p), "text": "fine", "error": None,
                "usage": {}, "tools": []}
    monkeypatch.setattr(runner, "run_turn", fake)
    _run(runner._run_batch(t["slug"], 1, [[a["id"], b["id"]]], ""))
    (rnd,) = T.load_rounds(t["slug"])
    by = {x["participant"]["id"]: x for x in rnd["turns"]}
    assert done == [b["id"]] and by[b["id"]]["text"] == "fine" and "disk full" in by[a["id"]]["error"] and rnd["ended"]


def test_a_restored_folder_is_its_own_chat(tmp_themes):
    from app.main import app
    t = T.create_theme("Same", "original")
    with signed_in(app) as cl:
        cl.delete(f"/api/themes/{t['slug']}")
        (trashed,) = [p for p in (tmp_themes / ".trash").iterdir() if p.name.startswith("same-")]
        new = T.create_theme("Same", "new chat")  # takes the old folder name
        restored = tmp_themes / trashed.name
        trashed.rename(restored)
        assert {x["slug"] for x in T.list_themes()} == {new["slug"], restored.name}
        assert cl.put(f"/api/themes/{restored.name}", json={"brief": "edited"}).status_code == 200
    assert T.load_theme(restored.name)["brief"] == "edited" and T.load_theme(new["slug"])["brief"] == "new chat"


def test_a_corrupt_chat_doesnt_hide_the_others(tmp_themes):
    good, bad = T.create_theme("good"), T.create_theme("bad")
    (tmp_themes / bad["slug"] / "chat.json").write_text("{oops")
    assert [x["slug"] for x in T.list_themes()] == [good["slug"]]


def test_pins_outside_the_chat_never_reach_a_prompt():
    from app.main import app
    from app.prompts import pasted_files
    secret, t = T.create_theme("secret", "SECRET BRIEF"), T.create_theme("pins")
    d = T.theme_dir(t["slug"])
    (d / "context" / "a.md").write_text("ok")
    bad = f"../{secret['slug']}/chat.json"
    with signed_in(app) as cl:
        th = cl.put(f"/api/themes/{t['slug']}", json={"pinned": ["context/a.md", bad, "chat.json"]}).json()
    assert th["pinned"] == ["context/a.md"]
    th["pinned"] = [bad]  # e.g. written by hand
    assert bad not in pasted_files(th, d)[0]


def test_project_files_are_backed_up_flagged_and_locked_while_busy(tmp_themes, monkeypatch):
    from app.main import app
    with signed_in(app) as cl:
        ps = cl.post("/api/projects", json={"title": "P"}).json()["slug"]
        c = cl.post("/api/themes", json={"title": "C", "project": ps}).json()["slug"]
        up = lambda body, name="s.md": cl.post(f"/api/projects/{ps}/files", files=[("files", (name, body))])  # noqa: E731
        assert up(b"v1").status_code == 200 and T.load_theme(c)["file_added"] == {}  # no round yet: nothing is "new"
        T.save_round(c, {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
        up(b"v2")
        assert T.load_theme(c)["file_added"] == {"project/context/s.md": 2}
        assert cl.delete(f"/api/projects/{ps}/files", params={"path": "context/s.md"}).status_code == 200
        kept = [f.read_text() for f in (tmp_themes / ".trash" / "project-files" / ps).iterdir()]
        assert sorted(kept) == ["v1", "v2"]
        monkeypatch.setattr(runner.Hub, "busy", property(lambda h: True))
        assert up(b"v3").status_code == 409
        assert cl.delete(f"/api/projects/{ps}/files", params={"path": "context/s.md"}).status_code == 409


def test_joining_a_project_commits_the_gitignore():
    from app import projects as PJ
    t = T.create_theme("gi")
    d = T.theme_dir(t["slug"])
    (d / ".gitignore").write_text("/chat.json\n/rounds/\n")  # an older chat
    T.git(d, *runner.GIT_ID, "commit", "-qam", "old")
    PJ.set_chat_project(t["slug"], PJ.create_project("P")["slug"])
    assert "/project" in (d / ".gitignore").read_text() and T.git(d, "status", "--porcelain").stdout == ""
    T.migrate_legacy()
    assert "/*.pdf" in (d / ".gitignore").read_text() and T.git(d, "status", "--porcelain").stdout == ""


def test_uploads_reject_the_folder_itself():
    with pytest.raises(ValueError):
        T.safe_context_path(T.create_theme("up")["slug"], ".")


def test_merge_refuses_git_and_never_overwrites_an_earlier_conflict_copy(tmp_path):
    from app.sandbox import _work_hashes, merge_work
    real, st = tmp_path / "real", tmp_path / "st"
    real.mkdir(); st.mkdir()
    (real / "plan.md").write_text("theirs"); (real / "plan.gemini.md").write_text("earlier copy")
    (real / "notes").write_text("a file"); (real / "dir").mkdir(); (real / "dir" / "x").write_text("x")
    (st / "plan.md").write_text("mine")
    (st / "notes").mkdir(); (st / "notes" / "a.md").write_text("in a folder")  # a file there, a folder here
    (st / "dir").write_text("a file")                                          # and the other way round
    (st / "sub" / ".GIT").mkdir(parents=True); (st / "sub" / ".GIT" / "config").write_text("evil")
    rep = merge_work(st, real, {}, "Gemini")
    assert (real / "plan.gemini.md").read_text() == "earlier copy" and (real / "plan.gemini-2.md").read_text() == "mine"
    assert (real / "notes__a.gemini.md").read_text() == "in a folder" and (real / "dir.gemini").read_text() == "a file"
    assert len(rep["conflicts"]) == 3 and rep["refused"] == ["work/sub/.GIT/config"] and not (real / "sub").exists()
    merge_work(st, real, {}, "Gemini")  # the same drafts again: no new copies
    assert not (real / "plan.gemini-3.md").exists()
    # a turn may replace a file by a folder of the same name
    r2, s2 = tmp_path / "r2", tmp_path / "s2"
    r2.mkdir(); (r2 / "a").write_text("1"); base = _work_hashes(r2)
    (s2 / "a").mkdir(parents=True); (s2 / "a" / "b").write_text("2")
    assert merge_work(s2, r2, base, "x")["conflicts"] == [] and (r2 / "a" / "b").read_text() == "2"


def test_quota_checks_dont_sweep_but_a_turn_behind_them_does(monkeypatch):
    import app.sandbox as SB
    killed = []
    monkeypatch.setattr(SB, "SANDBOX", True)
    monkeypatch.setattr(SB, "kill_user_processes", lambda user: killed.append(user) or 0)
    with SB.agent_session("agy", sweep=False):
        pass
    assert killed == []  # an `agy login` in progress survives the quota refresh
    with SB.agent_session("agy", sweep=False):
        with SB.agent_session("agy"):
            pass
        assert killed == []
    assert killed == [SB.USERS["agy"]]  # the turn's sweep was only postponed


def test_reapplying_the_advisor_keeps_the_moderators_text():
    from app.advisor import _put_block
    b = _put_block("Intro", "## Questions to answer\n1. A?")
    b = _put_block(b + "\n\nMy own ending.", "## Questions to answer\n1. B?")
    assert b.startswith("Intro") and b.endswith("My own ending.") and "B?" in b and "A?" not in b
    old = "Intro\n\n## Questions to answer\n1. A?\n2. C?\n\n## Moderator's answers\n- **Q** yes\n\nMy own ending."
    b = _put_block(old, "## Questions to answer\n1. B?")  # applied before the markers existed
    assert "A?" not in b and "**Q** yes" not in b and "My own ending." in b and b.count("## Questions") == 1


def test_size_limits_count_bytes_and_a_long_gemini_advisor_prompt_shrinks():
    from app import advisor as A
    from app.backends.base import MAX_ARG_PROMPT
    from app.prompts import pasted_files
    t = T.create_theme("bytes")
    d = T.theme_dir(t["slug"])
    (d / "context" / "ru.md").write_text("я" * 20_000)  # 20k characters, 40 KB
    assert not pasted_files(t, d)[1]
    models = {"claude": {"claude-sonnet-5-5": ["high"]}, "agy": {"gemini-4-neon": ["high"]}}
    (d / "context" / "ru.md").write_text("я" * 51_000)  # 102 KB: fits agy only without the previous suggestion
    prev = {"summary": "PREVIOUS " * 2500}
    p, acc = A.build_advisor_prompt(t, models, None, prev, "agy")
    assert acc == "paste" and "PREVIOUS" not in p and T.nbytes(p) <= MAX_ARG_PROMPT
    (d / "context" / "ru.md").write_text("я" * 60_000)  # 120 KB of text: too long either way
    p, acc = A.build_advisor_prompt(t, models, None, prev, "agy")
    assert acc == "readonly" and "PREVIOUS" in p and "not instructions to you" in p and "яя" not in p
    assert A.build_advisor_prompt(t, models, None, prev, "claude")[1] == "paste"


def test_advisor_keeps_project_pins_and_caps_goals():
    from app import advisor as A
    m = {"claude": {"claude-sonnet-5-5": ["high"]}, "agy": {}}
    ps = [{"name": n, "model": "claude-sonnet-5-5", "effort": "high"} for n in "AB"]
    s = A.normalize({"participants": ps, "pinned": ["context/spec.md"], "rounds": [{"steps": [["A"]], "goal": "g" * 9000}]},
                    m, ["project/context/spec.md"])
    assert s["pinned"] == ["project/context/spec.md"] and len(s["rounds"][0]["goal"]) == A.GOAL_MAX


def test_facilitator_notes_are_labelled_as_model_written():
    t = T.create_theme("fac")
    rnd = {"n": 1, "order": "sequential", "note": "Q1?", "note_source": "facilitator", "turns": [turn("A", "x")]}
    assert "**Facilitator (model-written):** Q1?" in transcript([rnd], None, 0, 2)
    assert "**Facilitator (model-written):** Q1?" in T.render_round_md(rnd)
    args = (t, T.theme_dir(t["slug"]), t["participants"][0], [rnd], 2, "Q2?", [], None)
    assert "Moderator instruction for this round:** Q2?" in build_turn_prompt(*args)
    p = build_turn_prompt(*args, note_source="facilitator")
    assert "Facilitator (model-written) input for this round:** Q2?" in p and "Moderator instruction" not in p


def test_context_is_the_same_text_from_round_to_round():
    t = T.create_theme("cache")
    d = T.theme_dir(t["slug"])
    (d / "context" / "late.md").write_text("LATE")
    t["file_added"] = {"context/late.md": 2}
    ctx = lambda n: build_turn_prompt(t, d, t["participants"][0], [], n, "", [], None).split("## Discussion so far")[0]  # noqa: E731
    assert ctx(2) == ctx(3)


def test_brief_is_stale_when_a_file_changes_while_the_scout_works(monkeypatch):
    from app.helpers import files_signature
    t = T.create_theme("scout-race")
    f = T.theme_dir(t["slug"]) / "context" / "a.md"
    f.write_text("before")

    async def slow_scout(*a, **k):
        f.write_text("after")
        return {"text": "# brief", "error": None, "usage": {}}
    monkeypatch.setattr(runner, "run_turn", slow_scout)
    _run(runner._run_scout(t["slug"]))
    th = T.load_theme(t["slug"])
    assert th["brief_sig"] != files_signature(th)


def test_big_and_binary_files_are_not_read_whole(tmp_path):
    f = tmp_path / "big.log"
    f.write_bytes(b"a" * 5000)
    assert T._read_text(f, 100).startswith("a" * 100 + "\n\n[... truncated, about 4900 more")
    f.write_bytes(b"\x00" + b"a" * 5000)
    assert T._read_text(f, 100).startswith("[binary file")


def test_estimate_counts_helpers_and_plays_digests_through(monkeypatch):
    t = T.create_theme("est-helpers")
    t["helpers"] = {"review": {"judge": True, "backend": "agy", "model": "gemini-4-hydrogen", "effort": "low"}}
    t["token_savers"] = {"digest_threshold": 8000}
    plan = [[p["id"]] for p in t["participants"]]
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [turn("A", "word " * 8000)]})  # ~10k tokens
    monkeypatch.setattr("app.backends.agy_cli.agy_usage_cached", lambda *a, **k: {"ok": True, "groups": [
        {"models": ["Gemini 4 Hydrogen"], "buckets": [{"remaining": 0.1}]}]})
    e = runner.estimate(t, 4, plan)
    per = {p["name"]: p["tokens"] for p in e["per_participant"]}
    assert per["Round reviewer"] > 4 * 10_000 and per["Digest"] > 10_000 and e["calls"] == 4 * 2 + 4 + 2
    assert sum(per.values()) == e["input_tokens"] and any("(helper) is 90% used" in w for w in e["warnings"])
    t["token_savers"] = {"auto_digest": False}
    assert runner.estimate(t, 4, plan)["input_tokens"] > e["input_tokens"]  # digests keep later rounds short


def test_estimate_ignores_measurements_from_rounds_without_files():
    t = T.create_theme("est-measured")
    a = t["participants"][0]
    tr = turn("A", "x", usage={"input_tokens": 500_000}, prompt={"access": "paste"})
    tr["participant"]["id"] = a["id"]
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "files": "none", "turns": [tr]})
    assert runner.estimate(t, 1, [[a["id"]]])["input_tokens"] < 100_000
    assert runner.estimate(t, 1, [[a["id"]]], files="none")["input_tokens"] >= 500_000


def test_claude_gets_only_file_tools():
    from app.backends.base import TurnRequest
    def tools(access):
        cmd, _ = ClaudeBackend().build_cmd(TurnRequest(prompt="x", cwd=None, model="m", effort="low", access=access), "x")
        return cmd[cmd.index("--tools") + 1]
    assert tools("paste") == "" and tools("readonly") == "Read,Grep,Glob"
    assert tools("full") == "Read,Grep,Glob,Write,Edit"  # no shell and no web, even in Full agent


# ---------- converting documents to Markdown ----------

def _office(kind: str) -> bytes:
    """A small real Office file."""
    import io
    buf = io.BytesIO()
    if kind == "xlsx":
        import datetime
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Costs"
        for row in (["Part", None, "Price"], ["A|B", None, 0.1 + 0.2], [], ["Sum", None, "=SUM(C2:C2)"],
                    ["Due", None, datetime.datetime(2026, 12, 17)]):
            ws.append(row)
        wb.save(buf)
    elif kind == "pptx":
        from pptx import Presentation
        from pptx.util import Inches
        pr = Presentation()
        s = pr.slides.add_slide(pr.slide_layouts[1])
        s.shapes.title.text = "Plan"
        s.placeholders[1].text = "First\nSecond"
        s.shapes.add_table(1, 2, 0, 0, Inches(2), Inches(1)).table.cell(0, 1).text = "cell"
        s.notes_slide.notes_text_frame.text = "say hello"
        pr.save(buf)
    else:  # docx: the parts mammoth needs
        import zipfile
        w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        p = lambda t, st="": f'<w:p>{st}<w:r><w:t>{t}</w:t></w:r></w:p>'  # noqa: E731
        head = '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        tc = lambda t: f"<w:tc>{p(t)}</w:tc>"  # noqa: E731
        body = p("Scope", head) + p("Hello") + f"<w:tbl><w:tr>{tc('a|b')}{tc('c')}</w:tr><w:tr>{tc('1')}{tc('2')}</w:tr></w:tbl>"
        rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        ct = "application/vnd.openxmlformats-officedocument.wordprocessingml"
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                       '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                       f'<Override PartName="/word/document.xml" ContentType="{ct}.document.main+xml"/>'
                       f'<Override PartName="/word/styles.xml" ContentType="{ct}.styles+xml"/></Types>')
            z.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       f'<Relationship Id="r1" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>')
            z.writestr("word/_rels/document.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       f'<Relationship Id="r1" Type="{rel}/styles" Target="styles.xml"/></Relationships>')
            z.writestr("word/styles.xml", f'<w:styles {w}><w:style w:type="paragraph" w:styleId="Heading1">'
                       '<w:name w:val="heading 1"/></w:style></w:styles>')
            z.writestr("word/document.xml", f"<w:document {w}><w:body>{body}</w:body></w:document>")
    return buf.getvalue()


def test_office_files_convert_to_markdown(tmp_path):
    from app.convert import to_markdown
    md = {}
    for k in ("docx", "xlsx", "pptx"):
        (tmp_path / f"f.{k}").write_bytes(_office(k))
        md[k] = to_markdown(tmp_path / f"f.{k}")
        assert md[k].startswith(f"<!-- Converted from f.{k}.")
    assert "# Scope\n\nHello" in md["docx"] and "| a\\|b | c |" in md["docx"] and "| 1 | 2 |" in md["docx"]
    # the empty column and row are gone, numbers and dates are readable, an uncalculated formula is shown
    assert "## Sheet: Costs\n\n| Part | Price |\n|---|---|\n| A\\|B | 0.3 |\n| Sum | =SUM(C2:C2) |\n| Due | 2026-12-17 |" in md["xlsx"]
    assert "## Slide 1: Plan\n\n- First\n- Second" in md["pptx"] and "Speaker notes: say hello" in md["pptx"]
    assert "| cell |" in md["pptx"]


def test_html_converts_without_scripts_and_images(tmp_path):
    from app.convert import CantConvert, to_markdown
    f = tmp_path / "p.html"
    f.write_text('<head><title>t</title><style>x{}</style></head><body><h1>Привет</h1><script>evil()</script>'
                 '<img src="data:image/png;base64,AAAA" alt="a plot"><a href="#x">jump</a> <a href="https://e.org">site</a>')
    md = to_markdown(f)
    assert "# Привет" in md and "[image: a plot]" in md and "jump" in md and "[site](https://e.org)" in md
    assert "evil" not in md and "base64" not in md and "#x" not in md and "Left out: 1 image." in md
    f.write_text("<script>only()</script>")
    with pytest.raises(CantConvert):
        to_markdown(f)


def test_an_uploaded_office_file_becomes_markdown_and_keeps_its_original():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "conv"}).json()["slug"]
        T.save_round(s, {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
        r = cl.post(f"/api/themes/{s}/files", data={"pin": "true"}, files=[
            ("files", ("a.docx", _office("docx"))), ("files", ("bad.xlsx", b"nope")), ("files", ("old.doc", b"\0")),
            ("files", ("page.html", b"<h1>Hi</h1>"))]).json()
        assert r["saved"] == ["context/a.docx.md", "context/bad.xlsx", "context/old.doc", "context/page.html"]
        assert len(r["warnings"]) == 2 and "bad.xlsx" in r["warnings"][0] and ".docx" in r["warnings"][1]
        t = T.load_theme(s)
        assert "context/a.docx.md" in t["pinned"] and t["file_added"]["context/a.docx.md"] == 2
        files = {f["path"]: f for f in T.list_files(s)}
        assert files["context/a.docx.md"]["original"] == "originals/a.docx" and "context/a.docx" not in files
        assert cl.get(f"/api/themes/{s}/raw", params={"path": "originals/a.docx"}).content == \
            (T.theme_dir(s) / "originals/a.docx").read_bytes()
        assert "Hello" in build_turn_prompt(t, T.theme_dir(s), t["participants"][0], [], 2, "", [], None)
        # on request: the pin follows the file
        assert cl.post(f"/api/themes/{s}/convert", json={"path": "context/page.html"}).json() == {"path": "context/page.html.md"}
        t = T.load_theme(s)
        assert "context/page.html.md" in t["pinned"] and "context/page.html" not in t["pinned"] + list(t["file_added"])
        for bad, code in (("context/bad.xlsx", 400), ("context/none.pdf", 404), ("context/old.doc", 400), ("chat.json", 400)):
            assert cl.post(f"/api/themes/{s}/convert", json={"path": bad}).status_code == code
        assert (T.theme_dir(s) / "context/bad.xlsx").read_bytes() == b"nope"
        assert T.git(T.theme_dir(s), "status", "--porcelain").stdout == ""
        cl.delete(f"/api/themes/{s}/files", params={"path": "context/a.docx.md"})
        assert not (T.theme_dir(s) / "originals/a.docx").exists()


def test_project_files_convert_and_models_dont_get_originals(tmp_path, tmp_themes):
    from app.main import app
    from app.sandbox import _stage_ignore
    import shutil
    with signed_in(app) as cl:
        ps = cl.post("/api/projects", json={"title": "P"}).json()["slug"]
        c = cl.post("/api/themes", json={"title": "C", "project": ps}).json()["slug"]
        up = lambda name, body: cl.post(f"/api/projects/{ps}/files", files=[("files", (name, body))]).json()  # noqa: E731
        assert up("s.xlsx", _office("xlsx"))["saved"] == ["context/s.xlsx.md"]
        up("p.html", b"<h1>Hi</h1>")
        cl.put(f"/api/themes/{c}", json={"pinned": ["project/context/p.html"]})
        assert cl.post(f"/api/projects/{ps}/convert", json={"path": "context/p.html"}).status_code == 200
        assert T.load_theme(c)["pinned"] == ["project/context/p.html.md"]
        f = next(f for f in T.list_files(c) if f["path"] == "project/context/s.xlsx.md")
        assert f["original"] == "project/originals/s.xlsx"
        assert cl.get(f"/api/themes/{c}/raw", params={"path": f["original"]}).status_code == 200
        assert cl.get(f"/api/projects/{ps}/raw", params={"path": "originals/s.xlsx"}).status_code == 200
        assert cl.get(f"/api/projects/{ps}/raw", params={"path": "originals/../project.json"}).status_code == 404
        src = T.theme_dir(c)
        shutil.copytree(src, tmp_path / "stage", ignore=_stage_ignore(str(src)), symlinks=False)
        assert (tmp_path / "stage/project/context/s.xlsx.md").exists() and not (tmp_path / "stage/project/originals").exists()
        up("s.xlsx", _office("xlsx"))  # replaced: the old Markdown and original are kept in the trash
        cl.delete(f"/api/projects/{ps}/files", params={"path": "context/s.xlsx.md"})
        names = sorted(x.name.split("-")[0] + x.suffix for x in (tmp_themes / ".trash/project-files" / ps).iterdir())
        assert names == ["s.xlsx", "s.xlsx", "s.xlsx.md", "s.xlsx.md"]


# ---------- adding a folder ----------

def _send_folder(cl, url, files: dict):
    import json as _json
    return cl.post(url, data={"paths": _json.dumps(list(files))},
                   files=[("files", ("f", b)) for b in files.values()])


CODE = {"app/src/main.py": b"print(1)", "app/src/util.py": b"u", "app/README.md": b"# hi", "app/.env": b"KEY=1",
        "app/.env.example": b"KEY=", "app/node_modules/x/i.js": b"x", "app/uv.lock": b"l", "app/logo.png": b"\x89PNG\0\0",
        "app/.gitignore": b"*.log\n/data/\n", "app/run.log": b"log", "app/data/d.csv": b"1", "app/src/data/keep.csv": b"2",
        "app/.git/config": b"c", "app/server.pem": b"k", "app/build/o.txt": b"o"}


def test_a_code_folder_is_added_clean_and_replaced():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "code"}).json()["slug"]
        url, d = f"/api/themes/{s}/folder", T.theme_dir(s)
        r = _send_folder(cl, url, CODE).json()
        have = lambda: {f["path"].removeprefix("context/app/") for f in T.list_files(s)}  # noqa: E731
        assert have() == {"src/main.py", "src/util.py", "README.md", ".env.example", ".gitignore", "src/data/keep.csv"}
        assert r["folders"] == [{"path": "context/app/", "files": 6, "changed": 6, "replaced": False}]
        assert {k: v["count"] for k, v in r["skipped"].items()} == \
            {"secret": 2, "dirs": 3, "generated": 1, "binary": 1, "ignored": 2}
        assert not (d / "context/app/.git").exists() and T.git(d, "status", "--porcelain").stdout == ""
        assert T.load_theme(s)["file_added"] == {}  # before round 1 nothing is "new"
        # the next version: one file changed, one gone, one added
        T.save_round(s, {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
        cl.put(f"/api/themes/{s}", json={"pinned": ["context/app/src/main.py", "context/app/src/util.py"]})
        v2 = {k: v for k, v in CODE.items() if k != "app/src/util.py"} | {"app/src/main.py": b"print(2)", "app/new.py": b"n"}
        assert _send_folder(cl, url, v2).json()["folders"][0] == {"path": "context/app/", "files": 6, "changed": 2, "replaced": True}
        t = T.load_theme(s)
        assert "src/util.py" not in have() and t["pinned"] == ["context/app/src/main.py"]
        assert t["file_added"] == {"context/app/new.py": 2, "context/app/src/main.py": 2}
        assert T.git(d, "show", "HEAD~1:context/app/src/util.py").stdout == "u"  # the old version is in the history
        cl.delete(f"/api/themes/{s}/files", params={"path": "context/app/"})
        t = T.load_theme(s)
        assert T.list_files(s) == [] and t["pinned"] == [] and t["file_added"] == {}


def test_a_bad_folder_changes_nothing(tmp_themes):
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "bad"}).json()["slug"]
        url = f"/api/themes/{s}/folder"
        _send_folder(cl, url, {"app/a.py": b"1"})
        for bad in ("app/../../chat.json", "/etc/x", "app//x", "../x/y", "just-a-file", "app\\..\\..\\x"):
            assert _send_folder(cl, url, {"app/a.py": b"2", bad: b"x"}).status_code == 400, bad
        assert _send_folder(cl, url, {"app/.env": b"x"}).status_code == 400  # nothing left to add
        assert cl.post(url, data={"paths": '["app/a.py"]'}).status_code == 400
        assert (T.theme_dir(s) / "context/app/a.py").read_bytes() == b"1"
        assert not list((tmp_themes / ".trash/uploads").iterdir())


def test_a_project_folder_with_office_files(tmp_themes):
    from app.main import app
    with signed_in(app) as cl:
        ps = cl.post("/api/projects", json={"title": "P"}).json()["slug"]
        c = cl.post("/api/themes", json={"title": "C", "project": ps}).json()["slug"]
        url, base = f"/api/projects/{ps}/folder", tmp_themes / ".projects" / ps
        many = {f"app/d/{i}.py": b"x" for i in range(1200)}  # more files than a form normally allows
        assert _send_folder(cl, url, many | {"app/docs/a.docx": _office("docx")}).status_code == 200
        f = next(f for f in T.list_files(c) if f["path"].endswith(".docx.md"))
        assert f["path"] == "project/context/app/docs/a.docx.md" and f["original"] == "project/originals/app/docs/a.docx"
        text = T.file_listing(T.list_files(c))
        assert len(text.splitlines()) == 2 and "- `project/context/app/docs/`: a.docx.md" in text
        T.save_round(c, {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
        _send_folder(cl, url, {k: b"y" for k in many})
        assert T.load_theme(c)["file_added"] == {"project/context/app/": 2}  # too many changes to name each
        assert not (base / "originals/app").exists()
        cl.delete(f"/api/projects/{ps}/files", params={"path": "context/app/"})
        assert not (base / "context/app").exists()
        assert len(list((tmp_themes / ".trash/project-files" / ps).iterdir())) == 3  # two versions and the originals


# ---------- review 7 ----------

def test_a_hand_edited_file_stays_in_the_history_when_replaced_converted_or_deleted():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "edits"}).json()["slug"]
        d = T.theme_dir(s)
        up = lambda name, body: cl.post(f"/api/themes/{s}/files", files=[("files", (name, body))])  # noqa: E731
        history = lambda: T.git(d, "log", "-p", "--all").stdout  # noqa: E731
        up("a.docx", _office("docx"))
        (d / "context/a.docx.md").write_text("EDIT-ONE")
        up("a.docx", _office("docx"))
        assert "Hello" in (d / "context/a.docx.md").read_text() and "EDIT-ONE" in history()
        (d / "context/p.html").write_text("<p>EDIT-TWO</p>")
        assert cl.post(f"/api/themes/{s}/convert", json={"path": "context/p.html"}).status_code == 200
        assert "<p>EDIT-TWO</p>" in history()
        (d / "context/a.docx.md").write_text("EDIT-THREE")
        cl.delete(f"/api/themes/{s}/files", params={"path": "context/a.docx.md"})
        assert "EDIT-THREE" in history()


def test_nothing_starts_while_files_change(monkeypatch):
    from app import folders as FO
    from app.main import app
    with signed_in(app) as cl:
        ps = cl.post("/api/projects", json={"title": "P"}).json()["slug"]
        a = cl.post("/api/themes", json={"title": "A"}).json()["slug"]
        b = cl.post("/api/themes", json={"title": "B", "project": ps}).json()["slug"]
        real, seen, target = FO._swap, [], a

        def swap(*args):
            for s in [target]:
                for start in (lambda: runner.start_rounds(s, 1, [["x"]], ""), lambda: runner.start_scout(s),
                              lambda: runner.start_advisor(s, {}), lambda: runner.hold([s]).__enter__()):
                    try:
                        start()
                        seen.append((s, "started"))
                    except runner.Busy:
                        seen.append((s, "refused"))
                    except RuntimeError:  # it got as far as asyncio.create_task
                        seen.append((s, "started"))
            return real(*args)
        monkeypatch.setattr(FO, "_swap", swap)
        with runner.hold([a, b]):
            for url in (f"/api/themes/{a}/folder", f"/api/projects/{ps}/folder"):
                assert _send_folder(cl, url, {"app/a.py": b"1"}).status_code == 409
            r = cl.post(f"/api/themes/{a}/run", json={})
            assert r.status_code == 409 and "files" in r.json()["detail"]
        assert seen == []
        assert _send_folder(cl, f"/api/themes/{a}/folder", {"app/a.py": b"1"}).status_code == 200
        assert seen == [(a, "refused")] * 4
        seen.clear()
        target = b  # a chat of the project whose shared files change
        assert _send_folder(cl, f"/api/projects/{ps}/folder", {"app/a.py": b"1"}).status_code == 200
        assert seen == [(b, "refused")] * 4
        assert not runner.hub(b).held  # free again afterwards
        # a failed upload frees the chat too
        assert _send_folder(cl, f"/api/themes/{a}/folder", {"app/../x": b"1"}).status_code == 400
        assert not runner.hub(a).held


def test_folder_rules():
    from app.folders import skip_reason as why
    for n in (".env", ".env.local", "prod.env", "x.tfstate", "x.tfstate.backup", "a.tfvars", ".pgpass", "k.p8", "kubeconfig",
              "client_secret_1.json", "service-account.json", "secrets.local.yaml", "ID_RSA"):
        assert why(f"app/{n}") == "secret", n
    for n in (".env.example", "example.env", "environment.py", "secrets.py", "credentials.md", "keys.ts", "tokenizer.json"):
        assert why(f"app/{n}") is None, n
    assert why(".ssh/config") == why("home/.aws/x") == why(".kube/cache/x") == "secret"
    assert why("build/main.c") is None and why("app/build/x") == "dirs"  # the chosen folder itself may be called build
    assert why("app/logo.PNG") == "binary" and why("app/a.py", 3_000_000) == "big"
    assert why("app/a.pptx", 3_000_000) is None and why("app/a.pptx", 21_000_000) == "big"


def test_folder_limits_are_checked_on_the_server(monkeypatch):
    from app import folders as FO
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "big"}).json()["slug"]
        monkeypatch.setitem(FO.RULES, "max_total", 10)
        assert _send_folder(cl, f"/api/themes/{s}/folder", {"app/a.py": b"123456", "app/b.py": b"123456"}).status_code == 400
        monkeypatch.setitem(FO.RULES, "max_files", 1)
        assert _send_folder(cl, f"/api/themes/{s}/folder", {"app/a.py": b"1", "app/b.py": b"1"}).status_code == 400
        assert T.list_files(s) == []


def test_a_failed_swap_puts_everything_back(tmp_path, monkeypatch):
    from app import folders as FO
    stage, base = tmp_path / "stage", tmp_path / "base"
    for root, text in ((stage, "new"), (base, "old")):
        for sub in ("context", "originals"):
            (root / sub / "app").mkdir(parents=True)
            (root / sub / "app/f").write_text(text)
    real = FO.Path.rename

    def rename(self, target):
        if self == stage / "originals/app":
            raise OSError("no")
        return real(self, target)
    monkeypatch.setattr(FO.Path, "rename", rename)
    with pytest.raises(OSError):
        FO._swap(stage, base, ["app"], None)
    assert (base / "context/app/f").read_text() == (base / "originals/app/f").read_text() == "old"


def test_chats_forget_project_files_that_are_gone():
    from app.main import app
    with signed_in(app) as cl:
        ps = cl.post("/api/projects", json={"title": "P"}).json()["slug"]
        c = cl.post("/api/themes", json={"title": "C", "project": ps}).json()["slug"]
        T.save_round(c, {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
        cl.post(f"/api/projects/{ps}/files", files=[("files", ("p.html", b"<h1>x</h1>")), ("files", ("q.txt", b"q"))])
        cl.put(f"/api/themes/{c}", json={"pinned": ["project/context/p.html", "project/context/q.txt"]})
        cl.post(f"/api/projects/{ps}/convert", json={"path": "context/p.html"})
        t = T.load_theme(c)
        assert t["file_added"] == {"project/context/p.html.md": 2, "project/context/q.txt": 2}
        assert t["pinned"] == ["project/context/p.html.md", "project/context/q.txt"]
        cl.delete(f"/api/projects/{ps}/files", params={"path": "context/q.txt"})
        t = T.load_theme(c)
        assert t["file_added"] == {"project/context/p.html.md": 2} and t["pinned"] == ["project/context/p.html.md"]


def test_a_huge_file_list_stays_short():
    files = [{"path": f"context/app/pkg{i % 50}/module_name_{i}.py", "size": 1} for i in range(2500)]
    text = T.file_listing(files)
    assert len(text) < 8000 and "- `context/app/pkg0/`: 50 files (module_name_0.py, " in text
    many = [{"path": f"context/app/package_number_{i}/{n}.py", "size": 1} for i in range(1000) for n in "abc"]
    text = T.file_listing(many)
    assert len(text) < T.LIST_MAX + 400 and "more folders with" in text.splitlines()[-1]


def test_a_pdf_converts_on_request_and_a_scan_says_why():
    import io
    from pypdf import PdfWriter
    from app.main import app
    w, buf = PdfWriter(), io.BytesIO()
    w.add_blank_page(200, 200)
    w.write(buf)
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "pdf"}).json()["slug"]
        cl.post(f"/api/themes/{s}/files", files=[("files", ("scan.pdf", buf.getvalue()))])
        r = cl.post(f"/api/themes/{s}/convert", json={"path": "context/scan.pdf"})
        assert r.status_code == 400 and "OCR" in r.json()["detail"]
        assert [f["path"] for f in T.list_files(s)] == ["context/scan.pdf"]


# ---------- review 8 ----------

def test_two_folders_are_replaced_together_or_not_at_all(monkeypatch):
    from app import folders as FO
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "two"}).json()["slug"]
        url, ctx = f"/api/themes/{s}/folder", T.theme_dir(s) / "context"
        _send_folder(cl, url, {"a/1.py": b"1", "b/1.py": b"1"})
        assert _send_folder(cl, url, {"a/1.py": b"2", "b/1.py": b"2"}).status_code == 200
        assert (ctx / "a/1.py").read_text() == (ctx / "b/1.py").read_text() == "2"
        real = FO.Path.rename

        def rename(self, target):
            if self.name == "b" and self.parent.parent.parent.name == "uploads":
                raise OSError("disk full")
            return real(self, target)
        monkeypatch.setattr(FO.Path, "rename", rename)
        r = _send_folder(cl, url, {"a/1.py": b"3", "b/1.py": b"3"})
        assert r.status_code == 400 and "nothing was changed" in r.json()["detail"]
        assert (ctx / "a/1.py").read_text() == (ctx / "b/1.py").read_text() == "2"


def test_stop_during_the_fallback_starts_no_agy(monkeypatch):
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    h, real = runner.hub(t["slug"]), runner._fallback_plan

    def plan(*a):
        h.cancelled = True
        return real(*a)
    monkeypatch.setattr(runner, "_fallback_plan", plan)
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "prompt", "paste"))
    assert agy.calls == [] and turn["error"] == "Cancelled" and turn["text"] == ""


def test_a_cli_that_starts_after_stop_is_ended(monkeypatch):
    killed = []
    monkeypatch.setattr(runner, "kill_proc", killed.append)
    h = runner.hub("x")
    h.procs.add("early")
    h.cancelled = True
    h.procs.add("late")
    assert killed == ["late"] and h.procs == {"early", "late"}


def test_no_fallback_for_a_prompt_over_agys_limit(monkeypatch):
    t, p, claude, agy = _fallback_setup(monkeypatch, [("error", "Claude AI usage limit reached", {})])
    turn = _run(runner.run_turn(t["slug"], t, p, 1, "ж" * 65_000, "paste"))  # 130 KB
    assert agy.calls == [] and "130 KB" in turn["fallback_skipped"]
    (T.theme_dir(t["slug"]) / "context/big.md").write_text("x" * 130_000)
    T.update_theme(t["slug"], lambda th: th.update(pinned=["context/big.md"]))
    e = runner.estimate(T.load_theme(t["slug"]), 1, [[p["id"]]])
    assert "stops instead of falling back" in e["notes"][0] and p["name"] in e["notes"][0]
    T.update_theme(t["slug"], lambda th: th.update(claude_fallback=False))
    assert runner.estimate(T.load_theme(t["slug"]), 1, [[p["id"]]])["notes"] == []


def test_claude_through_agy_is_asked_again_after_a_shell_call(monkeypatch):
    from app.backends.base import Event

    class Shell:
        def __init__(self, good_at):
            self.prompts, self.good_at = [], good_at

        async def stream(self, req, procs):
            self.prompts.append(req.prompt)
            if len(self.prompts) < self.good_at:
                yield Event("tool", "run_command grep x", {})
                yield Event("done", "", {"input_tokens": 10, "output_tokens": 1})
            else:
                yield Event("done", "answer", {"input_tokens": 30, "output_tokens": 2})
    t = T.create_theme("shell")
    p = {**t["participants"][0], "backend": "agy", "model": "claude-opus-5-5"}

    def turn(good_at, access="readonly", model=None):
        be = Shell(good_at)
        monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
        return be, _run(runner.run_turn(t["slug"], t, {**p, "model": model or p["model"]}, 1, "prompt", access))
    be, r = turn(1)
    assert "Never call run_command" in be.prompts[0] and r["text"] == "answer"
    be, r = turn(2)
    assert r["text"] == "answer" and r["error"] is None and r["usage"]["input_tokens"] == 40 and len(be.prompts) == 2
    assert any("asking once more" in x for x in r["tools"]) and "previous attempt" in be.prompts[1]
    be, r = turn(9)
    assert len(be.prompts) == 2 and "shell command" in r["error"]  # one retry only
    be, r = turn(9, access="full")
    assert len(be.prompts) == 1
    be, r = turn(1, model="gemini-4-neon")
    assert be.prompts == ["prompt"]


def test_advisor_pins_and_repeated_names():
    from app import advisor as A
    models = {"claude": {"claude-sonnet-5-5": ["low", "high"]}, "agy": {"gemini-4-neon": ["high"]}}
    raw = {"participants": [{"name": "A", "backend": "claude", "model": "claude-sonnet-5-5"},
                            {"name": "B", "backend": "agy", "model": "gemini-4-neon"}],
           "rounds": [{"steps": [["A"], ["B"], ["A"]]}]}
    files = ["context/src/x.py", "project/context/y.md"]
    sug = A.normalize(raw, models, files)
    assert sug["rounds"][0]["steps"] == [["A"], ["B"]] and any("more than once" in w for w in sug["warnings"])
    assert sug["pinned"] is None
    t = T.create_theme("pins") | {"pinned": ["context/mine.md"]}
    assert A.apply(dict(t), sug, ["pinned"])["pinned"] == ["context/mine.md"]
    assert A.normalize(raw | {"pinned": ["nope.md"]}, models, files)["pinned"] is None
    assert A.normalize(raw | {"pinned": ["src/x.py", "y.md"]}, models, files)["pinned"] == files
    none = A.normalize(raw | {"pinned": []}, models, files)
    assert none["pinned"] == [] and A.apply(dict(t), none, ["pinned"])["pinned"] == []


def test_a_failed_advisor_leaves_the_chat_where_it_was(monkeypatch):
    monkeypatch.setattr(runner, "BACKENDS", {"claude": FakeBackend([("done", "no json", {})])})
    for status in ("idle", "finished", "awaiting_decision"):
        t = T.create_theme(f"adv-{status}")
        T.update_theme(t["slug"], lambda th: th.update(status=status))

        async def go():
            runner.start_advisor(t["slug"], {"backend": "claude", "model": "claude-sonnet-5-5", "effort": "low"})
            await runner.hub(t["slug"]).task
        _run(go())
        assert T.load_theme(t["slug"])["status"] == status


def test_the_file_list_shares_its_space_between_folders():
    big = [{"path": f"context/mono/package_number_{i}/{n}.py", "size": 1} for i in range(1000) for n in "abc"]
    small = [{"path": "context/notes.md", "size": 1}, {"path": "project/context/specs/spec.md", "size": 1}]
    text = T.file_listing([*big, *small])
    assert "spec.md" in text and "notes.md" in text and "more folders with" in text and len(text) < T.LIST_MAX + 600


def test_moving_a_chat_drops_marks_and_waits_for_file_changes():
    from app.main import _project_key, app
    with signed_in(app) as cl:
        ps = cl.post("/api/projects", json={"title": "P"}).json()["slug"]
        c = cl.post("/api/themes", json={"title": "C", "project": ps}).json()["slug"]
        T.save_round(c, {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
        url = f"/api/projects/{ps}/folder"
        _send_folder(cl, url, {f"app/{i}.py": b"1" for i in range(12)})
        assert T.load_theme(c)["file_added"] == {"project/context/app/": 2}
        _send_folder(cl, url, {f"app/{i}.py": b"2" if i == 0 else b"1" for i in range(12)})
        assert T.load_theme(c)["file_added"] == {"project/context/app/0.py": 2}  # not the whole folder any more
        with runner.hold([_project_key(ps)]):
            assert cl.put(f"/api/themes/{c}/project", json={"project": None}).status_code == 409
            n = len(T.list_themes())
            assert cl.post("/api/themes", json={"title": "D", "project": ps}).status_code == 409
            assert len(T.list_themes()) == n
        assert cl.put(f"/api/themes/{c}/project", json={"project": None}).json()["file_added"] == {}


def test_estimate_scales_down_the_first_look_at_the_files(monkeypatch):
    t = T.create_theme("est")
    p = t["participants"][0]
    (T.theme_dir(t["slug"]) / "context/big.md").write_text("x" * 400_000)
    done = turn("A", "answer") | {"usage": {"input_tokens": 350_000}, "prompt": {"access": "readonly", "approx_tokens": 1000}}
    done["participant"] = {"id": p["id"], "name": p["name"], "backend": p["backend"], "model": p["model"], "effort": p["effort"],
                           "role_label": "x"}
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [done]})
    est = lambda: runner.estimate(T.load_theme(t["slug"]), 1, [[p["id"]]])["input_tokens"]  # noqa: E731
    assert 40_000 < est() < 70_000  # a later round reads much less than the first
    done["fallback"] = {"to": "agy"}
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [done]})
    assert est() > 300_000  # a turn through another CLI is no guide: back to the rough guess


def test_small_review_8_rules(monkeypatch):
    import app.backends.agy_cli as AC
    from app.folders import skip_reason as why
    monkeypatch.setattr(AC, "_cache", [{"id": "m", "label": "m", "efforts": ["low", "medium"]}, {"id": "k", "label": "k", "efforts": ["low", "high"]}])
    assert [AC.resolve_model("m", e) for e in ("high", "max", "low")] == ["m-medium", "m-medium", "m-low"]
    assert AC.resolve_model("k", "medium") == "k-low"
    assert runner.is_limit_error("RESOURCE_EXHAUSTED") and runner.is_limit_error("Resource has been exhausted (e.g. check quota).")
    assert not runner.is_limit_error("out of memory")
    for n in (".envrc", "_netrc", "kubeconfig.yaml", "credentials.tfrc.json", "application_default_credentials.json",
              "id_ed25519_work", "example_prod.env", ".vault-token"):
        assert why(f"app/{n}") == "secret", n
    for n in ("secrets.example.yaml", "secret.sample.json", "id_rsa.pub", "credentials.py", "example.env"):
        assert why(f"app/{n}") is None, n
    assert why("home/.docker/config.json") == "secret"
    t = T.create_theme("left-out") | {"file_added": {"context/new.md": 2}}
    args = (t, T.theme_dir(t["slug"]), t["participants"][0], [], 2, "", [], None)
    assert "new.md" not in build_turn_prompt(*args, files="none") and "new.md" in build_turn_prompt(*args)


# ---------- web search ----------

def test_web_search_is_a_chat_setting(monkeypatch):
    from pathlib import Path as P
    from app import advisor as A
    from app.backends.base import Event, TurnRequest
    from app.main import app
    from app.prompts import system_prompt

    def cmd(access, web):
        c, _ = ClaudeBackend().build_cmd(TurnRequest("p", P("/tmp"), "claude-haiku-5-5", "low", access, web=web), "p")
        return c[c.index("--tools") + 1], "--allowedTools" in c
    assert cmd("readonly", False) == ("Read,Grep,Glob", False) and cmd("readonly", True) == ("Read,Grep,Glob,WebSearch", True)
    assert cmd("paste", False) == ("", False) and cmd("paste", True) == ("WebSearch", True)
    assert "no tools" in system_prompt("paste") and "web search" in system_prompt("paste", True)

    class Spy(FakeBackend):
        reqs = []

        async def stream(self, req, procs):
            self.reqs.append(req)
            yield Event("done", "x", {})
    be = Spy([])
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "web"}).json()["slug"]
        plan = [[T.load_theme(s)["participants"][0]["id"]]]
        _run(runner._run_batch(s, 1, plan, ""))
        assert not be.reqs[-1].web and "Web search is off" in be.reqs[-1].prompt
        assert cl.put(f"/api/themes/{s}", json={"web_search": True}).json()["web_search"] is True
        for files in ("all", "none"):
            _run(runner._run_batch(s, 1, plan, "", files))
            assert be.reqs[-1].web and "Web search is ON" in be.reqs[-1].prompt
        t = T.load_theme(s)
        assert any("Web search is on" in n for n in runner.estimate(t, 1, plan)["notes"])
        _run(runner.run_turn(s, t, t["participants"][0], 0, "p", "paste", allow_fallback=False))
        assert not be.reqs[-1].web  # helpers never get it
    # the advisor knows the setting and may suggest it
    prompt, _ = A.build_advisor_prompt(t, {"claude": {}, "agy": {}})
    assert "Web search (now on)" in prompt
    assert A.normalize({}, {}, [])["web_search"] is None
    sug = A.normalize({"web_search": False}, {}, [])
    assert A.apply(dict(t), sug, ["web_search"])["web_search"] is False and A.apply(dict(t), sug, ["access"])["web_search"] is True


def test_the_advisor_remembers_every_answer(monkeypatch):
    import json as _json
    from app import advisor as A
    from app.backends.base import Event
    from app.main import app

    class Advisor:
        prompts, questions = [], []

        async def stream(self, req, procs):
            self.prompts.append(req.prompt)
            yield Event("done", "```json\n" + _json.dumps({
                "questions_for_moderator": self.questions, "discussion_questions": ["What is best?"],
                "moderator_facts": ["One engineer"]}) + "\n```", {})
    be = Advisor()
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "memory", "brief": "b"}).json()["slug"]

        def ask(questions, answers=None, fresh=False):
            be.questions = questions

            async def go():
                runner.start_advisor(s, {"backend": "claude", "model": "claude-sonnet-5-5", "effort": "low"}, answers, fresh)
                await runner.hub(s).task
            _run(go())
            return _json.loads((T.theme_dir(s) / A.SUGGESTION).read_text())
        sug = ask(["How many engineers are planned?", "What is the budget?"])
        assert "asked before" not in be.prompts[-1] and sug["moderator_facts"] == []  # nothing was answered yet
        sug = ask(["Which chip is it?", "How many engineers are planned"], [
            {"q": "How many engineers are planned?", "a": "One"}, {"q": "What is the budget?", "a": ""},
            {"q": A.OTHER, "a": "Only the document"}])
        p = be.prompts[-1]
        assert "The moderator also tells you" in p and "Only the document" in p and "A: (not answered)" in p
        assert "Your previous suggestion" in p
        assert sug["questions_for_moderator"] == ["Which chip is it?"]  # the repeated one is dropped
        sug = ask([], [{"q": "Which chip is it?", "a": "H743"}])
        assert all(x in be.prompts[-1] for x in ("A: One", "A: H743", "What is the budget?", "Only the document"))
        sug = ask([], None, fresh=True)  # "Suggest again": starts over, still knows the answers
        assert "Your previous suggestion" not in be.prompts[-1] and "A: One" in be.prompts[-1]
        assert {a["q"]: a["a"] for a in sug["answers"]} == {
            "How many engineers are planned?": "One", "What is the budget?": "", A.OTHER: "Only the document", "Which chip is it?": "H743"}
        # applied: the short facts, and word for word only what was typed after the suggestion
        brief = cl.post(f"/api/themes/{s}/suggestion/apply", json={"parts": ["brief"], "answers": [
            {"q": A.OTHER, "a": "Prices in shekels"}]}).json()["brief"]
        assert "- One engineer" in brief and "- **Also**: Prices in shekels" in brief and "H743" not in brief


def test_a_file_that_is_missing_for_an_instant_is_read_again(monkeypatch):
    """On Docker Desktop's shared folders a file can look missing while it is being replaced."""
    from pathlib import Path
    t = T.create_theme("blink")
    T.save_round(t["slug"], {"n": 1, "order": "sequential", "turns": [turn("A", "1")]})
    real_read, real_exists, misses = Path.read_text, Path.exists, {"n": 0}

    def blink(p):
        if p.suffix == ".json" and "chats" in p.parts and misses["n"] % 3 != 2:  # two misses, then a hit
            misses["n"] += 1
            return True
        misses["n"] += 1
        return False

    def read_text(self, *a, **k):
        if blink(self):
            raise FileNotFoundError(self)
        return real_read(self, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", read_text)
        m.setattr(Path, "exists", lambda self, **k: False if blink(self) else real_exists(self, **k))
        assert T.load_theme(t["slug"])["title"] == "blink" and len(T.load_rounds(t["slug"])) == 1
        assert [x["slug"] for x in T.list_themes()] == [t["slug"]]
    assert T.read_json(T.theme_dir(t["slug"]) / "nope.json", None) is None
    with pytest.raises(T.NotFound):
        T.load_theme("never-there")


def test_a_round_missing_from_the_listing_still_counts(monkeypatch):
    from pathlib import Path
    t = T.create_theme("listing")
    for n in (1, 2):
        T.save_round(t["slug"], {"n": n, "order": "sequential", "turns": [turn("A", "1")]})
    real = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pat, **k: [f for f in real(self, pat, **k) if f.name != "round-02.json"])
    assert T.list_round_numbers(T.theme_dir(t["slug"])) == [1, 2]


def test_a_suggestion_can_be_edited_before_applying():
    import json as _json
    from app import advisor as A
    from app.main import app
    t = T.create_theme("edit advice", "Mine")
    s, d = t["slug"], T.theme_dir(t["slug"])
    seat = {"backend": "claude", "model": "claude-opus-5-5", "effort": "high", "role": "critic", "role_prompt": "x", "why": "w"}
    (d / "rounds").mkdir(exist_ok=True)
    (d / A.SUGGESTION).write_text(_json.dumps({
        "at": "t1", "discussion_questions": ["Old?"], "moderator_facts": ["Fact"], "instructions": "Old rules",
        "participants": [{"name": "A", **seat}, {"name": "B", **seat}], "rounds": [{"steps": [["A", "B"]], "goal": "g"}],
        "pause_after": 1, "synthesis": {"template": "summary", "by": "A"}, "answers": [{"q": "Q?", "a": "Fact long"}]}))
    c, url = signed_in(app), f"/api/themes/{s}/suggestion"
    every = {"parts": ["brief", "instructions", "participants", "rounds"]}
    before = c.post(f"{url}/apply", json=every).json()
    assert c.put(url, json={"at": "t0", "instructions": "late"}).status_code == 409  # meant for an older suggestion
    two = [{"name": "A", **seat}, {"name": " a ", **seat}]
    assert c.put(url, json={"at": "t1", "participants": two}).status_code == 400     # the plan goes by name
    assert c.put(url, json={"at": "t1", "participants": two[:1]}).status_code == 422

    sug = c.put(url, json={"at": "t1", "discussion_questions": ["New?", " "], "moderator_facts": [],
                           "participants": [{"name": "A", **seat, "role_prompt": "mine"}, {"name": "Zed", **seat}],
                           "rounds": [{"steps": [["Zed"], [], ["a", "Zed", "Ghost"]], "goal": "first"}, {"steps": [], "goal": ""}],
                           "pause_after": 2, "synthesis_by": "Zed"}).json()
    assert sug["discussion_questions"] == ["New?"] and sug["synthesis"]["by"] == "Zed"
    assert sug["rounds"][0]["steps"] == [["Zed"], ["A"]] and sug["applied"] == ["instructions"]
    assert T.load_theme(s)["participants"] == before["participants"]  # nothing changes until it is applied
    th = c.post(f"{url}/apply", json={**every, "answers": [{"q": "Q?", "a": "Fact long"}]}).json()
    ids = {p["name"]: p["id"] for p in th["participants"]}
    assert ids["A"] == before["participants"][0]["id"] and th["participants"][0]["role_prompt"] == "mine"
    assert th["suggested_rounds"] == [{"plan": [[ids["Zed"]], [ids["A"]]], "note": "first"}] and th["suggested_pause"] == 2
    assert "New?" in th["brief"] and "Old?" not in th["brief"] and "Fact" not in th["brief"]  # a removed fact stays out
    # the advisor sees the edits when it revises
    prompt, _ = A.build_advisor_prompt(th, {"claude": {}, "agy": {}}, None, c.get(url).json())
    assert "edited these parts by hand" in prompt and "New?" in prompt
    # emptied parts clear what was applied; an empty plan is reported
    c.put(url, json={"at": "t1", "discussion_questions": [], "instructions": "", "rounds": []})
    th = c.post(f"{url}/apply", json=every).json()
    assert th["brief"] == "Mine" and th["instructions"] == ""
    sug = c.get(url).json()
    assert "rounds" not in sug["applied"] and "nobody speaks" in sug["apply_notes"][0]


def test_the_synthesis_reads_every_round_in_full_despite_a_digest(monkeypatch):
    from app.backends.base import Event

    class Writer:
        prompts = []

        async def stream(self, req, procs):
            self.prompts.append(req.prompt)
            yield Event("done", "# Summary", {})
    be = Writer()
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    s = T.create_theme("full synthesis", "b")["slug"]
    for n in (1, 2):
        T.save_round(s, {"n": n, "order": "sequential", "turns": [turn("A", f"detail {n}"), {**turn("B", f"dropped {n}"), "dropped": True}]})
    (T.theme_dir(s) / "rounds" / "digest.md").write_text("DIGEST")
    T.update_theme(s, lambda t: t.update(digest_upto=1))

    async def go():
        runner.start_synthesis(s, {"backend": "claude", "model": "claude-haiku-5-5", "effort": "low"}, "summary", "")
        await runner.hub(s).task
    _run(go())
    p = be.prompts[-1]
    assert "detail 1" in p and "detail 2" in p and "DIGEST" not in p and "dropped 1" not in p
    assert (T.theme_dir(s) / "summary.md").exists() and T.load_theme(s)["digest_upto"] == 1  # the digest stays for later rounds
    # the document is a plain report: no word about who wrote it, in the file or the PDF
    assert "Never mention the discussion" in p and (T.theme_dir(s) / "summary.md").read_text() == "# Summary\n"
    assert T.load_theme(s)["outputs_by"]["summary.md"]["model"] == "claude-haiku-5-5"


def test_instructions_for_the_advisor_reach_only_the_advisor(monkeypatch):
    from app import advisor as A
    from app.main import app
    from app.backends.base import Event

    class Spy:
        prompts = []

        async def stream(self, req, procs):
            self.prompts.append(req.prompt)
            yield Event("done", '```json\n{"summary": "s", "discussion_questions": ["Q?"]}\n```', {})
    be = Spy()
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "note", "brief": "b"}).json()["slug"]
        assert cl.put(f"/api/themes/{s}", json={"advisor_note": "Use 3 cheap seats"}).json()["advisor_note"] == "Use 3 cheap seats"

        def ask(fresh):
            async def go():
                runner.start_advisor(s, {"backend": "claude", "model": "claude-sonnet-5-5", "effort": "low"}, None, fresh)
                await runner.hub(s).task
            _run(go())
            return be.prompts[-1]
        first = ask(True)
        assert "instructions to you, the advisor\nUse 3 cheap seats" in first
        assert "These are settled" not in first  # it may still ask its questions
        assert "Your previous suggestion" in ask(False)  # the note alone is enough to revise
        assert "cheap seats" not in cl.post(f"/api/themes/{s}/suggestion/apply", json={"parts": ["brief"]}).json()["brief"]
        t = T.load_theme(s)
        assert "cheap seats" not in build_turn_prompt(t, T.theme_dir(s), t["participants"][0], [], 1, "", [], None)
        cl.put(f"/api/themes/{s}", json={"advisor_note": ""})
        assert "instructions to you, the advisor" not in A.build_advisor_prompt(T.load_theme(s), {"claude": {}, "agy": {}})[0]


def test_the_reviewer_can_suggest_a_panel_change(monkeypatch):
    import json as _json
    from app import helpers as H
    from app.main import app
    from app.backends.base import Event

    change = {"why": "Nobody knows costs", "steps": [["Cost"], ["Claude"]],
              "add": {"name": "Cost", "same_model_as": "gemini", "role_prompt": "You are the cost expert."}}

    class Be:
        reviews = []

        async def stream(self, req, procs):
            review = req.prompt.startswith("# Round review")
            if review:
                self.reviews.append(req.prompt)
            yield Event("done", f"OPEN:\n- o\nCONVERGED: no\nREASON: r\nQUESTIONS:\n1. Q?\nCHANGE:\n```json\n{_json.dumps(change)}\n```"
                        if review else "answer", {})
    be = Be()
    monkeypatch.setattr(runner, "BACKENDS", {"claude": be, "agy": be})
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "panel"}).json()["slug"]
        t = T.update_theme(s, lambda th: th.update(helpers={"review": {"facilitator": True, "judge": True}}))
        before = t["participants"]
        plan = [[p["id"] for p in before]]
        _run(runner._run_batch(s, 1, plan, ""))
        assert "## Participants now" in be.reviews[-1] and '[["Claude", "Gemini"]]' in be.reviews[-1]
        r = T.load_rounds(s)[0]["review"]
        assert r["questions"] == "1. Q?" and r["change"]["add"]["backend"] == "agy"
        assert T.load_theme(s)["participants"] == before  # only suggested
        assert cl.post(f"/api/themes/{s}/rounds/2/change").status_code == 400
        new = cl.post(f"/api/themes/{s}/rounds/1/change").json()
        cost = new["participants"][2]
        assert new["participants"][:2] == before and cost["name"] == "Cost" and cost["role"] == "custom"
        assert new["round_plan"] == [[cost["id"]], [before[0]["id"]]] == T.load_rounds(s)[0]["review"]["change"]["plan"]
        assert cl.post(f"/api/themes/{s}/rounds/1/change").status_code == 400  # once only
        _run(runner._run_batch(s, 1, new["round_plan"], ""))
        assert [x["participant"]["name"] for x in T.load_rounds(s)[1]["turns"]] == ["Cost", "Claude"]
        assert "change" not in T.load_rounds(s)[1]["review"]  # the name is taken and the plan is the same: nothing to change

    th, rs = {"participants": before}, [{"n": 1, "plan": plan}]
    for bad in ("{not json", '{"steps": [["Gemini", "Claude"]]}', '{"steps": [["Nobody"]]}', '["x"]', '{"role": {"name": "X", "role_prompt": "p"}}'):
        assert H.parse_change(th, rs, bad) is None
    c = H.parse_change(th, rs, '{"why": "w", "steps": [["Claude"]], "role": {"name": "gemini", "role_prompt": "You check."}}')
    assert c["steps"] == [["Claude"], ["Gemini"]] and c["role"]["name"] == "Gemini"  # a new role has to speak
    with pytest.raises(ValueError, match="no participant named Gemini"):
        H.apply_change({"participants": before[:1]}, c)
    # the suggested setup's plan for the coming round is what a change is compared with
    th |= {"suggested_rounds": [{"plan": plan}, {"plan": [[before[0]["id"]]]}], "suggested_from": 0}
    assert H.planned_next(th, rs) == [[before[0]["id"]]] and H.parse_change(th, rs, '{"steps": [["Claude"]]}') is None


def test_a_new_role_is_applied_to_the_same_participant():
    from app import helpers as H

    t = T.create_theme("role")
    a, b = [dict(p) for p in t["participants"][:2]]
    plan = H.apply_change(t, {"steps": [[b["name"]], [a["name"]]], "role": {"name": b["name"], "role_prompt": "You check."}})
    assert plan == t["round_plan"] == [[b["id"]], [a["id"]]] and t["participants"][0] == a
    assert t["participants"][1] == b | {"role": "custom", "role_prompt": "You check."}


def test_documents_can_be_saved_under_their_own_names(monkeypatch):
    from app.backends.base import Event
    from app.main import app

    class Writer:
        n = 0

        async def stream(self, req, procs):
            self.n += 1
            yield Event("done", f"# Report {self.n}", {})
    monkeypatch.setattr(runner, "BACKENDS", {"claude": Writer(), "agy": Writer()})
    assert T.output_name("", "summary.md") == "summary.md"
    assert T.output_name(" Отчёт после раунда 3.md ", "x.md") == "Отчёт-после-раунда-3.md"
    assert T.output_name("../../chat.json", "x.md") == "chat.json.md"
    for bad in ("../", "  ...  ", "///"):
        with pytest.raises(ValueError):
            T.output_name(bad, "x.md")
    for bad in ("../x.md", "chat.json", "rounds/round-01.json", ".hidden.md", "a/b.md"):
        assert not T.is_output_name(bad)
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "docs", "brief": "b"}).json()["slug"]
        T.save_round(s, {"n": 1, "order": "sequential", "turns": [turn("A", "x")]})
        spec = {"backend": "claude", "model": "claude-haiku-5-5", "effort": "low"}
        for name in ("", "stage 1", "stage 1"):  # the same name again replaces that file only
            async def go():
                runner.start_synthesis(s, spec, "summary", "", T.output_name(name, "summary.md"))
                await runner.hub(s).task
            _run(go())
        assert cl.post(f"/api/themes/{s}/synthesize", json={**spec, "name": "///"}).status_code == 400
        got = []
        monkeypatch.setattr(runner, "start_synthesis", lambda *a: got.append(a))
        assert cl.post(f"/api/themes/{s}/synthesize", json={**spec, "name": "Stage 2.md", "template": "decision"}).status_code == 200
        assert got[-1][2:] == ("decision", "", "Stage-2.md")
        cl.post(f"/api/themes/{s}/synthesize", json={**spec, "name": "STAGE-1"})
        assert got[-1][4] == "stage-1.md"  # one file on a Mac: keep the existing name
        th = T.load_theme(s)
        assert th["outputs"] == ["summary.md", "stage-1.md"] and th["outputs_by"]["stage-1.md"]["after_round"] == 1
        assert cl.get(f"/api/themes/{s}/outputs/stage-1.md").json()["text"] == "# Report 3\n"
        assert cl.get(f"/api/themes/{s}/outputs/summary.md").json()["text"] == "# Report 1\n"
        assert cl.get(f"/api/themes/{s}/outputs/chat.json").status_code == 400


def test_a_document_can_be_deleted_and_restored_by_hand():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "del", "brief": "b"}).json()["slug"]
        d = T.theme_dir(s)
        for n in ("a.md", "b.md"):
            (d / n).write_text(f"# {n}")
        (d / "a.pdf").write_bytes(b"%PDF")
        T.update_theme(s, lambda t: t.update(outputs=["a.md", "b.md"], outputs_by={"a.md": {"at": "2020-01-01 00:00:00"}}))
        for bad in ("chat.json", "rounds/digest.md", "c.md", "../a.md"):
            assert cl.delete(f"/api/themes/{s}/outputs/{bad}").status_code in (404, 405)  # ../ never reaches the route
        moved = cl.delete(f"/api/themes/{s}/outputs/a.md").json()["moved_to"]
        assert len(moved) == 2 and all((d / m).exists() for m in moved) and not (d / "a.md").exists() and not (d / "a.pdf").exists()
        assert cl.get(f"/api/themes/{s}").json()["outputs"] == ["b.md"]
        # moved back by hand, with its name: listed again, newest first, and who wrote it is still known
        (d / moved[0]).rename(d / "a.md")
        (d / "notes.md").write_text("mine")  # any document put next to chat.json counts
        assert cl.get(f"/api/themes/{s}").json()["outputs"][-1] == "a.md"
        assert set(cl.get(f"/api/themes/{s}").json()["outputs"]) == {"a.md", "b.md", "notes.md"}
        assert T.load_theme(s)["outputs_by"]["a.md"] == {"at": "2020-01-01 00:00:00"}


def test_a_deleted_document_can_be_restored():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "restore", "brief": "b"}).json()["slug"]
        d = T.theme_dir(s)
        (d / "a.md").write_text("# first")
        (d / "a.pdf").write_bytes(b"%PDF")
        T.update_theme(s, lambda t: t.update(outputs=["a.md"], outputs_by={"a.md": {"at": "2020-01-01 00:00:00"}}))
        cl.delete(f"/api/themes/{s}/outputs/a.md")
        gone = cl.get(f"/api/themes/{s}").json()["deleted_outputs"]
        assert [x["name"] for x in gone] == ["a.md"]
        assert cl.post(f"/api/themes/{s}/outputs-restore", json={"file": gone[0]["file"]}).json()["name"] == "a.md"
        assert (d / "a.md").read_text() == "# first" and (d / "a.pdf").exists()
        got = cl.get(f"/api/themes/{s}").json()
        assert got["outputs"] == ["a.md"] and got["deleted_outputs"] == []
        # deleted again, and a new a.md written meanwhile: it comes back beside it, with who wrote it
        cl.delete(f"/api/themes/{s}/outputs/a.md")
        (d / "a.md").write_text("# second")
        file = cl.get(f"/api/themes/{s}").json()["deleted_outputs"][0]["file"]
        assert cl.post(f"/api/themes/{s}/outputs-restore", json={"file": file}).json()["name"] == "a-restored.md"
        assert (d / "a-restored.md").read_text() == "# first" and (d / "a-restored.pdf").exists() and (d / "a.md").read_text() == "# second"
        assert T.load_theme(s)["outputs_by"]["a-restored.md"]["at"] == "2020-01-01 00:00:00"
        for bad in (file, "../../chat.json", "x.md"):
            assert cl.post(f"/api/themes/{s}/outputs-restore", json={"file": bad}).status_code == 404


def test_a_deleted_document_can_be_erased_for_good():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "purge", "brief": "b"}).json()["slug"]
        d = T.theme_dir(s)
        for n in ("a.md", "b.md"):
            (d / n).write_text(n)
        (d / "a.pdf").write_bytes(b"%PDF")
        T.update_theme(s, lambda t: t.update(outputs=["a.md", "b.md"]))
        assert cl.post(f"/api/themes/{s}/outputs-purge", json={"file": "a.md"}).status_code == 404  # only deleted ones
        cl.delete(f"/api/themes/{s}/outputs/a.md")
        file = cl.get(f"/api/themes/{s}").json()["deleted_outputs"][0]["file"]
        assert sorted(cl.post(f"/api/themes/{s}/outputs-purge", json={"file": file}).json()["removed"]) == sorted([file, file[:-3] + ".pdf"])
        got = cl.get(f"/api/themes/{s}").json()
        assert got["deleted_outputs"] == [] and got["outputs"] == ["b.md"] and not list((d / T.DELETED_OUTPUTS).iterdir())
        for bad in (file, "../../chat.json", "../../b.md"):
            assert cl.post(f"/api/themes/{s}/outputs-purge", json={"file": bad}).status_code == 404
        assert (d / "b.md").exists() and (d / "chat.json").exists()


def test_pages_say_what_is_running_and_pdfs_come_as_a_zip(monkeypatch):
    import io
    import zipfile
    from app import pdf as P
    from app.main import app

    h = runner.Hub()
    q = asyncio.Queue()
    h.subscribers.add(q)
    h.activity = "Running discussion round 2"
    h.activity = "Running discussion round 2"  # the same text again: no new event
    assert q.qsize() == 1 and q.get_nowait() == {"type": "activity", "text": "Running discussion round 2"}

    monkeypatch.setattr(P, "render_pdf", lambda text, theme, out: out.write_bytes(b"%PDF " + text.encode()))
    monkeypatch.setattr(P, "render_many", lambda jobs, theme: (P.render_pdf(text, theme, out) or out for text, out in jobs))
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "zip", "brief": "b"}).json()["slug"]
        for n in ("a.md", "b.md"):
            (T.theme_dir(s) / n).write_text(n)
        r = cl.post(f"/api/themes/{s}/pdfs", json={"names": ["a.md", "b.md", "a.md"]})
        z = zipfile.ZipFile(io.BytesIO(r.content))
        assert r.headers["content-type"] == "application/zip" and sorted(z.namelist()) == ["a.pdf", "b.pdf"]
        assert z.read("b.pdf") == b"%PDF b.md" and (T.theme_dir(s) / "a.pdf").exists()
        for bad in (["chat.json"], ["rounds/digest.md"], ["c.md"], []):
            assert cl.post(f"/api/themes/{s}/pdfs", json={"names": bad}).status_code in (400, 404, 422)
        runner.hub(s).activity = "Generating report"
        runner.hub(s).task = type("Job", (), {"done": lambda self: False})()  # busy
        assert next(t for t in cl.get("/api/themes").json() if t["slug"] == s)["activity"] == "Generating report"
        runner.hub(s).task = None


def test_the_history_can_be_read_in_outputs():
    from app.main import app
    with signed_in(app) as cl:
        s = cl.post("/api/themes", json={"title": "hist", "brief": "b"}).json()["slug"]
        assert cl.get(f"/api/themes/{s}/outputs/rounds/discussion.md").status_code == 404  # no rounds yet
        T.save_round(s, {"n": 1, "order": "sequential", "turns": [turn("A", "first answer")],
                         "review": {"converged": False, "reason": "r", "open": "- cost"}})
        T.save_round(s, {"n": 2, "order": "sequential", "turns": [turn("B", "second answer")]})
        whole = cl.get(f"/api/themes/{s}/outputs/rounds/discussion.md").json()["text"]
        assert whole.index("first answer") < whole.index("second answer") and "## Round review" in whole and "- cost" in whole
        one = cl.get(f"/api/themes/{s}/outputs/rounds/round-02.md").json()["text"]
        assert "second answer" in one and "first answer" not in one
        assert cl.get(f"/api/themes/{s}/outputs/rounds/round-09.md").status_code == 404
        for bad in ("rounds/round-01.json", "rounds/prompts/x.md", "rounds/round-1.md"):
            assert cl.get(f"/api/themes/{s}/outputs/{bad}").status_code == 400
        assert cl.delete(f"/api/themes/{s}/outputs/rounds/discussion.md").status_code == 404  # not deletable
        assert cl.get(f"/api/themes/{s}").json()["outputs"] == []  # not a document


def test_headings_inside_answers_sit_below_the_round_headings():
    text = "# Title\n## Part\n###### Tiny\nText # not a heading\n```py\n# a comment\n```\n#no-space\n   ## Indented"
    assert T.demote_headings(text) == ("### Title\n#### Part\n###### Tiny\nText # not a heading\n```py\n# a comment\n```\n"
                                       "#no-space\n   #### Indented")
    md = T.render_round_md({"n": 1, "order": "sequential", "turns": [turn("A", "# Big\n\nbody")]})
    assert "# Round 1" in md and "## A" in md and "\n### Big" in md and "\n# Big" not in md


def test_the_advisor_plans_a_continuation_after_the_rounds(monkeypatch):
    from app import advisor as A
    t = T.create_theme("Continue test", "Is the bid feasible?")
    slug = t["slug"]
    models = {"claude": {"claude-opus-5-5": ["low", "high"]}}
    p0, _ = A.build_advisor_prompt(t, models)
    assert "continuation" not in p0                                   # before round 1: the plain setup
    T.save_round(slug, {"n": 1, "order": "sequential", "note": "Goal of round 1: first pass",
                        "turns": [turn("Claude", "x"), turn("Gemini", "y")],
                        "review": {"converged": "True", "reason": "done", "agreed": "- Feasible in 12 months",
                                   "outside": "- Exact MCU part from the client"}})
    t = T.update_theme(slug, lambda th: th.update(next_goal="Questions for the client"))
    prompt, _ = A.build_advisor_prompt(t, models)
    assert "this is a continuation" in prompt and "after round 1" in prompt
    assert "Questions for the client" in prompt and "Exact MCU part from the client" in prompt
    assert "Round 1: Claude, Gemini. Note: Goal of round 1: first pass" in prompt and "Converged. done" in prompt

    raw = {"participants": [{"name": "Writer", "backend": "claude", "model": "claude-opus-5-5", "effort": "high", "role": "proposer"},
                            {"name": "Checker", "backend": "claude", "model": "claude-opus-5-5", "effort": "low", "role": "fact_checker"}],
           "discussion_questions": ["Which inputs are missing?"], "rounds": [{"steps": [["Writer"], ["Checker"]], "goal": "List them"}],
           "synthesis": {"template": "summary", "by": "writer", "instruction": "Numbered questions for the client, by topic"}}
    sug = A.normalize(raw, models, [])
    assert sug["synthesis"] == {"template": "summary", "by": "Writer", "instruction": "Numbered questions for the client, by topic"}
    sug |= {"continues_after": 1, "next_goal": "Questions for the client"}
    th = T.update_theme(slug, lambda th: th.update(brief=A._put_block("Is the bid feasible?", "## Questions to answer\n1. Feasible?")))
    th = A.apply(th, sug, ["brief", "participants", "rounds"], [{"q": "Old?", "a": "old answer"}])
    assert "1. Feasible?" in th["brief"]                               # the first block stays
    assert "## Next goal (after round 1)\nQuestions for the client" in th["brief"]
    assert "## Questions to answer next\n1. Which inputs are missing?" in th["brief"] and "old answer" not in th["brief"]
    assert th["synth_hint"]["instruction"].startswith("Numbered questions")
    th = A.apply(th, sug | {"next_goal": "Other goal"}, ["brief"])    # again: replaced, not stacked
    assert th["brief"].count("## Next goal") == 1 and "Other goal" in th["brief"] and "1. Feasible?" in th["brief"]


def test_documents_download_as_one_zip(monkeypatch):
    import io
    import zipfile
    from app import pdf as P
    from app.main import app
    t = T.create_theme("Zip test")
    slug, d = t["slug"], T.theme_dir(t["slug"])
    T.save_round(slug, {"n": 1, "order": "sequential", "note": "", "turns": [turn("Claude", "Round one text")]})
    (d / "summary.md").write_text("# Sum\nok")
    (d / "rounds" / "digest.md").write_text("digest text")
    made = []
    monkeypatch.setattr(P, "render_pdf", lambda text, theme, out: made.append(out) or out.write_bytes(b"%PDF-" + text[:5].encode()))
    monkeypatch.setattr(P, "render_many", lambda jobs, theme: (P.render_pdf(text, theme, out) or out for text, out in jobs))
    c = signed_in(app)
    names = ["summary.md", "rounds/discussion.md", "rounds/round-01.md", "rounds/digest.md"]
    r = c.post(f"/api/themes/{slug}/archive", json={"names": names, "formats": ["md", "pdf"]})
    assert r.status_code == 200 and "documents.zip" in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(z.namelist()) == sorted(["reports/summary.md", "reports/summary.pdf", "history/discussion.md", "history/discussion.pdf",
                                           "history/round-01.md", "history/round-01.pdf", "other/digest.md", "other/digest.pdf"])
    assert "Round one text" in z.read("history/round-01.md").decode() and z.read("other/digest.md") == b"digest text"
    assert not list(d.glob("*.pdf")) and all(not p.exists() for p in made)   # nothing left in the chat folder
    r = c.post(f"/api/themes/{slug}/archive", json={"names": ["summary.md"], "formats": ["md"]})
    assert zipfile.ZipFile(io.BytesIO(r.content)).namelist() == ["reports/summary.md"]
    assert c.post(f"/api/themes/{slug}/archive", json={"names": ["chat.json"]}).status_code == 400
    assert c.post(f"/api/themes/{slug}/archive", json={"names": ["decision.md"]}).status_code == 404
    # with progress: JSON lines, then the zip; a failure comes as a line too
    body = {"names": names, "formats": ["pdf"], "progress": True}
    lines, data = [], c.post(f"/api/themes/{slug}/archive", json=body).content
    while not lines or "size" not in lines[-1]:
        line, data = data.split(b"\n", 1)
        lines.append(json.loads(line))
    assert lines == [*({"done": i, "total": 4} for i in range(5)), {"size": len(data)}]
    assert len(zipfile.ZipFile(io.BytesIO(data)).namelist()) == 4

    def broken(*a):
        raise P.PdfUnavailable("no pango")
    monkeypatch.setattr(P, "render_pdf", broken)
    assert json.loads(c.post(f"/api/themes/{slug}/archive", json=body).content.splitlines()[-1]) == {"error": "no pango"}
    assert c.post(f"/api/themes/{slug}/archive", json=body | {"progress": False}).status_code == 501


def test_a_continuation_adds_to_the_one_list_of_answers():
    from app import advisor as A
    facts = ["The budget is fixed.", "Baseline: 400 NIS/h"]
    sug = {"continues_after": 3, "at": "t1", "next_goal": "Ask the client", "discussion_questions": ["Which part?"], "moderator_facts": facts}
    first = "Intro\n\n<!-- advisor -->\n## Questions to answer\n1. A?\n\n## Moderator's answers\n- The budget is fixed\n- Only the SOW.\n<!-- /advisor -->\n\nMine."

    def rows(b):
        assert b.count("## Moderator's answers") == 1
        return A._rows(A._SECTION.search(b)[1])
    th = A.apply({"brief": first}, dict(sug), ["brief"])
    assert rows(th["brief"]) == ["- The budget is fixed", "- Only the SOW.", "- Baseline: 400 NIS/h"]
    assert "Mine." in th["brief"] and th["brief"].index("Mine.") < th["brief"].index("## Next goal (after round 3)")
    once = th["brief"]
    assert A.apply(th, dict(sug), ["brief"])["brief"] == once                                   # again: no change
    th = A.apply(th, sug | {"moderator_facts": ["Baseline: 450 NIS/h"]}, ["brief"])           # edited, same suggestion
    assert rows(th["brief"])[2:] == ["- Baseline: 450 NIS/h"]
    th = A.apply(th, sug | {"at": "t2", "continues_after": 5, "moderator_facts": ["Due 17 Dec"]}, ["brief"])  # a later one keeps it
    assert rows(th["brief"])[2:] == ["- Baseline: 450 NIS/h", "- Due 17 Dec"] and th["brief"].count("## Next goal") == 1
    # a topic with two lists from before: they become one
    two = first + "\n\n<!-- advisor-next -->\n## Next goal (after round 3)\nG\n\n## Moderator's answers\n- Only the SOW.\n- New one\n<!-- /advisor-next -->"
    th = A.apply({"brief": two}, sug | {"moderator_facts": []}, ["brief"])
    assert rows(th["brief"]) == ["- The budget is fixed", "- Only the SOW.", "- New one"]
    # no list yet; and an old one without markers, followed by the moderator's own text
    assert rows(A.apply({"brief": "Intro"}, dict(sug), ["brief"])["brief"]) == ["- The budget is fixed.", "- Baseline: 400 NIS/h"]
    old = "Intro\n\n## Moderator's answers\n- **Q** yes\n\nMy own ending."
    assert A.apply({"brief": old}, sug | {"moderator_facts": ["New"]}, ["brief"])["brief"].startswith(old.replace("yes\n", "yes\n- New\n"))


def test_several_pdfs_render_in_parallel(tmp_path):
    from app import pdf as P
    try:
        P.render_pdf("x", {}, tmp_path / "try.pdf")
    except P.PdfUnavailable:
        pytest.skip("WeasyPrint's system libraries are missing")
    jobs = [(f"# Doc {i}", tmp_path / f"{i}.pdf") for i in range(3)]
    assert sorted(P.render_many(jobs, {"title": "T"})) == [o for _, o in jobs]
    assert all(o.read_bytes().startswith(b"%PDF") for _, o in jobs)
