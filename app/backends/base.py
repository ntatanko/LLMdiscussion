"""Common interface for the headless CLI backends."""
from __future__ import annotations

import asyncio
import json
import os
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Literal

from ..sandbox import cli_kwargs, wrap_cmd

Access = Literal["readonly", "paste", "full"]

# macOS ARG_MAX is ~1 MiB; keep a safe margin for env + other args.
MAX_ARG_PROMPT = 800_000


@dataclass
class TurnRequest:
    prompt: str
    cwd: Path
    model: str
    effort: str
    access: Access
    timeout_s: float = 1200
    system_prompt: str | None = None  # replaces the CLI's default system prompt where supported


@dataclass
class Event:
    """kind: text (delta), tool (activity line), done (final), error."""
    kind: str
    text: str = ""
    data: dict = field(default_factory=dict)


class Backend:
    name: str = "base"

    def build_cmd(self, req: TurnRequest, prompt_arg: str) -> tuple[list[str], bytes | None]:
        raise NotImplementedError

    def parse_line(self, obj: dict) -> list[Event]:
        raise NotImplementedError

    async def stream(self, req: TurnRequest, procs: set) -> AsyncIterator[Event]:
        prompt_arg = req.prompt
        if len(prompt_arg.encode()) > MAX_ARG_PROMPT:
            pfile = req.cwd / "rounds" / ".prompt-overflow.md"
            pfile.parent.mkdir(parents=True, exist_ok=True)
            pfile.write_text(req.prompt)
            prompt_arg = (
                f"Your full instructions are in the file {pfile}. Read the whole file "
                "first (it is long; read it in parts if needed), then follow it exactly."
            )
        cmd, stdin_bytes = self.build_cmd(req, prompt_arg)
        proc = await asyncio.create_subprocess_exec(
            *wrap_cmd(cmd, self.name),
            cwd=str(req.cwd),
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # own process group so cancel kills children too
            limit=16 * 1024 * 1024,
            **cli_kwargs(self.name),  # container mode: the agent user's environment
        )
        procs.add(proc)
        stderr_chunks: list[bytes] = []

        async def drain_stderr():
            assert proc.stderr
            while chunk := await proc.stderr.read(65536):
                stderr_chunks.append(chunk)

        err_task = asyncio.create_task(drain_stderr())
        if stdin_bytes is not None and proc.stdin:
            proc.stdin.write(stdin_bytes)
            await proc.stdin.drain()
            proc.stdin.close()

        got_done = False
        try:
            async with asyncio.timeout(req.timeout_s):
                assert proc.stdout
                async for raw in proc.stdout:
                    line = raw.decode(errors="replace").strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    for ev in self.parse_line(obj):
                        if ev.kind in ("done", "error"):
                            got_done = True
                        yield ev
                await proc.wait()
        except TimeoutError:
            kill_proc(proc)
            yield Event("error", f"Timed out after {int(req.timeout_s)} s")
            got_done = True
        finally:
            procs.discard(proc)
            # always end the whole process group: a CLI that exited may leave tool or MCP children behind
            kill_proc(proc)
            await err_task
        if not got_done:
            err = b"".join(stderr_chunks).decode(errors="replace").strip()
            if proc.returncode in (-signal.SIGTERM, -signal.SIGKILL, 128 + signal.SIGTERM, 128 + signal.SIGKILL):
                yield Event("error", "Cancelled")
            else:
                yield Event("error", f"{self.name} exited with code {proc.returncode}: {err[-2000:]}")


def kill_proc(proc: asyncio.subprocess.Process, grace_s: float = 5.0) -> None:
    """SIGTERM the CLI's process group, then SIGKILL whatever is still there after grace_s."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return

    def hard_kill():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        asyncio.get_running_loop().call_later(grace_s, hard_kill)
    except RuntimeError:  # no loop (called from a thread): TERM only
        pass
