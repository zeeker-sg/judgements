"""Case–principle pairs for judgments outside the SG-LegalCite snapshot (Phase 4).

SG-LegalCite stops at 2025 and will not be updated, so the imported rows in
``citation_principles`` age from the day they land. This module produces
rows of the same shape for later judgments, from data the build already
holds:

1. ``citation_rules`` finds the Singapore case citations in a judgment's
   fragments and ``citation_linker`` resolves each to a ``judgments`` row
   where it can. No LLM is involved, and nothing is fetched.
2. For each citing paragraph, an LLM reads that paragraph with a little
   context and states the principle the case is cited for, the issue, and
   the issue group: the three fields SG-LegalCite extracts.
3. One more call per judgment compresses its facts into two or three
   sentences, the benchmark's ``Extract of Facts``.

The rows are not interchangeable with the benchmark's. The prompt is this
project's own (zero-shot, JSON), the model is whatever ``LLM_MODEL`` names,
and nobody has validated the output, so every row carries ``source`` and
``model``. ``precedential_weight`` is derived here by a court-hierarchy
rule (``precedential_weight``); the benchmark's own rule is not published.

Pure functions apart from the LLM call: ``judgments._run_phase4_extract``
owns the database and the per-run budget.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from citation_linker import (
    Catalog,
    Context,
    Link,
    break_tie_by_cues,
    break_tie_by_pinpoint,
    break_tie_by_text,
    cited_name_mentions,
    court_named_in_passage,
    link_mention,
    link_report,
    tied_court,
)
from citation_rules import Mention, detect, detect_parts

SOURCE = "zeeker-llm"

# Shown on every row, because a principle reads as settled law and none of
# these has been checked. One sentence per source; the evidence behind the
# SG-LegalCite wording is in zeeker.toml's table description.
CAUTION = (
    "Unverified: extracted by Zeeker's language model from the citing judgment "
    "and not checked by a lawyer. Read the judgment before relying on it."
)
EXTRACTOR_VERSION = "principles-1"
TABLE_NAME = "citation_principles"

# Explicit schema: the table is created by Phase 4, not inferred by zeeker
# from a first row, so imports and extraction agree on it from the start.
PRINCIPLE_COLUMNS = {
    "id": str,
    "judgment_id": str,
    "source_url": str,
    "citing_citation": str,
    "cited_case": str,
    "cited_citation": str,
    "cited_judgment_id": str,
    "cited_link_tier": str,
    "key_principle": str,
    "caution": str,
    "issue": str,
    "issue_group": str,
    "facts": str,
    "cited_court_level": str,
    "precedential_weight": str,
    "fragment_id": str,
    "paragraph_number": int,
    "source": str,
    "model": str,
    "created_at": str,
}

# ---------------------------------------------------------------------------
# Courts
# ---------------------------------------------------------------------------

# Names follow SG-LegalCite's "Current Court Level" labels, with the two
# courts it does not cover (the Appellate Division and the SICC) added.
# Every court code eLitigation files judgments under (the codes in its URLs,
# which are the codes in judgments.court).
COURT_LEVEL_NAMES = {
    # Supreme Court
    "SGCA": "Singapore Court of Appeal",
    "SGCAI": "Singapore Court of Appeal International",
    "SGHCA": "Singapore High Court Appellate Division",
    "SGAD": "Singapore High Court Appellate Division",  # its code in early 2021
    "SGHC": "Singapore High Court",
    "SGHCI": "Singapore International Commercial Court",
    "SGHCF": "Singapore High Court Family Division",
    "SGHCR": "Singapore High Court Registrar",
    # State Courts and Family Justice Courts
    "SGDC": "Singapore District Court",
    "SGMC": "Singapore Magistrates' Court",
    "SGPHC": "Singapore Protection from Harassment Court",
    "SGFC": "Singapore Family Court",
    "SGYC": "Singapore Youth Court",
    # Tribunals in the State Courts
    "SGECT": "Singapore Employment Claims Tribunals",
    "SGSCT": "Singapore Small Claims Tribunals",
    "SGCDT": "Singapore Community Disputes Resolution Tribunals",
}
# Rank in the hierarchy. A registrar sits below a judge of the same court.
# The State Courts, the Family Justice Courts below the High Court, and the
# tribunals share the bottom level: none binds another, and the Supreme
# Court binds them all.
_COURT_RANK = {
    "SGCA": 4,
    "SGCAI": 4,
    "SGHCA": 3,
    "SGAD": 3,
    "SGHC": 2,
    "SGHCI": 2,
    "SGHCF": 2,
    "SGHCR": 1,
    "SGDC": 0,
    "SGMC": 0,
    "SGPHC": 0,
    "SGFC": 0,
    "SGYC": 0,
    "SGECT": 0,
    "SGSCT": 0,
    "SGCDT": 0,
}
_NEUTRAL_COURT_RE = re.compile(r"\[\d{4}\]\s*(SG[A-Z]+)(?:\s*\(([A-Z])\))?\s*\d+")


def court_from_citation(citation: str) -> str:
    """Court code of a Singapore neutral citation, "" for anything else.

    A bracketed letter is folded in as eLitigation files it: ``[2022]
    SGHC(I) 4`` is the SICC (SGHCI), ``[2023] SGHC(A) 32`` the Appellate
    Division (SGHCA), ``[2020] SGCA(I) 2`` SGCAI.
    """
    m = _NEUTRAL_COURT_RE.search(citation or "")
    if not m:
        return ""
    return m.group(1) + (m.group(2) or "")


def precedential_weight(cited_court: str, citing_court: str) -> Optional[str]:
    """Binding, Comity or Persuasive, from where the two courts sit.

    A decision of a higher court binds; a decision of a court at the same
    level is followed as a matter of comity; a decision of a lower court is
    persuasive only. None when either court is unknown. This is a rule of
    thumb for sorting, not a ruling on stare decisis: it ignores, among
    other things, when a decision was overruled or departed from.
    """
    a, b = _COURT_RANK.get(cited_court), _COURT_RANK.get(citing_court)
    if a is None or b is None:
        return None
    if a > b:
        return "Binding"
    return "Comity" if a == b else "Persuasive"


# ---------------------------------------------------------------------------
# Linking a cited case to the catalog
# ---------------------------------------------------------------------------


@dataclass
class Resolved:
    """What is known about one cited case after detection and linking."""

    citation: Optional[str] = None  # normalised citation, as written
    judgment_id: Optional[str] = None  # judgments.id, when linked
    tier: Optional[str] = None  # citation_linker tier; None when no citation
    court: str = ""  # cited court code, when it can be told


def _sg_citations(mentions: Sequence[Mention]) -> List[int]:
    return [
        i
        for i, m in enumerate(mentions)
        if m.label == "CITATION" and m.kind in ("sg_neutral", "sg_report")
    ]


def resolve_cited_case(
    catalog: Catalog,
    cited_case: str,
    citing_id: Optional[str] = None,
    citing_date: Optional[str] = None,
) -> Resolved:
    """Resolve a cited case written as a string: ``Re X [2023] 5 SLR 1272``.

    Used for the imported rows, where the cited case arrives as one string
    with no surrounding text. A neutral citation is preferred over a report
    citation when the string carries both. The name passed to the linker is
    the one the detector pairs with the citation, or failing that the text
    before the citation.
    """
    mentions = detect(cited_case)
    idxs = _sg_citations(mentions)
    if not idxs:
        return _resolved_by_name_year(catalog, cited_case, citing_id, citing_date)
    idxs.sort(key=lambda i: (mentions[i].kind != "sg_neutral", mentions[i].start))
    i = idxs[0]
    m = mentions[i]
    named = cited_name_mentions(mentions, cited_case).get(i)
    name = named.text if named else cited_case[: m.start].strip(" ,;:")
    return _resolved(catalog, m, name or None, citing_id, citing_date)


# "Hospital Products Ltd v United States Surgical Corp [1984]": how 91% of
# SG-LegalCite's cited cases are written (and "(1991)" for another 7.5%).
_NAME_YEAR_RE = re.compile(r"^(?P<name>.*\S)\s*[\[(](?P<year>(?:19|20)\d{2})[\])]\s*$")


def _resolved_by_name_year(
    catalog: Catalog,
    cited_case: str,
    citing_id: Optional[str],
    citing_date: Optional[str],
) -> Resolved:
    """Link a cited case written as a name and a year, with no citation.

    The linker matches a report citation on the case name and the report
    year alone (decisions of that year or the one before), so a bare year is
    matched the same way and to the same threshold. A foreign case rarely
    clears it: it would need a Singapore judgment of the same name in those
    years. ``citation`` stays None: there is none to record.
    """
    m = _NAME_YEAR_RE.match((cited_case or "").strip())
    if not m:
        return Resolved()
    link = link_report(catalog, m.group("name"), int(m.group("year")), citing_id, citing_date)
    out = Resolved(tier=link.tier)
    if link.linked:
        out.judgment_id = link.target_id
        target = catalog.by_id.get(link.target_id)
        out.court = target.court if target else ""
    else:
        out.court = tied_court(catalog, link)
    return out


def _resolved(
    catalog: Catalog,
    mention: Mention,
    name: Optional[str],
    citing_id: Optional[str],
    citing_date: Optional[str],
) -> Resolved:
    link: Optional[Link] = link_mention(catalog, mention, name, citing_id, citing_date)
    return _from_link(catalog, mention, link)


def _from_link(
    catalog: Catalog, mention: Mention, link: Optional[Link], court: str = ""
) -> Resolved:
    """A ``Resolved`` from a link, finding the cited court where it can.

    The court comes from the linked judgment; failing that from a tie whose
    candidates all sit in one court; failing that from the neutral citation;
    failing that from ``court``, what the citing passage said.
    """
    citation = mention.normalised or mention.text
    out = Resolved(citation=citation, tier=link.tier if link else None)
    if link is not None and link.linked:
        out.judgment_id = link.target_id
        target = catalog.by_id.get(link.target_id)
        out.court = target.court if target else ""
    if not out.court and link is not None:
        out.court = tied_court(catalog, link)
    if not out.court:
        out.court = court_from_citation(citation)
    if not out.court:
        out.court = court
    return out


# What the tie-breakers may read of a candidate judgment: its strings
# (paragraphs and footnotes) and its numbered paragraphs. None when its text
# is not available; the tie then stands.
TextsOf = Callable[[str], Optional[Sequence[str]]]
ParagraphsOf = Callable[[str], Optional[dict]]


def _resolved_in_passage(
    catalog: Catalog,
    mention: Mention,
    named: Optional[Mention],
    text: str,
    citing: dict,
    texts_of: Optional[TextsOf],
    paragraphs_of: Optional[ParagraphsOf],
) -> Resolved:
    """Like ``_resolved``, but with the citing passage at hand.

    A report citation that ties is put to the linker's tie-breakers, from
    the cheapest: what the passage says about the court or the decision,
    then the paragraph pinpointed ("at [55]"), then the later candidate's
    own text. When nothing is linked, the court the passage names
    ("the Court of Appeal in ...") still gives the cited court.
    """
    name = named.text if named else None
    link = link_mention(
        catalog, mention, name, citing.get("id"), citing.get("decision_date") or None
    )
    ctx = Context(
        text=text,
        name_start=named.start if named else mention.start,
        end=mention.end,
        case_name=name or "",
        citing_court=citing.get("court") or "",
    )
    if link is not None and link.tier == "tied":
        citation = mention.normalised or mention.text
        link = break_tie_by_cues(catalog, link, ctx)
        if link.tier == "tied" and paragraphs_of is not None:
            link = break_tie_by_pinpoint(catalog, link, ctx, paragraphs_of)
        if link.tier == "tied" and texts_of is not None and name:
            link = break_tie_by_text(catalog, link, citation, name, texts_of)
    named_court = "" if (link is not None and link.linked) else court_named_in_passage(ctx)
    return _from_link(catalog, mention, link, named_court)


# ---------------------------------------------------------------------------
# Citing paragraphs of one judgment
# ---------------------------------------------------------------------------


@dataclass
class CitedInParagraph:
    """One Singapore case cited in one fragment of the citing judgment."""

    fragment_id: str
    paragraph_number: Optional[int]
    ordinal: int
    cited_case: str  # name and citation as the judgment writes them
    resolved: Resolved
    context: str  # the citing fragment with its neighbours, for the LLM


def _case_key(cited_case: str, resolved: Resolved) -> str:
    return resolved.judgment_id or re.sub(r"\s+", "", resolved.citation or cited_case).lower()


def citing_paragraphs(
    fragments: Sequence[dict],
    catalog: Catalog,
    citing: dict,
    *,
    context: int = 2,
    max_context_chars: int = 6000,
    limit: int = 40,
    texts_of: Optional[TextsOf] = None,
    paragraphs_of: Optional[ParagraphsOf] = None,
) -> List[CitedInParagraph]:
    """The Singapore cases a judgment cites, paragraph by paragraph.

    ``fragments`` are the judgment's ``judgments_fragments`` rows in ordinal
    order. A case cited in footnotes belongs to the fragment that carries
    the footnote. A case counts once per fragment, and the judgment's own
    citation is never a cited case.

    When a judgment cites more than ``limit`` (case, paragraph) pairs, the
    first paragraph citing each distinct case is kept before any repeat, so
    a long judgment loses repeats rather than cases.
    """
    fragments = list(fragments)
    position = {f["id"]: n for n, f in enumerate(fragments)}
    own = re.sub(r"\s+", "", citing.get("citation") or "")
    found: List[CitedInParagraph] = []
    seen = set()
    for (fid, _part), (text, mentions) in detect_parts(fragments).items():
        names = cited_name_mentions(mentions, text)
        for i in _sg_citations(mentions):
            m = mentions[i]
            citation = m.normalised or m.text
            if own and re.sub(r"\s+", "", citation) == own:
                continue
            named = names.get(i)
            resolved = _resolved_in_passage(
                catalog, m, named, text, citing, texts_of, paragraphs_of
            )
            cited_case = f"{named.text} {citation}" if named else citation
            key = (fid, _case_key(cited_case, resolved))
            if key in seen:
                continue
            seen.add(key)
            n = position[fid]
            frag = fragments[n]
            found.append(
                CitedInParagraph(
                    fragment_id=fid,
                    paragraph_number=frag.get("paragraph_number"),
                    ordinal=frag.get("ordinal", n),
                    cited_case=cited_case,
                    resolved=resolved,
                    context=_context(fragments, n, context, max_context_chars),
                )
            )
    found.sort(key=lambda c: c.ordinal)
    if len(found) <= limit:
        return found
    first, repeats, cases = [], [], set()
    for c in found:
        key = _case_key(c.cited_case, c.resolved)
        (repeats if key in cases else first).append(c)
        cases.add(key)
    return sorted((first + repeats)[:limit], key=lambda c: c.ordinal)


def _render(frag: dict, footnotes: bool = False) -> str:
    text = (frag.get("content_text") or "").strip()
    number = frag.get("paragraph_number")
    if number is not None:
        text = f"[{number}] {text}"
    if footnotes and frag.get("footnote_text"):
        # A case cited only in a footnote is invisible without the note.
        notes = json.loads(frag["footnote_text"])
        text += "".join(f"\nFootnote {i}: {note}" for i, note in enumerate(notes, 1))
    return text


def _context(fragments: Sequence[dict], n: int, width: int, max_chars: int) -> str:
    """Fragment ``n`` with up to ``width`` fragments either side, in reading order.

    The citing fragment is always whole (cut only if it alone is over the
    budget); neighbours are added nearest first while the budget lasts.
    """
    keep = {n: _render(fragments[n], footnotes=True)[:max_chars]}
    budget = max_chars - len(keep[n])
    for step in range(1, width + 1):
        for k in (n - step, n + step):
            if 0 <= k < len(fragments):
                text = _render(fragments[k])
                if text and len(text) + 2 <= budget:
                    keep[k] = text
                    budget -= len(text) + 2
    return "\n\n".join(keep[k] for k in sorted(keep))


# ---------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------

PRINCIPLE_SYSTEM_PROMPT = """You are a Singapore lawyer reading a passage from a court judgment. \
The passage cites an earlier case. State what that case is cited for.

