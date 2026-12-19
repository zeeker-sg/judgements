"""SG-LegalCite import: map the benchmark's CSV onto ``citation_principles`` rows.

SG-LegalCite (Lee, Feng, Du, Lee and Sun, AACL-IJCNLP 2026) is a CC BY 4.0
dataset of case–principle pairs: for each Singapore case a Supreme Court
judgment cites, the legal principle it is cited for, the issue and the issue
group. It covers 8,523 citing judgments from 2000 to 2025 and is a frozen
snapshot; there is no upstream update to follow.

    https://github.com/ShannonLeeYuehErn/SG-LegalCite
    https://huggingface.co/datasets/ShannonLeeYuehErn/SG-LegalCite

Pure functions, no database: ``judgments._run_phase4_import`` reads the CSV
through ``iter_rows`` and writes the rows. Three choices are made here:

- The ``Paragraph`` column (the citing paragraph with five paragraphs either
  side) is judgment text. This catalogue does not distribute judgment text,
  so the column is never read into a row.
- The citing judgment is keyed by its eLitigation URL, the same value
  ``judgments.id`` is hashed from, so ``judgment_id`` joins exactly.
- The dataset's README loads the file as latin-1. ``fix_text`` undoes the
  mojibake that results when the bytes were UTF-8 or Windows-1252.

Every imported field except the URL and the citations is LLM output
(DeepSeek-V3, 15-shot); it is a research aid, not part of any judgment.
The paper's own validation was partial: three legal experts rated 131
pairs from 15 judgments on a 5-point scale, averaging 3.22 for the
principle, 3.93 for the issue and 4.28 for the issue group, with moderate
agreement between raters (ICC 0.54). It reports no error or hallucination
analysis and no miss rate for its citation detector, which also accepts
common foreign citation patterns, so some rows cite foreign cases.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sys
from typing import Any, BinaryIO, Dict, Iterator, Optional

SOURCE = "sg-legalcite"
DATASET_FILE = "COMBINED_ALL_CASES_FINAL_V2.csv"
DATASET_URL = (
    "https://huggingface.co/datasets/ShannonLeeYuehErn/SG-LegalCite/resolve/main/" + DATASET_FILE
)
DATASET_MODEL = "DeepSeek-V3 (SG-LegalCite pipeline)"

# Shown on every imported row. The figures are from a lawyer's check of 44
# randomly sampled pairs (December 2026): 20 fully supported by the citing
# passage, 10 partly, 12 not, 2 unclear. Change the wording here and in
# zeeker.toml together.
CAUTION = (
    "Unverified research data: written by a language model for the SG-LegalCite "
    "dataset. In a lawyer's check of 44 sample rows, fewer than half were fully "
    "supported by the judgment. Read the judgment before relying on it."
)
ATTRIBUTION = (
    "SG-LegalCite (Lee, Feng, Du, Lee and Sun, AACL-IJCNLP 2026), CC BY 4.0, "
    "https://github.com/ShannonLeeYuehErn/SG-LegalCite"
)

# CSV headers, as the dataset's README lists them.
COL_URL = "URL"
COL_CITATION = "Full_Reference"
COL_FACTS = "Extract of Facts"
COL_CITED_CASE = "Cited Case"
COL_PARAGRAPH = "Paragraph"  # judgment text: never imported
COL_PRINCIPLE = "Key Principles Illustrated"
COL_ISSUE = "Issue"
COL_ISSUE_GROUP = "Issue Group"
COL_CITED_COURT_LEVEL = "Court Level"
COL_WEIGHT = "Precedential Weight (Binding, Comity, or Persuasive)"

REQUIRED_COLUMNS = (COL_URL, COL_CITED_CASE, COL_PRINCIPLE)

# The published file, COMBINED_ALL_CASES_FINAL_V2.csv (checked 2026-12-13,
# 100,890 records), names its columns differently from the README:
#   Judgment_URL, Judgment_Reference, Year, Court_Type, Case_Number,
#   Case Name, Current Court Level, Fact_Query, Cited Case, Paragraph,
#   Key Principles Illustrated, Issue, Issue Group
# Map its names onto the README's. It has no column for the cited court's
# level and none for precedential weight, so on rows imported from it those
# two fields stay NULL. "Current Court Level" is the citing court's level and
# is deliberately not mapped to COL_CITED_COURT_LEVEL.
COLUMN_ALIASES = {
    "Judgment_URL": COL_URL,
    "Judgment_Reference": COL_CITATION,
    "Fact_Query": COL_FACTS,
}

_URL_RE = re.compile(r"/gd/s/(\d{4})_(SG[A-Z]+)_(\d+)", re.IGNORECASE)
_WEIGHTS = {"binding": "Binding", "comity": "Comity", "persuasive": "Persuasive"}
# Cells a spreadsheet or pandas round trip leaves for a missing value.
_EMPTY = {"", "nan", "none", "null", "n/a", "na"}


def make_id(*elements: str) -> str:
    """Same scheme as ``judgments.make_id``: 12 hex chars of a SHA-256."""
    joined = "|".join(str(e) for e in elements)
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


def normalise_url(url: str) -> str:
    """The eLitigation detail URL in the form ``judgments.source_url`` uses.

    ``http://elitigation.sg/gd/s/2023_sgca_15/`` and the canonical
    ``https://www.elitigation.sg/gd/s/2023_SGCA_15`` are one judgment. A URL
    that does not name a judgment comes back stripped but otherwise as given.
    """
    url = (url or "").strip()
    m = _URL_RE.search(url)
    if not m:
        return url
    return f"https://www.elitigation.sg/gd/s/{m.group(1)}_{m.group(2).upper()}_{int(m.group(3))}"


def citation_from_url(url: str) -> str:
    """``[2023] SGCA 15`` from a judgment URL, or "" when it names none."""
    m = _URL_RE.search(url or "")
    return f"[{m.group(1)}] {m.group(2).upper()} {int(m.group(3))}" if m else ""


def fix_text(value: Optional[str]) -> str:
    """Clean one cell that was decoded as latin-1.

    Latin-1 never fails to decode, so the file is read that way and each
    cell is repaired: if its bytes are valid UTF-8 they are decoded as
    UTF-8 (``â€œ`` becomes ``“``); otherwise bytes in the C1 control range
    are read as Windows-1252 punctuation. Whitespace is collapsed and
    missing-value markers become "".
    """
    if value is None:
        return ""
    text = value
    if any(ord(ch) > 127 for ch in text):
        try:
            raw = text.encode("latin-1")
        except UnicodeEncodeError:
            raw = None  # already real Unicode (file was opened as UTF-8)
        if raw is not None:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("cp1252", errors="replace")
    text = re.sub(r"\s+", " ", text.replace(" ", " ")).strip()
    return "" if text.lower() in _EMPTY else text


def map_row(raw: Dict[str, Any], created_at: str) -> Optional[Dict[str, Any]]:
    """One CSV record as a ``citation_principles`` row, or None to skip it.

    A record is skipped when it has no judgment URL, no cited case or no
    principle: without all three it is not a case–principle pair. The link
    columns (``cited_citation``, ``cited_judgment_id``, ``cited_link_tier``)
    are left for the caller, which holds the catalog.
    """
    url = normalise_url(fix_text(raw.get(COL_URL)))
    cited_case = fix_text(raw.get(COL_CITED_CASE))
    principle = fix_text(raw.get(COL_PRINCIPLE))
    if not _URL_RE.search(url) or not cited_case or not principle:
        return None
    issue = fix_text(raw.get(COL_ISSUE))
    weight = fix_text(raw.get(COL_WEIGHT))
    return {
        "id": make_id(SOURCE, url, cited_case, principle, issue),
        "judgment_id": make_id(url),
        "source_url": url,
        "citing_citation": fix_text(raw.get(COL_CITATION)) or citation_from_url(url),
        "cited_case": cited_case,
        "cited_citation": None,
        "cited_judgment_id": None,
        "cited_link_tier": None,
        "key_principle": principle,
        "caution": CAUTION,
        "issue": issue or None,
        "issue_group": fix_text(raw.get(COL_ISSUE_GROUP)) or None,
        "facts": fix_text(raw.get(COL_FACTS)) or None,
        "cited_court_level": fix_text(raw.get(COL_CITED_COURT_LEVEL)) or None,
        "precedential_weight": _WEIGHTS.get(weight.lower(), weight or None),
        "fragment_id": None,
        "paragraph_number": None,
        "source": SOURCE,
        "model": DATASET_MODEL,
        "created_at": created_at,
    }


class MissingColumnsError(ValueError):
    """The file is not the SG-LegalCite CSV: a required header is absent."""


def iter_rows(stream: BinaryIO, created_at: str) -> Iterator[Optional[Dict[str, Any]]]:
    """Mapped rows from the CSV, one per record, streaming.

    Yields None for a record ``map_row`` skips, so the caller can count
    them. The file is 764 MB, mostly the ``Paragraph`` column, so it is
    never held in memory: the reader walks it record by record and that
    column is dropped as each record is mapped.
    """
    try:
        csv.field_size_limit(sys.maxsize)
    except OverflowError:  # platforms where the limit is a 32-bit C long
        csv.field_size_limit(2**31 - 1)
    text = io.TextIOWrapper(stream, encoding="latin-1", newline="")
    reader = csv.DictReader(text)
    headers = [fix_text(h).lstrip("﻿") for h in (reader.fieldnames or [])]
    present = set(headers)
    # An alias is used only when the README's own name is absent, so a file
    # carrying both keeps the README column.
    headers = [
        COLUMN_ALIASES[h] if h in COLUMN_ALIASES and COLUMN_ALIASES[h] not in present else h
        for h in headers
    ]
    missing = [c for c in REQUIRED_COLUMNS if c not in headers]
    if missing:
        raise MissingColumnsError(
            f"not the SG-LegalCite CSV: missing column(s) {missing}; found {headers[:20]}"
        )
    reader.fieldnames = headers
    for raw in reader:
        raw.pop(COL_PARAGRAPH, None)
        yield map_row(raw, created_at)
