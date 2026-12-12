# LLM Discussion

Local web app for moderated Claude × Gemini discussions: FastAPI + plain JS, runs in Docker at http://localhost:8765. Claude runs through the `claude` CLI, Gemini through `agy`. The UI says "chat"; the code still says "theme".

- How it works: `README.md`

## Rules

- **Secrets:** reading `.env` and `chats/.app-secret` is denied in `.claude/settings.json`. Never show their values or read them another way. The one approved exception is `scripts/api.py`, which uses the app token without printing it; don't change it to show the token. Don't print log lines containing `token=` (the sign-in link), and don't run `docker compose config` (it prints the values from `.env`).
- **Before rebuilding or restarting the container**, run `grep -l '"status": "running"' chats/*/chat.json`. If a chat is running, wait.
- Don't run a local uvicorn next to the container: they share `chats/` and port 8765.
- **Test:** `uv run pytest -q` and `node --check web/app.js`. Then `docker compose up -d --build` and reload the page (web files are baked into the image).
- **Call the app's API** with `python3 scripts/api.py GET /api/themes` (add a JSON body as the last argument for writes).
- Raise `?v=` in `web/index.html` on every web change.
- Only stop programs you started. Only delete your own temporary chats and projects (name them `zz tmp …`) and their `chats/.trash` copies.
- Never run `git clean` with `-x` or `-X`: it deletes the files git ignores, including `chats/` and `.env`.
- **Commits:** use the git identity set in this repo, push over SSH, keep the Co-Authored-By line.
- No personal data in the code or in requests to outside services.
