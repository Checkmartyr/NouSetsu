"""Unified Novel Bible Merger and Entity Reconciliation Engine.

Provides a single source of truth for merging extracted and reconciled characters,
glossary terms, relationship edges, pronouns, and narrative memory into NovelBible.
Used by both NovelRepository.update_bible_memory() and bible_sanitizer.py.
"""
from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Set, Tuple
from pydantic import BaseModel, Field

from nousetsu.models.bible import (
    ArcSummary,
    ChapterSummary,
    CharacterProfile,
    CharacterPronouns,
    GlossaryItem,
    NovelBible,
    is_valid_alias_string,
)

logger = logging.getLogger(__name__)

CJK_SCRIPT_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
THAI_DIACRITICS_RE = re.compile(r"[\u0e47-\u0e4e]")
# Map Thai long vowels to short counterparts for conservative unique-only phonetic fallback
THAI_VOWEL_LENGTH_MAP = str.maketrans({
    "\u0e39": "\u0e38",  # ู -> ุ (e.g. เรย์นู -> เรย์นุ)
    "\u0e35": "\u0e34",  # ี -> ิ (e.g. ซาฟีน่า -> ซาฟิน่า)
    "\u0e37": "\u0e36",  # ื -> ึ
    "\u0e32": "\u0e30",  # า -> ะ
})

PLACEHOLDER_VOICES: Set[str] = {
    "",
    "neutral",
    "unspecified",
    "default",
    "none",
    "n/a",
    "unknown",
    "mentioned only",
    "n/a (mentioned only)",
    "ปกติ",
    "ปกติ / ทั่วไป",
    "กล่าวถึงเท่านั้น",
    "ยังไม่ปรากฏบทพูด",
    "ยังไม่ปรากฏบทพูด (กล่าวถึงเท่านั้น)",
}

ROLE_RANK: Dict[str, int] = {
    "": 0,
    "unspecified": 0,
    "unknown": 0,
    "minor": 1,
    "supporting": 2,
    "mentor": 3,
    "antagonist": 4,
    "protagonist": 4,
}


class BibleUpdateReport(BaseModel):
    """Structured audit summary returned by BibleMerger.apply_chapter_update()."""

    chapter_num: Optional[int] = None
    characters_added: int = 0
    characters_updated: int = 0
    characters_renamed: Dict[str, str] = Field(default_factory=dict)
    terms_added: int = 0
    terms_updated: int = 0
    terms_rejected: int = 0
    relationships_cascaded: int = 0
    unresolved_relationship_keys: List[str] = Field(default_factory=list)


def strip_thai_accents(text: str) -> str:
    """Strip Thai vowel diacritics and tone marks for accent-insensitive comparison."""
    if not text:
        return ""
    return THAI_DIACRITICS_RE.sub("", text).strip()


def normalize_thai_phonetic_key(text: str) -> str:
    """Normalize Thai diacritics, vowel length, and whitespace for unique-only key matching."""
    if not text:
        return ""
    cleaned = strip_thai_accents(text).translate(THAI_VOWEL_LENGTH_MAP)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def is_placeholder_voice(voice: Optional[str]) -> bool:
    """Return True if a voice description is empty or a placeholder/mentioned-only value."""
    v = (voice or "").strip().lower()
    if v in PLACEHOLDER_VOICES:
        return True
    return "mentioned only" in v or "กล่าวถึงเท่านั้น" in v or "ยังไม่ปรากฏบทพูด" in v


def merge_pronoun_tokens(existing: str, incoming: str, clean_fn=None) -> str:
    """Merge slash/comma-separated pronoun strings cleanly without duplicating or preferring noise."""
    def _tokenize(raw: str) -> List[str]:
        if not raw:
            return []
        val = clean_fn(raw) if clean_fn else raw.strip()
        if not val or val.lower() in {"unspecified", "unknown", "none", "n/a", "不明"}:
            return []
        # Strip parenthetical romaji/glosses inside individual tokens
        val = re.sub(r"\s*\([A-Za-z\s/,\.-]+\)", "", val).strip()
        parts = [p.strip() for p in re.split(r"\s*[/,、]\s*", val) if p.strip()]
        return [p for p in parts if p.lower() not in {"unspecified", "unknown", "none", "n/a", "不明"}]

    existing_tokens = _tokenize(existing)
    incoming_tokens = _tokenize(incoming)

    if not incoming_tokens:
        return " / ".join(existing_tokens) if existing_tokens else (existing or "").strip()
    if not existing_tokens:
        return " / ".join(incoming_tokens)

    # Preserve original separator style if simple comma list (e.g. "she/her, I" -> keep exact incoming if superset)
    merged: List[str] = []
    seen: Set[str] = set()
    for tok in existing_tokens + incoming_tokens:
        key = tok.lower()
        if key not in seen:
            seen.add(key)
            merged.append(tok)

    # Cap at 5 canonical pronoun forms to prevent unbounded drift
    sep = ", " if ("," in (existing or "") or "," in (incoming or "")) and "/" not in (incoming or "") else " / "
    # If existing had "she/her" style and incoming had "she/her, I", preserve incoming cleanly when incoming is a clean superset
    inc_clean = (clean_fn(incoming) if clean_fn else incoming.strip())
    ext_clean = (clean_fn(existing) if clean_fn else existing.strip())
    if ext_clean and inc_clean and ext_clean.lower() in inc_clean.lower() and "(" not in inc_clean:
        return inc_clean
    return sep.join(merged[:5])


