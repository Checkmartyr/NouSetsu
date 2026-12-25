"""Entity and terminology extraction agent."""
import json
import logging
import os
import re
import time
from typing import Any, List, Optional, Tuple
from langchain_core.messages import HumanMessage, SystemMessage
from nousetsu.agents.llm import extract_text_from_message, extract_usage_from_message, get_llm, invoke_structured
from nousetsu.graph.procedural import ProceduralGraph, get_default_extractor_graph
from nousetsu.models.bible import CharacterProfile, GlossaryItem, NovelBible
from nousetsu.models.metadata import PipelineStage, TokenUsage
from nousetsu.models.schemas import ExtractorResult
from nousetsu.models.config import DEFAULT_AGENT_MODELS, resolve_agent_generation_settings
from nousetsu.prompts.character_formatter import format_character_roster
from nousetsu.prompts.templates import EXTRACTION_SYSTEM_PROMPT
from nousetsu.skills.registry import SkillRegistry
from nousetsu.utils.character_filter import filter_characters_for_scene
from nousetsu.utils.glossary_filter import filter_glossary_for_scene
from nousetsu.utils.image_preservation import strip_image_tags
from nousetsu.utils.translation_fallback import (
    bisect_text,
    can_subdivide_text,
    is_safety_block_exception,
)

logger = logging.getLogger(__name__)


