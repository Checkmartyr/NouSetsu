"""LangGraph translation workflow wiring the multi-agent pipeline."""
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional
from langgraph.graph import END, StateGraph

logger = logging.getLogger(__name__)
from nousetsu.agents.chronicler import ChroniclerAgent
from nousetsu.agents.critic import CritiqueAgent
from nousetsu.agents.drafter import ContextAwareDrafterAgent
from nousetsu.agents.extractor import EntityExtractorAgent
from nousetsu.agents.llm import invoke_with_retry
from nousetsu.agents.polisher import PolishingAgent
from nousetsu.analysis.tracker import PromptTracker
from nousetsu.models.bible import ChapterSummary, NovelBible
from nousetsu.models.exceptions import BatchStoppedException
from nousetsu.models.metadata import PipelineStage, StageStatus, StepTokenUsage, TokenUsage
from nousetsu.models.state import TranslationState
from nousetsu.models.config import DEFAULT_MODEL, DEFAULT_FALLBACK_MODEL, DEFAULT_AGENT_MODELS, DEFAULT_RUNTIME_SETTINGS
from nousetsu.rag.models import DocumentType
from nousetsu.skills.registry import SkillRegistry
from nousetsu.utils.character_filter import filter_characters_for_scene
from nousetsu.utils.chunker import LineSemanticChunker
from nousetsu.utils.genre import detect_genre
from nousetsu.utils.image_preservation import ensure_images_preserved
from nousetsu.utils.language import detect_language, is_genuine_language_regression
from nousetsu.utils.rate_limiter import SlidingWindowRateLimiter, estimate_tokens



