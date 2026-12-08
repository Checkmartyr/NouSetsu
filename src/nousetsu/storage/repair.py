"""Repair and realignment engine for chapter sequence collisions and metadata sync."""
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Optional, Tuple

from nousetsu.batch.scanner import ChapterScanner, ChapterTask
from nousetsu.models.bible import ChapterSummary
from nousetsu.storage.repository import NovelRepository

logger = logging.getLogger(__name__)


@dataclass
class RealignmentReport:
    folder: str
    total_chapters: int = 0
    realigned_chapters: List[Tuple[str, int, int]] = field(default_factory=list)
    summaries_moved: List[Tuple[str, str]] = field(default_factory=list)
    summaries_reconstructed: List[int] = field(default_factory=list)
    traces_migrated: List[Tuple[str, str]] = field(default_factory=list)
    metadata_entries_updated: int = 0
    rag_reindexed: bool = False
    backup_path: Optional[str] = None
    dry_run: bool = False


def _extract_text_synopsis(file_path: Path, max_chars: int = 600) -> Tuple[str, str]:
    """Extract a clean title and opening synopsis snippet from a markdown/text chapter file."""
    try:
        text = file_path.read_text(encoding="utf-8")
    except Exception:
        return file_path.stem, f"Content of {file_path.stem}"

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return file_path.stem, f"Empty chapter {file_path.stem}"

    # Extract title from markdown heading or first line
    first_line = lines[0]
    title = re.sub(r"^#+\s*", "", first_line).strip() or file_path.stem

    # Extract synopsis from early paragraphs
    body_paras = [l for l in lines[1:10] if not l.startswith("#")]
    synopsis = " ".join(body_paras)[:max_chars].strip()
    if not synopsis:
        synopsis = f"Chapter events for {title}."
    elif len(synopsis) >= max_chars:
        synopsis += "..."

    return title, synopsis


