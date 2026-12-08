"""Tests for chapter-order anomaly detection, BatchRunner pre-flight guard, and reverse_project_folder."""
import json
from pathlib import Path
import pytest

from nousetsu.batch.runner import BatchRunner
from nousetsu.batch.scanner import ChapterScanner
from nousetsu.models.config import ProjectConfig
from nousetsu.models.exceptions import ChapterOrderAnomalyError
from nousetsu.models.metadata import ChapterMetadata, CheckpointData, PipelineStage, StageStatus
from nousetsu.storage.repair import reverse_project_folder
from nousetsu.storage.repository import NovelRepository
from nousetsu.utils.chapter_order import audit_chapter_order


FORWARD_KAKUYOMU_SAMPLE = [
    "0001 - プロローグ",
    "0002 - 無表情メイド",
    "0003 - 無表情メイドの愛が重い",
    "0004 - 無表情メイドの愛が重い2",
    "0005 - 溌剌剣士の愛が重い",
    "0006 - 溌剌剣士の愛が重い2",
    "0007 - 溌剌剣士の愛が重い3",
    "0008 - 大男の忠誠心が厚すぎる",
    "0009 - 大男の忠誠心が厚すぎる2",
    "0010 - 依頼を受けたくなさすぎる",
    "0011 - 依頼を受けたくなさすぎる2",
    "0012 - エピローグ",
    "0013 - 年内のやり残し",
    "0014 - 年内のやり残し その2",
    "0015 - 年内のやり残し その3",
]


def _reversed_with_fresh_prefixes(stems: list[str]) -> list[str]:
    rev = list(reversed(stems))
    return [f"{idx:04d} - {s.split(' - ', 1)[1]}" for idx, s in enumerate(rev, start=1)]


def test_audit_chapter_order_detects_reversed_kakuyomu_titles():
    reversed_titles = _reversed_with_fresh_prefixes(FORWARD_KAKUYOMU_SAMPLE)
    audit = audit_chapter_order(reversed_titles)
    assert audit.is_suspected_reversed is True
    assert audit.confidence >= 0.85
    assert audit.metrics["multipart_descending"] >= 5
    assert audit.metrics["multipart_ascending"] == 0
    assert audit.metrics["prologue_at_end"] is True


def test_audit_chapter_order_accepts_forward_kakuyomu_titles():
    audit = audit_chapter_order(FORWARD_KAKUYOMU_SAMPLE)
    assert audit.is_suspected_reversed is False
    assert audit.metrics["multipart_ascending"] >= 5
    assert audit.metrics["multipart_descending"] == 0
    assert audit.metrics["prologue_at_start"] is True


def test_audit_chapter_order_detects_explicit_descending_numbers():
    titles = [f"{i:04d} - Chapter {11 - i}" for i in range(1, 11)]
    audit = audit_chapter_order(titles)
    assert audit.is_suspected_reversed is True
    assert any("Explicit chapter numbers decrease" in r for r in audit.reasons)


def test_audit_chapter_order_no_false_positive_on_multi_volume_resets():
    titles = (
        [f"{i:04d} - Chapter {i}" for i in range(1, 11)]
        + [f"{10 + i:04d} - Chapter {i}" for i in range(1, 11)]
        + [f"{20 + i:04d} - Chapter {i}" for i in range(1, 8)]
    )
    audit = audit_chapter_order(titles)
    assert audit.is_suspected_reversed is False


