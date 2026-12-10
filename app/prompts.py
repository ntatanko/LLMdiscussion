"""Build the stateless prompt for one turn from theme settings + transcript."""
from __future__ import annotations

from pathlib import Path

from .roles import ROLES
from .themes import list_files, read_text_for_prompt

ACCESS_TEXT = {
    "readonly": (
        "Your working directory is the theme folder. Other context files are listed below; "
        "open and search them with your read-only tools when relevant. "
        "Do NOT create, modify or delete any files: changes are reverted automatically."
    ),
    "paste": (
        "Work only from the material pasted in this prompt. Do not use any tools or open files."
    ),
    "full": (
        "Your working directory is the theme folder. You may read any file, and you may create or edit "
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
        parts.append(f"### Round {r['n']} ({r['order']})")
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


def context_section(theme: dict, theme_path: Path) -> str:
    files = list_files(theme["slug"])
    pinned = [f for f in theme.get("pinned", []) if (theme_path / f).is_file()]
    out = []
    others = [f for f in files if f["path"] not in pinned]
    if others and theme["access"] != "paste":
        out.append("Files available in the theme folder:")
        out += [f"- `{f['path']}` ({f['size']:,} bytes)" for f in others]
        out.append("")
    for rel in pinned:
        text = read_text_for_prompt(theme_path / rel)
        out.append(f"### Pinned file: `{rel}`\n\n<file path=\"{rel}\">\n{text}\n</file>\n")
    if not out:
        out.append("(no context files)")
    return "\n".join(out)


def build_turn_prompt(theme: dict, theme_path: Path, participant: dict, rounds: list[dict],
                      round_n: int, order: str, note: str, current_turns: list[dict],
                      digest: str | None) -> str:
    others = [p for p in theme["participants"] if p["id"] != participant["id"]]
    others_txt = "\n".join(f"- **{p['name']}** — {role_label(p)}" for p in others) or "- (none)"
    prev = next((r for r in rounds if r["n"] == round_n - 1), None)

    if order == "parallel":
        task = (
            f"This is round {round_n}. All participants answer this round independently and at the same "
            "time; you will see the others' answers only in the next round."
        )
    else:
        task = (
            f"This is round {round_n}. Respond to the discussion so far, including any earlier turns of "
            "this round shown above."
        )
    if prev and prev["order"] == "parallel":
        task += (
            " In the previous round everyone answered independently: start by cross-reviewing the other "
            "participants' answers (where they are right, where they are wrong, what they missed)."
        )
    if round_n == 1 and not current_turns:
        task += " You are opening the discussion."

    hist = transcript(rounds, digest, theme.get("digest_upto", 0), round_n,
                      current_turns if order == "sequential" else None)

    return f"""# Moderated discussion: {theme['title']}

You are **{participant['name']}**, one participant in a structured, multi-model discussion run by a human moderator. The moderator reads every round and decides what happens next.

## Your role
{participant.get('role_prompt') or ROLES.get(participant.get('role', ''), {}).get('prompt', '')}

## Other participants
{others_txt}

## Topic / question from the moderator
{theme.get('brief') or '(no brief given; infer the topic from the context files)'}

## Context
{ACCESS_TEXT[theme['access']]}

{context_section(theme, theme_path)}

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
