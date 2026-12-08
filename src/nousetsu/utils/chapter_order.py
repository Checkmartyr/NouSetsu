"""Zero-LLM pre-flight chapter ordering anomaly detector for Translation & Scraper guardrails."""
from dataclasses import dataclass, field
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

_LEADING_FILE_PREFIX_RE = re.compile(r"^\s*\d{1,5}\s*[-_.\s]+\s*")
_PROLOGUE_RE = re.compile(r"(?:^|\b)(?:prologue|prolog)\b|プロローグ|序章|บทนำ", re.I)
_EPILOGUE_RE = re.compile(r"(?:^|\b)(?:epilogue|epilog)\b|エピローグ|終章|บทส่งท้าย", re.I)
_EXPLICIT_CHAPTER_RE = re.compile(
    r"(?:\b(?:chapter|ch[\.-]?|episode|ep[\.-]?|ตอนที่|ตอน)\s*(\d+(?:\.\d+)?)\b|第\s*(\d+(?:\.\d+)?)\s*[話章节回])",
    re.I,
)
_MULTIPART_PATTERNS = [
    re.compile(r"^(?P<stem>.+?)[\s　]*その\s*(?P<num>\d+)\s*$"),
    re.compile(r"^(?P<stem>.+?)[\s　]*(?:part|pt\.?)\s*(?P<num>\d+)\s*$", re.I),
    re.compile(r"^(?P<stem>.+?)[\s　]*[（\(]\s*(?P<num>\d+)\s*[）\)]\s*$"),
    re.compile(r"^(?P<stem>.+?)[\s　]*(?P<num>\d{1,2})\s*$"),
]
_JP_PART_MAP = {"前編": 1, "中編": 2, "後編": 3}
_JP_PART_RE = re.compile(r"^(?P<stem>.+?)[\s　・\-]*(?P<label>前編|中編|後編)\s*$")


@dataclass
class ChapterOrderAudit:
    """Result of pre-flight chapter sequence sanity inspection."""

    is_suspected_reversed: bool = False
    confidence: float = 0.0
    reasons: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def format_warning(self) -> str:
        if not self.is_suspected_reversed:
            return ""
        detail = "; ".join(self.reasons)
        return f"Suspected reversed chapter order (confidence={self.confidence:.2f}): {detail}"


def _strip_file_prefix(raw_title: str) -> str:
    """Strip leading numeric filename prefix (e.g. '0001 - Title' -> 'Title')."""
    text = (raw_title or "").strip()
    stripped = _LEADING_FILE_PREFIX_RE.sub("", text, count=1).strip()
    return stripped or text


def _split_multipart_title(title: str) -> Tuple[str, Optional[int]]:
    """Split a cleaned title into (base_stem, part_number) if a multi-part suffix is present."""
    cleaned = re.sub(r"[\s　]+", " ", (title or "").strip())
    jp_m = _JP_PART_RE.match(cleaned)
    if jp_m:
        stem = jp_m.group("stem").strip(" -:|—　")
        if len(stem) >= 2:
            return stem.casefold(), _JP_PART_MAP[jp_m.group("label")]

    for pat in _MULTIPART_PATTERNS:
        m = pat.match(cleaned)
        if m:
            stem = m.group("stem").strip(" -:|—　")
            if len(stem) >= 2:
                try:
                    num = int(m.group("num"))
                    if 1 <= num <= 50:
                        return stem.casefold(), num
                except ValueError:
                    pass
    return cleaned.casefold(), None


