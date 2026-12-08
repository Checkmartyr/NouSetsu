# Post-Mortem Report: Kakuyomu Reverse Chapter-Order Incident

| Field | Value |
|---|---|
| **Incident ID** | PM-2026-12-08-KAKUYOMU-REVERSE-ORDER |
| **Date Reported** | 2026-12-08 |
| **Incident Window** | 2026-11-25 19:17 UTC (Scrape) – 2026-11-26 03:20 UTC (Translation) |
| **Affected Project** | `project/Shumi De Hitodasuke Woshiteita Girumasu , Kizui Tara Ai No Omoi Saikyou Menbaa Ni Kakoma Reteita` |
| **Source URL** | `https://kakuyomu.jp/works/16818792436565557866` |
| **Scraper Job ID** | `ffe101fce96d43cc83131881b001d0e8` |
| **Severity** | High — Silent full-novel data inversion & narrative memory corruption |
| **Status** | Root cause confirmed, permanent fixes implemented across Scraper & Translation agents, project remediated |

---

## 1. Executive Summary

All **74 chapters** of the Kakuyomu webnovel *趣味で人助けをしていたギルマス、気付いたら愛の重い最強メンバーに囲まれていた* (`https://kakuyomu.jp/works/16818792436565557866`) were scraped and saved to disk in **exact reverse chronological order** (`0001 - 年内のやり残し その3.md` through `0074 - プロローグ.md`). The Translation Agent then ingested and translated all 74 chapters backwards over **3 hours 16 minutes**, consuming **6,319,701 unique tokens** and populating the persistent Novel Bible, rolling chapter summaries, and 12 Story Arcs in reverse narrative order.

The incident was caused by **three confluent bugs in the Scraper Agent** (`modules/novel_scraper`), compounded by **three missing guardrails in the Translation Agent** (`src/nousetsu`):

