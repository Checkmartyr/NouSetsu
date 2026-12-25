"""Comprehensive tests for BibleMerger, Extractor/Chronicler improvements, Relationship Graph hygiene, and Bible Audit CLI."""
from pathlib import Path
from unittest.mock import MagicMock

from nousetsu.agents.chronicler import ChroniclerAgent
from nousetsu.agents.extractor import EntityExtractorAgent
from nousetsu.models.bible import (
    ArcSummary,
    ChapterSummary,
    CharacterProfile,
    CharacterPronouns,
    GlossaryItem,
    NovelBible,
)
from nousetsu.storage.bible_audit import audit_bible, repair_bible
from nousetsu.storage.bible_merger import (
    BibleMerger,
    merge_pronoun_tokens,
    normalize_thai_phonetic_key,
)
from nousetsu.storage.repository import NovelRepository
from nousetsu.utils.character_filter import filter_characters_for_scene


def test_provisional_to_reconciled_rename_cascades_relationships_and_pronouns():
    """Reproduce Reitetsu Ch.1 bug: renaming เรย์นู -> เรย์นุ must cascade across all relationship and relational pronoun keys."""
    bible = NovelBible(title="Reitetsu", source_language="Japanese", target_language="Thai")

    prov_chars = [
        CharacterProfile(
            name="ฮิอิรางิ ฮารุโนะ",
            original_name="柊春乃",
            gender="female",
            role="protagonist",
            pronouns=CharacterPronouns(source="あたし", target="ฉัน", relational={"เรย์นู": "ท่านเรย์นู"}),
            relationships={"เรย์นู": "เทพเจ้าที่ต้องเผชิญ"},
        ),
        CharacterProfile(
            name="เรย์นู",
            original_name="レイヌ",
            gender="female",
            role="antagonist",
            relationships={"ฮิอิรางิ ฮารุโนะ": "ของเล่นที่น่าสนใจ"},
        ),
    ]
    rec_chars = [
        CharacterProfile(
            name="ฮิอิรางิ ฮารุโนะ",
            original_name="柊春乃",
            gender="female",
            role="protagonist",
            pronouns=CharacterPronouns(source="あたし", target="ฉัน", relational={"เรย์นู": "ท่านเรย์นู"}),
            relationships={"เรย์นู": "เทพเจ้าที่ต้องเผชิญ/ผู้คุมชีวิต"},
        ),
        CharacterProfile(
            name="เรย์นุ",
            original_name="レイヌ",
            gender="female",
            role="antagonist",
            status="ตื่นจากการหลับใหล",
            power_level="เทพเจ้าแห่งความมืด",
            relationships={"ฮิอิรางิ ฮารุโนะ": "ของเล่นที่น่าสนใจ/เหยื่อ"},
        ),
    ]

    report = BibleMerger.apply_chapter_update(
        bible,
        provisional_characters=prov_chars,
        reconciled_characters=rec_chars,
        reconciliation_completed=True,
        chapter_num=1,
    )

    assert report.characters_renamed.get("เรย์นู") == "เรย์นุ"
    haruno = bible.find_character("ฮิอิรางิ ฮารุโนะ")
    reynu = bible.find_character("เรย์นุ")
    assert haruno is not None and reynu is not None
    # Both relationship & relational pronoun keys cascaded cleanly!
    assert "เรย์นุ" in haruno.relationships
    assert "เรย์นู" not in haruno.relationships
    assert "เรย์นุ" in haruno.pronouns.relational
    assert "เรย์นู" not in haruno.pronouns.relational
    # East Asian surname-first name parsing fixed: 柊春乃 -> surname ฮิอิรางิ, given ฮารุโนะ
    assert haruno.names.target.s_name == "ฮิอิรางิ"
    assert haruno.names.target.name == "ฮารุโนะ"
    # Status & power_level stored on CharacterProfile
    assert reynu.status == "ตื่นจากการหลับใหล"
    assert reynu.power_level == "เทพเจ้าแห่งความมืด"
    assert reynu.first_seen_chapter == 1
    assert reynu.last_updated_chapter == 1


def test_chronicler_intentional_term_pruning_does_not_resurrect_false_positives():
    """When Chronicler completes reconciliation with reconciled_terms=[], rejected Stage 1 terms must NOT be saved."""
    bible = NovelBible(title="Prune Test", source_language="Japanese", target_language="Thai")
    provisional_terms = [
        GlossaryItem(source="おはよう", target="อรุณสวัสดิ์", category="term"),
    ]

    report = BibleMerger.apply_chapter_update(
        bible,
        provisional_terms=provisional_terms,
        reconciled_terms=[],
        reconciliation_completed=True,
        chapter_num=1,
    )
    assert len(bible.glossary) == 0
    assert report.terms_rejected == 1

    # By contrast, if reconciliation failed/disabled (reconciliation_completed=False), provisional terms are preserved
    report_fb = BibleMerger.apply_chapter_update(
        bible,
        provisional_terms=[GlossaryItem(source="聖剣", target="ดาบศักดิ์สิทธิ์", category="item")],
        reconciled_terms=[],
        reconciliation_completed=False,
        chapter_num=2,
    )
    assert len(bible.glossary) == 1
    assert bible.glossary[0].source == "聖剣"
    assert report_fb.terms_added == 1