def should_merge_characters(c1: CharacterProfile, c2: CharacterProfile) -> bool:
    """Determine if two character profiles represent the exact same individual."""
    # 0. Gender conflict: different explicit genders can NEVER be the same person
    g1 = (c1.gender or "").strip().lower()
    g2 = (c2.gender or "").strip().lower()
    if g1 in ("male", "female") and g2 in ("male", "female") and g1 != g2:
        return False

    # 0b. Role conflict: protagonist and antagonist can NEVER be the same person
    r1 = (c1.role or "").strip().lower()
    r2 = (c2.role or "").strip().lower()
    if (r1 == "protagonist" and r2 == "antagonist") or (r1 == "antagonist" and r2 == "protagonist"):
        return False

    # 1. Exact original_name match (case-insensitive)
    if c1.original_name and c2.original_name:
        o1 = c1.original_name.strip().lower()
        o2 = c2.original_name.strip().lower()
        if o1 and o2 and o1 == o2:
            return True

    # 2. Exact target name match (case-insensitive)
    if c1.name and c2.name:
        n1 = c1.name.strip().lower()
        n2 = c2.name.strip().lower()
        if n1 and n2 and n1 == n2:
            # Guard against two distinct individuals sharing only a generic title/different full original names
            if c1.original_name and c2.original_name:
                o1 = c1.original_name.strip().lower()
                o2 = c2.original_name.strip().lower()
                if " " in o1 and " " in o2 and o1.split()[0] != o2.split()[0] and o1.split()[-1] == o2.split()[-1]:
                    return False
            return True

    # 3. CJK given-name vs full-name matching via ・ or space (ONLY match given name / non-surname unless single-token)
    for char_a, char_b in ((c1, c2), (c2, c1)):
        orig_a = char_a.original_name.strip()
        orig_b = char_b.original_name.strip()
        if not orig_a or not orig_b:
            continue
        if ("・" in orig_a or "·" in orig_a) and CJK_SCRIPT_RE.search(orig_a):
            parts = [p.strip() for p in re.split(r"[・·]+", orig_a) if p.strip()]
            # Match given name (parts[0]) directly; only match surname if target names also overlap
            if orig_b == parts[0] and len(orig_b) >= 2 and is_valid_alias_string(orig_b, min_len=2):
                return True
            if orig_b in parts[1:] and len(orig_b) >= 2 and is_valid_alias_string(orig_b, min_len=2):
                # Require target name prefix/overlap so family members sharing a surname don't collapse
                if char_a.name and char_b.name and (
                    char_b.name.strip().lower() in char_a.name.strip().lower()
                    or char_a.name.strip().lower() in char_b.name.strip().lower()
                ):
                    return True
        if " " in orig_a and CJK_SCRIPT_RE.search(orig_a):
            parts = [p.strip() for p in orig_a.split() if p.strip()]
            if orig_b in parts and len(orig_b) >= 2 and is_valid_alias_string(orig_b, min_len=2):
                if orig_b == parts[0] or (
                    char_a.name and char_b.name and (
                        char_b.name.strip().lower() in char_a.name.strip().lower()
                        or char_a.name.strip().lower() in char_b.name.strip().lower()
                    )
                ):
                    return True

    # 4. Strict Alias matching:
    # A character's canonical name or original name matching an alias of another character
    # (Two characters merely sharing an alias in c1.aliases & c2.aliases must NEVER merge!)
    for char_a, char_b in ((c1, c2), (c2, c1)):
        a_names = {x for x in (char_a.name.strip().lower(), char_a.original_name.strip().lower()) if x}
        for alias in char_b.aliases:
            if not alias or not alias.strip():
                continue
            al_clean = alias.strip().lower()
            if not is_valid_alias_string(al_clean, min_len=3):
                continue
            if al_clean in a_names:
                # Disallow if both have distinct full names with different given names
                if " " in char_a.original_name and " " in char_b.original_name:
                    parts_a = char_a.original_name.lower().split()
                    parts_b = char_b.original_name.lower().split()
                    if parts_a[0] != parts_b[0]:
                        continue
                if " " in char_a.name and " " in char_b.name:
                    parts_a = char_a.name.lower().split()
                    parts_b = char_b.name.lower().split()
                    if parts_a[0] != parts_b[0]:
                        continue
                return True

    # 5. Prefix/substring name matching for compound titles (e.g. 'แมรี่' and 'แมรี่ เลกาเลีย')
    for char_a, char_b in ((c1, c2), (c2, c1)):
        n_a = char_a.name.strip()
        n_b = char_b.name.strip()
        if len(n_b) >= 3 and n_a.startswith(n_b) and is_valid_alias_string(n_b, min_len=3):
            # Must end at a word boundary or full string (avoid 'Ana' matching 'Anastasia' when orig differs)
            if len(n_a) > len(n_b) and n_a[len(n_b)] not in (" ", "\t", "-", "・", "("):
                continue
            if " " in char_a.original_name and " " in char_b.original_name:
                parts_a = char_a.original_name.lower().split()
                parts_b = char_b.original_name.lower().split()
                if parts_a[0] != parts_b[0]:
                    continue
            if not char_a.original_name or not char_b.original_name:
                return True
            if char_a.original_name.lower() in char_b.original_name.lower() or char_b.original_name.lower() in char_a.original_name.lower():
                return True

    return False


