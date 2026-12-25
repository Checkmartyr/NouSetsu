"""Chronicler agent for narrative continuity, summary generation, and metadata compilation."""
import json
import logging
import os
import re
import time
from typing import Any, List, Optional

logger = logging.getLogger(__name__)
from langchain_core.messages import HumanMessage, SystemMessage
from nousetsu.agents.llm import extract_text_from_message, extract_usage_from_message, get_llm, invoke_structured
from nousetsu.graph.procedural import ProceduralGraph, get_default_chronicler_graph
from nousetsu.models.bible import ChapterSummary, CharacterProfile, GlossaryItem, NovelBible
from nousetsu.models.schemas import ChroniclerResult
from nousetsu.models.config import DEFAULT_AGENT_MODELS, resolve_agent_generation_settings
from nousetsu.models.metadata import (
    ChapterMetadata,
    CheckpointData,
    PipelineStage,
    QualityAudit,
    StageArtifacts,
    StageStatus,
    StepTokenUsage,
    SubdividedBlock,
    TokenUsage,
    TranslationStats,
)
from nousetsu.prompts.character_formatter import format_character_roster
from nousetsu.prompts.templates import CHRONICLER_SYSTEM_PROMPT
from nousetsu.skills.registry import SkillRegistry
from nousetsu.utils.character_filter import filter_characters_for_scene
from nousetsu.utils.formatting import clamp_sentence_boundary
from nousetsu.utils.glossary_filter import filter_glossary_for_scene
from nousetsu.utils.translation_fallback import is_safety_block_exception


