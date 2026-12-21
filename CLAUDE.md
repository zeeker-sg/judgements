# CLAUDE.md - Zeeker-Judgements Project Development Guide

This file provides Claude Code with project-specific context and guidance for developing this project.

## Project Overview

**Project Name:** zeeker-judgements
**Database:** zeeker-judgements.db
**Purpose:** Database project for zeeker-judgements data management

## Development Environment

This project uses **uv** for dependency management with an isolated virtual environment:

- `pyproject.toml` - Project dependencies and metadata
- `.venv/` - Isolated virtual environment (auto-created)
- All commands should be run with `uv run` prefix

### Dependency Management
- **Add dependencies:** `uv add package_name` (e.g., `uv add requests pandas`)
- **Install dependencies:** `uv sync` (automatically creates .venv if needed)
- **Common packages:** requests, beautifulsoup4, pandas, lxml, pdfplumber, openpyxl

### Environment Variables
Zeeker automatically loads `.env` files when running build, deploy, and asset commands:

- **Create `.env` file:** Store sensitive credentials and configuration
- **Auto-loaded:** Environment variables are available in your resources during `zeeker build`
- **S3 deployment:** Required for `zeeker deploy` and `zeeker assets deploy`

**Example `.env` file:**
```
# S3 deployment credentials
S3_BUCKET=my-datasette-bucket
AWS_ACCESS_KEY_ID=your_access_key
AWS_SECRET_ACCESS_KEY=your_secret_key
S3_ENDPOINT_URL=https://s3.amazonaws.com

# API keys for data resources
JINA_API_TOKEN=your_jina_token
OPENAI_API_KEY=your_openai_key
```

**Usage in resources:**
```python
import os

def fetch_data(existing_table):
    api_key = os.getenv("MY_API_KEY")  # Loaded from .env automatically
    # ... rest of your code
```

## Development Commands

### Quick Commands
- `uv run zeeker add RESOURCE_NAME` - Add new resource to this project
- `uv run zeeker add RESOURCE_NAME --fragments` - Add resource with document fragments support
- `uv run zeeker build` - Build database from all resources in this project
- `uv run zeeker deploy` - Deploy this project's database to S3

### Code Formatting
- `uv run black .` - Format code with black
- `uv run ruff check .` - Lint code with ruff
- `uv run ruff check --fix .` - Auto-fix ruff issues

### Testing This Project
- `uv run pytest` - Run tests (if added to project)
- Check generated `zeeker-judgements.db` after build
- Verify metadata.json structure

### Working with Dependencies
When implementing resources that need external libraries:
1. **First add the dependency:** `uv add library_name`
2. **Then use in your resource:** `import library_name` in `resources/resource_name.py`
3. **Build works automatically:** `uv run zeeker build` uses the isolated environment

## Resources in This Project

### `judgments` Resource
- **Description:** Singapore court judgments from eLitigation with paragraph-level search
- **File:** `resources/judgments.py` (+ `extraction.py`, `extraction_cache.py`)
- **Facets:** court, decision_date, has_content
- **Default Sort:** decision_date desc
- **Page Size:** 25
- **Type:** Main table + `judgments_fragments` for paragraph-level search (populated by Phase 2)
- **Schema:** see `zeeker.toml` `[resource.judgments.columns]` and `[resource.judgments_fragments.columns]`

### `citation_principles` Resource
- **Description:** What each cited case is cited for: one row per citing judgment, cited Singapore case and legal principle
- **File:** `resources/citation_principles.py` is a stub. Rows are written by Phase 4 in `resources/judgments.py`, using `legalcite.py` (import) and `principles.py` (extraction)
- **Facets:** source, precedential_weight, cited_court_level, cited_link_tier
- **FTS:** cited_case, key_principle, issue, issue_group
- **Type:** Flat table keyed to `judgments` by `judgment_id` (citing) and `cited_judgment_id` (cited, when linked)
- **Schema:** see `zeeker.toml` `[resource.citation_principles.columns]`

## Project-Specific Notes

### Data Source
- **URL:** https://www.elitigation.sg/gd/
- **License:** `© Government of Singapore` (per the site footer).
- **Scale:** ~10,588 judgments across ~1,059 listing pages (10/page). Covers
  all Singapore courts back to 2000 — SGCA, SGHC, SGHCA, SGHCF, SGHCR, SGDC,
  SGFC, SGMC — plus tribunals like SGCDT (Community Disputes) and SGSCT
  (Small Claims). The `court` regex is permissive: any `SG[A-Z]+` token in
  the URL path is captured verbatim.
- **Cadence:** Tier 4 one-shot batch crawl for the initial archive;
  transitions to Tier 1 daily incremental once the archive is complete.
- **Update frequency:** New judgments appear regularly (typically several
  per week day). Sort-by-date-desc + `INCREMENTAL_STOP_THRESHOLD=5` makes
  daily catch-up cheap.

### Roadmap (phased)
- **Phase 1 (DONE):** Discovery crawler — scrapes listing pages, persists
  catalog metadata to `judgments`. Content columns stay NULL until Phase 2
  backfill runs.
