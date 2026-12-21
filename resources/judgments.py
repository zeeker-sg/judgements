"""
Singapore court judgments from eLitigation.

Source:   https://www.elitigation.sg/gd/
Scope:    ~10,588 judgments across SGCA, SGHC, SGHCA, SGHCF, SGHCR, SGDC,
          SGFC, SGMC + tribunals like SGCDT, SGSCT (back to 2000). The
          court code is parsed permissively from the URL — any SG[A-Z]+
          token is accepted.
Cadence:  Tier 4 one-shot batch for initial backfill; transitions to Tier 1
          daily incremental once the archive is fully discovered.

Four-phase pipeline runs in one fetch_data invocation per build
(fetch_data runs exactly once — zeeker >= 0.9.0 single-fetch lifecycle):

Phase 1 (discovery): scrape listing pages, persist catalog metadata
  (citation, case name, court, date, subject tags, source_url, pdf_url).
  ``content_text``, ``court_summary``, fragment rows stay NULL.

Phase 2 (enrichment): for each existing row with ``content_text IS NULL``,
  fetch the detail HTML at source_url, parse paragraphs/tables/footnotes
  via resources.extraction, archive raw HTML under ``.cache/judgments_html/``
  and parsed output under ``.cache/judgments_extractions/``, then
  ``existing_table.update()`` the row with content_text, court_summary,
  has_content, has_court_summary, fragment_count, extracted_at. Fragment
  rows are inserted in the same transaction; the disk caches survive any
  crash mid-run (atomic writes).

Phase 3 (summaries): AI research summary per enriched judgment
  (resources/summarization.py).

Phase 4 (citation principles): fills ``citation_principles`` with what each
  cited case is cited for. 4a imports the SG-LegalCite benchmark (2000 to
  2025, CC BY 4.0) once, on request; 4b extracts the same fields with an
  LLM for judgments the benchmark does not cover. See "PHASE 4" below.

Crawl strategy (shared)
-----------------------
- Single ``httpx.Client`` with connection pool, jittered 1-2s delay between
  requests, 3-attempt exponential-backoff retry on transient errors, and a
  circuit breaker that bails out with a saved checkpoint after 5 consecutive
  failures.

Phase-1 specifics
-----------------
- Pagination: URL-parameter Pattern A (?CurrentPage=N), 10 items/page.
- Checkpoint/resume: state in ``checkpoint_judgments_discovery.json``.
- Batch cap: ``MAX_PAGES_PER_RUN`` (~50 pages = a few minutes per run).
- Incremental stop: ``INCREMENTAL_STOP_THRESHOLD`` consecutive known IDs.

Phase-2 specifics
-----------------
- Batch cap: ``EXTRACT_MAX_PER_RUN`` (~50 docs per run by default; lower it
  if the source is flaky).
- Failure tracking: ``checkpoint_judgments_extraction.json`` records per-id
  failure count + last error + last attempt timestamp. After
  ``EXTRACT_MAX_RETRIES`` failures a doc is quarantined until
  ``EXTRACT_RETRY_AFTER`` seconds have passed, giving the source time to
  recover without blocking the rest of the backlog.
- Set ``JUDGMENTS_EXTRACT_ENABLED=0`` to run discovery only (useful during
  the initial Phase-1 archive crawl).
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin

import click

# Sibling modules in resources/ import directly: zeeker >= 0.9.0 puts this
# directory on sys.path while the module loads (top-level imports only).
import extraction
import extraction_cache
import httpx
import legalcite
import principles
import summarization
import summary_cache
from bs4 import BeautifulSoup
from citation_linker import Catalog
from extraction import ExtractionError
from sqlite_utils.db import Table
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)
from zeeker import Skip

# =============================================================================
# CONFIGURATION
# =============================================================================
BASE_URL = "https://www.elitigation.sg"
INDEX_PATH = "/gd/Home/Index"
INDEX_PARAMS = {
    "Filter": "SUPCT",
    "YearOfDecision": "All",
    "SortBy": "Date",
    "SortAscending": "False",
}
USER_AGENT = "ZeekerBot/1.0 (+https://data.zeeker.sg)"

# Crawl pacing (env-overridable so smoke tests don't require code edits)
MAX_PAGES_PER_RUN = int(os.environ.get("JUDGMENTS_MAX_PAGES_PER_RUN", "50"))
# Coverage floor: always fully scan the first N listing pages before the
# steady-state early exit is honoured. eLitigation publishes some judgments
# days/weeks after their decision date; they slot into the date-sorted
# listing at their decision-date position (below newer arrivals), so early
# pages can hold long runs of known IDs while deeper pages still hold
# unseen rows. 0 restores the old first-trip stop.
MIN_PAGES_PER_RUN = int(os.environ.get("JUDGMENTS_MIN_PAGES_PER_RUN", "10"))
if MIN_PAGES_PER_RUN > MAX_PAGES_PER_RUN:
    # The batch cap bounds the pages walked per run; the floor cannot exceed it.
    MIN_PAGES_PER_RUN = MAX_PAGES_PER_RUN
INCREMENTAL_STOP_THRESHOLD = int(os.environ.get("JUDGMENTS_INCREMENTAL_STOP", "5"))
REQUEST_DELAY_BASE = float(os.environ.get("JUDGMENTS_DELAY_BASE", "1.5"))
REQUEST_DELAY_JITTER = float(os.environ.get("JUDGMENTS_DELAY_JITTER", "0.5"))
REQUEST_TIMEOUT = 30.0
MAX_RETRIES = 3

# Circuit breaker
MAX_CONSECUTIVE_FAILURES = 5
CIRCUIT_BREAKER_COOLDOWN = 60.0

# State
CHECKPOINT_FILE = Path("checkpoint_judgments_discovery.json")
EXTRACTION_CHECKPOINT_FILE = Path("checkpoint_judgments_extraction.json")
SUMMARY_CHECKPOINT_FILE = Path("checkpoint_judgments_summary.json")

# Phase 2 knobs
EXTRACT_ENABLED = os.environ.get("JUDGMENTS_EXTRACT_ENABLED", "1") == "1"
EXTRACT_MAX_PER_RUN = int(os.environ.get("JUDGMENTS_EXTRACT_MAX_PER_RUN", "50"))
EXTRACT_MAX_RETRIES = int(os.environ.get("JUDGMENTS_EXTRACT_MAX_RETRIES", "3"))
EXTRACT_RETRY_AFTER = int(os.environ.get("JUDGMENTS_EXTRACT_RETRY_AFTER", "86400"))
EXTRACT_DELAY_BASE = float(os.environ.get("JUDGMENTS_EXTRACT_DELAY_BASE", "1.5"))
EXTRACT_DELAY_JITTER = float(os.environ.get("JUDGMENTS_EXTRACT_DELAY_JITTER", "0.5"))

# Phase 3 knobs
SUMMARY_ENABLED = os.environ.get("JUDGMENTS_SUMMARY_ENABLED", "1") == "1"
SUMMARY_MAX_PER_RUN = int(os.environ.get("JUDGMENTS_SUMMARY_MAX_PER_RUN", "50"))
SUMMARY_MAX_RETRIES = int(os.environ.get("JUDGMENTS_SUMMARY_MAX_RETRIES", "3"))
# Escalation ceiling: once a doc has failed this many times TOTAL (primary
# attempts + alt-model priority retries), it stops bypassing quarantine and
# only gets one attempt per SUMMARY_RETRY_AFTER_HARD window (default 1 week)
# instead of burning a Phase 3 slot every build.
SUMMARY_HARD_FAIL_LIMIT = int(os.environ.get("JUDGMENTS_SUMMARY_HARD_FAIL_LIMIT", "6"))
SUMMARY_RETRY_AFTER_HARD = int(os.environ.get("JUDGMENTS_SUMMARY_RETRY_AFTER_HARD", "604800"))
SUMMARY_MAX_INPUT_CHARS = int(os.environ.get("JUDGMENTS_SUMMARY_MAX_INPUT_CHARS", "32000"))

# Phase 4 knobs — citation_principles (see "PHASE 4" below).
# 4a, the SG-LegalCite import, is a one-off: it runs only in a build started
# with JUDGMENTS_LEGALCITE_IMPORT=1, and re-running it inserts nothing new.
LEGALCITE_IMPORT = os.environ.get("JUDGMENTS_LEGALCITE_IMPORT", "0") == "1"
# A local path or an http(s) URL. The default is the dataset's own file on
# Hugging Face (764 MB), downloaded once into LEGALCITE_CACHE_DIR.
LEGALCITE_CSV = os.environ.get("JUDGMENTS_LEGALCITE_CSV", "").strip() or legalcite.DATASET_URL
LEGALCITE_MAX_ROWS = int(os.environ.get("JUDGMENTS_LEGALCITE_MAX_ROWS", "0"))  # 0 = all
LEGALCITE_CACHE_DIR = Path(".cache/legalcite")
LEGALCITE_BATCH_SIZE = 2000

# 4b, extraction for judgments the snapshot does not cover, runs every build.
PRINCIPLES_ENABLED = os.environ.get("JUDGMENTS_PRINCIPLES_ENABLED", "1") == "1"
# Judgments per build. Each costs one LLM call per citing paragraph (capped
# by PRINCIPLES_MAX_CITATIONS) plus one for the facts extract.
PRINCIPLES_MAX_PER_RUN = int(os.environ.get("JUDGMENTS_PRINCIPLES_MAX_PER_RUN", "5"))
# Only judgments decided on or after this date. SG-LegalCite covers 2000 to
# 2025, so the default extends it forward; set to "" to also fill the
# judgments inside that span which the snapshot left out.
PRINCIPLES_SINCE = os.environ.get("JUDGMENTS_PRINCIPLES_SINCE", "2026-01-01").strip()
# Every court eLitigation publishes: the Supreme Court (as in the benchmark),
# the State Courts, the Family Justice Courts and the State Courts tribunals.
DEFAULT_PRINCIPLES_COURTS = (
    "SGCA,SGCAI,SGHCA,SGAD,SGHC,SGHCI,SGHCF,SGHCR," "SGDC,SGMC,SGPHC,SGFC,SGYC,SGECT,SGSCT,SGCDT"
)
PRINCIPLES_COURTS = [
    c.strip().upper()
    for c in os.environ.get("JUDGMENTS_PRINCIPLES_COURTS", DEFAULT_PRINCIPLES_COURTS).split(",")
    if c.strip()
]
PRINCIPLES_MAX_CITATIONS = int(os.environ.get("JUDGMENTS_PRINCIPLES_MAX_CITATIONS", "40"))
PRINCIPLES_CONTEXT = int(os.environ.get("JUDGMENTS_PRINCIPLES_CONTEXT", "2"))
PRINCIPLES_MAX_RETRIES = int(os.environ.get("JUDGMENTS_PRINCIPLES_MAX_RETRIES", "3"))
PRINCIPLES_RETRY_AFTER = int(os.environ.get("JUDGMENTS_PRINCIPLES_RETRY_AFTER", "604800"))
# Stop the phase after this many judgments fail in a row: the endpoint is
# down or the model is not returning usable replies, and the rest of the
# batch would only fail the same way.
PRINCIPLES_MAX_CONSECUTIVE_FAILURES = 3
PRINCIPLES_CHECKPOINT_FILE = Path("checkpoint_judgments_principles.json")

_PHASE3_PROGRESS_FILE = Path(__file__).parent.parent / "phase3_progress.jsonl"


def _phase3_log(entry: dict) -> None:
    """Append one JSON line to the Phase 3 progress file (for real-time monitoring)."""
    try:
        with open(_PHASE3_PROGRESS_FILE, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
            fh.flush()
    except OSError:
        pass


# Parsing — court alternation is permissive because eLitigation emits codes
# beyond the "canonical six" (SGHCA appellate division, SGHCR registrar
# appeals, SGCDT community disputes tribunal, SGSCT small claims tribunal,
# etc). Any /gd/s/YYYY_SGXXX_N URL yields SGXXX as the court.
CITATION_RE = re.compile(r"\[(\d{4})\]\s*(SG[A-Z]+)\s*(\d+)")
COURT_FROM_URL_RE = re.compile(r"/gd/s/\d{4}_(SG[A-Z]+)_\d+", re.IGNORECASE)
TOTAL_PAGES_RE = re.compile(r"CurrentPage=(\d+)")
DATE_PARAM_RE = re.compile(r'DecisionDate:"(\d{4}-\d{2}-\d{2})"')
VISIBLE_DATE_RE = re.compile(r"Decision Date:\s*(\d{1,2}\s+\w+\s+\d{4})")


# =============================================================================
# HELPERS
# =============================================================================
def make_id(*elements: str) -> str:
    joined = "|".join(str(e) for e in elements)
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def polite_sleep(base: float = REQUEST_DELAY_BASE, jitter: float = REQUEST_DELAY_JITTER) -> None:
    delay = base + random.uniform(-jitter, jitter)
    time.sleep(max(0.1, delay))


class CircuitBreaker:
    def __init__(
        self,
        max_failures: int = MAX_CONSECUTIVE_FAILURES,
        cooldown: float = CIRCUIT_BREAKER_COOLDOWN,
    ):
        self.max_failures = max_failures
        self.cooldown = cooldown
        self.consecutive_failures = 0
        self.total_failures = 0
        self.total_successes = 0

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.total_successes += 1

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        self.total_failures += 1

    @property
    def is_open(self) -> bool:
        return self.consecutive_failures >= self.max_failures

    def wait_if_needed(self) -> None:
        if self.is_open:
            click.echo(
                f"Circuit breaker: {self.consecutive_failures} consecutive failures. "
                f"Cooling down for {self.cooldown:.0f}s.",
                err=True,
            )
            time.sleep(self.cooldown)
            self.consecutive_failures = 0

    def summary(self) -> str:
        total = self.total_successes + self.total_failures
        return f"{self.total_successes}/{total} pages succeeded, {self.total_failures} failed"


def load_checkpoint() -> dict:
    if CHECKPOINT_FILE.exists():
        data = json.loads(CHECKPOINT_FILE.read_text())
        click.echo(
            f"Resuming discovery: next page is {data.get('last_page', 0) + 1}, "
            f"{len(data.get('items_collected', []))} items pending from prior runs"
        )
        return data
    return {"last_page": 0, "items_collected": [], "total_pages": None}


def save_checkpoint(state: dict) -> None:
    CHECKPOINT_FILE.write_text(json.dumps(state, indent=2, default=str))


def clear_checkpoint() -> None:
    if CHECKPOINT_FILE.exists():
        CHECKPOINT_FILE.unlink()
        click.echo("Checkpoint cleared — discovery complete")


def create_client() -> httpx.Client:
    return httpx.Client(
        timeout=REQUEST_TIMEOUT,
        limits=httpx.Limits(max_connections=5, max_keepalive_connections=3),
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        follow_redirects=True,
    )


@retry(
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential(multiplier=2, min=1, max=10),
    retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError)),
    reraise=True,
)
def _fetch_listing(client: httpx.Client, url: str, params: dict) -> httpx.Response:
    response = client.get(url, params=params)
    # Retry 5xx and network errors; let 4xx surface without retry.
    if 500 <= response.status_code < 600:
        response.raise_for_status()
    return response


def detect_total_pages(html: str) -> Optional[int]:
    """Parse the pagination 'Last' link to discover total page count."""
    soup = BeautifulSoup(html, "lxml")
    last_link = soup.select_one(".pagination .PagedList-skipToLast a")
    if last_link is None or not last_link.get("href"):
        return None
    match = TOTAL_PAGES_RE.search(last_link["href"])
    return int(match.group(1)) if match else None


def parse_decision_date(card) -> str:
    """Extract ISO-8601 decision date from the card, preferring the machine-readable attribute."""
    date_link = card.select_one("a.decision-date-link")
    if date_link is None:
        return ""
    dsp = date_link.get("data-searchparam", "")
    match = DATE_PARAM_RE.search(dsp)
    if match:
        return match.group(1)
    # Fallback: parse visible "Decision Date: 17 Apr 2026" text
    txt = date_link.get_text(" ", strip=True)
    vis = VISIBLE_DATE_RE.search(txt)
    if vis:
        try:
            return datetime.strptime(vis.group(1), "%d %b %Y").date().isoformat()
        except ValueError:
            return ""
    return ""


def parse_court_from_url(source_url: str, citation: str = "") -> str:
    match = COURT_FROM_URL_RE.search(source_url)
    if match:
        return match.group(1).upper()
    # 2026-11: a few slugs don't match the URL pattern — e.g.
    # /gd/s/2013_SGHC115_ (source-side citation typo "[2013] SGHC115").
    # Fall back to the citation's court token so court faceting stays clean.
    cm = CITATION_RE.search(citation or "")
    return cm.group(2).upper() if cm else ""


def build_pdf_url(citation: str) -> str:
    """Build authoritative PDF URL from citation like '[2026] SGDC 136'.

    The PDF endpoint is /gd/gd/<citation>/pdf — the citation segment contains
    brackets and spaces, which must be percent-encoded for the URL to be
    valid for a plain HTTP client.
    """
    cm = CITATION_RE.search(citation)
    if cm is None:
        return ""
    year, court, number = cm.group(1), cm.group(2), cm.group(3)
    cit_slug = f"[{year}] {court} {number}"
    return urljoin(BASE_URL, f"/gd/gd/{quote(cit_slug, safe='')}/pdf")


def parse_listing_page(html: str) -> List[Dict[str, Any]]:
    """Extract judgment records from a listing page's HTML."""
    soup = BeautifulSoup(html, "lxml")
    items: List[Dict[str, Any]] = []
    now = datetime.now().isoformat()

    for card in soup.select("div.card.col-12"):
        title_link = card.select_one("a.gd-heardertext")
        if title_link is None or not title_link.get("href"):
            continue

        href = title_link["href"].strip()
        source_url = urljoin(BASE_URL, href)
        case_name = title_link.get_text(strip=True)
        if not case_name:
            continue

        citation_el = card.select_one("a.citation-num-link span.gd-addinfo-text")
        citation = ""
        if citation_el is not None:
            citation = citation_el.get_text(strip=True).rstrip("|").strip()

        decision_date = parse_decision_date(card)

        case_numbers = " | ".join(
            el.get_text(strip=True)
            for el in card.select("a.case-num-link")
            if el.get_text(strip=True)
        )

        subject_tags: List[str] = []
        for cw in card.select(".gd-catchword-container a.gd-cw"):
            text = cw.get_text(strip=True)
            if not text:
                continue
            # Catchwords are shown like "[Foo — Bar]"; strip the outer brackets.
            if text.startswith("[") and text.endswith("]"):
                text = text[1:-1].strip()
            subject_tags.append(text)

        items.append(
            {
                "id": make_id(source_url),
                "citation": citation,
                "case_name": case_name,
                "case_numbers": case_numbers,
                "decision_date": decision_date,
                "court": parse_court_from_url(source_url, citation),
                "subject_tags": json.dumps(subject_tags, ensure_ascii=False),
                "source_url": source_url,
                "pdf_url": build_pdf_url(citation),
                "content_text": None,
                "court_summary": None,
                "summary": None,
                "created_at": now,
            }
        )

    return items


