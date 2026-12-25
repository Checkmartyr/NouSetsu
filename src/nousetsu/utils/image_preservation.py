"""Deterministic Markdown and HTML image preservation utilities for novel translation.

Guarantees that embedded chapter illustrations (e.g. `![Illustration](assets/ill_001.jpg)`,
external `https://...` Markdown images, or HTML `<img ...>` tags) are never lost,
mangled, or stripped across LLM drafting, critique, polishing, chunking, or Google
Translate safety fallbacks.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# Matches Markdown image syntax: ![alt](src) or ![alt](src "title")
MARKDOWN_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\r\n]+)\)")

# Matches HTML <img> tags: <img src="..." alt="..." />
HTML_IMAGE_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)

# Combined pattern matching either Markdown image or HTML <img> tag
IMAGE_TAG_RE = re.compile(
    r"(?P<md>!\[[^\]]*\]\([^)\r\n]+\))|(?P<html><img\b[^>]*>)",
    re.IGNORECASE,
)

# Leading chapter heading detector (mirrors PolishingAgent header patterns)
_LEADING_HEADER_RE = re.compile(
    r"^(?:"
    r"#+\s+.+|"
    r"(?:\*\*)?(?:\d+[\s_.-]+)?(?:Chapter|Chapitre|Capítulo|Kapitel|Hoofdstuk|Глава|Episode|Ep\.)\s+\d+.*|"
    r"(?:\*\*)?(?:\d+[\s_.-]+)?บทที่\s*\d+.*|"
    r"(?:\*\*)?(?:\d+[\s_.-]+)?第\s*[\d一二三四五六七八九十百千]+\s*[章回节話话].*|"
    r"(?:\*\*)?(?:\d+[\s_.-]+)?제\s*\d+\s*장.*"
    r")$",
    re.IGNORECASE,
)

_HTML_SRC_RE = re.compile(r"""\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))""", re.IGNORECASE)
_HTML_ALT_RE = re.compile(r"""\balt\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_MD_TITLE_SUFFIX_RE = re.compile(r"""^(.*?)\s+("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')$""")


@dataclass(frozen=True)
class ImageReference:
    """Structured metadata for an image embedded in chapter text."""

    raw_tag: str
    kind: str  # "markdown" or "html"
    alt: str
    src: str
    title: Optional[str]
    start: int
    end: int
    line_index: int
    total_lines: int
    line_ratio: float
    is_top: bool
    after_header: bool
    is_bottom: bool


def _parse_markdown_target(raw_target: str) -> Tuple[str, Optional[str]]:
    """Split Markdown image destination into (src, optional_title)."""
    target = raw_target.strip()
    title: Optional[str] = None
    m_title = _MD_TITLE_SUFFIX_RE.match(target)
    if m_title:
        target = m_title.group(1).strip()
        title = m_title.group(2)

    if target.startswith("<") and target.endswith(">") and len(target) >= 2:
        target = target[1:-1].strip()

    return target, title


def _format_markdown_image(alt: str, src: str, title: Optional[str] = None) -> str:
    """Format a Markdown image tag with exact canonical src."""
    formatted_src = f"<{src}>" if (" " in src and not src.startswith("<")) else src
    if title:
        return f"![{alt}]({formatted_src} {title})"
    return f"![{alt}]({formatted_src})"


def _extract_html_src_alt(tag: str) -> Tuple[str, str]:
    """Extract src and alt attributes from an HTML <img> tag."""
    src_m = _HTML_SRC_RE.search(tag)
    src = ""
    if src_m:
        src = (src_m.group(1) or src_m.group(2) or src_m.group(3) or "").strip()
    alt_m = _HTML_ALT_RE.search(tag)
    alt = ""
    if alt_m:
        alt = (alt_m.group(1) if alt_m.group(1) is not None else (alt_m.group(2) or "")).strip()
    return src, alt


def _replace_html_src(tag: str, new_src: str) -> str:
    """Replace the src attribute inside an HTML <img> tag with canonical new_src."""
    def _sub(match: re.Match) -> str:
        raw = match.group(0)
        if '"' in raw:
            return f'src="{new_src}"'
        if "'" in raw:
            return f"src='{new_src}'"
        return f'src="{new_src}"'

    if _HTML_SRC_RE.search(tag):
        return _HTML_SRC_RE.sub(_sub, tag, count=1)
    return tag


def _basename_key(src: str) -> str:
    """Extract normalized filename basename for fuzzy path-repair matching."""
    cleaned = src.strip().split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    cleaned = re.sub(r"\s*/\s*", "/", cleaned)
    return Path(cleaned).name.lower()


def _is_image_only_line(line: str) -> bool:
    """Return True if a non-empty line contains only image tags and whitespace."""
    stripped = line.strip()
    if not stripped:
        return False
    without_imgs = IMAGE_TAG_RE.sub("", stripped).strip()
    return without_imgs == ""


