"""Tests for Markdown/HTML image preservation across translation pipeline, asset serving, and eBook engine."""

import io
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage
from starlette.testclient import TestClient

from nousetsu.agents.drafter import ContextAwareDrafterAgent
from nousetsu.agents.extractor import EntityExtractorAgent
from nousetsu.agents.polisher import PolishingAgent
from nousetsu.cli.web_server import create_app
from nousetsu.ebook.models import EbookExportOptions
from nousetsu.ebook.reader import EpubReader
from nousetsu.ebook.writer import compile_project_to_ebook, preview_project_ebook
from nousetsu.graph.workflow import NovelTranslationWorkflow
from nousetsu.models.bible import NovelBible
from nousetsu.models.state import TranslationState
from nousetsu.skills.registry import SkillRegistry
from nousetsu.storage.repository import NovelRepository
from nousetsu.utils.image_preservation import (
    ensure_images_preserved,
    extract_images,
    find_missing_or_altered_images,
    split_preserving_images,
    strip_image_tags,
)
from nousetsu.utils.language import detect_language, is_genuine_language_regression
from nousetsu.utils.translation_fallback import translate_via_google

# Valid 1x1 PNG bytes for asset/EPUB tests
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_extract_and_strip_markdown_and_html_images():
    text = (
        "# Chapter 1\n\n"
        "![Opening Scene](assets/ill_001.jpg)\n\n"
        "Prose paragraph one.\n\n"
        '<img src="assets/p02.png" alt="Battle" />\n\n'
        "![External](https://cdn.example.com/art.webp \"Cover\")\n"
    )
    refs = extract_images(text)
    assert [r.src for r in refs] == [
        "assets/ill_001.jpg",
        "assets/p02.png",
        "https://cdn.example.com/art.webp",
    ]
    assert refs[0].is_top is True
    assert refs[0].after_header is True
    assert refs[2].is_bottom is True

    stripped = strip_image_tags(text)
    assert "assets/ill_001.jpg" not in stripped
    assert "assets/p02.png" not in stripped
    assert "Prose paragraph one." in stripped


def test_ensure_images_preserved_retains_localized_alt_and_exact_src():
    source = "# 第1話\n\n![挿絵](assets/ill_01.jpg)\n\n剣が閃いた。"
    translated = "# Chapter 1\n\n![Illustration](assets/ill_01.jpg)\n\nThe blade flashed."
    result = ensure_images_preserved(source, translated)
    assert result == translated
    assert find_missing_or_altered_images(source, result) == []


def test_ensure_images_preserved_repairs_corrupted_asset_path():
    source = "# Chapter 1\n\n![Battle Scene](assets/ill_02.png)\n\nThey clashed."
    corrupted = "# บทที่ 1\n\n![ฉากการต่อสู้](สินทรัพย์/ill_02.png)\n\nทั้งสองเข้าปะทะกัน"
    repaired = ensure_images_preserved(source, corrupted)
    assert "![ฉากการต่อสู้](assets/ill_02.png)" in repaired
    assert "สินทรัพย์/ill_02.png" not in repaired
    assert find_missing_or_altered_images(source, repaired) == []


