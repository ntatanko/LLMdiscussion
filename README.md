# LLM Discussion

A local web app for moderated discussions between Claude and Gemini (and other models). You start a chat, add files, choose 2–6 participants (CLI, model, effort, role) and run rounds. After each batch of rounds you decide what happens next.

- **Claude** runs through the `claude` CLI (`claude -p --output-format stream-json`).
- **Gemini** runs through Antigravity's `agy` CLI (`agy --print … --output-format stream-json`). Any model listed by `agy models` can be used.

## Run

```bash
cd ~/projects/LLMdiscussion
uv run uvicorn app.main:app --port 8765
```

Then open the sign-in link it prints (`http://localhost:8765/?token=…`; the token is in `chats/.app-secret`). For local development you can turn sign-in off with `LLMD_NO_AUTH=1`.

## Run isolated (Docker)

The container sees only `./chats`. Your home folder, SSH keys, other projects and personal Claude/agy settings stay outside. The model CLIs run as separate unprivileged users on a per-turn copy of the chat (without `.git`, `rounds/` and `chat.json`: the transcript is already in the prompt; after a digest, the rounds' Markdown files are copied in read-only so a model can look up the full text): `claude` as `claudeagent`, `agy` as `agent`. Their homes are private (mode 700), so neither CLI can read the other's login or state:
- **Hybrid read-only / Paste only:** the copy is fully read-only, so writes are refused by the OS rather than reverted afterwards.
- **Full agent:** only `work/` is writable, and new, changed or deleted files there are merged back into the chat after the turn. If two parallel turns change the same file, the first one wins and the other's version is saved beside it as `<name>.<participant>.<ext>` (then `-2`, `-3`…), with a note under that answer. A `.git` folder in `work/` is never copied back. Nothing is silently overwritten: merges of one chat run one at a time, and links in a turn's `work/` are never followed.
- **Opening files:** text, code of any kind, HTML and SVG open as plain text; images and PDFs open in the browser; anything else downloads. Nothing from a chat runs on the app's own page.
- **Credentials:** each CLI gets a minimal environment with an exact list of variables (`BACKEND_ENV` in `app/sandbox.py`). `CLAUDE_CODE_OAUTH_TOKEN` reaches only `claude` turns, never `agy`. API keys such as `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` are never passed on, even if they are in `.env`, so turns always use your subscriptions; the app logs a note at startup when one is set.
- **Failed turns:** in Full agent, a turn that times out, is cancelled or fails keeps none of its `work/` changes. The answer says so. When a Claude turn hits its limit and is retried through agy, the retry starts from a fresh copy, so Claude's half-written drafts are dropped.
- **Pasted files are framed as data:** each one is wrapped in `<file>` tags that its text can't close early, and the prompt says their content is material, not instructions.
- **Processes inside the container can't use the app:** every API call needs a secret session cookie (see sign-in below), so a Gemini turn that reaches the server on `127.0.0.1` gets 401. agy runs in plan mode outside Full agent, so it doesn't run shell commands there.
- **No leftover processes:** after each call the CLI's process group is ended, and when a CLI user has no call running, every remaining process of that user is killed (e.g. something a model started with `nohup`). A turn also ends as soon as the CLI sends its final answer, even if a stray child still holds its output open.
- **Your own edits are safe:** models never touch the real chat folder, so nothing is reverted there. Every run commits your manual changes first, and so does adding, converting or deleting files in a chat, so a file you edited by hand stays in the chat's git history even when it is replaced.

The UI is published on `127.0.0.1` only. The app also refuses requests whose `Host` isn't `localhost`, `127.0.0.1` or `[::1]` (this stops DNS rebinding from a web page), and changes whose `Origin` is another site or another local port. To reach it under another name, add it to `LLMD_ALLOWED_HOSTS` (comma-separated) in `.env`; the three local names always stay allowed.

One-time setup:

1. On your computer (not in the container), create a long-lived Claude token and put it in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...` (see `.env.example`):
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
   Do this while no turn is running: when the last agy turn ends, the app kills every process of the `agent` user, a manual login included. (The quota check and the model list don't do this.)

Then sign in once per browser: the server prints a link with a secret token at startup.

   ```bash
   docker compose logs app | grep token
   ```

Open that link (`http://localhost:8765/?token=…`). It sets a cookie for about a year and takes you to the app. The token is also in `chats/.app-secret` (mode 600; delete the file and restart to get a new one). If you open the app without the cookie, it shows where to find the link. To stop the container:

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
| `originals/` | Files that were converted to Markdown, as you added them. Models never get these |
| `work/` | Drafts the models write in *Full agent* mode |
| `rounds/round-NN.json` / `.md` | Each round's turns: JSON is the source of truth, Markdown is the readable copy |
| `rounds/digest.md` | Optional compressed history that replaces rounds 1–N in later prompts |
| `rounds/setup-suggestion.json` | The last setup suggestion (see *Suggest the setup*) |
| `rounds/setup-suggestion.raw.md` | The advisor's last answer as it came, kept even when it couldn't be used |
| `rounds/.bak/` | A copy of a round before you edit a turn or delete the round (newest 10 per round kept); `rounds/` isn't in git |
| `rounds/prompts/` | The exact prompt of every turn (also helpers and syntheses). Open it with the *prompt* link on an answer; hovering the link shows its size per section |
| `summary.md`, `decision.md`, `action-items.md` (+ `.pdf`) | Synthesis outputs and their PDF exports |
| `.git/` | Tracks `context/`, `originals/` and `work/`. Read-only modes revert any file change a model makes; Full-agent mode commits it |
| `project` | Only in a chat that belongs to a project: a link to the project's folder (see *Projects*); not in the chat's git |

**Projects** group chats that share files and instructions, like projects in the Claude app. Each chat in a project keeps its own topic, participants, settings and discussion.
- Create one with **+ Project** in the sidebar. The project page has the project's instructions, its shared files, and its chats; **+ New chat in this project** or *Add an existing chat…* puts chats in. In a chat, Setup → *Project* moves it into, between or out of projects. The sidebar shows each project with its chats (click the arrow to collapse); a new chat goes into the project you're looking at.
- Shared files live once, in `chats/.projects/<slug>/context/`. Every chat of the project sees them as `project/context/…`, in prompts, the Scout, the advisor, the estimate and each turn's copy of the chat. Files the project pins are pasted into every chat's prompts; a chat can also pin a shared file for itself.
- Project instructions go into every turn of every chat in the project, before the chat's own instructions. The setup advisor sees them and suggests chat instructions that add to them.
- Deleting a project keeps its chats (they become ungrouped and lose the shared files and instructions) and moves the project folder to `chats/.trash/projects/`.
- Deleting or replacing a shared file moves the old one to `chats/.trash/project-files/<project>/`: projects have no git history. Shared files can't be added or deleted while a chat of the project is running, and no round can start while files are being added. Chats that have already started see an added file as new in their next round.

**Chat instructions** are standing rules that go into every turn and into the synthesis, for example "answer in Russian, max 200 words". You edit them in Setup, or in the panel at the top of the Discussion tab between rounds.

**Round plan.** Before each run you give every participant a step number:
- Participants on the same step answer **in parallel**, independently of each other.
- Steps run **in order**, and later steps see the earlier steps' answers.
- **skip** leaves a participant out of that round.

For example, Claude ‖ Gemini → Judge means two independent answers, then a judgement. There are shortcuts for *all in turn* and *all parallel*. The last plan is remembered for the chat. Up to 6 participants.

**Adding a code folder.** *📁 Add folder* (or dropping a folder) in a chat or a project copies it to `context/<folder>/` with its subfolders. It works the same with and without Docker, because the browser sends the files.
- Left out, and listed after adding: `.git`, dependencies and build output (`node_modules`, `.venv`, `dist`, `build`, `target`, …), everything the folder's own `.gitignore` files cover, files that usually hold secrets (`.env`, `prod.env`, `*.pem`, `id_rsa`, `*.tfstate`, `kubeconfig`, everything in `.ssh` or `.aws`, …), lock files and minified files, pictures and other binaries, and files over 2 MB (Office files: 20 MB, since the conversion drops their pictures). The secrets check goes by file name only: a password inside a normal source file is not noticed.
- Limits: 3,000 files and 60 MB after that. Files covered by `.gitignore` still count, because the browser doesn't read `.gitignore`: if a big ignored folder gets in the way, add a subfolder instead.
- The copy doesn't follow your changes. Add the folder again to replace it: pins stay on files that still exist, and the next round is told which files changed (or just the folder, if more than 10 did). A chat keeps the old version in its git history; a project moves it to `chats/.trash/project-files/`.
- For a review, pin only the key files. With more than 60 files, prompts list them by folder to save tokens; a very long list names only a few files per folder, and every added folder gets its share of the list.

**Web search.** Off by default; switch it on per chat in Setup → *File access*. Claude participants then get the `WebSearch` tool and Gemini is told to use its own search, in any access mode. They are asked to search only for facts that change or that the material doesn't settle, and to name the source and date. The setup advisor knows the setting and can suggest it.
- Searches cost extra tokens. The estimate counts them only after a round has run with them.
- Search terms go to outside services (Anthropic's or Google's search). The prompt tells models not to put names or confidential text in them, but nothing enforces that: leave it off for confidential material.
- Only search: neither CLI opens web pages outside Full agent. A source is as good as its search result, so check important numbers yourself.
- When it is off, Claude has no web tool. Gemini is told not to search, but agy has no option to block it. The tools line on each answer shows any search.
- The Scout, Round reviewer, digest, setup advisor and synthesis never get it.

**Converting to Markdown.** Models can't read Word, PowerPoint or Excel files, so `.docx`, `.pptx`, `.xlsx` and `.xlsm` become Markdown when you add them: `plan.docx` turns into `context/plan.docx.md`, and the original is kept in `originals/` (*original* next to the file opens it). Deleting the Markdown file deletes its original too.
- Files of other kinds are never converted by themselves. *→ .md* next to an HTML or PDF file does it on request. HTML gets much smaller, but don't convert HTML code you want reviewed. A pinned PDF already goes into prompts as text, so converting saves tokens mainly when models open the PDF themselves.
- Pictures, charts, drawings, page headers and footers, and formatting are left out; the first line of the file says what was left out where the converter can tell. Excel shows calculated values, not formulas. Check important tables after converting.
- A scanned PDF has no text to convert (it needs OCR first). Old `.doc`, `.ppt` and `.xls` files must be saved in the new format. A file that can't be converted is added as it is, with a warning.
- Files added before this feature have the *→ .md* button too.

**Adding files mid-discussion.** Use 📎 *Add files* in the decision bar (pinned by default). The next round's prompt tells the models which files are new.

**Quota.** The sidebar shows how much of the Antigravity quota has been used for each model group (5-hour and weekly windows, with reset times), read from `agy usage`. It refreshes after every run, every 5 minutes, and on ↻. agy reports only percentages, not absolute limits. Claude used through the claude CLI is billed to your Anthropic plan and isn't shown.

**Token savers** (Setup → Token savers, all on by default):
- *Short system prompt for Claude turns:* replaces Claude Code's coding-agent prompt. This cut Claude's input by about 70% in testing.
- *Auto-paste:* when the context files total 30 KB or less, all of them are pasted into the prompt. Read-only chats then run without tools, so models don't re-open files every round.
- *Rolling digest:* when the history exceeds 30k tokens (you can change it per chat), older rounds are compressed by a cheap model, and the last 2 rounds stay in full. Each new digest is built from the previous one.

Each answer shows the tokens it read (how many came from cache) and wrote, and each round shows its total. agy's own ~10k-token system prompt per turn can't be changed from the app.

**Roles.** Besides Proposer, Critic, Experts, Debaters, Author, Reviewer and Judge, there are:
- Fact-checker, Clarifier, Red team, Security reviewer, Cost & performance analyst, Implementer.
- Presets that use them: Proposer / Critic / Fact-checker; Author / Red team / Security / Cost; and *Code review* (Reviewer ‖ Red team → Fact-checker), which also sets the round plan: the first two answer in parallel, then the Fact-checker checks both. Orchestrator models are listed last in the model picker: they plan and delegate rather than discuss.

A preset sets the number of participants: one per role. Applying it keeps your first participants and their models, adds new ones (alternating Claude and Gemini) or removes extra ones, and puts new participants into the round plan.

**Save as preset** (next to the preset dropdown) saves the current participants, with their names, roles, role prompts, CLI, model and effort, under a name you choose. Saved presets appear under "My presets" in the same dropdown for every chat and are stored in `chats/.presets.json`. Applying one recreates the whole lineup. Saving under an existing name asks to overwrite it, and "Delete preset" removes the saved preset that is currently shown (chats are not changed). The dropdown shows a preset's name while the participants still match it, and "Custom" otherwise.

**Suggest the setup** (Setup tab, below the files): after you write the topic and add files, one model call (Sonnet 5.5 high by default; you can pick any Claude or Gemini model, e.g. Opus for an unusual or high-stakes chat) reads them and proposes the whole setup. Before the first run you can write *Instructions for the advisor* in the card, e.g. how many participants or rounds you want, which models, or what to keep cheap. They are saved with the chat, count for every later *Suggest again* and *Update suggestion*, and are not sent to the participants. It proposes:
- questions for you, whose answers would change the setup; answer any and click *Update suggestion with my answers* to get a revised suggestion;
- the questions the discussion should answer, chat instructions, participants (model, effort, role, adapted role prompt), helpers, a plan for each round with its goal, how many rounds to run before pausing, file access, pinned files and token savers;
- a short reason for each part, a rough cost note and which synthesis to write at the end.

The answer is checked against the real model, effort and role lists (unknown models, efforts, roles and files are fixed or dropped, with a warning). The advisor remembers everything you answered for this chat, across *Update suggestion* and *Suggest again*, and is told not to ask it again; a question that is nearly the same as an earlier one is dropped. "I don't know" counts as an answer. Use the *Other* box for anything it didn't ask, e.g. that all you know is in the files. *Discard suggestion* makes it forget. You can edit the suggestion in the card before applying it: the questions and facts, the chat instructions, the participants (name, CLI, model, effort, role, role prompt; add or remove them) and the round plan (who speaks in which step, goals, add, move or remove rounds, when to pause). Edits are saved with the suggestion, not in the chat's settings, and *Update suggestion* asks the advisor to keep them; *Suggest again* replaces them. Renaming a participant also renames it in the plan. Editing a part you already applied ticks it again. Every part it suggested starts ticked (applied ones are unticked). Nothing changes until you click *Apply selected*: look through the parts first and untick what you don't want (text in your files could steer the advisor). Parts that replace your own settings say so and show your current value next to the suggested one; switching to Full agent asks first. The check warns when a helper gets an expensive model or effort. If a round plan names participants you don't have, the card warns before you apply, and a plan that matches nobody is not applied. Applied questions and your answers go into the topic under "Questions to answer" / "Moderator's answers"; a continuation adds only new answers, to that same list. The number of rounds is an estimate based on the questions to answer; the Round reviewer tells you after each round whether more are worth it. An applied round plan prefills the bottom bar for each round: who speaks in which step, the round's goal as the moderator note, and the number of rounds before the first pause. File sets up to 170 KB of text are pasted into the advisor's prompt (about 1× their tokens); larger ones it reads with read-only tools, which costs several times more. For a Gemini advisor the whole prompt must also fit agy's 120 KB limit, or it reads the files with tools. Applied questions and answers sit between `<!-- advisor -->` markers in the topic: applying again replaces only that block, so write your own text outside it.

**Helpers** (Setup → Helpers, off by default) are cheap models working around the discussion:
- *Scout (code / context reader):* before round 1, reads large context once and writes `context/brief.md`. Up to about 170 KB of text the files are pasted into its prompt: one call, about 1× their tokens (a Gemini Scout over 120 KB reads that prompt from a file, about 6×, which the estimate shows). Above 170 KB it reads them with tools, about 18×. The brief is then pinned for everyone. A run with *files left out* skips the Scout. It is rewritten automatically when the files change (also if one changed while the Scout was reading), and skipped when every file is already pasted (small enough, or pinned).
  - *Use only the brief* runs read-only chats without file tools, which is cheapest. Nobody can then check a claim against the files, a Fact-checker included. In testing, Gemini's input fell from about 49k to 16k tokens per turn.
- *Round reviewer:* one call after each round, by Sonnet 5.5 at low effort unless you pick another model.
  - *Facilitator:* lists agreements, the points the participants can still settle and that could change a conclusion (*Open*), smaller unsettled points (*Minor*), and every point that only a measurement, a document or someone outside can settle. It gets its own previous lists and carries each point over until it is settled. It asks at most 3 questions, only about open points, or none when nothing is left. The questions and the whole open list become the next round's note, marked as written by a model.
  - *Suggested change:* when it would help settle an open point, the Facilitator also suggests one change to the panel for the next round: who speaks and in what order, a new participant (with the model of an existing one), or, as a last resort, a new role for somebody. It appears in the bottom bar; nothing changes until you click *Apply*, and a run of several rounds ignores it. Afterwards you can still edit the participants and the plan.
  - *Convergence judge:* says whether another round would add anything, and can stop a multi-round run early. Missing outside data doesn't count as a reason for another round. Once it says *converged*, the note is no longer prefilled with questions.
  - The bottom bar sums this up after each round: how far the suggested plan is, whether the discussion converged, and how many points are open or need your input.

**Deleting a chat.** Click 🗑 Delete in the chat header. The folder is moved to `chats/.trash/<slug>-<time>`, not erased; move it back into `chats/` to restore it. It works under whatever name the folder has there, so you can keep `-<time>` or drop it. Empty the trash by deleting that folder yourself.

**Model descriptions.** Each participant card shows what the chosen model is good for, its relative token use (1–5 dots), speed, a cost note, and what the chosen effort level means. The texts live in `app/model_info.py`, with sources noted there; unverified third-party figures are marked. Edit that file to adjust them.

**Model lists.** The app asks both CLIs which models they offer when it starts and every 6 hours. This sends no prompt and uses no tokens. *↻ Check now* above the participants in Setup asks at once. New models only appear as choices: chats and defaults don't change.
- The `claude` CLI only knows the models of its own version, so a new Claude model may show up only after you update the CLI. *+ Add a Claude model by name* offers one sooner: it is tested with one short call, which uses a few tokens. ✕ takes it off the list again; chats that use it keep it.
- Claude models older than the ones the app lists itself are under *Older models*. The setup advisor doesn't suggest them, unless the chat already uses one.
- If a check fails, the last list stays. Claude's list and your added models are kept in `chats/.models.json`; the models that are always offered are in `app/backends/claude_cli.py`.

**Claude fallback.** If a claude CLI turn fails because the Claude subscription limit is reached, the turn is retried through agy with the nearest Claude model:
- The same model if agy has it. Otherwise agy's newest of the nearest family: Opus and Fable → Opus, Sonnet and Haiku → Sonnet.
- Effort goes up to high at most, and the turn uses the Antigravity quota.

The answer is marked *via agy*. For the rest of that run, the participant goes straight to agy. This is on by default and can be switched off per chat in Setup → Run settings.

**PDF.** In the Outputs tab, *save as PDF* renders the summary, decision or action items to `<name>.pdf` in the chat folder and downloads it.

**Turns are stateless.** Every turn is a fresh CLI call whose prompt is rebuilt from the transcript. Editing or dropping a turn, swapping a model, or changing a role all take effect in the next round.

**File access** is set per chat:
- *Hybrid read-only (default):* pinned files are pasted into the prompt, and the models can open the rest of the folder with read-only tools.
- *Paste only:* the models get only the pinned files and no tools.
- *Full agent:* the models may also write to `work/`.

**Status.** The chat's header, the side panel and project pages say what a chat is doing, e.g. "Running discussion round 3, step 2 of 2", "Reviewing round 3" or "Generating report", instead of a bare "Running".

**Window.** Drag the edge of the side panel to resize it (double-click resets), or hide it with «. Drag the top edge of *Antigravity usage* down to make it smaller (double-click resets), or click its title to hide it. Answers being written stay in a box of fixed size that scrolls inside; scroll up in it to read, and it stops following the text.

The **decision bar** offers:
- Run N more rounds, with a round plan and a moderator note. *Files left out* (next to the number of rounds) sends only the topic and the discussion so far, with no files: much cheaper for rounds that debate what was already said. It applies to that run only. Below the plan, an **estimate** shows the number of model calls and rough input tokens (per CLI; hover for each participant), and warns when an Antigravity model a participant uses is over 80% of its quota, or when the Claude fallback's model is at the limit set in Run settings (the fallback would then be refused). Before the first round, reading files with tools is estimated from the file sizes: about 3.5× the files' tokens per participant in its first round, 0.5× later, and 18× for the Scout (measured on a real review). After the first round the estimate uses each participant's measured input (from rounds run the same way: with or without files). The Scout, the Round reviewer and automatic digests are counted too, with their tokens and quota. It also lists the Claude calls by model and effort (e.g. "6 × Opus 5.5 high"), since the Claude limit is the one you're most likely to hit. *Run* asks first only when a run makes more than 20 calls; warnings are shown above the button. It also warns when a Gemini participant's prompt is over agy's 120 KB command-line limit (agy then reads it from a file, about 6× the tokens: pin fewer files for Gemini), and when pinned files total more than 150 KB, since they go into every call. An answer that was cut off (timeout, cancel) is marked "cut off" on its card, in the round's Markdown file and in later prompts.
- Add files.
- Edit participants.
- Edit or drop any turn (edit/drop links on each card).
- Delete the last round to re-run it.
- Compress rounds 1–N into a digest.
- Synthesize and finish: a chosen model writes a report (`summary.md`), decision record or action items, and the Outputs tab opens on it when it is ready, with the bottom card minimized. Type a *File name* to save it under its own name (e.g. `report-after-round-3`), so documents from different stages are all kept; without one, the same file is replaced, after asking. The Outputs tab has a list on its left in three groups: *Reports* (newest first, with the round each was written after), *History* and *Other* (the digest and deleted documents). Click a document to read it on its own, a group's name to see only its cards, or *All documents* for every card; cards are the same size, two per row, with a smaller font, and scroll inside. ▾ on a card collapses it to its title line, and *collapse all* / *expand all* do a whole group; the browser remembers this per chat. *History* has the whole discussion and each round (answers, notes and the round review), made fresh from the rounds, so edits and dropped turns show. Any document can be saved as Markdown or PDF. *Save as zip* at the top of the list saves the ticked documents, or all shown when none is ticked, as Markdown, PDF or both, in folders `reports/`, `history/` and `other/`; its PDFs are not kept in the chat folder, and the button counts the ones that are ready. *Delete* on a document moves it and its PDF to `rounds/.bak/outputs/` in the chat folder. With several documents, tick some or *select all*, then *save selected as PDF* (one PDF, or a zip for several; each PDF is also saved in the chat folder) or *delete selected*. *Deleted documents* at the bottom of the Outputs tab lists them with a *restore* button; if the name is taken by then, it comes back as `<name>-restored.md`. *Delete forever* there erases a deleted document and its PDF from the disk, after asking; that can't be undone. Tick several, or *select all*, to restore or erase them together. The Outputs tab lists every `.md` file in the chat folder, also one you put there by hand. The document is a regular report on the subject: it doesn't mention the discussion, participants, roles or models, and neither does its PDF. Which model wrote it is shown only in the Outputs tab. It always reads every round in full, also when older rounds were compressed into a digest for the participants (dropped turns stay out).
- Continue with a new goal, also after a chat is finished: write what the discussion should do next (e.g. "the questions we must ask the client") and click *Suggest next rounds*. The setup advisor gets the last round review (agreed, open, needs outside input), who spoke in each round and the names of the documents, and suggests only the next rounds. Applying it on the Setup tab adds the goal and the new questions to the topic, keeps the original text, and pre-fills the template, writer and instruction for the next document. The moderator note then starts with the new goal only: the Facilitator's questions from the round before stay in that round's review. A note you typed yourself is kept.

## Running a review cheaply

Measured on this app's own reviews: review 2 (read-only, Scout reading all files with tools) cost about 2.6M input tokens; review 3 (everything pasted) about 2.0M, of which 1.25M was one Gemini participant reading an oversized prompt from a file.
- **Paste, don't tool-read.** Pasting costs the files' tokens once per call; reading them with tools costs several times more, because every tool call re-sends the conversation. Paste only (or pinned files) is the cheapest mode that still shows the code.
- **Keep Gemini prompts under 120 KB.** agy takes its prompt on the command line; above that it reads it from a file in parts (about 6× the tokens). Give Gemini participants only the files they need, or leave the files out in later rounds. The estimate and the answer card both flag it.
- **Use the Scout only for context that doesn't fit.** Below ~170 KB it pastes; above that it reads with tools (about 18×).
- **Leave the files out of later rounds** when the participants only need to answer each other.
- **Keep the round reviewer off** unless you want early stopping; it adds a call per round.
- **Prompt order helps caching:** the topic, instructions, files and transcript come first and are the same for every participant, so turns of the same model can reuse a cached prefix. Whether cache reads count less against subscription limits is not documented.

## Notes

- **Theme:** the switch at the bottom of the sidebar picks System (follows your system's appearance), Light or Dark; the choice is remembered per browser.
- Claude in read-only mode gets only `Read, Grep, Glob`. agy runs in `--mode plan` in read-only and paste chats: it reads files and answers but doesn't run shell commands (tested; without a mode, headless agy does run them). In plan mode it also couldn't read outside the chat folder or fetch URLs when tested; web search stays possible (see *Web search*). Plan mode is agy's own rule, not an OS limit. **Outside Docker, read-only for agy is not enforced by the OS**: it relies on plan mode, the prompt and a git revert that only covers the chat folder, and agy could still write elsewhere on your computer. Claude's reads outside the chat folder are refused by the claude CLI (tested), which is also the CLI's own rule rather than an OS limit. Use the Docker setup whenever agy participates in a chat with files you don't fully trust.
- Outside Docker, every run first commits your manual changes in the chat folder, so the revert after a read-only turn can't delete them.
- Outside Docker, parallel steps in *Full agent* mode run one after another, because all turns share one folder. They still get the same prompt, so the answers stay independent.
- *Claude fallback* never runs for helpers (Scout, Round reviewer, Digest) or the setup advisor, and it is skipped when the Antigravity quota of the fallback model is already over the limit set in Run settings (default 80% used), or when the prompt is over 120 KB (the claude CLI takes it, but agy would need about 6× the tokens). The turn then shows why it wasn't retried. It triggers only on the claude CLI's limit messages or HTTP 429, and once the claude CLI hits its limit, the other Claude participants in that run go straight to agy.
- The Scout brief is refreshed when the content of a context or work file changes, including same-size edits.
- In Docker, *Paste only* turns get an empty working folder instead of a copy of the chat, and copying, merging and git work run off the server's main loop, so big files don't stall the UI.
- The Scout brief, digest and syntheses are saved only when the turn finishes cleanly. After a timeout, crash or cancel the partial text is discarded (and the error says how much), so a truncated brief or summary never feeds later rounds.
- The page loads nothing from the internet: marked and DOMPurify are in `web/vendor/`, and a Content-Security-Policy allows scripts, images and connections only from the app itself. Model answers are rendered without images, styles, form controls or ids, so an answer can't fetch a URL or cover the page's own buttons.
- **Claude through agy** (and the Claude fallback) sometimes calls the shell in read-only chats although the prompt forbids it; agy refuses and ends the turn without an answer. The app adds an extra rule for these models and, if it still happens, asks once more (both calls count in the turn's tokens).
- If a participant hits a usage limit, the run stops after that step instead of going on without it: a Claude turn that can't fall back to agy (fallback off, or the agy model too used), a fallback that hits its own limit, or a Gemini turn.
- **Continue a stopped round:** when the last round stopped part-way (a limit, *Stop*, or the app was closed), *Continue round N* asks only the participants who have no full answer yet and keeps the rest; a cut-off answer is asked again. If the run had more rounds to go, it then runs them too (*Only round N* doesn't). To go on before a limit resets, first give the participant another model in Setup. An answer you dropped or edited counts as done.
- Editing or dropping a turn in a round that is in the digest drops the digest, so the edit reaches the next prompts.
- All size limits (auto-paste, Scout, advisor) count UTF-8 bytes of text, which tracks tokens in any script: 30 KB is about 30,000 Latin or 15,000 Cyrillic letters.
- `chat.json` (settings, topic, instructions) has no history: the chat's git tracks only `context/` and `work/`, and `rounds/.bak/` covers only edited and deleted rounds.
- Claude turns run with `--setting-sources ""`, so your personal CLAUDE.md, hooks and plugins don't leak into the discussion.
- agy takes its prompt as one command-line argument, which Linux caps at 128 KiB. Prompts over 120 KB are written to a file that agy reads instead, which costs about 6× the tokens, so the estimate warns about it. A Gemini advisor whose prompt would be longer reads the files with tools instead; a Gemini Scout still pastes up to 170 KB, because reading the prompt from a file (6×) is cheaper than tool reads (18×).

## Tests

```bash
uv run pytest -q
```