def test_batch_runner_blocks_reversed_chapters_unless_overridden(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NOVEL_REGISTRY_DIR", str(tmp_path / "registry"))
    repo = NovelRepository(tmp_path / "novel_proj")
    repo.save_settings(ProjectConfig(title="Reversed Test", source_language="Japanese", target_language="English"))

    raw_dir = repo.root_dir / "raw_chapters"
    out_dir = repo.root_dir / "translated_chapters"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for stem in _reversed_with_fresh_prefixes(FORWARD_KAKUYOMU_SAMPLE):
        (raw_dir / f"{stem}.md").write_text(f"# {stem}\n\nこれはテスト本文です。\n", encoding="utf-8")

    runner = BatchRunner(repo, model_name="mock-model", enable_rag=False)

    with pytest.raises(ChapterOrderAnomalyError):
        runner.run_batch(raw_dir, out_dir, limit=1)

    # Explicit override proceeds cleanly
    results = runner.run_batch(raw_dir, out_dir, limit=1, ignore_order_warning=True)
    assert len(results) == 1
    assert results[0].checkpoint.status == StageStatus.COMPLETED


def _setup_reversed_project(tmp_path: Path, monkeypatch) -> NovelRepository:
    monkeypatch.setenv("NOVEL_REGISTRY_DIR", str(tmp_path / "registry"))
    repo = NovelRepository(tmp_path / "proj")
    repo.save_settings(ProjectConfig(title="Repair Order Test", source_language="Japanese", target_language="Thai"))

    raw_dir = repo.root_dir / "raw_chapters"
    out_dir = repo.root_dir / "translated_chapters"
    raw_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    reversed_stems = _reversed_with_fresh_prefixes(FORWARD_KAKUYOMU_SAMPLE[:6])
    raw_meta_chapters = []
    all_meta = {}
    receipts_dir = repo.novel_dir / "scraper" / "sources-abc123" / "receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    summaries_dir = repo.summaries_dir / "raw_chapters"
    summaries_dir.mkdir(parents=True, exist_ok=True)
    traces_dir = repo.traces_dir / "raw_chapters"
    traces_dir.mkdir(parents=True, exist_ok=True)
    arcs_dir = repo.summaries_dir / "arcs"
    arcs_dir.mkdir(parents=True, exist_ok=True)
    (arcs_dir / "arc_0001.json").write_text(json.dumps({"arc_id": 1, "title": "Backwards Arc"}), encoding="utf-8")

    for idx, stem in enumerate(reversed_stems, start=1):
        raw_file = raw_dir / f"{stem}.md"
        out_file = out_dir / f"{stem}.md"
        raw_file.write_text(f"# {stem}\n\nRAW CONTENT {idx}\n", encoding="utf-8")
        out_file.write_text(f"# {stem}\n\nTRANSLATED CONTENT {idx}\n", encoding="utf-8")

        url = f"https://kakuyomu.jp/works/999/episodes/{1000 - idx}"
        raw_meta_chapters.append({"index": idx, "title": stem.split(" - ", 1)[1], "url": url, "file": raw_file.name})
        (receipts_dir / f"r{idx}.json").write_text(
            json.dumps({"source_url": url, "file": raw_file.name, "sha256": f"h{idx}"}),
            encoding="utf-8",
        )
        (summaries_dir / f"chapter_{idx:04d}.json").write_text(
            json.dumps({"chapter_num": idx, "title": stem, "synopsis": f"Summary {idx}", "folder": "raw_chapters"}),
            encoding="utf-8",
        )
        (traces_dir / f"chapter_{idx:04d}.json").write_text(
            json.dumps({"chapter_id": f"chapter_{idx:04d}", "chapter_num": idx}),
            encoding="utf-8",
        )
        meta = ChapterMetadata(
            chapter_id=f"chapter_{idx:04d}",
            chapter_num=idx,
            source_file=str(raw_file),
            source_sha256="abc",
            output_file=str(out_file),
            model="mock-model",
            checkpoint=CheckpointData(status=StageStatus.COMPLETED, last_completed_stage=PipelineStage.CHRONICLING),
        )
        all_meta[f"translated_chapters/{stem}"] = meta
        all_meta[stem] = meta

    (raw_dir / "metadata.json").write_text(
        json.dumps({"novel_title": "Test", "chapters": raw_meta_chapters}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    repo.save_all_metadata(all_meta)
    return repo


def test_reverse_project_folder_reindex_and_dry_run(tmp_path: Path, monkeypatch):
    repo = _setup_reversed_project(tmp_path, monkeypatch)

    dry = reverse_project_folder(repo, "raw_chapters", mode="reindex", dry_run=True)
    assert dry.dry_run is True
    assert len(dry.raw_renamed) == 6
    assert (repo.root_dir / "raw_chapters" / "0006 - プロローグ.md").exists()

    report = reverse_project_folder(repo, "raw_chapters", mode="reindex", dry_run=False)
    assert report.total_chapters == 6
    assert len(report.raw_renamed) == 6
    assert len(report.translated_renamed) == 6
    assert report.scraper_receipts_updated == 6
    assert report.metadata_entries_updated == 12
    assert report.summaries_relocated == 6
    assert report.traces_relocated == 6
    assert report.arcs_archived == 1
    assert report.backup_path and Path(report.backup_path).is_dir()

    # Chapter 1 is now プロローグ, containing original raw/translated content 6
    ch1_raw = repo.root_dir / "raw_chapters" / "0001 - プロローグ.md"
    ch1_out = repo.root_dir / "translated_chapters" / "0001 - プロローグ.md"
    assert ch1_raw.exists() and "RAW CONTENT 6" in ch1_raw.read_text(encoding="utf-8")
    assert ch1_out.exists() and "TRANSLATED CONTENT 6" in ch1_out.read_text(encoding="utf-8")

    # Verify raw metadata.json was reversed & filenames updated
    raw_meta = json.loads((repo.root_dir / "raw_chapters" / "metadata.json").read_text(encoding="utf-8"))
    assert raw_meta["chapters"][0]["index"] == 1
    assert raw_meta["chapters"][0]["title"] == "プロローグ"
    assert raw_meta["chapters"][0]["file"] == "0001 - プロローグ.md"

    # Verify .novel/metadata.json remapped cleanly and ChapterScanner sees 6 completed chapters
    tasks = ChapterScanner(repo).scan_project(folder="raw_chapters")
    assert len(tasks) == 6
    assert tasks[0].source_file.name == "0001 - プロローグ.md"
    assert all(t.is_completed for t in tasks)

    # Verify summary 1 now belongs to original chapter 6 (プロローグ)
    s1 = json.loads((repo.summaries_dir / "raw_chapters" / "chapter_0001.json").read_text(encoding="utf-8"))
    assert s1["chapter_num"] == 1
    assert s1["synopsis"] == "Summary 6"


def test_reverse_project_folder_reset_translation_mode(tmp_path: Path, monkeypatch):
    repo = _setup_reversed_project(tmp_path, monkeypatch)
    report = reverse_project_folder(repo, "raw_chapters", mode="reset-translation", dry_run=False)
    assert report.total_chapters == 6
    assert (repo.root_dir / "raw_chapters" / "0001 - プロローグ.md").exists()
    assert list((repo.root_dir / "translated_chapters").glob("*.md")) == []
    assert repo.load_all_metadata() == {}
    assert report.backup_path and (Path(report.backup_path) / "translated_chapters").is_dir()