class ChroniclerAgent:
    """Updates narrative memory, generates chapter summaries, and compiles metadata audit records."""

    def __init__(
        self,
        model_name: str = DEFAULT_AGENT_MODELS["chronicler"],
        fallback_model: Optional[str] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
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
        generation = resolve_agent_generation_settings("chronicler", environ=self.environ)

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
        self.procedural_graph = procedural_graph or get_default_chronicler_graph()
        self.safety_fallbacks_used: int = 0
        self.prompt_tracker: Optional[Any] = None
        self.last_reconciled_characters: List[CharacterProfile] = []
        self.last_reconciled_terms: List[GlossaryItem] = []
        self.last_reconciliation_completed: bool = False
        self.max_text_chars: int = 48000

    @property
    def last_model_used(self) -> str:
        if hasattr(self.llm, "last_model_used") and self.llm.last_model_used:
            return self.llm.last_model_used
        return self.model_name

    def chronicle(
        self,
        chapter_num: int,
        chapter_title: str,
        translated_text: str,
        genre: Optional[str] = None,
        source_lang: Optional[str] = None,
        target_lang: Optional[str] = None,
        bible: Optional[NovelBible] = None,
        rag_context: Optional[List[Any]] = None,
        extracted_characters: Optional[List[CharacterProfile]] = None,
        extracted_terms: Optional[List[GlossaryItem]] = None,
        active_characters: Optional[List[CharacterProfile]] = None,
        procedural_graph: Optional[ProceduralGraph] = None,
        source_text: Optional[str] = None,
        max_text_chars: Optional[int] = None,
        **kwargs: Any
    ) -> ChapterSummary:
        resolved_src = source_lang or (bible.source_language if bible else "Japanese")
        resolved_tgt = target_lang or (bible.target_language if bible else "Thai")

        skills_text = SkillRegistry.get_instance().build_prompt_section(
            agent="chronicler",
            source_lang=resolved_src,
            genre=genre or "general"
        )
        skills_section = f"\n{skills_text}\n" if skills_text else ""

        resolved_active_chars = active_characters if active_characters is not None else (bible.characters if bible else [])
        eval_characters = filter_characters_for_scene(
            characters=resolved_active_chars,
            source_text=source_text or "",
            target_text=translated_text,
            max_characters=40
        )
        chars_str = format_character_roster(
            characters=eval_characters,
            context_characters=eval_characters,
            agent_role="chronicler",
            empty_fallback="No explicit character cards registered.",
        )

        provisional_entities_section = ""
        if extracted_characters or extracted_terms:
            lines = [
                "\nStage 1 Provisional Entities for Reconciliation:",
                f"Note: Original names and terms are strictly in {resolved_src}. Retain source script in original_name and source."
            ]
            if extracted_characters:
                lines.append(f"Characters (PRESERVE exact {resolved_src} source name in original_name, DO NOT translate or romanize original_name):")
                for c in extracted_characters:
                    char_desc = f"- Name: {c.name} (Source: {c.original_name}, Role: {c.role})"
                    if c.pronouns and (c.pronouns.source or c.pronouns.target):
                        char_desc += f" [Pronouns: {c.pronouns.source} -> {c.pronouns.target}]"
                    if c.relationships:
                        char_desc += f" [Relationships: {', '.join(f'{k}: {v}' for k, v in c.relationships.items())}]"
                    lines.append(char_desc)
            if extracted_terms:
                lines.append(f"Terms (PRESERVE exact {resolved_src} term in source, DO NOT translate source):")
                for t in extracted_terms:
                    lines.append(f"- {t.source} -> {t.target} [{t.category}]")
            provisional_entities_section = "\n".join(lines) + "\n"

        # Inject current Macro & Meso narrative memory so Chronicler evolves arc/story incrementally
        memory_blocks: List[str] = []
        if bible is not None:
            whole_story = (getattr(bible, "whole_story_summary", "") or "").strip()
            active_arc = getattr(bible, "active_arc", None)
            if whole_story or active_arc:
                mem_lines = ["\n## CURRENT STORY MEMORY (MACRO & MESO):"]
                if whole_story:
                    mem_lines.append(f"Whole-Story Summary So Far:\n{clamp_sentence_boundary(whole_story, 1200)}")
                if active_arc:
                    mem_lines.append(
                        f"Active Story Arc (#{active_arc.arc_num}, started Ch.{active_arc.start_chapter}): "
                        f"{active_arc.title}"
                    )
                    if active_arc.core_conflict:
                        mem_lines.append(f"- Core Conflict: {active_arc.core_conflict}")
                    if active_arc.synopsis:
                        mem_lines.append(f"- Arc Progress So Far: {clamp_sentence_boundary(active_arc.synopsis, 800)}")
                    if active_arc.key_milestones:
                        mem_lines.append(f"- Milestones Achieved: {'; '.join(active_arc.key_milestones[-10:])}")
                memory_blocks.append("\n".join(mem_lines) + "\n")

        if rag_context:
            formatted_lore = []
            for hit in rag_context:
                doc = hit.document if hasattr(hit, "document") else hit
                content = getattr(doc, "content", str(doc))
                title = getattr(doc, "title", "Prior Lore")
                reason = getattr(hit, "relevance_reason", None) or getattr(hit, "metadata", {}).get("reason")
                reason_str = f" [Continuity Focus: {reason}]" if reason else ""
                formatted_lore.append(f"[{title}]{reason_str}: {clamp_sentence_boundary(content, 350)}")
            memory_blocks.append("\nPrior Series Lore & Character Memory (via RAG):\n" + "\n".join(formatted_lore) + "\n")

        rag_section = "".join(memory_blocks)

        # Procedural Graph guidance (Lu et al., arXiv:2609.09153v1)
        active_pg = procedural_graph or kwargs.get("procedural_graph") or self.procedural_graph
        guidance_text = active_pg.to_compact_guidance("Chapter_Deconstruction", max_hops=2) if active_pg else ""
        procedural_section = f"\n{guidance_text}\n" if guidance_text else ""

        sys_msg = CHRONICLER_SYSTEM_PROMPT.format(
            chapter_num=chapter_num,
            chapter_title=chapter_title or f"Chapter {chapter_num}",
            source_lang=resolved_src,
            target_lang=resolved_tgt,
            skills_section=skills_section,
            procedural_guidance=procedural_section,
            characters=chars_str,
            provisional_entities_section=provisional_entities_section,
            rag_context_section=rag_section
        )

        # Avoid silent 12k tail truncation: support full chapters up to max_text_chars,
        # and if still exceeded, preserve both opening setup (60%) and closing resolution (40%).
        char_limit = max_text_chars or self.max_text_chars
        if len(translated_text) > char_limit:
            head_len = int(char_limit * 0.6)
            tail_len = char_limit - head_len
            logger.warning(
                "Chronicler chapter %s text (%d chars) exceeds limit (%d); applying head+tail windowing.",
                chapter_num,
                len(translated_text),
                char_limit,
            )
            chronicler_text = (
                translated_text[:head_len]
                + "\n\n[... middle excerpt omitted for context window budget ...]\n\n"
                + translated_text[-tail_len:]
            )
        else:
            chronicler_text = translated_text

        tracker = kwargs.get("prompt_tracker") or getattr(self, "prompt_tracker", None)
        user_msg = f"Analyze and summarize this translated novel chapter for story lore and plot events:\n{chronicler_text}"
        t0 = time.time()
        try:
            parsed_result, response, parse_err = invoke_structured(
                self.llm,
                ChroniclerResult,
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
                    stage=PipelineStage.CHRONICLING,
                    agent="chronicler",
                    system_prompt=sys_msg,
                    user_prompt=user_msg,
                    model=getattr(self, "last_model_used", self.model_name),
                    err=e,
                    duration_seconds=duration,
                    status="safety_blocked" if is_safety_block_exception(e) else "error"
                )
            if is_safety_block_exception(e):
                self.safety_fallbacks_used += 1
                self.last_reconciled_characters = []
                self.last_reconciled_terms = []
                self.last_reconciliation_completed = False
                logger.warning("⚠️ Chronicler blocked by safety filter on sensitive scene - assigning default chapter summary.")
                return ChapterSummary(
                    chapter_num=chapter_num,
                    title=chapter_title or f"Chapter {chapter_num}",
                    synopsis=f"Events of Chapter {chapter_num} concluded.",
                    key_events=["Chapter concluded."],
                    character_state_changes=[],
                    reconciliation_completed=False
                )
            raise

        raw_content = extract_text_from_message(response.content)

        summary = None
        if parsed_result is not None:
            summary = parsed_result.to_chapter_summary(
                default_chapter_num=chapter_num,
                default_title=chapter_title or f"Chapter {chapter_num}",
                folder=kwargs.get("folder")
            )
            summary.reconciliation_completed = True
        else:
            json_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw_content)
            content_to_parse = json_match.group(1) if json_match else raw_content
            try:
                parsed = json.loads(content_to_parse)
                if "chapter_summary" in parsed and isinstance(parsed["chapter_summary"], dict):
                    chap_data = parsed["chapter_summary"]
                    chap_data["chapter_num"] = chapter_num
                    if "arc_update" in parsed and not chap_data.get("arc_update"):
                        chap_data["arc_update"] = parsed["arc_update"]
                    if "story_update" in parsed and not chap_data.get("story_update"):
                        chap_data["story_update"] = parsed["story_update"]
                    if "reconciled_characters" in parsed and not chap_data.get("reconciled_characters"):
                        chap_data["reconciled_characters"] = parsed["reconciled_characters"]
                    if "reconciled_terms" in parsed and not chap_data.get("reconciled_terms"):
                        chap_data["reconciled_terms"] = parsed["reconciled_terms"]
                    summary = ChapterSummary.model_validate(chap_data)
                else:
                    parsed["chapter_num"] = chapter_num
                    summary = ChapterSummary.model_validate(parsed)
                summary.reconciliation_completed = True
            except Exception:
                summary = ChapterSummary(
                    chapter_num=chapter_num,
                    title=chapter_title or f"Chapter {chapter_num}",
                    synopsis=f"Events of Chapter {chapter_num} concluded.",
                    key_events=["Chapter concluded."],
                    character_state_changes=[],
                    reconciliation_completed=False
                )

        self.last_reconciled_characters = list(summary.reconciled_characters or [])
        self.last_reconciled_terms = list(summary.reconciled_terms or [])
        self.last_reconciliation_completed = bool(summary.reconciliation_completed)

        if tracker:
            trace_meta: dict[str, Any] = {}
            if rag_context:
                trace_meta["rag_hits"] = [
                    {
                        "doc_id": getattr(hit, "doc_id", getattr(getattr(hit, "document", None), "doc_id", "")),
                        "title": getattr(hit, "title", getattr(getattr(hit, "document", None), "title", "")),
                        "folder": getattr(hit, "folder", getattr(getattr(hit, "document", None), "folder", None)),
                        "chapter_num": getattr(hit, "chapter_num", getattr(getattr(hit, "document", None), "chapter_num", None)),
                        "doc_type": (getattr(hit, "doc_type", "").value if hasattr(getattr(hit, "doc_type", None), "value") else str(getattr(hit, "doc_type", ""))),
                        "sparse_score": getattr(hit, "sparse_score", None),
                        "dense_score": getattr(hit, "dense_score", None),
                        "rrf_score": getattr(hit, "rrf_score", None),
                        "rerank_score": getattr(hit, "rerank_score", None),
                        "relevance_reason": getattr(hit, "relevance_reason", None),
                    }
                    for hit in rag_context
                ]
            tracker.record(
                stage=PipelineStage.CHRONICLING,
                agent="chronicler",
                system_prompt=sys_msg,
                user_prompt=user_msg,
                raw_output=raw_content,
                parsed_output={
                    "synopsis": summary.synopsis[:200],
                    "key_events_count": len(summary.key_events),
                    "character_state_changes_count": len(summary.character_state_changes),
                    "reconciled_characters_count": len(self.last_reconciled_characters),
                    "reconciled_terms_count": len(self.last_reconciled_terms)
                },
                model=getattr(self, "last_model_used", self.model_name),
                token_usage=self.last_usage,
                duration_seconds=duration,
                metadata=trace_meta
            )

        return summary

    def assemble_metadata(
        self,
        chapter_id: str,
        chapter_num: int,
        source_file: str,
        source_sha256: str,
        output_file: str,
        source_text: str,
        final_text: str,
        model_name: str,
        duration_seconds: float,
        quality_audit: QualityAudit,
        active_characters: List[CharacterProfile],
        active_glossary: List[GlossaryItem],
        draft_text: str,
        critique_notes: str,
        polished_text: str,
        status: StageStatus = StageStatus.COMPLETED,
        step_usage: Optional[List[StepTokenUsage]] = None,
        safety_fallbacks_used: int = 0,
        subdivisions_count: int = 0,
        extracted_characters: Optional[List[CharacterProfile]] = None,
        extracted_terms: Optional[List[GlossaryItem]] = None,
        reconciled_characters: Optional[List[CharacterProfile]] = None,
        reconciled_terms: Optional[List[GlossaryItem]] = None,
        trace_file: Optional[str] = None,
        prompt_trace_count: int = 0,
        subdivided_blocks: Optional[List[SubdividedBlock]] = None
    ) -> ChapterMetadata:
        artifacts = StageArtifacts(
            extracted_terms=extracted_terms if extracted_terms is not None else [],
            extracted_characters=extracted_characters if extracted_characters is not None else [],
            reconciled_terms=reconciled_terms if reconciled_terms is not None else [],
            reconciled_characters=reconciled_characters if reconciled_characters is not None else [],
            draft_text=draft_text,
            critique_notes=critique_notes,
            polished_text=polished_text,
            safety_fallbacks_used=safety_fallbacks_used,
            subdivisions_count=subdivisions_count,
            subdivided_blocks=subdivided_blocks if subdivided_blocks is not None else []
        )

        checkpoint = CheckpointData(
            status=status,
            last_completed_stage=PipelineStage.CHRONICLING if status == StageStatus.COMPLETED else PipelineStage.POLISHING,
            retry_count=0,
            last_error=None,
            stage_artifacts=artifacts
        )

        step_records = step_usage or []
        if step_records:
            prompt_tokens = sum(s.usage.input_tokens for s in step_records)
            completion_tokens = sum(s.usage.output_tokens for s in step_records)
            thought_tokens = sum(s.usage.thought_tokens for s in step_records)
            cached_tokens = sum(s.usage.cached_tokens for s in step_records)
            total_tokens = sum(s.usage.total_tokens for s in step_records)
        else:
            prompt_tokens = int(len(source_text) * 1.3)
            completion_tokens = int(len(final_text.split()) * 1.4)
            thought_tokens = 0
            cached_tokens = 0
            total_tokens = prompt_tokens + completion_tokens

        stats = TranslationStats(
            source_char_count=len(source_text),
            target_word_count=len(final_text.split()),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            thought_tokens=thought_tokens,
            cached_tokens=cached_tokens,
            total_tokens=total_tokens,
            duration_seconds=round(duration_seconds, 2),
            step_usage=step_records,
            safety_fallbacks_used=safety_fallbacks_used,
            subdivisions_count=subdivisions_count
        )

        present_chars = filter_characters_for_scene(
            characters=active_characters,
            source_text=source_text,
            target_text=final_text,
            always_include_roles=set(),
            fallback_on_empty=False
        )

        present_glossary = filter_glossary_for_scene(
            glossary=active_glossary,
            source_text=source_text,
            fallback_on_empty=False
        )

        return ChapterMetadata(
            chapter_id=chapter_id,
            chapter_num=chapter_num,
            source_file=source_file,
            source_sha256=source_sha256,
            output_file=output_file,
            model=model_name,
            checkpoint=checkpoint,
            stats=stats,
            quality_audit=quality_audit,
            entities_present=[c.name for c in present_chars],
            glossary_terms_applied=present_glossary,
            paragraph_alignments=[],
            trace_file=trace_file,
            prompt_trace_count=prompt_trace_count
        )