def merge_character_profiles(
    existing: CharacterProfile,
    incoming: CharacterProfile,
    *,
    allow_canonical_rename: bool = False,
    chapter_num: Optional[int] = None,
    source_lang: str = "",
    target_lang: str = "",
    clean_pronoun_source_fn=None,
    clean_pronoun_target_fn=None,
) -> Optional[Tuple[str, str]]:
    """Merge incoming CharacterProfile into existing in-place.

    Returns (old_name, new_name) if existing.name was renamed, else None.
    """
    renamed: Optional[Tuple[str, str]] = None

    old_name = existing.name.strip()
    inc_name = incoming.name.strip()
    title_prefixes = ("เคานต์", "ท่านเคานต์", "เจ้าชาย", "ดยุก", "องค์ชาย", "เจ้าหญิง", "องค์หญิง")
    is_existing_title = any(old_name.startswith(t) for t in title_prefixes)
    is_incoming_title = any(inc_name.startswith(t) for t in title_prefixes)

    if inc_name and inc_name.lower() != old_name.lower():
        if (allow_canonical_rename and not is_incoming_title) or (is_existing_title and not is_incoming_title) or not old_name:
            if old_name and is_valid_alias_string(old_name) and old_name.lower() not in [a.lower() for a in existing.aliases]:
                existing.aliases.append(old_name)
            existing.name = inc_name
            if old_name:
                renamed = (old_name, inc_name)
        else:
            if is_valid_alias_string(inc_name) and inc_name.lower() not in [a.lower() for a in existing.aliases]:
                existing.aliases.append(inc_name)

    # Upgrade original_name: prefer true native CJK script and personal name over noble title
    old_orig = existing.original_name.strip()
    inc_orig = incoming.original_name.strip()
    if inc_orig and inc_orig.lower() != old_orig.lower():
        cjk_existing = bool(CJK_SCRIPT_RE.search(old_orig))
        cjk_new = bool(CJK_SCRIPT_RE.search(inc_orig))
        orig_title_suffixes = ("伯爵", "公爵", "侯爵", "殿下", "王子")
        is_existing_orig_title = any(old_orig.endswith(t) for t in orig_title_suffixes)
        is_inc_orig_title = any(inc_orig.endswith(t) for t in orig_title_suffixes)

        if not old_orig or (is_existing_orig_title and not is_inc_orig_title) or (cjk_new and not cjk_existing):
            if old_orig and is_valid_alias_string(old_orig) and old_orig.lower() not in [a.lower() for a in existing.aliases]:
                existing.aliases.append(old_orig)
            existing.original_name = inc_orig
        elif cjk_new and cjk_existing and old_orig in inc_orig and len(inc_orig) > len(old_orig):
            # Upgrade partial given name (e.g. 'メアリィ') to full canonical name ('メアリィ・レガリヤ')
            if is_valid_alias_string(old_orig) and old_orig.lower() not in [a.lower() for a in existing.aliases]:
                existing.aliases.append(old_orig)
            existing.original_name = inc_orig
        else:
            if is_valid_alias_string(inc_orig) and inc_orig.lower() not in [a.lower() for a in existing.aliases]:
                existing.aliases.append(inc_orig)

    # Merge aliases, deduplicated and structurally validated
    existing_own = {existing.name.strip().lower(), existing.original_name.strip().lower()}
    seen_aliases = {a.strip().lower() for a in existing.aliases if a and a.strip()}
    for alias in incoming.aliases:
        if not alias or not alias.strip():
            continue
        a_clean = alias.strip()
        if not is_valid_alias_string(a_clean):
            continue
        a_low = a_clean.lower()
        if a_low not in seen_aliases and a_low not in existing_own:
            existing.aliases.append(a_clean)
            seen_aliases.add(a_low)

    # Remove self-name if a rename moved an alias into canonical name
    existing.aliases = [
        a for a in existing.aliases
        if a and a.strip() and a.strip().lower() not in existing_own
    ]

    # Monotone role promotion (minor < supporting < mentor < protagonist/antagonist)
    old_rank = ROLE_RANK.get((existing.role or "").strip().lower(), 0)
    new_rank = ROLE_RANK.get((incoming.role or "").strip().lower(), 0)
    if new_rank > old_rank:
        existing.role = incoming.role.strip().lower()

    # Evolve gender if previously unspecified/unknown
    if (existing.gender or "").strip().lower() in ("", "unspecified", "unknown"):
        inc_gender = (incoming.gender or "").strip().lower()
        if inc_gender and inc_gender not in ("unspecified", "unknown"):
            existing.gender = inc_gender

    # Evolve voice: replace placeholder/mentioned-only voice with informative voice
    inc_voice = (incoming.voice or "").strip()
    if inc_voice and not is_placeholder_voice(inc_voice):
        if is_placeholder_voice(existing.voice):
            existing.voice = inc_voice

    # Evolve status & power_level when Chronicler reports updates
    inc_status = (getattr(incoming, "status", "") or "").strip()
    if inc_status:
        existing.status = inc_status
    inc_power = (getattr(incoming, "power_level", "") or "").strip()
    if inc_power:
        existing.power_level = inc_power

    # Track provenance chapter numbers
    if chapter_num is not None:
        if existing.first_seen_chapter is None:
            existing.first_seen_chapter = chapter_num
        existing.last_updated_chapter = chapter_num

    # Merge pronouns cleanly (union tokens instead of naive len() comparison)
    if incoming.pronouns:
        if not existing.pronouns:
            existing.pronouns = incoming.pronouns.model_copy(deep=True)
        else:
            if incoming.pronouns.source:
                existing.pronouns.source = merge_pronoun_tokens(
                    existing.pronouns.source,
                    incoming.pronouns.source,
                    clean_fn=(lambda s: clean_pronoun_source_fn(s, source_lang)) if clean_pronoun_source_fn else None,
                )
            if incoming.pronouns.target:
                existing.pronouns.target = merge_pronoun_tokens(
                    existing.pronouns.target,
                    incoming.pronouns.target,
                    clean_fn=clean_pronoun_target_fn,
                )
            if getattr(incoming.pronouns, "relational", None):
                if existing.pronouns.relational is None:
                    existing.pronouns.relational = {}
                for rk, rv in incoming.pronouns.relational.items():
                    rk_c = (rk or "").strip()
                    rv_c = (rv or "").strip()
                    if rk_c and rv_c:
                        existing.pronouns.relational[rk_c] = rv_c

    # Merge relationships (key resolution & cascading happens in normalize pass)
    if incoming.relationships:
        for rk, rv in incoming.relationships.items():
            rk_c = (rk or "").strip()
            rv_c = (rv or "").strip()
            if not rk_c or not rv_c:
                continue
            if rk_c.lower() == existing.name.strip().lower():
                continue
            prev = existing.relationships.get(rk_c, "").strip()
            if not prev:
                existing.relationships[rk_c] = rv_c
            else:
                # Prefer non-ASCII target-language description if target is non-Latin (e.g. Thai)
                is_tgt_non_latin = target_lang.lower() in ("thai", "japanese", "chinese", "korean")
                if is_tgt_non_latin and prev.isascii() and not rv_c.isascii():
                    existing.relationships[rk_c] = rv_c
                elif is_tgt_non_latin and not prev.isascii() and rv_c.isascii():
                    continue
                else:
                    existing.relationships[rk_c] = rv_c

    # Merge structured names (fill missing slots)
    if incoming.names:
        if not existing.names:
            existing.names = incoming.names.model_copy(deep=True)
        else:
            for lang_slot in ("source", "target"):
                new_detail = getattr(incoming.names, lang_slot, None)
                ext_detail = getattr(existing.names, lang_slot, None)
                if new_detail and ext_detail:
                    for fld in ("name", "m_name", "s_name"):
                        val = getattr(new_detail, fld, "")
                        if val and not getattr(ext_detail, fld, ""):
                            setattr(ext_detail, fld, val)

    return renamed