# =============================================================================
# PHASE 2 — ENRICHMENT (helpers)
# =============================================================================
# The extraction checkpoint records per-judgment failure state so the
# source's flakiness doesn't spin forever on the same broken doc.
# Shape:
#   {
#     "failures": {
#       "<judgment_id>": {
#         "count": int,
#         "last_error": str,
#         "last_attempt": "YYYY-MM-DDTHH:MM:SS"
#       }, ...
#     }
#   }


def load_extraction_state() -> dict:
    if EXTRACTION_CHECKPOINT_FILE.exists():
        try:
            return json.loads(EXTRACTION_CHECKPOINT_FILE.read_text())
        except json.JSONDecodeError:
            click.echo("Extraction checkpoint was corrupt — starting fresh.", err=True)
    return {"failures": {}}


def save_extraction_state(state: dict) -> None:
    tmp = EXTRACTION_CHECKPOINT_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    os.replace(tmp, EXTRACTION_CHECKPOINT_FILE)


def _record_extraction_failure(state: dict, jid: str, err: Exception) -> None:
    failures = state.setdefault("failures", {})
    entry = failures.setdefault(jid, {"count": 0, "last_error": "", "last_attempt": ""})
    entry["count"] = int(entry.get("count", 0)) + 1
    entry["last_error"] = f"{type(err).__name__}: {err}"[:500]
    entry["last_attempt"] = datetime.now().isoformat(timespec="seconds")