def test_ensure_images_preserved_restores_dropped_images_in_order():
    source = (
        "# Chapter 1: Dawn\n\n"
        "![Top Art](assets/top.jpg)\n\n"
        "Paragraph one.\n\n"
        "Paragraph two.\n\n"
        "![Middle Battle](assets/mid.jpg)\n\n"
        "Paragraph three.\n\n"
        "Paragraph four.\n\n"
        "![Ending Art](assets/end.jpg)"
    )
    dropped = (
        "# บทที่ 1: รุ่งอรุณ\n\n"
        "ย่อหน้าที่หนึ่ง\n\n"
        "ย่อหน้าที่สอง\n\n"
        "ย่อหน้าที่สาม\n\n"
        "ย่อหน้าที่สี่"
    )
    restored = ensure_images_preserved(source, dropped)
    assert "![Top Art](assets/top.jpg)" in restored
    assert "![Middle Battle](assets/mid.jpg)" in restored
    assert "![Ending Art](assets/end.jpg)" in restored

    # Verify structural order: Header -> Top Art -> Prose -> Middle Battle -> Prose -> Ending Art
    idx_header = restored.index("# บทที่ 1: รุ่งอรุณ")
    idx_top = restored.index("![Top Art](assets/top.jpg)")
    idx_p1 = restored.index("ย่อหน้าที่หนึ่ง")
    idx_mid = restored.index("![Middle Battle](assets/mid.jpg)")
    idx_p4 = restored.index("ย่อหน้าที่สี่")
    idx_end = restored.index("![Ending Art](assets/end.jpg)")
    assert idx_header < idx_top < idx_p1 < idx_mid < idx_p4 < idx_end


def test_ensure_images_preserved_handles_image_only_chapter():
    source = "![Color Insert 1](assets/color_01.jpg)\n\n![Color Insert 2](assets/color_02.jpg)"
    restored = ensure_images_preserved(source, "")
    assert restored == source


def test_split_preserving_images_and_google_fallback():
    source = "こんにちは。\n\n![挿絵](assets/scene_01.jpg)\n\nさようなら。"
    segments = split_preserving_images(source)
    assert any(is_img and seg == "![挿絵](assets/scene_01.jpg)" for is_img, seg in segments)

    fake_translator = MagicMock()
    fake_translator.translate.side_effect = lambda s: f"[TR:{s}]"
    with patch("deep_translator.GoogleTranslator", return_value=fake_translator):
        translated = translate_via_google(source, source_lang="Japanese", target_lang="English")

    assert "![挿絵](assets/scene_01.jpg)" in translated
    assert "[TR:こんにちは。]" in translated
    assert "[TR:さようなら。]" in translated
    # Ensure image tag was never passed to GoogleTranslator
    for call in fake_translator.translate.call_args_list:
        assert "assets/scene_01.jpg" not in call.args[0]


def test_detect_language_ignores_markdown_image_paths():
    # Short Thai text with several English-path Markdown images must still detect Thai (not English)
    thai_with_images = (
        "![Illustration](assets/chapter_01_illustration_frontispiece.jpg)\n\n"
        "![Illustration](assets/chapter_01_illustration_battle_scene.jpg)\n\n"
        "บทที่ 1 การเริ่มต้น"
    )
    assert detect_language(thai_with_images) == "Thai"
    assert is_genuine_language_regression(thai_with_images, "English", "Thai") is False

    # Pure image-only text returns default (None) rather than falsely claiming English
    only_images = "![Illustration](assets/ill_01.jpg)\n\n![Illustration](assets/ill_02.png)"
    assert detect_language(only_images) is None
    assert is_genuine_language_regression(only_images, "English", "Thai") is False


def test_image_preservation_skills_registered():
    registry = SkillRegistry.get_instance()
    drafter_skills = [s.name for s in registry.get_active_skills(agent="drafter", source_lang="Japanese")]
    critic_skills = [s.name for s in registry.get_active_skills(agent="critic", source_lang="Japanese")]
    polisher_skills = [s.name for s in registry.get_active_skills(agent="polisher", source_lang="Japanese")]
    assert "drafter_image_preservation" in drafter_skills
    assert "image_preservation_auditor" in critic_skills
    assert "polisher_image_preservation" in polisher_skills