def realign_project_folder(
    repository: NovelRepository,
    folder: str,
    dry_run: bool = False,
    re_chronicle: bool = False,
) -> RealignmentReport:
    """
    Realign chapter numbers, resolve collisions, update metadata.json,
    relocate summaries and traces, and re-index RAG for a novel volume folder.
    """
    report = RealignmentReport(folder=folder, dry_run=dry_run)
    project_dir = repository.root_dir

    # 1. Resolve input and output directories
    input_dir = project_dir / folder
    if not input_dir.exists():
        raise FileNotFoundError(f"Folder '{folder}' does not exist in project '{project_dir}'.")

    cfg = repository.load_config()
    output_dir = cfg.get_volume_output_path(project_dir, folder)
    if not output_dir.exists():
        cand_out = cfg.get_output_path(project_dir)
        if cand_out.exists() and cand_out.name == folder:
            output_dir = cand_out

    # 2. Scan tasks with collision-aware scanner
    scanner = ChapterScanner(repository)
    tasks = scanner.scan_directory(input_dir, output_dir)
    report.total_chapters = len(tasks)

    # 3. Check for metadata mismatches
    all_metadata = repository.load_all_metadata()
    tasks_to_realign: List[Tuple[ChapterTask, int, int]] = []

    for task in tasks:
        composite_key = f"{output_dir.name}/{task.source_file.stem}"
        for k in (composite_key, task.source_file.stem):
            meta = all_metadata.get(k)
            if meta and meta.chapter_num != task.chapter_num:
                if not any(t[0].chapter_num == task.chapter_num for t in tasks_to_realign):
                    tasks_to_realign.append((task, meta.chapter_num, task.chapter_num))
                    report.realigned_chapters.append((task.source_file.name, meta.chapter_num, task.chapter_num))

    # Also detect if summaries currently contain misplaced extra chapters
    summaries_dir = repository.summaries_dir / folder
    old_to_new_summaries: List[Tuple[int, int]] = []
    for _, old_num, new_num in report.realigned_chapters:
        old_file = summaries_dir / f"chapter_{old_num:04d}.json"
        if old_file.exists():
            old_to_new_summaries.append((old_num, new_num))

    if dry_run:
        return report

    # 4. Create Safety Backup
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = repository.novel_dir / "backups" / f"realign_{folder}_{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if repository.project_metadata_file_path().exists():
        shutil.copy2(repository.project_metadata_file_path(), backup_dir / "metadata.json")
    if summaries_dir.exists():
        shutil.copytree(summaries_dir, backup_dir / "summaries", dirs_exist_ok=True)
    report.backup_path = str(backup_dir)

    # 5. Relocate and update moved summaries (e.g. Extra Chapters 1..10 -> 35..44)
    if summaries_dir.exists() and old_to_new_summaries:
        summaries_dir.mkdir(parents=True, exist_ok=True)
        # Process in descending order of old_num to prevent accidental self-overwrite
        for old_num, new_num in sorted(old_to_new_summaries, key=lambda x: x[0], reverse=True):
            old_s_path = summaries_dir / f"chapter_{old_num:04d}.json"
            new_s_path = summaries_dir / f"chapter_{new_num:04d}.json"
            if old_s_path.exists():
                try:
                    with open(old_s_path, "r", encoding="utf-8") as sf:
                        s_data = json.load(sf)
                    s_data["chapter_num"] = new_num
                    s_data["folder"] = folder
                    with open(new_s_path, "w", encoding="utf-8") as nf:
                        json.dump(s_data, nf, indent=2, ensure_ascii=False)
                    report.summaries_moved.append((old_s_path.name, new_s_path.name))
                except Exception as e:
                    logger.error(f"Failed to relocate summary {old_s_path.name} to {new_s_path.name}: {e}")

    # 6. Reconstruct missing/overwritten summaries for Chapters 1..10
    chronicler_agent = None
    if re_chronicle:
        try:
            from nousetsu.agents.chronicler import ChroniclerAgent
            chronicler_agent = ChroniclerAgent()
        except Exception as e:
            logger.warning(f"Could not instantiate ChroniclerAgent for re-chronicling: {e}")

    for task in tasks:
        # If this chapter was one of the overwritten old slots (or summary doesn't exist)
        s_path = summaries_dir / f"chapter_{task.chapter_num:04d}.json"
        is_vacated_slot = any(old_num == task.chapter_num for old_num, _ in old_to_new_summaries)

        if is_vacated_slot or not s_path.exists():
            clean_title, synopsis = _extract_text_synopsis(
                task.output_file if task.output_file.exists() else task.source_file
            )

            if chronicler_agent and task.output_file.exists():
                try:
                    translated_text = task.output_file.read_text(encoding="utf-8")
                    ch_summary = chronicler_agent.chronicle(
                        chapter_num=task.chapter_num,
                        chapter_title=clean_title,
                        translated_text=translated_text,
                        genre=cfg.genre,
                        source_lang=cfg.source_language,
                        folder=folder,
                    )
                    with open(s_path, "w", encoding="utf-8") as f:
                        json.dump(ch_summary.model_dump(), f, indent=2, ensure_ascii=False)
                    report.summaries_reconstructed.append(task.chapter_num)
                    continue
                except Exception as e:
                    logger.warning(f"ChroniclerAgent failed for chapter {task.chapter_num}, using fallback: {e}")

            # Fallback structural summary
            fallback_summary = ChapterSummary(
                chapter_num=task.chapter_num,
                title=clean_title,
                synopsis=synopsis,
                key_events=[f"Events of {clean_title}"],
                folder=folder,
            )
            with open(s_path, "w", encoding="utf-8") as f:
                json.dump(fallback_summary.model_dump(), f, indent=2, ensure_ascii=False)
            report.summaries_reconstructed.append(task.chapter_num)

    # 7. Migrate Traces
    traces_dir = repository.traces_dir / folder
    if traces_dir.exists() and old_to_new_summaries:
        for old_num, new_num in sorted(old_to_new_summaries, key=lambda x: x[0], reverse=True):
            old_trace_json = traces_dir / f"chapter_{old_num:04d}.json"
            new_trace_json = traces_dir / f"chapter_{new_num:04d}.json"
            if old_trace_json.exists():
                try:
                    with open(old_trace_json, "r", encoding="utf-8") as tf:
                        t_data = json.load(tf)
                    t_data["chapter_id"] = f"chapter_{new_num:04d}"
                    t_data["chapter_num"] = new_num
                    with open(new_trace_json, "w", encoding="utf-8") as ntf:
                        json.dump(t_data, ntf, indent=2, ensure_ascii=False)
                except Exception as e:
                    logger.warning(f"Could not migrate trace {old_trace_json.name}: {e}")

            old_trace_jsonl = traces_dir / f"chapter_{old_num:04d}.jsonl"
            new_trace_jsonl = traces_dir / f"chapter_{new_num:04d}.jsonl"
            if old_trace_jsonl.exists():
                try:
                    shutil.copy2(old_trace_jsonl, new_trace_jsonl)
                except Exception:
                    pass
            report.traces_migrated.append((f"chapter_{old_num:04d}", f"chapter_{new_num:04d}"))

    # 8. Update metadata.json entries
    for task, _, new_num in tasks_to_realign:
        composite_key = f"{output_dir.name}/{task.source_file.stem}"
        for k in (composite_key, task.source_file.stem):
            meta = all_metadata.get(k)
            if meta and (not meta.source_file or Path(meta.source_file).name == task.source_file.name):
                meta.chapter_num = new_num
                meta.chapter_id = f"chapter_{new_num:04d}"
        report.metadata_entries_updated += 1

    repository.save_all_metadata(all_metadata)

    # 9. Cleanly re-index RAG for this folder
    try:
        from nousetsu.rag.migration import migrate_project_to_rag
        migrate_project_to_rag(
            repository=repository,
            folder_filter=folder,
            embed=False,
            include_summaries=True,
            include_chunks=True,
            include_bible=False,
            include_arcs=False,
        )
        report.rag_reindexed = True
    except Exception as e:
        logger.warning(f"RAG re-indexing skipped or failed during realignment: {e}")

    return report


