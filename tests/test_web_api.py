"""Unit tests for FastAPI Web Dashboard endpoints and SSE event streaming."""
import json
import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from nousetsu.batch.scanner import ChapterScanner
from nousetsu.cli.web_server import create_app, event_bus, active_job
from nousetsu.storage.repository import NovelRepository


@pytest.fixture
def web_test_repo(tmp_path: Path) -> NovelRepository:
    """Creates an isolated mock novel project for API testing."""
    repo = NovelRepository(tmp_path)
    repo.initialize_project(
        title="Web Test Novel",
        source_lang="Japanese",
        target_lang="English",
        raw_dir="raw_chapters",
        output_dir="translated_chapters",
        model_name="mock-model",
        genre="general",
    )

    # Add dummy chapter 1
    raw_dir = tmp_path / "raw_chapters"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ch1 = raw_dir / "0001.txt"
    ch1.write_text("第1章 はじめに。\n彼女は微笑んだ。", encoding="utf-8")

    out_dir = tmp_path / "translated_chapters"
    out_dir.mkdir(parents=True, exist_ok=True)
    trans1 = out_dir / "0001.md"
    trans1.write_text("# Chapter 1: Prologue\n\nShe smiled gently.", encoding="utf-8")

    return repo


@pytest.fixture
def client(web_test_repo: NovelRepository) -> TestClient:
    app = create_app()
    return TestClient(app)


def test_active_project_and_sync_state(client: TestClient, web_test_repo: NovelRepository):
    # GET /api/active-project
    res = client.get("/api/active-project")
    assert res.status_code == 200
    data = res.json()
    assert "active_project" in data
    assert "projects" in data

    # GET /api/sync-state
    res_sync = client.get("/api/sync-state")
    assert res_sync.status_code == 200
    sync_data = res_sync.json()
    assert "active_project_path" in sync_data


def test_create_project_initializes_raw_chapters(client: TestClient):
    res = client.post(
        "/api/projects/create",
        json={
            "title": "Created From Web",
            "folder_name": "created-from-web-test",
            "source_language": "Japanese",
            "target_language": "English",
            "genre": "general",
            "model": "mock-model",
        },
    )

    assert res.status_code == 200
    project_path = Path(res.json()["active_project"]["path"])
    assert (project_path / ".novel" / "config.yaml").is_file()
    assert (project_path / "raw_chapters").is_dir()
    assert (project_path / "translated_chapters").is_dir()


def test_chapters_and_content_endpoints(client: TestClient, web_test_repo: NovelRepository):
    proj_param = str(web_test_repo.root_dir)

    # GET /api/chapters
    res = client.get(f"/api/chapters?project_path={proj_param}")
    assert res.status_code == 200
    chapters = res.json()
    assert len(chapters) == 1
    assert chapters[0]["chapter_num"] == 1
    assert chapters[0]["raw_exists"] is True
    assert chapters[0]["translated_exists"] is True

    # GET /api/chapters/1/content
    res_content = client.get(f"/api/chapters/1/content?project_path={proj_param}")
    assert res_content.status_code == 200
    content = res_content.json()
    assert content["chapter_num"] == 1
    assert "はじめに" in content["source_text"]
    assert "Chapter 1: Prologue" in content["translated_text"]


def test_volume_chapter_content_uses_target_language_output_path(client: TestClient, web_test_repo: NovelRepository):
    volume_dir = web_test_repo.root_dir / "Volume_09"
    volume_dir.mkdir()
    (volume_dir / "0009.txt").write_text("Volume chapter", encoding="utf-8")

    response = client.get(
        "/api/chapters/9/content",
        params={"project_path": str(web_test_repo.root_dir), "folder": "Volume_09"},
    )

    assert response.status_code == 200
    assert response.json()["output_file"] == str(web_test_repo.root_dir / "Volume_09_en" / "0009.md")


def test_bible_endpoints(client: TestClient, web_test_repo: NovelRepository):
    proj_param = str(web_test_repo.root_dir)

    # GET /api/bible
    res = client.get(f"/api/bible?project_path={proj_param}")
    assert res.status_code == 200
    bible = res.json()
    assert bible["title"] == "Web Test Novel"

    # PUT /api/bible
    bible["genre"] = "isekai"
    bible["characters"].append({
        "name": "Clara",
        "original_name": "クララ",
        "gender": "female",
        "role": "protagonist",
        "voice": "calm",
        "relationships": {},
    })
    res_put = client.put(f"/api/bible?project_path={proj_param}", json=bible)
    assert res_put.status_code == 200
    assert res_put.json()["success"] is True

    # Verify updated
    res_check = client.get(f"/api/bible?project_path={proj_param}")
    assert res_check.json()["genre"] == "isekai"
    assert len(res_check.json()["characters"]) == 1

    # GET /api/bible/raw
    res_raw = client.get(f"/api/bible/raw?project_path={proj_param}")
    assert res_raw.status_code == 200
    assert "Clara" in res_raw.json()["raw"]


