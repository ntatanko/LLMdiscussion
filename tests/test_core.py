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
    yield tmp_path / "chats"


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
    seq = build_turn_prompt(t, d, p1, prev, 2, "sequential", "be brief", cur, None)
    assert "PINNED-CONTENT" in seq and "`context/other.txt`" in seq and "CURRENT-TURN" in seq
    assert "cross-reviewing" in seq and "be brief" in seq and "Is X better than Y?" in seq
    par = build_turn_prompt(t, d, p1, prev, 2, "parallel", "", cur, None)
    assert "CURRENT-TURN" not in par and "independently" in par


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

    with TestClient(app) as cl:
        slug = cl.post("/api/themes", json={"title": "api"}).json()["slug"]
        r = cl.post(f"/api/themes/{slug}/files", files=[("files", ("a.md", b"hello"))])
        assert r.json()["saved"] == ["context/a.md"]
        T.save_round(slug, {"n": 1, "order": "sequential", "note": "", "turns": [turn("Claude", "orig")]})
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