- **Phase 2 (DONE):** HTML content extraction from the detail page at
  `source_url` (NOT the PDF — see "Phase 2 design" below). Populates
  `content_text` + `court_summary` on the main row and emits per-paragraph
  rows into `judgments_fragments`. Runs in the **same** `fetch_data()`
  invocation as Phase 1 (after discovery, before return), so there is one
  resource, one build command, two phases per run. Default cap is 50 docs
  per build — with a 10,588-doc backlog, expect hundreds of runs to drain.
  Fragments are inserted inline from `fetch_data` (not via
  `fetch_fragments_data`, which is a no-op stub); see the "Implementation
  notes" subsection below for the why.
- **Phase 3 (DONE):** AI summaries — populates `summary` with a single
  ≤100-word paragraph via an OpenAI-compatible LLM endpoint. Runs in the
  **same** `fetch_data()` invocation after Phase 2, so one
  `zeeker build judgments` drains all three backlogs on a single pass.
  Skips gracefully when `LLM_BASE_URL` is unset (local-first — no cloud
  dependency required). Default cap is 50 docs per build; see "Phase 3
  implementation notes" below.
- **Phase 4 (DONE):** Citation principles — fills `citation_principles`.
  4a imports the SG-LegalCite benchmark once, on request
  (`JUDGMENTS_LEGALCITE_IMPORT=1`); 4b extracts the same fields with the
  LLM for judgments the benchmark does not cover, a few per build. Runs in
  the same `fetch_data()` invocation, after Phase 3. See "Phase 4
  implementation notes" below.
- **Deployment (deferred):** No S3 workflow wired up yet. The
  auto-generated `.github/workflows/deploy.yml` is inert until secrets are
  configured.

### Phase 2 design notes (HTML over PDF)

The initial plan was "PDF → Docling Serve → markdown". After inspecting the
detail pages we confirmed a much simpler path: the HTML served at
`source_url` is the same court-approved mobile/web conversion, with stable
semantic CSS classes across 20+ years and every court tier (verified SGCA,
SGHC, SGHCF, SGMC, SGSCT; 2005 → 2026). We keep `pdf_url` in the catalog
so users can reach the authoritative PDF, but extraction uses BeautifulSoup
on HTML — no Docling infrastructure required.

**Source containers on each detail page:**
- `div#divJudgement` — full judgment body (required, always present)
- `div#divCaseSummary` — court-authored summary (often empty; capture only
  when non-empty)
- `div#divHeadMessage` — standard disclaimer:
  *"This judgment text has undergone conversion so that it is mobile and
  web-friendly. This may have created formatting or a[...]"* — surface this
  in the UI/README so readers know the PDF is authoritative.

**`Judg-*` class map (stable across years/courts):** classification is
**prefix-based** in code (`resources/extraction.py`) rather than a static
whitelist, because eLitigation emits era-specific variants that aren't
worth enumerating (observed: `Judg-1-firstpara`, `Judg-List-1` bare,
`Judg-Quote-List`, `Judg-Hearing-Date`). Any class starting with `Judg-`
becomes a fragment unless it's in `EXCLUDED_CLASSES` (currently just
`Judg-EOF`, the end-of-document ornament).

| Class | Role |
|---|---|
| `Judg-1`, `Judg-1-firstpara` | Top-level numbered paragraph (arabic number is first token, e.g. `"1 The Claimant..."`). The **only** classes where `paragraph_number` is parseable. |
| `Judg-2` | Sub-paragraph — uses alpha enumeration `(a)`, `(b)` in the text; no parseable paragraph number. |
| `Judg-3` | Sub-sub-paragraph — roman numerals `(i)`, `(ii)`. |
| `Judg-Heading-1` … `Judg-Heading-5` | Nested section headings. The most recent heading above a fragment becomes its `section_heading`. |
| `Judg-Quote-0/1/2`, `Judg-Quote-List`, `Judg-QuoteList-*` | Block quotations. |
| `Judg-List-1`, `Judg-List-1-No`, `Judg-List-1-Item` | Numbered-list entries. |
| `Judg-Author`, `Judg-Date-Reserved`, `Judg-Hearing-Date`, `Judg-Sign` | Front/back-matter. |
| `Judg-Lawyers` | Counsel block. |
| `Judg-EOF` | Visual end marker — **excluded**, never produces a fragment. |

**Backward-attachment anchors:** standalone tables/figures between
paragraphs attach to the most recent Judg-1, Judg-1-firstpara, Judg-2,
or Judg-3 fragment (not just Judg-1/2).

**Walk strategy:** detail pages wrap content in a custom `<content>`
element (and sometimes further wrappers) inside `div#divJudgement`, so
Judg-* elements are at depth 3+, not direct children. The walker in
`extraction.py` descends through non-Judg-* wrappers and yields Judg-*
elements as leaves.

**Paragraph-number parsing quirk:** the separator between the number and
the paragraph text is a non-breaking space `\xa0` on older docs and an
em-space `\u2003` on newer ones. Use `re.match(r"(\d+)[\s\xa0\u2003]+", text)`.

**Footnotes:** inline references are `<sup>` tags. Two markup variants in
the wild:
- Newer (2020+): `<sup><button data-target="#fn-<uuid>" data-toggle="modal">N</button></sup>`
  — Bootstrap modal trigger; href lives in `data-target`.