def test_settings_endpoints(client: TestClient, web_test_repo: NovelRepository):
    proj_param = str(web_test_repo.root_dir)

    # 1. GET /api/settings
    res = client.get(f"/api/settings?project_path={proj_param}")
    assert res.status_code == 200
    data = res.json()
    assert "config" in data
    assert "env" in data
    assert "env_presets" in data
    assert "available_presets" in data
    assert "model_catalog" in data
    assert len(data["available_presets"]) >= 4
    assert data["title"] == "Web Test Novel"
    assert "effective_extractor_model" in data
    assert "effective_drafter_model" in data
    assert "effective_critic_model" in data
    assert "effective_polisher_model" in data
    assert "effective_chronicler_model" in data
    assert "effective_scraper_model" in data
    assert set(data["effective_generation_settings"]) == {
        "extractor", "drafter", "critic", "polisher", "chronicler", "scraper"
    }

    # 2. PUT /api/settings with top-level fields (including multi-agent routing)
    payload = {
        "title": "Renamed Test Novel",
        "genre": "isekai",
        "source_language": "Japanese",
        "target_language": "English",
        "project_id": "custom_test_project",
        "model_name": "test-gemini-pro",
        "fallback_model": "test-gemini-flash",
        "extractor_model": "test-extractor-model",
        "drafter_model": "test-drafter-model",
        "critic_model": "test-critic-model",
        "polisher_model": "test-polisher-model",
        "chronicler_model": "test-chronicler-model",
        "scraper_model": "openrouter:anthropic/claude-sonnet-4",
        "generation_settings": {
            "drafter": {
                "temperature": 0.55,
                "thinking_level": "high",
                "thinking_budget": 512,
                "use_interactions_api": False,
            },
            "scraper": {"temperature": 0.35},
        },
        "use_interactions_api": False,
        "auto_update_bible": False,
        "max_tpm": 40000,
        "max_rpm": 80,
        "cross_folder_summaries": True,
        "safety_recursive_subdivision": True,
        "safety_subdivision_min_lines": 12,
        "safety_subdivision_max_depth": 5,
        "enable_rag": True,
        "rag_top_k": 4,
        "rag_embedding_model": "test-embedding-model",
        "enable_rag_reranker": True,
        "rag_reranker_model": "test-reranker-model",
        "filter_scene_characters": True,
        "filter_extractor_entities": False,
        "enable_patch_polishing": True,
        "enable_post_polish_reconciliation": True,
        "max_review_loops": 4,
        "quality_threshold": 9.2,
        "chunk_threshold_lines": 100,
        "chunk_size_lines": 80,
        "chunk_overlap_lines": 5,
    }
    res_put = client.put(f"/api/settings?project_path={proj_param}", headers={"If-Match": client.get(f"/api/settings?project_path={proj_param}").headers["etag"]}, json=payload)
    assert res_put.status_code == 200
    assert res_put.json()["success"] is True

    # 3. Verify disk config.yaml is updated
    cfg_disk = web_test_repo.load_config()
    assert cfg_disk.title == "Renamed Test Novel"
    assert cfg_disk.genre == "isekai"
    assert cfg_disk.source_language == "Japanese"
    assert cfg_disk.target_language == "English"
    assert cfg_disk.project_id == "custom_test_project"
    assert cfg_disk.model_name == "test-gemini-pro"
    assert cfg_disk.fallback_model == "test-gemini-flash"
    assert cfg_disk.extractor_model == "test-extractor-model"
    assert cfg_disk.drafter_model == "test-drafter-model"
    assert cfg_disk.critic_model == "test-critic-model"
    assert cfg_disk.polisher_model == "test-polisher-model"
    assert cfg_disk.chronicler_model == "test-chronicler-model"
    assert cfg_disk.scraper_model == "openrouter:anthropic/claude-sonnet-4"
    assert cfg_disk.generation_settings["drafter"].temperature == 0.55
    assert cfg_disk.generation_settings["drafter"].use_interactions_api is False
    assert cfg_disk.generation_settings["scraper"].temperature == 0.35
    assert cfg_disk.use_interactions_api is False
    assert cfg_disk.auto_update_bible is False
    assert cfg_disk.max_tpm == 40000
    assert cfg_disk.max_rpm == 80
    assert cfg_disk.cross_folder_summaries is True
    assert cfg_disk.safety_recursive_subdivision is True
    assert cfg_disk.safety_subdivision_min_lines == 12
    assert cfg_disk.safety_subdivision_max_depth == 5
    assert cfg_disk.enable_rag is True
    assert cfg_disk.rag_top_k == 4
    assert cfg_disk.rag_embedding_model == "test-embedding-model"
    assert cfg_disk.enable_rag_reranker is True
    assert cfg_disk.rag_reranker_model == "test-reranker-model"
    assert cfg_disk.filter_scene_characters is True
    assert cfg_disk.filter_extractor_entities is False
    assert cfg_disk.enable_patch_polishing is True
    assert cfg_disk.enable_post_polish_reconciliation is True
    assert cfg_disk.max_review_loops == 4
    assert cfg_disk.quality_threshold == 9.2
    assert cfg_disk.chunk_threshold_lines == 100
    assert cfg_disk.target_chunk_lines == 80
    assert cfg_disk.chunk_overlap_lines == 5

    # 4. Verify bible.yaml is synced
    bible_disk = web_test_repo.load_bible()
    assert bible_disk.title == "Renamed Test Novel"
    assert bible_disk.genre == "isekai"
    assert bible_disk.source_language == "Japanese"
    assert bible_disk.target_language == "English"

    # 5. Verify subsequent GET /api/settings returns new values
    res_get2 = client.get(f"/api/settings?project_path={proj_param}")
    assert res_get2.status_code == 200
    data2 = res_get2.json()
    assert data2["title"] == "Renamed Test Novel"
    assert data2["genre"] == "isekai"
    assert data2["project_id"] == "custom_test_project"
    assert data2["use_interactions_api"] is False
    assert data2["auto_update_bible"] is False
    assert data2["max_tpm"] == 40000
    assert data2["max_rpm"] == 80
    assert data2["rag_top_k"] == 4
    assert data2["rag_embedding_model"] == "test-embedding-model"
    assert data2["model_name"] == "test-gemini-pro"
    assert data2["extractor_model"] == "test-extractor-model"
    assert data2["effective_extractor_model"] == "test-extractor-model"
    assert data2["effective_scraper_model"] == "openrouter:anthropic/claude-sonnet-4"
    assert data2["effective_generation_settings"]["drafter"]["temperature"] == 0.55
    assert data2["effective_generation_settings"]["drafter"]["thinking_budget"] == 512
    assert data2["max_review_loops"] == 4

    # 6. Verify clearing overrides back to .env defaults with empty strings
    clear_payload = {
        "extractor_model": "",
        "drafter_model": "",
        "critic_model": "",
        "polisher_model": "",
        "chronicler_model": "",
        "scraper_model": "",
        "generation_settings": {},
    }
    res_clear = client.put(f"/api/settings?project_path={proj_param}", headers={"If-Match": client.get(f"/api/settings?project_path={proj_param}").headers["etag"]}, json=clear_payload)
    assert res_clear.status_code == 200
    cfg_cleared = web_test_repo.load_config()
    assert cfg_cleared.extractor_model is None
    assert cfg_cleared.drafter_model is None
    assert cfg_cleared.critic_model is None
    assert cfg_cleared.polisher_model is None
    assert cfg_cleared.chronicler_model is None

    # 7. Verify payload with nested config (backward compatibility)
    res_put2 = client.put(f"/api/settings?project_path={proj_param}", headers={"If-Match": client.get(f"/api/settings?project_path={proj_param}").headers["etag"]}, json={"config": {"max_review_loops": 2}})
    assert res_put2.status_code == 200
    assert web_test_repo.load_config().max_review_loops == 2