def extract_images(text: str) -> List[ImageReference]:
    """Extract all Markdown and HTML images in document order with positional metadata."""
    if not text:
        return []

    lines = text.splitlines()
    total_lines = max(len(lines), 1)

    # Identify first/last non-empty non-image prose lines and leading chapter header
    header_line_idx: Optional[int] = None
    first_prose_idx: Optional[int] = None
    last_prose_idx: Optional[int] = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or _is_image_only_line(line):
            continue
        if header_line_idx is None and idx < 8 and _LEADING_HEADER_RE.match(stripped):
            header_line_idx = idx
            continue
        if first_prose_idx is None:
            first_prose_idx = idx
        last_prose_idx = idx

    # Precompute cumulative line start offsets for fast char-offset -> line_index lookup
    line_starts: List[int] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        line_starts.append(pos)
        pos += len(line)
    if not line_starts:
        line_starts = [0]

    def _offset_to_line(offset: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo

    refs: List[ImageReference] = []
    for match in IMAGE_TAG_RE.finditer(text):
        raw_tag = match.group(0)
        if match.group("md") is not None:
            md_m = MARKDOWN_IMAGE_RE.match(raw_tag)
            if not md_m:
                continue
            alt = md_m.group(1)
            src, title = _parse_markdown_target(md_m.group(2))
            if not src:
                continue
            kind = "markdown"
        else:
            src, alt = _extract_html_src_alt(raw_tag)
            if not src:
                continue
            title = None
            kind = "html"

        line_idx = _offset_to_line(match.start())
        line_ratio = line_idx / max(total_lines - 1, 1)
        is_top = first_prose_idx is None or line_idx < first_prose_idx
        after_header = bool(
            is_top
            and header_line_idx is not None
            and line_idx > header_line_idx
        )
        is_bottom = last_prose_idx is not None and line_idx > last_prose_idx

        refs.append(
            ImageReference(
                raw_tag=raw_tag,
                kind=kind,
                alt=alt,
                src=src,
                title=title,
                start=match.start(),
                end=match.end(),
                line_index=line_idx,
                total_lines=total_lines,
                line_ratio=line_ratio,
                is_top=is_top,
                after_header=after_header,
                is_bottom=is_bottom,
            )
        )

    return refs


def has_images(text: str) -> bool:
    """Return True if text contains at least one Markdown or HTML image tag."""
    return bool(text and IMAGE_TAG_RE.search(text))


def strip_image_tags(text: str) -> str:
    """Remove all Markdown and HTML image tags while preserving surrounding prose."""
    if not text:
        return text
    cleaned = IMAGE_TAG_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def split_preserving_images(text: str) -> List[Tuple[bool, str]]:
    """Split text into ordered `(is_image, segment)` tuples so image tags bypass MT/filters."""
    if not text:
        return []
    parts: List[Tuple[bool, str]] = []
    last = 0
    for match in IMAGE_TAG_RE.finditer(text):
        if match.start() > last:
            parts.append((False, text[last:match.start()]))
        parts.append((True, match.group(0)))
        last = match.end()
    if last < len(text):
        parts.append((False, text[last:]))
    return parts


def _find_leading_header_end_block_idx(blocks: List[str]) -> Optional[int]:
    """Return index of leading chapter header block if target_text opens with one."""
    if not blocks:
        return None
    first_lines = [l.strip() for l in blocks[0].splitlines() if l.strip()]
    if not first_lines:
        return None
    if _LEADING_HEADER_RE.match(first_lines[0]):
        return 0
    if len(first_lines) > 1 and re.match(r"^\d+$", first_lines[0]) and _LEADING_HEADER_RE.match(first_lines[1]):
        return 0
    return None


def ensure_images_preserved(reference_text: str, target_text: str) -> str:
    """Ensure every image in `reference_text` is preserved with canonical URL/path in `target_text`.

    Behavior:
    - If `reference_text` has no images, returns `target_text` unchanged.
    - If `target_text` kept the image with exact `src` (even with localized alt text), retains LLM placement.
    - If `target_text` mangled the directory prefix or added spaces while keeping the filename,
      repairs `src` in-place back to the exact canonical reference `src`.
    - If `target_text` dropped one or more images completely, re-inserts them at their
      matching structural/proportional paragraph position (after header, top, middle, or bottom).
    """
    if not reference_text:
        return target_text

    ref_images = extract_images(reference_text)
    if not ref_images:
        return target_text

    if not target_text or not target_text.strip():
        return "\n\n".join(img.raw_tag for img in ref_images)

    target_images = extract_images(target_text)
    matched_target_indices: set[int] = set()
    repairs: List[Tuple[int, int, str]] = []  # (start, end, replacement_tag)
    missing_refs: List[ImageReference] = []

    for ref in ref_images:
        # Pass 1: exact src match (ignoring surrounding whitespace)
        exact_idx: Optional[int] = None
        for idx, tgt in enumerate(target_images):
            if idx in matched_target_indices:
                continue
            if tgt.src.strip() == ref.src.strip():
                exact_idx = idx
                break

        if exact_idx is not None:
            matched_target_indices.add(exact_idx)
            tgt = target_images[exact_idx]
            # Normalize any accidental whitespace around URL inside Markdown parentheses
            if tgt.kind == "markdown":
                expected_tag = _format_markdown_image(tgt.alt, ref.src, tgt.title or ref.title)
                if tgt.raw_tag != expected_tag and tgt.src != ref.src:
                    repairs.append((tgt.start, tgt.end, expected_tag))
            continue

        # Pass 2: basename match (e.g. LLM translated `assets/` -> `สินทรัพย์/` or dropped folder prefix)
        ref_base = _basename_key(ref.src)
        fuzzy_idx: Optional[int] = None
        if ref_base:
            for idx, tgt in enumerate(target_images):
                if idx in matched_target_indices:
                    continue
                if _basename_key(tgt.src) == ref_base:
                    fuzzy_idx = idx
                    break

        if fuzzy_idx is not None:
            matched_target_indices.add(fuzzy_idx)
            tgt = target_images[fuzzy_idx]
            if tgt.kind == "markdown":
                repaired = _format_markdown_image(tgt.alt, ref.src, tgt.title or ref.title)
            else:
                repaired = _replace_html_src(tgt.raw_tag, ref.src)
            logger.info("Repaired altered image path in translation: %r -> %r", tgt.src, ref.src)
            repairs.append((tgt.start, tgt.end, repaired))
            continue

        missing_refs.append(ref)

    # Apply in-place URL repairs from right to left so string offsets stay valid
    result = target_text
    if repairs:
        for start, end, replacement in sorted(repairs, key=lambda item: item[0], reverse=True):
            result = result[:start] + replacement + result[end:]

    if not missing_refs:
        return result

    logger.info(
        "Restoring %d omitted image(s) into translated text: %s",
        len(missing_refs),
        [m.src for m in missing_refs],
    )

    # Split result into paragraph blocks for clean structural insertion
    blocks = [b for b in re.split(r"\r?\n\s*\r?\n", result.strip()) if b.strip()]
    if not blocks:
        return "\n\n".join(img.raw_tag for img in ref_images)

    header_block_idx = _find_leading_header_end_block_idx(blocks)

    top_before_header: List[str] = []
    top_after_header: List[str] = []
    middle_items: List[Tuple[float, str]] = []
    bottom_items: List[str] = []

    for ref in missing_refs:
        if ref.is_top:
            if ref.after_header or header_block_idx is not None:
                top_after_header.append(ref.raw_tag)
            else:
                top_before_header.append(ref.raw_tag)
        elif ref.is_bottom:
            bottom_items.append(ref.raw_tag)
        else:
            middle_items.append((ref.line_ratio, ref.raw_tag))

    # Insert middle items proportionally while maintaining relative order
    if middle_items:
        base_len = len(blocks)
        min_insert = (header_block_idx + 1) if header_block_idx is not None else 0
        # Compute target indices against original block count, then insert from back to front
        indexed_inserts: List[Tuple[int, int, str]] = []
        for order_i, (ratio, tag) in enumerate(middle_items):
            pos = int(round(ratio * base_len))
            pos = max(min_insert, min(base_len, pos))
            indexed_inserts.append((pos, order_i, tag))

        # Group by target block index so adjacent images stay in original order
        by_pos: dict[int, List[str]] = {}
        for pos, _, tag in indexed_inserts:
            by_pos.setdefault(pos, []).append(tag)

        for pos in sorted(by_pos.keys(), reverse=True):
            blocks[pos:pos] = by_pos[pos]

    # Insert top-after-header items immediately after leading header block (if present)
    if top_after_header:
        if header_block_idx is not None:
            insert_at = header_block_idx + 1
            blocks[insert_at:insert_at] = top_after_header
        else:
            blocks = top_after_header + blocks

    if top_before_header:
        blocks = top_before_header + blocks

    if bottom_items:
        blocks.extend(bottom_items)

    return "\n\n".join(blocks)


def find_missing_or_altered_images(reference_text: str, target_text: str) -> List[str]:
    """Return list of reference image `src` values missing or altered in `target_text`."""
    ref_images = extract_images(reference_text)
    if not ref_images:
        return []
    target_srcs = [img.src.strip() for img in extract_images(target_text)]
    remaining = list(target_srcs)
    missing: List[str] = []
    for ref in ref_images:
        key = ref.src.strip()
        if key in remaining:
            remaining.remove(key)
        else:
            missing.append(ref.src)
    return missing