- Older: `<sup><a href="#fn1">N</a></sup>` — plain anchor.
Both variants resolve to `div[id^="fn"]` elsewhere in the document (ids
may be `fn1`, `fn2`, … or UUID-form `fn-041fe0fc-...`). Bare `<sup>`
tags without a resolvable link (e.g. `<sup>[note: 1]</sup>` in ~2015-era
docs) are kept in the paragraph text but not captured into
`footnote_text`. Volume varies — 0 in older judgments, 100+ in long
family-court ones.

**Images and tables — attachment rule:** judgments embed tables and images
both *inside* numbered paragraphs (e.g. a screenshot referenced mid-text)
and *between* numbered paragraphs as standalone exhibits. Phase 2 must
handle both placements consistently:

- **Tables** (`<table>`) — convert cells to a pipe-separated text
  representation so the content is searchable via FTS. Append the text to
  the **parent paragraph's** `content_text` (backward attachment: attach
  to the most recent `Judg-1`/`Judg-2`). Flag with `has_table = true`.
  If a table appears before any numbered paragraph in a section, attach
  forward to the next one. Normalise to a consistent separator (e.g.
  `\n\n---table---\n`).
- **Images** (`<img>`) — can be remote URLs OR base64 `data:` URIs (we've
  seen embedded screenshots as base64 in at least one recent judgment).
  Store the `alt` text when present, otherwise derive a placeholder
  (`"[Figure: screenshot, 1024x768]"` etc.) so FTS can hit on captions /
  alt text. Flag with `has_figure = true`; persist the image URL or a
  stable identifier on the fragment (`figure_src`) without downloading
  binary content.
- **Inline vs block**: if the element is nested inside a `Judg-1` paragraph,
  just append the text/placeholder to that fragment's `content_text`. If it
  sits at the top level of `div#divJudgement` between paragraphs, apply the
  backward-attachment rule. Never create a separate fragment for a figure
  or table — they belong to their parent paragraph for search/display
  purposes.

**Extension to the fragment schema for Phase 2:**
- `has_table` (bool) — paragraph contains or absorbed a table
- `has_figure` (bool) — paragraph contains or absorbed an image
- `figure_src` (text, JSON array) — list of image URLs / data URI hashes
- `figure_descriptions` (text, JSON array) — alt-text per figure, aligned
  to `figure_src` by position

These are useful Datasette facets later (filter to paragraphs containing
tables, e.g. "show me every judgment that has a damages schedule").

### Phase 2 implementation notes (design deltas from the plan)

A handful of choices diverged from the original "plan first, build later"
sketch once we hit real code. Future-you should know about these:

1. **Fragments are inserted inline from `fetch_data`, not via
   `fetch_fragments_data`.** Zeeker skips the fragment pipeline entirely
   when `fetch_data` returns no new main-table rows — which is the
   steady-state case every daily build (Phase 1 finds nothing new; Phase 2
   still wants to drain the enrichment backlog). So `_enrich_row` now
   calls `_insert_fragments(db, extracted.fragments)` directly, same
   transaction as the main-row `UPDATE`. `fetch_fragments_data` is a
   `return []` no-op stub left in place to satisfy `fragments = true` in
   `zeeker.toml`.

2. **Direct SQL `UPDATE … WHERE id = ?` rather than
   `sqlite_utils.Table.update()`.** Zeeker creates the `judgments` table
   without a declared primary key (uses implicit rowid), so
   `sqlite_utils`' `update(id_value, …)` raises `NotFoundError` — it
   treats the arg as a rowid, not as our `id` column. We manage columns
   (`_ensure_phase2_columns`) and updates (`_update_row`) in raw SQL.

3. **`judgments_fragments` is created with an explicit schema.** Because
   `fetch_fragments_data` is a stub, Zeeker's first-row schema inference
   never fires. `_ensure_fragments_table` creates the table with
   `pk="id"` up front (see `FRAGMENT_COLUMNS` in `resources/judgments.py`).

4. **Two-layer disk cache under `.cache/`** (gitignored):
   - `.cache/judgments_html/{id}.html.gz` — raw detail-page HTML, gzipped.
     Source of truth for re-extraction. If parsing rules change, delete
     `.cache/judgments_extractions/` and re-run — no server traffic.
   - `.cache/judgments_extractions/{id}.json` — parsed extraction output.
     `_enrich_row` short-circuits on this: if the extraction JSON exists
     (e.g. from a previous run that crashed after parsing but before the
     DB write), it pushes straight to the DB without re-fetching or
     re-parsing. Atomic writes (`tmp` + `os.replace`) prevent half-
     written files on crash.

5. **Failure quarantine.** `checkpoint_judgments_extraction.json` tracks
   per-judgment failure count, last error, and last-attempt timestamp.
   After `EXTRACT_MAX_RETRIES` failures a doc is quarantined for
   `EXTRACT_RETRY_AFTER` seconds before the next attempt. This prevents
   a single broken page from burning the whole daily budget.

6. **Sibling-module imports are plain top-level imports.** zeeker >= 0.9.0
   puts `resources/` on `sys.path` while a resource module loads, so
   `import extraction` etc. work directly — but ONLY at module top level
   (the path entry is removed after load, so lazy in-function sibling
   imports would fail). `tests/conftest.py` adds the same path for the
   test suite.