def _clear_extraction_failure(state: dict, jid: str) -> None:
    failures = state.get("failures", {})
    if jid in failures:
        del failures[jid]


def _is_quarantined(state: dict, jid: str, now: datetime) -> bool:
    entry = state.get("failures", {}).get(jid)
    if entry is None:
        return False
    if int(entry.get("count", 0)) < EXTRACT_MAX_RETRIES:
        return False
    last_attempt_str = entry.get("last_attempt") or ""
    try:
        last_attempt = datetime.fromisoformat(last_attempt_str)
    except ValueError:
        return False
    age_seconds = (now - last_attempt).total_seconds()
    return age_seconds < EXTRACT_RETRY_AFTER


class MaintenancePageError(Exception):
    """eLitigation served its ":: Maintenance Notice ::" stub with HTTP 200.

    During maintenance windows the site answers every detail-page request
    with an ~818-byte notice page (title ``:: eLitigation - Maintenance
    Notice ::``) and a 200 status. A 2026-11 survey found 16 such windows
    between Jul and Oct 2026 that poisoned 525 rows as permanently
    has_content=0 before this detection existed. Deliberately NOT an
    ``httpx.RequestError``: retrying within seconds never helps, and the
    per-doc failure counter + quarantine already handle later retries.
    """


@retry(
    stop=stop_after_attempt(MAX_RETRIES),
    wait=wait_exponential(multiplier=2, min=1, max=10),
    retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError)),
    reraise=True,
)
def _fetch_detail(client: httpx.Client, url: str) -> str:
    """Fetch a detail-page HTML with the same retry policy as Phase 1."""
    response = client.get(url)
    if 500 <= response.status_code < 600:
        response.raise_for_status()
    if response.status_code >= 400:
        # 404 on a source_url means the judgment was removed — raise so
        # the caller can record a structural failure and quarantine.
        response.raise_for_status()
    text = response.text
    # Maintenance stubs are 818 bytes, so the marker sits well inside the
    # document head on stub pages; real judgment pages never carry it there.
    if "eLitigation - Maintenance Notice" in text[:2000]:
        raise MaintenancePageError(f"maintenance stub served for {url}")
    return text


PHASE2_ADDED_COLUMNS = {
    "has_content": int,
    "has_court_summary": int,
    "fragment_count": int,
    "extracted_at": str,
}

# Phase 3 column additions. ``summary`` is already present from Phase 1
# (initialized to NULL in ``parse_listing_page``), so only the timestamp
# is genuinely new.
PHASE3_ADDED_COLUMNS = {
    "summary_generated_at": str,
}

FRAGMENT_COLUMNS = {
    "id": str,
    "judgment_id": str,
    "ordinal": int,
    "paragraph_number": int,
    "class_name": str,
    "section_heading": str,
    "content_text": str,
    "html_raw": str,
    "footnote_text": str,
    "has_footnotes": int,
    "has_table": int,
    "has_figure": int,
    "figure_src": str,
    "figure_descriptions": str,
}
FRAGMENTS_TABLE_NAME = "judgments_fragments"


def _ensure_phase2_columns(table: Table) -> None:
    """Idempotently add Phase-2 columns to the judgments table.

    Zeeker builds the initial schema without a declared primary key
    (just the implicit rowid), so sqlite_utils ``table.update`` by the
    ``id`` value fails with NotFoundError. We do our own column
    management + ``UPDATE … WHERE id = ?`` in raw SQL.
    """
    existing = set(table.columns_dict)
    for name, col_type in PHASE2_ADDED_COLUMNS.items():
        if name not in existing:
            table.add_column(name, col_type)


def _ensure_fragments_table(db) -> Table:
    """Create ``judgments_fragments`` with an explicit schema if missing.

    Done here (not via a fetch_fragments_data first-row inference) so
    Phase 2 can write fragments in the same transaction as the main-row
    UPDATE — zeeker skips the fragment-fetch pipeline when fetch_data
    returns no new rows, which happens on every steady-state daily
    backfill run.
    """
    if FRAGMENTS_TABLE_NAME not in db.table_names():
        db[FRAGMENTS_TABLE_NAME].create(FRAGMENT_COLUMNS, pk="id")
    db.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{FRAGMENTS_TABLE_NAME}_judgment_id"
        f" ON {FRAGMENTS_TABLE_NAME}(judgment_id)"
    )
    return db[FRAGMENTS_TABLE_NAME]


def _count_where(table: Optional[Table], where: str) -> int:
    """Row count for a WHERE clause; 0 when the table/columns don't exist yet."""
    if table is None:
        return 0
    try:
        return table.count_where(where)
    except Exception:
        return 0


def _update_row(table: Table, jid: str, updates: Dict[str, Any]) -> None:
    """``UPDATE judgments SET <cols> WHERE id = ?`` — works regardless of PK."""
    if not updates:
        return
    cols = list(updates.keys())
    placeholders = ", ".join(f'"{c}" = ?' for c in cols)
    params = [updates[c] for c in cols] + [jid]
    table.db.execute(f'UPDATE "{table.name}" SET {placeholders} WHERE id = ?', params)


def _insert_fragments(db, fragments: List[Dict[str, Any]]) -> int:
    """Insert fragment rows, ignoring duplicates by PK.

    Returns the number of rows actually inserted (sqlite_utils reports
    total_changes, which reflects ignored rows as 0 changes).
    """
    if not fragments:
        return 0
    table = _ensure_fragments_table(db)
    before = db.conn.total_changes
    # ignore=True → INSERT OR IGNORE, so re-runs after a crash don't
    # collide on the deterministic PKs we compose in extraction.py.
    table.insert_all(fragments, ignore=True, alter=False)
    return db.conn.total_changes - before


def _push_cached_extraction_to_db(existing_table: Table, jid: str, cached: Dict[str, Any]) -> None:
    """Update main row + insert fragments from an already-cached extraction."""
    if cached.get("extraction_status", "").startswith("empty"):
        _update_row(
            existing_table,
            jid,
            {
                "content_text": "",
                "court_summary": "",
                "has_content": 0,
                "has_court_summary": 0,
                "fragment_count": 0,
                "extracted_at": cached.get("extracted_at") or "",
            },
        )
        return
    _update_row(
        existing_table,
        jid,
        {
            "content_text": cached.get("content_text") or "",
            "court_summary": cached.get("court_summary") or "",
            "has_content": 1 if cached.get("has_content") else 0,
            "has_court_summary": 1 if cached.get("has_court_summary") else 0,
            "fragment_count": len(cached.get("fragments") or []),
            "extracted_at": cached.get("extracted_at") or "",
        },
    )
    _insert_fragments(existing_table.db, cached.get("fragments") or [])


def _enrich_row(
    client: httpx.Client,
    row: Dict[str, Any],
    existing_table: Table,
    breaker: CircuitBreaker,
) -> Tuple[str, Optional[str]]:
    """Extract + update one judgment row. Returns ``(status, detail)``.

    Status is one of: ``ok`` (content populated), ``empty`` (extraction
    ran but divJudgement was missing/empty; row marked has_content=False
    so we won't retry), or ``http_error`` (transient fetch failure;
    caller bumps failure counter).
    """
    jid = row["id"]
    source_url = row["source_url"]

    # Fast path: cached extraction from an earlier run that crashed
    # before the DB write. Push it to the DB without re-parsing.
    cached = extraction_cache.read_extraction(jid)
    if cached is not None:
        _push_cached_extraction_to_db(existing_table, jid, cached)
        if cached.get("extraction_status", "").startswith("empty"):
            return "empty", "cached"
        frag_n = len(cached.get("fragments") or [])
        return "ok", f"{frag_n} frags (cached)"

    # 1. Load HTML — either from disk cache or by fetching.
    html = extraction_cache.read_html(jid)
    if html is None:
        breaker.wait_if_needed()
        try:
            html = _fetch_detail(client, source_url)
            breaker.record_success()
        except Exception as exc:
            breaker.record_failure()
            return "http_error", f"{type(exc).__name__}: {exc}"
        extraction_cache.write_html_atomic(jid, html)
        polite_sleep(EXTRACT_DELAY_BASE, EXTRACT_DELAY_JITTER)

    # 2. Parse. Empty body is a structural failure we want to remember.
    try:
        extracted = extraction.extract_judgment(html, jid)
    except ExtractionError as exc:
        empty_iso = datetime.now().isoformat(timespec="seconds")
        empty_payload = {
            "judgment_id": jid,
            "extracted_at": empty_iso,
            "content_text": "",
            "court_summary": "",
            "has_content": False,
            "has_court_summary": False,
            "fragments": [],
            "extraction_status": f"empty: {exc}",
        }
        extraction_cache.write_extraction_atomic(jid, empty_payload)
        _update_row(
            existing_table,
            jid,
            {
                "content_text": "",
                "court_summary": "",
                "has_content": 0,
                "has_court_summary": 0,
                "fragment_count": 0,
                "extracted_at": empty_iso,
            },
        )
        return "empty", str(exc)

    now_iso = datetime.now().isoformat(timespec="seconds")
    payload = {
        "judgment_id": jid,
        "extracted_at": now_iso,
        "content_text": extracted.content_text,
        "court_summary": extracted.court_summary,
        "has_content": extracted.has_content,
        "has_court_summary": extracted.has_court_summary,
        "fragments": extracted.fragments,
        "extraction_status": "ok",
    }
    extraction_cache.write_extraction_atomic(jid, payload)

    _update_row(
        existing_table,
        jid,
        {
            "content_text": extracted.content_text,
            "court_summary": extracted.court_summary,
            "has_content": 1 if extracted.has_content else 0,
            "has_court_summary": 1 if extracted.has_court_summary else 0,
            "fragment_count": len(extracted.fragments),
            "extracted_at": now_iso,
        },
    )
    _insert_fragments(existing_table.db, extracted.fragments)
    return "ok", (
        f"{len(extracted.fragments)} frags, "
        f"{sum(1 for f in extracted.fragments if f['has_footnotes'])} w/fn"
    )