def test_drafter_and_polisher_restore_dropped_images_with_mock_llm():
    bible = NovelBible(source_language="Japanese", target_language="English")
    source = "# Chapter 1\n\n![Illustration](assets/hero.jpg)\n\nHero drew his sword."

    # 1. Drafter drops image -> restored automatically
    drafter = ContextAwareDrafterAgent(model_name="mock-model")
    mock_drafter_llm = MagicMock()
    mock_drafter_llm.invoke.return_value = AIMessage(content="# Chapter 1\n\nThe hero drew his sword.")
    drafter.llm = mock_drafter_llm

    draft = drafter.draft(
        source_text=source,
        bible=bible,
        active_characters=[],
        active_glossary=[],
        rolling_summaries=[],
    )
    assert "![Illustration](assets/hero.jpg)" in draft

    # 2. Polisher drops image -> restored automatically
    polisher = PolishingAgent(model_name="mock-model")
    mock_polisher_llm = MagicMock()
    mock_polisher_llm.invoke.return_value = AIMessage(
        content="# Chapter 1\n\nWith a quiet hiss of steel, the hero drew his blade."
    )
    polisher.llm = mock_polisher_llm

    polished = polisher.polish(
        draft_text=draft,
        critique_notes="Elevate prose.",
        active_glossary=[],
        bible=bible,
        source_text=source,
    )
    assert "![Illustration](assets/hero.jpg)" in polished
    assert "With a quiet hiss of steel" in polished


def test_extractor_skips_image_only_chapter():
    extractor = EntityExtractorAgent(model_name="mock-model")
    mock_llm = MagicMock()
    extractor.llm = mock_llm
    bible = NovelBible(source_language="Japanese", target_language="English")

    chars, terms, active = extractor.extract(
        source_text="![Illustration](assets/frontispiece.jpg)",
        bible=bible,
    )
    assert chars == []
    assert terms == []
    assert active == []
    mock_llm.invoke.assert_not_called()


def test_workflow_end_to_end_preserves_images(tmp_path: Path):
    workflow = NovelTranslationWorkflow(
        model_name="mock-model",
        max_review_loops=1,
        traces_dir=tmp_path / "traces",
    )
    source = (
        "# Chapter 1: Arrival\n\n"
        "![Frontispiece](assets/ch01_art.jpg)\n\n"
        "The morning mist drifted over the stone courtyard.\n\n"
        "![Sword Clashing](https://example.com/images/clashing.png)\n\n"
        "Aria raised her blade."
    )
    state = TranslationState(
        chapter_id="ch_0001",
        chapter_num=1,
        source_file=str(tmp_path / "0001.txt"),
        output_file=str(tmp_path / "0001.md"),
        source_sha256="abc123",
        source_text=source,
        novel_bible=NovelBible(source_language="Japanese", target_language="English"),
    )
    result = workflow.run(state)
    final_text = result.polished_text or result.draft_text
    assert "assets/ch01_art.jpg" in final_text
    assert "https://example.com/images/clashing.png" in final_text
    assert find_missing_or_altered_images(source, final_text) == []


def test_epub_reader_extracts_svg_wrapped_illustrations():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>SVG Novel</dc:title></metadata>'
            '<manifest>'
            '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="img1" href="Images/p001.png" media-type="image/png"/>'
            '</manifest>'
            '<spine><itemref idref="ch1"/></spine>'
            "</package>",
        )
        zf.writestr(
            "OEBPS/ch1.xhtml",
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<body>"
            '<div><svg viewBox="0 0 100 100"><image width="100" height="100" xlink:href="Images/p001.png"/></svg></div>'
            "<p>Opening line of the light novel chapter.</p>"
            "</body></html>",
        )
        zf.writestr("OEBPS/Images/p001.png", _TINY_PNG)

    reader = EpubReader(buf.getvalue())
    meta = reader.read_metadata()
    assert len(meta.chapters) == 1
    assert "![illustration](assets/p001.png)" in meta.chapters[0].content_text
    assert len(meta.chapters[0].images) == 1
    assert meta.chapters[0].images[0]["name"] == "p001.png"