def resolve_canonical_name(
    name_key: str,
    bible: NovelBible,
    rename_map: Optional[Dict[str, str]] = None,
    phonetic_matcher=None,
) -> Optional[str]:
    """Resolve a relationship/pronoun target key to an existing canonical character name, or None."""
    if not name_key or not name_key.strip():
        return None
    key = name_key.strip()

    # 0. Explicit same-chapter rename map (provisional -> reconciled)
    if rename_map:
        for old_k, new_k in rename_map.items():
            if old_k.strip().lower() == key.lower():
                key = new_k.strip()
                break

    # 1. Exact / alias / structured name lookup
    found = bible.find_character(key)
    if found:
        return found.name

    # 2. Thai accent-stripped unique match
    stripped_key = strip_thai_accents(key).lower()
    if stripped_key:
        accent_matches = [
            c for c in bible.characters
            if strip_thai_accents(c.name).lower() == stripped_key
            or any(strip_thai_accents(a).lower() == stripped_key for a in c.aliases)
        ]
        if len(accent_matches) == 1:
            return accent_matches[0].name

    # 3. Thai vowel-length + accent phonetic unique match (e.g. 'เรย์นู' -> 'เรย์นุ', 'ซาฟีน่า' -> 'ซาฟิน่า')
    phon_key = normalize_thai_phonetic_key(key)
    if phon_key and len(phon_key) >= 3:
        phon_matches = [
            c for c in bible.characters
            if normalize_thai_phonetic_key(c.name) == phon_key
            or any(normalize_thai_phonetic_key(a) == phon_key for a in c.aliases)
        ]
        if len(phon_matches) == 1:
            return phon_matches[0].name

    # 4. Optional English/Latin -> Katakana phonetic unique match
    if phonetic_matcher is not None:
        kata_matches = [
            c for c in bible.characters
            if phonetic_matcher(key, c.original_name)
            or any(phonetic_matcher(key, a) for a in c.aliases if CJK_SCRIPT_RE.search(a))
        ]
        if len(kata_matches) == 1:
            return kata_matches[0].name

    return None