def _phase2_stats(**overrides: int) -> Dict[str, int]:
    stats = {"extracted": 0, "empty": 0, "failed": 0, "quarantined": 0, "backlog": 0}
    stats.update(overrides)
    return stats


def _run_phase2(
    client: httpx.Client,
    existing_table: Optional[Table],
    breaker: CircuitBreaker,
) -> Dict[str, int]:
    """Drain part of the enrichment backlog. Returns this run's counters.

    Keys: ``extracted`` (rows populated), ``empty`` (structurally empty
    pages marked done), ``failed``, ``quarantined`` (skipped), and
    ``backlog`` (NULL-content rows still remaining in the DB).
    """
    backlog = _count_where(existing_table, "content_text IS NULL")
    if not EXTRACT_ENABLED:
        click.echo("Phase 2: disabled (JUDGMENTS_EXTRACT_ENABLED=0) — skipping.")
        return _phase2_stats(backlog=backlog)
    if existing_table is None:
        # Fresh DB with no Phase 1 rows yet — nothing to enrich.
        return _phase2_stats()
    if breaker.is_open:
        click.echo("Phase 2: circuit breaker open from Phase 1 — skipping.", err=True)
        return _phase2_stats(backlog=backlog)

    _ensure_phase2_columns(existing_table)

    # Index created_at so sg-law-cookies / Datasette timestamp queries don't
    # time out on the 10k+ row table (unindexed sort = full table scan).
    existing_table.db.execute(
        "CREATE INDEX IF NOT EXISTS idx_judgments_created_at ON judgments(created_at)"
    )
    # Index decision_date for the same reason: the public browse page
    # (data.zeeker.sg/zeeker-judgements/judgments) lists rows ordered by
    # decision_date DESC. Without this index the default listing
    # (SELECT rowid, * ... ORDER BY decision_date DESC LIMIT 101) full-scans
    # and sorts the multi-GB table, intermittently exceeding datasette's
    # sql_time_limit_ms → 400 "SQL query took too long" → frontend 503s
    # (observed since Jul 2026, see datasette-500-favicon-csv-errors).
    existing_table.db.execute(
        "CREATE INDEX IF NOT EXISTS idx_judgments_decision_date ON judgments(decision_date)"
    )

    state = load_extraction_state()
    now = datetime.now()

    # Query all rows with NULL content_text, ordered most recent first
    # (fresh judgments matter more to users; backfill oldest last).
    candidates: List[Dict[str, Any]] = list(
        existing_table.rows_where("content_text IS NULL", order_by="decision_date DESC")
    )
    remaining_total = len(candidates)
    if remaining_total == 0:
        click.echo("Phase 2: no rows need enrichment.")
        return _phase2_stats()

    click.echo(
        f"Phase 2: enriching up to {EXTRACT_MAX_PER_RUN} / {remaining_total} "
        f"remaining (EXTRACT_MAX_RETRIES={EXTRACT_MAX_RETRIES}, "
        f"EXTRACT_RETRY_AFTER={EXTRACT_RETRY_AFTER}s)"
    )

    successes = 0
    structurally_empty = 0
    transient_failures = 0
    skipped_quarantined = 0
    attempted = 0
    aborted = False

    try:
        for row in candidates:
            if attempted >= EXTRACT_MAX_PER_RUN:
                break
            if breaker.is_open:
                click.echo("Phase 2: circuit breaker tripped — stopping early.", err=True)
                aborted = True
                break
            jid = row["id"]
            if _is_quarantined(state, jid, now):
                skipped_quarantined += 1
                continue
            attempted += 1
            label = f"[{row.get('court') or '?'}] {row.get('citation') or jid}"
            try:
                status, detail = _enrich_row(client, row, existing_table, breaker)
            except Exception as exc:  # defensive — should be rare
                transient_failures += 1
                _record_extraction_failure(state, jid, exc)
                click.echo(
                    f"  {attempted}/{EXTRACT_MAX_PER_RUN} {label} → UNEXPECTED: {exc}", err=True
                )
                save_extraction_state(state)
                continue

            if status == "ok":
                successes += 1
                _clear_extraction_failure(state, jid)
                click.echo(f"  {attempted}/{EXTRACT_MAX_PER_RUN} {label} → {detail}")
            elif status == "empty":
                structurally_empty += 1
                _clear_extraction_failure(state, jid)  # structural, not transient
                click.echo(f"  {attempted}/{EXTRACT_MAX_PER_RUN} {label} → empty ({detail})")
            else:  # http_error
                transient_failures += 1
                fake = RuntimeError(detail or "http error")
                _record_extraction_failure(state, jid, fake)
                click.echo(
                    f"  {attempted}/{EXTRACT_MAX_PER_RUN} {label} → fetch failed: {detail}",
                    err=True,
                )
            save_extraction_state(state)
    except KeyboardInterrupt:
        click.echo("Phase 2 interrupted — state saved", err=True)
        save_extraction_state(state)
        raise

    remaining = remaining_total - successes - structurally_empty
    counts = (
        f"{successes} extracted, {structurally_empty} empty-body, "
        f"{transient_failures} fetch-failed, {skipped_quarantined} quarantined; "
        f"{remaining} NULL-content rows "
        f"remain in DB."
    )
    if aborted:
        click.echo(f"Phase 2 ABORTED (circuit breaker): {counts}", err=True)
    else:
        click.echo(f"Phase 2 complete: {counts}")
    return _phase2_stats(
        extracted=successes,
        empty=structurally_empty,
        failed=transient_failures,
        quarantined=skipped_quarantined,
        backlog=remaining,
    )


# =============================================================================
# PHASE 3 — AI SUMMARIES (helpers)
# =============================================================================
# Summary checkpoint mirrors the Phase 2 shape so the helper code stays
# symmetric. Duplication (load/save/record/clear/is_quarantined) is
# preferred over a generic abstraction because the two phases already
# diverge on a few small things (error sources, quarantine messages,
# column names) and the extra shared-code ceremony outweighs the savings.


def load_summary_state() -> dict:
    if SUMMARY_CHECKPOINT_FILE.exists():
        try:
            return json.loads(SUMMARY_CHECKPOINT_FILE.read_text())
        except json.JSONDecodeError:
            click.echo("Summary checkpoint was corrupt — starting fresh.", err=True)
    return {"failures": {}}


def save_summary_state(state: dict) -> None:
    tmp = SUMMARY_CHECKPOINT_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    os.replace(tmp, SUMMARY_CHECKPOINT_FILE)


def _record_summary_failure(state: dict, jid: str, err: Exception) -> None:
    failures = state.setdefault("failures", {})
    entry = failures.setdefault(jid, {"count": 0, "last_error": "", "last_attempt": ""})
    entry["count"] = int(entry.get("count", 0)) + 1
    entry["last_error"] = f"{type(err).__name__}: {err}"[:500]
    entry["last_attempt"] = datetime.now().isoformat(timespec="seconds")


def _clear_summary_failure(state: dict, jid: str) -> None:
    failures = state.get("failures", {})
    if jid in failures:
        del failures[jid]


def _is_summary_quarantined(state: dict, jid: str, now: datetime) -> bool:
    """Escalating quarantine — three tiers by total failure count:

    - ``count < SUMMARY_MAX_RETRIES``: never quarantined; retried with the
      primary model each build.
    - ``SUMMARY_MAX_RETRIES <= count < SUMMARY_HARD_FAIL_LIMIT``: never
      quarantined; these are the priority pool that deliberately bypasses
      any TTL so the alt endpoint gets its retries.
    - ``count >= SUMMARY_HARD_FAIL_LIMIT``: both endpoints have had their
      chances — hard-quarantined for SUMMARY_RETRY_AFTER_HARD (default
      1 week) after the last attempt, so a persistently failing doc stops
      burning a Phase 3 slot every build (issue #3).
    """
    entry = state.get("failures", {}).get(jid)
    if entry is None:
        return False
    if int(entry.get("count", 0)) < SUMMARY_HARD_FAIL_LIMIT:
        return False
    last_attempt_str = entry.get("last_attempt") or ""
    try:
        last_attempt = datetime.fromisoformat(last_attempt_str)
    except ValueError:
        return False
    return (now - last_attempt).total_seconds() < SUMMARY_RETRY_AFTER_HARD


def _ensure_phase3_columns(table: Table) -> None:
    existing = set(table.columns_dict)
    for name, col_type in PHASE3_ADDED_COLUMNS.items():
        if name not in existing:
            table.add_column(name, col_type)


