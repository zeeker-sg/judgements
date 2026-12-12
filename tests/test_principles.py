"""Tests for resources.principles: case–principle extraction for one judgment."""

from __future__ import annotations

import json

import pytest

from resources import principles
from resources.citation_linker import Catalog

CITING = {
    "id": "ccc",
    "citation": "[2026] SGHC 20",
    "case_name": "Re Ariffin Iskandar Sha bin Ali Akbar and other matters",
    "decision_date": "2026-02-12",
    "court": "SGHC",
    "source_url": "https://www.elitigation.sg/gd/s/2026_SGHC_20",
    "summary": None,
}
CATALOG_ROWS = [
    {
        "id": "aaa",
        "citation": "[2023] SGHC 100",
        "case_name": "Re Suria Shaik Aziz",
        "decision_date": "2023-04-20",
        "court": "SGHC",
    },
    {
        "id": "bbb",
        "citation": "[2021] SGCA 10",
        "case_name": "UZN v UZM",
        "decision_date": "2021-02-01",
        "court": "SGCA",
    },
    CITING,
]


def frag(n: int, text: str, footnotes=None, numbered=True) -> dict:
    return {
        "id": f"ccc_{n:04d}",
        "ordinal": n,
        "paragraph_number": n + 1 if numbered else None,
        "content_text": text,
        "footnote_text": json.dumps(footnotes) if footnotes else None,
    }


FRAGMENTS = [
    frag(0, "The applicant seeks admission to the Bar."),
    frag(
        1,
        "The AG accepted that the incident did not disclose dishonesty, but a lack of academic "
        "diligence: Re Suria Shaik Aziz [2023] 5 SLR 1272 at [25]. See also UZN v UZM "
        "[2021] SGCA 10 and my earlier remarks in [2026] SGHC 20.",
    ),
    frag(2, "I therefore defer the application.", ["See UZN v UZM [2021] 1 SLR 426 at [60]."]),
    frag(3, "Costs are reserved."),
]


@pytest.fixture
def catalog() -> Catalog:
    return Catalog(CATALOG_ROWS)


def make_id(*parts) -> str:
    return "|".join(str(p) for p in parts)


class TestCourts:
    @pytest.mark.parametrize(
        "citation, court",
        [
            ("[2021] SGCA 10", "SGCA"),
            ("[2022] SGHC(I) 4", "SGHCI"),
            ("[2023] 5 SLR 1272", ""),
            ("[2011] EWHC 123 (Ch)", ""),
        ],
    )
    def test_court_from_citation(self, citation, court):
        assert principles.court_from_citation(citation) == court

    @pytest.mark.parametrize(
        "cited, citing, weight",
        [
            ("SGCA", "SGHC", "Binding"),
            ("SGHCA", "SGHC", "Binding"),
            ("SGHC", "SGHCR", "Binding"),
            ("SGHC", "SGHC", "Comity"),
            ("SGCA", "SGCA", "Comity"),
            ("SGHC", "SGCA", "Persuasive"),
            ("SGDC", "SGHC", "Persuasive"),
            ("", "SGHC", None),
            ("SGXX", "SGHC", None),
        ],
    )
    def test_precedential_weight(self, cited, citing, weight):
        assert principles.precedential_weight(cited, citing) == weight


class TestResolveCitedCase:
    def test_neutral_citation_links_exactly(self, catalog):
        r = principles.resolve_cited_case(catalog, "UZN v UZM [2021] SGCA 10")
        assert (r.judgment_id, r.tier, r.court) == ("bbb", "exact", "SGCA")

    def test_report_citation_links_by_name(self, catalog):
        r = principles.resolve_cited_case(catalog, "Re Suria Shaik Aziz [2023] 5 SLR 1272")
        assert (r.citation, r.judgment_id, r.tier) == ("[2023] 5 SLR 1272", "aaa", "unique")

    def test_neutral_citation_wins_over_report_citation(self, catalog):
        r = principles.resolve_cited_case(catalog, "UZN v UZM [2021] 1 SLR 426; [2021] SGCA 10")
        assert (r.citation, r.tier) == ("[2021] SGCA 10", "exact")

    def test_pre_catalog_case_is_not_linked(self, catalog):
        r = principles.resolve_cited_case(catalog, "Public Prosecutor v Tan [1999] 2 SLR(R) 100")
        assert (r.judgment_id, r.tier) == (None, "too_early")

    def test_no_singapore_citation(self, catalog):
        for text in ("Donoghue v Stevenson [1932] AC 562", "Some Case"):
            r = principles.resolve_cited_case(catalog, text)
            assert (r.citation, r.judgment_id, r.tier) == (None, None, None)

    def test_a_judgment_cannot_cite_itself(self, catalog):
        r = principles.resolve_cited_case(
            catalog, "Re Suria Shaik Aziz [2023] 5 SLR 1272", citing_id="aaa"
        )
        assert r.judgment_id is None