@dataclass
class ReverseOrderReport:
    folder: str
    mode: str = "reindex"
    total_chapters: int = 0
    raw_renamed: List[Tuple[str, str]] = field(default_factory=list)
    translated_renamed: List[Tuple[str, str]] = field(default_factory=list)
    summaries_relocated: int = 0
    traces_relocated: int = 0
    scraper_receipts_updated: int = 0
    metadata_entries_updated: int = 0
    arcs_archived: int = 0
    backup_path: Optional[str] = None
    dry_run: bool = False


_NUMERIC_PREFIX_RE = re.compile(r"^\s*\d+\s*[-_.]\s*")


def _strip_numeric_prefix(stem: str) -> str:
    stripped = _NUMERIC_PREFIX_RE.sub("", stem, count=1).strip()
    return stripped or stem


def _two_phase_rename(pairs: List[Tuple[Path, Path]]) -> None:
    """Safely rename a set of files whose targets overlap with source names (Windows-safe)."""
    active = [(src, dst) for src, dst in pairs if src != dst and src.exists()]
    if not active:
        return
    temp_pairs: List[Tuple[Path, Path]] = []
    for idx, (src, dst) in enumerate(active):
        tmp = src.parent / f"__nousetsu_rev_tmp_{idx:05d}__{src.name}"
        src.rename(tmp)
        temp_pairs.append((tmp, dst))
    for tmp, dst in temp_pairs:
        if dst.exists():
            dst.unlink()
        tmp.rename(dst)