def _summarise_row(
    row: Dict[str, Any],
    existing_table: Table,
    client,
    model: str,
    *,
    endpoint: str = "",
) -> Tuple[str, Optional[str]]:
    """Generate + persist a summary for one row. Returns ``(status, detail)``.

    Status is one of: ``ok``, ``cached`` (re-used disk cache from a
    previous crashed-mid-run), or ``error`` (LLM failure; caller bumps
    failure counter).
    """
    jid = row["id"]

    # Fast path: previous run wrote the cache but crashed before the DB
    # UPDATE. Push to DB without calling the LLM again.
    cached = summary_cache.read_summary(jid)
    if cached is not None and cached.get("summary"):
        _update_row(
            existing_table,
            jid,
            {
                "summary": cached["summary"],
                "summary_generated_at": cached.get("generated_at")
                or datetime.now().isoformat(timespec="seconds"),
            },
        )
        existing_table.db.conn.commit()
        return "cached", None

    fragments = (
        list(
            existing_table.db[FRAGMENTS_TABLE_NAME].rows_where(
                "judgment_id = ?", [jid], order_by="ordinal"
            )
        )
        if FRAGMENTS_TABLE_NAME in existing_table.db.table_names()
        else []
    )

    try:
        summary_text = summarization.rolling_summarise(row, fragments, model, client)
    except Exception as exc:
        return "error", f"{type(exc).__name__}: {exc}"

    if not summary_text:
        return "error", "empty response"

    # Smell test: reject obviously bad summaries before persisting.
    frag_count = row.get("fragment_count") or len(fragments)
    result = summarization.smell_test(summary_text, fragment_count=frag_count)
    if not result["passed"]:
        return "error", f"smell_test: {'; '.join(result['issues'])}"

    now_iso = datetime.now().isoformat(timespec="seconds")
    endpoint = endpoint or os.environ.get("LLM_BASE_URL", "")
    summary_cache.write_summary_atomic(
        jid,
        {
            "judgment_id": jid,
            "generated_at": now_iso,
            "model": model,
            "endpoint": endpoint,
            "frags_total": len(fragments),
            "summary": summary_text,
        },
    )
    _update_row(
        existing_table,
        jid,
        {"summary": summary_text, "summary_generated_at": now_iso},
    )
    existing_table.db.conn.commit()
    return "ok", f"{len(summary_text)} chars"


def _phase3_stats(**overrides: int) -> Dict[str, int]:
    stats = {"summarised": 0, "cached": 0, "failed": 0, "quarantined": 0, "backlog": 0}
    stats.update(overrides)
    return stats


def _run_phase3(existing_table: Optional[Table]) -> Dict[str, int]:
    """Drain part of the summarisation backlog. Returns this run's counters.

    Keys: ``summarised`` (fresh LLM summaries), ``cached`` (recovered from
    disk cache), ``failed``, ``quarantined`` (skipped), and ``backlog``
    (enriched rows still lacking a summary).
    """
    backlog = _count_where(existing_table, "has_content = 1 AND summary IS NULL")
    if not SUMMARY_ENABLED:
        click.echo("Phase 3: disabled (JUDGMENTS_SUMMARY_ENABLED=0) — skipping.")
        return _phase3_stats(backlog=backlog)
    if existing_table is None:
        return _phase3_stats()

    client = summarization.make_client()
    if client is None:
        click.echo("Phase 3: LLM not configured (LLM_BASE_URL unset) — skipping.")
        return _phase3_stats(backlog=backlog)

    client_alt = summarization.make_client_alt()
    _ensure_phase3_columns(existing_table)
    model = summarization.resolve_model()
    model_alt = summarization.resolve_model_alt()

    state = load_summary_state()
    now = datetime.now()

    all_candidates: List[Dict[str, Any]] = list(
        existing_table.rows_where(
            "has_content = 1 AND summary IS NULL",
            order_by="decision_date DESC",
        )
    )
    remaining_total = len(all_candidates)
    if remaining_total == 0:
        click.echo("Phase 3: no rows need summarisation.")
        return _phase3_stats()

    # Priority queue: escalated docs (fail_count >= SUMMARY_MAX_RETRIES) fill first,
    # then date-ordered fresh docs. Escalated docs are retried on the alt endpoint
    # and bypass any TTL — until they hit SUMMARY_HARD_FAIL_LIMIT total failures,
    # after which the loop's hard-quarantine check skips them for
    # SUMMARY_RETRY_AFTER_HARD between attempts.
    quarantined_ids = {
        jid
        for jid, info in state.get("failures", {}).items()
        if info.get("count", 0) >= SUMMARY_MAX_RETRIES
    }
    priority_docs = [r for r in all_candidates if r["id"] in quarantined_ids]
    fresh_docs = [r for r in all_candidates if r["id"] not in quarantined_ids]
    candidates = priority_docs + fresh_docs

    alt_label = f", alt_model={model_alt}" if model_alt != model else ""
    click.echo(
        f"Phase 3: summarising up to {SUMMARY_MAX_PER_RUN} / {remaining_total} "
        f"remaining (model={model}{alt_label}, max_chars={SUMMARY_MAX_INPUT_CHARS}, "
        f"priority={len(priority_docs)})"
    )
    _phase3_log(
        {
            "event": "start",
            "ts": datetime.now().isoformat(timespec="seconds"),
            "remaining": remaining_total,
            "model": model,
            "model_alt": model_alt,
            "priority_quarantined": len(priority_docs),
        }
    )

    successes = 0
    cached_hits = 0
    failures = 0
    skipped_quarantined = 0
    attempted = 0

    try:
        for row in candidates:
            if attempted >= SUMMARY_MAX_PER_RUN:
                break
            jid = row["id"]
            # Docs at or past SUMMARY_HARD_FAIL_LIMIT are hard-quarantined for
            # SUMMARY_RETRY_AFTER_HARD; below that, priority docs bypass any
            # TTL so the alt endpoint gets its retries (see
            # _is_summary_quarantined for the full tier breakdown). Skips
            # happen before ``attempted`` increments, so they cost nothing.
            if _is_summary_quarantined(state, jid, now):
                skipped_quarantined += 1
                continue
            attempted += 1
            is_priority = jid in quarantined_ids
            use_model = model_alt if is_priority else model
            use_client = client_alt if (is_priority and client_alt is not None) else client
            endpoint = os.environ.get(
                "LLM_BASE_URL_2" if (is_priority and client_alt is not None) else "LLM_BASE_URL", ""
            )
            label = f"[{row.get('court') or '?'}] {row.get('citation') or jid}"
            priority_tag = " [alt-model]" if is_priority else ""
            try:
                status, detail = _summarise_row(
                    row, existing_table, use_client, use_model, endpoint=endpoint
                )
            except Exception as exc:  # defensive
                failures += 1
                _record_summary_failure(state, jid, exc)
                click.echo(
                    f"  {attempted}/{SUMMARY_MAX_PER_RUN} {label}{priority_tag} → UNEXPECTED: {exc}",
                    err=True,
                )
                _phase3_log(
                    {
                        "event": "attempt",
                        "ts": datetime.now().isoformat(timespec="seconds"),
                        "n": attempted,
                        "id": jid,
                        "citation": row.get("citation"),
                        "court": row.get("court"),
                        "status": "error",
                        "detail": f"UNEXPECTED: {exc}",
                        "model": use_model,
                        "alt": is_priority,
                    }
                )
                save_summary_state(state)
                continue

            if status == "ok":
                successes += 1
                _clear_summary_failure(state, jid)
                click.echo(f"  {attempted}/{SUMMARY_MAX_PER_RUN} {label}{priority_tag} → {detail}")
            elif status == "cached":
                cached_hits += 1
                _clear_summary_failure(state, jid)
                click.echo(f"  {attempted}/{SUMMARY_MAX_PER_RUN} {label}{priority_tag} → cached")
            else:  # error
                failures += 1
                fake = RuntimeError(detail or "llm error")
                _record_summary_failure(state, jid, fake)
                click.echo(
                    f"  {attempted}/{SUMMARY_MAX_PER_RUN} {label}{priority_tag} → llm failed: {detail}",
                    err=True,
                )
            _phase3_log(
                {
                    "event": "attempt",
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "n": attempted,
                    "id": jid,
                    "citation": row.get("citation"),
                    "court": row.get("court"),
                    "status": status,
                    "detail": detail,
                    "model": use_model,
                    "alt": is_priority,
                }
            )
            save_summary_state(state)
    except KeyboardInterrupt:
        click.echo("Phase 3 interrupted — state saved", err=True)
        save_summary_state(state)
        _phase3_log(
            {
                "event": "interrupted",
                "ts": datetime.now().isoformat(timespec="seconds"),
                "successes": successes,
                "cached": cached_hits,
                "failures": failures,
                "skipped_quarantined": skipped_quarantined,
                "remaining": remaining_total - successes - cached_hits,
            }
        )
        raise

    save_summary_state(state)
    _phase3_log(
        {
            "event": "complete",
            "ts": datetime.now().isoformat(timespec="seconds"),
            "successes": successes,
            "cached": cached_hits,
            "failures": failures,
            "skipped_quarantined": skipped_quarantined,
            "remaining": remaining_total - successes - cached_hits,
        }
    )
    remaining = remaining_total - successes - cached_hits
    click.echo(
        f"Phase 3 complete: {successes} summarised, {cached_hits} from cache, "
        f"{failures} failed, {skipped_quarantined} quarantined; "
        f"{remaining} NULL-summary rows remain."
    )
    return _phase3_stats(
        summarised=successes,
        cached=cached_hits,
        failed=failures,
        quarantined=skipped_quarantined,
        backlog=remaining,
    )