def _extract_explicit_chapter_num(title: str) -> Optional[float]:
    m = _EXPLICIT_CHAPTER_RE.search(title)
    if not m:
        return None
    raw = m.group(1) or m.group(2)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def audit_chapter_order(titles: Sequence[str]) -> ChapterOrderAudit:
    """Inspect a sequence of chapter titles or filename stems for reverse-order anomalies."""
    n = len(titles)
    if n < 2:
        return ChapterOrderAudit(metrics={"total_chapters": n})

    cleaned_titles = [_strip_file_prefix(t) for t in titles]
    parsed = [_split_multipart_title(t) for t in cleaned_titles]

    ascending_pairs = 0
    descending_pairs = 0
    descending_examples: List[str] = []

    for i in range(n - 1):
        stem_a, part_a = parsed[i]
        stem_b, part_b = parsed[i + 1]
        if not stem_a or not stem_b:
            continue
        same_stem = (
            stem_a == stem_b
            or (part_a is None and part_b is not None and stem_a.endswith("/" + stem_b))
            or (part_b is None and part_a is not None and stem_b.endswith("/" + stem_a))
        )
        if not same_stem or (part_a is None and part_b is None):
            continue
        num_a = 1 if part_a is None else part_a
        num_b = 1 if part_b is None else part_b
        if num_b == num_a + 1 or (part_a is None and num_b == 2):
            ascending_pairs += 1
        elif num_a == num_b + 1 or (part_b is None and num_a == 2):
            descending_pairs += 1
            if len(descending_examples) < 3:
                descending_examples.append(f"#{i + 1} '{cleaned_titles[i]}' -> #{i + 2} '{cleaned_titles[i + 1]}'")

    edge = max(1, int(n * 0.15))
    pro_start = any(_PROLOGUE_RE.search(t) for t in cleaned_titles[:edge])
    pro_end = any(_PROLOGUE_RE.search(t) for t in cleaned_titles[-edge:]) if n >= 4 else False
    epi_start = any(_EPILOGUE_RE.search(t) for t in cleaned_titles[:edge]) if n >= 4 else False
    epi_end = any(_EPILOGUE_RE.search(t) for t in cleaned_titles[-edge:])

    explicit_nums = [_extract_explicit_chapter_num(t) for t in cleaned_titles]
    valid_explicit = [val for val in explicit_nums if val is not None]
    exp_inc = 0
    exp_dec = 0
    for i in range(len(valid_explicit) - 1):
        if valid_explicit[i + 1] > valid_explicit[i]:
            exp_inc += 1
        elif valid_explicit[i + 1] < valid_explicit[i]:
            exp_dec += 1
    exp_total = exp_inc + exp_dec
    explicit_reversed = bool(
        exp_total >= 3
        and valid_explicit[0] > valid_explicit[-1]
        and (exp_dec / exp_total) >= 0.75
    )

    reasons: List[str] = []
    confidence = 0.0

    total_multipart = ascending_pairs + descending_pairs
    if descending_pairs >= 3 and total_multipart > 0 and (descending_pairs / total_multipart) >= 0.75:
        ratio = descending_pairs / total_multipart
        example_str = f" (e.g. {', '.join(descending_examples)})" if descending_examples else ""
        reasons.append(
            f"{descending_pairs}/{total_multipart} adjacent multi-part title sequences run backwards{example_str}"
        )
        confidence = max(confidence, round(min(0.95, 0.7 + 0.25 * ratio), 2))

    if pro_end and not pro_start and (descending_pairs >= 1 or (epi_start and ascending_pairs == 0) or explicit_reversed):
        extra = " while an Epilogue appears near the beginning" if epi_start else ""
        reasons.append(f"Prologue appears at the end of the sequence{extra}")
        confidence = max(confidence, 0.95 if (descending_pairs >= 2 or epi_start) else 0.85)

    if explicit_reversed:
        reasons.append(
            f"Explicit chapter numbers decrease across {exp_dec}/{exp_total} transitions "
            f"({valid_explicit[0]:g} -> {valid_explicit[-1]:g})"
        )
        confidence = max(confidence, round(min(0.99, exp_dec / exp_total), 2))

    return ChapterOrderAudit(
        is_suspected_reversed=bool(reasons),
        confidence=confidence,
        reasons=reasons,
        metrics={
            "total_chapters": n,
            "multipart_ascending": ascending_pairs,
            "multipart_descending": descending_pairs,
            "prologue_at_start": pro_start,
            "prologue_at_end": pro_end,
            "epilogue_at_start": epi_start,
            "epilogue_at_end": epi_end,
            "explicit_increases": exp_inc,
            "explicit_decreases": exp_dec,
        },
    )