**Env vars (Phase 2):** set `JUDGMENTS_EXTRACT_ENABLED=0` to skip Phase 2
entirely (useful during the initial Phase-1 archive crawl). The rest are
in the knob table below.

### Phase 3 implementation notes

Phase 3 mirrors Phase 2's shape: batch-limited backfill, checkpointed
failure tracking, disk cache for crash recovery. The deltas worth knowing:

1. **The skill's naive `text[:4000]` truncation throws away the
   holding.** The zeeker-source-creator skill's suggested summariser
   template truncates the content blindly. The holding of a judgment
   usually lives at the end, so we replaced truncation with
   fragment-weighted sampling in `resources/summarization.py`:
   - **Always keep:** `court_summary` (if non-empty), every
     `Judg-Heading-*`, the first numbered paragraph (smallest
     `paragraph_number`), and the last three numbered paragraphs
     (largest).
   - **Scored remainder:** `+2` for `has_footnotes`, `+3` for a
     dispositive heading (conclusion/decision/holding/disposition/
     order), `+1.5` for analysis/issue/reasoning, `+0.5` for
     `has_table`, plus a capped length bonus (up to `+0.5`).
   - Pack highest-scored fragments into whatever char budget remains
     after the always-keep set, then re-emit everything in document
     order. Fallback for rows with zero fragments: send
     `content_text[:SUMMARY_MAX_INPUT_CHARS]`.

2. **Local-first by default.** If `LLM_BASE_URL` is unset,
   `summarization.make_client()` returns `None` and `_run_phase3` logs
   "LLM not configured — skipping" without importing openai. `LLM_API_KEY`
   defaults to `"not-needed"` so Ollama / vLLM work out of the box.

3. **Direct `UPDATE` + ad-hoc column add (same pattern as Phase 2).**
   `_ensure_phase3_columns` only adds `summary_generated_at`; the
   `summary` column is created during Phase 1 (initialised to NULL in
   `parse_listing_page`). Writes go through `_update_row` because zeeker
   didn't declare a primary key on `judgments`.

4. **Cache under `.cache/judgments_summaries/{id}.json`.** Survives
   crashes after the LLM call but before the DB `UPDATE`. If parsing/
   prompting rules change, delete the JSONs and reset the rows' `summary`
   column to NULL to force regeneration. Atomic writes via tmp +
   `os.replace`; corrupt JSON is quarantined (renamed aside) so the next
   run regenerates.

6. **Query candidates via `has_content = 1 AND summary IS NULL`.** Don't
   summarise rows that Phase 2 hasn't enriched yet (no body text = no
   useful input). The real progress signal is exactly this SQL, same as
   Phase 2's `content_text IS NULL` signal.

7. **Phase 3 lives outside the `with create_client() as client:` block**
   in `fetch_data`. The LLM call goes through its own OpenAI-compatible
   client, not the eLitigation connection pool — keeping them separate
   means a flaky Phase 2 source doesn't break summarisation and vice
   versa.

### Phase 4 implementation notes

**What the table is.** SG-LegalCite (Lee, Feng, Du, Lee and Sun,
AACL-IJCNLP 2026; CC BY 4.0) pairs each Singapore case a Supreme Court
judgment cites with the principle it is cited for, the issue and the issue
group: 100,890 pairs from 8,523 judgments, 2000 to 2025. Its
`Judgment_URL` column is the eLitigation URL that `judgments.id` is hashed from, so it joins to
`judgments` exactly. It is a frozen research snapshot with no update plan,
which is why there are two writers.

**How far to trust the benchmark rows.** The paper (arXiv 2605.21057,
section 6) lists as a limitation that the summaries and principles are LLM
output with only partial expert validation. Three experts rated 131 pairs
from 15 judgments on a 5-point scale: 3.22 for the key principle, 3.93 for
the issue, 4.28 for the issue group, ICC(2,k) 0.54. There is no error or
hallucination analysis and no miss rate for citation detection, which
works from italicised HTML checked against Singapore and common foreign
citation patterns, so some rows cite foreign cases. The paper does not say
how court level or precedential weight were assigned, and the published
file carries neither for the cited case (see 4a). The table
description in `zeeker.toml` carries the scores; keep them there.

**Every row carries a `caution`.** `legalcite.CAUTION` on imported rows,
`principles.CAUTION` on extracted ones: one sentence saying the principle is
unverified model output, so it is seen wherever a row is shown, not only in
the table description. The imported wording quotes Zeeker's own check: a
lawyer read the citing passage for 44 randomly sampled benchmark pairs
(December 2026; the Ellf pilot) and found 20 fully supported, 10 partly,
12 not, 2 unclear, and gave the same answer to 15 of 20 pairs on a second
reading. Change the wording in the module and in `zeeker.toml` together.
`_ensure_principles_table` adds the column to an older table and fills it
by source. The text costs about 22 MB across 100,884 imported rows.