# =============================================================================
# PHASE 4 — CITATION PRINCIPLES
# =============================================================================
# ``citation_principles`` holds one row per (citing judgment, cited case,
# principle): what an earlier case is cited for. Two writers fill it.
#
# 4a imports SG-LegalCite, a CC BY 4.0 benchmark covering Supreme Court
#    judgments from 2000 to 2025 (resources/legalcite.py). It is a frozen
#    snapshot, so the import is a one-off run on request.
# 4b extracts the same fields for judgments the snapshot does not cover,
#    using the citation detector and linker plus an LLM
#    (resources/principles.py). It drains a backlog a few judgments per
#    build, like Phase 3, and skips when no LLM is configured.
#
# Like the fragments table, this table is written here with raw inserts and
# registered in zeeker.toml through a stub resource
# (resources/citation_principles.py).

PHASE4_ADDED_COLUMNS = {
    "principles_extracted_at": str,
}


def _ensure_phase4_columns(table: Table) -> None:
    existing = set(table.columns_dict)
    for name, col_type in PHASE4_ADDED_COLUMNS.items():
        if name not in existing:
            table.add_column(name, col_type)


def _ensure_principles_table(db) -> Table:
    """Create ``citation_principles`` with an explicit schema if missing."""
    name = principles.TABLE_NAME
    if name not in db.table_names():
        db[name].create(principles.PRINCIPLE_COLUMNS, pk="id")
    elif "caution" not in db[name].columns_dict:
        # Tables made before the caution column: add it and fill it per source.
        db[name].add_column("caution", str)
        for source, text in (
            (legalcite.SOURCE, legalcite.CAUTION),
            (principles.SOURCE, principles.CAUTION),
        ):
            db.execute(
                f"UPDATE {name} SET caution = ? WHERE caution IS NULL AND source = ?",
                [text, source],
            )
    for column in ("judgment_id", "cited_judgment_id", "source"):
        db.execute(f"CREATE INDEX IF NOT EXISTS idx_{name}_{column} ON {name}({column})")
    return db[name]


def _insert_principles(db, rows: List[Dict[str, Any]]) -> int:
    """INSERT OR IGNORE on the deterministic ids; returns rows actually added."""
    if not rows:
        return 0
    table = _ensure_principles_table(db)
    # Counted by rows, not conn.total_changes: once the table has an FTS
    # index, its triggers add several changes of their own for every row.
    before = table.count
    table.insert_all(rows, ignore=True, alter=False)
    return table.count - before


def _replace_extracted_principles(db, jid: str, rows: List[Dict[str, Any]]) -> int:
    """Swap one judgment's extracted rows for ``rows``; returns how many it now has.

    Delete then insert, not INSERT OR IGNORE: a pair keeps its id from run
    to run, so ignoring duplicates would keep the first answer for ever
    and a retry could never correct it. Imported rows are not touched. The
    caller commits.
    """
    table = _ensure_principles_table(db)
    db.execute(
        f"DELETE FROM {principles.TABLE_NAME} WHERE judgment_id = ? AND source = ?",
        [jid, principles.SOURCE],
    )
    if rows:
        table.insert_all(rows, ignore=True, alter=False)
    return table.count_where("judgment_id = ? AND source = ?", [jid, principles.SOURCE])


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# --- 4a: SG-LegalCite import -------------------------------------------------


def _legalcite_csv_path(source: str) -> Path:
    """The CSV on disk: ``source`` itself, or its download in the cache dir.

    A download is kept, so a build that fails later can be re-run without
    fetching 764 MB again. It is written to a ``.part`` file and renamed
    when complete, so an interrupted download is never mistaken for the
    file.
    """
    if not source.startswith(("http://", "https://")):
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(f"no such file: {source}")
        return path
    LEGALCITE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest = LEGALCITE_CACHE_DIR / (source.rsplit("/", 1)[-1].split("?")[0] or legalcite.DATASET_FILE)
    if dest.is_file() and dest.stat().st_size > 0:
        click.echo(f"Phase 4a: using cached download {dest}")
        return dest
    part = dest.with_suffix(dest.suffix + ".part")
    click.echo(f"Phase 4a: downloading {source}")
    with httpx.stream(
        "GET",
        source,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        timeout=httpx.Timeout(60.0, read=300.0),
    ) as response:
        response.raise_for_status()
        done = 0
        with open(part, "wb") as fh:
            for chunk in response.iter_bytes(chunk_size=1 << 20):
                fh.write(chunk)
                done += len(chunk)
    os.replace(part, dest)
    click.echo(f"Phase 4a: downloaded {done / 1e6:.0f} MB to {dest}")
    return dest


def _resolve_cited(
    catalog: Catalog,
    memo: Dict[str, principles.Resolved],
    cited_case: str,
    citing: Optional[Dict[str, Any]],
) -> principles.Resolved:
    """Link a cited-case string to the catalog, once per distinct string.

    A neutral citation links the same way whoever cites it, so the result
    is shared. A report citation is matched by case name, and there the
    citing judgment matters: it cannot cite itself or a later decision.
    The shared result is re-done for this citing judgment only when it is a
    tie or points at a judgment the citer could not have cited.
    """
    resolved = memo.get(cited_case)
    if resolved is None:
        resolved = memo[cited_case] = principles.resolve_cited_case(catalog, cited_case)
    if citing is None or resolved.tier in (None, "exact"):
        return resolved
    target = catalog.by_id.get(resolved.judgment_id) if resolved.judgment_id else None
    citing_date = citing.get("decision_date") or None
    impossible = target is not None and (
        target.id == citing["id"] or (citing_date and target.decision_date > citing_date)
    )
    if resolved.tier == "tied" or impossible:
        return principles.resolve_cited_case(catalog, cited_case, citing["id"], citing_date)
    return resolved


_URL_COURT_RE = re.compile(r"/gd/s/\d{4}_(SG[A-Z]+)_\d+", re.I)


def _court_from_url(url: str) -> str:
    """Court code in an eLitigation judgment URL (``/gd/s/2021_SGHCA_12``)."""
    m = _URL_COURT_RE.search(url or "")
    return m.group(1).upper() if m else ""


def _phase4_import_stats(**overrides: int) -> Dict[str, int]:
    stats = {"imported": 0, "import_skipped": 0, "import_linked": 0, "import_failed": 0}
    stats.update(overrides)
    return stats


def _run_phase4_import(existing_table: Optional[Table]) -> Dict[str, int]:
    """Load SG-LegalCite into ``citation_principles``. One-off, on request.

    Keys: ``imported`` (rows added this run), ``import_skipped`` (records
    that are not a case–principle pair), ``import_linked`` (rows whose
    cited case resolved to a ``judgments`` row) and ``import_failed`` (1
    when the import could not run or stopped part-way).

    Ids are deterministic and inserts ignore duplicates, so a second run,
    or a run resumed after a crash, adds only what is missing. A failure
    is reported, not raised: the rows committed so far stay, and the build
    still returns the judgments Phase 1 discovered.
    """
    if not LEGALCITE_IMPORT:
        return _phase4_import_stats()
    if existing_table is None:
        click.echo("Phase 4a: no judgments table yet — import skipped.", err=True)
        return _phase4_import_stats(import_failed=1)

    db = existing_table.db
    imported = skipped = linked = read = 0
    try:
        path = _legalcite_csv_path(LEGALCITE_CSV)
        _ensure_principles_table(db)
        catalog = Catalog.from_db(db)
        by_url = {
            legalcite.normalise_url(row["source_url"]).lower(): row
            for row in db.query("select id, source_url, decision_date, court from judgments")
        }
        memo: Dict[str, principles.Resolved] = {}
        citing_seen: set[str] = set()
        citing_missing: set[str] = set()
        batch: List[Dict[str, Any]] = []
        created_at = _now_iso()

        def flush() -> None:
            nonlocal imported
            imported += _insert_principles(db, batch)
            db.conn.commit()
            batch.clear()

        click.echo(f"Phase 4a: importing SG-LegalCite from {path}")
        with open(path, "rb") as fh:
            for row in legalcite.iter_rows(fh, created_at):
                read += 1
                if row is None:
                    skipped += 1
                else:
                    citing = by_url.get(row["source_url"].lower())
                    if citing is not None:
                        row["judgment_id"] = citing["id"]
                        citing_seen.add(citing["id"])
                    else:
                        citing_missing.add(row["source_url"])
                    resolved = _resolve_cited(catalog, memo, row["cited_case"], citing)
                    row["cited_citation"] = resolved.citation
                    row["cited_judgment_id"] = resolved.judgment_id
                    row["cited_link_tier"] = resolved.tier
                    # The file has no cited-court or weight column; derive both
                    # by the same rule as extracted rows, from the cited court
                    # the linker found and the citing court.
                    citing_court = (citing or {}).get("court") or _court_from_url(row["source_url"])
                    row["cited_court_level"] = principles.COURT_LEVEL_NAMES.get(resolved.court)
                    row["precedential_weight"] = principles.precedential_weight(
                        resolved.court, citing_court
                    )
                    linked += resolved.judgment_id is not None
                    batch.append(row)
                    if len(batch) >= LEGALCITE_BATCH_SIZE:
                        flush()
                if read % 10000 == 0:
                    click.echo(f"  {read} records read, {imported} rows added")
                if LEGALCITE_MAX_ROWS and read >= LEGALCITE_MAX_ROWS:
                    click.echo(f"  stopping at JUDGMENTS_LEGALCITE_MAX_ROWS={LEGALCITE_MAX_ROWS}")
                    break
        flush()
    except Exception as exc:
        db.conn.rollback()
        click.echo(
            f"Phase 4a FAILED after {read} records ({imported} rows added): "
            f"{type(exc).__name__}: {exc}",
            err=True,
        )
        return _phase4_import_stats(
            imported=imported, import_skipped=skipped, import_linked=linked, import_failed=1
        )

    click.echo(
        f"Phase 4a complete: {read} records read, {imported} rows added, "
        f"{read - skipped - imported} already present, {skipped} skipped; "
        f"{linked} cited cases linked to the catalog; citing judgments: "
        f"{len(citing_seen)} in the catalog, {len(citing_missing)} not."
    )
    return _phase4_import_stats(imported=imported, import_skipped=skipped, import_linked=linked)


