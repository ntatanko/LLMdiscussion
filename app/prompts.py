"""Build the stateless prompt for one turn from chat settings + transcript."""
from __future__ import annotations

from pathlib import Path

from .roles import ROLES
from .themes import list_files, read_text_for_prompt

ACCESS_TEXT = {
    "readonly": (
        "Your working directory is the chat folder. Other context files are listed below; "
        "open and search them with your read-only tools when relevant. "
        "Do NOT create, modify or delete any files: changes are reverted automatically."
    ),
    "paste": (
        "Work only from the material pasted in this prompt. Do not use any tools or open files."
    ),
    "full": (
        "Your working directory is the chat folder. You may read any file, and you may create or edit "
        "files under ./work/ when the task calls for a written artifact. Don't modify ./context/. "
        "Mention in your reply which files you created or changed."
    ),
}


def role_label(p: dict) -> str:
    return ROLES.get(p.get("role", ""), {}).get("label", "Custom") if p.get("role") != "custom" else "Custom role"


def _turn_block(t: dict) -> str:
    p = t["participant"]
    head = f"#### {p['name']} ({p.get('role_label') or role_label(p)})"
    if t.get("edited"):
        head += " [edited by moderator]"
    body = t.get("text") or (f"[no answer: {t['error']}]" if t.get("error") else "[empty]")
    return f"{head}\n\n{body.strip()}\n"


def transcript(rounds: list[dict], digest: str | None, digest_upto: int, upto_round: int,
               current_round_turns: list[dict] | None = None) -> str:
    parts: list[str] = []
    if digest and digest_upto > 0:
        parts.append(f"### Digest of rounds 1–{digest_upto} (compressed by the moderator)\n\n{digest.strip()}\n")
    for r in rounds:
        if r["n"] >= upto_round or r["n"] <= (digest_upto if digest else 0):
            continue
        parts.append(f"### Round {r['n']} ({plan_label(r)})")
        if r.get("note"):
            parts.append(f"**Moderator:** {r['note']}\n")
        for t in r["turns"]:
            if not t.get("dropped"):
                parts.append(_turn_block(t))
    if current_round_turns:
        parts.append(f"### Round {upto_round} (current, in progress)")
        for t in current_round_turns:
            if not t.get("dropped"):
                parts.append(_turn_block(t))
    return "\n".join(parts).strip()


def plan_label(r: dict) -> str:
    """Human label for how a round ran, e.g. 'Claude ‖ Gemini → Judge'."""
    plan = r.get("plan")
    if not plan:
        return r.get("order", "sequential")
    names = {t["participant"]["id"]: t["participant"]["name"] for t in r.get("turns", [])}
    return " → ".join(" ‖ ".join(names.get(pid, "?") for pid in step) for step in plan) or r.get("order", "")


def was_parallel(r: dict | None) -> bool:
    if not r:
        return False
    if r.get("plan"):
        return any(len(step) > 1 for step in r["plan"])
    return r.get("order") == "parallel"


def new_files(theme: dict, round_n: int) -> list[str]:
    """Files the moderator added since the previous round started."""
    return [p for p, n in (theme.get("file_added") or {}).items() if n == round_n]


def context_section(theme: dict, theme_path: Path, round_n: int = 0) -> str:
    fresh = set(new_files(theme, round_n)) if round_n else set()
    tag = lambda p: " **(new — added by the moderator for this round)**" if p in fresh else ""  # noqa: E731
    files = list_files(theme["slug"])
    pinned = [f for f in theme.get("pinned", []) if (theme_path / f).is_file()]
    out = []
    others = [f for f in files if f["path"] not in pinned]
    if others and theme["access"] != "paste":
        out.append("Files available in the chat folder:")
        out += [f"- `{f['path']}` ({f['size']:,} bytes){tag(f['path'])}" for f in others]
        out.append("")
    for rel in pinned:
        text = read_text_for_prompt(theme_path / rel)
        out.append(f"### Pinned file: `{rel}`{tag(rel)}\n\n<file path=\"{rel}\">\n{text}\n</file>\n")
    if not out:
        out.append("(no context files)")
    return "\n".join(out)


