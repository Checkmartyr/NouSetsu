"""Diagnostic auditing and safe, backed-up repair utilities for NovelBible files."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import shutil
from typing import Dict, List, Optional, Set, Tuple
from pydantic import BaseModel, Field

from nousetsu.models.bible import NovelBible
from nousetsu.storage.bible_merger import (
    CJK_SCRIPT_RE,
    resolve_canonical_name,
)
from nousetsu.storage.bible_sanitizer import phonetic_matches_katakana, sanitize_bible

logger = logging.getLogger(__name__)

# Asymmetric relationship roles that should NOT be identical in both directions (A->B and B->A)
ASYMMETRIC_ROLE_TOKENS: Set[str] = {
    "father", "mother", "son", "daughter", "husband", "wife",
    "master", "servant", "maid", "mentor", "disciple", "teacher", "student",
    "บิดา", "พ่อ", "มารดา", "แม่", "บุตรชาย", "บุตรสาว", "ลูกชาย", "ลูกสาว",
    "สามี", "ภรรยา", "นายท่าน", "เจ้านาย", "สาวใช้", "ผู้รับใช้", "อาจารย์", "ลูกศิษย์",
}

GENERIC_MOB_RE = re.compile(
    r"^(?:"
    r"(?:the\s+)?(?:old\s+man|old\s+woman|young\s+man|mysterious\s+\w+|guard|gate\s+guard|bandit\s+group|villager|innkeeper|soldier|merchant|stranger|thug|mob)s?"
    r"|ชายชรา|หญิงชรา|หญิงสาวปริศนา|ชายปริศนา|กลุ่มอันธพาล|ยามเฝ้าประตู|ชาวบ้าน|ทหารยาม|โจรป่า|เด็กๆ|พ่อของ.+|แม่ของ.+|ภรรยาของ.+|สามีของ.+"
    r")$",
    re.IGNORECASE,
)


class BibleAuditReport(BaseModel):
    """Structured diagnostic health report for a NovelBible."""

    title: str = ""
    source_language: str = ""
    target_language: str = ""
    total_characters: int = 0
    total_glossary: int = 0
    total_relationships: int = 0
    unresolved_relationships: List[Tuple[str, str, str]] = Field(default_factory=list)
    unresolved_relational_pronouns: List[Tuple[str, str, str]] = Field(default_factory=list)
    asymmetric_relationships: List[Tuple[str, str, str]] = Field(default_factory=list)
    potentially_inverted_pairs: List[Tuple[str, str, str, str]] = Field(default_factory=list)
    character_glossary_overlaps: List[Tuple[str, str, str]] = Field(default_factory=list)
    duplicate_glossary_targets: Dict[str, List[str]] = Field(default_factory=dict)
    generic_mob_candidates: List[Tuple[str, str]] = Field(default_factory=list)
    missing_original_name: List[str] = Field(default_factory=list)
    missing_pronouns: List[str] = Field(default_factory=list)


class BibleRepairReport(BaseModel):
    """Summary of before/after audit results and backup location for repair_bible()."""

    dry_run: bool = True
    backup_path: Optional[str] = None
    removed_char_glossary_overlaps: int = 0
    resolved_relationship_keys: int = 0
    resolved_relational_pronoun_keys: int = 0
    before: BibleAuditReport
    after: BibleAuditReport


def _extract_asymmetric_role(label: str) -> Optional[str]:
    low = (label or "").strip().lower()
    for tok in ASYMMETRIC_ROLE_TOKENS:
        if low == tok or re.search(rf"(?:^|[\s/()]){re.escape(tok)}(?:$|[\s/()])", low):
            return tok
    return None


def audit_bible(bible: NovelBible) -> BibleAuditReport:
    """Perform a read-only diagnostic health audit of characters, glossary, and relationship graph."""
    report = BibleAuditReport(
        title=bible.title,
        source_language=bible.source_language,
        target_language=bible.target_language,
        total_characters=len(bible.characters),
        total_glossary=len(bible.glossary),
    )

    by_name_lower = {c.name.strip().lower(): c for c in bible.characters if c.name and c.name.strip()}
    char_orig_lower = {c.original_name.strip().lower() for c in bible.characters if c.original_name and c.original_name.strip()}
    all_known_keys = set(by_name_lower.keys()) | char_orig_lower | {
        a.strip().lower() for c in bible.characters for a in (c.aliases or []) if a and a.strip()
    }

    seen_inversion_pairs: Set[Tuple[str, str]] = set()

    for char in bible.characters:
        cname = (char.name or "").strip()
        corig = (char.original_name or "").strip()

        if not corig:
            report.missing_original_name.append(cname or "<unnamed>")
        if not char.pronouns or (not (char.pronouns.source or "").strip() and not (char.pronouns.target or "").strip()):
            report.missing_pronouns.append(cname or corig or "<unnamed>")

        if cname and GENERIC_MOB_RE.match(cname):
            report.generic_mob_candidates.append((cname, corig))

        # Audit relationships
        for target_key, label in (char.relationships or {}).items():
            report.total_relationships += 1
            t_low = target_key.strip().lower()
            if t_low not in all_known_keys:
                report.unresolved_relationships.append((cname, target_key, label))
                continue

            other = by_name_lower.get(t_low) or bible.find_character(target_key)
            if other is not None and other.name.strip().lower() != cname.lower():
                other_rels_lower = {k.strip().lower(): v for k, v in (other.relationships or {}).items()}
                back_label = other_rels_lower.get(cname.lower())
                if back_label is None:
                    report.asymmetric_relationships.append((cname, other.name, label))
                else:
                    pair_key = tuple(sorted((cname.lower(), other.name.strip().lower())))
                    if pair_key not in seen_inversion_pairs:
                        r1 = _extract_asymmetric_role(label)
                        r2 = _extract_asymmetric_role(back_label)
                        if r1 and r2 and r1 == r2:
                            seen_inversion_pairs.add(pair_key)
                            report.potentially_inverted_pairs.append((cname, other.name, label, back_label))

        # Audit relational pronouns
        if char.pronouns and char.pronouns.relational:
            for target_key, p_val in char.pronouns.relational.items():
                if target_key.strip().lower() not in all_known_keys:
                    report.unresolved_relational_pronouns.append((cname, target_key, p_val))

    # Audit glossary overlap with characters & duplicate targets
    tgt_to_sources: Dict[str, List[str]] = defaultdict(list)
    for item in bible.glossary:
        src = (item.source or "").strip()
        tgt = (item.target or "").strip()
        if (item.category or "").strip().lower() in ("character", "person") or src.lower() in char_orig_lower:
            report.character_glossary_overlaps.append((src, tgt, item.category))
        if tgt:
            tgt_to_sources[tgt].append(src)

    report.duplicate_glossary_targets = {
        tgt: srcs for tgt, srcs in tgt_to_sources.items() if len(srcs) > 1
    }

    return report


def repair_bible(repo, dry_run: bool = True) -> BibleRepairReport:
    """Safely normalize and repair a project's NovelBible with automatic backup snapshot."""
    bible = repo.load_bible(load_summaries=False)
    before_audit = audit_bible(bible)

    working = bible.model_copy(deep=True)
    # 1. Remove character-overlapping glossary entries
    char_orig_lower = {c.original_name.strip().lower() for c in working.characters if c.original_name and c.original_name.strip()}
    filtered_glossary = []
    removed_overlaps = 0
    for item in working.glossary:
        src_low = (item.source or "").strip().lower()
        if (item.category or "").strip().lower() in ("character", "person") or src_low in char_orig_lower:
            removed_overlaps += 1
            continue
        filtered_glossary.append(item)
    working.glossary = filtered_glossary

    # 2. Run unified sanitizer (deduplicates, normalizes Thai phonetic + Katakana keys, cleans pronouns/voices)
    working = sanitize_bible(working, use_legacy_migrations=False)

    # 3. Extra pass for unresolved relationship / relational pronoun keys
    resolved_rels = 0
    resolved_prons = 0
    for char in working.characters:
        if char.relationships:
            next_rels: Dict[str, str] = {}
            for rk, rv in char.relationships.items():
                canon = resolve_canonical_name(rk, working, phonetic_matcher=phonetic_matches_katakana)
                key_out = canon or rk
                if canon and canon != rk:
                    resolved_rels += 1
                if key_out.strip().lower() == char.name.strip().lower():
                    continue
                if key_out not in next_rels or len(rv) >= len(next_rels[key_out]):
                    next_rels[key_out] = rv
            char.relationships = next_rels

        if char.pronouns and char.pronouns.relational:
            next_pr: Dict[str, str] = {}
            for rk, rv in char.pronouns.relational.items():
                canon = resolve_canonical_name(rk, working, phonetic_matcher=phonetic_matches_katakana)
                key_out = canon or rk
                if canon and canon != rk:
                    resolved_prons += 1
                if key_out not in next_pr or len(rv) >= len(next_pr[key_out]):
                    next_pr[key_out] = rv
            char.pronouns.relational = next_pr

    after_audit = audit_bible(working)
    backup_path_str: Optional[str] = None

    if not dry_run:
        bible_file = repo.bible_file_path()
        if bible_file.exists():
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            backup_dir = repo.novel_dir / "backups" / f"bible_repair_{ts}"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_file = backup_dir / "bible.yaml"
            shutil.copy2(bible_file, backup_file)
            backup_path_str = str(backup_file)
        # Persist repaired bible (preserving summaries by saving via save_settings/save_edited_bible)
        repo.save_edited_bible(working)

    return BibleRepairReport(
        dry_run=dry_run,
        backup_path=backup_path_str,
        removed_char_glossary_overlaps=removed_overlaps,
        resolved_relationship_keys=max(
            resolved_rels,
            max(0, len(before_audit.unresolved_relationships) - len(after_audit.unresolved_relationships)),
        ),
        resolved_relational_pronoun_keys=max(
            resolved_prons,
            max(0, len(before_audit.unresolved_relational_pronouns) - len(after_audit.unresolved_relational_pronouns)),
        ),
        before=before_audit,
        after=after_audit,
    )