# --- 4b: extraction for judgments outside the snapshot -------------------------


def load_principles_state() -> dict:
    if PRINCIPLES_CHECKPOINT_FILE.exists():
        try:
            return json.loads(PRINCIPLES_CHECKPOINT_FILE.read_text())
        except json.JSONDecodeError:
            click.echo("Principles checkpoint was corrupt — starting fresh.", err=True)
    return {"failures": {}}


def save_principles_state(state: dict) -> None:
    tmp = PRINCIPLES_CHECKPOINT_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    os.replace(tmp, PRINCIPLES_CHECKPOINT_FILE)


def _is_principles_quarantined(state: dict, jid: str, now: datetime) -> bool:
    """True once a judgment has failed PRINCIPLES_MAX_RETRIES times, until
    PRINCIPLES_RETRY_AFTER seconds have passed since its last attempt."""
    entry = state.get("failures", {}).get(jid)
    if entry is None or int(entry.get("count", 0)) < PRINCIPLES_MAX_RETRIES:
        return False
    try:
        last_attempt = datetime.fromisoformat(entry.get("last_attempt") or "")
    except ValueError:
        return False
    return (now - last_attempt).total_seconds() < PRINCIPLES_RETRY_AFTER


def _record_principles_failure(state: dict, jid: str, error: str) -> None:
    entry = state.setdefault("failures", {}).setdefault(jid, {"count": 0})
    entry["count"] = int(entry.get("count", 0)) + 1
    entry["last_error"] = error[:500]
    entry["last_attempt"] = _now_iso()
    save_principles_state(state)


def _principles_where() -> Tuple[str, List[Any]]:
    """WHERE clause and parameters for judgments still awaiting Phase 4b."""
    marks = ", ".join("?" for _ in PRINCIPLES_COURTS)
    where = (
        "has_content = 1 AND principles_extracted_at IS NULL"
        f" AND court IN ({marks}) AND decision_date >= ?"
        f" AND id NOT IN (SELECT judgment_id FROM {principles.TABLE_NAME}"
        " WHERE source = ? AND judgment_id IS NOT NULL)"
    )
    return where, [*PRINCIPLES_COURTS, PRINCIPLES_SINCE, legalcite.SOURCE]


def _phase4_extract_stats(**overrides: int) -> Dict[str, int]:
    stats = {
        "principles": 0,
        "principle_judgments": 0,
        "principles_failed": 0,
        "principles_quarantined": 0,
        "principles_backlog": 0,
    }
    stats.update(overrides)
    return stats


def _candidate_readers(db):
    """``(texts_of, paragraphs_of)`` over ``judgments_fragments``, for the linker's
    tie-breakers. Each returns None for a judgment with no fragments, which
    leaves a tie standing. A few hundred judgments are read per build at
    most; the small cache covers a case cited many times in one judgment.
    """
    from functools import lru_cache

    if FRAGMENTS_TABLE_NAME not in db.table_names():
        return None, None

    @lru_cache(maxsize=256)
    def _rows(jid: str):
        return tuple(
            db.execute(
                f"SELECT paragraph_number, content_text, footnote_text "
                f"FROM {FRAGMENTS_TABLE_NAME} WHERE judgment_id = ? ORDER BY ordinal",
                [jid],
            ).fetchall()
        )

    def texts_of(jid: str):
        rows = _rows(jid)
        if not rows:
            return None
        out = []
        for _n, text, notes in rows:
            if text:
                out.append(text)
            if notes:
                try:
                    out.extend(str(x) for x in json.loads(notes))
                except (ValueError, TypeError):
                    out.append(str(notes))
        return out

    def paragraphs_of(jid: str):
        rows = _rows(jid)
        if not rows:
            return None
        return {n: text or "" for n, text, _notes in rows if n is not None}

    return texts_of, paragraphs_of


def _run_phase4_extract(existing_table: Optional[Table]) -> Dict[str, int]:
    """Extract case–principle rows for judgments the snapshot does not cover.

    Keys: ``principles`` (rows written), ``principle_judgments`` (judgments
    completed, including those that cite no Singapore case),
    ``principles_failed`` (attempts that did not complete),
    ``principles_quarantined`` (skipped) and ``principles_backlog``
    (judgments still waiting).

    A judgment is marked done (``principles_extracted_at``) only when every
    citing paragraph got an answer from the model: a principle, or an
    explicit "not relied on". The mark and the rows go in one transaction.

    Two things leave a judgment unmarked, count as a failed attempt against
    it and bring it back on a later build: the LLM call raising (nothing is
    written), and any reply that could not be used (the rows from the
    usable replies are written, so the table holds a partial set for a
    judgment whose mark is still NULL). Every attempt replaces the
    judgment's earlier extracted rows, so a retry corrects them.
    """
    if existing_table is None or not PRINCIPLES_COURTS:
        return _phase4_extract_stats()
    if not PRINCIPLES_ENABLED:
        click.echo("Phase 4: disabled (JUDGMENTS_PRINCIPLES_ENABLED=0) — skipping.")
        return _phase4_extract_stats()
    if "has_content" not in existing_table.columns_dict:
        return _phase4_extract_stats()  # Phase 2 has never run

    db = existing_table.db
    _ensure_phase4_columns(existing_table)
    _ensure_principles_table(db)
    where, params = _principles_where()

    client = summarization.make_client()
    if client is None:
        click.echo("Phase 4: LLM not configured (LLM_BASE_URL unset) — skipping.")
        return _phase4_extract_stats(principles_backlog=existing_table.count_where(where, params))

    select = ["id", "citation", "case_name", "court", "decision_date", "source_url"]
    if "summary" in existing_table.columns_dict:
        select.append("summary")
    candidates = list(
        existing_table.rows_where(
            where, params, order_by="decision_date DESC", select=", ".join(select)
        )
    )
    if not candidates:
        click.echo("Phase 4: no judgments need principle extraction.")
        return _phase4_extract_stats()

    model = summarization.resolve_model()
    catalog = Catalog.from_db(db)
    state = load_principles_state()
    now = datetime.now()
    click.echo(
        f"Phase 4: extracting principles for up to {PRINCIPLES_MAX_PER_RUN} / "
        f"{len(candidates)} judgments (model={model}, since={PRINCIPLES_SINCE or 'all'})"
    )

    def call(messages: List[Dict[str, str]]) -> str:
        return summarization._call_once(messages, model, client, max_tokens=600)

    texts_of, paragraphs_of = _candidate_readers(db)

    rows_added = done = failed = quarantined = attempted = consecutive = 0
    for citing in candidates:
        if attempted >= PRINCIPLES_MAX_PER_RUN:
            break
        if consecutive >= PRINCIPLES_MAX_CONSECUTIVE_FAILURES:
            click.echo(
                f"Phase 4: {consecutive} judgments failed in a row — stopping this run.", err=True
            )
            break
        jid = citing["id"]
        if _is_principles_quarantined(state, jid, now):
            quarantined += 1
            continue
        attempted += 1
        label = f"[{citing.get('court') or '?'}] {citing.get('citation') or jid}"
        fragments = list(
            db[FRAGMENTS_TABLE_NAME].rows_where(
                "judgment_id = ?",
                [jid],
                order_by="ordinal",
                select="id, ordinal, paragraph_number, content_text, footnote_text",
            )
        )
        try:
            result = principles.extract_judgment(
                citing,
                fragments,
                catalog,
                call,
                model=model,
                created_at=_now_iso(),
                make_id=make_id,
                context=PRINCIPLES_CONTEXT,
                limit=PRINCIPLES_MAX_CITATIONS,
                texts_of=texts_of,
                paragraphs_of=paragraphs_of,
            )
            written = _replace_extracted_principles(db, jid, result.rows)
            if result.complete:
                _update_row(existing_table, jid, {"principles_extracted_at": _now_iso()})
            db.conn.commit()
        except Exception as exc:
            db.conn.rollback()
            failed += 1
            consecutive += 1
            _record_principles_failure(state, jid, f"{type(exc).__name__}: {exc}")
            click.echo(f"  {attempted}/{PRINCIPLES_MAX_PER_RUN} {label} → failed: {exc}", err=True)
            continue

        rows_added += written
        detail = f"{written} principles from {result.cited} citing paragraphs"
        if not result.complete:
            # Not marked done: the model answered some paragraphs with
            # something that is neither a principle nor a "no". Whatever
            # usable rows there are stay, and the judgment comes back.
            failed += 1
            consecutive += 1
            problem = f"{result.bad_responses} of {result.cited} replies unusable"
            _record_principles_failure(state, jid, problem)
            click.echo(
                f"  {attempted}/{PRINCIPLES_MAX_PER_RUN} {label} → incomplete: {problem}; "
                f"{detail} kept, will retry",
                err=True,
            )
            continue

        consecutive = 0
        done += 1
        if state.get("failures", {}).pop(jid, None) is not None:
            save_principles_state(state)
        if result.not_relied_on:
            detail += f" ({result.not_relied_on} not relied on)"
        click.echo(f"  {attempted}/{PRINCIPLES_MAX_PER_RUN} {label} → {detail}")

    backlog = existing_table.count_where(where, params)
    click.echo(
        f"Phase 4 complete: {rows_added} principles written, {done} judgments done, {failed} failed, "
        f"{quarantined} quarantined; {backlog} judgments remain."
    )
    return _phase4_extract_stats(
        principles=rows_added,
        principle_judgments=done,
        principles_failed=failed,
        principles_quarantined=quarantined,
        principles_backlog=backlog,
    )


def _run_phase4(existing_table: Optional[Table]) -> Dict[str, int]:
    """Import (when asked) then extract. The import goes first so extraction
    never spends LLM calls on a judgment the snapshot already covers."""
    return {**_run_phase4_import(existing_table), **_run_phase4_extract(existing_table)}