Reply with one JSON object and nothing else, with exactly these keys:
- "key_principle": the legal principle or proposition the cited case is relied on for in this \
passage, in formal judgment-style wording, one to three sentences. State the law, not the facts \
of this dispute, and do not name the parties to this dispute.
- "issue": the precise legal question the passage is addressing, starting with "Whether", \
"When", "How" or "Determining".
- "issue_group": the area of law in two to five words, such as "Damages", "Contract formation", \
"Sentencing" or "Division of matrimonial assets".

Use only what the passage says. If the passage mentions the case without relying on it for any \
proposition of law, reply with {"key_principle": "", "issue": "", "issue_group": ""}."""

FACTS_SYSTEM_PROMPT = """You are a Singapore lawyer. Summarise the factual background of the \
dispute below in two or three sentences, as a lawyer would describe the matter to a colleague. \
Give the parties' relationship, what happened and what is claimed. Leave out the court's \
decision, case citations and paragraph numbers. Reply with the summary only."""

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
MIN_PRINCIPLE_WORDS = 5
MAX_PRINCIPLE_CHARS = 1500
MAX_FACTS_CHARS = 900

LlmCall = Callable[[List[Dict[str, str]]], str]


class BadResponse(ValueError):
    """The model's reply could not be used. The row is skipped, not retried."""


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""


