"""FastAPI HTTP Server and REST + SSE API for the Nousetsu Web Dashboard and Tauri Desktop App."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.server
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import uvicorn
import yaml
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from nousetsu.ebook import (
    EbookReader,
    EbookExportOptions,
    EbookImportParams,
    EbookPreviewResult,
    compile_project_to_ebook,
    preview_project_ebook,
)
from nousetsu.scraper import (
    NovelScraperBridge,
    ScraperExtractRequest,
    ScraperInspectRequest,
    ScraperInspectResponse,
    ScraperStatusResponse,
    get_scraper_info,
    resolve_scraper_llm_settings,
    scraper_subprocess_environment,
)
from nousetsu.scraper.jobs import write_json as write_scraper_json, read_job as read_scraper_job, job_path as scraper_job_path

from nousetsu import __version__
from nousetsu.analysis.project_token_analytics import compute_project_token_analytics
from nousetsu.batch.runner import BatchRunner
from nousetsu.batch.scanner import ChapterScanner, ChapterTask, extract_chapter_num, LEADING_SEQ_PATTERN
from nousetsu.models.bible import CharacterProfile, GlossaryItem, NovelBible
from nousetsu.models.config import ProjectConfig
from nousetsu.setup import SetupCandidate, SetupCheck
import nousetsu.setup as setup_service
from nousetsu.models.exceptions import BatchStoppedException
from nousetsu.models.metadata import StageStatus
from nousetsu.storage.repository import (
    NovelRepository,
    ProjectRegistry,
    get_projects_root_dir,
    resolve_project_dir,
    get_new_project_dir,
)
from nousetsu.utils.env import (resolve_env, resolve_env_with_sources, get_env_snapshot, get_env_settings, save_env_settings, settings_revision, EnvironmentValidationError, SettingsRevisionConflict, redact_settings, credential_values, resolve_env_file)
from nousetsu.utils.language import detect_language
from nousetsu.utils.logging import (
    setup_backend_file_logging,
    append_frontend_log,
    get_logs_info,
    open_logs_folder,
)
from nousetsu.utils.model_catalog import fetch_model_catalog


logger = logging.getLogger(__name__)

GITHUB_RELEASES_LATEST_URL = "https://api.github.com/repos/Checkmartyr/NouSetsu/releases/latest"


def _fetch_latest_github_release() -> Dict[str, Any]:
    request = urllib.request.Request(
        GITHUB_RELEASES_LATEST_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "NouSetsu-Desktop-Updater",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict) or not payload.get("tag_name"):
        raise ValueError("GitHub returned an invalid release response.")
    return payload


def _release_version_parts(version: str) -> Optional[Tuple[int, int, int, bool]]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", version.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), bool(match.group(4))


def _is_newer_release(latest: str, current: str) -> bool:
    latest_parts = _release_version_parts(latest)
    current_parts = _release_version_parts(current)
    if latest_parts is None or current_parts is None:
        return False
    if latest_parts[:3] != current_parts[:3]:
        return latest_parts[:3] > current_parts[:3]
    return current_parts[3] and not latest_parts[3]


def _project_setting_sources(cfg, env, origins):
    names = {"model_name": "NOVEL_MODEL", "enable_post_polish_reconciliation": "NOVEL_POST_POLISH_RECONCILIATION", "enable_procedural_graph_learning": "NOVEL_ENABLE_PROCEDURAL_GRAPH_LEARNING"}
    result = {}
    for name, value in cfg.model_dump().items():
        if value is not None:
            result[name] = "project"
        else:
            key = names.get(name, "NOVEL_" + name.upper())
            result[name] = origins.get(key, "builtin") if env.get(key) else "builtin"
    if cfg.model_name is None and not env.get("NOVEL_MODEL") and env.get("DEFAULT_MODEL"):
        result["model_name"] = origins.get("DEFAULT_MODEL", "builtin")
    for role in ("extractor", "drafter", "critic", "polisher", "chronicler", "scraper"):
        name = role + "_model"
        key = "NOVEL_" + role.upper() + "_MODEL"
        if getattr(cfg, name):
            result[name] = "project"
        elif role == "scraper" and env.get(key):
            result[name] = origins.get(key, "builtin")
        elif cfg.model_name:
            result[name] = "project_shared"
        elif env.get(key):
            result[name] = origins.get(key, "builtin")
        else:
            result[name] = result["model_name"]
    return result


def _required_revision(request: Request) -> str:
    supplied = request.headers.get("if-match")
    if not supplied:
        raise HTTPException(status_code=428, detail="A settings revision is required; reload before saving.")
    if not re.fullmatch(r'"[0-9a-f]{64}"', supplied):
        raise HTTPException(status_code=412, detail="Invalid settings revision; reload before saving.")
    return supplied[1:-1]


def _require_local_settings_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    if origin == "tauri://localhost":
        return
    parsed_origin = urllib.parse.urlsplit(origin)
    if parsed_origin.scheme in {"http", "https"} and parsed_origin.hostname in {
        "localhost", "127.0.0.1", "::1", "tauri.localhost"
    }:
        return
    raise HTTPException(status_code=403, detail="Environment settings are only available to the local app.")


# ============================================================================
# SSE Event Bus & Active Job Manager
# ============================================================================


class SSEEventBus:
    """Thread-safe Server-Sent Events bus for publishing agent events to web clients."""

    def __init__(self) -> None:
        self.subscribers: List[asyncio.Queue] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        with self._lock:
            q: asyncio.Queue = asyncio.Queue(maxsize=100)
            self.subscribers.append(q)
            return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def publish_sync(self, event_type: str, data: Any) -> None:
        """Called from worker threads to safely broadcast to async SSE queues."""
        with self._lock:
            if not self.subscribers or not self._loop:
                return
            msg = {"event": event_type, "data": data}
            for q in list(self.subscribers):
                try:
                    self._loop.call_soon_threadsafe(
                        lambda queue=q, m=msg: queue.put_nowait(m) if not queue.full() else None
                    )
                except Exception:
                    pass

    publish = publish_sync


class ActiveTranslationJob:
    """Singleton tracking running batch translation background thread and cancellation."""

    def __init__(self) -> None:
        self.is_running: bool = False
        self.active_project_path: Optional[str] = None
        self.active_chapter: Optional[int] = None
        self.active_folder: Optional[str] = None
        self.active_stage: Optional[str] = None
        self.stop_event: Optional[threading.Event] = None
        self.thread: Optional[threading.Thread] = None
        self.lock = threading.Lock()

    def start(self, target_fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        with self.lock:
            if self.is_running:
                raise RuntimeError("A translation task is already in progress.")
            self.is_running = True
            repo_arg = kwargs.get("repo")
            if repo_arg is not None and hasattr(repo_arg, "root_dir"):
                self.active_project_path = str(Path(repo_arg.root_dir).resolve())
            else:
                self.active_project_path = None
            self.stop_event = threading.Event()
            self.thread = threading.Thread(
                target=target_fn,
                args=args,
                kwargs={"stop_event": self.stop_event, **kwargs},
                daemon=True
            )
            self.thread.start()

    def stop(self) -> bool:
        with self.lock:
            if not self.is_running or not self.stop_event:
                return False
            self.stop_event.set()
            return True

    def finish(self) -> None:
        with self.lock:
            self.is_running = False
            self.active_project_path = None
            self.active_chapter = None
            self.active_folder = None
            self.active_stage = None
            self.stop_event = None
            self.thread = None


# Singletons
event_bus = SSEEventBus()
active_job = ActiveTranslationJob()


# ============================================================================
# Pydantic Request & Response Schemas
# ============================================================================

class SwitchProjectRequest(BaseModel):
    project_path: str


class CreateProjectRequest(BaseModel):
    title: str = Field(..., description="Novel title")
    folder_name: Optional[str] = Field(None, description="Optional folder name inside NOVEL_PROJECTS_DIR")
    source_language: Optional[str] = Field(None, description="Source language")
    target_language: Optional[str] = Field(None, description="Target language")
    genre: Optional[str] = Field("general", description="Novel genre")
    model: Optional[str] = Field(None, description="Primary model override")


class TranslateStartRequest(BaseModel):
    project_path: Optional[str] = None
    folder: Optional[str] = None
    chapter: Optional[Union[int, str]] = None
    chapter_num: Optional[Union[int, str]] = None
    chapter_filter: Optional[Union[int, str]] = None
    limit: Optional[int] = None
    force: bool = False
    force_retranslate: bool = False
    model: Optional[str] = None
    fallback_model: Optional[str] = None
    max_loops: Optional[int] = None
    quality_threshold: Optional[float] = None

    def get_chapter_filter(self) -> Optional[Union[int, str]]:
        if self.chapter_filter is not None:
            return self.chapter_filter
        if self.chapter is not None:
            return self.chapter
        return self.chapter_num

    def get_chapter(self) -> Optional[Union[int, str]]:
        return self.get_chapter_filter()

    def get_force(self) -> bool:
        return self.force or self.force_retranslate


class RawYamlRequest(BaseModel):
    raw: Optional[str] = None
    raw_yaml: Optional[str] = None

    def get_content(self) -> str:
        return self.raw if self.raw is not None else (self.raw_yaml or "")


class UploadFileItem(BaseModel):
    name: str = Field(..., description="File name (e.g. 0001.txt or ch01.md)")
    content: str = Field(..., description="Text content of the file")


class UploadChaptersRequest(BaseModel):
    project_path: Optional[str] = None
    folder: Optional[str] = Field(None, description="Target volume or subfolder name (default: raw_chapters)")
    files: List[UploadFileItem] = Field(..., description="Files to upload")
    overwrite: bool = Field(False, description="Whether to overwrite existing files")


class EbookExportRequest(EbookExportOptions):
    project_path: Optional[str] = None
    preview_chapter_index: Optional[int] = Field(1, description="1-based chapter index for live preview prose")


class FrontendLogItem(BaseModel):
    timestamp: Optional[str] = None
    level: str = "INFO"
    source: Optional[str] = "ui"
    message: str
    stack: Optional[str] = None


class FrontendLogBatch(BaseModel):
    logs: List[FrontendLogItem]




# ============================================================================
# Metadata & Trace Extraction Helpers (Legacy & New)
# ============================================================================
# Metadata & Trace Extraction Helpers (Optimized with In-Memory Caches)
# ============================================================================

# In-memory caches for web server endpoints
_CHAPTERS_CACHE: Dict[Tuple[str, Optional[str]], Tuple[float, List[Dict[str, Any]]]] = {}
_PROJECT_META_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_TRACES_CACHE: Dict[Tuple[str, Optional[int], Optional[str], bool], Tuple[float, List[Dict[str, Any]]]] = {}


def _invalidate_chapter_caches(project_path: Optional[str] = None) -> None:
    """Clear chapter, metadata, and trace caches when mutations occur."""
    if project_path:
        p_str = str(project_path)
        keys_to_del = [k for k in _CHAPTERS_CACHE if k[0] == p_str]
        for k in keys_to_del:
            _CHAPTERS_CACHE.pop(k, None)
        _PROJECT_META_CACHE.pop(p_str, None)
        trace_keys = [k for k in _TRACES_CACHE if k[0] == p_str]
        for k in trace_keys:
            _TRACES_CACHE.pop(k, None)
    else:
        _CHAPTERS_CACHE.clear()
        _PROJECT_META_CACHE.clear()
        _TRACES_CACHE.clear()


_COVER_PRIORITY = ("cover.webp", "cover.jpg", "cover.jpeg", "cover.png", "cover.avif", "cover.gif")
_COVER_IMAGE_EXTS = {".webp", ".jpg", ".jpeg", ".png", ".avif", ".gif"}


def _find_project_cover(project_path: Path, raw_dir_name: str = "raw_chapters") -> Optional[str]:
    """Return preferred cover image asset path if present in project or volume assets folders.

    Discovery priority:
    1. Exact ``cover.<ext>`` in ``assets/``
    2. Any image whose filename contains ``cover`` in ``assets/``
    3. Any image inside ``assets/cover/`` or ``assets/covers/``
    4. Exact ``cover.<ext>`` or ``*cover*.*`` in ``<raw_dir>/assets/`` and volume ``*/assets/``
    5. Exact ``cover.<ext>`` at the project root
    """

    def _scan_dir(
        directory: Path,
        *,
        allow_contains: bool = True,
        allow_any_image: bool = False,
        rel_prefix: str = "",
    ) -> Optional[str]:
        if not directory.is_dir():
            return None
        try:
            exact: Dict[str, str] = {}
            contains: List[str] = []
            any_imgs: List[str] = []
            with os.scandir(directory) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    low = entry.name.lower()
                    ext = Path(low).suffix
                    if ext not in _COVER_IMAGE_EXTS:
                        continue
                    if low in _COVER_PRIORITY:
                        exact[low] = entry.name
                    elif allow_contains and "cover" in low:
                        contains.append(entry.name)
                    elif allow_any_image:
                        any_imgs.append(entry.name)
            for pref in _COVER_PRIORITY:
                if pref in exact:
                    return f"{rel_prefix}{exact[pref]}"
            if contains:
                contains.sort(key=lambda n: n.lower())
                return f"{rel_prefix}{contains[0]}"
            if any_imgs:
                any_imgs.sort(key=lambda n: n.lower())
                return f"{rel_prefix}{any_imgs[0]}"
        except OSError:
            pass
        return None

    assets_dir = project_path / "assets"
    hit = _scan_dir(assets_dir, allow_contains=True)
    if hit:
        return hit

    for sub in ("cover", "covers"):
        hit = _scan_dir(assets_dir / sub, allow_contains=True, allow_any_image=True, rel_prefix=f"{sub}/")
        if hit:
            return hit

    if raw_dir_name:
        hit = _scan_dir(project_path / raw_dir_name / "assets", allow_contains=True)
        if hit:
            return hit

    try:
        children = sorted(
            (e for e in os.scandir(project_path) if e.is_dir() and not e.name.startswith(".") and e.name not in ("assets", raw_dir_name)),
            key=lambda e: e.name.lower(),
        )
        for entry in children:
            hit = _scan_dir(Path(entry.path) / "assets", allow_contains=True)
            if hit:
                return hit
    except OSError:
        pass

    return _scan_dir(project_path, allow_contains=False)


def _count_project_chapters(repo: NovelRepository, cfg: Optional[ProjectConfig]) -> Tuple[int, int, float]:
    """Fast scandir count of (raw_chapters, translated_chapters, latest_output_mtime) across root and volume folders."""
    raw_count = 0
    translated_count = 0
    latest_mtime = 0.0

    try:
        effective_cfg = cfg or ProjectConfig()
        root_dir = repo.root_dir
        raw_path = effective_cfg.get_raw_path(root_dir)
        output_path = effective_cfg.get_output_path(root_dir)

        pairs: List[Tuple[Path, Path]] = []
        seen_raw: set[str] = set()

        def _add_pair(r_dir: Path, o_dir: Path) -> None:
            try:
                key = str(r_dir.resolve())
            except OSError:
                key = str(r_dir)
            if key not in seen_raw:
                seen_raw.add(key)
                pairs.append((r_dir, o_dir))

        if raw_path.is_dir():
            _add_pair(raw_path, output_path)

        try:
            for raw_folder, out_folder, _ in repo.discover_folders():
                r_dir = effective_cfg.get_folder_path(root_dir, raw_folder)
                o_dir = effective_cfg.get_folder_path(root_dir, out_folder, output=True)
                _add_pair(r_dir, o_dir)
        except Exception:
            pass

        seen_out: set[str] = set()
        for r_dir, o_dir in pairs:
            if r_dir.is_dir():
                try:
                    with os.scandir(r_dir) as it:
                        for entry in it:
                            if entry.is_file() and entry.name.lower().endswith((".txt", ".md")):
                                raw_count += 1
                except OSError:
                    pass

            try:
                out_key = str(o_dir.resolve())
            except OSError:
                out_key = str(o_dir)
            if out_key not in seen_out and o_dir.is_dir():
                seen_out.add(out_key)
                try:
                    with os.scandir(o_dir) as it:
                        for entry in it:
                            if entry.is_file() and entry.name.lower().endswith(".md"):
                                translated_count += 1
                                try:
                                    mt = entry.stat().st_mtime
                                    if mt > latest_mtime:
                                        latest_mtime = mt
                                except OSError:
                                    pass
                except OSError:
                    pass
    except Exception:
        pass

    return raw_count, translated_count, latest_mtime


def _get_project_meta(project_path: Path) -> Dict[str, Any]:
    """Extract metadata (title, genre, languages, trace stats, shelf progress & cover) for a project directory with TTL caching."""
    p_str = str(project_path.resolve())
    now = time.time()
    if p_str in _PROJECT_META_CACHE:
        cached_ts, cached_meta = _PROJECT_META_CACHE[p_str]
        if now - cached_ts < 3.0:
            return dict(cached_meta)

    repo = NovelRepository(project_path)
    loaded_cfg: Optional[ProjectConfig] = None
    try:
        if (project_path / ".novel/config.yaml").exists():
            loaded_cfg = repo.load_config()
        elif (project_path / ".novel/config.json").exists():
            loaded_cfg = ProjectConfig.model_validate(json.loads((project_path / ".novel/config.json").read_text(encoding="utf-8")))
    except Exception:
        return {
            "path": p_str,
            "name": project_path.name,
            "title": project_path.name,
            "genre": "general",
            "source_language": "",
            "target_language": "",
            "has_traces": False,
            "trace_count": 0,
            "latest_trace_mtime": 0,
            "raw_chapters_count": 0,
            "translated_chapters_count": 0,
            "cover_image": None,
            "last_updated_mtime": 0,
            "settings_error": "Project configuration is invalid or unavailable",
        }

    title = project_path.name
    genre = "general"
    src_lang = "auto"
    tgt_lang = "English"
    has_traces = False
    trace_count = 0
    latest_mtime = 0.0

    novel_dir = project_path / ".novel"
    config_file = novel_dir / "config.yaml"
    config_json = novel_dir / "config.json"
    bible_file = novel_dir / "bible" / "bible.yaml"
    bible_json = novel_dir / "bible.json"
    traces_dir = novel_dir / "traces"

    # 1. Config file takes highest precedence for project title, genre, and languages
    config_loaded = False
    if config_file.exists():
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
                title = cfg.get("title", title)
                genre = cfg.get("genre", genre)
                src_lang = cfg.get("source_language", src_lang)
                tgt_lang = cfg.get("target_language", tgt_lang)
                config_loaded = True
        except Exception:
            pass
    elif config_json.exists():
        try:
            with open(config_json, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                title = cfg.get("title", title)
                genre = cfg.get("genre", genre)
                src_lang = cfg.get("source_language", src_lang)
                tgt_lang = cfg.get("target_language", tgt_lang)
                config_loaded = True
        except Exception:
            pass

    # 2. Read bible as fallback novel information if any key field is missing
    if not config_loaded or title == project_path.name or genre == "general":
        if bible_file.exists():
            try:
                with open(bible_file, "r", encoding="utf-8") as f:
                    for _ in range(30):
                        line = f.readline()
                        if not line or line.startswith("characters:") or line.startswith("glossary:"):
                            break
                        line = line.strip()
                        if line.startswith("title:") and (title == project_path.name):
                            t_val = line.split(":", 1)[1].strip().strip("'\"")
                            if t_val:
                                title = t_val
                        elif line.startswith("genre:") and (genre == "general"):
                            g_val = line.split(":", 1)[1].strip().strip("'\"")
                            if g_val:
                                genre = g_val
                        elif line.startswith("source_language:") and (src_lang == "auto"):
                            sl_val = line.split(":", 1)[1].strip().strip("'\"")
                            if sl_val:
                                src_lang = sl_val
                        elif line.startswith("target_language:") and (tgt_lang == "English"):
                            tl_val = line.split(":", 1)[1].strip().strip("'\"")
                            if tl_val:
                                tgt_lang = tl_val
            except Exception:
                pass
        elif bible_json.exists():
            try:
                with open(bible_json, "r", encoding="utf-8") as f:
                    b = json.load(f)
                    title = b.get("title", title)
                    genre = b.get("genre", genre)
                    src_lang = b.get("source_language", src_lang)
                    tgt_lang = b.get("target_language", tgt_lang)
            except Exception:
                pass

    if traces_dir.exists() and traces_dir.is_dir():
        for dirpath, _, filenames in os.walk(traces_dir):
            for fname in filenames:
                if fname.endswith((".json", ".jsonl")):
                    has_traces = True
                    trace_count += 1
                    try:
                        fpath = os.path.join(dirpath, fname)
                        mtime = os.path.getmtime(fpath)
                        if mtime > latest_mtime:
                            latest_mtime = mtime
                    except OSError:
                        pass

    raw_count, translated_count, latest_output_mtime = _count_project_chapters(repo, loaded_cfg)
    raw_dir_name = (loaded_cfg.raw_dir if loaded_cfg and loaded_cfg.raw_dir else "raw_chapters")
    cover_image = _find_project_cover(project_path, raw_dir_name=raw_dir_name)

    last_updated_mtime = max(latest_mtime, latest_output_mtime)
    for mtime_cand in (novel_dir / "metadata.json", config_file, config_json):
        if mtime_cand.exists():
            try:
                mt = mtime_cand.stat().st_mtime
                if mt > last_updated_mtime:
                    last_updated_mtime = mt
            except OSError:
                pass

    res = {
        "path": p_str,
        "name": project_path.name,
        "title": title,
        "genre": genre,
        "source_language": src_lang,
        "target_language": tgt_lang,
        "has_traces": has_traces,
        "trace_count": trace_count,
        "latest_trace_mtime": latest_mtime,
        "raw_chapters_count": raw_count,
        "translated_chapters_count": translated_count,
        "cover_image": cover_image,
        "last_updated_mtime": last_updated_mtime,
    }
    _PROJECT_META_CACHE[p_str] = (now, res)
    return dict(res)


def _project_token_analytics_response(
    repo: NovelRepository,
    folder: Optional[str],
) -> Dict[str, Any]:
    meta = _get_project_meta(repo.root_dir)
    config = repo.load_config()
    analytics = compute_project_token_analytics(
        repo.novel_dir / "traces",
        repo.load_all_metadata(),
        folder_filter=folder,
        default_folder=config.raw_dir,
    )
    return {
        "project_path": meta["path"],
        "project_title": meta["title"],
        **analytics.model_dump(),
    }


def _load_project_traces(
    project_path: Path,
    chapter_num_filter: Optional[int] = None,
    folder_filter: Optional[str] = None,
    include_all: bool = False,
    active_chapter: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Scan and parse chapter trace documents (.json and .jsonl) for a project with memoized caching."""
    traces_dir = project_path / ".novel" / "traces"
    if not traces_dir.exists() or not traces_dir.is_dir():
        return []

    p_str = str(project_path.resolve())
    cache_key = (p_str, chapter_num_filter, folder_filter, include_all, active_chapter)
    now = time.time()
    if cache_key in _TRACES_CACHE:
        cached_ts, cached_traces = _TRACES_CACHE[cache_key]
        if now - cached_ts < 4.0:
            return cached_traces

    # If folder_filter is provided, search inside that subfolder if it exists
    search_dir = traces_dir / folder_filter if folder_filter and (traces_dir / folder_filter).is_dir() else traces_dir

    if chapter_num_filter is not None:
        target_stem = f"chapter_{str(chapter_num_filter).zfill(4)}"
        candidate_files = sorted(
            list(search_dir.rglob(f"{target_stem}.json")) + list(search_dir.rglob(f"{target_stem}.jsonl")),
            key=lambda p: (0 if p.suffix == ".json" else 1, p.name)
        )
    else:
        candidate_files = sorted(
            list(traces_dir.rglob("chapter_*.json")) + list(traces_dir.rglob("chapter_*.jsonl")),
            key=lambda p: (0 if p.suffix == ".json" else 1, p.name)
        )

    # Determine unique chapter numbers count
    matched_chapter_nums = set()
    for f in candidate_files:
        m = re.search(r"chapter_(\d+)", f.stem)
        if m:
            matched_chapter_nums.add(int(m.group(1)))

    total_chapters_count = len(matched_chapter_nums)
    # When large project (>5 chapters) and single chapter not requested and not include_all:
    # only include full trace prompts/outputs for the first chapter or the active chapter,
    # stripping large trace lists for the others to optimize bandwidth.
    strip_heavy_traces = (total_chapters_count > 5 and chapter_num_filter is None and not include_all)

    chapters_map: Dict[str, Dict[str, Any]] = {}
    is_first_chapter = True

    for tf in candidate_files:
        try:
            rel_parts = tf.relative_to(traces_dir).parts
            folder = tf.parent.relative_to(traces_dir).as_posix() if len(rel_parts) > 1 else None
            if folder_filter and folder != folder_filter:
                continue

            m = re.search(r"chapter_(\d+)", tf.stem)
            chapter_num = int(m.group(1)) if m else 1
            if chapter_num_filter is not None and chapter_num != chapter_num_filter:
                continue

            key = f"{folder or 'root'}_ch{chapter_num}"
            if key in chapters_map and tf.suffix == ".jsonl":
                continue

            is_retained = (
                (active_chapter is not None and chapter_num == active_chapter)
                or is_first_chapter
            )

            if tf.suffix == ".json":
                with open(tf, "r", encoding="utf-8") as f:
                    doc = json.load(f)
                if strip_heavy_traces and not is_retained:
                    doc = dict(doc)
                    doc["traces"] = []
                else:
                    is_first_chapter = False
            else:
                traces = []
                with open(tf, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                traces.append(json.loads(line))
                            except Exception:
                                pass

                total_duration = sum(t.get("duration_seconds", 0) for t in traces)
                tok = {"input_tokens": 0, "output_tokens": 0, "thought_tokens": 0, "cached_tokens": 0, "total_tokens": 0}
                stage_bd = {}
                for t in traces:
                    st = t.get("stage", "unknown")
                    stage_bd[st] = stage_bd.get(st, 0) + 1
                    tu = t.get("token_usage", {})
                    for k in tok:
                        tok[k] += tu.get(k, 0)

                doc = {
                    "chapter_id": f"chapter_{str(chapter_num).zfill(4)}",
                    "chapter_num": chapter_num,
                    "folder": folder,
                    "total_interactions": len(traces),
                    "total_duration_seconds": round(total_duration, 3),
                    "total_token_usage": tok,
                    "stage_breakdown": stage_bd,
                    "traces": [] if (strip_heavy_traces and not is_retained) else traces,
                }
                if not (strip_heavy_traces and not is_retained):
                    is_first_chapter = False

            chapters_map[key] = {
                "id": key,
                "fileName": tf.name,
                "folder": folder,
                "chapterNum": doc.get("chapter_num", chapter_num),
                "document": doc,
            }
        except Exception as e:
            logger.warning("Failed to load trace file %s: %s", tf, e)

    loaded = list(chapters_map.values())
    loaded.sort(key=lambda c: (c.get("folder") or "", c.get("chapterNum", 0)))
    _TRACES_CACHE[cache_key] = (now, loaded)
    return loaded


def _scan_project_tasks(repo: NovelRepository, folder: Optional[str] = None) -> List[ChapterTask]:
    """Scan and resolve chapter tasks for a project and optional subfolder using optimized scanner."""
    scanner = ChapterScanner(repo)
    return scanner.scan_project(folder=folder, compute_hashes=False)


def _find_chapter_files(
    repo: NovelRepository,
    chapter_num: int,
    folder: Optional[str] = None
) -> Optional[Tuple[Path, Path, Optional[str], str]]:
    """Directly resolve source and output files for a chapter without full project scan.

    Returns (source_file, output_file, folder_name, chapter_title) or None.
    """
    cfg = repo.load_config()
    raw_dirs: List[Tuple[Optional[str], Path]] = []

    # 1. Primary requested folder
    if folder and folder != "all":
        cand = cfg.get_folder_path(repo.root_dir, folder)
        if cand.is_dir():
            raw_dirs.append((folder, cand))

    raw_default = cfg.get_raw_path(repo.root_dir)
    if not folder or folder == "all":
        if raw_default.is_dir() and not any(d == raw_default for _, d in raw_dirs):
            raw_dirs.append((None, raw_default))

    # 3. Share volume discovery with the scanner, including nested source folders.
    if not folder or folder == "all":
        for raw_folder, _, _ in repo.discover_folders():
            candidate = cfg.get_folder_path(repo.root_dir, raw_folder)
            if not any(directory == candidate for _, directory in raw_dirs):
                raw_dirs.append((raw_folder, candidate))

    for f_name, r_dir in raw_dirs:
        try:
            with os.scandir(r_dir) as it:
                for idx, entry in enumerate(it, start=1):
                    if entry.is_file():
                        name_lower = entry.name.lower()
                        if name_lower.endswith(".txt") or name_lower.endswith(".md"):
                            ch = idx
                            if ch == chapter_num:
                                src_file = Path(entry.path)
                                # Resolve the target-language output directory.
                                if f_name:
                                    default_output = (
                                        cfg.get_output_path(repo.root_dir)
                                        if r_dir.resolve() == raw_default.resolve()
                                        else None
                                    )
                                    out_dir = cfg.get_volume_output_path(
                                        repo.root_dir,
                                        f_name,
                                        default_output_path=default_output,
                                    )
                                else:
                                    out_dir = cfg.get_output_path(repo.root_dir)
                                out_file = out_dir / f"{src_file.stem}.md"
                                return (src_file, out_file, f_name, src_file.stem)
        except Exception:
            continue
    return None


# ============================================================================
# Background Worker Function
# ============================================================================

def _run_batch_worker(
    repo: NovelRepository,
    folder: Optional[str],
    chapter_num: Optional[Union[int, str]],
    limit: Optional[int],
    force_retranslate: bool,
    model: Optional[str],
    fallback_model: Optional[str],
    max_loops: Optional[int],
    quality_threshold: Optional[float],
    event_bus: SSEEventBus,
    job: ActiveTranslationJob,
    stop_event: threading.Event,
    chapter_filter: Optional[Union[int, str]] = None,
) -> None:
    try:
        runner = BatchRunner(
            repository=repo,
            model_name=model,
            fallback_model=fallback_model,
            max_review_loops=max_loops,
            quality_threshold=quality_threshold,
        )

        def on_notify(msg: str) -> None:
            # Parse stage tags or reflection indicators
            stage_name = job.active_stage or "TRANSLATION"
            if "Stage 1" in msg or "Extracted" in msg:
                stage_name = "EXTRACTION"
            elif "Stage 2" in msg or "Drafting" in msg:
                stage_name = "DRAFTING"
            elif "Stage 3" in msg or "Critique" in msg:
                stage_name = "CRITIQUE"
            elif "Stage 4" in msg or "Polishing" in msg or "Polished" in msg:
                stage_name = "POLISHING"
            elif "Stage 5" in msg or "Chronicler" in msg:
                stage_name = "CHRONICLING"
            job.active_stage = stage_name

            event_bus.publish_sync("stage_progress", {
                "chapter_num": job.active_chapter,
                "folder": job.active_folder,
                "stage": stage_name,
                "message": msg,
                "timestamp": time.time(),
            })
            event_bus.publish_sync("log_message", {
                "level": "INFO",
                "message": msg,
                "timestamp": time.time(),
            })
            event_bus.publish_sync("log", {
                "level": "INFO",
                "message": msg,
                "timestamp": time.time(),
            })

        tasks = _scan_project_tasks(repo, folder=folder)
        effective_filter = chapter_filter if chapter_filter is not None else chapter_num
        if effective_filter is not None:
            tasks = ChapterScanner.filter_tasks(tasks, effective_filter)
        if limit:
            tasks = tasks[:limit]

        completed_count = 0
        for idx, task in enumerate(tasks, 1):
            if stop_event.is_set():
                break

            if task.is_completed and not force_retranslate:
                continue

            job.active_chapter = task.chapter_num
            job.active_folder = task.folder
            job.active_stage = "EXTRACTION"

            start_payload = {
                "chapter_num": task.chapter_num,
                "folder": task.folder,
                "title": task.source_file.stem,
                "total_chapters": len(tasks),
                "index": idx,
            }
            event_bus.publish_sync("stage_start", start_payload)
            event_bus.publish_sync("chapter_started", start_payload)

            try:
                meta = runner.run_chapter(
                    task,
                    force_retranslate=force_retranslate,
                    stop_event=stop_event,
                    notify_callback=on_notify,
                )
            except BatchStoppedException:
                break

            if meta and meta.checkpoint and meta.checkpoint.status == StageStatus.COMPLETED:
                completed_count += 1
                audit_dict = meta.quality_audit.model_dump() if meta.quality_audit else {}
                duration_val = meta.duration_seconds
                tokens_dict = meta.total_token_usage.model_dump()
                event_payload = {
                    "chapter_num": task.chapter_num,
                    "folder": task.folder,
                    "duration": duration_val,
                    "tokens": tokens_dict,
                    "audit": audit_dict,
                }
                event_bus.publish_sync("chapter_completed", event_payload)
                event_bus.publish_sync("chapter_finished", event_payload)

        if stop_event.is_set():
            event_bus.publish_sync("batch_stopped", {"message": "Batch translation safely paused by user."})
            event_bus.publish_sync("job_finished", {"message": "Batch translation safely paused by user.", "status": "stopped"})
        else:
            event_bus.publish_sync("batch_completed", {"completed_chapters": completed_count})
            event_bus.publish_sync("job_finished", {"completed_chapters": completed_count, "status": "completed"})

    except Exception as e:
        logger.exception("Batch worker failed: %s", e)
        event_bus.publish_sync("batch_error", {"error": str(e)})
    finally:
        job.finish()
        _invalidate_chapter_caches(str(repo.root_dir))


# File stats in-memory cache for fast /api/chapters response
_FILE_STATS_CACHE: Dict[Tuple[str, float, int], Tuple[int, int]] = {}


def _get_raw_file_stats(file_path: Path) -> Tuple[int, int]:
    """Return (line_count, word_count) cached by (path, mtime, size)."""
    try:
        st = file_path.stat()
        key = (str(file_path), st.st_mtime, st.st_size)
        if key in _FILE_STATS_CACHE:
            return _FILE_STATS_CACHE[key]
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
            line_cnt = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
            if content.isascii():
                word_cnt = len(content.split())
            else:
                word_cnt = len(content.strip())
            _FILE_STATS_CACHE[key] = (line_cnt, word_cnt)
            return (line_cnt, word_cnt)
    except Exception:
        return (0, 0)


def _get_translated_word_count(file_path: Path) -> int:
    """Return word count of output file cached by (path, mtime, size)."""
    try:
        st = file_path.stat()
        key = (str(file_path), st.st_mtime, st.st_size)
        if key in _FILE_STATS_CACHE:
            return _FILE_STATS_CACHE[key][1]
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
            words = len(content.split())
            _FILE_STATS_CACHE[key] = (0, words)
            return words
    except Exception:
        return 0


def _ensure_volume_output_dir(repo: NovelRepository, raw_dir: Path, cfg: ProjectConfig) -> None:
    """Create the configured output pairing for an uploaded volume."""
    root_dir = repo.root_dir.resolve()
    raw_dir = raw_dir.resolve()
    if not raw_dir.is_relative_to(root_dir) and not raw_dir.is_relative_to(cfg.get_raw_path(root_dir)):
        return

    if raw_dir == cfg.get_raw_path(root_dir).resolve():
        return
    if cfg.is_volume_output_folder_name(raw_dir.name):
        return

    cfg.get_volume_output_path(root_dir, repo.folder_key(raw_dir)).mkdir(parents=True, exist_ok=True)


def _process_chapter_files(
    repo: NovelRepository,
    folder: Optional[str],
    files: List[Tuple[str, str]],
    overwrite: bool = False,
) -> Dict[str, Any]:
    """Save uploaded chapter text files to target raw directory or volume subfolder."""
    cfg = repo.load_config()
    raw_dir_name = cfg.raw_dir or "raw_chapters"

    # Resolve target directory
    if not folder or folder.strip() in ("", "default", raw_dir_name, "raw_chapters"):
        dest_dir = cfg.get_raw_path(repo.root_dir)
        target_folder_name = raw_dir_name
    else:
        # Sanitize folder path
        clean_folder = os.path.normpath(folder.strip()).lstrip("/\\")
        if not clean_folder or ".." in clean_folder.split(os.sep):
            raise HTTPException(status_code=400, detail="Invalid folder name.")
        dest_dir = cfg.get_folder_path(repo.root_dir, clean_folder)
        # Restrict writes to the project or its explicitly configured source root.
        if not dest_dir.is_relative_to(repo.root_dir.resolve()) and not dest_dir.is_relative_to(cfg.get_raw_path(repo.root_dir)):
            raise HTTPException(status_code=400, detail="Target folder outside of project root is not permitted.")
        target_folder_name = clean_folder

    dest_dir.mkdir(parents=True, exist_ok=True)
    _ensure_volume_output_dir(repo, dest_dir, cfg)

    uploaded: List[str] = []
    skipped: List[str] = []

    for name, content in files:
        safe_name = Path(name).name
        safe_name = re.sub(r'[<>:"/\\|?*]', "_", safe_name).strip()
        if not safe_name or safe_name.startswith("."):
            continue

        target_file = dest_dir / safe_name
        if target_file.exists() and not overwrite:
            skipped.append(safe_name)
            continue

        target_file.write_text(content, encoding="utf-8")
        uploaded.append(safe_name)

    # Invalidate file stats and sha256 caches
    _FILE_STATS_CACHE.clear()
    _invalidate_chapter_caches(str(repo.root_dir))
    scanner = ChapterScanner(repo)
    scanner.clear_sha256_cache()

    return {
        "success": True,
        "folder": target_folder_name,
        "uploaded": uploaded,
        "skipped": skipped,
        "total_uploaded": len(uploaded),
        "total_skipped": len(skipped),
        "message": f"Successfully uploaded {len(uploaded)} file(s) to '{target_folder_name}'" + (f" ({len(skipped)} skipped)" if skipped else "") + ".",
    }


# In-memory registry of active scraper extraction jobs
_ACTIVE_SCRAPER_JOBS: Dict[str, ScraperStatusResponse] = {}
_SCRAPER_TASKS: Dict[str, asyncio.Task] = {}


async def _run_scraper_task(
    bridge: NovelScraperBridge,
    req: ScraperExtractRequest,
    dest_dir: Path,
    repo: NovelRepository,
    target_folder_name: str,
    task_id: str,
    event_bus: SSEEventBus,
    subprocess_env: Optional[Dict[str, str]] = None,
) -> None:
    """Run scraper extraction in background, reporting progress and invalidating chapter caches."""
    def on_progress(status: ScraperStatusResponse) -> None:
        status.folder = target_folder_name
        status.url = req.url
        _ACTIVE_SCRAPER_JOBS[task_id] = status
        document = read_scraper_job(repo.root_dir, task_id)
        if document:
            document["status"] = status.model_dump()
            write_scraper_json(scraper_job_path(repo.root_dir, task_id), document)
        event_bus.publish_sync("scraper_progress", {
            "task_id": task_id,
            "folder": target_folder_name,
            "status": status.status,
            "progress_percent": status.progress_percent,
            "current_chapter": status.current_chapter,
            "total_chapters": status.total_chapters,
            "current_title": status.current_title,
            "message": status.message,
            "timestamp": time.time(),
        })

    try:
        final_status = await bridge.extract_chapters(
            req=req,
            dest_dir=dest_dir,
            on_progress=on_progress,
            task_id=task_id,
            env=subprocess_env,
        )
        _ACTIVE_SCRAPER_JOBS[task_id] = final_status
        on_progress(final_status)

        # Clear file stats and SHA caches
        _FILE_STATS_CACHE.clear()
        _invalidate_chapter_caches(str(repo.root_dir))
        scanner = ChapterScanner(repo)
        scanner.clear_sha256_cache()

        event_bus.publish_sync("scraper_completed", {
            "task_id": task_id,
            "folder": target_folder_name,
            "status": final_status.status,
            "total_uploaded": len(final_status.completed_files),
            "files": final_status.completed_files,
            "timestamp": time.time(),
        })
    except asyncio.CancelledError:
        previous = _ACTIVE_SCRAPER_JOBS.get(task_id)
        if previous:
            previous.status = "paused"
            previous.message = "Backend interrupted; resume to continue verified chapters"
            on_progress(previous)
        raise
    except Exception as e:
        logger.exception("Background scraper task %s failed: %s", task_id, e)
        err_status = ScraperStatusResponse(
            task_id=task_id,
            status="failed",
            message=f"Extraction failed: {e}",
            error=str(e),
        )
        _ACTIVE_SCRAPER_JOBS[task_id] = err_status
        on_progress(err_status)
        event_bus.publish_sync("scraper_completed", {
            "task_id": task_id,
            "folder": target_folder_name,
            "status": "failed",
            "error": str(e),
            "timestamp": time.time(),
        })


# ============================================================================
# FastAPI Application Factory
# ============================================================================

def create_app(dist_dir: Optional[Path] = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    from nousetsu.utils.runtime_paths import frontend_dist
    dist_path = dist_dir or frontend_dist()

    app = FastAPI(
        title="NouSetsu Web Dashboard & API",
        description="REST and SSE API for agentic novel translation, trace inspection, and Novel Bible management.",
        version=__version__,
    )

    from nousetsu.storage.repository import ConfigLoadError, SettingsRecoveryError
    from nousetsu.storage.settings_store import SettingsLockTimeout

    @app.exception_handler(ConfigLoadError)
    @app.exception_handler(SettingsRecoveryError)
    async def settings_storage_error(request: Request, error: Exception):
        return JSONResponse(status_code=500, content={"detail": str(error)})

    @app.exception_handler(SettingsLockTimeout)
    async def settings_busy(request: Request, error: Exception):
        return JSONResponse(status_code=503, content={"detail": "Settings are busy; try again."})

    @app.exception_handler(EnvironmentValidationError)
    async def settings_environment_error(request: Request, error: EnvironmentValidationError):
        return JSONResponse(status_code=422, content={"detail": [{"loc": [error.key], "msg": str(error)}]})

    @app.exception_handler(ValidationError)
    async def settings_validation_error(request: Request, error: ValidationError):
        return JSONResponse(status_code=422, content={"detail": [{"loc": list(item["loc"]), "msg": item["msg"]} for item in error.errors(include_input=False, include_context=False, include_url=False)]})

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, error: RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": [{"loc": list(item["loc"]), "msg": item["msg"]} for item in error.errors()]})

    @app.exception_handler(ValueError)
    async def invalid_effective_settings(request: Request, error: ValueError):
        return JSONResponse(status_code=422, content={"detail": [{"loc": ["settings"], "msg": "Invalid effective setting or input; inspect the saved defaults."}]})

    # CORS configuration
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["ETag"],
    )

    @app.middleware("http")
    async def prevent_stale_html(request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/desktop-info")
    async def get_desktop_info() -> Dict[str, Any]:
        info = {"version": os.environ.get("NOUSETSU_DESKTOP_VERSION", __version__),
                "mode": "frozen" if getattr(__import__("sys"), "frozen", False) else "source",
                "owner_pid": os.getpid(), "env_file_path": str(resolve_env_file())}
        try:
            info.update(registry_dir=str(ProjectRegistry().storage_dir), projects_dir=str(get_projects_root_dir()))
        except (ValueError, OSError):
            info["storage_error"] = "Storage configuration is invalid or unavailable; inspect global settings."
        return info

    def _resolve_repo(project_path: Optional[str] = None) -> NovelRepository:
        target_path = resolve_project_dir(project_path)
        if not target_path.exists() or not (target_path / ".novel").exists():
            raise HTTPException(status_code=400, detail=f"Invalid project path: {target_path}")
        return NovelRepository(target_path)

    # ------------------------------------------------------------------------
    # 1. Projects & Sync State Endpoints
    # ------------------------------------------------------------------------

    @app.get("/api/active-project")
    async def get_active_project() -> Dict[str, Any]:
        registry = ProjectRegistry()
        active_p = registry.get_last_active_project() or resolve_project_dir(None)
        active_meta = _get_project_meta(active_p) if active_p and (active_p / ".novel").is_dir() else None
        if active_meta:
            active_meta["is_active"] = True

        paths = registry.list_project_paths()
        discovered_paths = []
        seen = {str(active_p.resolve())}

        for p_str in paths:
            if p_str and p_str not in seen:
                p = Path(p_str)
                if p.exists() and (p / ".novel").exists():
                    discovered_paths.append(p)
                    seen.add(str(p.resolve()))

        if len(discovered_paths) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(discovered_paths))) as executor:
                other_projects = list(executor.map(_get_project_meta, discovered_paths))
        else:
            other_projects = [_get_project_meta(p) for p in discovered_paths]

        for meta in other_projects:
            meta["is_active"] = (str(active_p.resolve()) == meta["path"])

        projects = ([active_meta] if active_meta else []) + other_projects

        return {
            "active_project": active_meta,
            "projects": projects,
            "projects_dir": str(get_projects_root_dir()),
        }

    @app.post("/api/active-project")
    async def set_active_project(body: SwitchProjectRequest) -> Dict[str, Any]:
        new_path = resolve_project_dir(body.project_path)
        if not new_path.exists() or not (new_path / ".novel").exists():
            raise HTTPException(status_code=400, detail=f"Invalid project path: {new_path}")

        registry = ProjectRegistry()
        registry.register_project(new_path)
        registry.set_last_active_project(new_path)
        meta = _get_project_meta(new_path)
        meta["is_active"] = True

        return {
            "success": True,
            "active_project": meta,
        }

    @app.post("/api/projects/create")
    async def create_project(body: CreateProjectRequest) -> Dict[str, Any]:
        title = body.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Novel title cannot be empty")

        target_dir = get_new_project_dir(title=title, folder_name=body.folder_name)
        if (target_dir / ".novel").exists():
            raise HTTPException(status_code=409, detail=f"Project already exists at {target_dir.name}")

        target_dir.mkdir(parents=True, exist_ok=True)
        repo = NovelRepository(target_dir)
        repo.initialize_project(
            title=title,
            source_lang=body.source_language or resolve_env().get("SOURCE_LANG") or ProjectConfig().source_language,
            target_lang=body.target_language or resolve_env().get("TARGET_LANG") or ProjectConfig().target_language,
            model_name=body.model,
            genre=body.genre or "general",
        )

        registry = ProjectRegistry()
        registry.register_project(target_dir)
        registry.set_last_active_project(target_dir)

        meta = _get_project_meta(target_dir)
        meta["is_active"] = True

        return {
            "success": True,
            "active_project": meta,
        }

    @app.get("/api/projects")
    async def get_all_projects() -> Dict[str, Any]:
        registry = ProjectRegistry()
        active_p = registry.get_last_active_project() or resolve_project_dir(None)
        paths = registry.list_project_paths()
        valid_paths = [Path(p) for p in paths if (Path(p) / ".novel").is_dir()]

        if len(valid_paths) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(valid_paths))) as executor:
                projects = list(executor.map(_get_project_meta, valid_paths))
        else:
            projects = [_get_project_meta(p) for p in valid_paths]

        for meta in projects:
            meta["is_active"] = bool(active_p and meta["path"] == str(active_p.resolve()))

        return {
            "projects_dir": str(get_projects_root_dir()),
            "active_project_path": str(active_p.resolve()) if active_p else None,
            "active_project": _get_project_meta(active_p) if active_p and (active_p / ".novel").is_dir() else None,
            "projects": projects,
        }

    @app.get("/api/sync-state")
    async def get_sync_state() -> Dict[str, Any]:
        registry = ProjectRegistry()
        active_p = registry.get_last_active_project() or NovelRepository().root_dir
        meta = _get_project_meta(active_p)
        return {
            "active_project_path": meta["path"],
            "active_project_title": meta["title"],
            "traces_count": meta["trace_count"],
            "latest_trace_mtime": meta["latest_trace_mtime"],
        }

    @app.get("/api/traces")
    async def get_traces(
        project_path: Optional[str] = Query(None),
        chapter: Optional[int] = Query(None),
        folder: Optional[str] = Query(None),
        all: bool = Query(False),
        active_chapter: Optional[int] = Query(None),
    ) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        meta = _get_project_meta(repo.root_dir)
        chapters = _load_project_traces(
            repo.root_dir,
            chapter_num_filter=chapter,
            folder_filter=folder,
            include_all=all,
            active_chapter=active_chapter,
        )
        return {
            "project_path": meta["path"],
            "project_title": meta["title"],
            "genre": meta["genre"],
            "chapters": chapters,
        }

    @app.get("/api/token-analytics")
    async def get_token_analytics(
        project_path: Optional[str] = Query(None),
        folder: Optional[str] = Query(None),
    ) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        return _project_token_analytics_response(repo, folder)

    # ------------------------------------------------------------------------
    # 2. Translation Studio & Chapter Endpoints
    # ------------------------------------------------------------------------

    @app.get("/api/chapters")
    async def get_chapters(
        project_path: Optional[str] = Query(None),
        folder: Optional[str] = Query(None)
    ) -> List[Dict[str, Any]]:
        repo = _resolve_repo(project_path)
        cache_key = (str(repo.root_dir), folder)
        now = time.time()
        if cache_key in _CHAPTERS_CACHE:
            ts, cached_res = _CHAPTERS_CACHE[cache_key]
            if now - ts < 60.0:
                return cached_res

        tasks = _scan_project_tasks(repo, folder=folder)

        def _calc_task_stats(t: ChapterTask) -> Tuple[int, int, int]:
            return (*_get_raw_file_stats(t.source_file), _get_translated_word_count(t.output_file))

        if len(tasks) > 8:
            workers = min(16, (os.cpu_count() or 2) * 2, len(tasks))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                stats_list = list(executor.map(_calc_task_stats, tasks))
        else:
            stats_list = [_calc_task_stats(t) for t in tasks]

        results = []
        for t, (raw_lines, raw_words, trans_words) in zip(tasks, stats_list):
            if t.is_completed:
                status_str = "COMPLETED"
            elif t.is_failed:
                status_str = "FAILED"
            elif t.is_paused:
                status_str = "PAUSED"
            elif t.needs_resume:
                status_str = "RESUME"
            else:
                status_str = "PENDING"

            if t.existing_meta and hasattr(t.existing_meta, "current_stage"):
                current_stage_str = t.existing_meta.current_stage.value
            elif t.needs_resume or t.is_paused:
                current_stage_str = t.resume_stage.value
            elif t.is_completed:
                current_stage_str = "completed"
            else:
                current_stage_str = "none"

            results.append({
                "chapter_num": t.chapter_num,
                "title": t.source_file.stem,
                "file_name": t.source_file.name,
                "output_file_name": t.output_file.name,
                "folder": t.folder,
                "status": status_str,
                "current_stage": current_stage_str,
                "raw_exists": t.source_file.exists(),
                "raw_lines": raw_lines,
                "raw_words": raw_words,
                "translated_exists": t.output_file.exists(),
                "translated_words": trans_words,
                "is_completed": t.is_completed,
                "has_checkpoint": bool(t.existing_meta and t.existing_meta.checkpoint),
                "quality_audit": t.existing_meta.quality_audit.model_dump() if (t.existing_meta and t.existing_meta.quality_audit) else None,
            })

        _CHAPTERS_CACHE[cache_key] = (now, results)
        return results

    @app.get("/api/chapters/order-audit")
    async def get_chapters_order_audit(
        project_path: Optional[str] = Query(None),
        folder: Optional[str] = Query(None)
    ) -> Dict[str, Any]:
        """Run zero-LLM pre-flight chapter ordering anomaly check on a project folder."""
        from nousetsu.utils.chapter_order import audit_chapter_order

        repo = _resolve_repo(project_path)
        tasks = _scan_project_tasks(repo, folder=folder)
        audit = audit_chapter_order([t.source_file.stem for t in tasks])
        return {
            "is_suspected_reversed": audit.is_suspected_reversed,
            "confidence": audit.confidence,
            "warning": audit.format_warning() or None,
            "reasons": audit.reasons,
            "metrics": audit.metrics,
        }

    @app.get("/api/chapters/{chapter_num}/content")
    async def get_chapter_content(
        chapter_num: int,
        project_path: Optional[str] = Query(None),
        folder: Optional[str] = Query(None)
    ) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)

        # 1. Fast direct file resolution (sub-millisecond) without full project scan
        match = _find_chapter_files(repo, chapter_num, folder=folder)
        source_file = None
        output_file = None
        resolved_folder = folder
        title = f"Chapter {chapter_num}"

        if match:
            source_file, output_file, resolved_folder, title = match
        else:
            # 2. Fallback to tasks scan only if direct file resolution didn't locate the chapter
            tasks = _scan_project_tasks(repo, folder=folder)
            task = next((t for t in tasks if t.chapter_num == chapter_num), None)
            if task:
                source_file = task.source_file
                output_file = task.output_file
                resolved_folder = task.folder
                title = task.source_file.stem

        source_text = ""
        translated_text = ""

        if source_file and source_file.exists():
            try:
                source_text = source_file.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                source_text = f"Error reading source file: {e}"

        if output_file and output_file.exists():
            try:
                translated_text = output_file.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                translated_text = f"Error reading output file: {e}"

        return {
            "chapter_num": chapter_num,
            "folder": resolved_folder,
            "source_file": str(source_file) if source_file else "",
            "output_file": str(output_file) if output_file else "",
            "output_file_name": output_file.name if output_file else "",
            "source_text": source_text,
            "translated_text": translated_text,
            "has_source": bool(source_text.strip()),
            "has_translated": bool(translated_text.strip()),
            "title": title,
        }

    @app.post("/api/translate/start")
    async def start_translation(body: TranslateStartRequest) -> Dict[str, Any]:
        if active_job.is_running:
            raise HTTPException(status_code=409, detail="A translation job is already in progress.")

        repo = _resolve_repo(body.project_path)
        from nousetsu.setup import missing_translation_routes
        if missing_translation_routes(repo.load_config(), resolve_env(repo.root_dir), body.model, body.fallback_model):
            raise HTTPException(status_code=409, detail={"code": "connect_ai", "message": "Connect AI before translating chapters."})
        try:
            active_job.start(
                _run_batch_worker,
                repo=repo,
                folder=body.folder,
                chapter_num=body.get_chapter_filter(),
                chapter_filter=body.get_chapter_filter(),
                limit=body.limit,
                force_retranslate=body.get_force(),
                model=body.model,
                fallback_model=body.fallback_model,
                max_loops=body.max_loops,
                quality_threshold=body.quality_threshold,
                event_bus=event_bus,
                job=active_job,
            )
            return {"success": True, "message": "Translation task started successfully."}
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))

    @app.post("/api/translate/stop")
    async def stop_translation() -> Dict[str, Any]:
        stopped = active_job.stop()
        if not stopped:
            return {"success": False, "message": "No active translation job to stop."}
        return {"success": True, "message": "Stopping translation task gracefully..."}

    @app.get("/api/translate/status")
    async def get_translation_status() -> Dict[str, Any]:
        return {
            "is_running": active_job.is_running,
            "active_project_path": active_job.active_project_path,
            "active_chapter": active_job.active_chapter,
            "active_folder": active_job.active_folder,
            "active_stage": active_job.active_stage,
        }

    @app.get("/api/folders")
    async def get_project_folders(project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        """List all available chapter folders in the active project."""
        repo = _resolve_repo(project_path)
        cfg = repo.load_config()
        raw_dir_name = cfg.raw_dir or "raw_chapters"

        ignored_dir_names = {
            "node_modules", "web", "src-tauri", "dist", ".git", ".novel", ".venv",
            "__pycache__", "translated_chapters", raw_dir_name, cfg.output_dir,
            "modules", "docs", "tests", "ideabook", "project", "src", "scripts", "external"
        }

        folders = [raw_dir_name]
        try:
            for child in sorted(repo.root_dir.iterdir()):
                if (
                    child.is_dir()
                    and not child.name.startswith(".")
                    and not cfg.is_volume_output_folder_name(child.name)
                    and child.name not in ignored_dir_names
                ):
                    folders.append(child.name)
        except Exception as e:
            logger.warning("Error listing project folders: %s", e)

        for raw_folder, _, _ in repo.discover_folders():
            if raw_folder not in folders:
                folders.append(raw_folder)

        # Enumerate translated folders
        translated_folders: List[Dict[str, Any]] = []
        seen_trans_names = set()
        default_out_name = repo.folder_key(cfg.get_output_path(repo.root_dir))

        # 1. Configured output directory
        def_out_dir = cfg.get_output_path(repo.root_dir)
        def_out_count = 0
        if def_out_dir.is_dir():
            def_out_count = len([f for f in def_out_dir.iterdir() if f.is_file() and f.suffix.lower() == ".md"])
            translated_folders.append({
                "folder": default_out_name,
                "name": def_out_dir.name,
                "chapter_count": def_out_count,
                "is_default": True,
            })
            seen_trans_names.add(default_out_name)

        # 2. Discover translated pairings from repo
        try:
            for _, out_name, _ in repo.discover_folders():
                p = cfg.get_folder_path(repo.root_dir, out_name, output=True)
                if p.is_dir() and out_name not in seen_trans_names:
                    cnt = len([f for f in p.iterdir() if f.is_file() and f.suffix.lower() == ".md"])
                    translated_folders.append({
                        "folder": out_name,
                        "name": out_name,
                        "chapter_count": cnt,
                        "is_default": False,
                    })
                    seen_trans_names.add(out_name)
        except Exception:
            pass

        # 3. Any recognized translated output folder
        if repo.root_dir.exists():
            for child in sorted(repo.root_dir.iterdir()):
                if child.is_dir() and cfg.is_volume_output_folder_name(child.name):
                    if child.name not in seen_trans_names:
                        cnt = len([f for f in child.iterdir() if f.is_file() and f.suffix.lower() == ".md"])
                        translated_folders.append({
                            "folder": child.name,
                            "name": child.name,
                            "chapter_count": cnt,
                            "is_default": False,
                        })
                        seen_trans_names.add(child.name)

        # Determine default_translated_folder
        default_trans_folder = default_out_name
        if active_job.active_folder:
            af = active_job.active_folder
            volume_output = cfg.get_volume_output_path(
                repo.root_dir,
                af,
                default_output_path=def_out_dir,
            )
            match = next(
                (t["folder"] for t in translated_folders if t["folder"] in (af, repo.folder_key(volume_output))),
                None,
            )
            if match:
                default_trans_folder = match

        if not any(t["folder"] == default_trans_folder for t in translated_folders if t["chapter_count"] > 0):
            non_empty = [t for t in translated_folders if t["chapter_count"] > 0]
            if non_empty:
                non_empty.sort(key=lambda t: t["chapter_count"], reverse=True)
                default_trans_folder = non_empty[0]["folder"]

        return {
            "default_folder": raw_dir_name,
            "folders": folders,
            "default_translated_folder": default_trans_folder,
            "translated_folders": translated_folders,
        }

    @app.post("/api/chapters/upload")
    async def upload_chapters(body: UploadChaptersRequest) -> Dict[str, Any]:
        """Upload raw chapter text files into project raw directory or subfolder (JSON payload)."""
        repo = _resolve_repo(body.project_path)
        file_tuples = [(f.name, f.content) for f in body.files]
        if not file_tuples:
            raise HTTPException(status_code=400, detail="No files provided for upload.")
        return _process_chapter_files(
            repo=repo,
            folder=body.folder,
            files=file_tuples,
            overwrite=body.overwrite,
        )

    @app.post("/api/chapters/upload-form")
    async def upload_chapters_form(
        files: List[UploadFile] = File(...),
        project_path: Optional[str] = Form(None),
        folder: Optional[str] = Form(None),
        overwrite: bool = Form(False),
    ) -> Dict[str, Any]:
        """Upload raw chapter text files into project raw directory or subfolder (Multipart form)."""
        repo = _resolve_repo(project_path)
        if not files:
            raise HTTPException(status_code=400, detail="No files uploaded.")

        file_tuples: List[Tuple[str, str]] = []
        for uf in files:
            try:
                raw_bytes = await uf.read()
                content = raw_bytes.decode("utf-8", errors="replace")
                file_tuples.append((uf.filename or "chapter.txt", content))
            except Exception as e:
                logger.warning("Error reading uploaded file %s: %s", uf.filename, e)

        return _process_chapter_files(
            repo=repo,
            folder=folder,
            files=file_tuples,
            overwrite=overwrite,
        )

    # ------------------------------------------------------------------------
    # 2.6 Novel-Scraper URL Extraction Endpoints
    # ------------------------------------------------------------------------

    @app.get("/api/scraper/check")
    async def scraper_check(project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        """Check scraper availability and report its effective non-secret LLM route."""
        available, s_dir, py_exe = get_scraper_info()
        if project_path:
            cfg = _resolve_repo(project_path).load_config()
            route_env = scraper_subprocess_environment(cfg)
            llm_settings = resolve_scraper_llm_settings(route_env)
        else:
            llm_settings = resolve_scraper_llm_settings()
        return {
            "available": available,
            "scraper_dir": s_dir,
            "python_exe": py_exe,
            "llm_model": llm_settings.model,
            "llm_provider": llm_settings.provider,
            "llm_fallback_model": llm_settings.fallback_model,
            "llm_fallback_provider": llm_settings.fallback_provider,
        }

    @app.post("/api/scraper/inspect")
    async def scraper_inspect(body: ScraperInspectRequest) -> Dict[str, Any]:
        """Inspect a novel URL and return TOC chapters and novel metadata."""
        url = body.url.strip()
        if not url:
            raise HTTPException(status_code=400, detail="URL cannot be empty.")
        bridge = NovelScraperBridge()
        if not bridge.is_available():
            raise HTTPException(
                status_code=503,
                detail="Novel-Scraper is not configured or unavailable. Please initialize git submodule in modules/novel_scraper.",
            )
        if body.project_path:
            repo = _resolve_repo(body.project_path)
            cfg = repo.load_config()
            subprocess_env = scraper_subprocess_environment(cfg, environ=resolve_env(repo.root_dir), project_root=repo.root_dir)
        else:
            subprocess_env = dict(resolve_env())
        res = await bridge.inspect_url(
            url, env=subprocess_env, refresh=body.refresh,
            state_dir=repo.root_dir / ".novel" / "scraper" if body.project_path else None,
        )
        if body.project_path and res.success:
            res.inspection_id = uuid.uuid4().hex
            write_scraper_json(repo.root_dir / ".novel" / "scraper" / "inspections" / f"{res.inspection_id}.json", res.model_dump())
        return res.model_dump()

    @app.post("/api/scraper/extract")
    async def scraper_extract(body: ScraperExtractRequest) -> Dict[str, Any]:
        """Trigger background novel chapter extraction into raw chapters or volume folder."""
        url = body.url.strip()
        if not url:
            raise HTTPException(status_code=400, detail="URL cannot be empty.")

        bridge = NovelScraperBridge()
        if not bridge.is_available():
            raise HTTPException(
                status_code=503,
                detail="Novel-Scraper is not configured or unavailable.",
            )

        repo = _resolve_repo(body.project_path)
        cfg = repo.load_config()
        subprocess_env = scraper_subprocess_environment(cfg, environ=resolve_env(repo.root_dir), project_root=repo.root_dir)
        raw_dir_name = cfg.raw_dir or "raw_chapters"

        folder = body.folder
        if not folder or folder.strip() in ("", "default", raw_dir_name, "raw_chapters"):
            dest_dir = cfg.get_raw_path(repo.root_dir)
            target_folder_name = raw_dir_name
        else:
            clean_folder = os.path.normpath(folder.strip()).lstrip("/\\")
            if not clean_folder or ".." in clean_folder.split(os.sep):
                raise HTTPException(status_code=400, detail="Invalid folder name.")
            dest_dir = cfg.get_folder_path(repo.root_dir, clean_folder)
            if not dest_dir.is_relative_to(repo.root_dir.resolve()) and not dest_dir.is_relative_to(cfg.get_raw_path(repo.root_dir)):
                raise HTTPException(status_code=400, detail="Target folder outside of project root is not permitted.")
            target_folder_name = clean_folder

        dest_dir.mkdir(parents=True, exist_ok=True)
        _ensure_volume_output_dir(repo, dest_dir, cfg)
        task_id = uuid.uuid4().hex
        body.project_path = str(repo.root_dir.resolve())
        for document_path in (repo.root_dir / ".novel" / "scraper" / "jobs").glob("*.json"):
            document = json.loads(document_path.read_text(encoding="utf-8"))
            running = _SCRAPER_TASKS.get(document.get("task_id"))
            if running and not running.done() and document.get("destination") == str(dest_dir):
                raise HTTPException(status_code=409, detail="An extraction job already owns this destination")

        init_status = ScraperStatusResponse(
            task_id=task_id,
            status="running",
            progress_percent=0.0,
            message="Starting novel extraction...",
            output_dir=str(dest_dir),
        )
        _ACTIVE_SCRAPER_JOBS[task_id] = init_status
        write_scraper_json(scraper_job_path(repo.root_dir, task_id), {
            "task_id": task_id, "request": body.model_dump(), "destination": str(dest_dir),
            "folder": target_folder_name, "status": init_status.model_dump(),
        })

        _SCRAPER_TASKS[task_id] = asyncio.create_task(
            _run_scraper_task(
                bridge=bridge,
                req=body,
                dest_dir=dest_dir,
                repo=repo,
                target_folder_name=target_folder_name,
                task_id=task_id,
                event_bus=event_bus,
                subprocess_env=subprocess_env,
            )
        )

        return {
            "success": True,
            "task_id": task_id,
            "message": "Scraper extraction started in background.",
            "folder": target_folder_name,
        }

    @app.get("/api/scraper/status/{task_id}")
    async def scraper_status(task_id: str, project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        """Poll progress and status of a scraping task."""
        job = _ACTIVE_SCRAPER_JOBS.get(task_id) if project_path is None else None
        if project_path:
            repo = _resolve_repo(project_path)
            try:
                document = read_scraper_job(repo.root_dir, task_id)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            if document:
                job = ScraperStatusResponse.model_validate(document["status"])
                job.folder = document.get("folder")
                job.url = document["request"]["url"]
                task = _SCRAPER_TASKS.get(task_id)
                if job.status in {"running", "pending"} and (not task or task.done()):
                    job.status = "paused"
                    job.message = "Previous backend stopped; resume this job"
                    document["status"] = job.model_dump()
                    write_scraper_json(scraper_job_path(repo.root_dir, task_id), document)
        if not job:
            raise HTTPException(status_code=404, detail="Scraper task not found.")
        return job.model_dump()

    @app.get("/api/scraper/jobs")
    async def scraper_jobs(project_path: str = Query(...)):
        repo = _resolve_repo(project_path)
        results = []
        paths = sorted((repo.root_dir / ".novel" / "scraper" / "jobs").glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        for path in paths:
            results.append(await scraper_status(path.stem, project_path))
        return {"jobs": results}

    @app.post("/api/scraper/cancel/{task_id}")
    async def scraper_cancel(task_id: str, project_path: str = Query(...)):
        repo = _resolve_repo(project_path)
        status = await scraper_status(task_id, project_path)
        marker = scraper_job_path(repo.root_dir, task_id).with_suffix(".cancel")
        marker.touch()
        if status["status"] in {"paused", "partial", "failed"}:
            document = read_scraper_job(repo.root_dir, task_id)
            document["status"]["status"] = "cancelled"
            write_scraper_json(scraper_job_path(repo.root_dir, task_id), document)
        return {"success": True, "task_id": task_id}

    @app.post("/api/scraper/resume/{task_id}")
    async def scraper_resume(task_id: str, project_path: str = Query(...)):
        repo = _resolve_repo(project_path)
        status = await scraper_status(task_id, project_path)
        if status["status"] in {"pending", "running", "completed"}:
            raise HTTPException(status_code=409, detail="Job is active or already complete")
        document = read_scraper_job(repo.root_dir, task_id)
        req = ScraperExtractRequest.model_validate(document["request"])
        req.project_path = str(repo.root_dir.resolve())
        cfg = repo.load_config()
        destination = Path(document["destination"]).resolve()
        if not destination.is_relative_to(repo.root_dir.resolve()) and not destination.is_relative_to(cfg.get_raw_path(repo.root_dir)):
            raise HTTPException(status_code=400, detail="Saved destination is outside this project")
        for active_id, active_task in _SCRAPER_TASKS.items():
            if not active_task.done() and active_id != task_id:
                active_doc = read_scraper_job(repo.root_dir, active_id)
                if active_doc and active_doc.get("destination") == str(destination):
                    raise HTTPException(status_code=409, detail="Another job owns this destination")
        scraper_job_path(repo.root_dir, task_id).with_suffix(".cancel").unlink(missing_ok=True)
        running = ScraperStatusResponse.model_validate(document["status"])
        running.status, running.message = "running", "Resuming verified chapter checkpoint"
        document["status"] = running.model_dump()
        write_scraper_json(scraper_job_path(repo.root_dir, task_id), document)
        _ACTIVE_SCRAPER_JOBS[task_id] = running
        env = scraper_subprocess_environment(cfg, environ=resolve_env(repo.root_dir), project_root=repo.root_dir)
        _SCRAPER_TASKS[task_id] = asyncio.create_task(_run_scraper_task(NovelScraperBridge(), req,
            destination, repo, document["folder"], task_id, event_bus, env))
        return {"success": True, "task_id": task_id, "folder": document["folder"], "message": running.message}

    # ------------------------------------------------------------------------
    # 2.7 eBook (EPUB & PDF) Ingestion & Compilation Endpoints
    # ------------------------------------------------------------------------

    @app.post("/api/ebook/inspect")
    async def ebook_inspect(
        file: UploadFile = File(...),
    ) -> Dict[str, Any]:
        """Inspect an uploaded EPUB or PDF file and return TOC chapters, metadata, and preview."""
        filename = file.filename or "uploaded.epub"
        ext = Path(filename).suffix.lower()
        if ext not in (".epub", ".pdf"):
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file format '{ext}'. Only .epub and .pdf are supported.",
            )
        try:
            raw_bytes = await file.read()
            reader = EbookReader.from_bytes(raw_bytes, filename=filename)
            res = reader.inspect()
            return res.model_dump()
        except Exception as e:
            logger.exception("Failed to inspect eBook: %s", e)
            raise HTTPException(status_code=500, detail=f"Failed to inspect eBook: {e}")

    @app.post("/api/ebook/import")
    async def ebook_import(
        file: UploadFile = File(...),
        project_path: Optional[str] = Form(None),
        folder: Optional[str] = Form(None),
        start_chapter: Optional[int] = Form(None),
        end_chapter: Optional[int] = Form(None),
        selected_indices: Optional[str] = Form(None),
        overwrite: bool = Form(False),
        extract_images: bool = Form(True),
    ) -> Dict[str, Any]:
        """Extract and ingest chapters from an uploaded EPUB/PDF into project raw folder."""
        repo = _resolve_repo(project_path)
        filename = file.filename or "uploaded.epub"
        ext = Path(filename).suffix.lower()
        if ext not in (".epub", ".pdf"):
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file format '{ext}'. Only .epub and .pdf are supported.",
            )

        try:
            raw_bytes = await file.read()
            reader = EbookReader.from_bytes(raw_bytes, filename=filename)

            # Determine destination folder
            cfg = repo.load_config()
            if folder and folder.strip():
                clean_f = re.sub(r'[\\/*?:"<>|]', "", folder.strip()).replace(" ", "_")
                dest_dir = repo.root_dir / clean_f
            else:
                dest_dir = cfg.get_raw_path(repo.root_dir)
            dest_dir.mkdir(parents=True, exist_ok=True)
            _ensure_volume_output_dir(repo, dest_dir, cfg)

            # Assets directory for illustrations
            assets_dir = repo.root_dir / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)

            indices = None
            if selected_indices and selected_indices.strip():
                try:
                    indices = [int(x.strip()) for x in selected_indices.split(",") if x.strip().isdigit()]
                except Exception:
                    pass

            chapters = reader.extract_chapters(
                start_chapter=start_chapter,
                end_chapter=end_chapter,
                selected_indices=indices,
            )

            if not chapters:
                raise HTTPException(status_code=400, detail="No chapters could be extracted from eBook.")

            # Save illustrations if requested
            if extract_images:
                try:
                    images = reader.extract_images()
                    for img in images:
                        img_path = assets_dir / img.filename
                        if not img_path.exists() or overwrite:
                            img_path.write_bytes(img.image_bytes)
                except Exception as img_err:
                    logger.warning("Could not extract eBook images: %s", img_err)

            # Save chapters to raw markdown/txt files
            saved_files = []
            for chap in chapters:
                clean_title = re.sub(r'[\\/*?:"<>|]', "", chap.title).replace(" ", "_")[:60]
                target_fname = f"{chap.index:04d}_{clean_title}.txt"
                target_file = dest_dir / target_fname

                if target_file.exists() and not overwrite:
                    continue

                content = chap.content_text
                if not content.startswith("#"):
                    content = f"# {chap.title}\n\n{content}"
                target_file.write_text(content, encoding="utf-8")
                saved_files.append(target_fname)

            _invalidate_chapter_caches(str(repo.root_dir))
            event_bus.publish("chapters_updated", {"project_path": str(repo.root_dir), "folder": folder})

            return {
                "success": True,
                "imported_count": len(saved_files),
                "folder": folder or "",
                "files": saved_files,
                "message": f"Successfully imported {len(saved_files)} chapters from {filename}",
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("Failed to import eBook: %s", e)
            raise HTTPException(status_code=500, detail=f"Failed to import eBook: {e}")

    @app.post("/api/ebook/preview")
    async def ebook_preview(body: EbookExportRequest) -> Dict[str, Any]:
        """Generate live preview with Table of Contents and styled chapter prose."""
        repo = _resolve_repo(body.project_path)
        try:
            preview_idx = body.preview_chapter_index or 1
            result = preview_project_ebook(repo, body, preview_chapter_index=preview_idx)
            return result.model_dump()
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("Failed to generate eBook preview: %s", e)
            raise HTTPException(status_code=500, detail=f"Failed to generate eBook preview: {e}")

    @app.post("/api/ebook/export")
    async def ebook_export(body: EbookExportRequest) -> Response:
        """Compile translated chapters into EPUB3, native PDF, or Printable HTML."""
        repo = _resolve_repo(body.project_path)
        try:
            content_bytes, filename, mime_type = compile_project_to_ebook(repo, body)
            return Response(
                content=content_bytes,
                media_type=mime_type,
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Content-Type": mime_type,
                },
            )
        except Exception as e:
            logger.exception("Failed to compile eBook: %s", e)
            raise HTTPException(status_code=500, detail=f"Failed to compile eBook: {e}")

    _ALLOWED_IMAGE_ASSET_EXTENSIONS = {
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".avif", ".bmp",
    }

    def _resolve_project_asset_path(
        repo: NovelRepository,
        filename: str,
        folder: Optional[str] = None,
    ) -> Optional[Path]:
        """Safely resolve a novel illustration/asset across project assets and volume folders."""
        raw_req = (filename or "").strip().replace("\\", "/")
        while raw_req.startswith("./"):
            raw_req = raw_req[2:]
        raw_req = raw_req.lstrip("/")
        if not raw_req or "\x00" in raw_req:
            return None

        rel_parts = [p for p in raw_req.split("/") if p]
        if not rel_parts or any(p in ("..", ".") for p in rel_parts):
            return None

        root_resolved = repo.root_dir.resolve()
        assets_root = (repo.root_dir / "assets").resolve()

        rel_path = Path(*rel_parts)
        stripped_parts = rel_parts[1:] if rel_parts[0].lower() == "assets" and len(rel_parts) > 1 else rel_parts
        stripped_rel = Path(*stripped_parts)
        basename = rel_parts[-1]
        is_allowed_image = Path(basename).suffix.lower() in _ALLOWED_IMAGE_ASSET_EXTENSIONS

        def _check(candidate: Path, *, allow_non_image: bool = False) -> Optional[Path]:
            try:
                resolved = candidate.resolve()
            except Exception:
                return None
            if not resolved.is_relative_to(root_resolved):
                return None
            if not resolved.is_file():
                return None
            if not allow_non_image and not resolved.is_relative_to(assets_root):
                if resolved.suffix.lower() not in _ALLOWED_IMAGE_ASSET_EXTENSIONS:
                    return None
            return resolved

        # 1. Canonical project-root assets directory (always permitted within assets/)
        for cand in (assets_root / stripped_rel, assets_root / rel_path):
            hit = _check(cand, allow_non_image=True)
            if hit is not None:
                return hit

        if not is_allowed_image:
            return None

        # 2. Active chapter folder (and corresponding raw base folder if folder is *_th / *_trans)
        if folder and folder.strip():
            clean_folder = folder.strip().replace("\\", "/").strip("/")
            f_parts = [p for p in clean_folder.split("/") if p]
            if f_parts and not any(p in ("..", ".") for p in f_parts):
                folder_candidates = [Path(*f_parts)]
                base_name = re.sub(r"_(th|trans|en|translated)$", "", f_parts[-1], flags=re.IGNORECASE)
                if base_name and base_name != f_parts[-1]:
                    folder_candidates.append(Path(*f_parts[:-1], base_name))
                for f_rel in folder_candidates:
                    f_dir = repo.root_dir / f_rel
                    for cand in (
                        f_dir / "assets" / stripped_rel,
                        f_dir / "assets" / basename,
                        f_dir / rel_path,
                    ):
                        hit = _check(cand)
                        if hit is not None:
                            return hit

        # 3. Configured raw_chapters and output directories
        try:
            cfg = repo.load_config()
            for base_dir in (cfg.get_raw_path(repo.root_dir), cfg.get_output_path(repo.root_dir)):
                for cand in (
                    base_dir / "assets" / stripped_rel,
                    base_dir / "assets" / basename,
                    base_dir / rel_path,
                ):
                    hit = _check(cand)
                    if hit is not None:
                        return hit
        except Exception:
            pass

        # 4. Direct project-relative image path (e.g. images/p01.png)
        hit = _check(repo.root_dir / rel_path)
        if hit is not None:
            return hit

        # 5. Fallback scan across immediate volume subdirectories' assets/ folders
        try:
            for child in sorted(repo.root_dir.iterdir(), key=lambda p: p.name):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                child_assets = child / "assets"
                if child_assets.is_dir():
                    for cand in (child_assets / stripped_rel, child_assets / basename):
                        hit = _check(cand)
                        if hit is not None:
                            return hit
        except Exception:
            pass

        return None

    @app.get("/api/project/assets/{filename:path}")
    async def get_project_asset(
        filename: str,
        project_path: Optional[str] = Query(None),
        folder: Optional[str] = Query(None),
    ) -> FileResponse:
        """Serve extracted novel illustrations or assets across project and volume asset folders."""
        repo = _resolve_repo(project_path)
        asset_file = _resolve_project_asset_path(repo, filename, folder=folder)
        if asset_file is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        return FileResponse(asset_file)

    # ------------------------------------------------------------------------
    # 3. Server-Sent Events (SSE) Bus
    # ------------------------------------------------------------------------

    @app.get("/api/stream/events")
    async def stream_events(request: Request) -> StreamingResponse:
        event_bus.set_loop(asyncio.get_running_loop())
        q = event_bus.subscribe()

        async def event_generator():
            try:
                yield "event: connected\ndata: {\"status\": \"connected\"}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15.0)
                        ev = msg["event"]
                        data_json = json.dumps(msg["data"], ensure_ascii=False)
                        yield f"event: {ev}\ndata: {data_json}\n\n"
                    except asyncio.TimeoutError:
                        # Keep-alive heartbeat ping
                        yield "event: ping\ndata: {}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                event_bus.unsubscribe(q)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            }
        )

    # ------------------------------------------------------------------------
    # 4. Novel Bible & 3-Tier Memory Endpoints
    # ------------------------------------------------------------------------

    @app.get("/api/bible")
    async def get_bible(project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        bible = repo.load_bible()
        data = bible.model_dump()

        # Add UI compatibility aliases for glossary and characters
        for g in data.get("glossary", []):
            if "source" in g and "term" not in g:
                g["term"] = g["source"]
            if "target" in g and "translation" not in g:
                g["translation"] = g["target"]

        for c in data.get("characters", []):
            if "voice" in c and "speaking_style" not in c:
                c["speaking_style"] = c["voice"]

        def _normalize_arc_dict(arc: Dict[str, Any]):
            if "title" in arc and "arc_title" not in arc:
                arc["arc_title"] = arc["title"]
            elif "arc_title" in arc and "title" not in arc:
                arc["title"] = arc["arc_title"]
            if "arc_num" in arc and "arc_number" not in arc:
                arc["arc_number"] = arc["arc_num"]
            elif "arc_number" in arc and "arc_num" not in arc:
                arc["arc_num"] = arc["arc_number"]
            if "synopsis" in arc and "summary" not in arc:
                arc["summary"] = arc["synopsis"]
            elif "summary" in arc and "synopsis" not in arc:
                arc["synopsis"] = arc["summary"]

        for a in data.get("archived_arcs", []):
            if isinstance(a, dict):
                _normalize_arc_dict(a)

        if isinstance(data.get("active_arc"), dict):
            _normalize_arc_dict(data["active_arc"])

        return data

    @app.put("/api/bible")
    async def update_bible(bible_data: Dict[str, Any], project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        try:
            # Normalize glossary items: term -> source, translation -> target
            if "glossary" in bible_data and isinstance(bible_data["glossary"], list):
                for item in bible_data["glossary"]:
                    if isinstance(item, dict):
                        if "term" in item and "source" not in item:
                            item["source"] = item["term"]
                        if "translation" in item and "target" not in item:
                            item["target"] = item["translation"]

            # Normalize characters: speaking_style -> voice
            if "characters" in bible_data and isinstance(bible_data["characters"], list):
                for char in bible_data["characters"]:
                    if isinstance(char, dict):
                        if "speaking_style" in char and "voice" not in char:
                            char["voice"] = char["speaking_style"]

            # Normalize story arcs: arc_title -> title, arc_number -> arc_num, summary -> synopsis
            if "archived_arcs" in bible_data and isinstance(bible_data["archived_arcs"], list):
                for item in bible_data["archived_arcs"]:
                    if isinstance(item, dict):
                        if "arc_title" in item and "title" not in item:
                            item["title"] = item["arc_title"]
                        if "arc_number" in item and "arc_num" not in item:
                            item["arc_num"] = item["arc_number"]
                        if "summary" in item and "synopsis" not in item:
                            item["synopsis"] = item["summary"]

            if "active_arc" in bible_data and isinstance(bible_data["active_arc"], dict):
                act = bible_data["active_arc"]
                if "arc_title" in act and "title" not in act:
                    act["title"] = act["arc_title"]
                if "arc_number" in act and "arc_num" not in act:
                    act["arc_num"] = act["arc_number"]
                if "summary" in act and "synopsis" not in act:
                    act["synopsis"] = act["summary"]

            bible = NovelBible.model_validate(bible_data)
            repo.save_edited_bible(bible)
            return {"success": True, "bible": bible.model_dump()}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Validation failed: {e}")

    @app.get("/api/bible/raw")
    async def get_bible_raw(project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        bible_path = repo.bible_file_path()
        if not bible_path.exists():
            return {"raw": "", "raw_yaml": ""}
        content = bible_path.read_text(encoding="utf-8", errors="replace")
        return {"raw": content, "raw_yaml": content}

    @app.put("/api/bible/raw")
    async def update_bible_raw(body: RawYamlRequest, project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        try:
            raw_text = body.get_content()
            parsed = yaml.safe_load(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError("YAML must represent a dictionary document.")
            bible = NovelBible.model_validate(parsed)
            repo.save_edited_bible(bible)
            return {"success": True, "bible": bible.model_dump()}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid YAML content: {e}")

    # ------------------------------------------------------------------------
    # Machine Environment and Desktop Updates
    # ------------------------------------------------------------------------

    from nousetsu.setup import (
        SetupCandidate, SetupCheck, get_setup, candidate_environment, validate_candidate,
        choose_folder, test_connection, connection_error, connection_fingerprint, complete_setup,
    )
    from nousetsu.utils.providers import provider_key
    connection_results: Dict[str, Tuple[float, bool]] = {}

    def record_connection_result(env, success):
        now = time.time()
        for key, (timestamp, _) in list(connection_results.items()):
            if now - timestamp > 900:
                connection_results.pop(key, None)
        if len(connection_results) >= 100:
            connection_results.pop(next(iter(connection_results)))
        connection_results[connection_fingerprint(env)] = (now, success)

    @app.get("/api/setup")
    async def read_setup(request: Request, response: Response):
        _require_local_settings_origin(request)
        result = await asyncio.to_thread(get_setup)
        response.headers["ETag"] = f'"{result["revision"]}"'
        return result

    @app.post("/api/setup/check")
    async def check_setup(request: Request, body: SetupCheck):
        _require_local_settings_origin(request)
        if body.kind == "folder":
            return {"path": await asyncio.to_thread(choose_folder)}
        if body.kind == "local":
            _, env, origins = await asyncio.to_thread(validate_candidate, body.candidate)
            return {"success": True, "overridden_fields": [key for key in (*body.candidate.values, *body.candidate.api_keys) if origins.get(key) == "process"]}
        _, env, _ = candidate_environment(body.candidate)
        try:
            if body.kind == "catalog":
                models = await asyncio.to_thread(fetch_model_catalog, body.candidate.provider, provider_key(body.candidate.provider, env), env.get("CUSTOM_API_BASE_URL"))
                return {"success": True, "models": models}
            await asyncio.to_thread(validate_candidate, body.candidate, False)
            await asyncio.wait_for(asyncio.to_thread(setup_service.test_connection, body.candidate, env), timeout=30)
            record_connection_result(env, True)
            return {"success": True, "readiness": "tested"}
        except EnvironmentValidationError:
            if body.kind == "connection":
                record_connection_result(env, False)
            raise
        except Exception as error:
            if body.kind == "connection":
                record_connection_result(env, False)
            code, message = connection_error(error)
            return JSONResponse(status_code=502, content={"code": code, "message": message})

    @app.post("/api/setup/complete")
    async def finish_setup(request: Request, response: Response, body: SetupCandidate):
        _require_local_settings_origin(request)
        revision = _required_revision(request)
        _, env, _ = candidate_environment(body)
        fingerprint = connection_fingerprint(env)
        timestamp, success = connection_results.get(fingerprint, (0, False))
        recent = time.time() - timestamp < 900
        verified = fingerprint if recent and success else ""
        failed = fingerprint if recent and not success else ""
        try:
            result = await asyncio.to_thread(complete_setup, body, revision, verified, failed)
        except SettingsRevisionConflict:
            raise HTTPException(status_code=412, detail="Settings changed; reload before saving.") from None
        except OSError:
            raise HTTPException(status_code=500, detail="Could not save settings. Check the configuration folder permissions.") from None
        response.headers["ETag"] = f'"{result["revision"]}"'
        return result

    @app.get("/api/model-catalog")
    async def get_model_catalog(request: Request, provider: str = Query(...)) -> Dict[str, Any]:
        _require_local_settings_origin(request)
        env = resolve_env()
        provider = provider.casefold()
        api_key = {
            "gemini": env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY"),
            "openai": env.get("OPENAI_API_KEY"),
            "openrouter": env.get("OPENROUTER_API_KEY"),
            "custom": env.get("CUSTOM_API_KEY"),
        }.get(provider)
        base_url = env.get("CUSTOM_API_BASE_URL", "").strip()
        if provider not in {"gemini", "openai", "openrouter", "custom"}:
            raise HTTPException(status_code=400, detail="Unsupported model catalog provider.")
        if not api_key or (provider == "custom" and not base_url):
            return {"provider": provider, "configured": False, "models": []}
        try:
            if provider == "custom":
                models = await asyncio.to_thread(
                    fetch_model_catalog, provider, api_key, base_url
                )
            else:
                models = await asyncio.to_thread(fetch_model_catalog, provider, api_key)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid custom provider base URL.") from error
        except RuntimeError as error:
            raise HTTPException(status_code=502, detail="Unable to retrieve model catalog.") from error
        return {"provider": provider, "configured": True, "models": models}

    @app.get("/api/environment")
    async def get_machine_environment(request: Request, response: Response) -> Dict[str, Any]:
        _require_local_settings_origin(request)
        result = get_env_settings()
        response.headers["ETag"] = f'"{result["revision"]}"'
        return result

    @app.put("/api/environment")
    async def update_machine_environment(request: Request, response: Response, body: Dict[str, Any]) -> Dict[str, Any]:
        _require_local_settings_origin(request)
        expected = _required_revision(request)
        from nousetsu.storage.settings_store import SettingsLockTimeout
        values = body.get("values", {})
        api_keys = body.get("api_keys", {})
        clear_api_keys = body.get("clear_api_keys", [])
        if (set(body) - {"values", "api_keys", "clear_api_keys"} or not isinstance(values, dict) or not isinstance(api_keys, dict)
            or not isinstance(clear_api_keys, list) or any(not isinstance(key, str) for key in clear_api_keys)):
            raise HTTPException(status_code=422, detail="Invalid environment settings payload.")
        try:
            saved = save_env_settings(values, api_keys, clear_api_keys, expected_revision=expected)
        except SettingsRevisionConflict:
            raise HTTPException(status_code=412, detail="Settings changed; reload before saving.") from None
        except EnvironmentValidationError as error:
            raise HTTPException(status_code=422, detail=[{"loc": [error.key], "msg": str(error)}]) from None
        except SettingsLockTimeout:
            raise HTTPException(status_code=503, detail="Settings are busy; try again.") from None
        except OSError:
            raise HTTPException(status_code=500, detail="Could not write the local .env file.") from None
        response.headers["ETag"] = f'"{saved["revision"]}"'
        return {"success": True, **saved}

    @app.get("/api/updates/latest")
    async def get_latest_release() -> Dict[str, Any]:
        current_version = os.environ.get("NOUSETSU_DESKTOP_VERSION", __version__)
        try:
            release = await asyncio.to_thread(_fetch_latest_github_release)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise HTTPException(status_code=404, detail="No published GitHub release was found.") from error
            raise HTTPException(status_code=502, detail=f"GitHub release check failed (HTTP {error.code}).") from error
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as error:
            logger.warning("GitHub release check failed: %s", error)
            raise HTTPException(status_code=502, detail="Could not check GitHub releases. Check your network and try again.") from error

        latest_version = str(release["tag_name"])
        raw_assets = release.get("assets")
        assets: List[Dict[str, Any]] = (
            [asset for asset in raw_assets if isinstance(asset, dict)]
            if isinstance(raw_assets, list)
            else []
        )
        return {
            "current_version": current_version,
            "latest_version": latest_version,
            "update_available": _is_newer_release(latest_version, current_version),
            "release_name": release.get("name") or latest_version,
            "release_notes": release.get("body") or "No release notes were provided.",
            "release_url": release.get("html_url") or "https://github.com/Checkmartyr/NouSetsu/releases",
            "published_at": release.get("published_at"),
            "assets": [
                {
                    "name": asset.get("name"),
                    "download_url": asset.get("browser_download_url"),
                    "size": asset.get("size"),
                }
                for asset in assets
                if asset.get("browser_download_url")
            ],
        }

    # ------------------------------------------------------------------------
    # 5. Project Settings Endpoints
    # ------------------------------------------------------------------------

    @app.get("/api/settings")
    async def get_settings(response: Response, project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        repo = _resolve_repo(project_path)
        with repo.project_lock():
            cfg = repo.load_config()
            env, env_origins = resolve_env_with_sources(repo.root_dir)
            env_snap = get_env_snapshot(env)
            effective_extractor = cfg.get_agent_model("extractor", env)
            effective_drafter = cfg.get_agent_model("drafter", env)
            effective_critic = cfg.get_agent_model("critic", env)
            effective_polisher = cfg.get_agent_model("polisher", env)
            effective_chronicler = cfg.get_agent_model("chronicler", env)
            effective_scraper = cfg.get_agent_model("scraper", env)
            effective_primary = cfg.get_model_name(env)
            effective_fallback = cfg.get_fallback_model(env)
            effective_generation_settings = {
                role: cfg.get_agent_generation_settings(role, env)
                for role in ("extractor", "drafter", "critic", "polisher", "chronicler", "scraper")
            }

            defaults = ProjectConfig()
            env_default_model = defaults.get_model_name(env)
            env_fallback_model = defaults.get_fallback_model(env)
            env_extractor, env_drafter, env_critic, env_polisher, env_chronicler, env_scraper = (
                defaults.get_agent_model(role, env)
                for role in ("extractor", "drafter", "critic", "polisher", "chronicler", "scraper")
            )

            env_presets = {
                "model_name": env_default_model,
                "fallback_model": env_fallback_model,
                "extractor_model": env_extractor,
                "drafter_model": env_drafter,
                "critic_model": env_critic,
                "polisher_model": env_polisher,
                "chronicler_model": env_chronicler,
                "scraper_model": env_scraper,
            }

            available_presets = [
                {
                    "id": "env_current",
                    "name": "Current .env Defaults",
                    "description": "Models loaded directly from your machine's .env file",
                    "models": env_presets,
                },
                {
                    "id": "balanced_standard",
                    "name": "Standard Production (Recommended)",
                    "description": "Flash-Lite for Drafter/Polisher, Gemma 4 for Critic/Chronicler",
                    "models": {
                        "model_name": "gemini-3.1-flash-lite",
                        "fallback_model": "gemini-3.5-flash-lite",
                        "extractor_model": "gemini-3.1-flash-lite",
                        "drafter_model": "gemini-3.5-flash-lite",
                        "critic_model": "gemma-4-26b-a4b-it",
                        "polisher_model": "gemini-3.5-flash-lite",
                        "chronicler_model": "gemma-4-26b-a4b-it",
                    },
                },
                {
                    "id": "flash_lite_speed",
                    "name": "Frugal & Fast (100% Flash-Lite)",
                    "description": "Lowest token cost and highest throughput across all 5 agents",
                    "models": {
                        "model_name": "gemini-3.1-flash-lite",
                        "fallback_model": "gemini-3.5-flash-lite",
                        "extractor_model": "gemini-3.1-flash-lite",
                        "drafter_model": "gemini-3.1-flash-lite",
                        "critic_model": "gemini-3.1-flash-lite",
                        "polisher_model": "gemini-3.1-flash-lite",
                        "chronicler_model": "gemini-3.1-flash-lite",
                    },
                },
                {
                    "id": "pro_high_fidelity",
                    "name": "Premium Quality (Gemini 3 Pro)",
                    "description": "Gemini 3.1 Pro for drafting & polishing, Gemma 4 for auditing",
                    "models": {
                        "model_name": "gemini-3.1-flash-lite",
                        "fallback_model": "gemini-3.5-flash-lite",
                        "extractor_model": "gemini-3.1-flash-lite",
                        "drafter_model": "gemini-3.1-pro",
                        "critic_model": "gemma-4-26b-a4b-it",
                        "polisher_model": "gemini-3.1-pro",
                        "chronicler_model": "gemma-4-26b-a4b-it",
                    },
                },
                {
                    "id": "gemma_reasoning",
                    "name": "Gemma Deep Reasoning Focus",
                    "description": "Gemma 4 31B for line-by-line critique and nuance detection",
                    "models": {
                        "model_name": "gemini-3.1-flash-lite",
                        "fallback_model": "gemini-3.5-flash-lite",
                        "extractor_model": "gemini-3.1-flash-lite",
                        "drafter_model": "gemini-3.5-flash-lite",
                        "critic_model": "gemma-4-31b-it",
                        "polisher_model": "gemini-3.5-flash-lite",
                        "chronicler_model": "gemma-4-26b-a4b-it",
                    },
                },
            ]

            model_catalog = [
                "gemini-3.1-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-3.1-pro",
                "gemma-4-26b-a4b-it",
                "gemma-4-31b-it",
            ]

            for preset in available_presets:
                preset["models"].setdefault("scraper_model", "gemini-3.1-flash-lite")
            revision = settings_revision(repo.config_file_path(), env)
            response.headers["ETag"] = f'"{revision}"'
            return redact_settings({
                "revision": revision,
                "effective_config": cfg.get_effective_config(env),
                "sources": _project_setting_sources(cfg, env, env_origins),
                "title": cfg.title,
                "genre": cfg.genre,
                "source_language": cfg.source_language,
                "target_language": cfg.target_language,
                "raw_dir": cfg.raw_dir,
                "translated_dir": cfg.output_dir,
                "output_dir": cfg.output_dir,
                "workspace_folders": [
                    {"raw_dir": raw, "output_dir": output, "chapter_count": count}
                    for raw, output, count in repo.discover_folders()
                ],
                "model_name": cfg.model_name or "",
                "fallback_model": cfg.fallback_model or "",
                "extractor_model": cfg.extractor_model or "",
                "drafter_model": cfg.drafter_model or "",
                "critic_model": cfg.critic_model or "",
                "polisher_model": cfg.polisher_model or "",
                "chronicler_model": cfg.chronicler_model or "",
                "scraper_model": cfg.scraper_model or "",
                "generation_settings": {
                    role: settings.model_dump(exclude_unset=True)
                    for role, settings in cfg.generation_settings.items()
                },
                "effective_generation_settings": effective_generation_settings,
                "effective_model_name": effective_primary,
                "effective_fallback_model": effective_fallback,
                "effective_extractor_model": effective_extractor,
                "effective_drafter_model": effective_drafter,
                "effective_critic_model": effective_critic,
                "effective_polisher_model": effective_polisher,
                "effective_chronicler_model": effective_chronicler,
                "effective_scraper_model": effective_scraper,
                "env_presets": env_presets,
                "available_presets": available_presets,
                "model_catalog": model_catalog,
                "max_review_loops": cfg.max_review_loops,
                "quality_threshold": cfg.quality_threshold,
                "chunk_threshold_lines": cfg.chunk_threshold_lines,
                "chunk_size_lines": cfg.target_chunk_lines,
                "target_chunk_lines": cfg.target_chunk_lines,
                "chunk_overlap_lines": cfg.chunk_overlap_lines,
                "enable_chunking": cfg.enable_chunking,
                "project_id": cfg.project_id,
                "created_at": cfg.created_at,
                "use_interactions_api": cfg.use_interactions_api,
                "auto_update_bible": cfg.auto_update_bible,
                "max_tpm": cfg.max_tpm,
                "max_rpm": cfg.max_rpm,
                "cross_folder_summaries": cfg.cross_folder_summaries,
                "safety_recursive_subdivision": cfg.safety_recursive_subdivision,
                "safety_subdivision_min_lines": cfg.safety_subdivision_min_lines,
                "safety_subdivision_max_depth": cfg.safety_subdivision_max_depth,
                "enable_rag": cfg.enable_rag,
                "rag_top_k": cfg.rag_top_k,
                "rag_embedding_model": cfg.rag_embedding_model or "",
                "enable_rag_reranker": cfg.enable_rag_reranker,
                "rag_reranker_model": cfg.rag_reranker_model or "",
                "filter_scene_characters": cfg.filter_scene_characters,
                "filter_extractor_entities": cfg.filter_extractor_entities,
                "enable_patch_polishing": cfg.enable_patch_polishing,
                "enable_post_polish_reconciliation": cfg.enable_post_polish_reconciliation,
                **{name: getattr(cfg, name) for name in ("enable_procedural_graph_learning", "procedural_learning_cadence", "procedural_learning_interval", "procedural_learning_min_failures", "procedural_refiner_model")},
                "config": cfg.model_dump(),
                "env": env_snap,
            }, env, credential_values(repo.root_dir))

    @app.put("/api/settings")
    async def update_settings(request: Request, response: Response, body: Dict[str, Any], project_path: Optional[str] = Query(None)) -> Dict[str, Any]:
        _require_local_settings_origin(request)
        repo = _resolve_repo(project_path)
        expected = _required_revision(request)
        from nousetsu.storage.settings_store import SettingsLockTimeout
        try:
            with repo.project_lock():
                cfg = repo.load_config()
                current_revision = settings_revision(repo.config_file_path(), resolve_env(repo.root_dir))
                if expected != current_revision:
                    raise HTTPException(status_code=412, detail="Settings changed; reload before saving.")
                src = {}
                if "config" in body:
                    if not isinstance(body["config"], dict):
                        raise HTTPException(status_code=422, detail=[{"loc": ["config"], "msg": "Expected an object"}])
                    src.update(body["config"])
                src.update({key: value for key, value in body.items() if key != "config"})
                aliases = {"translated_dir": "output_dir", "chunk_size_lines": "target_chunk_lines"}
                allowed = set(ProjectConfig.model_fields) - {"created_at"}
                unknown = set(src) - allowed - set(aliases)
                if unknown:
                    raise HTTPException(status_code=422, detail=[{"loc": [key], "msg": "Unsupported or read-only setting"} for key in sorted(unknown)])
                for alias, field in aliases.items():
                    if alias in src:
                        src[field] = src.pop(alias)
                for key, value in list(src.items()):
                    field = ProjectConfig.model_fields[key]
                    if isinstance(value, str):
                        src[key] = value.strip()
                        if not src[key] and field.default is None:
                            src[key] = None
                candidate = ProjectConfig.model_validate({**cfg.model_dump(), **src}, strict=True)
                candidate.get_effective_config(resolve_env(repo.root_dir))
                repo.save_settings(candidate)
                _invalidate_chapter_caches(str(repo.root_dir))
                result = await get_settings(response, project_path)
                return {"success": True, **result}
        except HTTPException:
            raise
        except ValidationError as error:
            raise HTTPException(status_code=422, detail=[{"loc": list(item["loc"]), "msg": item["msg"]} for item in error.errors(include_input=False, include_context=False, include_url=False)]) from None
        except ValueError:
            raise HTTPException(status_code=422, detail=[{"loc": ["settings"], "msg": "Invalid inherited setting; repair the corresponding default first"}]) from None
        except SettingsLockTimeout:
            raise HTTPException(status_code=503, detail="Settings are busy; try again.") from None
        except OSError:
            raise HTTPException(status_code=500, detail="Could not write project settings.") from None

    # ------------------------------------------------------------------------
    # 5.6 Logging & Diagnostics
    # ------------------------------------------------------------------------

    @app.post("/api/logs/frontend")
    async def post_frontend_logs(request: Request) -> Dict[str, Any]:
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {e}")

        items = []
        if isinstance(body, list):
            items = body
        elif isinstance(body, dict):
            if "logs" in body and isinstance(body["logs"], list):
                items = body["logs"]
            else:
                items = [body]

        for item in items:
            if isinstance(item, dict):
                append_frontend_log(item)

        return {"status": "ok", "count": len(items)}

    @app.get("/api/logs/info")
    async def get_logs_information() -> Dict[str, Any]:
        return get_logs_info()

    @app.post("/api/logs/open-folder")
    async def open_logs_dir() -> Dict[str, Any]:
        success = open_logs_folder()
        return {"success": success}

    # ------------------------------------------------------------------------
    # 6. Static File Serving & SPA Fallback
    # ------------------------------------------------------------------------

    if dist_path.exists() and dist_path.is_dir():
        # Mount assets directory
        assets_dir = dist_path / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str) -> Response:
            # Skip API paths
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API endpoint not found")

            # Try direct file in dist
            candidate = dist_path / full_path
            if candidate.is_file():
                return FileResponse(candidate)

            # Otherwise return index.html for client-side routing
            index_file = dist_path / "index.html"
            if index_file.is_file():
                return FileResponse(index_file)
            return JSONResponse({"message": "Frontend not built yet. Run npm run build in web/"})

    return app


# Module-level default app instance for Uvicorn
app = create_app()


class NousetsuWebHandler(http.server.SimpleHTTPRequestHandler):
    """Legacy HTTP handler serving web static assets and trace REST APIs for tests and simple scripts."""

    def __init__(self, *args: Any, dist_dir: Optional[Path] = None, **kwargs: Any) -> None:
        self.dist_dir = dist_dir or (Path(__file__).resolve().parent.parent.parent.parent / "web" / "dist")
        super().__init__(*args, directory=str(self.dist_dir), **kwargs)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _send_json(self, data: Any, status: int = 200) -> None:
        encoded = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(encoded)

    def do_OPTIONS(self) -> None:
        self.send_response(200)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query = urllib.parse.parse_qs(parsed_url.query)

        if path == "/api/active-project":
            registry = ProjectRegistry()
            active_p = registry.get_last_active_project() or NovelRepository().root_dir
            active_meta = _get_project_meta(active_p)
            active_meta["is_active"] = True

            all_paths = registry._load_data()
            projects = [active_meta]
            seen = {str(active_p.resolve())}

            for p_str in all_paths:
                p = Path(p_str)
                if p.exists() and (p / ".novel").exists() and str(p.resolve()) not in seen:
                    meta = _get_project_meta(p)
                    meta["is_active"] = (str(p.resolve()) == str(active_p.resolve()))
                    projects.append(meta)
                    seen.add(str(p.resolve()))

            self._send_json({
                "active_project": active_meta,
                "projects": projects,
            })
            return

        if path == "/api/sync-state":
            registry = ProjectRegistry()
            active_p = registry.get_last_active_project() or NovelRepository().root_dir
            meta = _get_project_meta(active_p)

            self._send_json({
                "active_project_path": meta["path"],
                "active_project_title": meta["title"],
                "traces_count": meta["trace_count"],
                "latest_trace_mtime": meta["latest_trace_mtime"],
            })
            return

        if path == "/api/token-analytics":
            proj_arg = query.get("project_path", [None])[0]
            folder_arg = query.get("folder", [None])[0]
            if proj_arg:
                target_p = Path(proj_arg).resolve()
            else:
                registry = ProjectRegistry()
                target_p = registry.get_last_active_project() or NovelRepository().root_dir

            if not target_p.exists() or not (target_p / ".novel").exists():
                self._send_json({"error": f"Invalid project path: {target_p}"}, status=400)
                return

            repo = NovelRepository(target_p)
            self._send_json(_project_token_analytics_response(repo, folder_arg))
            return

        if path == "/api/traces":
            proj_arg = query.get("project_path", [None])[0]
            chapter_arg = query.get("chapter", [None])[0]
            chapter_num = int(chapter_arg) if chapter_arg and chapter_arg.isdigit() else None
            folder_arg = query.get("folder", [None])[0]
            all_arg = query.get("all", ["false"])[0].lower() in ("true", "1")
            active_chapter_arg = query.get("active_chapter", [None])[0]
            active_chapter_num = int(active_chapter_arg) if active_chapter_arg and active_chapter_arg.isdigit() else None

            if proj_arg:
                target_p = Path(proj_arg).resolve()
            else:
                registry = ProjectRegistry()
                target_p = registry.get_last_active_project() or NovelRepository().root_dir

            if not target_p.exists():
                self._send_json({"error": f"Project directory not found: {target_p}"}, status=404)
                return

            meta = _get_project_meta(target_p)
            chapters = _load_project_traces(
                target_p,
                chapter_num_filter=chapter_num,
                folder_filter=folder_arg,
                include_all=all_arg,
                active_chapter=active_chapter_num,
            )

            self._send_json({
                "project_path": meta["path"],
                "project_title": meta["title"],
                "genre": meta["genre"],
                "chapters": chapters,
            })
            return

        if path == "/api/logs/info":
            self._send_json(get_logs_info())
            return

        clean_path = path.lstrip("/")
        candidate_file = self.dist_dir / clean_path

        if clean_path and candidate_file.exists() and candidate_file.is_file():
            super().do_GET()
            return

        index_file = self.dist_dir / "index.html"
        if index_file.exists():
            with open(index_file, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(content)
            return

        super().do_GET()

    def do_POST(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path

        if path == "/api/logs/frontend":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw_data = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw_data) if raw_data else {}
                items = []
                if isinstance(body, list):
                    items = body
                elif isinstance(body, dict):
                    if "logs" in body and isinstance(body["logs"], list):
                        items = body["logs"]
                    else:
                        items = [body]
                for item in items:
                    if isinstance(item, dict):
                        append_frontend_log(item)
                self._send_json({"status": "ok", "count": len(items)})
            except Exception as e:
                self._send_json({"error": str(e)}, status=400)
            return

        if path == "/api/logs/open-folder":
            success = open_logs_folder()
            self._send_json({"success": success})
            return

        if path == "/api/active-project":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body_bytes = self.rfile.read(length)
                payload = json.loads(body_bytes.decode("utf-8"))
                new_path_str = payload.get("project_path")

                if not new_path_str:
                    self._send_json({"error": "Missing 'project_path' parameter"}, status=400)
                    return

                new_path = Path(new_path_str).resolve()
                if not new_path.exists() or not (new_path / ".novel").exists():
                    self._send_json({"error": f"Invalid project path: {new_path}"}, status=400)
                    return

                registry = ProjectRegistry()
                registry.set_last_active_project(new_path)
                meta = _get_project_meta(new_path)
                meta["is_active"] = True

                self._send_json({
                    "success": True,
                    "active_project": meta,
                })
            except Exception as e:
                self._send_json({"error": f"Failed to switch project: {e}"}, status=500)
            return

        self._send_json({"error": f"Not found: {path}"}, status=404)

    def log_message(self, format: str, *args: Any) -> None:
        pass


def run_web_server(
    port: int = 5173,
    host: str = "127.0.0.1",
    open_browser: bool = False,
    dist_dir: Optional[Path] = None
) -> None:
    """Run the Nousetsu web server hosting the dashboard and trace sync API."""
    setup_backend_file_logging()
    server_app = create_app(dist_dir=dist_dir)
    url = f"http://{host}:{port}"

    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    logger.info("Starting Nousetsu Web Dashboard on %s", url)
    uvicorn.run(server_app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    run_web_server(port=5173, open_browser=True)
