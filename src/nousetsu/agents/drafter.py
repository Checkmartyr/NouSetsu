"""Context-aware novelistic translation drafter agent."""
import logging
import os
import time
from typing import Any, Callable, List, Optional
from langchain_core.messages import HumanMessage, SystemMessage
from nousetsu.agents.llm import extract_text_from_message, extract_usage_from_message, get_llm
from nousetsu.graph.procedural import ProceduralGraph, get_default_drafter_graph
from nousetsu.models.bible import CharacterProfile, ChapterSummary, GlossaryItem, NovelBible
from nousetsu.models.config import DEFAULT_AGENT_MODELS, resolve_agent_generation_settings
from nousetsu.models.metadata import SubdividedBlock, TokenUsage
from nousetsu.models.trace import PipelineStage
from nousetsu.prompts.character_formatter import format_character_roster
from nousetsu.prompts.templates import DRAFTING_SYSTEM_PROMPT
from nousetsu.skills.registry import SkillRegistry
from nousetsu.utils.character_filter import filter_characters_for_scene
from nousetsu.utils.formatting import clamp_sentence_boundary
from nousetsu.utils.glossary_filter import filter_glossary_for_scene
from nousetsu.utils.image_preservation import ensure_images_preserved
from nousetsu.utils.translation_fallback import (
    bisect_text,
    can_subdivide_text,
    is_safety_block_exception,
    translate_via_google,
)

logger = logging.getLogger(__name__)