class EntityExtractorAgent:
    """Extracts unknown characters and terms from novel chapters using Procedural Graph steering."""

    def __init__(
        self,
        model_name: str = DEFAULT_AGENT_MODELS["extractor"],
        fallback_model: Optional[str] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        chunker: Optional[Any] = None,
        enable_recursive_subdivision: bool = True,
        subdivision_min_lines: int = 8,
        subdivision_max_depth: int = 3,
        prompt_tracker: Optional[Any] = None,
        enable_entity_filtering: bool = True,
        thinking_level: Optional[str] = None,
        thinking_budget: Optional[int] = None,
        temperature: Optional[float] = None,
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
        generation = resolve_agent_generation_settings("extractor", environ=self.environ)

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
        self.procedural_graph = procedural_graph or get_default_extractor_graph()
        self.chunker = chunker
        self.prompt_tracker = prompt_tracker
        self.safety_fallbacks_used: int = 0
        self.enable_recursive_subdivision = enable_recursive_subdivision
        self.subdivision_min_lines = subdivision_min_lines
        self.subdivision_max_depth = subdivision_max_depth
        self.subdivisions_count: int = 0
        self.enable_entity_filtering = enable_entity_filtering

    @property
    def last_model_used(self) -> str:
        if hasattr(self.llm, "last_model_used") and self.llm.last_model_used:
            return self.llm.last_model_used
        return self.model_name

    def _extract_single_text(
        self,
        text: str,
        bible: NovelBible,
        genre: Optional[str] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        known_characters: Optional[List[CharacterProfile]] = None,
        known_glossary: Optional[List[GlossaryItem]] = None,
        depth: int = 0,
        prompt_tracker: Optional[Any] = None,
        chunk_idx: int = 1,
        total_chunks: int = 1,
        enable_filtering: Optional[bool] = None,
    ) -> Tuple[List[CharacterProfile], List[GlossaryItem], List[str]]:
        clean_text = strip_image_tags(text)
        if not clean_text or not clean_text.strip():
            self.last_usage = TokenUsage()
            return [], [], []

        all_chars = list(bible.characters) + (known_characters or [])
        all_gloss = list(bible.glossary) + (known_glossary or [])

        should_filter = self.enable_entity_filtering if enable_filtering is None else enable_filtering
        if should_filter:
            active_chars = filter_characters_for_scene(
                all_chars,
                source_text=clean_text,
                fallback_on_empty=False,
                max_characters=0
            )
            active_gloss = filter_glossary_for_scene(
                all_gloss,
                source_text=clean_text,
                fallback_on_empty=False
            )
        else:
            active_chars = all_chars
            active_gloss = all_gloss

        known_chars_str = format_character_roster(
            characters=active_chars,
            agent_role="extractor",
            empty_fallback="None yet.",
        )
        known_gloss_str = "\n".join([f"- {g.source} -> {g.target} ({g.category})" for g in active_gloss]) or "None yet."

        resolved_genre = genre or getattr(bible, "genre", "general")
        skills_text = SkillRegistry.get_instance().build_prompt_section(
            agent="extractor",
            source_lang=bible.source_language,
            genre=resolved_genre
        )
        skills_section = f"\n{skills_text}\n" if skills_text else ""

        # Procedural Graph guidance (Lu et al., arXiv:2609.09153v1)
        active_pg = procedural_graph or self.procedural_graph
        guidance_text = active_pg.to_compact_guidance("Scan_Candidates", max_hops=2) if active_pg else ""
        procedural_section = f"\n{guidance_text}\n" if guidance_text else ""

        sys_msg = EXTRACTION_SYSTEM_PROMPT.format(
            source_lang=bible.source_language,
            target_lang=bible.target_language,
            known_characters=known_chars_str,
            known_glossary=known_gloss_str,
            skills_section=skills_section,
            procedural_guidance=procedural_section
        )

        tracker = prompt_tracker or getattr(self, "prompt_tracker", None)
        user_msg = f"Extract fictional characters, factions, and world terminology from this novel excerpt:\n{clean_text[:100000]}"
        t0 = time.time()

        # Analytical task framing to avoid AI safety false positives on novel excerpts
        try:
            parsed_result, response, parse_err = invoke_structured(
                self.llm,
                ExtractorResult,
                [
                    SystemMessage(content=sys_msg),
                    HumanMessage(content=user_msg)
                ]
            )
            duration = time.time() - t0
            self.last_usage = extract_usage_from_message(response)
        except Exception as e:
            duration = time.time() - t0
            if tracker:
                tracker.record_error(
                    stage=PipelineStage.EXTRACTION,
                    agent="extractor",
                    system_prompt=sys_msg,
                    user_prompt=user_msg,
                    model=getattr(self, "last_model_used", self.model_name),
                    err=e,
                    duration_seconds=duration,
                    chunk_index=chunk_idx,
                    total_chunks=total_chunks,
                    depth=depth,
                    status="safety_blocked" if is_safety_block_exception(e) else "error"
                )
            if is_safety_block_exception(e):
                can_sub = (
                    self.enable_recursive_subdivision
                    and depth < self.subdivision_max_depth
                    and can_subdivide_text(text, min_lines=self.subdivision_min_lines)
                )
                if can_sub:
                    self.subdivisions_count += 1
                    left_text, right_text = bisect_text(text)
                    line_count = len([l for l in text.splitlines() if l.strip()])
                    logger.warning(
                        f"⚠️ Extractor chunk blocked by safety filter ({line_count} lines) - "
                        f"subdividing (depth {depth + 1}/{self.subdivision_max_depth})..."
                    )
                    c_left, t_left, a_left = self._extract_single_text(
                        text=left_text,
                        bible=bible,
                        genre=genre,
                        procedural_graph=procedural_graph,
                        known_characters=known_characters,
                        known_glossary=known_glossary,
                        depth=depth + 1,
                        prompt_tracker=tracker,
                        chunk_idx=chunk_idx,
                        total_chunks=total_chunks
                    )
                    left_usage = self.last_usage
                    c_right, t_right, a_right = self._extract_single_text(
                        text=right_text,
                        bible=bible,
                        genre=genre,
                        procedural_graph=procedural_graph,
                        known_characters=(known_characters or []) + c_left,
                        known_glossary=(known_glossary or []) + t_left,
                        depth=depth + 1,
                        prompt_tracker=tracker,
                        chunk_idx=chunk_idx,
                        total_chunks=total_chunks
                    )
                    self.last_usage = left_usage.add(self.last_usage)
                    merged_chars = []
                    seen_names = set()
                    for c in c_left + c_right:
                        if c.name.lower() not in seen_names:
                            seen_names.add(c.name.lower())
                            merged_chars.append(c)

                    merged_terms = []
                    seen_sources = set()
                    for t in t_left + t_right:
                        if t.source.lower() not in seen_sources:
                            seen_sources.add(t.source.lower())
                            merged_terms.append(t)

                    return merged_chars, merged_terms, list(dict.fromkeys(a_left + a_right))

                self.safety_fallbacks_used += 1
                logger.warning("⚠️ Extractor chunk blocked by safety filter - bypassing entity extraction for this chunk.")
                self.last_usage = TokenUsage()
                return [], [], []
            raise

        raw_content = extract_text_from_message(response.content)

        new_chars: List[CharacterProfile] = []
        new_terms: List[GlossaryItem] = []
        active_terms: List[str] = []

        if parsed_result is not None:
            new_chars = list(parsed_result.new_characters)
            new_terms = list(parsed_result.new_terms)
            active_terms = list(parsed_result.active_terms_in_chapter)
        else:
            # Fallback parsing in case of parsing exception
            json_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw_content)
            content_to_parse = json_match.group(1) if json_match else raw_content
            try:
                parsed = json.loads(content_to_parse)
                for c in parsed.get("new_characters", []):
                    new_chars.append(CharacterProfile.model_validate(c))
                for t in parsed.get("new_terms", []):
                    new_terms.append(GlossaryItem.model_validate(t))
                active_terms = parsed.get("active_terms_in_chapter", [])
            except Exception:
                pass

        # Deduplicate extracted characters against existing Bible roster and known sub-names
        filtered_new_chars: List[CharacterProfile] = []
        for c in new_chars:
            if c.original_name and bible.find_character(c.original_name):
                continue
            if c.name and bible.find_character(c.name):
                continue
            if known_characters:
                match_kc = any(
                    (kc.original_name and (
                        kc.original_name.lower() == c.original_name.lower()
                        or c.original_name.lower() in [p.lower() for p in re.split(r"[・·\s/_\-]+", kc.original_name) if len(p.strip()) >= 2]
                    ))
                    or (kc.name and kc.name.lower() == c.name.lower())
                    for kc in known_characters
                )
                if match_kc:
                    continue
            filtered_new_chars.append(c)
        new_chars = filtered_new_chars

        # Deduplicate extracted terms against existing Bible glossary, chunk-local glossary, and character roster
        known_term_sources = {
            g.source.strip().lower()
            for g in (known_glossary or [])
            if g.source and g.source.strip()
        }
        all_char_origs = {
            ch.original_name.strip().lower()
            for ch in (all_chars + new_chars)
            if ch.original_name and ch.original_name.strip()
        }
        filtered_new_terms: List[GlossaryItem] = []
        seen_batch_terms = set()
        for t in new_terms:
            src_clean = (t.source or "").strip()
            tgt_clean = (t.target or "").strip()
            if not src_clean or not tgt_clean:
                continue
            src_low = src_clean.lower()
            if src_low == tgt_clean.lower():
                continue
            if (t.category or "").strip().lower() in ("character", "person") or src_low in all_char_origs:
                continue
            if bible.find_term(src_clean) is not None or src_low in known_term_sources or src_low in seen_batch_terms:
                continue
            seen_batch_terms.add(src_low)
            filtered_new_terms.append(t)
        new_terms = filtered_new_terms

        if tracker:
            tracker.record(
                stage=PipelineStage.EXTRACTION,
                agent="extractor",
                system_prompt=sys_msg,
                user_prompt=user_msg,
                raw_output=raw_content,
                parsed_output={"new_characters": len(new_chars), "new_terms": len(new_terms), "active_terms": len(active_terms)},
                model=getattr(self, "last_model_used", self.model_name),
                token_usage=self.last_usage,
                duration_seconds=duration,
                chunk_index=chunk_idx,
                total_chunks=total_chunks,
                depth=depth
            )

        return new_chars, new_terms, active_terms

    def extract(
        self,
        source_text: str,
        bible: NovelBible,
        genre: Optional[str] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        chunks: Optional[List[Any]] = None,
        notify_callback: Optional[Any] = None,
        rate_limiter: Optional[Any] = None,
        stop_event: Optional[Any] = None,
        enable_entity_filtering: Optional[bool] = None,
        **kwargs: Any
    ) -> Tuple[List[CharacterProfile], List[GlossaryItem], List[str]]:
        should_filter = self.enable_entity_filtering if enable_entity_filtering is None else enable_entity_filtering

        if chunks is None and self.chunker and hasattr(self.chunker, "should_chunk") and self.chunker.should_chunk(source_text):
            chunks = self.chunker.split_lines(source_text)

        if chunks and len(chunks) > 1:
            return self.extract_chunked(
                chunks=chunks,
                bible=bible,
                genre=genre,
                procedural_graph=procedural_graph,
                notify_callback=notify_callback,
                rate_limiter=rate_limiter,
                stop_event=stop_event,
                enable_entity_filtering=should_filter,
                **kwargs
            )

        self.last_usage = TokenUsage()
        return self._extract_single_text(
            text=source_text,
            bible=bible,
            genre=genre,
            procedural_graph=procedural_graph,
            prompt_tracker=kwargs.get("prompt_tracker") or getattr(self, "prompt_tracker", None),
            enable_filtering=should_filter
        )

    def extract_chunked(
        self,
        chunks: List[Any],
        bible: NovelBible,
        genre: Optional[str] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        notify_callback: Optional[Any] = None,
        rate_limiter: Optional[Any] = None,
        stop_event: Optional[Any] = None,
        enable_entity_filtering: Optional[bool] = None,
        **kwargs: Any
    ) -> Tuple[List[CharacterProfile], List[GlossaryItem], List[str]]:
        """Extracts entities across chapter chunks with rate limiting and deduplication."""
        from nousetsu.utils.rate_limiter import estimate_tokens

        should_filter = self.enable_entity_filtering if enable_entity_filtering is None else enable_entity_filtering

        all_chars: List[CharacterProfile] = []
        all_terms: List[GlossaryItem] = []
        all_active: List[str] = []
        total_usage = TokenUsage()

        for chunk in chunks:
            if stop_event and stop_event.is_set():
                from nousetsu.models.exceptions import BatchStoppedException
                raise BatchStoppedException("Entity extraction cancelled by user request.")

            chunk_idx = getattr(chunk, "chunk_index", 1)
            total_chunks = getattr(chunk, "total_chunks", len(chunks))
            chunk_content = getattr(chunk, "content", str(chunk))

            if notify_callback:
                try:
                    notify_callback(f"Extracting entities from chunk {chunk_idx}/{total_chunks}...")
                except Exception:
                    pass

            if rate_limiter:
                est_tokens = estimate_tokens(chunk_content[:12000]) + 600
                rate_limiter.acquire(
                    estimated_tokens=est_tokens,
                    stop_event=stop_event,
                    notify_callback=notify_callback
                )

            c_list, t_list, a_list = self._extract_single_text(
                text=chunk_content,
                bible=bible,
                genre=genre,
                procedural_graph=procedural_graph,
                known_characters=all_chars,
                known_glossary=all_terms,
                prompt_tracker=kwargs.get("prompt_tracker") or getattr(self, "prompt_tracker", None),
                chunk_idx=chunk_idx,
                total_chunks=total_chunks,
                enable_filtering=should_filter
            )
            all_chars.extend(c_list)
            all_terms.extend(t_list)
            all_active.extend(a_list)
            total_usage = total_usage.add(self.last_usage)

            if rate_limiter and hasattr(rate_limiter, "record_usage") and self.last_usage.total_tokens > 0:
                rate_limiter.record_usage(self.last_usage.total_tokens)

        # Deduplicate extracted characters
        seen_chars = set()
        unique_chars: List[CharacterProfile] = []
        for c in all_chars:
            key = (c.name.strip().lower(), c.original_name.strip().lower())
            if key not in seen_chars:
                seen_chars.add(key)
                unique_chars.append(c)

        # Deduplicate extracted glossary items
        seen_terms = set()
        unique_terms: List[GlossaryItem] = []
        for t in all_terms:
            key = t.source.strip().lower()
            if key not in seen_terms:
                seen_terms.add(key)
                unique_terms.append(t)

        # Deduplicate active terms in order
        seen_active = set()
        unique_active: List[str] = []
        for act in all_active:
            norm = act.strip()
            if norm and norm.lower() not in seen_active:
                seen_active.add(norm.lower())
                unique_active.append(norm)

        self.last_usage = total_usage
        return unique_chars, unique_terms, unique_active