def reverse_project_folder(
    repository: NovelRepository,
    folder: str = "raw_chapters",
    *,
    mode: str = "reindex",
    dry_run: bool = False,
) -> ReverseOrderReport:
    """Reverse chapter numbering (0001..NNNN -> NNNN..0001) to recover from a reversed scrape.

    Args:
        repository: Target project repository.
        folder: Raw folder name within project (default: 'raw_chapters').
        mode:
            - 'reindex': Reverse prefixes on both raw and translated chapters, remap metadata,
              traces, summaries, and scraper receipts, and archive inverted Story Arcs.
            - 'reset-translation': Reverse raw chapters and scraper receipts, and archive/reset
              translated chapters and .novel memory for a clean forward re-translation.
        dry_run: Preview planned renames without modifying disk.
    """
    if mode not in {"reindex", "reset-translation"}:
        raise ValueError(f"Unsupported repair mode '{mode}'. Expected 'reindex' or 'reset-translation'.")

    report = ReverseOrderReport(folder=folder, mode=mode, dry_run=dry_run)
    project_dir = repository.root_dir
    cfg = repository.load_config()

    input_dir = cfg.get_folder_path(project_dir, folder)
    if not input_dir.exists() or not input_dir.is_dir():
        raise FileNotFoundError(f"Folder '{folder}' does not exist in project '{project_dir}'.")

    default_out = (
        cfg.get_output_path(project_dir)
        if input_dir.resolve() == cfg.get_raw_path(project_dir).resolve()
        else None
    )
    output_dir = cfg.get_volume_output_path(project_dir, folder, default_output_path=default_out)

    scanner = ChapterScanner(repository)
    tasks = scanner.scan_directory(input_dir, output_dir)
    n = len(tasks)
    report.total_chapters = n
    if n < 2:
        return report

    pad = max(4, len(str(n)))
    # Build complete old -> new mapping (1 -> N, 2 -> N-1, ..., N -> 1)
    plan: List[Dict[str, Any]] = []
    old_name_to_new_name: Dict[str, str] = {}
    old_stem_to_entry: Dict[str, Dict[str, Any]] = {}
    for task in tasks:
        old_num = task.chapter_num
        new_num = n - old_num + 1
        title_part = _strip_numeric_prefix(task.source_file.stem)
        new_stem = f"{new_num:0{pad}d} - {title_part}"
        new_raw_name = f"{new_stem}{task.source_file.suffix}"
        new_out_name = f"{new_stem}.md"
        entry = {
            "task": task,
            "old_num": old_num,
            "new_num": new_num,
            "old_stem": task.source_file.stem,
            "new_stem": new_stem,
            "old_raw_path": task.source_file,
            "new_raw_path": input_dir / new_raw_name,
            "old_out_path": task.output_file,
            "new_out_path": output_dir / new_out_name,
        }
        plan.append(entry)
        old_name_to_new_name[task.source_file.name] = new_raw_name
        old_stem_to_entry[task.source_file.stem] = entry
        report.raw_renamed.append((task.source_file.name, new_raw_name))
        if mode == "reindex" and task.output_file.exists():
            report.translated_renamed.append((task.output_file.name, new_out_name))

    if dry_run:
        return report

    # 1. Create timestamped safety backup
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = repository.novel_dir / "backups" / f"reverse_order_{folder}_{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    if repository.project_metadata_file_path().exists():
        shutil.copy2(repository.project_metadata_file_path(), backup_dir / "metadata.json")
    if repository.bible_dir.exists():
        shutil.copytree(repository.bible_dir, backup_dir / "bible", dirs_exist_ok=True)
    if repository.summaries_dir.exists():
        shutil.copytree(repository.summaries_dir, backup_dir / "summaries", dirs_exist_ok=True)
    raw_meta_path = input_dir / "metadata.json"
    if raw_meta_path.exists():
        shutil.copy2(raw_meta_path, backup_dir / "raw_metadata.json")
    scraper_dir = repository.novel_dir / "scraper"
    if scraper_dir.exists():
        shutil.copytree(scraper_dir, backup_dir / "scraper", dirs_exist_ok=True)
    if mode == "reset-translation":
        if output_dir.exists():
            shutil.copytree(output_dir, backup_dir / output_dir.name, dirs_exist_ok=True)
        if repository.traces_dir.exists():
            shutil.copytree(repository.traces_dir, backup_dir / "traces", dirs_exist_ok=True)
    report.backup_path = str(backup_dir)

    # 2. Rename raw chapter files (two-phase)
    _two_phase_rename([(e["old_raw_path"], e["new_raw_path"]) for e in plan])

    # 3. Update raw_chapters/metadata.json if present
    if raw_meta_path.exists():
        try:
            raw_meta = json.loads(raw_meta_path.read_text(encoding="utf-8"))
            if isinstance(raw_meta.get("chapters"), list) and len(raw_meta["chapters"]) == n:
                reversed_chapters = list(reversed(raw_meta["chapters"]))
                for idx, ch in enumerate(reversed_chapters, start=1):
                    ch["index"] = idx
                    old_file = ch.get("file")
                    if old_file and old_file in old_name_to_new_name:
                        ch["file"] = old_name_to_new_name[old_file]
                raw_meta["chapters"] = reversed_chapters
                raw_meta["last_updated"] = datetime.now().astimezone().isoformat()
                raw_meta_path.write_text(json.dumps(raw_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning("Failed updating raw metadata.json during reverse_project_folder: %s", e)

    # 4. Update .novel/scraper/ receipts and snapshots so future incremental scrapes stay consistent
    if scraper_dir.exists():
        for receipt_path in scraper_dir.glob("sources-*/receipts/*.json"):
            try:
                rec = json.loads(receipt_path.read_text(encoding="utf-8"))
                old_file = rec.get("file")
                if old_file and old_file in old_name_to_new_name:
                    rec["file"] = old_name_to_new_name[old_file]
                    receipt_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                    report.scraper_receipts_updated += 1
            except Exception as e:
                logger.warning("Failed updating scraper receipt %s: %s", receipt_path, e)

        for snap_path in scraper_dir.glob("snapshots/*.json"):
            try:
                snap = json.loads(snap_path.read_text(encoding="utf-8"))
                if isinstance(snap.get("chapters"), list) and len(snap["chapters"]) == n:
                    rev_chs = list(reversed(snap["chapters"]))
                    for idx, ch in enumerate(rev_chs, start=1):
                        ch["index"] = idx
                    snap["chapters"] = rev_chs
                    snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                logger.warning("Failed updating scraper snapshot %s: %s", snap_path, e)

    if mode == "reset-translation":
        # Clear translated files and stateful .novel translation memory
        if output_dir.exists():
            for md in output_dir.glob("*.md"):
                md.unlink()
        if repository.project_metadata_file_path().exists():
            repository.save_all_metadata({})
        folder_summaries = repository.summaries_dir / folder
        if folder_summaries.exists():
            shutil.rmtree(folder_summaries)
        arcs_dir = repository.summaries_dir / "arcs"
        if arcs_dir.exists():
            report.arcs_archived = len(list(arcs_dir.glob("arc_*.json")))
            shutil.rmtree(arcs_dir)
        folder_traces = repository.traces_dir / folder
        if folder_traces.exists():
            shutil.rmtree(folder_traces)
        # Reset Novel Bible to a clean project shell preserving language/title/genre
        try:
            bible = repository.load_bible()
            bible.characters = []
            bible.glossary = {}
            bible.whole_story_summary = ""
            if hasattr(bible, "archived_arcs"):
                bible.archived_arcs = []
            repository.save_bible(bible)
        except Exception as e:
            logger.warning("Could not reset Novel Bible cleanly: %s", e)
        ChapterScanner.clear_sha256_cache()
        return report

    # 5. Reindex mode: rename translated chapters (two-phase)
    if output_dir.exists():
        _two_phase_rename([(e["old_out_path"], e["new_out_path"]) for e in plan if e["old_out_path"].exists()])

    # 6. Remap .novel/metadata.json entries
    all_metadata = repository.load_all_metadata()
    if all_metadata:
        updated_metadata: Dict[str, Any] = {}
        for key, meta in all_metadata.items():
            # Key can be "<output_dir.name>/<stem>" or bare "<stem>"
            if "/" in key:
                prefix, stem = key.split("/", 1)
                is_matching_folder = (prefix == output_dir.name)
            else:
                prefix, stem = None, key
                is_matching_folder = True

            if is_matching_folder and stem in old_stem_to_entry:
                entry = old_stem_to_entry[stem]
                new_num = entry["new_num"]
                new_stem = entry["new_stem"]
                new_key = f"{prefix}/{new_stem}" if prefix is not None else new_stem
                meta_copy = meta.model_copy(deep=True)
                meta_copy.chapter_num = new_num
                meta_copy.chapter_id = f"chapter_{new_num:04d}"
                meta_copy.source_file = str(entry["new_raw_path"])
                meta_copy.output_file = str(entry["new_out_path"])
                updated_metadata[new_key] = meta_copy
                report.metadata_entries_updated += 1
            else:
                updated_metadata[key] = meta
        repository.save_all_metadata(updated_metadata)

    # 7. Relocate chapter summaries in .novel/summaries/<folder>/ (two-phase)
    folder_summaries = repository.summaries_dir / folder
    if folder_summaries.exists():
        summary_pairs: List[Tuple[Path, Path]] = []
        for entry in plan:
            old_sp = folder_summaries / f"chapter_{entry['old_num']:04d}.json"
            new_sp = folder_summaries / f"chapter_{entry['new_num']:04d}.json"
            if old_sp.exists():
                summary_pairs.append((old_sp, new_sp))
        _two_phase_rename(summary_pairs)
        for entry in plan:
            new_sp = folder_summaries / f"chapter_{entry['new_num']:04d}.json"
            if new_sp.exists():
                try:
                    s_data = json.loads(new_sp.read_text(encoding="utf-8"))
                    s_data["chapter_num"] = entry["new_num"]
                    s_data["folder"] = folder
                    new_sp.write_text(json.dumps(s_data, ensure_ascii=False, indent=2), encoding="utf-8")
                    report.summaries_relocated += 1
                except Exception as e:
                    logger.warning("Failed updating summary %s: %s", new_sp, e)

    # 8. Relocate traces in .novel/traces/<folder>/ (two-phase)
    folder_traces = repository.traces_dir / folder
    if folder_traces.exists():
        trace_json_pairs: List[Tuple[Path, Path]] = []
        trace_jsonl_pairs: List[Tuple[Path, Path]] = []
        for entry in plan:
            old_tj = folder_traces / f"chapter_{entry['old_num']:04d}.json"
            new_tj = folder_traces / f"chapter_{entry['new_num']:04d}.json"
            if old_tj.exists():
                trace_json_pairs.append((old_tj, new_tj))
            old_tl = folder_traces / f"chapter_{entry['old_num']:04d}.jsonl"
            new_tl = folder_traces / f"chapter_{entry['new_num']:04d}.jsonl"
            if old_tl.exists():
                trace_jsonl_pairs.append((old_tl, new_tl))
        _two_phase_rename(trace_json_pairs)
        _two_phase_rename(trace_jsonl_pairs)
        for entry in plan:
            new_tj = folder_traces / f"chapter_{entry['new_num']:04d}.json"
            if new_tj.exists():
                try:
                    t_data = json.loads(new_tj.read_text(encoding="utf-8"))
                    t_data["chapter_id"] = f"chapter_{entry['new_num']:04d}"
                    t_data["chapter_num"] = entry["new_num"]
                    new_tj.write_text(json.dumps(t_data, ensure_ascii=False, indent=2), encoding="utf-8")
                    report.traces_relocated += 1
                except Exception as e:
                    logger.warning("Failed updating trace %s: %s", new_tj, e)

    # 9. Archive inverted Story Arcs and clear inverted macro summary in bible.yaml (already backed up)
    arcs_dir = repository.summaries_dir / "arcs"
    if arcs_dir.exists():
        arc_files = list(arcs_dir.glob("arc_*.json"))
        report.arcs_archived = len(arc_files)
        for af in arc_files:
            af.unlink()
    try:
        bible = repository.load_bible()
        bible.whole_story_summary = ""
        if hasattr(bible, "archived_arcs"):
            bible.archived_arcs = []
        repository.save_bible(bible)
    except Exception as e:
        logger.warning("Could not clear inverted macro summary in bible.yaml: %s", e)

    ChapterScanner.clear_sha256_cache()
    return report