class ContextAwareDrafterAgent:
    """Produces initial novelistic translation draft with character voice and zero-anaphora context via Procedural Graph."""

    def __init__(
        self,
        model_name: str = DEFAULT_AGENT_MODELS["drafter"],
        fallback_model: Optional[str] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        temperature: Optional[float] = None,
        polisher: Optional[Any] = None,
        enable_recursive_subdivision: bool = True,
        subdivision_min_lines: int = 8,
        subdivision_max_depth: int = 4,
        thinking_level: Optional[str] = None,
        thinking_budget: Optional[int] = None,
        use_interactions_api: Optional[bool] = None,
        environ=None,
        filter_scene_characters: bool = True,
        chunk_overlap_lines: int = 3,
    ):
        from nousetsu.utils.env import resolve_env
        self.environ = resolve_env() if environ is None else environ
        self.filter_scene_characters = filter_scene_characters
        self.chunk_overlap_lines = chunk_overlap_lines
        self.model_name = model_name
        self.fallback_model = fallback_model
        generation = resolve_agent_generation_settings("drafter", environ=self.environ)

        self.llm = get_llm(
            model_name=model_name,
            environ=self.environ,
            fallback_model=fallback_model,
            temperature=temperature if temperature is not None else generation["temperature"],
            use_interactions=(use_interactions_api if use_interactions_api is not None else generation["use_interactions_api"]),
            thinking_level=thinking_level if thinking_level is not None else generation["thinking_level"],
            thinking_budget=thinking_budget if thinking_budget is not None else generation["thinking_budget"],
        )
        self.last_usage: TokenUsage = TokenUsage()
        self.procedural_graph = procedural_graph or get_default_drafter_graph()
        self.polisher = polisher
        self.safety_fallbacks_used: int = 0
        self.enable_recursive_subdivision: bool = enable_recursive_subdivision
        self.subdivision_min_lines: int = subdivision_min_lines
        self.subdivision_max_depth: int = subdivision_max_depth
        self.subdivisions_count: int = 0
        self.last_subdivided_blocks: List[SubdividedBlock] = []
        self.prompt_tracker: Optional[Any] = None

    @property
    def last_model_used(self) -> str:
        if hasattr(self.llm, "last_model_used") and self.llm.last_model_used:
            return self.llm.last_model_used
        return self.model_name

    @staticmethod
    def format_summaries(
        rolling_summaries: List[ChapterSummary],
        limit: int = 3,
        bible: Optional[NovelBible] = None,
        rag_results: Optional[List[Any]] = None
    ) -> str:
        """Format 4-tier narrative context (Macro Whole Story > Meso Story Arc > Micro Situation > Episodic RAG Lore)."""
        selected = rolling_summaries[-limit:] if limit else rolling_summaries
        micro_lines = []
        for s in selected:
            loc = f"[{s.folder}] " if getattr(s, "folder", None) else ""
            line = f"{loc}Chapter {s.chapter_num} ({s.title}): {s.synopsis}"
            if getattr(s, "character_state_changes", None):
                line += f"\n  * Character Shifts / Lingering Status: {'; '.join(s.character_state_changes)}"
            micro_lines.append(line)
        micro_str = "\n".join(micro_lines) if micro_lines else "This is the first chapter."

        sections = ["### 3. Immediate Preceding Situation (Micro):", micro_str]

        arc = getattr(bible, "active_arc", None) if bible else None
        if arc and (arc.title or arc.synopsis or arc.core_conflict):
            arc_lines = [f"### 2. Active Story Arc (Meso - Arc {arc.arc_num}: '{arc.title or 'Ongoing Arc'}'):"]
            if arc.core_conflict:
                arc_lines.append(f"- Central Conflict: {arc.core_conflict}")
            if arc.synopsis:
                arc_lines.append(f"- Arc Progress: {arc.synopsis}")
            if arc.key_milestones:
                arc_lines.append(f"- Milestones: {', '.join(arc.key_milestones)}")
            sections = ["\n".join(arc_lines)] + sections

        story = getattr(bible, "whole_story_summary", "") if bible else ""
        if story:
            sections = [f"### 1. Global Story Progression (Macro):\n{story}"] + sections

        if rag_results:
            lore_lines = ["### 4. Relevant Historical Lore & Past Canon (Episodic Hybrid RAG):"]
            for r in rag_results:
                loc = f"[{r.folder}] " if getattr(r, "folder", None) else ""
                ch_str = f"Chapter {r.chapter_num}" if getattr(r, "chapter_num", None) else "Lore Entry"
                t_str = f" ({r.title})" if getattr(r, "title", None) else ""
                reason = getattr(r, "relevance_reason", None) or getattr(r, "metadata", {}).get("reason")
                reason_str = f" [Context: {reason}]" if reason else ""
                content_snip = getattr(r, "content", str(r)).strip()
                lore_lines.append(f"- {loc}{ch_str}{t_str}{reason_str}: {clamp_sentence_boundary(content_snip, 350)}")
            sections.append("\n".join(lore_lines))

        if not bible and not rag_results:
            return micro_str

        return "## HIERARCHICAL NARRATIVE CONTEXT:\n" + "\n\n".join(sections)

    def _get_polisher(self) -> Any:
        if self.polisher is not None:
            return self.polisher
        from nousetsu.agents.polisher import PolishingAgent
        self.polisher = PolishingAgent(
            model_name=self.model_name,
            fallback_model=self.fallback_model
        )
        return self.polisher

    def _handle_safety_fallback(
        self,
        source_chunk_text: str,
        bible: NovelBible,
        active_glossary: List[GlossaryItem],
        genre: Optional[str] = None,
        polisher: Optional[Any] = None,
        **kwargs: Any
    ) -> str:
        """Translate blocked sensitive chunk using Google Translate fallback and attempt literary polish."""
        self.safety_fallbacks_used += 1
        logger.warning("⚠️ Drafter encountered safety block on chunk - falling back to Google Translate and PolishingAgent polishing.")
        gt_text = translate_via_google(
            text=source_chunk_text,
            source_lang=bible.source_language,
            target_lang=bible.target_language
        )
        if not gt_text or not gt_text.strip():
            return gt_text

        active_pol = polisher or self._get_polisher()
        tracker = kwargs.get("prompt_tracker") or getattr(self, "prompt_tracker", None)
        if tracker and hasattr(active_pol, "prompt_tracker"):
            setattr(active_pol, "prompt_tracker", tracker)
        try:
            polished = active_pol.polish(
                draft_text=gt_text,
                critique_notes="Preserve clarity, natural cadence, and smooth literary flow.",
                active_glossary=active_glossary,
                bible=bible,
                genre=genre,
                source_text=None,
                prompt_tracker=tracker
            )
            chosen = polished if (polished and polished.strip()) else gt_text
            return ensure_images_preserved(source_chunk_text, chosen)
        except Exception as pe:
            if is_safety_block_exception(pe):
                logger.warning("⚠️ Polisher also blocked on sensitive chunk - retaining raw Google Translate output.")
            else:
                logger.warning(f"⚠️ Polisher failed on fallback chunk ({pe}) - retaining raw Google Translate output.")
            return ensure_images_preserved(source_chunk_text, gt_text)

    def draft(
        self,
        source_text: str,
        bible: NovelBible,
        active_characters: List[CharacterProfile],
        active_glossary: List[GlossaryItem],
        rolling_summaries: List[ChapterSummary],
        genre: Optional[str] = None,
        chunks: Optional[List[Any]] = None,
        notify_callback: Optional[Any] = None,
        rate_limiter: Optional[Any] = None,
        stop_event: Optional[Any] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        polisher: Optional[Any] = None,
        **kwargs: Any
    ) -> str:
        if chunks and len(chunks) > 1:
            return self.draft_chunked(
                chunks=chunks,
                bible=bible,
                active_characters=active_characters,
                active_glossary=active_glossary,
                rolling_summaries=rolling_summaries,
                genre=genre,
                notify_callback=notify_callback,
                rate_limiter=rate_limiter,
                stop_event=stop_event,
                procedural_graph=procedural_graph,
                polisher=polisher,
                **kwargs
            )

        self.last_usage = TokenUsage()
        self.last_subdivided_blocks = []
        drafted = self._draft_with_recursive_subdivision(
            chunk_text=source_text,
            preceding_context="",
            bible=bible,
            active_characters=active_characters,
            active_glossary=active_glossary,
            rolling_summaries=rolling_summaries,
            genre=genre,
            chunk_idx=1,
            total_chunks=1,
            depth=0,
            procedural_graph=procedural_graph,
            polisher=polisher,
            **kwargs
        )
        return ensure_images_preserved(source_text, drafted)

    def draft_chunked(
        self,
        chunks: List[Any],
        bible: NovelBible,
        active_characters: List[CharacterProfile],
        active_glossary: List[GlossaryItem],
        rolling_summaries: List[ChapterSummary],
        genre: Optional[str] = None,
        notify_callback: Optional[Any] = None,
        rate_limiter: Optional[Any] = None,
        stop_event: Optional[Any] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        polisher: Optional[Any] = None,
        **kwargs: Any
    ) -> str:
        """Drafts novel chunks sequentially with sliding translation context for pronoun/voice continuity."""
        from nousetsu.utils.rate_limiter import estimate_tokens

        self.last_subdivided_blocks = []
        drafted_parts = []
        prev_draft_tail = ""
        total_usage = TokenUsage()

        for chunk in chunks:
            if stop_event and stop_event.is_set():
                from nousetsu.models.exceptions import BatchStoppedException
                raise BatchStoppedException("Drafting cancelled by user request.")

            chunk_idx = getattr(chunk, "chunk_index", 1)
            total_chunks = getattr(chunk, "total_chunks", len(chunks))
            start_line = getattr(chunk, "start_line", 1)
            end_line = getattr(chunk, "end_line", 1)
            chunk_content = getattr(chunk, "content", str(chunk))

            if notify_callback:
                try:
                    notify_callback(f"Drafting chunk {chunk_idx}/{total_chunks} (lines {start_line}-{end_line})...")
                except Exception:
                    pass

            # Acquire rate-limiter capacity for this specific chunk (typically ~3k-4k tokens)
            if rate_limiter:
                est_chunk_tokens = int(estimate_tokens(chunk_content) * 1.5) + 1500
                rate_limiter.acquire(
                    estimated_tokens=est_chunk_tokens,
                    stop_event=stop_event,
                    notify_callback=notify_callback
                )

            chunk_draft = self._draft_single_chunk(
                chunk_text=chunk_content,
                preceding_context=prev_draft_tail,
                bible=bible,
                active_characters=active_characters,
                active_glossary=active_glossary,
                rolling_summaries=rolling_summaries,
                genre=genre,
                chunk_idx=chunk_idx,
                total_chunks=total_chunks,
                procedural_graph=procedural_graph,
                polisher=polisher,
                **kwargs
            )
            drafted_parts.append(chunk_draft)
            total_usage = total_usage.add(self.last_usage)

            # Record actual usage if rate limiter supports it
            if rate_limiter and hasattr(rate_limiter, "record_usage") and self.last_usage.total_tokens > 0:
                rate_limiter.record_usage(self.last_usage.total_tokens)

            # Extract last 3 non-empty lines of draft for next chunk's sliding context
            lines = [l.strip() for l in chunk_draft.splitlines() if l.strip()]
            prev_draft_tail = "\n".join(lines[-self.chunk_overlap_lines:] if self.chunk_overlap_lines else []) if lines else ""

        self.last_usage = total_usage
        return "\n\n".join(drafted_parts)

    def _invoke_llm_draft(
        self,
        chunk_text: str,
        preceding_context: str,
        bible: NovelBible,
        active_characters: List[CharacterProfile],
        active_glossary: List[GlossaryItem],
        rolling_summaries: List[ChapterSummary],
        genre: Optional[str] = None,
        chunk_idx: int = 1,
        total_chunks: int = 1,
        procedural_graph: Optional[ProceduralGraph] = None,
        **kwargs: Any
    ) -> str:
        # Filter character cards to those relevant to this specific scene/chunk to prevent prompt bloat
        eval_characters = filter_characters_for_scene(
            characters=active_characters,
            source_text=chunk_text,
            target_text=preceding_context,
            max_characters=15
        ) if self.filter_scene_characters else active_characters
        chars_str = format_character_roster(
            characters=eval_characters,
            context_characters=eval_characters,
            agent_role="drafter",
        )

        eval_glossary = filter_glossary_for_scene(
            glossary=active_glossary,
            source_text=chunk_text,
            fallback_on_empty=True,
            max_fallback=15
        )

        gloss_str = "\n".join([
            f"- '{g.source}' -> '{g.target}' ({g.category})"
            for g in eval_glossary
        ]) or "No specific glossary terms."

        rag_results = kwargs.get("rag_results")
        summaries_str = self.format_summaries(rolling_summaries, limit=3, bible=bible, rag_results=rag_results)

        custom_rules_str = "\n".join([f"   - {r}" for r in bible.style_guide.custom_rules])

        resolved_genre = genre or getattr(bible, "genre", "general")
        skills_text = SkillRegistry.get_instance().build_prompt_section(
            agent="drafter",
            source_lang=bible.source_language,
            genre=resolved_genre
        )
        skills_section = f"\n{skills_text}\n" if skills_text else ""

        # Procedural Graph guidance (Lu et al., arXiv:2609.09153v1)
        active_pg = procedural_graph or self.procedural_graph
        active_node = "Scene_Init" if chunk_idx == 1 else "Boundary_Continuity"
        guidance_text = active_pg.to_compact_guidance(active_node, max_hops=1) if active_pg else ""
        procedural_section = f"\n{guidance_text}\n" if guidance_text else ""

        sys_msg = DRAFTING_SYSTEM_PROMPT.format(
            source_lang=bible.source_language,
            target_lang=bible.target_language,
            reading_level=bible.style_guide.target_reading_level,
            tense=bible.style_guide.tense,
            pov=bible.style_guide.pov,
            honorific_mode=bible.style_guide.honorific_mode,
            custom_rules=custom_rules_str,
            rolling_summaries=summaries_str,
            characters=chars_str,
            glossary=gloss_str,
            skills_section=skills_section,
            procedural_guidance=procedural_section
        )

        user_parts = []
        if preceding_context and preceding_context.strip():
            user_parts.append(
                f"### Preceding Scene Context ({bible.target_language} - Read-Only for narrative flow & pronoun continuity):\n"
                f"{preceding_context.strip()}\n"
                f"(CRITICAL: DO NOT re-translate or repeat the above preceding context. Resume translating immediately from the lines below.)"
            )

        chunk_header = f"### Fictional Novel Excerpt to Translate (Chunk {chunk_idx} of {total_chunks}):\n\n" if total_chunks > 1 else "Translate this fictional novel excerpt into literary prose:\n\n"
        user_parts.append(f"{chunk_header}{chunk_text}")
        user_content = "\n\n".join(user_parts)

        tracker = kwargs.get("prompt_tracker") or getattr(self, "prompt_tracker", None)
        depth = kwargs.get("depth", 0)
        t0 = time.time()
        try:
            response = self.llm.invoke([
                SystemMessage(content=sys_msg),
                HumanMessage(content=user_content)
            ])
            duration = time.time() - t0
            usage = extract_usage_from_message(response)
            self.last_usage = self.last_usage.add(usage)
            raw_text = extract_text_from_message(response.content)
            if tracker:
                trace_meta: dict[str, Any] = {"preceding_context_len": len(preceding_context)}
                if rag_results:
                    trace_meta["rag_hits"] = [
                        {
                            "doc_id": getattr(r, "doc_id", ""),
                            "title": getattr(r, "title", ""),
                            "folder": getattr(r, "folder", None),
                            "chapter_num": getattr(r, "chapter_num", None),
                            "doc_type": getattr(r, "doc_type", "").value if hasattr(getattr(r, "doc_type", None), "value") else str(getattr(r, "doc_type", "")),
                            "sparse_score": getattr(r, "sparse_score", None),
                            "dense_score": getattr(r, "dense_score", None),
                            "rrf_score": getattr(r, "rrf_score", None),
                            "rerank_score": getattr(r, "rerank_score", None),
                            "relevance_reason": getattr(r, "relevance_reason", None),
                        }
                        for r in rag_results
                    ]
                tracker.record(
                    stage=PipelineStage.DRAFTING,
                    agent="drafter",
                    system_prompt=sys_msg,
                    user_prompt=user_content,
                    raw_output=raw_text,
                    parsed_output=None,
                    model=getattr(self, "last_model_used", self.model_name),
                    token_usage=usage,
                    duration_seconds=duration,
                    chunk_index=chunk_idx,
                    total_chunks=total_chunks,
                    depth=depth,
                    metadata=trace_meta
                )
            return raw_text
        except Exception as e:
            duration = time.time() - t0
            if tracker:
                tracker.record_error(
                    stage=PipelineStage.DRAFTING,
                    agent="drafter",
                    system_prompt=sys_msg,
                    user_prompt=user_content,
                    model=getattr(self, "last_model_used", self.model_name),
                    err=e,
                    duration_seconds=duration,
                    chunk_index=chunk_idx,
                    total_chunks=total_chunks,
                    depth=depth,
                    status="safety_blocked" if is_safety_block_exception(e) else "error"
                )
            raise

    def _draft_with_recursive_subdivision(
        self,
        chunk_text: str,
        preceding_context: str,
        bible: NovelBible,
        active_characters: List[CharacterProfile],
        active_glossary: List[GlossaryItem],
        rolling_summaries: List[ChapterSummary],
        genre: Optional[str] = None,
        chunk_idx: int = 1,
        total_chunks: int = 1,
        depth: int = 0,
        procedural_graph: Optional[ProceduralGraph] = None,
        polisher: Optional[Any] = None,
        **kwargs: Any
    ) -> str:
        try:
            drafted = self._invoke_llm_draft(
                chunk_text=chunk_text,
                preceding_context=preceding_context,
                bible=bible,
                active_characters=active_characters,
                active_glossary=active_glossary,
                rolling_summaries=rolling_summaries,
                genre=genre,
                chunk_idx=chunk_idx,
                total_chunks=total_chunks,
                procedural_graph=procedural_graph,
                depth=depth,
                **kwargs
            )
            self.last_subdivided_blocks.append(
                SubdividedBlock(
                    block_index=len(self.last_subdivided_blocks),
                    source_text=chunk_text,
                    draft_text=drafted,
                    is_sensitive=False,
                    fallback_used=False
                )
            )
            return drafted
        except Exception as e:
            if not is_safety_block_exception(e):
                raise

            can_sub = (
                self.enable_recursive_subdivision
                and depth < self.subdivision_max_depth
                and can_subdivide_text(chunk_text, min_lines=self.subdivision_min_lines)
            )

            if can_sub:
                self.subdivisions_count += 1
                left_text, right_text = bisect_text(chunk_text)
                line_count = len([l for l in chunk_text.splitlines() if l.strip()])
                logger.warning(
                    f"⚠️ Safety block on chunk ({line_count} lines) - "
                    f"subdividing (depth {depth + 1}/{self.subdivision_max_depth})..."
                )
                left_draft = self._draft_with_recursive_subdivision(
                    chunk_text=left_text,
                    preceding_context=preceding_context,
                    bible=bible,
                    active_characters=active_characters,
                    active_glossary=active_glossary,
                    rolling_summaries=rolling_summaries,
                    genre=genre,
                    chunk_idx=chunk_idx,
                    total_chunks=total_chunks,
                    depth=depth + 1,
                    procedural_graph=procedural_graph,
                    polisher=polisher,
                    **kwargs
                )
                left_tail_lines = [l.strip() for l in left_draft.splitlines() if l.strip()]
                left_tail = "\n".join(left_tail_lines[-self.chunk_overlap_lines:] if self.chunk_overlap_lines else []) if left_tail_lines else preceding_context
                right_draft = self._draft_with_recursive_subdivision(
                    chunk_text=right_text,
                    preceding_context=left_tail,
                    bible=bible,
                    active_characters=active_characters,
                    active_glossary=active_glossary,
                    rolling_summaries=rolling_summaries,
                    genre=genre,
                    chunk_idx=chunk_idx,
                    total_chunks=total_chunks,
                    depth=depth + 1,
                    procedural_graph=procedural_graph,
                    polisher=polisher,
                    **kwargs
                )
                draft_parts = [p.strip() for p in (left_draft, right_draft) if p and p.strip()]
                return "\n\n".join(draft_parts)

            # Base case: reached minimum lines or max depth -> isolated sensitive snippet
            eval_glossary = filter_glossary_for_scene(
                glossary=active_glossary,
                source_text=chunk_text,
                fallback_on_empty=True,
                max_fallback=15
            )
            resolved_genre = genre or getattr(bible, "genre", "general")
            fallback_draft = self._handle_safety_fallback(
                source_chunk_text=chunk_text,
                bible=bible,
                active_glossary=eval_glossary,
                genre=resolved_genre,
                polisher=polisher,
                **kwargs
            )
            self.last_subdivided_blocks.append(
                SubdividedBlock(
                    block_index=len(self.last_subdivided_blocks),
                    source_text=chunk_text,
                    draft_text=fallback_draft,
                    is_sensitive=True,
                    fallback_used=True
                )
            )
            return fallback_draft

    def _draft_single_chunk(
        self,
        chunk_text: str,
        preceding_context: str,
        bible: NovelBible,
        active_characters: List[CharacterProfile],
        active_glossary: List[GlossaryItem],
        rolling_summaries: List[ChapterSummary],
        genre: Optional[str] = None,
        chunk_idx: int = 1,
        total_chunks: int = 1,
        procedural_graph: Optional[ProceduralGraph] = None,
        polisher: Optional[Any] = None,
        **kwargs: Any
    ) -> str:
        self.last_usage = TokenUsage()
        drafted = self._draft_with_recursive_subdivision(
            chunk_text=chunk_text,
            preceding_context=preceding_context,
            bible=bible,
            active_characters=active_characters,
            active_glossary=active_glossary,
            rolling_summaries=rolling_summaries,
            genre=genre,
            chunk_idx=chunk_idx,
            total_chunks=total_chunks,
            depth=0,
            procedural_graph=procedural_graph,
            polisher=polisher,
            **kwargs
        )
        return ensure_images_preserved(chunk_text, drafted)
