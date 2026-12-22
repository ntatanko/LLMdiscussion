"""Short model descriptions shown in the model pickers.

Sources (checked 2026-12-11):
- Claude: Anthropic model reference (capability positioning; relative token cost used for the 1-5 scale).
- Gemini / Orchestrator: Google Antigravity "Choose a model" docs (antigravity.google/docs/models)
  for use cases, context and effort levels; `agy usage` says quota is consumed in proportion to
  token cost. Neon vs Carbon speed comparisons are from third-party write-ups only and are
  marked "unverified".
No prices are shown: the app runs on subscriptions (claude CLI, agy), so what matters is how fast
a model uses up the plan's limits.
`tokens` is a relative 1-5 scale of how fast a model uses up quota/limits at the same effort.
Edit freely: the UI reads this file at startup.
"""

TOKEN_LABELS = {1: "very low", 2: "low", 3: "medium", 4: "high", 5: "very high"}

MODEL_INFO: dict[str, dict] = {
    # ---- Claude (claude CLI, or agy for Opus/Sonnet) ----
    "claude-fable-5-2": {
        "good_for": "Anthropic's most capable model: hardest reasoning, long multi-step analysis, final judge or rapporteur on difficult topics.",
        "speed": "slow; turns on hard questions can take minutes",
        "tokens": 5,
        "note": "Uses limits about twice as fast as Opus 5.5. Use sparingly; start at high effort.",
    },
    "claude-opus-5-6": {
        "good_for": "Newest Opus: long, multi-step analysis and knowledge work, architecture and design trade-offs, careful critique, synthesis.",
        "speed": "medium",
        "tokens": 4,
        "note": "Same API price as Opus 5.5. Effort default is medium. Only through the claude CLI, not agy.",
    },
    "claude-opus-5-5": {
        "good_for": "Strong default for serious discussions: deep reasoning, architecture and design trade-offs, careful critique, synthesis.",
        "speed": "medium",
        "tokens": 4,
        "note": "Uses limits about twice as fast as Sonnet 5.5. Effort default is medium.",
    },
    "claude-sonnet-5-5": {
        "good_for": "Balanced everyday participant: good reasoning at lower cost, fast replies, many rounds.",
        "speed": "fast",
        "tokens": 3,
        "note": "Uses limits about half as fast as Opus 5.5.",
    },
    "claude-haiku-5-5": {
        "good_for": "Cheap and quick: short checks, a lightweight judge, summaries, history digests, testing a setup.",
        "speed": "very fast",
        "tokens": 1,
        "note": "Barely touches limits; weaker on hard reasoning.",
    },
    # ---- Gemini (agy) ----
    "gemini-4-neon": {
        "good_for": "Google's default frontier model in Antigravity: strong general reasoning, complex design questions, long context (up to 512K).",
        "speed": "medium",
        "tokens": 4,
        "note": "Default planner of the Orchestrator.",
    },
    "gemini-4-carbon": {
        "good_for": "Deep, long-horizon reasoning where depth matters more than speed.",
        "speed": "slow (reported slower than Neon, unverified)",
        "tokens": 4,
        "note": "Effort up to high only. Reported to use quota faster than Neon (unverified).",
    },
    "gemini-4-hydrogen": {
        "good_for": "Fast everyday tasks without a planning phase: quick answers, drafts, summaries, a second opinion.",
        "speed": "fast",
        "tokens": 2,
        "note": "Cheapest Gemini 4 model; default executor in the Orchestrator.",
    },
    "gemini-pro-orchestrator-neon": {
        "good_for": "Agentic work: a Neon planner plans and reviews, a faster executor (Hydrogen by default) does the searching and file work.",
        "speed": "varies: multi-step, often long turns",
        "tokens": 3,
        "note": "Effort isn't adjustable. Google says it finishes faster and with fewer tokens than the planner alone. Built for coding tasks; less useful for plain discussion.",
    },
    "gemini-pro-orchestrator": {
        "good_for": "Agentic work with a Carbon planner and a fast executor.",
        "speed": "varies: multi-step, often long turns",
        "tokens": 3,
        "note": "Effort isn't adjustable. Built for coding tasks; less useful for plain discussion.",
    },
    "gemini-pro-orchestrator-argon": {
        "good_for": "Agentic work with an Argon planner and a fast executor.",
        "speed": "varies: multi-step, often long turns",
        "tokens": 3,
        "note": "Effort isn't adjustable. Argon is being retired according to Google's docs.",
    },
}

EFFORT_INFO: dict[str, str] = {
    "low": "Quick answers, least thinking: fewest tokens. Good for simple turns, judges, digests.",
    "medium": "Balanced thinking. Default for Opus 5.5, Opus 5.6 and most Gemini models.",
    "high": "Deeper reasoning; noticeably more tokens. Good default for serious discussion.",
    "xhigh": "Extra depth for hard problems; many more tokens and slower.",
    "max": "Most thorough; slowest and by far the most tokens. Only for the hardest questions.",
    "default": "Fixed by the model; not adjustable.",
}


def info_for(model_id: str) -> dict | None:
    i = MODEL_INFO.get(model_id)
    if not i:
        return None
    return {**i, "tokens_label": TOKEN_LABELS[i["tokens"]]}