def test_translation_controls(client: TestClient, web_test_repo: NovelRepository):
    proj_param = str(web_test_repo.root_dir)

    # Check status
    res_status = client.get("/api/translate/status")
    assert res_status.status_code == 200
    assert res_status.json()["is_running"] is False

    # Start translation with mock model
    res_start = client.post("/api/translate/start", json={
        "project_path": proj_param,
        "chapter": 1,
        "force": True,
        "model": "mock-model",
    })
    assert res_start.status_code == 200
    assert res_start.json()["success"] is True

    # Stop translation
    res_stop = client.post("/api/translate/stop")
    assert res_stop.status_code == 200


def test_folders_and_upload_endpoints(client: TestClient, web_test_repo: NovelRepository):
    proj_param = str(web_test_repo.root_dir)

    # 1. GET /api/folders
    res_folders = client.get(f"/api/folders?project_path={proj_param}")
    assert res_folders.status_code == 200
    folders_data = res_folders.json()
    assert folders_data["default_folder"] == "raw_chapters"
    assert "raw_chapters" in folders_data["folders"]

    # 2. POST /api/chapters/upload (JSON) to default raw_chapters
    res_up = client.post("/api/chapters/upload", json={
        "project_path": proj_param,
        "files": [
            {"name": "0002.txt", "content": "第2章 冒険の始まり。\n剣を抜いた。"},
            {"name": "0003.txt", "content": "第3章 静かな森。\n風が吹いた。"},
        ],
        "overwrite": False,
    })
    assert res_up.status_code == 200
    up_data = res_up.json()
    assert up_data["success"] is True
    assert up_data["total_uploaded"] == 2
    assert "0002.txt" in up_data["uploaded"]
    assert "0003.txt" in up_data["uploaded"]

    # Verify files exist on disk in raw_chapters
    raw_dir = web_test_repo.root_dir / "raw_chapters"
    assert (raw_dir / "0002.txt").exists()
    assert "冒険の始まり" in (raw_dir / "0002.txt").read_text(encoding="utf-8")
    assert not (web_test_repo.root_dir / "raw_chapters_en").exists()

    # Verify duplicate upload with overwrite=False skips existing files
    res_skip = client.post("/api/chapters/upload", json={
        "project_path": proj_param,
        "files": [
            {"name": "0002.txt", "content": "Changed content"},
            {"name": "0004.txt", "content": "第4章 新たな仲間。"},
        ],
        "overwrite": False,
    })
    assert res_skip.status_code == 200
    skip_data = res_skip.json()
    assert skip_data["total_uploaded"] == 1
    assert skip_data["total_skipped"] == 1
    assert "0002.txt" in skip_data["skipped"]
    assert "0004.txt" in skip_data["uploaded"]
    # Check 0002.txt wasn't overwritten
    assert "冒険の始まり" in (raw_dir / "0002.txt").read_text(encoding="utf-8")

    # Verify duplicate upload with overwrite=True updates files
    res_ov = client.post("/api/chapters/upload", json={
        "project_path": proj_param,
        "files": [
            {"name": "0002.txt", "content": "Updated content: 冒険第2章。"},
        ],
        "overwrite": True,
    })
    assert res_ov.status_code == 200
    ov_data = res_ov.json()
    assert ov_data["total_uploaded"] == 1
    assert "Updated content" in (raw_dir / "0002.txt").read_text(encoding="utf-8")

    # 3. POST /api/chapters/upload (JSON) to subfolder (e.g. Villainess_05)
    res_vol = client.post("/api/chapters/upload", json={
        "project_path": proj_param,
        "folder": "Villainess_05",
        "files": [
            {"name": "0121.txt", "content": "第121章 舞踏会の夜。\n悪役令嬢は微笑んだ。"},
        ],
        "overwrite": False,
    })
    assert res_vol.status_code == 200
    vol_data = res_vol.json()
    assert vol_data["folder"] == "Villainess_05"
    assert vol_data["total_uploaded"] == 1
    vol_file = web_test_repo.root_dir / "Villainess_05" / "0121.txt"
    assert vol_file.exists()
    assert "悪役令嬢" in vol_file.read_text(encoding="utf-8")
    assert (web_test_repo.root_dir / "Villainess_05_en").is_dir()
    volume_tasks = ChapterScanner(web_test_repo).scan_project(folder="Villainess_05", parallel=False)
    assert volume_tasks[0].output_file.parent == web_test_repo.root_dir / "Villainess_05_en"

    # Verify GET /api/folders now includes Villainess_05
    res_folders_after = client.get(f"/api/folders?project_path={proj_param}")
    folders_after = res_folders_after.json()
    assert "Villainess_05" in folders_after["folders"]
    assert "Villainess_05_en" in {folder["folder"] for folder in folders_after["translated_folders"]}

    # Existing _trans output folders are reused instead of creating a second pair.
    (web_test_repo.root_dir / "Villainess_06_trans").mkdir()
    res_existing_pair = client.post("/api/chapters/upload", json={
        "project_path": proj_param,
        "folder": "Villainess_06",
        "files": [{"name": "0122.txt", "content": "第122章。"}],
    })
    assert res_existing_pair.status_code == 200
    assert not (web_test_repo.root_dir / "Villainess_06_th").exists()

    # 4. POST /api/chapters/upload-form (multipart)
    res_form = client.post(
        "/api/chapters/upload-form",
        data={"project_path": proj_param, "folder": "raw_chapters", "overwrite": "true"},
        files={"files": ("0005.txt", b"Chapter 5 via multipart form", "text/plain")},
    )
    assert res_form.status_code == 200
    form_data = res_form.json()
    assert form_data["total_uploaded"] == 1
    assert (raw_dir / "0005.txt").exists()

    # 5. Security test: Directory traversal attempt rejected
    res_bad = client.post("/api/chapters/upload", json={
        "project_path": proj_param,
        "folder": "../../secret_dir",
        "files": [{"name": "evil.txt", "content": "hack"}],
    })
    assert res_bad.status_code == 400


