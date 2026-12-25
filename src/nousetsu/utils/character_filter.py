import re
from typing import List, Optional, Set
from nousetsu.models.bible import CharacterProfile
from nousetsu.utils.glossary_filter import is_term_present

CORE_ROLES: Set[str] = {
    "protagonist",
    "main",
    "lead",
    "hero",
    "heroine",
}


def filter_characters_for_scene(
    characters: List[CharacterProfile],
    source_text: Optional[str] = None,
    target_text: Optional[str] = None,
    always_include_roles: Optional[Set[str]] = None,
    fallback_on_empty: bool = True,
    max_characters: int = 15,
) -> List[CharacterProfile]:
    """Filters character roster to characters relevant to a specific scene or chunk.

    Inclusion rules:
    1. Characters with core roles (e.g. protagonist, main) are always included to safeguard
       zero-anaphora pronoun resolution where subject names are omitted in East Asian prose.
    2. Characters whose `original_name` appears in the source or target text (script-aware).
    3. Characters whose translated `name` appears in the source or target text (script-aware).
    4. Characters whose `aliases` appear in the source or target text (script-aware).

    Latin/ASCII names enforce word boundaries (`\\b`) via `is_term_present` so short names
    like 'Al' or 'Li' do not falsely match substrings of unrelated words.
    """
    if not characters:
        return []

    core_roles = {r.lower() for r in always_include_roles} if always_include_roles is not None else CORE_ROLES

    # Build raw search corpus preserving script boundaries
    corpus_parts: List[str] = []
    if source_text and source_text.strip():
        corpus_parts.append(source_text)
    if target_text and target_text.strip():
        corpus_parts.append(target_text)
    search_corpus = "\n".join(corpus_parts)

    # If no text was provided, fallback to top characters
    if not search_corpus.strip():
        return characters[:max_characters] if fallback_on_empty else []

    # Precompute target-name token frequencies to avoid matching shared words (e.g. shared surnames or 'Person')
    from collections import Counter
    tgt_part_counts: Counter = Counter()
    for c in characters:
        if c.names and c.names.target:
            for p in (c.names.target.name, c.names.target.m_name, c.names.target.s_name):
                p_low = (p or "").strip().lower()
                if len(p_low) >= 2:
                    tgt_part_counts[p_low] += 1

    core_matches: List[CharacterProfile] = []
    scene_matches: List[CharacterProfile] = []
    seen_names: Set[tuple] = set()

    for c in characters:
        c_key = (c.name.strip().lower(), c.original_name.strip().lower())
        if c_key in seen_names:
            continue

        role_lower = (c.role or "").strip().lower()
        is_core = role_lower in core_roles

        # Check textual presence with script-aware word boundaries
        has_text_mention = False

        orig = (c.original_name or "").strip()
        if orig and is_term_present(orig, search_corpus):
            has_text_mention = True

        # Check CJK / compound components of original_name (e.g. "サフィナ" from "サフィナ・カルシャナ")
        if not has_text_mention and orig and any(delim in orig for delim in ("・", "·", " ", "　", "/", "_", "-")):
            orig_parts = re.split(r"[・·\s/_\-]+", orig)
            for part in orig_parts:
                part_clean = part.strip()
                if len(part_clean) >= 2 and is_term_present(part_clean, search_corpus):
                    has_text_mention = True
                    break

        # Check structured name components in source text, plus unique given name in target text
        if not has_text_mention and c.names:
            if source_text:
                src_n = c.names.source
                for part in (src_n.name, src_n.m_name, src_n.s_name):
                    p_clean = (part or "").strip()
                    if len(p_clean) >= 2 and is_term_present(p_clean, source_text):
                        has_text_mention = True
                        break
            if not has_text_mention and target_text:
                tgt_given = (c.names.target.name or "").strip()
                if (
                    len(tgt_given) >= 3
                    and tgt_part_counts.get(tgt_given.lower(), 0) == 1
                    and is_term_present(tgt_given, target_text)
                ):
                    has_text_mention = True

        name = (c.name or "").strip()
        if not has_text_mention and name and len(name) >= 2 and is_term_present(name, search_corpus):
            has_text_mention = True

        if not has_text_mention and c.aliases:
            for alias in c.aliases:
                alias_clean = (alias or "").strip()
                if alias_clean and len(alias_clean) >= 2 and is_term_present(alias_clean, search_corpus):
                    has_text_mention = True
                    break

        if is_core:
            seen_names.add(c_key)
            core_matches.append(c)
        elif has_text_mention:
            seen_names.add(c_key)
            scene_matches.append(c)

    combined = core_matches + scene_matches
    if not combined:
        return characters[:max_characters] if fallback_on_empty else []

    return combined[:max_characters] if max_characters > 0 else combined