def parse_principle(reply: str) -> Optional[Dict[str, str]]:
    """The three fields from the model's reply.

    Returns None only for an explicit negative: a ``key_principle`` key
    that is present and holds an empty string, which is how the prompt
    tells the model to say the case is not relied on for a proposition of
    law. Raises ``BadResponse`` for everything that is not an answer: no
    JSON object, a missing or non-string ``key_principle`` (so ``{}`` is a
    bad reply, not a "no"), or a principle too thin to be one.
    """
    m = _JSON_RE.search(reply or "")
    if not m:
        raise BadResponse("no JSON object in reply")
    try:
        data = json.loads(m.group())
    except json.JSONDecodeError as exc:
        raise BadResponse(f"invalid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise BadResponse("reply is not a JSON object")
    if not isinstance(data.get("key_principle"), str):
        raise BadResponse("reply has no key_principle string")
    principle = _clean(data["key_principle"])
    if not principle:
        return None
    if len(principle.split()) < MIN_PRINCIPLE_WORDS:
        raise BadResponse(f"principle too short: {principle!r}")
    return {
        "key_principle": principle[:MAX_PRINCIPLE_CHARS],
        "issue": _clean(data.get("issue"))[:500],
        "issue_group": _clean(data.get("issue_group"))[:80],
    }


def principle_messages(cited_case: str, context: str) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": PRINCIPLE_SYSTEM_PROMPT},
        {"role": "user", "content": f"Cited case: {cited_case}\n\nPassage:\n{context}"},
    ]