def build_turn_prompt(theme: dict, theme_path: Path, participant: dict, rounds: list[dict],
                      round_n: int, note: str, current_turns: list[dict], digest: str | None,
                      peers: list[str] | tuple = ()) -> str:
    """current_turns: answers from earlier steps of this round (visible to this participant).
    peers: names answering in the same step, at the same time (not visible)."""
    others = [p for p in theme["participants"] if p["id"] != participant["id"]]
    others_txt = "\n".join(f"- **{p['name']}** — {role_label(p)}" for p in others) or "- (none)"
    prev = next((r for r in rounds if r["n"] == round_n - 1), None)

    task = f"This is round {round_n}. Respond to the discussion so far"
    task += ", including the earlier answers of this round shown above." if current_turns else "."
    if peers:
        task += (
            f" In this step you answer at the same time as {', '.join(peers)}, independently: you can't see "
            "their answers yet."
        )
    if was_parallel(prev):
        task += (
            " In the previous round some participants answered independently: where relevant, cross-review "
            "their answers (where they are right, where they are wrong, what they missed)."
        )
    if round_n == 1 and not current_turns:
        task += " You are opening the discussion."
    fresh = new_files(theme, round_n)
    if fresh:
        task += " The moderator added new files for this round: " + ", ".join(f"`{p}`" for p in fresh) + \
            ". Take them into account."

    hist = transcript(rounds, digest, theme.get("digest_upto", 0), round_n, current_turns or None)
    instr = (theme.get("instructions") or "").strip()

    return f"""# Moderated discussion: {theme['title']}

You are **{participant['name']}**, one participant in a structured, multi-model discussion run by a human moderator. The moderator reads every round and decides what happens next.

## Your role
{participant.get('role_prompt') or ROLES.get(participant.get('role', ''), {}).get('prompt', '')}
{('## Standing instructions from the moderator (apply to every turn)' + chr(10) + instr + chr(10)) if instr else ''}
## Other participants
{others_txt}

## Topic / question from the moderator
{theme.get('brief') or '(no brief given; infer the topic from the context files)'}

## Context
{ACCESS_TEXT[theme['access']]}

{context_section(theme, theme_path, round_n)}

## Discussion so far
{hist or '(nothing yet)'}

## Your turn
{task}
{('**Moderator instruction for this round:** ' + note) if note else ''}

Write your contribution as markdown, addressed to the other participants and the moderator. Be substantive and specific, refer to others by name, don't repeat points already made, and don't narrate tool use. Don't prefix it with your name.
"""


def build_synthesis_prompt(theme: dict, theme_path: Path, rounds: list[dict], template_prompt: str,
                           extra: str, digest: str | None) -> str:
    hist = transcript(rounds, digest, theme.get("digest_upto", 0), 10_000)
    return f"""# Synthesis of a moderated discussion: {theme['title']}

You are acting as a neutral rapporteur for the human moderator.

## Original topic / question
{theme.get('brief') or '(see context)'}
{('## Standing instructions the moderator gave the participants' + chr(10) + theme['instructions'].strip() + chr(10)) if (theme.get('instructions') or '').strip() else ''}
## Context
{ACCESS_TEXT['paste'] if theme['access'] == 'paste' else ACCESS_TEXT['readonly']}

{context_section(theme, theme_path)}

## Full discussion
{hist or '(empty)'}

## Task
{template_prompt}
{('Additional instruction from the moderator: ' + extra) if extra else ''}

Output only the document in markdown, starting with a level-1 heading.
"""


def build_digest_prompt(theme: dict, rounds: list[dict], upto: int) -> str:
    hist = transcript([r for r in rounds if r["n"] <= upto], None, 0, upto + 1)
    return f"""Compress the following discussion (rounds 1–{upto}) on "{theme['title']}" into a faithful digest that later participants can use instead of the full text. Keep every distinct argument, proposal, number, agreement and open disagreement, attributed by participant name. Drop repetition and pleasantries. Target about 20–30% of the original length. Output markdown only.

{hist}
"""
