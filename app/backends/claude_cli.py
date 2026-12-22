"""Claude Code CLI backend: `claude -p --output-format stream-json`."""
from __future__ import annotations

from .base import Backend, Event, TurnRequest

# Always offered; the first one is the UI's default. app/models.py adds what the CLI itself lists.
CLAUDE_MODELS = [
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5"},
    {"id": "claude-opus-5-6", "label": "Claude Opus 5.6"},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
    {"id": "claude-haiku-5-5", "label": "Claude Haiku 5.5"},
    {"id": "claude-fable-5-2", "label": "Claude Fable 5.2"},
]
CLAUDE_EFFORTS = ["low", "medium", "high", "xhigh", "max"]


class ClaudeBackend(Backend):
    name = "claude"

    def build_cmd(self, req: TurnRequest, prompt_arg: str):
        tools = {"readonly": "Read,Grep,Glob", "paste": "", "full": "Read,Grep,Glob,Write,Edit"}[req.access]
        if req.web:  # search only, not WebFetch: no model-made URL is opened (agy's plan mode refuses that too)
            tools = f"{tools},WebSearch".lstrip(",")
        cmd = [
            "claude", "-p",
            "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--model", req.model,
            *([] if req.effort == "default" else ["--effort", req.effort]),  # "default": it has no effort setting
            "--tools", tools,
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--setting-sources", "",  # don't pull in the user's CLAUDE.md / hooks / plugins
        ]
        if req.web:
            cmd += ["--allowedTools", "WebSearch"]  # headless: nobody can answer a permission prompt
        if req.access == "full":
            cmd += ["--permission-mode", "acceptEdits"]
        if req.system_prompt:  # lean discussion prompt instead of Claude Code's coding-agent prompt
            cmd += ["--system-prompt", req.system_prompt]
        # Prompt goes over stdin: no ARG_MAX limit for Claude.
        return cmd, req.prompt.encode()

    def parse_line(self, obj: dict) -> list[Event]:
        t = obj.get("type")
        if t == "stream_event":
            ev = obj.get("event", {})
            if ev.get("type") == "content_block_delta":
                d = ev.get("delta", {})
                if d.get("type") == "text_delta":
                    return [Event("text", d.get("text", ""))]
            return []
        if t == "assistant":
            out = []
            for block in obj.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    inp = block.get("input", {})
                    detail = inp.get("file_path") or inp.get("pattern") or inp.get("path") or inp.get("query") or ""
                    out.append(Event("tool", f"{block.get('name')} {detail}".strip()))
            if out:
                # text before a tool call is a preamble; mark a break in the live view
                out.append(Event("text", "\n\n"))
            return out
        if t == "result" or ("duration_api_ms" in obj and "usage" in obj):
            usage = obj.get("usage", {}) or {}
            fresh = usage.get("input_tokens", 0) or 0
            cread = usage.get("cache_read_input_tokens", 0) or 0
            cwrite = usage.get("cache_creation_input_tokens", 0) or 0
            data = {
                "input_tokens": fresh + cread + cwrite,  # everything the model read
                "fresh_input_tokens": fresh,
                "cache_read_tokens": cread,
                "cache_write_tokens": cwrite,
                "output_tokens": usage.get("output_tokens", 0),
                "thinking_tokens": (usage.get("output_tokens_details") or {}).get("thinking_tokens", 0),
                "duration_s": (obj.get("duration_ms") or obj.get("duration_api_ms") or 0) / 1000,
                "api_error_status": obj.get("api_error_status"),
            }
            if obj.get("is_error") or obj.get("subtype", "success") not in ("success", None):
                return [Event("error", str(obj.get("result") or obj.get("subtype")), data)]
            return [Event("done", obj.get("result") or "", data)]
        return []