# =============================================================================
# PHASE 1 — DISCOVERY
# =============================================================================
def fetch_data(existing_table: Optional[Table]) -> List[Dict[str, Any]]:
    """Discover judgment catalog records from listing pages.

    Respects ``MIN_PAGES_PER_RUN`` (guaranteed coverage floor),
    ``MAX_PAGES_PER_RUN`` (batch limit) and ``INCREMENTAL_STOP_THRESHOLD``
    (steady-state early exit, honoured only from page MIN+1 onward).
    State persisted to ``checkpoint_judgments_discovery.json``.

    Runs exactly once per build (zeeker >= 0.9.0 single-fetch lifecycle),
    with Phases 2 and 3 draining their backlogs before this returns. Their
    counters are surfaced via the module-level ``__zeeker_report__``. When
    discovery aborts (fetch failure / HTTP error) and NO work happened in
    any phase, raises ``Skip(kind="blocked")`` so the build shows the
    outage instead of a healthy-looking "no data returned".
    """
    existing_ids: set[str] = set()
    if existing_table is not None:
        existing_ids = {row["id"] for row in existing_table.rows}
    click.echo(f"Existing records in database: {len(existing_ids)}")

    checkpoint = load_checkpoint()
    start_page = checkpoint.get("last_page", 0) + 1
    # Drop any staged items that were persisted in a prior run's build.
    staged: List[Dict[str, Any]] = [
        r for r in checkpoint.get("items_collected", []) if r["id"] not in existing_ids
    ]
    # Staged-but-not-yet-inserted items must be treated as known, or the walk
    # below re-discovers them from the listing and stages them a second time.
    existing_ids.update(r["id"] for r in staged)
    total_pages: Optional[int] = checkpoint.get("total_pages")

    breaker = CircuitBreaker()
    consecutive_known = 0
    pages_this_run = 0
    page = start_page
    url = urljoin(BASE_URL, INDEX_PATH)
    exhausted = False
    abort_reason: Optional[str] = None

    def _snapshot(last_completed_page: int) -> dict:
        return {
            "last_page": last_completed_page,
            "items_collected": staged,
            "total_pages": total_pages,
        }

    with create_client() as client:
        try:
            while True:
                if MAX_PAGES_PER_RUN > 0 and pages_this_run >= MAX_PAGES_PER_RUN:
                    click.echo(
                        f"Batch limit reached ({pages_this_run} pages). "
                        f"{len(staged)} new records staged this run. "
                        f"Re-run `uv run zeeker build judgments` to continue from page {page}."
                    )
                    save_checkpoint(_snapshot(page - 1))
                    break

                breaker.wait_if_needed()
                params = {**INDEX_PARAMS, "CurrentPage": str(page)}
                progress = f"({len(staged)} new staged, {pages_this_run}/{MAX_PAGES_PER_RUN} batch)"
                if total_pages:
                    click.echo(f"Fetching page {page}/{total_pages} {progress}")
                else:
                    click.echo(f"Fetching page {page} {progress}")

                try:
                    response = _fetch_listing(client, url, params)
                except Exception as exc:
                    breaker.record_failure()
                    click.echo(f"  → Fetch failed after retries: {exc}", err=True)
                    save_checkpoint(_snapshot(page - 1))
                    click.echo("Aborting run — checkpoint saved. Try again later.", err=True)
                    abort_reason = "fetch failure"
                    break

                if response.status_code == 404:
                    click.echo("Reached end of pagination (404)")
                    exhausted = True
                    break
                if response.status_code >= 400:
                    breaker.record_failure()
                    click.echo(
                        f"  → HTTP {response.status_code} on page {page}; aborting.",
                        err=True,
                    )
                    save_checkpoint(_snapshot(page - 1))
                    abort_reason = f"HTTP {response.status_code}"
                    break

                breaker.record_success()
                html = response.text

                if total_pages is None:
                    detected = detect_total_pages(html)
                    if detected:
                        total_pages = detected
                        click.echo(f"  → Total pages detected: {total_pages}")

                items = parse_listing_page(html)
                if not items:
                    click.echo("No items on this page — end of results")
                    exhausted = True
                    break

                page_new = 0
                steady_state = False
                for item in items:
                    if item["id"] in existing_ids:
                        consecutive_known += 1
                        if consecutive_known >= INCREMENTAL_STOP_THRESHOLD:
                            if pages_this_run < MIN_PAGES_PER_RUN:
                                # Coverage floor: late-published judgments
                                # slot into the listing at their decision-date
                                # position (below the new arrivals), so the
                                # first pages can contain long runs of known
                                # IDs even when deeper pages hold unseen
                                # rows. Keep walking through the guaranteed
                                # pages; reset the counter so the threshold
                                # applies fresh from page MIN+1 onward.
                                click.echo(
                                    f"  {consecutive_known} consecutive known IDs "
                                    f"within guaranteed pages "
                                    f"({pages_this_run + 1}/{MIN_PAGES_PER_RUN}) — continuing."
                                )
                                consecutive_known = 0
                                continue
                            click.echo(
                                f"Stopping: {consecutive_known} consecutive known IDs — "
                                f"steady-state mode."
                            )
                            # Steady-state runs must always start from page 1
                            # next time to catch newly-published judgments,
                            # so drop any stale checkpoint from earlier batch
                            # crawls. Fall through to Phase 2 — daily runs
                            # need it to drain the enrichment backlog.
                            clear_checkpoint()
                            steady_state = True
                            break
                    else:
                        consecutive_known = 0
                        staged.append(item)
                        existing_ids.add(item["id"])
                        page_new += 1

                click.echo(f"  → {page_new}/{len(items)} new on page {page}")
                if not steady_state:
                    # Steady-state already cleared the checkpoint above; don't
                    # immediately recreate it with the current page or the
                    # next run resumes mid-archive instead of from page 1.
                    save_checkpoint(_snapshot(page))

                if steady_state:
                    break

                if total_pages and page >= total_pages:
                    click.echo("Reached last page of archive")
                    exhausted = True
                    break

                page += 1
                pages_this_run += 1
                polite_sleep()
        except KeyboardInterrupt:
            click.echo("Interrupted — saving checkpoint", err=True)
            save_checkpoint(_snapshot(page - 1))
            raise

        if exhausted:
            clear_checkpoint()

        if abort_reason is not None:
            click.echo(
                f"Discovery ABORTED ({abort_reason}): {len(staged)} new records, "
                f"{breaker.summary()}",
                err=True,
            )
        else:
            click.echo(f"Discovery OK: {len(staged)} new records, {breaker.summary()}")

        # Phase 2 runs inside the same client context so it reuses the
        # connection pool. Uses the breaker state from Phase 1 — if the
        # source was flaky during discovery we skip enrichment entirely.
        p2 = _run_phase2(client, existing_table, breaker)

    # Phase 3 lives outside the httpx client block — the LLM call goes
    # through its own OpenAI-compatible client, not the eLitigation
    # connection pool.
    p3 = _run_phase3(existing_table)

    # Phase 4 reads fragments Phase 2 wrote and, for the facts extract, the
    # summary Phase 3 wrote, so it runs last.
    p4 = _run_phase4(existing_table)

    # Surface enrichment work on the build status line and in --json —
    # zeeker reads (and clears) this module-level dict on every exit path,
    # including the Skip raised below.
    summarised = p3["summarised"] + p3["cached"]
    notes_parts = []
    if abort_reason is not None:
        notes_parts.append(f"discovery aborted ({abort_reason})")
    notes_parts.append(f"phase2 +{p2['extracted']} extracted ({p2['backlog']} backlog)")
    notes_parts.append(f"phase3 +{summarised} summarised ({p3['backlog']} backlog)")
    notes_parts.append(
        f"phase4 +{p4['principles']} principles from {p4['principle_judgments']} judgments "
        f"({p4['principles_backlog']} backlog)"
    )
    if LEGALCITE_IMPORT:
        outcome = "FAILED, " if p4["import_failed"] else ""
        notes_parts.append(f"sg-legalcite import {outcome}+{p4['imported']} rows")
    global __zeeker_report__
    __zeeker_report__ = {
        "extracted": p2["extracted"],
        "summarised": summarised,
        "extract_backlog": p2["backlog"],
        "summary_backlog": p3["backlog"],
        "principles": p4["principles"],
        "principles_imported": p4["imported"],
        "principles_backlog": p4["principles_backlog"],
        "notes": "; ".join(notes_parts),
    }

    # All-idle abort: discovery could not check the source AND no rows were
    # staged AND enrichment/summarisation did no work either. Raise a
    # "blocked" Skip so the freshness marker does not advance. Any partial
    # progress (staged rows, enriched or summarised docs) is persisted by
    # returning normally instead.
    enrichment_worked = (
        p2["extracted"] + p2["empty"] + summarised + p4["principle_judgments"] + p4["imported"]
    ) > 0
    if abort_reason is not None and not staged and not enrichment_worked:
        raise Skip(f"discovery aborted: {abort_reason}", kind="blocked")

    return staged


def fetch_fragments_data(
    existing_fragments_table: Optional[Table],
    main_data_context: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """No-op: Phase 2 writes fragments directly during ``fetch_data``.

    Zeeker skips the fragment-fetch pipeline entirely when fetch_data
    returns no new main-table rows — which is the steady-state case for
    this project once discovery is complete. To stay robust against
    that, we insert fragments transactionally with the main-row UPDATE
    in ``_enrich_row`` rather than relying on zeeker to call us here.

    Returning ``[]`` keeps ``fragments = true`` in zeeker.toml valid
    without duplicating any work.
    """
    return []


def transform_data(raw_data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return raw_data


def transform_fragments_data(raw_fragments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return raw_fragments