def cascade_character_renames(bible: NovelBible, rename_map: Dict[str, str]) -> int:
    """Rewrite relationship and relational-pronoun keys across ALL characters after renames."""
    if not rename_map:
        return 0
    lower_map = {k.strip().lower(): v.strip() for k, v in rename_map.items() if k and v and k.strip().lower() != v.strip().lower()}
    if not lower_map:
        return 0

    rewritten = 0
    for char in bible.characters:
        if char.relationships:
            new_rels: Dict[str, str] = {}
            for rk, rv in char.relationships.items():
                mapped = lower_map.get(rk.strip().lower(), rk)
                if mapped != rk:
                    rewritten += 1
                if mapped.strip().lower() == char.name.strip().lower():
                    continue
                if mapped not in new_rels or len(rv) >= len(new_rels[mapped]):
                    new_rels[mapped] = rv
            char.relationships = new_rels

        if char.pronouns and char.pronouns.relational:
            new_pr: Dict[str, str] = {}
            for rk, rv in char.pronouns.relational.items():
                mapped = lower_map.get(rk.strip().lower(), rk)
                if mapped != rk:
                    rewritten += 1
                if mapped not in new_pr or len(rv) >= len(new_pr[mapped]):
                    new_pr[mapped] = rv
            char.pronouns.relational = new_pr

    return rewritten