**`key_principle` is protected text.** It is searchable but never served,
like `content_text`. A check in December 2026 compared each principle with
the passage it came from: in a 1% sample of the benchmark (1,027 rows) the
median principle was 85% copied word for word and 86% were more than half
copied; in a 10-judgment trial of 4b (117 rows, `qwen4:35b-a3b`) the median
was 23% and 16% were more than half copied. Copied judgment text is the
Government of Singapore's, whatever the dataset's CC BY 4.0 licence says, so
the column is treated like judgment text. Protection lives outside this
repo (see "Going live" below); do not copy the principle into any other
column, and keep `caution`, `issue`, `issue_group` and `facts` short and
model-written.

**4a, the import (`legalcite.py`, `_run_phase4_import`).**
- One-off. Runs only when the build is started with
  `JUDGMENTS_LEGALCITE_IMPORT=1`; a normal build never touches it.
- Source is `JUDGMENTS_LEGALCITE_CSV`, a local path or URL. The default is
  the dataset's own 764 MB CSV on Hugging Face, downloaded once into
  `.cache/legalcite/` and reused on a re-run.
- The CSV is streamed record by record; peak memory is about 100 MB.
- **The `Paragraph` column is never imported.** It is the citing paragraph
  plus five paragraphs either side, i.e. judgment text, which this
  catalogue does not distribute. Do not add it back.
- **The published file's headers are not the README's.**
  `COMBINED_ALL_CASES_FINAL_V2.csv` (checked 2026-12-13) has
  `Judgment_URL`, `Judgment_Reference`, `Year`, `Court_Type`,
  `Case_Number`, `Case Name`, `Current Court Level`, `Fact_Query`,
  `Cited Case`, `Paragraph`, `Key Principles Illustrated`, `Issue`,
  `Issue Group`. `legalcite.COLUMN_ALIASES` maps the first two and
  `Fact_Query` onto the README names. There is no cited-court or weight
  column; both are derived as for extracted rows (`principles.
  COURT_LEVEL_NAMES`, `principles.precedential_weight`) from the court the
  linker finds and the citing court (`_court_from_url` when the citing
  judgment is not in the catalog). `Current Court Level` is the *citing*
  court's level: do not map it to `cited_court_level`. About 49 records
  have a sentence rather than a case in `Cited Case`; they import unlinked.
- **`Cited Case` is mostly a name and a year, not a citation.** 91% read
  "Took Leng How v PP [2006]", 7.5% "Name (1991)", about 100 rows carry a
  real citation. `principles._resolved_by_name_year` links these with
  `citation_linker.link_report`, which matches on name and year only (the
  same test a report citation gets). A December 2026 run over a 20% sample
  against the 10,996-judgment catalogue: 33% linked (32% unique, 1%
  resolved), 37% `too_early` (decided before 2000), 11% `none` (mostly
  foreign), 10% `tied`; 37% got a weight. 25 sampled links were all the
  right case by name; a name and year cannot always tell a trial from its
  appeal, which is why ties stay ties.
- The dataset's README loads the file as latin-1. `legalcite.fix_text`
  repairs each cell whether the bytes were UTF-8 or Windows-1252.
- Each `Cited Case` string ("Re Suria Shaik Aziz [2023] 5 SLR 1272") goes
  through `citation_rules.detect` and `citation_linker.link_mention`.
  `cited_link_tier` records how it fared; only linked tiers fill
  `cited_judgment_id`.