def test_project_library_shelf_metadata_and_status(client: TestClient, web_test_repo: NovelRepository):
    """Verify /api/projects and /api/active-project expose shelf chapter counts, cover image, and active_project_path."""
    from nousetsu.cli.web_server import _invalidate_chapter_caches
    from nousetsu.storage.repository import ProjectRegistry

    # Register repo and add a cover asset plus a second volume chapter
    registry = ProjectRegistry()
    registry.register_project(web_test_repo.root_dir)
    registry.set_last_active_project(web_test_repo.root_dir)

    assets_dir = web_test_repo.root_dir / "assets"
    assets_dir.mkdir(exist_ok=True)
    (assets_dir / "cover.webp").write_bytes(b"RIFF....WEBP")

    vol_raw = web_test_repo.root_dir / "Volume_02"
    vol_raw.mkdir(exist_ok=True)
    (vol_raw / "0002.txt").write_text("Chapter 2 raw", encoding="utf-8")
    vol_out = web_test_repo.root_dir / "Volume_02_en"
    vol_out.mkdir(exist_ok=True)
    (vol_out / "0002.md").write_text("# Chapter 2", encoding="utf-8")

    _invalidate_chapter_caches()

    res = client.get("/api/projects")
    assert res.status_code == 200
    data = res.json()
    active_meta = data["active_project"]
    assert active_meta is not None
    assert active_meta["raw_chapters_count"] == 2
    assert active_meta["translated_chapters_count"] == 2
    assert active_meta["cover_image"] == "cover.webp"
    assert active_meta["last_updated_mtime"] > 0

    # Verify /api/translate/status includes active_project_path
    res_status = client.get("/api/translate/status")
    assert res_status.status_code == 200
    status_data = res_status.json()
    assert "active_project_path" in status_data
    assert status_data["active_project_path"] is None