1. **Scraper Bug 1**: `extract_chapter_number()` fell back to parsing opaque 18–20 digit Kakuyomu database episode IDs from the URL path leaf as `float` chapter numbers.
2. **Scraper Bug 2**: `detect_and_fix_reverse_order()` used the faulty condition `first_num > last_num and (decreases > increases or decreases >= 2)`. Two Kakuyomu episode-ID format migrations (`20-digit → 19-digit → 18-digit`) produced `71 increases` and `2 decreases` with `first_num > last_num`, causing `decreases >= 2` to override a **97.3% ascending** sequence and invert the entire catalog.
3. **Scraper Bug 3**: `TocGraphWorkflow._node_finalize()` and `PageClassifier._heuristic_classify()` unconditionally applied heuristic reversal on top of Kakuyomu's authoritative, pre-ordered `__NEXT_DATA__` `tableOfContentsV2` catalog, *after* `TocAuditor.audit()` (which only validated unordered `frozenset` URL equality).
4. **Translation Agent Gaps**: Neither `NovelScraperBridge`, `ChapterScanner`, nor `BatchRunner` performed pre-flight chapter-order sanity checks (despite `プロローグ` being chapter #74, `エピローグ` being chapter #4, and 15+ consecutive multi-part title clusters running strictly backwards such as `毒沼ブラザーズ5 → 4 → 3 → 2 → base` and `年内のやり残し その3 → その2 → base`).

---

## 2. Incident Timeline (UTC)

| Timestamp | Component | Event |
|---|---|---|
| `2026-11-25 19:17:00` | NouSetsu Project Init | Project created (`source_language: Japanese`, `target_language: Thai`). |
| `2026-11-25 19:17:19` | Scraper (`api_bridge`) | Extraction job `ffe101fce96d43cc83131881b001d0e8` started directly (`inspection_id: null`). HTTP retrieval fetched Kakuyomu TOC in `0.39s`. |
| `2026-11-25 19:17:19` | Scraper (`TocGraphWorkflow`) | `EmbeddedStateExtractor.extract()` extracted all **74 episodes** from `__NEXT_DATA__` `tableOfContentsV2` in **correct forward order** (`#1 プロローグ` → `#74 年内のやり残し その3`) in `2.3ms`. |
| `2026-11-25 19:17:21` | Scraper (`TocAuditor`) | Verified `74/74` URL `frozenset` match; marked `is_complete=True, confidence=1.0, issues=[]`. |
| `2026-11-25 19:17:21` | Scraper (`_node_finalize`) | **POINT OF INVERSION**: `detect_and_fix_reverse_order()` falsely triggered `is_reverse=True` (`71 inc / 2 dec`, `first > last`) and reversed all 74 episodes. |
| `2026-11-25 19:18:07` | Scraper (`NovelStorage`) | Completed downloading all 74 chapters (`47.94s`), baking reversed `0001..0074` prefixes into `raw_chapters/*.md`, `raw_chapters/metadata.json`, and `.novel/scraper/` receipts/snapshots. |
| `2026-11-26 00:04:35` | Translator (`BatchRunner`) | Batch translation started with `0001 - 年内のやり残し その3.md` (actual Ep #74), scoring `fidelity=10.0, style=9.5`. |
| `2026-11-26 03:20:31` | Translator (`BatchRunner`) | Batch translation finished with `0074 - プロローグ.md` (actual Ep #1), scoring `fidelity=10.0, style=9.5`. Total spend: **6,319,701 unique tokens**. |
| `2026-12-08` | Engineering Review | Reverse chapter order identified, reproduced live against Kakuyomu, root causes isolated, and end-to-end fix & remediation executed. |

---

## 3. End-to-End Process Review (Scraper Agent & Translation Agent)

```mermaid
flowchart TD
    A["Kakuyomu TOC (__NEXT_DATA__ tableOfContentsV2)<br/>Canonical order: #1 プロローグ -> #74 年内のやり残し その3"] --> B["EmbeddedStateExtractor.extract()<br/>Preserves forward order (74 chapters)"]
    B --> C["TocAuditor.audit()<br/>Checks URL frozenset equality ONLY (no sequence check)<br/>Approves is_complete=True, confidence=1.0"]
    C --> D["TocGraphWorkflow._node_finalize()<br/>Unconditionally calls detect_and_fix_reverse_order()"]
    D --> E["extract_chapter_number(title, url)<br/>Unnumbered JP titles fall back to URL numeric leaf float(episode_id)"]
    E --> F["Kakuyomu ID-format rollovers:<br/>Ep #1-#57: 20-digit (~1.68e19)<br/>Ep #58: 19-digit (~7.67e18)<br/>Ep #59-#74: 18-digit (~8.22e17)<br/>Transitions: 71 increases, 2 decreases, first > last"]
    F --> G["BUG (title_cleaner.py:197)<br/>first_num > last_num and (decreases > increases OR decreases >= 2)<br/>2 >= 2 overrides 71 increases -> INVERTS ALL 74 CHAPTERS"]
    G --> H["NovelStorage.save_chapter()<br/>Persists 0001=Ep74 .. 0074=Prologue + metadata.json + receipts"]
    H --> I["NovelScraperBridge & ChapterScanner<br/>No order-anomaly check; sorts filenames 0001..0074"]
    I --> J["BatchRunner (5-Agent Stateful Pipeline)<br/>Translates 74 chapters backwards -> corrupts Bible, Summaries & 12 Arcs"]
```

### 3.1 Scraper Agent Process Review (`modules/novel_scraper`)
- **Discovery (`src/agent/toc/tools.py`, `src/agent/toc/graph.py`)**:
  - `EmbeddedStateExtractor.extract()` correctly parses Next.js Apollo `__NEXT_DATA__` (`Work:<id>.tableOfContentsV2`) in canonical author reading order.
  - `TocAuditor.audit()` validates coverage against `EmbeddedStateExtractor.complete_kakuyomu_catalog()`, which previously returned an unordered `frozenset` of URLs. Even if order had already been broken, `TocAuditor` could not detect it.
  - Worse, `_node_finalize()` executes **after** `_node_audit()` and unconditionally invokes `detect_and_fix_reverse_order(clean_list)`.
- **Heuristic Classifier (`src/agent/classifier.py`)**:
  - `_heuristic_classify()` also unconditionally invoked `detect_and_fix_reverse_order(chapter_links)` at line 563 even when `chapter_links` came directly from Kakuyomu Apollo `tableOfContentsV2` or `__WEBNOVEL_DATA__`.
- **Test Blindspot (`tests/test_kakuyomu_catalog.py`)**:
  - Existing Kakuyomu catalog tests mocked episode IDs as small sequential integers (`'1'..'433'`) with numbered English titles (`'Episode 1'..'Episode 433'`), completely missing real Kakuyomu 18–20 digit opaque Snowflake IDs and unnumbered Japanese episode titles.

### 3.2 Translation Agent Process Review (`src/nousetsu`)
- **Scraper Handoff (`src/nousetsu/scraper/bridge.py`, `src/nousetsu/cli/web_server.py`)**:
  - `NovelScraperBridge.inspect_url()` and `extract_chapters()` enforce strict coverage/integrity contracts (`is_complete`, `outcomes`, SHA-256 verification), but perform zero chronological sanity validation on chapter titles.
- **Directory Scanning (`src/nousetsu/batch/scanner.py`)**:
  - `ChapterScanner.scan_directory()` sorts files with `natsorted` and assigns `ch_num = idx` (1..74) purely from the leading `0001..0074` prefixes written by the scraper.
- **Stateful Pipeline Blindness (`src/nousetsu/batch/runner.py`, `src/nousetsu/agents/critic.py`)**:
  - `BatchRunner.run_batch()` executed all 74 chapters sequentially with no pre-flight anomaly check.
  - `CritiqueAgent` evaluates single-chapter fidelity/style against that chapter's source text; consequently, backwards chapters still received high quality scores (average fidelity `8.58`, style `8.30`, with Chapter 1 and Chapter 74 both scoring `10.0 / 9.5`), masking the chronological inversion until manual human review.

---

## 4. Deep Root-Cause Analysis (5 Whys & Numerical Proof)

### Live Kakuyomu Episode ID Distribution (`works/16818792436565557866`)

| Canonical Position | Title | Kakuyomu Episode ID | Digit Length | `float(episode_id)` | Transition |
|---:|---|---|---:|---:|---|
| `#01` | `プロローグ` | `16818792436565584291` | 20 | `1.6818792436565584e+19` | Start (`first_num`) |
| `#02`..`#57` | `無表情メイド` .. `異空間で不利すぎる4` | `16818792436567842310` .. `16818792440638344379` | 20 | `~1.68e+19` | **56 increases** |
| `#58` | `二手` | `7667601419908547910` | 19 | `7.667601419908548e+18` | **Decrease #1** (ID scheme shift) |
| `#59` | `二手2` | `822139838482052142` | 18 | `8.221398384820521e+17` | **Decrease #2** (ID scheme shift) |
| `#60`..`#74` | `時間稼ぎ/毒沼ブラザーズ` .. `年内のやり残し その3` | `822139838485296220` .. `822139841239762151` | 18 | `~8.22e+17` | **15 increases** (`last_num`) |

**Totals on original forward list**:
- `first_num = 1.6818792436565584e+19 > last_num = 8.221398412397622e+17` (`True`)
- `increases = 71` (97.3%), `decreases = 2` (2.7%), `equal = 0`
- Triggered line 197 of `modules/novel_scraper/src/utils/title_cleaner.py`:
  ```python
  if first_num > last_num and (decreases > increases or decreases >= 2):
      is_reverse = True
  ```
  Because `decreases == 2 >= 2`, the `or` branch evaluated `True` despite 71 ascending transitions!

### Five Whys
1. **Why were the chapters translated in reverse order?** Because `raw_chapters/` files were saved with inverted `0001..0074` filename prefixes, and `ChapterScanner` / `BatchRunner` processed them strictly in `0001..0074` order without checking for order anomalies.
2. **Why did the scraper save `raw_chapters/` in reverse order?** Because `TocGraphWorkflow._node_finalize()` invoked `detect_and_fix_reverse_order()`, which falsely classified the forward Kakuyomu catalog as reversed and inverted it.
3. **Why did `detect_and_fix_reverse_order()` falsely classify a 97.3% ascending catalog as reversed?** Because its condition `first_num > last_num and (decreases > increases or decreases >= 2)` allowed just 2 decreases to override 71 increases.
4. **Why did `first_num > last_num` and 2 decreases happen on a forward catalog?** Because `extract_chapter_number()` parsed Kakuyomu's opaque 18–20 digit database episode IDs from the URL leaf as numeric chapter numbers, and Kakuyomu changed its ID length twice (`20 → 19 → 18` digits) during serialization.
5. **Why wasn't the inversion blocked by platform metadata or audit checks?** Because neither `_node_finalize()` nor `_heuristic_classify()` respected the authoritative canonical order of Kakuyomu's `tableOfContentsV2`, `TocAuditor` checked only unordered URL `frozenset` equality prior to finalization, and the Translation Agent had no pre-flight order anomaly detector.

---

## 5. Blast Radius & Impact Assessment

| Artifact | Impact |
|---|---|
| **`raw_chapters/*.md` & `raw_chapters/metadata.json`** | All 74 files saved with reversed `0001..0074` prefixes (`0001` = Ep #74, `0074` = Prologue). |
| **`.novel/scraper/` receipts & snapshot** | Source URL → filename receipts bound to inverted filenames. |
| **`translated_chapters/*.md`** | All 74 Thai translations saved under reversed `0001..0074` prefixes, translated using backwards narrative context. |
| **Token & Compute Cost** | **6,319,701 unique tokens** (`3,803,173` prompt + `655,105` completion + `1,861,423` thought; `197,600` cached) over **3h 16m**. |
| **`.novel/bible/bible.yaml`** | 31 characters & 314 glossary entries accumulated starting from the ending (e.g., late-story romantic relationships locked in at Chapter 1); `whole_story_summary` synthesized backwards. |
| **`.novel/summaries/arcs/`** | 12 Story Arcs created in reverse chronology (`Arc 1: Unfinished Business Before the End of the Year`, `Arc 2: Epilogue & Return to Hakuto`, ..., `Arc 12: Guild Master's Lazy Life & Secret Hobby`). |
| **`.novel/summaries/raw_chapters/` & `.novel/traces/`** | All 74 chapter summaries and traces indexed against reversed `chapter_0001..chapter_0074`. |

---

## 6. Corrective & Preventive Actions

### 6.1 Scraper Agent Fixes (`modules/novel_scraper`)
1. **Reject Opaque Database IDs in `extract_chapter_number()`** (`src/utils/title_cleaner.py`):
   - Exclude Kakuyomu `/works/<work_id>/episodes/<episode_id>` URL leaves and any all-digit URL leaf with `>= 8` digits (`>= 10_000_000`) from being parsed as chapter numbers.
   - Restrict bare-number title fallback to leading chapter numbers rather than arbitrary mid-title digits.
2. **Fix Reversal Decision Threshold & Add Semantic Safeguards** (`src/utils/title_cleaner.py`):
   - Replace `decreases > increases or decreases >= 2` with strict majority + monotonic ratio (`decreases > increases and decrease_ratio >= 0.6`, or `total_transitions >= 3 and decrease_ratio >= 0.75`).
   - Add `authoritative_order: bool = False` short-circuit parameter and semantic Prologue/Epilogue & multi-part suffix safeguards.
3. **Preserve & Audit Canonical Embedded Order** (`src/agent/toc/tools.py`, `src/agent/toc/graph.py`, `src/agent/classifier.py`):
   - Add `EmbeddedStateExtractor.ordered_kakuyomu_catalog()` returning an ordered tuple of canonical URLs.
   - Enforce sequence-order verification inside `TocAuditor.audit()` and preserve authoritative embedded order in `_node_finalize()` and `_heuristic_classify()`.
4. **Regression Tests** (`tests/test_title_cleaner_and_ordering.py`, `tests/test_kakuyomu_catalog.py`):
   - Add tests reproducing Kakuyomu 20→19→18-digit opaque IDs, unnumbered Japanese titles, multi-volume numbering resets, and end-to-end `TocAgent` order preservation.

### 6.2 Translation Agent Guardrails (`src/nousetsu`)
1. **Zero-LLM Chapter Order Anomaly Detector** (`src/nousetsu/utils/chapter_order.py`):
   - Detect Prologue/Epilogue anchor inversions, descending multi-part title clusters (`その3 → その2 → base`, `X5 → X4 → ... → X`, `X2 → X`, `(2) → (1)`), and descending explicit chapter labels.
2. **Scraper Handoff & Web API Warnings** (`src/nousetsu/scraper/bridge.py`, `src/nousetsu/cli/web_server.py`):
   - Run `audit_chapter_order()` during `inspect_url()` / `extract_chapters()` and project chapter listing so warnings surface immediately before translation.
3. **Pre-flight Batch Guardrail** (`src/nousetsu/batch/runner.py`, `src/nousetsu/cli/app.py`):
   - Block fresh batch runs with `ChapterOrderAnomalyError` when suspected reverse order is detected unless explicitly overridden via `--ignore-order-warning` / `ignore_order_warning=True`.

### 6.3 Reusable Remediation Tooling & Project Recovery
1. **`nousetsu repair-order` (`src/nousetsu/storage/repair.py`, `src/nousetsu/cli/app.py`)**:
   - Safe, timestamp-backed-up, two-phase atomic rename utility supporting both `--mode reindex` (preserve existing translations in corrected forward order, remapping `raw_chapters/metadata.json`, `.novel/scraper/` receipts/snapshots, `.novel/metadata.json`, traces, and summaries, while archiving reversed arcs) and `--mode reset-translation` (fix raw files and reset translation state for fresh forward translation).
2. **Affected Project Remediation**:
   - Execute `nousetsu repair-order --mode reindex` on `project/Shumi De Hitodasuke Woshiteita Girumasu , Kizui Tara Ai No Omoi Saikyou Menbaa Ni Kakoma Reteita` and verify `0001 - プロローグ.md` through `0074 - 年内のやり残し その3.md` match Kakuyomu's live table of contents 1-for-1.