class TestCitingParagraphs:
    def test_finds_singapore_cases_per_fragment(self, catalog):
        found = principles.citing_paragraphs(FRAGMENTS, catalog, CITING)
        assert [(c.fragment_id, c.cited_case) for c in found] == [
            ("ccc_0001", "Re Suria Shaik Aziz [2023] 5 SLR 1272"),
            ("ccc_0001", "UZN v UZM [2021] SGCA 10"),
            ("ccc_0002", "UZN v UZM [2021] 1 SLR 426"),
        ]
        assert [c.resolved.judgment_id for c in found] == ["aaa", "bbb", "bbb"]
        assert found[0].paragraph_number == 2

    def test_own_citation_is_not_a_cited_case(self, catalog):
        found = principles.citing_paragraphs(FRAGMENTS, catalog, CITING)
        assert all("[2026] SGHC 20" not in c.cited_case for c in found)

    def test_context_has_neighbours_and_the_footnote(self, catalog):
        found = principles.citing_paragraphs(FRAGMENTS, catalog, CITING, context=1)
        footnoted = found[-1].context
        assert "Footnote 1: See UZN v UZM" in footnoted
        assert "[2] The AG accepted" in footnoted and "[4] Costs are reserved." in footnoted
        assert "[1] The applicant" not in footnoted  # two fragments away

    def test_context_budget_keeps_the_citing_fragment(self, catalog):
        found = principles.citing_paragraphs(
            FRAGMENTS, catalog, CITING, context=2, max_context_chars=300
        )
        assert "Re Suria Shaik Aziz" in found[0].context
        assert len(found[0].context) <= 300

    def test_same_case_twice_in_one_fragment_counts_once(self, catalog):
        fragments = [frag(0, "UZN v UZM [2021] SGCA 10 applies. UZN v UZM [2021] SGCA 10 again.")]
        assert len(principles.citing_paragraphs(fragments, catalog, CITING)) == 1

    def test_limit_drops_repeats_before_distinct_cases(self, catalog):
        fragments = [
            frag(0, "UZN v UZM [2021] SGCA 10 applies."),
            frag(1, "As held in UZN v UZM [2021] SGCA 10, the test is strict."),
            frag(2, "See Re Suria Shaik Aziz [2023] 5 SLR 1272."),
        ]
        found = principles.citing_paragraphs(fragments, catalog, CITING, limit=2)
        assert [c.fragment_id for c in found] == ["ccc_0000", "ccc_0002"]

    def test_no_citations(self, catalog):
        assert principles.citing_paragraphs([frag(0, "Nothing cited.")], catalog, CITING) == []


class TestParsePrinciple:
    GOOD = {
        "key_principle": "Dishonesty is to be distinguished from a lack of academic diligence.",
        "issue": "Whether the incident bears on character.",
        "issue_group": "Admission of Candidate",
    }

    def test_plain_json(self):
        assert principles.parse_principle(json.dumps(self.GOOD)) == self.GOOD

    def test_json_inside_a_code_fence_with_chatter(self):
        reply = f"Here is the answer:\n```json\n{json.dumps(self.GOOD)}\n```"
        assert principles.parse_principle(reply) == self.GOOD

    def test_not_relied_on(self):
        reply = '{"key_principle": "", "issue": "", "issue_group": ""}'
        assert principles.parse_principle(reply) is None

    def test_explicit_negative_needs_only_the_empty_principle(self):
        assert principles.parse_principle('{"key_principle": ""}') is None
        assert principles.parse_principle('{"key_principle": "  "}') is None

    @pytest.mark.parametrize(
        "reply",
        [
            "",
            "I cannot help.",
            "{not json}",
            "{}",
            '{"issue": "Whether x", "issue_group": "Contract"}',
            '{"key_principle": null}',
            '{"key_principle": 42}',
            '{"key_principle": "Too short."}',
            '{"key_principle": 42, "issue": "x"}' * 2,
        ],
    )
    def test_unusable_replies(self, reply):
        with pytest.raises(principles.BadResponse):
            principles.parse_principle(reply)

    def test_an_empty_object_is_not_a_negative(self):
        # A model that returns {} has not said "not relied on"; it has not
        # answered. Counting it as a negative would silently drop the pair.
        with pytest.raises(principles.BadResponse, match="no key_principle"):
            principles.parse_principle("{}")


