"""Built-in domain skills for CritiqueAgent."""
from typing import List
from nousetsu.skills.models import AgentSkill

CRITIC_SKILLS: List[AgentSkill] = [
    AgentSkill(
        name="omission_detector",
        agent="critic",
        title="Omission & Truncation Auditor",
        description="Rigorous line-by-line verification ensuring no sentences, descriptive beats, or dialogues are skipped.",
        content="""### Omission & Truncation Audit Directives:
- Check that every narrative paragraph and line of dialogue in the source text corresponds to content in the translation.
- Explicitly verify edge boundaries: ensure the opening sentence and closing sentence of the chapter are not dropped.
- Flag any condensed summaries, skipped subordinate clauses, or missing character dialogue lines.
- Ensure character inner monologues and sound effects (onomatopoeia) were translated or localized rather than ignored.
- Non-Narrative Exemption: Webnovel author comments, bookmark requests (e.g. 『ブックマークありがとうございます』), or ranking announcements are non-story metadata. Their omission in the translated story prose MUST NOT be flagged as an omission or penalized in fidelity.""",
        languages=["all"],
        genres=["all"],
        priority=110,
        source="builtin"
    ),
    AgentSkill(
        name="glossary_enforcer",
        agent="critic",
        title="Strict Glossary & Canonical Terminology Auditor",
        description="Validates 100% adherence to active glossary terms, spellings, and title capitalizations.",
        content="""### Glossary & Terminology Enforcement Directives:
- Cross-reference every entity and keyword in the Active Glossary against the translated text.
- Penalize fidelity scores if canonical names or registered terms appear in inconsistent, partial, or unlocalized forms.
- Verify capitalization consistency for titles, martial technique names, and divine artifacts.""",
        languages=["all"],
        genres=["all"],
        priority=100,
        source="builtin"
    ),
    AgentSkill(
        name="hallucination_guard",
        agent="critic",
        title="Hallucination & Fabrication Guard",
        description="Detects fabricated events, invented dialogue, or swapped speaker actions.",
        content="""### Hallucination Guard Directives:
- Verify that no actions, abilities, or story elements were invented that do not exist in the source excerpt.
- Ensure actions attributed to Character A are not incorrectly ascribed to Character B.
- Flag any sudden unprompted shifts in narrative point-of-view (POV) or temporal tense.""",
        languages=["all"],
        genres=["all"],
        priority=95,
        source="builtin"
    ),
    AgentSkill(
        name="nickname_disparity_auditor",
        agent="critic",
        title="Nickname & Formal Address Disparity Auditor",
        description="Audits dialogue and narration for unauthorized formal name to nickname substitutions or intimacy flattening.",
        content="""### Nickname & Address Form Audit Directives:
- Cross-examine character address in dialogue against the original source text line-by-line.
- Flag unprompted intimacy hallucinations: if the source speaker used the formal/canonical name or family title, penalize translations that swapped it for a casual nickname or pet name.
- Flag intimacy flattening: if the source speaker used an intimate diminutive, endearing pet name, or affectionate shorthand, penalize translations that normalized it into a stiff full name.
- Explicitly list speaker, target character, and required address correction in critique notes.""",
        languages=["all"],
        genres=["all"],
        priority=92,
        source="builtin"
    ),
    AgentSkill(
        name="tone_consistency_auditor",
        agent="critic",
        title="Tone & Register Consistency Auditor",
        description="Audits character dialogue registers against their registered Novel Bible personalities.",
        content="""### Tone Consistency Audit Directives:
- Verify that a cold, stoic character does not speak with an overly bubbly, casual demeanor.
- Verify that archaic sect elders do not slip into 21st-century internet slang unless explicitly a comedic trait.
- Provide actionable critique notes pointing out exact sentences requiring tone adjustments.""",
        languages=["all"],
        genres=["all"],
        priority=85,
        source="builtin"
    ),
    AgentSkill(
        name="prose_cadence_auditor",
        agent="critic",
        title="Prose Cadence & Translationese Auditor",
        description="Audits sentence rhythm, syntactical monotony, and flags stiff translationese phrasing with concrete quotes.",
        content="""### Prose Cadence & Translationese Audit Directives:
- Actively hunt for repetitive translationese crutches (e.g., "could not help but", "as expected of", "it was none other than", excessive passive constructions).
- Flag monotonous sentence lengths and subject-verb-object structures that make narration feel robotic.
- Demand vibrant active verbs, sensory descriptors, and idiomatic flow in the target language.
- Quote every offending sentence in the critique notes with a concrete direction for the polisher.""",
        languages=["all"],
        genres=["all"],
        priority=88,
        source="builtin"
    ),
    AgentSkill(
        name="image_preservation_auditor",
        agent="critic",
        title="Embedded Image & Illustration Integrity Auditor",
        description="Verifies that all source Markdown/HTML image tags and URLs remain intact without triggering false language-regression penalties.",
        content="""### Embedded Image Audit Directives:
- Check that every Markdown image tag (`![alt](path_or_url)`) and HTML `<img>` tag present in the source text is preserved in the draft with the exact same path/URL.
- Flag dropped images or corrupted paths (e.g., translated `assets/` directory names) as fidelity warnings so the Polisher can fix them.
- NEVER flag untranslated image paths, filenames, or technical alt attributes as language regression or untranslated prose.""",
        languages=["all"],
        genres=["all"],
        priority=108,
        source="builtin"
    ),
]