def build_provisional_rename_map(
    provisional_characters: List[CharacterProfile],
    reconciled_characters: List[CharacterProfile],
) -> Dict[str, str]:
    """Detect name refinements between Stage 1 provisional and Stage 5 reconciled characters."""
    rename_map: Dict[str, str] = {}
    if not provisional_characters or not reconciled_characters:
        return rename_map

    for prov in provisional_characters:
        p_name = (prov.name or "").strip()
        p_orig = (prov.original_name or "").strip().lower()
        if not p_name:
            continue

        matched_rec: Optional[CharacterProfile] = None
        # 1. Exact original_name match
        if p_orig:
            orig_matches = [r for r in reconciled_characters if (r.original_name or "").strip().lower() == p_orig]
            if len(orig_matches) == 1:
                matched_rec = orig_matches[0]
        # 2. Provisional name listed in reconciled aliases
        if matched_rec is None:
            alias_matches = [
                r for r in reconciled_characters
                if any(a.strip().lower() == p_name.lower() for a in r.aliases)
            ]
            if len(alias_matches) == 1:
                matched_rec = alias_matches[0]
        # 3. Thai vowel-length/accent phonetic match
        if matched_rec is None:
            p_phon = normalize_thai_phonetic_key(p_name)
            if p_phon and len(p_phon) >= 3:
                phon_matches = [
                    r for r in reconciled_characters
                    if normalize_thai_phonetic_key(r.name) == p_phon
                ]
                if len(phon_matches) == 1:
                    matched_rec = phon_matches[0]

        if matched_rec is not None:
            r_name = (matched_rec.name or "").strip()
            if r_name and r_name.lower() != p_name.lower():
                rename_map[p_name] = r_name

    return rename_map