class NovelTranslationWorkflow:
    """Orchestrates document-level novel translation with LangGraph."""

    def __init__(
        self,
        model_name: Optional[str] = None,
        fallback_model: Optional[str] = None,
        extractor_model: Optional[str] = None,
        drafter_model: Optional[str] = None,
        critic_model: Optional[str] = None,
        polisher_model: Optional[str] = None,
        chronicler_model: Optional[str] = None,
        rate_limiter: Optional[SlidingWindowRateLimiter] = None,
        max_review_loops: int = 3,
        quality_threshold: float = DEFAULT_RUNTIME_SETTINGS["quality_threshold"],
        enable_chunking: bool = True,
        chunk_threshold_lines: int = 800,
        target_chunk_lines: int = 400,
        chunk_overlap_lines: int = 3,
        extractor_pg: Optional[Any] = None,
        drafter_pg: Optional[Any] = None,
        critic_pg: Optional[Any] = None,
        polisher_pg: Optional[Any] = None,
        chronicler_pg: Optional[Any] = None,
        safety_recursive_subdivision: bool = True,
        safety_subdivision_min_lines: int = 8,
        safety_subdivision_max_depth: int = 4,
        rag_engine: Optional[Any] = None,
        enable_rag: bool = False,
        rag_top_k: int = 2,
        rag_embedding_model: str = "text-multilingual-embedding-002",
        embedding_client: Optional[Any] = None,
        enable_rag_reranker: bool = True,
        rag_reranker_model: str = "gemini-3.5-flash-lite",
        reranker: Optional[Any] = None,
        traces_dir: Optional[Path] = None,
        prompt_tracker: Optional[PromptTracker] = None,
        enable_patch_polishing: bool = True,
        filter_extractor_entities: bool = True,
        enable_post_polish_reconciliation: bool = True,
        generation_settings: Optional[Dict[str, Dict[str, Any]]] = None,
        environ=None,
        filter_scene_characters: bool = True,
        cross_folder_summaries: bool = True,
    ):
        from nousetsu.utils.env import resolve_env
        self.environ = resolve_env() if environ is None else environ
        self.filter_scene_characters = filter_scene_characters
        self.cross_folder_summaries = cross_folder_summaries
        self.traces_dir = traces_dir
        self.prompt_tracker = prompt_tracker
        self.enable_patch_polishing = enable_patch_polishing
        self.filter_extractor_entities = filter_extractor_entities
        self.enable_post_polish_reconciliation = enable_post_polish_reconciliation
        self.generation_settings = generation_settings or {}
        effective_model = model_name or self.environ.get("NOVEL_MODEL") or self.environ.get("DEFAULT_MODEL") or DEFAULT_MODEL
        self.model_name = effective_model
        is_mock = effective_model.startswith("mock") or effective_model.startswith("test")
        default_agent = effective_model if is_mock else None

        self.fallback_model = fallback_model or default_agent or self.environ.get("NOVEL_FALLBACK_MODEL") or DEFAULT_FALLBACK_MODEL
        self.extractor_model = extractor_model or default_agent or self.environ.get("NOVEL_EXTRACTOR_MODEL") or DEFAULT_AGENT_MODELS["extractor"]
        self.drafter_model = drafter_model or default_agent or self.environ.get("NOVEL_DRAFTER_MODEL") or DEFAULT_AGENT_MODELS["drafter"]
        self.critic_model = critic_model or default_agent or self.environ.get("NOVEL_CRITIC_MODEL") or DEFAULT_AGENT_MODELS["critic"]
        self.polisher_model = polisher_model or default_agent or self.environ.get("NOVEL_POLISHER_MODEL") or DEFAULT_AGENT_MODELS["polisher"]
        self.chronicler_model = chronicler_model or default_agent or self.environ.get("NOVEL_CHRONICLER_MODEL") or DEFAULT_AGENT_MODELS["chronicler"]

        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter()
        self.max_review_loops = max_review_loops
        self.quality_threshold = quality_threshold
        self.enable_chunking = enable_chunking
        self.safety_recursive_subdivision = safety_recursive_subdivision
        self.safety_subdivision_min_lines = safety_subdivision_min_lines
        self.safety_subdivision_max_depth = safety_subdivision_max_depth
        self.chunker = (
            LineSemanticChunker(
                threshold_lines=chunk_threshold_lines,
                target_chunk_lines=target_chunk_lines,
                overlap_lines=chunk_overlap_lines
            )
            if enable_chunking
            else None
        )
        self.current_stage: PipelineStage = PipelineStage.NONE
        self.extractor = EntityExtractorAgent(
            model_name=self.extractor_model,
            environ=self.environ,
            filter_scene_characters=self.filter_scene_characters,
            chunk_overlap_lines=chunk_overlap_lines,
            fallback_model=self.fallback_model,
            procedural_graph=extractor_pg,
            chunker=self.chunker,
            enable_recursive_subdivision=self.safety_recursive_subdivision,
            subdivision_min_lines=self.safety_subdivision_min_lines,
            subdivision_max_depth=self.safety_subdivision_max_depth,
            enable_entity_filtering=self.filter_extractor_entities,
            **self.generation_settings.get("extractor", {}),
        )
        self.drafter = ContextAwareDrafterAgent(
            model_name=self.drafter_model,
            environ=self.environ,
            filter_scene_characters=self.filter_scene_characters,
            chunk_overlap_lines=chunk_overlap_lines,
            fallback_model=self.fallback_model,
            procedural_graph=drafter_pg,
            enable_recursive_subdivision=self.safety_recursive_subdivision,
            subdivision_min_lines=self.safety_subdivision_min_lines,
            subdivision_max_depth=self.safety_subdivision_max_depth,
            **self.generation_settings.get("drafter", {}),
        )
        self.critic = CritiqueAgent(
            model_name=self.critic_model,
            environ=self.environ,
            filter_scene_characters=self.filter_scene_characters,
            chunk_overlap_lines=chunk_overlap_lines,
            fallback_model=self.fallback_model,
            procedural_graph=critic_pg,
            chunker=self.chunker,
            enable_recursive_subdivision=self.safety_recursive_subdivision,
            subdivision_min_lines=self.safety_subdivision_min_lines,
            subdivision_max_depth=self.safety_subdivision_max_depth,
            **self.generation_settings.get("critic", {}),
        )
        self.polisher = PolishingAgent(
            model_name=self.polisher_model,
            environ=self.environ,
            filter_scene_characters=self.filter_scene_characters,
            chunk_overlap_lines=chunk_overlap_lines,
            fallback_model=self.fallback_model,
            procedural_graph=polisher_pg,
            enable_recursive_subdivision=self.safety_recursive_subdivision,
            subdivision_min_lines=self.safety_subdivision_min_lines,
            subdivision_max_depth=self.safety_subdivision_max_depth,
            **self.generation_settings.get("polisher", {}),
        )
        self.drafter.polisher = self.polisher
        self.chronicler = ChroniclerAgent(
            model_name=self.chronicler_model,
            environ=self.environ,
            filter_scene_characters=self.filter_scene_characters,
            chunk_overlap_lines=chunk_overlap_lines,
            fallback_model=self.fallback_model,
            procedural_graph=chronicler_pg,
            **self.generation_settings.get("chronicler", {}),
        )
        self.rag_engine = rag_engine
        self.enable_rag = enable_rag
        self.rag_top_k = rag_top_k
        self.rag_embedding_model = rag_embedding_model
        self.enable_rag_reranker = enable_rag_reranker
        if self.enable_rag and embedding_client is None and self.rag_engine is not None:
            from nousetsu.rag.embeddings import EmbeddingClient
            emb_model = "mock-embedding" if is_mock else rag_embedding_model
            self.embedding_client = EmbeddingClient(model_name=emb_model, environ=self.environ)
        else:
            self.embedding_client = embedding_client

        if self.enable_rag and self.enable_rag_reranker and reranker is None and self.rag_engine is not None:
            from nousetsu.rag.reranker import get_reranker
            rerank_model = "mock-reranker" if is_mock else rag_reranker_model
            self.reranker = get_reranker(model_name=rerank_model, is_mock=is_mock, environ=self.environ)
        else:
            self.reranker = reranker

        self.stage_callback: Optional[Callable[[PipelineStage, str, float], None]] = None
        self.stop_event: Optional[threading.Event] = None
        self.last_state: Optional[TranslationState] = None
        self.graph = self._build_graph()

    def _notify(self, stage: PipelineStage, msg: str, percent: float) -> None:
        if self.stage_callback:
            try:
                self.stage_callback(stage, msg, percent)
            except Exception:
                pass

    def update_procedural_graph(self, agent_name: str, procedural_graph: Any) -> bool:
        """Hot-reload an evolved procedural graph into the corresponding agent."""
        agent_map = {
            "extractor": self.extractor,
            "drafter": self.drafter,
            "critic": self.critic,
            "polisher": self.polisher,
            "chronicler": self.chronicler,
        }
        target = agent_map.get(agent_name.lower())
        if target is not None:
            target.procedural_graph = procedural_graph
            return True
        return False


    def _build_graph(self):
        builder = StateGraph(TranslationState)

        builder.add_node("extract", self._extract_step)
        builder.add_node("draft", self._draft_step)
        builder.add_node("critique", self._critique_step)
        builder.add_node("polish", self._polish_step)
        builder.add_node("chronicle", self._chronicle_step)

        builder.set_entry_point("extract")
        builder.add_edge("extract", "draft")
        builder.add_edge("draft", "critique")
        builder.add_conditional_edges(
            "critique",
            self._route_after_critique,
            {
                "polish": "polish",
                "chronicle": "chronicle"
            }
        )
        builder.add_conditional_edges(
            "polish",
            self._route_after_polish,
            {
                "critique": "critique",
                "chronicle": "chronicle"
            }
        )
        builder.add_edge("chronicle", END)

        return builder.compile()

    def _route_after_critique(self, state: TranslationState) -> str:
        # Pass 1: only raw draft was critiqued; must polish into literary prose
        if state.review_iteration <= 1 or not state.polished_text:
            return "polish"

        # Pass 2+: check quality threshold, safety bypass, or loop exhaustion
        has_lang_regression = any("LANGUAGE REGRESSION" in str(w) for w in state.quality_audit.warnings)
        if has_lang_regression:
            check_text = state.polished_text or state.draft_text
            if not is_genuine_language_regression(
                check_text,
                state.novel_bible.source_language,
                state.novel_bible.target_language
            ):
                logger.warning("Critic emitted LANGUAGE REGRESSION warning, but programmatic check verified target language! Ignoring hallucinated regression flag.")
                has_lang_regression = False

        is_safety_bypassed = any("Sensitive scene safety block bypassed during critique" in str(w) for w in state.quality_audit.warnings)
        passed_threshold = (
            (
                (state.quality_audit.fidelity_score >= state.quality_threshold
                 and state.quality_audit.style_score >= state.quality_threshold)
                or (is_safety_bypassed and state.quality_audit.passed)
            )
            and state.quality_audit.passed
            and not has_lang_regression
        )
        reached_max = state.review_iteration > state.max_review_loops
        if passed_threshold or reached_max:
            return "chronicle"
        return "polish"

    def _route_after_polish(self, state: TranslationState) -> str:
        if state.max_review_loops <= 1:
            return "chronicle"
        if state.review_iteration > state.max_review_loops:
            return "chronicle"
        return "critique"

    def _check_stop(self, state: TranslationState, stage: PipelineStage) -> None:
        self.last_state = state
        self.current_stage = stage
        if self.stop_event and self.stop_event.is_set():
            raise BatchStoppedException(f"Translation stopped by user before {stage.value} stage.")

    def _extract_step(self, state: TranslationState) -> Dict[str, Any]:
        self._check_stop(state, PipelineStage.EXTRACTION)
        self.current_stage = PipelineStage.EXTRACTION
        step_start = time.time()

        ext_skills = [
            s.name for s in SkillRegistry.get_instance().get_active_skills(
                agent="extractor",
                source_lang=state.novel_bible.source_language,
                genre=state.genre
            )
        ]
        skills_suffix = f" [Skills: {', '.join(ext_skills)}]" if ext_skills else ""
        self._notify(PipelineStage.EXTRACTION, f"Extracting novel entities & terminology{skills_suffix}...", 15.0)

        # If already extracted in checkpoint, skip re-extracting
        if state.extracted_terms or state.extracted_characters:
            return {
                "current_stage": PipelineStage.EXTRACTION,
                "active_glossary": state.novel_bible.glossary + state.extracted_terms,
                "active_characters": state.novel_bible.characters + state.extracted_characters
            }

        state.novel_bible.genre = state.genre

        source_chunks = None
        if self.chunker and self.chunker.should_chunk(state.source_text):
            source_chunks = self.chunker.split_lines(state.source_text)
            self._notify(
                PipelineStage.EXTRACTION,
                f"Divided chapter into {len(source_chunks)} line chunks for entity extraction...",
                15.0
            )

        if source_chunks and len(source_chunks) > 1:
            est_extract = estimate_tokens(source_chunks[0].content[:12000]) + 600
        else:
            est_extract = estimate_tokens(state.source_text[:12000]) + 600

        new_chars, new_terms, active_terms = invoke_with_retry(
            self.extractor.extract,
            source_text=state.source_text,
            bible=state.novel_bible,
            genre=state.genre,
            chunks=source_chunks,
            notify_callback=lambda msg: self._notify(PipelineStage.EXTRACTION, msg, 15.0),
            rate_limiter=self.rate_limiter,
            estimated_tokens=est_extract,
            stop_event=self.stop_event,
            prompt_tracker=self.prompt_tracker,
            enable_entity_filtering=self.filter_extractor_entities
        )

        all_chars = list(state.novel_bible.characters) + new_chars
        all_glossary = list(state.novel_bible.glossary) + new_terms

        extract_duration = round(time.time() - step_start, 2)
        chunk_count = len(source_chunks) if source_chunks else 1
        extract_usage = getattr(self.extractor, "last_usage", TokenUsage())
        extract_record = StepTokenUsage(
            stage=PipelineStage.EXTRACTION,
            step_name="Extraction",
            iteration=1,
            model=getattr(self.extractor, "last_model_used", self.extractor_model),
            chunk_count=chunk_count,
            duration_seconds=extract_duration,
            usage=extract_usage
        )
        updated_token_records = list(state.step_token_records) + [extract_record]

        updated_skills = dict(state.active_skills)
        updated_skills["extraction"] = ext_skills

        ext_safety_used = getattr(self.extractor, "safety_fallbacks_used", 0)
        total_safety_used = state.safety_fallbacks_used + ext_safety_used
        self.extractor.safety_fallbacks_used = 0

        ext_subdivisions = getattr(self.extractor, "subdivisions_count", 0)
        total_subdivisions = state.subdivisions_count + ext_subdivisions
        self.extractor.subdivisions_count = 0

        return {
            "current_stage": PipelineStage.EXTRACTION,
            "active_characters": all_chars,
            "active_glossary": all_glossary,
            "extracted_characters": new_chars,
            "extracted_terms": new_terms,
            "active_terms_in_chapter": active_terms,
            "active_skills": updated_skills,
            "step_token_records": updated_token_records,
            "safety_fallbacks_used": total_safety_used,
            "subdivisions_count": total_subdivisions
        }

    def _get_allowed_folders(self, bible: NovelBible, current_folder: Optional[str]) -> Optional[List[str]]:
        """Return list of historical and current volume folders up to current_folder in chronological order."""
        if not current_folder:
            return None
        if hasattr(bible, "get_all_folders"):
            order = bible.get_all_folders()
            if order:
                if current_folder not in order:
                    from natsort import natsorted
                    order = natsorted(list(set(order) | {current_folder}))
                if current_folder in order:
                    idx = order.index(current_folder)
                    return order[:idx + 1]
        return [current_folder]

    def _draft_step(self, state: TranslationState) -> Dict[str, Any]:
        self._check_stop(state, PipelineStage.DRAFTING)
        self.current_stage = PipelineStage.DRAFTING
        step_start = time.time()

        dft_skills = [
            s.name for s in SkillRegistry.get_instance().get_active_skills(
                agent="drafter",
                source_lang=state.novel_bible.source_language,
                genre=state.genre
            )
        ]
        skills_suffix = f" [Skills: {', '.join(dft_skills)}]" if dft_skills else ""
        self._notify(PipelineStage.DRAFTING, f"Drafting novelistic translation{skills_suffix}...", 35.0)

        # If draft already exists in checkpoint, retain it
        if state.draft_text:
            return {"current_stage": PipelineStage.DRAFTING}

        state.novel_bible.genre = state.genre

        source_chunks = None
        if self.chunker and self.chunker.should_chunk(state.source_text):
            source_chunks = self.chunker.split_lines(state.source_text)
            self._notify(
                PipelineStage.DRAFTING,
                f"Divided chapter into {len(source_chunks)} line chunks (target: {self.chunker.target_chunk_lines} lines/chunk)...",
                35.0
            )

        if source_chunks and len(source_chunks) > 1:
            est_draft = int(estimate_tokens(source_chunks[0].content) * 1.5) + 1500
        else:
            est_draft = int(estimate_tokens(state.source_text) * 1.5) + 2000

        current_folder = state.folder or (Path(state.source_file).parent.name if state.source_file else None)
        cross_folder = self.cross_folder_summaries
        if hasattr(state.novel_bible, "get_rolling_context"):
            active_summaries = state.novel_bible.get_rolling_context(
                folder=current_folder,
                current_chapter_num=state.chapter_num,
                limit=3,
                cross_folder=cross_folder
            )
        elif hasattr(state.novel_bible, "get_summaries_for_folder"):
            active_summaries = state.novel_bible.get_summaries_for_folder(current_folder)
        else:
            active_summaries = state.novel_bible.summaries

        rag_hits = []
        if self.enable_rag and self.rag_engine:
            try:
                allowed_folders = self._get_allowed_folders(state.novel_bible, current_folder)
                query_text = self._build_drafter_rag_query(state)

                query_vec = None
                if self.embedding_client and self.embedding_client.is_available:
                    query_vec = self.embedding_client.embed_text(query_text)

                rag_hits = self.rag_engine.hybrid_search(
                    query=query_text,
                    query_vector=query_vec,
                    limit=self.rag_top_k,
                    current_folder=current_folder,
                    allowed_folders=allowed_folders,
                    max_chapter_num=state.chapter_num,
                    excluded_doc_types=[DocumentType.CHARACTER, DocumentType.GLOSSARY],
                    reranker=self.reranker if self.enable_rag_reranker else None,
                    enable_rerank=self.enable_rag_reranker
                )
                if rag_hits:
                    self._notify(PipelineStage.DRAFTING, f"Retrieved {len(rag_hits)} episodic lore entries via Hybrid RAG + Cross-Encoder...", 32.0)
            except Exception as e:
                logger.warning(f"RAG retrieval failed: {e}")
                rag_hits = []

        draft = invoke_with_retry(
            self.drafter.draft,
            source_text=state.source_text,
            bible=state.novel_bible,
            active_characters=state.active_characters,
            active_glossary=state.active_glossary,
            rolling_summaries=active_summaries,
            genre=state.genre,
            chunks=source_chunks,
            notify_callback=lambda msg: self._notify(PipelineStage.DRAFTING, msg, 35.0),
            rate_limiter=self.rate_limiter,
            estimated_tokens=est_draft,
            stop_event=self.stop_event,
            rag_results=rag_hits,
            prompt_tracker=self.prompt_tracker
        )

        draft = ensure_images_preserved(state.source_text, draft)

        draft_duration = round(time.time() - step_start, 2)
        chunk_count = len(source_chunks) if source_chunks else 1
        draft_usage = getattr(self.drafter, "last_usage", TokenUsage())
        draft_record = StepTokenUsage(
            stage=PipelineStage.DRAFTING,
            step_name="Drafting",
            iteration=1,
            model=getattr(self.drafter, "last_model_used", self.drafter_model),
            chunk_count=chunk_count,
            duration_seconds=draft_duration,
            usage=draft_usage
        )
        updated_token_records = list(state.step_token_records) + [draft_record]

        updated_skills = dict(state.active_skills)
        updated_skills["drafting"] = dft_skills

        drafter_safety_used = getattr(self.drafter, "safety_fallbacks_used", 0)
        total_safety_used = state.safety_fallbacks_used + drafter_safety_used
        self.drafter.safety_fallbacks_used = 0

        drafter_subdivisions = getattr(self.drafter, "subdivisions_count", 0)
        total_subdivisions = state.subdivisions_count + drafter_subdivisions
        self.drafter.subdivisions_count = 0

        return {
            "current_stage": PipelineStage.DRAFTING,
            "draft_text": draft,
            "rag_retrieved_lore": rag_hits,
            "active_skills": updated_skills,
            "step_token_records": updated_token_records,
            "safety_fallbacks_used": total_safety_used,
            "subdivisions_count": total_subdivisions,
            "subdivided_blocks": list(getattr(self.drafter, "last_subdivided_blocks", []))
        }

    def _critique_step(self, state: TranslationState) -> Dict[str, Any]:
        self._check_stop(state, PipelineStage.CRITIQUE)
        self.current_stage = PipelineStage.CRITIQUE
        step_start = time.time()

        crt_skills = [
            s.name for s in SkillRegistry.get_instance().get_active_skills(
                agent="critic",
                source_lang=state.novel_bible.source_language,
                genre=state.genre
            )
        ]
        skills_suffix = f" [Skills: {', '.join(crt_skills)}]" if crt_skills else ""

        is_initial_draft = (state.review_iteration == 1 and not state.polished_text)
        current_iter = state.review_iteration if is_initial_draft else state.review_iteration + 1
        display_iter = min(current_iter, state.max_review_loops)

        if is_initial_draft:
            self._notify(
                PipelineStage.CRITIQUE,
                f"Auditing fidelity, tone, and glossary adherence (Pass {display_iter}/{state.max_review_loops}){skills_suffix}...",
                60.0
            )
            # If critique notes already exist from paused checkpoint, retain
            if state.critique_notes and state.quality_audit.fidelity_score > 0:
                return {
                    "current_stage": PipelineStage.CRITIQUE,
                    "review_iteration": current_iter,
                    "quality_audit": state.quality_audit,
                    "best_audit": state.best_audit or state.quality_audit,
                    "critique_notes": state.critique_notes
                }
            text_to_audit = state.draft_text
        else:
            self._notify(
                PipelineStage.CRITIQUE,
                f"Re-auditing polished translation (Pass {display_iter}/{state.max_review_loops}){skills_suffix}...",
                60.0
            )
            text_to_audit = state.polished_text

        critique_chunks = None
        if self.chunker and hasattr(self.critic, "_build_paired_chunks"):
            if self.chunker.should_chunk(state.source_text) or self.chunker.should_chunk(text_to_audit):
                critique_chunks = self.critic._build_paired_chunks(state.source_text, text_to_audit)
                if critique_chunks and len(critique_chunks) > 1:
                    self._notify(
                        PipelineStage.CRITIQUE,
                        f"Divided chapter into {len(critique_chunks)} chunks for critique auditing (Pass {display_iter}/{state.max_review_loops})...",
                        60.0
                    )

        state.novel_bible.genre = state.genre
        if critique_chunks and len(critique_chunks) > 1:
            est_critique = estimate_tokens(critique_chunks[0].content) * 2 + 500
        else:
            est_critique = estimate_tokens(state.source_text) + estimate_tokens(text_to_audit) + 500

        crit_rag_hits = []
        if self.enable_rag and self.rag_engine:
            if is_initial_draft:
                try:
                    current_folder = state.folder or (Path(state.source_file).parent.name if state.source_file else None)
                    allowed_folders = self._get_allowed_folders(state.novel_bible, current_folder)
                    query_text = self._build_critique_rag_query(state, text_to_audit)
                    query_vec = None
                    if self.embedding_client and self.embedding_client.is_available:
                        query_vec = self.embedding_client.embed_text(query_text)
                    crit_rag_hits = self.rag_engine.hybrid_search(
                        query=query_text,
                        query_vector=query_vec,
                        limit=2,
                        current_folder=current_folder,
                        allowed_folders=allowed_folders,
                        max_chapter_num=state.chapter_num,
                        reranker=self.reranker if self.enable_rag_reranker else None,
                        enable_rerank=self.enable_rag_reranker
                    )
                    if crit_rag_hits:
                        self._notify(PipelineStage.CRITIQUE, f"Retrieved {len(crit_rag_hits)} canonical TM references for audit...", 58.0)
                except Exception as e:
                    logger.warning(f"RAG retrieval for critique failed: {e}")
                    crit_rag_hits = state.rag_retrieved_lore[:2] if state.rag_retrieved_lore else []
            else:
                crit_rag_hits = state.rag_retrieved_lore[:2] if state.rag_retrieved_lore else []

        audit, notes = invoke_with_retry(
            self.critic.evaluate,
            source_text=state.source_text,
            draft_text=text_to_audit,
            bible=state.novel_bible,
            active_characters=state.active_characters,
            active_glossary=state.active_glossary,
            chunks=critique_chunks,
            rag_context=crit_rag_hits,
            notify_callback=lambda msg: self._notify(PipelineStage.CRITIQUE, msg, 60.0),
            rate_limiter=self.rate_limiter,
            estimated_tokens=est_critique,
            stop_event=self.stop_event,
            prompt_tracker=self.prompt_tracker,
            iteration=current_iter,
            subdivided_blocks=state.subdivided_blocks
        )

        # Best-candidate regression guard
        current_score = (audit.fidelity_score + audit.style_score) / 2.0
        best_audit = state.best_audit
        best_text = state.best_polished_text

        is_source_lang = False
        if state.novel_bible.target_language.lower() != state.novel_bible.source_language.lower():
            if is_genuine_language_regression(text_to_audit, state.novel_bible.source_language, state.novel_bible.target_language):
                is_source_lang = True
            elif any("LANGUAGE REGRESSION" in str(w) for w in audit.warnings):
                logger.warning("Critic emitted LANGUAGE REGRESSION warning, but programmatic check verified target language. Discarding false regression penalty.")
                audit.warnings = [w for w in audit.warnings if "LANGUAGE REGRESSION" not in str(w)]
                if audit.fidelity_score <= 2.0:
                    audit.fidelity_score = 8.5
                    audit.style_score = 8.5
                    audit.passed = True
                    current_score = 8.5

        from nousetsu.utils.diff_patcher import is_patch_format
        is_corrupt_audit = False
        if (
            is_patch_format(text_to_audit)
            or "<<<<<<<" in text_to_audit
            or ">>>>>>>" in text_to_audit
            or (len(state.draft_text) > 300 and len(text_to_audit) < len(state.draft_text) * 0.4)
        ):
            is_corrupt_audit = True
            logger.error("Critique audited corrupted or patch-leaking text! Rejecting from best candidate selection.")
            if "CRITICAL ERROR: Audited text contains diff patch markers or severe truncation." not in audit.warnings:
                audit.warnings.append("CRITICAL ERROR: Audited text contains diff patch markers or severe truncation.")

        if not is_source_lang and not is_corrupt_audit:
            if is_initial_draft:
                best_audit = audit
                best_text = state.best_polished_text or ""
            else:
                if best_audit is None:
                    best_audit = audit
                    best_text = text_to_audit
                else:
                    prev_best_score = (best_audit.fidelity_score + best_audit.style_score) / 2.0
                    if current_score >= prev_best_score:
                        best_audit = audit
                        best_text = text_to_audit

        critique_duration = round(time.time() - step_start, 2)
        chunk_count = len(critique_chunks) if critique_chunks else 1
        critique_usage = getattr(self.critic, "last_usage", TokenUsage())
        critique_record = StepTokenUsage(
            stage=PipelineStage.CRITIQUE,
            step_name=f"Critique (Pass {display_iter})",
            iteration=current_iter,
            model=getattr(self.critic, "last_model_used", self.critic_model),
            chunk_count=chunk_count,
            duration_seconds=critique_duration,
            usage=critique_usage
        )
        updated_token_records = list(state.step_token_records) + [critique_record]

        crt_safety_used = getattr(self.critic, "safety_fallbacks_used", 0)
        total_safety_used = state.safety_fallbacks_used + crt_safety_used
        self.critic.safety_fallbacks_used = 0

        crt_subdivisions = getattr(self.critic, "subdivisions_count", 0)
        total_subdivisions = state.subdivisions_count + crt_subdivisions
        self.critic.subdivisions_count = 0

        if total_safety_used > 0:
            fallback_warn = f"⚠️ Sensitive scene safety block triggered fallback for {total_safety_used} chunk(s)."
            if fallback_warn not in audit.warnings:
                audit.warnings.append(fallback_warn)

        updated_skills = dict(state.active_skills)
        updated_skills["critique"] = crt_skills

        return {
            "current_stage": PipelineStage.CRITIQUE,
            "quality_audit": audit,
            "critique_notes": notes,
            "review_iteration": current_iter,
            "best_audit": best_audit,
            "best_polished_text": best_text,
            "active_skills": updated_skills,
            "step_token_records": updated_token_records,
            "safety_fallbacks_used": total_safety_used,
            "subdivisions_count": total_subdivisions
        }

    def _polish_step(self, state: TranslationState) -> Dict[str, Any]:
        self._check_stop(state, PipelineStage.POLISHING)
        self.current_stage = PipelineStage.POLISHING
        step_start = time.time()

        pol_skills = [
            s.name for s in SkillRegistry.get_instance().get_active_skills(
                agent="polisher",
                source_lang=state.novel_bible.source_language,
                genre=state.genre
            )
        ]
        skills_suffix = f" [Skills: {', '.join(pol_skills)}]" if pol_skills else ""

        is_initial_draft = (state.review_iteration <= 1)
        display_iter = min(state.review_iteration, state.max_review_loops)
        self._notify(
            PipelineStage.POLISHING,
            f"Polishing prose cadence (Pass {display_iter}/{state.max_review_loops}){skills_suffix}...",
            80.0
        )

        # Check checkpoint resume for pass 1 if paused or failed previously
        if is_initial_draft and (state.polished_text or state.best_polished_text):
            p_text = state.best_polished_text or state.polished_text
            return {
                "current_stage": PipelineStage.POLISHING,
                "polished_text": p_text,
                "best_polished_text": p_text
            }

        base_text = state.draft_text if is_initial_draft else (state.polished_text or state.best_polished_text or state.draft_text)

        # Sanity check: if base_text is in source language while draft_text is in target language, revert to draft_text
        if state.novel_bible.target_language.lower() != state.novel_bible.source_language.lower():
            if (
                detect_language(base_text) == state.novel_bible.source_language
                and detect_language(state.draft_text) != state.novel_bible.source_language
            ):
                base_text = state.draft_text

        state.novel_bible.genre = state.genre

        draft_chunks = None
        if self.chunker:
            source_content_lines = [l for l in state.source_text.splitlines() if l.strip()]
            base_content_lines = [l for l in base_text.splitlines() if l.strip()]
            is_condensed = state.novel_bible.target_language.lower() in ["thai", "th"]
            condensed_threshold = max(25, self.chunker.threshold_lines // 2) if is_condensed else self.chunker.threshold_lines

            should_chunk_polish = (
                len(source_content_lines) > self.chunker.threshold_lines
                or len(base_content_lines) > self.chunker.threshold_lines
                or (is_condensed and len(base_content_lines) > condensed_threshold)
            )

            if should_chunk_polish:
                if len(base_content_lines) > self.chunker.threshold_lines:
                    draft_chunks = self.chunker.split_lines(base_text)
                elif is_condensed and len(base_content_lines) > condensed_threshold:
                    condensed_chunker = LineSemanticChunker(
                        threshold_lines=condensed_threshold,
                        target_chunk_lines=max(20, self.chunker.target_chunk_lines // 2),
                        overlap_lines=self.chunker.overlap_lines
                    )
                    draft_chunks = condensed_chunker.split_lines(base_text)
                elif len(source_content_lines) > self.chunker.threshold_lines and len(base_content_lines) >= 10:
                    src_chunks = self.chunker.split_lines(state.source_text)
                    num_src = max(2, len(src_chunks))
                    target_lines_prop = max(8, len(base_content_lines) // num_src)
                    prop_chunker = LineSemanticChunker(
                        threshold_lines=target_lines_prop,
                        target_chunk_lines=target_lines_prop,
                        overlap_lines=self.chunker.overlap_lines
                    )
                    draft_chunks = prop_chunker.split_lines(base_text)

                if draft_chunks and len(draft_chunks) > 1:
                    raw_src_lines = state.source_text.splitlines(keepends=True)
                    total_src_lines = len(raw_src_lines)
                    num_chunks = len(draft_chunks)

                    for idx, d_chunk in enumerate(draft_chunks):
                        src_start = max(0, int(idx / num_chunks * total_src_lines) - 2)
                        src_end = min(total_src_lines, int((idx + 1) / num_chunks * total_src_lines) + 2)
                        d_chunk.source_content = "".join(raw_src_lines[src_start:src_end])

                    self._notify(
                        PipelineStage.POLISHING,
                        f"Divided draft into {len(draft_chunks)} line chunks for paced polishing (Pass {display_iter}/{state.max_review_loops})...",
                        80.0
                    )

        if draft_chunks and len(draft_chunks) > 1:
            est_polish = estimate_tokens(draft_chunks[0].content) * 2 + 1000
        else:
            est_polish = estimate_tokens(base_text) * 2 + 1000

        can_use_patch = False
        if self.enable_patch_polishing and not is_initial_draft and state.quality_audit:
            has_lang_reg = any("LANGUAGE REGRESSION" in str(w) for w in state.quality_audit.warnings)
            if state.quality_audit.fidelity_score >= 8.0 and not has_lang_reg:
                can_use_patch = True

        polished = invoke_with_retry(
            self.polisher.polish,
            draft_text=base_text,
            critique_notes=state.critique_notes,
            active_glossary=state.active_glossary,
            active_characters=state.active_characters,
            bible=state.novel_bible,
            genre=state.genre,
            source_text=state.source_text,
            draft_chunks=draft_chunks,
            notify_callback=lambda msg: self._notify(PipelineStage.POLISHING, msg, 80.0),
            rate_limiter=self.rate_limiter,
            estimated_tokens=est_polish,
            stop_event=self.stop_event,
            prompt_tracker=self.prompt_tracker,
            iteration=display_iter,
            use_patch=can_use_patch,
            subdivided_blocks=state.subdivided_blocks
        )

        # Severe Truncation & Diff Marker Leak Guard:
        from nousetsu.utils.diff_patcher import is_patch_format
        if (
            is_patch_format(polished)
            or "<<<<<<<" in polished
            or ">>>>>>>" in polished
            or (len(base_text) > 300 and len(polished) < len(base_text) * 0.4)
        ):
            logger.error(
                f"Polisher output failed sanity checks (patch markers or severe truncation: "
                f"{len(polished)} vs {len(base_text)} chars). Reverting to base draft text."
            )
            polished = base_text

        # Language regression guard on polished output:
        # If output reverted to source language while target is distinct, retain target language draft
        if state.novel_bible.target_language.lower() != state.novel_bible.source_language.lower():
            det_pol = detect_language(polished)
            if det_pol and det_pol.lower() == state.novel_bible.source_language.lower():
                self._notify(
                    PipelineStage.POLISHING,
                    f"Warning: Polisher returned {state.novel_bible.source_language}; retaining {state.novel_bible.target_language} draft.",
                    80.0
                )
                polished = state.draft_text

        polished = ensure_images_preserved(base_text, polished)
        polished = ensure_images_preserved(state.source_text, polished)

        best_text = polished if is_initial_draft else (state.best_polished_text or polished)

        polish_duration = round(time.time() - step_start, 2)
        chunk_count = len(draft_chunks) if draft_chunks else 1
        polish_usage = getattr(self.polisher, "last_usage", TokenUsage())
        polish_record = StepTokenUsage(
            stage=PipelineStage.POLISHING,
            step_name=f"Polishing (Pass {display_iter})",
            iteration=display_iter,
            model=getattr(self.polisher, "last_model_used", self.polisher_model),
            chunk_count=chunk_count,
            duration_seconds=polish_duration,
            usage=polish_usage
        )
        updated_token_records = list(state.step_token_records) + [polish_record]

        updated_skills = dict(state.active_skills)
        updated_skills["polishing"] = pol_skills

        pol_safety_used = getattr(self.polisher, "safety_fallbacks_used", 0)
        total_safety_used = state.safety_fallbacks_used + pol_safety_used
        self.polisher.safety_fallbacks_used = 0

        pol_subdivisions = getattr(self.polisher, "subdivisions_count", 0)
        total_subdivisions = state.subdivisions_count + pol_subdivisions
        self.polisher.subdivisions_count = 0

        new_blocks = list(getattr(self.polisher, "last_subdivided_blocks", [])) or state.subdivided_blocks

        return {
            "current_stage": PipelineStage.POLISHING,
            "polished_text": polished,
            "best_polished_text": best_text,
            "active_skills": updated_skills,
            "step_token_records": updated_token_records,
            "safety_fallbacks_used": total_safety_used,
            "subdivisions_count": total_subdivisions,
            "subdivided_blocks": new_blocks
        }

    def _chronicle_step(self, state: TranslationState) -> Dict[str, Any]:
        self._check_stop(state, PipelineStage.CHRONICLING)
        self.current_stage = PipelineStage.CHRONICLING
        step_start = time.time()

        chr_skills = [
            s.name for s in SkillRegistry.get_instance().get_active_skills(
                agent="chronicler",
                source_lang=state.novel_bible.source_language,
                genre=state.genre
            )
        ]
        skills_suffix = f" [Skills: {', '.join(chr_skills)}]" if chr_skills else ""
        self._notify(PipelineStage.CHRONICLING, f"Updating narrative lore, summaries, and checkpoint{skills_suffix}...", 95.0)

        final_text = state.best_polished_text or state.polished_text or state.draft_text

        # Absolute guard against corrupted or patch-leaking final text
        from nousetsu.utils.diff_patcher import is_patch_format
        if (
            is_patch_format(final_text)
            or "<<<<<<<" in final_text
            or ">>>>>>>" in final_text
            or (len(state.draft_text) > 300 and len(final_text) < len(state.draft_text) * 0.4)
        ):
            logger.error("Final text contains diff patch markers or severe truncation! Forcing fallback to draft text.")
            final_text = state.draft_text

        # Ensure final_text is not in source language if draft_text is in target language
        if (
            state.novel_bible.target_language.lower() != state.novel_bible.source_language.lower()
            and detect_language(final_text) == state.novel_bible.source_language
            and detect_language(state.draft_text) != state.novel_bible.source_language
        ):
            final_text = state.draft_text

        final_text = ensure_images_preserved(state.source_text, final_text)

        final_audit = state.best_audit or state.quality_audit

        chr_rag_hits = []
        if self.enable_rag and self.rag_engine:
            try:
                current_folder = state.folder or (Path(state.source_file).parent.name if state.source_file else None)
                allowed_folders = self._get_allowed_folders(state.novel_bible, current_folder)
                chr_query = self._build_chronicler_rag_query(state, final_text)
                chr_vec = None
                if self.embedding_client and self.embedding_client.is_available:
                    chr_vec = self.embedding_client.embed_text(chr_query)
                chr_rag_hits = self.rag_engine.hybrid_search(
                    query=chr_query,
                    query_vector=chr_vec,
                    limit=3,
                    current_folder=current_folder,
                    allowed_folders=allowed_folders,
                    max_chapter_num=state.chapter_num,
                    reranker=self.reranker if self.enable_rag_reranker else None,
                    enable_rerank=self.enable_rag_reranker
                )
                if chr_rag_hits:
                    self._notify(PipelineStage.CHRONICLING, f"Retrieved {len(chr_rag_hits)} prior lore entries for chronicler continuity...", 96.0)
            except Exception as e:
                logger.warning(f"RAG retrieval for chronicler failed: {e}")
                chr_rag_hits = []

        est_chronicle = min(estimate_tokens(final_text), 12000) + 600
        summary = invoke_with_retry(
            self.chronicler.chronicle,
            chapter_num=state.chapter_num,
            chapter_title=f"Chapter {state.chapter_num}",
            translated_text=final_text,
            source_text=state.source_text,
            genre=state.genre,
            source_lang=state.novel_bible.source_language,
            target_lang=state.novel_bible.target_language,
            bible=state.novel_bible,
            rag_context=chr_rag_hits,
            notify_callback=lambda msg: self._notify(PipelineStage.CHRONICLING, msg, 95.0),
            rate_limiter=self.rate_limiter,
            estimated_tokens=est_chronicle,
            stop_event=self.stop_event,
            prompt_tracker=self.prompt_tracker,
            active_characters=state.active_characters,
            extracted_characters=state.extracted_characters if self.enable_post_polish_reconciliation else [],
            extracted_terms=state.extracted_terms if self.enable_post_polish_reconciliation else []
        )

        current_folder = state.folder or (Path(state.source_file).parent.name if state.source_file else None)
        if summary and current_folder and not getattr(summary, "folder", None):
            summary.folder = current_folder

        reconciled_chars = summary.reconciled_characters if (summary and summary.reconciled_characters) else []
        reconciled_terms = summary.reconciled_terms if (summary and summary.reconciled_terms) else []
        reconciliation_completed = bool(
            self.enable_post_polish_reconciliation
            and summary is not None
            and getattr(summary, "reconciliation_completed", False)
        )

        chronicle_duration = round(time.time() - step_start, 2)
        chronicle_usage = getattr(self.chronicler, "last_usage", TokenUsage())
        chronicle_record = StepTokenUsage(
            stage=PipelineStage.CHRONICLING,
            step_name="Chronicling",
            iteration=1,
            model=getattr(self.chronicler, "last_model_used", self.chronicler_model),
            duration_seconds=chronicle_duration,
            usage=chronicle_usage
        )
        all_token_records = list(state.step_token_records) + [chronicle_record]
        total_duration = round(sum(r.duration_seconds for r in all_token_records), 2)

        chr_safety_used = getattr(self.chronicler, "safety_fallbacks_used", 0)
        total_safety_used = state.safety_fallbacks_used + chr_safety_used
        self.chronicler.safety_fallbacks_used = 0

        chr_subdivisions = getattr(self.chronicler, "subdivisions_count", 0)
        total_subdivisions = state.subdivisions_count + chr_subdivisions
        self.chronicler.subdivisions_count = 0

        if total_safety_used > 0:
            fallback_warn = f"⚠️ Sensitive scene safety block triggered fallback for {total_safety_used} chunk(s)."
            if fallback_warn not in final_audit.warnings:
                final_audit.warnings.append(fallback_warn)

        trace_file_path = None
        prompt_trace_count = 0
        if self.prompt_tracker:
            doc = self.prompt_tracker.finalize()
            trace_file_path = str(self.prompt_tracker.json_path)
            prompt_trace_count = len(doc.traces)

        metadata = self.chronicler.assemble_metadata(
            chapter_id=state.chapter_id,
            chapter_num=state.chapter_num,
            source_file=state.source_file,
            source_sha256=state.source_sha256,
            output_file=state.output_file,
            source_text=state.source_text,
            final_text=final_text,
            model_name=self.model_name,
            duration_seconds=total_duration if total_duration > 0 else 1.0,
            quality_audit=final_audit,
            active_characters=state.active_characters,
            active_glossary=state.active_glossary,
            draft_text=state.draft_text,
            critique_notes=state.critique_notes,
            polished_text=final_text,
            status=StageStatus.COMPLETED,
            step_usage=all_token_records,
            safety_fallbacks_used=total_safety_used,
            subdivisions_count=total_subdivisions,
            extracted_characters=state.extracted_characters,
            extracted_terms=state.extracted_terms,
            reconciled_characters=reconciled_chars,
            reconciled_terms=reconciled_terms,
            trace_file=trace_file_path,
            prompt_trace_count=prompt_trace_count,
            subdivided_blocks=state.subdivided_blocks
        )

        updated_skills = dict(state.active_skills)
        updated_skills["chronicling"] = chr_skills

        if self.enable_rag and self.rag_engine and summary:
            try:
                self._index_chapter_into_rag(
                    chapter_num=state.chapter_num,
                    folder=current_folder,
                    title=f"Chapter {state.chapter_num}",
                    summary=summary,
                    final_text=final_text,
                    state=state,
                    reconciled_characters=reconciled_chars,
                    reconciled_terms=reconciled_terms,
                )
            except Exception as e:
                logger.warning(f"RAG auto-indexing failed for chapter {state.chapter_num}: {e}")

        return {
            "current_stage": PipelineStage.CHRONICLING,
            "polished_text": final_text,
            "quality_audit": final_audit,
            "new_chapter_summary": summary,
            "metadata": metadata,
            "active_skills": updated_skills,
            "step_token_records": all_token_records,
            "safety_fallbacks_used": total_safety_used,
            "subdivisions_count": total_subdivisions,
            "prompt_traces": self.prompt_tracker.traces if self.prompt_tracker else [],
            "reconciled_characters": reconciled_chars,
            "reconciled_terms": reconciled_terms,
            "reconciliation_completed": reconciliation_completed
        }

    def _build_drafter_rag_query(self, state: TranslationState) -> str:
        """Construct targeted bilingual query for Drafter episodic lore and TM consistency."""
        scene_chars = filter_characters_for_scene(state.active_characters, source_text=state.source_text) if self.filter_scene_characters else state.active_characters
        char_tokens = []
        for c in scene_chars[:4]:
            char_tokens.append(c.name)
            if c.aliases:
                char_tokens.append(c.aliases[0])

        # Bilingual term tokens: pair target English with source CJK for dual-branch matching
        term_tokens = []
        for t in (state.extracted_terms or [])[:5]:
            if t.target and t.source:
                term_tokens.append(f"{t.target} {t.source}")
            elif t.target:
                term_tokens.append(t.target)
            elif t.source:
                term_tokens.append(t.source)

        content_lines = [l.strip() for l in state.source_text.splitlines() if l.strip()]
        setting_cue = content_lines[0][:60] if content_lines else ""

        parts = []
        if char_tokens:
            parts.append(" ".join(char_tokens))
        if term_tokens:
            parts.append(" ".join(term_tokens))
        if setting_cue:
            parts.append(setting_cue)

        query = " ".join(parts).strip()
        return query[:250] if query else f"Chapter {state.chapter_num} episodic lore"

    def _build_critique_rag_query(self, state: TranslationState, text_to_audit: Optional[str] = None) -> str:
        """Construct targeted query for CritiqueAgent translation memory (TM) and register audit."""
        char_tokens = [c.name for c in (state.active_characters or [])[:3]]

        term_tokens = []
        for t in (state.extracted_terms or [])[:4]:
            if t.target and t.source:
                term_tokens.append(f"{t.target} {t.source}")
            elif t.target:
                term_tokens.append(t.target)
            elif t.source:
                term_tokens.append(t.source)

        parts = []
        if char_tokens:
            parts.append(" ".join(char_tokens))
        if term_tokens:
            parts.append(" ".join(term_tokens))

        query = " ".join(parts).strip()
        return query[:250] if query else f"Chapter {state.chapter_num} terminology canon"

    def _build_chronicler_rag_query(self, state: TranslationState, final_text: str) -> str:
        """Construct continuity and outcome-focused query for ChroniclerAgent story arc auditing."""
        scene_chars = filter_characters_for_scene(
            state.active_characters,
            source_text=state.source_text,
            target_text=final_text
        ) if self.filter_scene_characters else state.active_characters
        char_names = " ".join([c.name for c in scene_chars[:4]])

        # Extract chapter resolution/climax from the final lines of the chapter
        non_empty_lines = [l.strip() for l in final_text.splitlines() if l.strip()]
        ending_lines = " ".join(non_empty_lines[-2:]) if non_empty_lines else ""

        parts = [p for p in [char_names, ending_lines] if p]
        query = " ".join(parts).strip()
        return query[:250] if query else f"Chapter {state.chapter_num} story arc events"

    def _index_chapter_into_rag(
        self,
        chapter_num: int,
        folder: Optional[str],
        title: str,
        summary: ChapterSummary,
        final_text: str,
        state: Optional[TranslationState] = None,
        reconciled_characters: Optional[List[Any]] = None,
        reconciled_terms: Optional[List[Any]] = None,
    ) -> None:
        """Index completed chapter summary and scene chunks into HybridSearchEngine."""
        if not self.rag_engine:
            return
        from nousetsu.rag.models import DocumentType, LoreDocument

        folder_clean = folder or "default"
        docs: List[LoreDocument] = []

        # Build bilingual entity alignment tags using scene-present characters and reconciled terms
        entity_tags = []
        meta: Dict[str, Any] = {}
        if state is not None:
            candidate_chars = list(reconciled_characters or []) + list(getattr(state, "active_characters", []) or [])
            present_chars = filter_characters_for_scene(
                characters=candidate_chars,
                source_text=getattr(state, "source_text", ""),
                target_text=final_text,
                fallback_on_empty=True,
                max_characters=12,
            )
            effective_terms = list(reconciled_terms) if reconciled_terms else list(getattr(state, "extracted_terms", []) or [])
            for c in present_chars[:12]:
                alias_str = f" ({', '.join(c.aliases[:3])})" if getattr(c, "aliases", None) else ""
                entity_tags.append(f"{c.name}{alias_str}")
            for t in effective_terms[:12]:
                if getattr(t, "source", None) and getattr(t, "target", None):
                    entity_tags.append(f"{t.source}:{t.target}")
            meta["characters"] = [c.name for c in present_chars[:12]]
            meta["terms"] = {
                t.source: t.target
                for t in effective_terms[:12]
                if getattr(t, "source", None) and getattr(t, "target", None)
            }

        # 1. Index Chapter Summary
        summary_content = f"Synopsis: {summary.synopsis}\nKey Events: {'; '.join(summary.key_events)}"
        if summary.character_state_changes:
            summary_content += f"\nCharacter Shifts: {'; '.join(summary.character_state_changes)}"
        if entity_tags:
            summary_content += f"\nEntities: {' | '.join(entity_tags)}"

        docs.append(LoreDocument(
            doc_id=f"summary:{folder_clean}:{chapter_num:04d}",
            doc_type=DocumentType.SUMMARY,
            chapter_num=chapter_num,
            folder=folder,
            title=title,
            content=summary_content,
            metadata=meta
        ))

        # 2. Index Scene Chunks (~20 lines per chunk)
        lines = [l.strip() for l in final_text.splitlines() if l.strip()]
        chunk_size = 20
        chunk_idx = 1
        for i in range(0, len(lines), chunk_size):
            chunk_slice = lines[i:i + chunk_size]
            if not chunk_slice:
                continue
            chunk_content = "\n".join(chunk_slice)
            docs.append(LoreDocument(
                doc_id=f"chunk:{folder_clean}:{chapter_num:04d}:{chunk_idx:03d}",
                doc_type=DocumentType.CHUNK,
                chapter_num=chapter_num,
                folder=folder,
                title=f"{title} (Part {chunk_idx})",
                content=chunk_content,
                metadata=meta
            ))
            chunk_idx += 1

        embeddings = None
        if self.embedding_client and self.embedding_client.is_available:
            try:
                embeddings = self.embedding_client.embed_documents([d.content for d in docs])
            except Exception as e:
                logger.warning(f"Embedding generation failed during chapter indexing: {e}")
                embeddings = None

        self.rag_engine.index_documents(docs, embeddings)

    def run(
        self,
        initial_state: TranslationState,
        stage_callback: Optional[Callable[[PipelineStage, str, float], None]] = None,
        stop_event: Optional[threading.Event] = None
    ) -> TranslationState:
        """Run workflow graph to completion with optional stage callback and stop event."""
        if stage_callback:
            self.stage_callback = stage_callback
        self.stop_event = stop_event
        self.current_stage = PipelineStage.NONE

        # Setup PromptTracker
        folder = initial_state.folder
        if not folder and initial_state.source_file:
            folder = Path(initial_state.source_file).parent.name

        traces_dir = self.traces_dir or Path(".novel/traces")
        self.prompt_tracker = PromptTracker(
            traces_dir=traces_dir,
            chapter_id=initial_state.chapter_id,
            chapter_num=initial_state.chapter_num,
            folder=folder
        )

        for agent_inst in [self.extractor, self.drafter, self.critic, self.polisher, self.chronicler]:
            if hasattr(agent_inst, "safety_fallbacks_used"):
                agent_inst.safety_fallbacks_used = 0
            if hasattr(agent_inst, "subdivisions_count"):
                agent_inst.subdivisions_count = 0
            if hasattr(agent_inst, "prompt_tracker"):
                agent_inst.prompt_tracker = self.prompt_tracker

        # Auto-resolve genre if general or unspecified
        if not initial_state.genre or initial_state.genre == "general":
            if getattr(initial_state.novel_bible, "genre", None) and initial_state.novel_bible.genre != "general":
                initial_state.genre = initial_state.novel_bible.genre
            else:
                detected_genre = detect_genre(initial_state.source_text)
                if detected_genre != "general":
                    initial_state.genre = detected_genre

        if initial_state.max_review_loops == 3 and self.max_review_loops != 3:
            initial_state.max_review_loops = self.max_review_loops
        if initial_state.quality_threshold == DEFAULT_RUNTIME_SETTINGS["quality_threshold"] and self.quality_threshold != DEFAULT_RUNTIME_SETTINGS["quality_threshold"]:
            initial_state.quality_threshold = self.quality_threshold

        self.last_state = initial_state
        start_time = time.time()
        final_state_dict = self.graph.invoke(initial_state)
        result = TranslationState.model_validate(final_state_dict)
        self.last_state = result
        if self.prompt_tracker:
            result.prompt_traces = self.prompt_tracker.traces
            if result.metadata:
                result.metadata.trace_file = str(self.prompt_tracker.json_path)
                result.metadata.prompt_trace_count = len(self.prompt_tracker.traces)
        if result.metadata:
            result.metadata.stats.duration_seconds = round(time.time() - start_time, 2)
        self._notify(PipelineStage.CHRONICLING, "Chapter translation completed!", 100.0)
        return result
