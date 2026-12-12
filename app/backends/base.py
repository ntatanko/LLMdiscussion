"""Common interface for the headless CLI backends."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Literal

from ..sandbox import agent_session, cli_kwargs, wrap_cmd

Access = Literal["readonly", "paste", "full"]

# A prompt passed as one command-line argument (agy --print=...) is capped by Linux at
# MAX_ARG_STRLEN = 128 KiB per argument (macOS: ~1 MiB for all of them). Above this the
# prompt goes to a file the CLI is told to read. Backends that use stdin (claude) are not affected.
MAX_ARG_PROMPT = 120_000


@dataclass
class TurnRequest:
    prompt: str
    cwd: Path
    model: str
    effort: str
    access: Access
    timeout_s: float = 1200
    web: bool = False  # the chat allows web search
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
        # agent_session: when the last call of this CLI's user ends, any process it left
        # behind (nohup, setsid: outside the process group) is killed too.
        with agent_session(self.name):
            async for ev in self._stream(req, procs):
                yield ev

    async def _stream(self, req: TurnRequest, procs: set) -> AsyncIterator[Event]:
        cmd, stdin_bytes = self.build_cmd(req, req.prompt)
        pfile = None
        proc = err_task = exit_watch = None
        stderr_chunks: list[bytes] = []
        got_done = False
        try:
            if stdin_bytes is None and len(req.prompt.encode()) > MAX_ARG_PROMPT:
                # one file per call: parallel turns in the same folder must not overwrite each other's
                pfile = req.cwd / "rounds" / f".prompt-overflow-{uuid.uuid4().hex[:8]}.md"
                pfile.parent.mkdir(parents=True, exist_ok=True)
                pfile.write_text(req.prompt)
                pfile.chmod(0o644)  # the CLI runs as its own user
                cmd, stdin_bytes = self.build_cmd(req, (
                    f"Your full instructions are in the file {pfile}. Read the whole file first, "
                    "with as few tool calls as you can (all of it at once if your tool allows), then "
                    "follow it exactly. Reading this one file is allowed even where the instructions "
                    "say not to use tools."))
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

            async def drain_stderr():
                assert proc.stderr
                while chunk := await proc.stderr.read(65536):
                    stderr_chunks.append(chunk)

            err_task = asyncio.create_task(drain_stderr())

            async def close_when_exited():
                # the CLI died without a final event, but an escaped child holds its pipes:
                # don't wait for the turn timeout, close them shortly after the CLI exits
                while proc.returncode is None:
                    await asyncio.sleep(0.5)
                await asyncio.sleep(2)
                _close_pipes(proc)

            exit_watch = asyncio.create_task(close_when_exited())
            # everything that waits on the CLI, the prompt over stdin included, is under the timeout
            async with asyncio.timeout(req.timeout_s):
                if stdin_bytes is not None and proc.stdin:
                    try:
                        proc.stdin.write(stdin_bytes)
                        await proc.stdin.drain()
                        proc.stdin.close()
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # the CLI exited early: its exit code and stderr tell why, below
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
                    if got_done:
                        # the final event is in: stop reading. A child that escaped the process
                        # group may still hold stdout/stderr open, and EOF (and asyncio's
                        # proc.wait(), which waits for the pipes too) would only come when it exits.
                        _close_pipes(proc)
                        break
                try:
                    await asyncio.wait_for(proc.wait(), 10 if got_done else None)
                except TimeoutError:
                    pass  # answered but won't exit: killed below
        except TimeoutError:
            if proc:
                kill_proc(proc)
            if not got_done:  # the answer was complete: a CLI slow to exit is no reason to fail it
                yield Event("error", f"Timed out after {int(req.timeout_s)} s")
            got_done = True
        finally:
            if pfile:
                pfile.unlink(missing_ok=True)
            if exit_watch:
                exit_watch.cancel()
            if proc:
                procs.discard(proc)
                # always end the whole process group: a CLI that exited may leave tool or MCP children behind
                kill_proc(proc)
                if proc.returncode is not None and err_task and not got_done:
                    # the CLI died: read what it still had to say on stderr before closing the pipes
                    try:
                        await asyncio.wait_for(asyncio.shield(err_task), 2)
                    except (TimeoutError, asyncio.CancelledError):
                        pass
                if proc.returncode is not None:
                    _close_pipes(proc)  # the CLI is gone: anything still holding its pipes is a leftover
            if err_task:
                # a child that keeps stderr open must not keep the chat busy forever
                try:
                    await asyncio.wait_for(err_task, 2)
                except (TimeoutError, asyncio.CancelledError):
                    err_task.cancel()
        if not got_done and proc:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 6)
                except TimeoutError:
                    pass
            err = b"".join(stderr_chunks).decode(errors="replace").strip()
            if proc.returncode in (-signal.SIGTERM, -signal.SIGKILL, 128 + signal.SIGTERM, 128 + signal.SIGKILL):
                # after Stop the runner replaces this with "Cancelled"
                sig = signal.Signals(proc.returncode % 128 if proc.returncode > 0 else -proc.returncode).name
                yield Event("error", f"{self.name} was killed ({sig}). If you didn't press Stop, the machine or "
                                     f"container may be out of memory. {err[-2000:]}".strip())
            else:
                yield Event("error", f"{self.name} exited with code {proc.returncode}: {err[-2000:]}")


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close our ends of the CLI's stdout/stderr pipes (asyncio has no public call for this)."""
    tr = getattr(proc, "_transport", None)
    for fd in (1, 2):
        pipe = tr.get_pipe_transport(fd) if tr else None
        if pipe:
            pipe.close()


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