class BibleMerger:
    """Transactional, deterministic merger for applying chapter-level updates to a NovelBible."""

    @classmethod
    def apply_chapter_update(
        cls,
        bible: NovelBible,
        *,
        new_characters: Optional[List[CharacterProfile]] = None,
        new_terms: Optional[List[GlossaryItem]] = None,
        provisional_characters: Optional[List[CharacterProfile]] = None,
        provisional_terms: Optional[List[GlossaryItem]] = None,
        reconciled_characters: Optional[List[CharacterProfile]] = None,
        reconciled_terms: Optional[List[GlossaryItem]] = None,
        reconciliation_completed: bool = False,
        summary: Optional[ChapterSummary] = None,
        folder: Optional[str] = None,
        chapter_num: Optional[int] = None,
    ) -> BibleUpdateReport:
        """Merge extracted/reconciled entities and narrative summaries into `bible` in-place."""
        from nousetsu.storage.bible_sanitizer import clean_pronoun_source, clean_pronoun_target, phonetic_matches_katakana

        resolved_chapter = chapter_num if chapter_num is not None else (summary.chapter_num if summary else None)
        report = BibleUpdateReport(chapter_num=resolved_chapter)

        # Resolve effective incoming character & term lists:
        # - Legacy callers pass `new_characters` / `new_terms` directly.
        # - Post-polish callers pass `provisional_*`, `reconciled_*`, and `reconciliation_completed`.
        rename_map: Dict[str, str] = {}
        is_reconciled_terms = False

        if new_characters is not None or new_terms is not None:
            incoming_chars = list(new_characters or [])
            incoming_terms = list(new_terms or [])
            if provisional_characters and reconciled_characters:
                rename_map = build_provisional_rename_map(provisional_characters, reconciled_characters)
        else:
            if reconciliation_completed:
                # Chronicler ran cleanly: trust its reconciled lists (even if empty = pruned false positives!)
                incoming_chars = list(reconciled_characters or [])
                incoming_terms = list(reconciled_terms or [])
                is_reconciled_terms = True
                rename_map = build_provisional_rename_map(
                    list(provisional_characters or []),
                    incoming_chars,
                )
                if provisional_terms:
                    rec_srcs = {t.source.strip().lower() for t in incoming_terms if t.source}
                    report.terms_rejected = sum(
                        1 for pt in provisional_terms if pt.source and pt.source.strip().lower() not in rec_srcs
                    )
            else:
                # Reconciliation disabled or failed/safety-bypassed: preserve Stage 1 provisional discoveries
                incoming_chars = list(provisional_characters or [])
                incoming_terms = list(provisional_terms or [])

        # Normalize incoming characters' relationship keys via rename_map BEFORE merging
        if rename_map:
            report.characters_renamed.update(rename_map)
            lower_rm = {k.strip().lower(): v.strip() for k, v in rename_map.items()}
            for ic in incoming_chars:
                if ic.relationships:
                    ic.relationships = {
                        lower_rm.get(k.strip().lower(), k): v
                        for k, v in ic.relationships.items()
                    }
                if ic.pronouns and ic.pronouns.relational:
                    ic.pronouns.relational = {
                        lower_rm.get(k.strip().lower(), k): v
                        for k, v in ic.pronouns.relational.items()
                    }

        # 1. Merge Characters
        for raw_char in incoming_chars:
            char = raw_char.model_copy(deep=True)
            if not (char.name or "").strip() and not (char.original_name or "").strip():
                continue

            existing = bible.find_character(char.original_name) or bible.find_character(char.name)
            if existing and not should_merge_characters(existing, char):
                existing = None

            if existing is None:
                # Also check against rename_map reverse lookup or should_merge scan
                for cand in bible.characters:
                    if should_merge_characters(cand, char):
                        existing = cand
                        break

            if existing is None:
                # Register safe given-name alias only for CJK ・ names (never blindly dump shared surnames!)
                orig = (char.original_name or "").strip()
                if orig and CJK_SCRIPT_RE.search(orig) and ("・" in orig or "·" in orig):
                    given_part = re.split(r"[・·]+", orig)[0].strip()
                    if (
                        given_part
                        and is_valid_alias_string(given_part)
                        and given_part.lower() not in {a.lower() for a in char.aliases}
                        and given_part.lower() != orig.lower()
                    ):
                        char.aliases.append(given_part)

                if resolved_chapter is not None:
                    if char.first_seen_chapter is None:
                        char.first_seen_chapter = resolved_chapter
                    char.last_updated_chapter = resolved_chapter
                bible.characters.append(char)
                report.characters_added += 1
            else:
                renamed_pair = merge_character_profiles(
                    existing,
                    char,
                    allow_canonical_rename=bool(rename_map and existing.name.strip().lower() in {k.lower() for k in rename_map}),
                    chapter_num=resolved_chapter,
                    source_lang=bible.source_language,
                    target_lang=bible.target_language,
                    clean_pronoun_source_fn=clean_pronoun_source,
                    clean_pronoun_target_fn=clean_pronoun_target,
                )
                if renamed_pair:
                    rename_map[renamed_pair[0]] = renamed_pair[1]
                    report.characters_renamed[renamed_pair[0]] = renamed_pair[1]
                report.characters_updated += 1

        # 2. Cascade renames across the entire Bible roster
        if rename_map:
            report.relationships_cascaded += cascade_character_renames(bible, rename_map)

        # 3. Canonicalize newly merged relationship / relational pronoun keys & track unresolved
        for char in bible.characters:
            if char.relationships:
                resolved_rels: Dict[str, str] = {}
                for rk, rv in char.relationships.items():
                    canon = resolve_canonical_name(rk, bible, rename_map=rename_map, phonetic_matcher=phonetic_matches_katakana)
                    final_key = canon or rk.strip()
                    if final_key.lower() == char.name.strip().lower():
                        continue
                    if canon and canon != rk:
                        report.relationships_cascaded += 1
                    elif not canon and final_key not in report.unresolved_relationship_keys:
                        report.unresolved_relationship_keys.append(final_key)
                    if final_key not in resolved_rels or len(rv) >= len(resolved_rels[final_key]):
                        resolved_rels[final_key] = rv
                char.relationships = resolved_rels

        # 4. Merge Glossary Terms (preventing character duplication and allowing reconciled target upgrades)
        char_orig_set = {c.original_name.strip().lower() for c in bible.characters if c.original_name}
        provisional_term_sources = {t.source.strip().lower() for t in (provisional_terms or []) if t.source}

        for raw_term in incoming_terms:
            if not raw_term.source or not raw_term.source.strip():
                continue
            src = raw_term.source.strip()
            tgt = raw_term.target.strip()
            if not tgt or src.lower() == tgt.lower():
                continue
            if bible.source_language.lower() in ("japanese", "chinese", "korean") and not CJK_SCRIPT_RE.search(src):
                logger.warning("Rejecting term '%s' -> '%s' (lacks %s script in source).", src, tgt, bible.source_language)
                report.terms_rejected += 1
                continue
            # Prevent duplicating registered characters into glossary
            if (raw_term.category or "").strip().lower() in ("character", "person") or src.lower() in char_orig_set:
                logger.debug("Skipping character-overlapping glossary term '%s' -> '%s'.", src, tgt)
                report.terms_rejected += 1
                continue

            existing_term = bible.find_term(src)
            if existing_term is None and bible.source_language.lower() in ("japanese", "chinese", "korean"):
                # Legacy upgrade path: existing term stored Latin source with identical target
                by_tgt = bible.find_term_by_target(tgt)
                if by_tgt and not CJK_SCRIPT_RE.search(by_tgt.source) and CJK_SCRIPT_RE.search(src):
                    existing_term = by_tgt

            if existing_term is None:
                bible.glossary.append(raw_term.model_copy(deep=True))
                report.terms_added += 1
            else:
                updated = False
                if src and (not existing_term.source or (not CJK_SCRIPT_RE.search(existing_term.source) and CJK_SCRIPT_RE.search(src))):
                    existing_term.source = src
                    updated = True
                # Allow Chronicler to refine a provisional term's target translation on the chapter it was introduced
                if is_reconciled_terms and src.lower() in provisional_term_sources and tgt and existing_term.target.strip() != tgt:
                    existing_term.target = tgt
                    updated = True
                if not existing_term.notes and raw_term.notes:
                    existing_term.notes = raw_term.notes
                    updated = True
                if existing_term.category == "term" and raw_term.category and raw_term.category != "term":
                    existing_term.category = raw_term.category
                    updated = True
                if updated:
                    report.terms_updated += 1

        # 5. Merge Chapter Summary, Active Arc, and Whole-Story Summary
        if summary:
            if folder and not summary.folder:
                summary.folder = folder
            target_folder = summary.folder
            bible.summaries = [
                s for s in bible.summaries
                if not (s.chapter_num == summary.chapter_num and (s.folder == target_folder or target_folder is None or s.folder is None))
            ]
            bible.summaries.append(summary)
            bible.summaries.sort(key=lambda s: (s.folder or "", s.chapter_num))

            if summary.arc_update and isinstance(summary.arc_update, dict):
                au = summary.arc_update
                title = au.get("title") or au.get("arc_title") or "Ongoing Arc"
                synopsis = au.get("synopsis") or au.get("arc_synopsis") or ""
                conflict = au.get("core_conflict") or ""
                milestones = au.get("milestones") or au.get("new_milestones") or []
                is_completed = bool(au.get("is_completed") or au.get("arc_completed"))

                if bible.active_arc:
                    if title and title != "Ongoing Arc":
                        bible.active_arc.title = title
                    if synopsis:
                        bible.active_arc.synopsis = synopsis
                    if conflict:
                        bible.active_arc.core_conflict = conflict
                    for m in milestones:
                        if m and m not in bible.active_arc.key_milestones:
                            bible.active_arc.key_milestones.append(m)
                    bible.active_arc.end_chapter = summary.chapter_num
                    if is_completed:
                        bible.active_arc.status = "completed"
                        if not any(a.arc_num == bible.active_arc.arc_num for a in bible.archived_arcs):
                            bible.archived_arcs.append(bible.active_arc)
                        next_num = bible.active_arc.arc_num + 1
                        bible.active_arc = ArcSummary(
                            arc_id=f"arc_{next_num:04d}",
                            arc_num=next_num,
                            title="New Arc",
                            synopsis="Beginning of new story arc.",
                            core_conflict="",
                            status="active",
                            start_chapter=summary.chapter_num + 1,
                            folder=folder,
                            key_milestones=[],
                        )
                else:
                    arc_num = len(bible.archived_arcs) + 1
                    bible.active_arc = ArcSummary(
                        arc_id=f"arc_{arc_num:04d}",
                        arc_num=arc_num,
                        title=title,
                        synopsis=synopsis or f"Arc commencing at Chapter {summary.chapter_num}.",
                        core_conflict=conflict,
                        status="completed" if is_completed else "active",
                        start_chapter=summary.chapter_num,
                        end_chapter=summary.chapter_num if is_completed else None,
                        folder=folder,
                        key_milestones=list(milestones),
                    )
                    if is_completed:
                        bible.archived_arcs.append(bible.active_arc)
                        next_num = arc_num + 1
                        bible.active_arc = ArcSummary(
                            arc_id=f"arc_{next_num:04d}",
                            arc_num=next_num,
                            title="New Arc",
                            synopsis="Beginning of new story arc.",
                            core_conflict="",
                            status="active",
                            start_chapter=summary.chapter_num + 1,
                            folder=folder,
                            key_milestones=[],
                        )

            if summary.story_update and isinstance(summary.story_update, str) and summary.story_update.strip():
                bible.whole_story_summary = summary.story_update.strip()

        return report