def test_profile_evolution_voice_role_status_power_and_clean_pronoun_union():
    """Verify placeholder voice upgrades, supporting->antagonist promotion, status/power updates, and clean pronoun merge."""
    bible = NovelBible(
        title="Evolution Test",
        source_language="Japanese",
        target_language="Thai",
        characters=[
            CharacterProfile(
                name="คาอิน",
                original_name="カイン",
                gender="male",
                role="supporting",
                voice="กล่าวถึงเท่านั้น",
                pronouns=CharacterPronouns(source="俺", target="ผม"),
            )
        ],
    )

    incoming = CharacterProfile(
        name="คาอิน",
        original_name="カイン",
        gender="male",
        role="antagonist",
        voice="เย็นชา เหยียดหยาม และเยือกเย็น",
        status="บาดเจ็บที่แขนซ้าย",
        power_level="ระดับจอมเวทชั้นสูง",
        pronouns=CharacterPronouns(source="俺 (Ore) / 僕 (Boku)", target="ผม / ฉัน"),
    )

    BibleMerger.apply_chapter_update(
        bible,
        new_characters=[incoming],
        new_terms=[],
        chapter_num=12,
    )

    cain = bible.find_character("คาอิน")
    assert cain is not None
    assert cain.role == "antagonist"
    assert cain.voice == "เย็นชา เหยียดหยาม และเยือกเย็น"
    assert cain.status == "บาดเจ็บที่แขนซ้าย"
    assert cain.power_level == "ระดับจอมเวทชั้นสูง"
    assert cain.last_updated_chapter == 12
    # Romaji parentheticals stripped & tokens merged cleanly
    assert "(Ore)" not in cain.pronouns.source
    assert "俺" in cain.pronouns.source and "僕" in cain.pronouns.source


def test_extractor_deduplicates_new_terms_and_excludes_character_overlap():
    """EntityExtractorAgent must deduplicate new_terms against Bible glossary and reject character-overlapping terms."""
    agent = EntityExtractorAgent(model_name="mock-model")
    bible = NovelBible(
        title="Dedup Test",
        source_language="Japanese",
        target_language="Thai",
        characters=[CharacterProfile(name="อิริส", original_name="イリス", role="supporting")],
        glossary=[GlossaryItem(source="王宮", target="พระราชวัง", category="location")],
    )

    mock_llm = MagicMock()
    mock_resp = MagicMock()
    mock_resp.content = (
        '{"new_characters": [], "new_terms": ['
        '{"source": "王宮", "target": "พระราชวัง", "category": "location"},'
        '{"source": "イリス", "target": "อิริส", "category": "item"},'
        '{"source": "魔導書", "target": "ตำราเวทมนตร์", "category": "item"}'
        ']}'
    )
    mock_resp.usage_metadata = {}
    mock_resp.response_metadata = {}
    mock_llm.invoke.return_value = mock_resp
    del mock_llm.with_structured_output
    agent.llm = mock_llm

    new_chars, new_terms, _ = agent.extract("王宮でイリスが魔導書を開いた。", bible=bible)
    assert len(new_chars) == 0
    assert [t.source for t in new_terms] == ["魔導書"]


def test_chronicler_injects_active_arc_and_avoids_12k_tail_truncation():
    """ChroniclerAgent must inject active_arc & whole_story_summary and preserve text beyond 12,000 chars."""
    agent = ChroniclerAgent(model_name="mock-model")
    bible = NovelBible(
        title="Arc Context Test",
        source_language="Japanese",
        target_language="Thai",
        whole_story_summary="Haruno landed in the game world 5,000 years early.",
        active_arc=ArcSummary(
            arc_id="arc_0001",
            arc_num=1,
            title="Dark Goddess Shrine Arc",
            core_conflict="Survive Reynu's wrath and heal her loneliness",
            synopsis="Haruno offered herself as sacrifice.",
            key_milestones=["Met Reynu"],
        ),
    )

    captured = []
    def fake_invoke(messages):
        captured.extend(messages)
        m = MagicMock()
        m.content = '{"chapter_num": 2, "title": "Chapter 2", "synopsis": "Tail event resolved.", "key_events": ["Climax"], "character_state_changes": []}'
        m.usage_metadata = {}
        m.response_metadata = {}
        return m

    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = fake_invoke
    del mock_llm.with_structured_output
    agent.llm = mock_llm

    long_chapter = ("A" * 15000) + "\nFINAL_CLIFFHANGER_REVEAL"
    summary = agent.chronicle(
        chapter_num=2,
        chapter_title="Chapter 2",
        translated_text=long_chapter,
        bible=bible,
    )

    assert summary.reconciliation_completed is True
    sys_prompt = captured[0].content
    user_prompt = captured[1].content
    assert "Dark Goddess Shrine Arc" in sys_prompt
    assert "Haruno landed in the game world 5,000 years early." in sys_prompt
    assert "FINAL_CLIFFHANGER_REVEAL" in user_prompt