class TestFactsInput:
    def test_uses_the_facts_section_of_an_existing_summary(self):
        facts = "The applicant sat a law module and submitted an essay. " * 4
        summary = f"Facts\n{facts}\n\nHolding\nThe application is deferred.\n\nReasons\nBecause."
        text = principles.facts_input({**CITING, "summary": summary}, FRAGMENTS)
        assert text == facts.strip()

    def test_falls_back_to_the_opening_numbered_paragraphs(self):
        fragments = [frag(0, "Introduction", numbered=False)] + FRAGMENTS[:2]
        text = principles.facts_input(CITING, fragments)
        assert text.startswith("[1] The applicant seeks admission")
        assert "Introduction" not in text

    def test_empty_judgment(self):
        assert principles.facts_input(CITING, []) == ""


class TestExtractJudgment:
    def _call(self, replies):
        calls = []

        def call(messages):
            calls.append(messages)
            system = messages[0]["content"]
            if system == principles.FACTS_SYSTEM_PROMPT:
                return "An applicant's admission to the Bar was deferred.  "
            return replies[len([c for c in calls if c[0]["content"] == system]) - 1]

        call.calls = calls
        return call

    def test_rows(self, catalog):
        good = json.dumps(TestParsePrinciple.GOOD)
        call = self._call([good, good, good])
        result = principles.extract_judgment(
            CITING, FRAGMENTS, catalog, call, model="test-model", created_at="NOW", make_id=make_id
        )
        assert (result.cited, result.not_relied_on, result.bad_responses) == (3, 0, 0)
        row = result.rows[0]
        assert row["judgment_id"] == "ccc" and row["source"] == "zeeker-llm"
        assert row["cited_case"] == "Re Suria Shaik Aziz [2023] 5 SLR 1272"
        assert row["cited_judgment_id"] == "aaa" and row["cited_link_tier"] == "unique"
        assert row["fragment_id"] == "ccc_0001" and row["paragraph_number"] == 2
        assert row["cited_court_level"] == "Singapore High Court"
        assert row["precedential_weight"] == "Comity"
        assert row["model"] == "test-model" and row["created_at"] == "NOW"
        assert row["facts"] == "An applicant's admission to the Bar was deferred."
        assert result.rows[1]["precedential_weight"] == "Binding"  # Court of Appeal
        assert len({r["id"] for r in result.rows}) == 3
        # One call per citing paragraph and case, plus one for the facts.
        assert len(call.calls) == 4

    def test_unusable_and_not_relied_on_replies_are_counted_not_fatal(self, catalog):
        good = json.dumps(TestParsePrinciple.GOOD)
        call = self._call(["no json here", '{"key_principle": ""}', good])
        result = principles.extract_judgment(
            CITING, FRAGMENTS, catalog, call, model="m", created_at="NOW", make_id=make_id
        )
        assert (len(result.rows), result.not_relied_on, result.bad_responses) == (1, 1, 1)
        assert not result.complete

    def test_complete_when_every_reply_is_an_answer(self, catalog):
        good = json.dumps(TestParsePrinciple.GOOD)
        call = self._call([good, '{"key_principle": ""}', good])
        result = principles.extract_judgment(
            CITING, FRAGMENTS, catalog, call, model="m", created_at="NOW", make_id=make_id
        )
        assert result.complete and result.not_relied_on == 1

    def test_no_citations_means_no_calls(self, catalog):
        call = self._call([])
        result = principles.extract_judgment(
            CITING,
            [frag(0, "Nothing cited.")],
            catalog,
            call,
            model="m",
            created_at="NOW",
            make_id=make_id,
        )
        assert result.rows == [] and call.calls == []

    def test_no_rows_means_no_facts_call(self, catalog):
        call = self._call(['{"key_principle": ""}'] * 3)
        principles.extract_judgment(
            CITING, FRAGMENTS, catalog, call, model="m", created_at="NOW", make_id=make_id
        )
        assert len(call.calls) == 3

    def test_llm_failure_propagates(self, catalog):
        def call(messages):
            raise TimeoutError("endpoint down")

        with pytest.raises(TimeoutError):
            principles.extract_judgment(
                CITING, FRAGMENTS, catalog, call, model="m", created_at="NOW", make_id=make_id
            )

    def test_id_does_not_depend_on_the_models_words(self, catalog):
        a = json.dumps(TestParsePrinciple.GOOD)
        b = json.dumps(
            {**TestParsePrinciple.GOOD, "key_principle": "A differently worded principle here."}
        )
        ids = []
        for reply in (a, b):
            result = principles.extract_judgment(
                CITING,
                FRAGMENTS,
                catalog,
                self._call([reply] * 3),
                model="m",
                created_at="NOW",
                make_id=make_id,
            )
            ids.append([r["id"] for r in result.rows])
        assert ids[0] == ids[1]
