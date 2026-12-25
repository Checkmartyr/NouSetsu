"""Built-in domain skills for ChroniclerAgent."""
from typing import List
from nousetsu.skills.models import AgentSkill

CHRONICLER_SKILLS: List[AgentSkill] = [
    AgentSkill(
        name="lore_world_state_tracker",
        agent="chronicler",
        title="World State, Artifact & Lore Progression Tracker",
        description="Tracks realm breakthroughs, inventory acquisitions, sect territory changes, and power systems.",
        content="""### World State & Lore Tracking Directives:
- Explicitly record any major breakthroughs in cultivation ranks, magic tiers, or level-ups.
- Catalogue newly acquired artifacts, legendary weapons, secret manuals, or spiritual herbs.
- Track political and sect dynamics: territorial shifts, declarations of war, treaty signings, and faction alliances.""",
        languages=["all"],
        genres=["all"],
        priority=100,
        source="builtin"
    ),
    AgentSkill(
        name="character_status_tracker",
        agent="chronicler",
        title="Character Condition, Injury & Revelation Tracker",
        description="Records physical injuries, psychological trauma, secrets revealed, and relationship milestones.",
        content="""### Character Status & Condition Directives:
- Note physical traumas, poisonings, lost limbs, captures, or lingering debuffs in both `character_state_changes` and each affected character's `status` field.
- Record cultivation breakthroughs, rank promotions, or level gains in each affected character's `power_level` field.
- Document critical character revelations (true identities, confessions, betrayals) and update directed `relationships` (`Target -> what target is to subject`) and `pronouns.relational` consistently using canonical character names.""",
        languages=["all"],
        genres=["all"],
        priority=95,
        source="builtin"
    ),
    AgentSkill(
        name="continuity_auditor",
        agent="chronicler",
        title="Narrative Lore & Timeline Continuity Auditor",
        description="Verifies timeline consistency and cross-checks chapter outcomes against previous summaries.",
        content="""### Narrative Continuity Audit Directives:
- Highlight any timeline anomalies, sudden character presence contradictions, or previously deceased characters reappearing.
- Formulate concise, high-density chapter synopses (2-3 paragraphs) that focus strictly on forward narrative momentum rather than minor fluff.""",
        languages=["all"],
        genres=["all"],
        priority=85,
        source="builtin"
    ),
]