def test_project_cover_discovery_variants_and_asset_serving(client: TestClient, tmp_path: Path):
    """Verify _find_project_cover finds *cover*.*, assets/covers/*, and project-root cover.* and serves HTTP 200."""
    from nousetsu.cli.web_server import _get_project_meta, _invalidate_chapter_caches

    # 1. Filename containing 'cover' inside assets/
    proj_contains = tmp_path / "proj_contains"
    NovelRepository(proj_contains).initialize_project(title="Contains Cover")
    (proj_contains / "assets").mkdir()
    (proj_contains / "assets" / "vol1_cover.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    _invalidate_chapter_caches()
    meta1 = _get_project_meta(proj_contains)
    assert meta1["cover_image"] == "vol1_cover.png"
    res1 = client.get(f"/api/project/assets/{meta1['cover_image']}", params={"project_path": str(proj_contains)})
    assert res1.status_code == 200

    # 2. Nested assets/covers/ subfolder
    proj_nested = tmp_path / "proj_nested"
    NovelRepository(proj_nested).initialize_project(title="Nested Cover")
    (proj_nested / "assets" / "covers").mkdir(parents=True)
    (proj_nested / "assets" / "covers" / "front.jpg").write_bytes(b"\xff\xd8\xff\xe0")
    _invalidate_chapter_caches()
    meta2 = _get_project_meta(proj_nested)
    assert meta2["cover_image"] == "covers/front.jpg"
    res2 = client.get(f"/api/project/assets/{meta2['cover_image']}", params={"project_path": str(proj_nested)})
    assert res2.status_code == 200

    # 3. Project root cover.jpg fallback
    proj_root = tmp_path / "proj_root"
    NovelRepository(proj_root).initialize_project(title="Root Cover")
    (proj_root / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0")
    _invalidate_chapter_caches()
    meta3 = _get_project_meta(proj_root)
    assert meta3["cover_image"] == "cover.jpg"
    res3 = client.get(f"/api/project/assets/{meta3['cover_image']}", params={"project_path": str(proj_root)})
    assert res3.status_code == 200