def test_web_asset_endpoint_resolves_multi_location_and_blocks_traversal(tmp_path: Path):
    repo = NovelRepository(tmp_path)
    cfg = repo.load_config()
    cfg.title = "Illustrated Novel"
    repo.save_config(cfg)

    # 1. Project root assets/
    (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets" / "root_art.png").write_bytes(_TINY_PNG)

    # 2. Volume-specific folder assets/ (CLI import style)
    (tmp_path / "Vol_01" / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Vol_01" / "assets" / "vol_art.png").write_bytes(_TINY_PNG)

    # 3. Default raw_chapters/assets/
    (tmp_path / "raw_chapters" / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "raw_chapters" / "assets" / "raw_art.png").write_bytes(_TINY_PNG)

    # 4. Sensitive non-image file outside assets/
    (tmp_path / ".env").write_text("SECRET=123", encoding="utf-8")

    app = create_app()
    client = TestClient(app)

    r1 = client.get("/api/project/assets/root_art.png", params={"project_path": str(tmp_path)})
    assert r1.status_code == 200
    assert r1.content == _TINY_PNG

    # Leading assets/ prefix should also resolve cleanly
    r1b = client.get("/api/project/assets/assets/root_art.png", params={"project_path": str(tmp_path)})
    assert r1b.status_code == 200

    # Volume folder lookup (including *_th output folder name mapping back to Vol_01/assets)
    r2 = client.get(
        "/api/project/assets/vol_art.png",
        params={"project_path": str(tmp_path), "folder": "Vol_01_th"},
    )
    assert r2.status_code == 200
    assert r2.content == _TINY_PNG

    # raw_chapters/assets fallback
    r3 = client.get("/api/project/assets/raw_art.png", params={"project_path": str(tmp_path)})
    assert r3.status_code == 200
    assert r3.content == _TINY_PNG

    # Non-image and traversal requests must be blocked
    r_env = client.get("/api/project/assets/.env", params={"project_path": str(tmp_path)})
    assert r_env.status_code == 404

    r_trav = client.get("/api/project/assets/..%2F.env", params={"project_path": str(tmp_path)})
    assert r_trav.status_code == 404


def test_ebook_preview_and_compile_embed_root_assets(tmp_path: Path):
    repo = NovelRepository(tmp_path)
    cfg = repo.load_config()
    cfg.title = "Illustrated Book"
    repo.save_config(cfg)

    (tmp_path / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets" / "cover.png").write_bytes(_TINY_PNG)
    (tmp_path / "assets" / "ch1_scene.png").write_bytes(_TINY_PNG)

    out_dir = tmp_path / "translated_chapters"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "0001_chapter.md").write_text(
        "# Chapter 1: First Light\n\n![Scene](assets/ch1_scene.png)\n\nDawn broke gently.",
        encoding="utf-8",
    )

    # Preview must find cover & embed data URI for chapter illustration
    preview = preview_project_ebook(
        repo,
        EbookExportOptions(format="epub", include_images=True, apply_thai_word_wrap=False),
        preview_chapter_index=1,
    )
    assert preview.has_cover is True
    assert preview.cover_base64 and preview.cover_base64.startswith("data:image/png;base64,")
    assert "data:image/png;base64," in preview.sample_chapter_html

    # Preview with include_images=False must omit images
    preview_no_img = preview_project_ebook(
        repo,
        EbookExportOptions(format="epub", include_images=False, apply_thai_word_wrap=False),
        preview_chapter_index=1,
    )
    assert preview_no_img.has_cover is False
    assert "<img" not in preview_no_img.sample_chapter_html

    # EPUB compilation must bundle images from project root assets/
    epub_bytes, _, _ = compile_project_to_ebook(
        repo,
        EbookExportOptions(format="epub", include_images=True, apply_thai_word_wrap=False),
    )
    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
        names = zf.namelist()
        assert "OEBPS/images/cover.png" in names
        assert "OEBPS/images/ch1_scene.png" in names

    # Printable HTML export must embed data URIs so standalone HTML shows images offline
    html_bytes, _, _ = compile_project_to_ebook(
        repo,
        EbookExportOptions(format="html_print", include_images=True, apply_thai_word_wrap=False),
    )
    html_str = html_bytes.decode("utf-8")
    assert "data:image/png;base64," in html_str