_FACTS_HEADING_RE = re.compile(r"^\s*(?:#+\s*|\*\*)?Facts\b[^\n]*\n", re.IGNORECASE | re.MULTILINE)
_NEXT_HEADING_RE = re.compile(
    r"^\s*(?:#+\s*|\*\*)?(?:Holding|Held|Reasons|Decision)\b", re.IGNORECASE | re.MULTILINE
)


def facts_input(judgment: dict, fragments: Sequence[dict], max_chars: int = 6000) -> str:
    """Text to compress into the facts extract.

    The Facts section of the judgment's existing AI summary when there is
    one (Phase 3 writes Facts / Holding / Reasons), since it is already a
    digest of the whole judgment. Otherwise the opening numbered
    paragraphs, where a judgment sets out its background.
    """
    summary = judgment.get("summary") or ""
    m = _FACTS_HEADING_RE.search(summary)
    if m:
        rest = summary[m.end() :]
        end = _NEXT_HEADING_RE.search(rest)
        section = (rest[: end.start()] if end else rest).strip()
        if len(section.split()) >= 20:
            return section[:max_chars]
    parts, used = [], 0
    for f in fragments:
        if f.get("paragraph_number") is None:
            continue
        text = _render(f)
        if used + len(text) > max_chars or len(parts) >= 15:
            break
        parts.append(text)
        used += len(text) + 2
    return "\n\n".join(parts)


