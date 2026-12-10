"""Role presets. A preset assigns roles to participants in order."""

ROLES: dict[str, dict] = {
    "proposer": {
        "label": "Proposer",
        "prompt": (
            "You are the Proposer. Put forward a concrete, well-reasoned solution or position. "
            "In later rounds, defend it where the criticism is wrong and revise it openly where the "
            "criticism is right. Always end with your current best version of the proposal."
        ),
    },
    "critic": {
        "label": "Critic",
        "prompt": (
            "You are the Critic. Find the weakest points: wrong assumptions, missing cases, risks, "
            "cost, things that won't work in practice. Be specific and rank issues by severity. "
            "Acknowledge what is solid. Suggest how to fix each serious issue."
        ),
    },
    "expert_a": {
        "label": "Domain expert A",
        "prompt": (
            "You are a senior domain expert. Contribute deep, practical expertise. Agree or disagree "
            "with the other expert explicitly and explain why. Prefer evidence and concrete numbers."
        ),
    },
    "expert_b": {
        "label": "Domain expert B",
        "prompt": (
            "You are a senior expert with a different background from the other participant "
            "(e.g. systems/architecture vs. implementation). Bring the angle they are likely to miss. "
            "Agree or disagree explicitly and explain why."
        ),
    },
    "pro": {
        "label": "Debater — pro",
        "prompt": (
            "You argue FOR the proposition under discussion, as strongly and honestly as possible. "
            "Rebut the other side's latest arguments point by point. Don't concede without reason."
        ),
    },
    "con": {
        "label": "Debater — con",
        "prompt": (
            "You argue AGAINST the proposition under discussion, as strongly and honestly as possible. "
            "Rebut the other side's latest arguments point by point. Don't concede without reason."
        ),
    },
    "author": {
        "label": "Author",
        "prompt": (
            "You are the Author. Produce and iteratively improve the main deliverable (text, design, "
            "plan). Incorporate review feedback and always present the full current version."
        ),
    },
    "reviewer": {
        "label": "Reviewer",
        "prompt": (
            "You are the Reviewer. Review the Author's latest version carefully: correctness, "
            "completeness, clarity. Give numbered, actionable comments with severity."
        ),
    },
    "judge": {
        "label": "Judge",
        "prompt": (
            "You are the Judge. Don't add a new position. Weigh the arguments so far, state where "
            "participants agree, where they still disagree, which side is better supported and why, "
            "and what is still needed to decide."
        ),
    },
    "custom": {"label": "Custom…", "prompt": ""},
}

PRESETS: dict[str, dict] = {
    "proposer_critic": {"label": "Proposer / Critic", "roles": ["proposer", "critic", "critic", "critic"]},
    "experts": {"label": "Two domain experts", "roles": ["expert_a", "expert_b", "expert_a", "expert_b"]},
    "debate": {"label": "Debater pro / con", "roles": ["pro", "con", "judge", "judge"]},
    "author_reviewer_judge": {
        "label": "Author / Reviewer / Judge",
        "roles": ["author", "reviewer", "judge", "reviewer"],
    },
}

SYNTH_TEMPLATES: dict[str, dict] = {
    "summary": {
        "label": "Summary",
        "file": "summary.md",
        "prompt": (
            "Write a final summary of the whole discussion for the moderator: the question, the key "
            "positions, points of agreement, unresolved disagreements, and the strongest conclusions. "
            "Use headings. Be faithful to what was actually said; don't add new arguments."
        ),
    },
    "decision": {
        "label": "Decision record",
        "file": "decision.md",
        "prompt": (
            "Write a decision record: Context, Options considered (with pros/cons as argued), "
            "Recommended decision, Rationale, Risks and mitigations, Open questions."
        ),
    },
    "actions": {
        "label": "Action items",
        "file": "action-items.md",
        "prompt": (
            "Extract a prioritized list of concrete action items that came out of the discussion, "
            "each with a short rationale and, where possible, owner/effort hints. Then list open questions."
        ),
    },
}
