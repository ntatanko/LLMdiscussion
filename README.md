# LLM Discussion

A local web app for moderated discussions between Claude and Gemini (and other models). You start a chat, add files, choose 2–4 participants (CLI, model, effort, role) and run rounds. After each batch of rounds you decide what happens next.

- **Claude** runs through the `claude` CLI (`claude -p --output-format stream-json`).
- **Gemini** runs through Antigravity's `agy` CLI (`agy --print … --output-format stream-json`). Any model listed by `agy models` can be used.

## Run

```bash
cd ~/projects/LLMdiscussion
uv run uvicorn app.main:app --port 8765
```

Then open http://localhost:8765.

## Run isolated (Docker)

The container sees only `./chats`. Your home folder, SSH keys, other projects and personal Claude/agy settings stay outside. The model CLIs run as an unprivileged `agent` user on a per-turn copy of the chat:
- **Hybrid read-only / Paste only:** the copy is fully read-only, so writes are refused by the OS rather than reverted afterwards.
- **Full agent:** only `work/` is writable, and new or changed files there are copied back to the chat after the turn.

The UI is published on `127.0.0.1` only.

One-time setup:

1. On your Mac, create a long-lived Claude token and put it in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...` (see `.env.example`):
   ```bash
   claude setup-token
   ```
2. Build and start the container:
   ```bash
   docker compose up -d --build
   ```
3. Sign in to agy inside the container. It prints a URL; open it, then paste the code back. The login is kept in the `agy-auth` volume.
   ```bash
   docker compose exec -u agent app agy login --no-browser
   ```

Then open http://localhost:8765. To stop the container:

```bash
docker compose down
```

To check agy's login:

```bash
docker compose exec -u agent app agy login --status
```

Don't run the local server (`uv run uvicorn …`) and the container at the same time: they share `chats/` and port 8765.

## How it works

Each chat is a folder in `chats/<slug>/`:

| Path | What it holds |
|---|---|
| `chat.json` | Title, topic, participants, file-access mode, pinned files, status |
| `context/` | Your files (drag and drop in Setup). Pinned ones are pasted into every prompt; PDFs are converted to text |
| `work/` | Drafts the models write in *Full agent* mode |
| `rounds/round-NN.json` / `.md` | Each round's turns: JSON is the source of truth, Markdown is the readable copy |
| `rounds/digest.md` | Optional compressed history that replaces rounds 1–N in later prompts |
| `summary.md`, `decision.md`, `action-items.md` | Synthesis outputs |
| `.git/` | Tracks `context/` and `work/`. Read-only modes revert any file change a model makes; Full-agent mode commits it |

**Turns are stateless.** Every turn is a fresh CLI call whose prompt is rebuilt from the transcript. Editing or dropping a turn, swapping a model, or changing a role all take effect in the next round.

**Turn order** is chosen per batch:
- *Sequential:* each participant sees the earlier turns of the same round.
- *Parallel:* everyone answers independently, and the next round starts with cross-review.

**File access** is set per chat:
- *Hybrid read-only (default):* pinned files are pasted into the prompt, and the models can open the rest of the folder with read-only tools.
- *Paste only:* the models get only the pinned files and no tools.
- *Full agent:* the models may also write to `work/`.

The **decision bar** offers:
- Run N more rounds, with a moderator note and a turn order.
- Edit participants.
- Edit or drop any turn (edit/drop links on each card).
- Delete the last round to re-run it.
- Compress rounds 1–N into a digest.
- Synthesize and finish: a chosen model writes a summary, decision record or action items.

## Notes

- Claude in read-only mode gets only `Read, Grep, Glob`. `agy` has no hard tool switch in print mode, so read-only for agy relies on the prompt plus the automatic git revert after each turn.
- Claude turns run with `--setting-sources ""`, so your personal CLAUDE.md, hooks and plugins don't leak into the discussion.
- Prompts longer than about 800 KB are passed to agy as a file (macOS argument limit).

## Tests

```bash
uv run pytest -q
```