def extract_facts(judgment: dict, fragments: Sequence[dict], call: LlmCall) -> Optional[str]:
    """Two or three sentences of factual background, or None with no input."""
    text = facts_input(judgment, fragments)
    if not text:
        return None
    reply = call(
        [
            {"role": "system", "content": FACTS_SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ]
    )
    return _clean(reply)[:MAX_FACTS_CHARS] or None


def make_row(
    citing: dict,
    cited: CitedInParagraph,
    fields: Dict[str, str],
    facts: Optional[str],
    model: str,
    created_at: str,
    make_id: Callable[..., str],
) -> Dict[str, Any]:
    """One ``citation_principles`` row for an extracted pair.

    The id hashes the citing judgment, the citing fragment and the cited
    case, not the model's words, so a pair keeps its id across runs and
    models. A re-run does not rely on that to update a row: the caller
    deletes the judgment's extracted rows and writes the new set.
    """
    r = cited.resolved
    citing_court = citing.get("court") or court_from_citation(citing.get("citation") or "")
    return {
        "id": make_id(SOURCE, citing["id"], cited.fragment_id, _case_key(cited.cited_case, r)),
        "judgment_id": citing["id"],
        "source_url": citing.get("source_url") or "",
        "citing_citation": citing.get("citation") or "",
        "cited_case": cited.cited_case,
        "cited_citation": r.citation,
        "cited_judgment_id": r.judgment_id,
        "cited_link_tier": r.tier,
        "key_principle": fields["key_principle"],
        "caution": CAUTION,
        "issue": fields["issue"] or None,
        "issue_group": fields["issue_group"] or None,
        "facts": facts,
        "cited_court_level": COURT_LEVEL_NAMES.get(r.court),
        "precedential_weight": precedential_weight(r.court, citing_court),
        "fragment_id": cited.fragment_id,
        "paragraph_number": cited.paragraph_number,
        "source": SOURCE,
        "model": model,
        "created_at": created_at,
    }


@dataclass
class JudgmentResult:
    rows: List[Dict[str, Any]]
    cited: int  # (case, paragraph) pairs sent to the model
    not_relied_on: int  # model said the case carries no proposition here
    bad_responses: int  # replies that could not be used

    @property
    def complete(self) -> bool:
        """Every pair got an answer, a principle or an explicit negative."""
        return self.bad_responses == 0


def extract_judgment(
    citing: dict,
    fragments: Sequence[dict],
    catalog: Catalog,
    call: LlmCall,
    *,
    model: str,
    created_at: str,
    make_id: Callable[..., str],
    context: int = 2,
    limit: int = 40,
    texts_of: Optional[TextsOf] = None,
    paragraphs_of: Optional[ParagraphsOf] = None,
) -> JudgmentResult:
    """All case–principle rows for one judgment.

    An unusable reply skips that pair and is counted in
    ``bad_responses``; the rows from the usable replies are still returned.
    The caller must not treat a result with ``bad_responses`` as complete.
    An exception from ``call`` (the endpoint is down, the model timed out)
    propagates, so nothing at all is recorded for that attempt.
    """
    cited = citing_paragraphs(
        fragments,
        catalog,
        citing,
        context=context,
        limit=limit,
        texts_of=texts_of,
        paragraphs_of=paragraphs_of,
    )
    if not cited:
        return JudgmentResult([], 0, 0, 0)
    rows: List[Dict[str, Any]] = []
    skipped = bad = 0
    for c in cited:
        reply = call(principle_messages(c.cited_case, c.context))
        try:
            fields = parse_principle(reply)
        except BadResponse:
            bad += 1
            continue
        if fields is None:
            skipped += 1
            continue
        rows.append(make_row(citing, c, fields, None, model, created_at, make_id))
    if rows:
        facts = extract_facts(citing, fragments, call)
        for row in rows:
            row["facts"] = facts
    return JudgmentResult(rows, len(cited), skipped, bad)