- 4a has no citing passage, so a tie there stays `tied` (its court is
  still kept when every tied candidate sits in one court:
  `citation_linker.tied_court`). 4b puts a tie to the linker's
  tie-breakers, cheapest first: `break_tie_by_cues` (the court or date the
  passage names), `break_tie_by_pinpoint` and `break_tie_by_text` (both read
  candidate judgments through `_candidate_readers`, i.e. their fragments).
  When nothing links, 4b takes the cited court from the passage
  (`citation_linker.court_named_in_passage`: "the Court of Appeal in ...";
  "this court" is the citing court; "the court held" names none). Only the
  tier is stored, not the tied candidates. In the 10-judgment trial this
  cut rows without a weight from 43 to 36 of ~120; the text and pinpoint
  breakers had little to read there (only the 10 judgments' fragments), so
  expect more on the full database.
- Ids are deterministic and inserts are `INSERT OR IGNORE`: a second run,
  or a run resumed after a crash, adds only what is missing.
- A failure is reported (`import_failed`, `sg-legalcite import FAILED` in
  the notes) rather than raised, so the build still returns the judgments
  Phase 1 discovered.

**4b, extraction (`principles.py`, `_run_phase4_extract`).**
- Scope: `has_content = 1`, court in `JUDGMENTS_PRINCIPLES_COURTS`
  (every court eLitigation publishes, since 2026-12-19: the benchmark
  covers only the Supreme Court, so State Courts, Family Justice Courts and
  tribunal decisions get principles only from 4b), `decision_date >=
  JUDGMENTS_PRINCIPLES_SINCE`
  (default `2026-01-01`), not already covered by an imported row, and
  `principles_extracted_at IS NULL`. Newest first.
- Detection and linking are rule-based (`citation_rules`,
  `citation_linker`); only Singapore citations (`sg_neutral`, `sg_report`)
  count, as in the benchmark.
- One LLM call per (citing fragment, cited case), with the fragment, its
  footnotes and `JUDGMENTS_PRINCIPLES_CONTEXT` fragments either side, capped
  at `JUDGMENTS_PRINCIPLES_MAX_CITATIONS` per judgment (distinct cases are
  kept before repeats). One more call per judgment for the facts extract,
  fed from the Phase 3 summary's Facts section when there is one.
- The prompt is this project's own: zero-shot, JSON out. It is **not**
  SG-LegalCite's 15-shot prompt, and the output has not been validated.
  Rows carry `source = 'zeeker-llm'` and `model`; do not mix them with
  benchmark rows when evaluating a retriever.
- `precedential_weight` on these rows is a hierarchy rule in
  `principles.precedential_weight`. The benchmark's rule is not in its
  published code, so the two sources may label the same pair differently.
- A reply is one of three things. A principle becomes a row. An explicit
  negative, `"key_principle": ""`, means the case is not relied on and
  writes nothing. Anything else is unusable: no JSON, `{}`, a missing or
  non-string `key_principle`, a principle under five words.
- A judgment is marked done (`principles_extracted_at`) only when no reply
  was unusable; the mark and the rows go in one transaction. With any
  unusable reply the usable rows are still written but the mark stays
  NULL, so **a judgment with rows and a NULL mark is a partial set**.
- An unusable reply, or an LLM call that raises (nothing written), counts
  as a failed attempt in `checkpoint_judgments_principles.json`. The
  judgment is retried on later builds, then quarantined for
  `JUDGMENTS_PRINCIPLES_RETRY_AFTER` after
  `JUDGMENTS_PRINCIPLES_MAX_RETRIES` failures. Three failed judgments in a
  row end the phase for that build.
- Every attempt deletes the judgment's `zeeker-llm` rows and writes the
  new set, so a retry corrects earlier rows. To redo a judgment, set its
  `principles_extracted_at` to NULL.

**Import path gotcha.** `citation_linker.py` imports `citation_rules` as
`resources.citation_rules` when the project root is on `sys.path` (tests,
scripts) and by bare name inside a build, where zeeker puts `resources/`
itself on the path. Tests that patch `summarization` for Phase 4 must
patch `judgments.summarization`, the module object `judgments` holds.

### Going live: Phase 4 (outside this repo)
1. **zeeker-sg/datasette `metadata.json`**: under
   `plugins.strip-columns.tables."zeeker-judgements"` add
   `"citation_principles": ["key_principle"]`. The plugin then strips the
   column from JSON, refuses CSV for the table and blocks the
   `citation_principles_fts*` tables.
2. **zeeker-sg/mcp `src/mcp_zeeker/config.py`**: add `"key_principle"` to
   `HEAVY_COLUMNS`, a `LIGHT_COLUMNS["zeeker-judgements.citation_principles"]`
   list without it, and a `CONTENT_POLICIES[("zeeker-judgements",
   "citation_principles")]` entry with `redistribution: "process-only"`
   (Crown Copyright, as for `judgments`).
3. Deploy both **before** the first build that writes `citation_principles`
   reaches S3.
4. Then the one-off import: `JUDGMENTS_LEGALCITE_IMPORT=1 uv run zeeker build
   judgments --setup-fts`. Extraction (4b) is on by default (decided
   2026-12-19 after the 10-judgment trial) and needs `LLM_BASE_URL`.

### Environment variables
Phase 1 + 2 need **none** for correctness — both are public-HTML crawls
reusing the same `httpx.Client`. Phase 3 needs `LLM_BASE_URL` to do
anything; without it Phase 3 skips gracefully. See `.env.example`.

The resource has a handful of operational knobs that default via env
vars (handy for smoke tests — no code edits required):

| Env var | Default | What it controls |
|---|---|---|
| `JUDGMENTS_MAX_PAGES_PER_RUN` | `50` | Phase 1: batch cap on listing pages per invocation. Set to `2` for smoke tests. |
| `JUDGMENTS_INCREMENTAL_STOP` | `5` | Phase 1: consecutive already-known IDs before early exit. |
| `JUDGMENTS_DELAY_BASE` | `1.5` | Phase 1: base sleep (s) between listing-page fetches. |
| `JUDGMENTS_DELAY_JITTER` | `0.5` | Phase 1: +/- jitter added to the base sleep. |
| `JUDGMENTS_EXTRACT_ENABLED` | `1` | Phase 2: set to `0` to run discovery only (skip enrichment). |
| `JUDGMENTS_EXTRACT_MAX_PER_RUN` | `50` | Phase 2: max docs enriched per `zeeker build`. |
| `JUDGMENTS_EXTRACT_MAX_RETRIES` | `3` | Phase 2: failures before a doc is quarantined. |
| `JUDGMENTS_EXTRACT_RETRY_AFTER` | `86400` | Phase 2: quarantine TTL in seconds (default 24h). |
| `JUDGMENTS_EXTRACT_DELAY_BASE` | `1.5` | Phase 2: base sleep (s) between detail-page fetches. |
| `JUDGMENTS_EXTRACT_DELAY_JITTER` | `0.5` | Phase 2: +/- jitter on the sleep. |
| `JUDGMENTS_SUMMARY_ENABLED` | `1` | Phase 3: set to `0` to skip summarisation. |
| `JUDGMENTS_SUMMARY_MAX_PER_RUN` | `50` | Phase 3: max docs summarised per `zeeker build`. |
| `JUDGMENTS_SUMMARY_MAX_BATCHES` | `20` | Phase 3: max rolling-pass batches per doc (wider batch_size for large docs). |
| `JUDGMENTS_SUMMARY_MAX_RETRIES` | `3` | Phase 3: primary-model failures before a doc escalates to the alt-model priority pool. |
| `JUDGMENTS_SUMMARY_HARD_FAIL_LIMIT` | `6` | Phase 3: TOTAL failures (primary + alt) before a doc is hard-quarantined instead of retried every build. |
| `JUDGMENTS_SUMMARY_RETRY_AFTER_HARD` | `604800` | Phase 3: hard-quarantine TTL in seconds (default 1 week) between attempts once a doc hits the hard-fail limit. |
| `JUDGMENTS_SUMMARY_MAX_INPUT_CHARS` | `32000` | Phase 3: char budget for composed LLM input (~8K tokens). |
| `LLM_BASE_URL` | *unset* | Phase 3: OpenAI-compatible endpoint. Unset → Phase 3 skips. |
| `LLM_API_KEY` | `not-needed` | Phase 3: optional for local servers; required for cloud. |
| `LLM_MODEL` | `llama3.1:8b` | Phase 3: any model the endpoint accepts. |
| `LLM_BASE_URL_2` | *unset* | Phase 3: alt endpoint for docs that hit the primary failure cap (count≥3). Unset → quarantine behaviour unchanged. |
| `LLM_API_KEY_2` | falls back to `LLM_API_KEY` | Phase 3: API key for the alt endpoint. |
| `LLM_MODEL_2` | same as `LLM_MODEL` | Phase 3: model name on the alt endpoint. |
| `JUDGMENTS_SUMMARY_MAX_BATCHES_ALT` | `5` | Phase 3: rolling-pass cap for alt-model calls. Fewer, wider batches (vs 20 for primary) — alt model handles more fragments per call. |
| `JUDGMENTS_SUMMARY_MAX_TOKENS_ALT` | `8192` | Phase 3: output token floor for alt-model calls. Raised above 4096 to handle wide-batch intermediate summaries and any thinking tokens the alt model uses. |
| `JUDGMENTS_SUMMARY_TEMPERATURE` | `0.0` | Phase 3: sampling temperature. 0.0 = deterministic extraction, no creativity. |
| `JUDGMENTS_SUMMARY_TOP_P` | `0.9` | Phase 3: nucleus sampling ceiling. Limits generation to top 90% probability mass. |
| `JUDGMENTS_SUMMARY_FREQUENCY_PENALTY` | `0.15` | Phase 3: reduces repetition of the same phrases across the summary. |
| `JUDGMENTS_SUMMARY_PRESENCE_PENALTY` | `0.1` | Phase 3: discourages restating the same concept in different wording. |
| `JUDGMENTS_SUMMARY_SEED` | `42` | Phase 3: fixed random seed. Re-run the same doc → identical output (for debugging). |
| `JUDGMENTS_SUMMARY_REPEAT_PENALTY` | `1.2` | Phase 3: Ollama-specific repetition suppression (via `extra_body`). |
| `JUDGMENTS_SUMMARY_TOP_K` | `20` | Phase 3: Ollama-specific token restriction (via `extra_body`). |
| `JUDGMENTS_LEGALCITE_IMPORT` | `0` | Phase 4a: set to `1` for the one build that imports SG-LegalCite. |
| `JUDGMENTS_LEGALCITE_CSV` | the dataset's CSV on Hugging Face | Phase 4a: local path or URL of `COMBINED_ALL_CASES_FINAL_V2.csv`. |
| `JUDGMENTS_LEGALCITE_MAX_ROWS` | `0` | Phase 4a: stop after N records (`0` = all). For smoke tests. |
| `JUDGMENTS_PRINCIPLES_ENABLED` | `1` | Phase 4b: set to `0` to skip extraction. Skips anyway when `LLM_BASE_URL` is unset. |
| `JUDGMENTS_PRINCIPLES_MAX_PER_RUN` | `5` | Phase 4b: judgments per build. Each costs up to `MAX_CITATIONS` + 1 LLM calls. |
| `JUDGMENTS_PRINCIPLES_SINCE` | `2026-01-01` | Phase 4b: earliest decision date in scope. Empty = also fill gaps inside 2000 to 2025. |
| `JUDGMENTS_PRINCIPLES_COURTS` | every court eLitigation publishes (16 codes: Supreme Court, State Courts, Family Justice Courts, tribunals) | Phase 4b: citing courts in scope. |
| `JUDGMENTS_PRINCIPLES_MAX_CITATIONS` | `40` | Phase 4b: cap on (citing fragment, cited case) pairs per judgment. |
| `JUDGMENTS_PRINCIPLES_CONTEXT` | `2` | Phase 4b: fragments of context either side of the citing fragment. |
| `JUDGMENTS_PRINCIPLES_MAX_RETRIES` | `3` | Phase 4b: failed builds before a judgment is quarantined. |
| `JUDGMENTS_PRINCIPLES_RETRY_AFTER` | `604800` | Phase 4b: quarantine TTL in seconds (1 week). |

### Operational notes
- **Phase 1 checkpointing:** state lives in
  `checkpoint_judgments_discovery.json` (gitignored). Resumes mid-archive
  across many runs; cleared automatically when the archive is exhausted
  OR when the daily incremental stop fires.
- **Phase 2 checkpointing:** failure state in
  `checkpoint_judgments_extraction.json` (gitignored). The **real**
  progress signal for enrichment is the DB query
  `SELECT COUNT(*) FROM judgments WHERE content_text IS NULL` — whatever
  isn't enriched yet still has NULL content. The checkpoint only tracks
  what's been *tried and failed*.
- **Batch-crawl pacing (Phase 1):** at defaults, ~50 pages ≈ 75s sleep +
  fetch/parse. Each run lands ~500 new records; ~22 runs cover the full
  archive.
- **Enrichment pacing (Phase 2):** at defaults, ~50 docs ≈ 85s per run.
  With a 10,588-doc backlog expect ~200 runs to drain. Set
  `JUDGMENTS_EXTRACT_MAX_PER_RUN` higher if the source is cooperating,
  lower (or `0` via `JUDGMENTS_EXTRACT_ENABLED=0`) if it's flaky.
- **Politeness:** single `httpx.Client` connection pool shared across
  phases, jittered 1–2s delay, 3-retry tenacity backoff, 5-failure
  circuit breaker with 60s cooldown. User-Agent identifies the bot. If
  Phase 1 trips the breaker, Phase 2 is skipped for that run (no point
  hammering a source that's already failing).
- **Build:** `uv run zeeker build judgments`. Re-invoke the same command
  to continue a batch crawl (checkpoint drives resume) and/or drain
  more of the enrichment backlog.
- **Single-fetch lifecycle (zeeker >= 0.9.0):** `fetch_data` runs exactly
  once per build — no module reload, no second fetch for fragment
  context — so Phases 2/3 run exactly once with no sentinel guards.
- **Status reporting (zeeker >= 0.9.0):** `fetch_data` sets
  `__zeeker_report__` with `extracted` / `summarised` /
  `extract_backlog` / `summary_backlog` counters (rendered on the
  `[OK]`/`[SKIP]` line and in `--json`), and raises
  `Skip("discovery aborted: …", kind="blocked")` when discovery aborted
  AND zero work happened in any phase — see RUNBOOK.md for the full
  status contract.

### Smoke test playbook
**Phase 1 (discovery only):**
1. `rm -f zeeker-judgements.db checkpoint_judgments_discovery.json && rm -rf .cache/`
2. `JUDGMENTS_EXTRACT_ENABLED=0 JUDGMENTS_MAX_PAGES_PER_RUN=2 JUDGMENTS_DELAY_BASE=1.0 uv run zeeker build judgments`
   — expect 20 records staged from pages 1–2, no `.cache/` created.
3. Re-run the same command — should resume from page 3, add 20 more
   records (40 total in DB), advance checkpoint to `last_page=4`.
4. Delete the checkpoint and re-run — the crawler should hit 5 known IDs
   on page 1 and exit in under a second ("steady-state mode"), then clear
   the checkpoint automatically.

**Phase 2 (enrichment) — run on top of step 4:**
1. `JUDGMENTS_EXTRACT_MAX_PER_RUN=3 uv run zeeker build judgments`
   — expect Phase 1 to hit steady-state on page 1, then Phase 2 to
   extract 3 judgments. `.cache/judgments_html/` and
   `.cache/judgments_extractions/` each get 3 files; `judgments` has 3
   rows with `has_content=1`; `judgments_fragments` is created and
   populated.
2. Re-run — picks 3 **different** docs (the NULL-content query skips
   the already-enriched rows).
3. Resume test: `rm -rf .cache/judgments_html/` then re-run — expect HTML
   to be re-fetched from server but DB state unchanged (extraction cache
   still pushes already-parsed rows).
4. Rule-change test: `rm -rf .cache/judgments_extractions/` (keep the
   HTML archive), reset a few rows with `UPDATE judgments SET
   content_text=NULL WHERE id IN (…)`, re-run — expect parsing from
   archived HTML, no server traffic.

**Unit + fixture tests:** `uv run pytest tests/` (71 tests, ~1s).

### Data source notes
- Catchwords (`subject_tags`) are hierarchical: `Subject — Topic — Sub —
  Question`. Stored as a JSON array per row so Datasette can facet / full-
  text search them. Use `json_extract(subject_tags, '$[0]')` or similar for
  queries.
- Case numbers can be multi-valued (e.g. `DC/OC 1154/2025 ( DC/AD 16/2026 )`
  has an embedded secondary reference). Stored verbatim from the listing,
  pipe-separated when multiple `a.case-num-link` elements exist.
- PDF URLs are stored percent-encoded because the underlying eLitigation
  endpoint embeds `[`, `]` and spaces from the citation into the path.

---

## Build monitoring

Operational knowledge — run narrative, status contract (Skip kinds,
`__zeeker_report__` counters), cadence and yield expectations, failure
modes, quarantine/checkpoint/cache recovery, and backlog SQL — lives in
**RUNBOOK.md**. Monitoring agents should read that file, not this one.
This file keeps development-specific guidance only.