def test_character_filter_enforces_latin_word_boundaries():
    """Short Latin names like 'Al' or 'Li' must not falsely match inside ordinary English words."""
    chars = [
        CharacterProfile(name="Al", original_name="Al", role="supporting"),
        CharacterProfile(name="Li", original_name="Li", role="supporting"),
        CharacterProfile(name="Elena", original_name="Elena", role="supporting"),
    ]
    scene = "Elena walked along the hallway in silence, feeling alive."
    filtered = filter_characters_for_scene(chars, source_text=scene, fallback_on_empty=False)
    assert [c.name for c in filtered] == ["Elena"]


def test_audit_and_repair_bible_resolves_thai_phonetic_keys_and_overlaps(tmp_path: Path):
    """audit_bible() detects unresolved/inverted/overlap issues and repair_bible() fixes them with backup."""
    repo = NovelRepository(tmp_path)
    repo.initialize_project(title="Audit Test", source_lang="Japanese", target_lang="Thai")

    dirty = NovelBible(
        title="Audit Test",
        source_language="Japanese",
        target_language="Thai",
        characters=[
            CharacterProfile(
                name="ฮิอิรางิ ฮารุโนะ",
                original_name="柊春乃",
                gender="female",
                role="protagonist",
                pronouns=CharacterPronouns(source="あたし", target="ฉัน", relational={"เรย์นู": "ท่านเรย์นู"}),
                relationships={"เรย์นู": "เทพเจ้า", "อาริเอส": "สามี"},
            ),
            CharacterProfile(
                name="เรย์นุ",
                original_name="レイヌ",
                gender="female",
                role="antagonist",
                pronouns=CharacterPronouns(source="我", target="ข้า"),
                relationships={"ฮิอิรางิ ฮารุโนะ": "เหยื่อ"},
            ),
            CharacterProfile(
                name="อาริเอส",
                original_name="アリエス",
                gender="female",
                role="supporting",
                pronouns=CharacterPronouns(source="私", target="ฉัน"),
                relationships={"ฮิอิรางิ ฮารุโนะ": "สามี"},
            ),
        ],
        glossary=[
            GlossaryItem(source="レイヌ", target="เรย์นุ", category="term"),  # Character overlap
            GlossaryItem(source="魔導書", target="ตำราเวท", category="item"),
        ],
    )
    # Write directly without sanitizing to simulate legacy dirty bible.yaml
    repo.save_settings(repo.load_config(), bible=dirty)

    pre = audit_bible(repo.load_bible(load_summaries=False))
    assert len(pre.unresolved_relationships) == 1
    assert len(pre.unresolved_relational_pronouns) == 1
    assert len(pre.character_glossary_overlaps) == 1
    assert len(pre.potentially_inverted_pairs) == 1

    # Dry run modifies nothing
    dry = repair_bible(repo, dry_run=True)
    assert dry.dry_run is True
    assert dry.backup_path is None
    assert len(dry.after.unresolved_relationships) == 0
    assert len(dry.after.character_glossary_overlaps) == 0

    # Real run creates backup and persists fixes
    applied = repair_bible(repo, dry_run=False)
    assert applied.dry_run is False
    assert applied.backup_path is not None and Path(applied.backup_path).exists()
    reloaded = repo.load_bible(load_summaries=False)
    haruno = reloaded.find_character("ฮิอิรางิ ฮารุโนะ")
    assert "เรย์นุ" in haruno.relationships
    assert "เรย์นู" not in haruno.relationships
    assert "เรย์นุ" in haruno.pronouns.relational
    assert [g.source for g in reloaded.glossary] == ["魔導書"]


def test_normalize_thai_phonetic_and_merge_pronoun_tokens():
    assert normalize_thai_phonetic_key("เรย์นู") == normalize_thai_phonetic_key("เรย์นุ")
    assert normalize_thai_phonetic_key("ซาฟีน่า คาลชาน่า") == normalize_thai_phonetic_key("ซาฟิน่า คาลชาน่า")
    assert merge_pronoun_tokens("俺", "俺 (Ore) / 僕 (Boku)") == "俺 / 僕"
