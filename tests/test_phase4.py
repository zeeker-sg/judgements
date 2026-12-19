"""Tests for Phase 4 in resources.judgments: the citation_principles table.

4a imports the SG-LegalCite CSV; 4b extracts rows for judgments it does not
cover. Both run against a real SQLite file shaped like a built database.
"""

from __future__ import annotations

import csv
import json

import pytest
import sqlite_utils

from resources import judgments, legalcite, principles
from tests.test_legalcite import HEADERS, record

GOOD_REPLY = json.dumps(
    {
        "key_principle": "Dishonesty is to be distinguished from a lack of academic diligence.",
        "issue": "Whether the incident bears on character.",
        "issue_group": "Admission of Candidate",
    }
)


def judgment(citation: str, name: str, date: str, **extra) -> dict:
    year, court, n = citation.strip("[").replace("]", "").split()
    url = f"https://www.elitigation.sg/gd/s/{year}_{court}_{n}"
    return {
        "id": judgments.make_id(url),
        "citation": citation,
        "case_name": name,
        "decision_date": date,
        "court": court,
        "source_url": url,
        "has_content": 1,
        "summary": None,
        **extra,
    }


SURIA = judgment("[2023] SGHC 100", "Re Suria Shaik Aziz", "2023-04-20")
UZN = judgment("[2021] SGCA 10", "UZN v UZM", "2021-02-01")
ARIFFIN = judgment("[2025] SGHC 156", "Re Ariffin Iskandar Sha bin Ali Akbar", "2025-08-12")
NEW = judgment("[2026] SGHC 20", "Tan v Lim", "2026-02-12")
NEW_DC = judgment("[2026] SGDC 5", "Public Prosecutor v Ong", "2026-03-01")


def fragments_for(j: dict, texts) -> list:
    return [
        {
            "id": f"{j['id']}_{n:04d}",
            "judgment_id": j["id"],
            "ordinal": n,
            "paragraph_number": n + 1,
            "content_text": text,
            "footnote_text": None,
        }
        for n, text in enumerate(texts)
    ]


@pytest.fixture
def table(tmp_path, monkeypatch):
    """A judgments table as zeeker builds it (no primary key), with fragments."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        judgments, "PRINCIPLES_CHECKPOINT_FILE", tmp_path / "checkpoint_principles.json"
    )
    db = sqlite_utils.Database(tmp_path / "test.db")
    db["judgments"].insert_all([SURIA, UZN, ARIFFIN, NEW, NEW_DC])
    judgments._ensure_fragments_table(db)
    db["judgments_fragments"].insert_all(
        fragments_for(
            NEW,
            [
                "The plaintiff claims damages.",
                "Dishonesty differs from carelessness: Re Suria Shaik Aziz [2023] 5 SLR 1272 "
                "at [25]; UZN v UZM [2021] SGCA 10.",
            ],
        )
        + fragments_for(NEW_DC, ["See UZN v UZM [2021] SGCA 10."])
        + fragments_for(ARIFFIN, ["See UZN v UZM [2021] SGCA 10."]),
        alter=True,
    )
    return db["judgments"]


def write_csv(path, records) -> str:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(records)
    return str(path)


RECORDS = [
    record(),  # Ariffin cites Re Suria Shaik Aziz [2023] 5 SLR 1272
    record(
        **{
            "Cited Case": "UZN v UZM [2021] SGCA 10",
            "Key Principles Illustrated": "Adverse inferences need a substratum of evidence.",
        }
    ),
    record(
        **{
            "Cited Case": "Donoghue v Stevenson [1932] AC 562",
            "Key Principles Illustrated": "A duty of care is owed to one's neighbour.",
        }
    ),
    record(URL="https://www.elitigation.sg/gd/s/2019_SGHC_999", Full_Reference="[2019] SGHC 999"),
    record(**{"Cited Case": ""}),  # not a pair
]


@pytest.fixture
def importing(tmp_path, monkeypatch):
    monkeypatch.setattr(judgments, "LEGALCITE_IMPORT", True)
    monkeypatch.setattr(judgments, "LEGALCITE_CSV", write_csv(tmp_path / "legalcite.csv", RECORDS))
    monkeypatch.setattr(judgments, "LEGALCITE_MAX_ROWS", 0)


SUPREME_COURT = ["SGCA", "SGCAI", "SGHCA", "SGHC", "SGHCF", "SGHCR"]


@pytest.fixture
def llm(monkeypatch):
    """A configured LLM whose replies the test controls."""
    calls = []
    state = {"reply": GOOD_REPLY, "error": None}

    def call_once(messages, model, client, **kwargs):
        calls.append(messages)
        if state["error"]:
            raise state["error"]
        if messages[0]["content"] == principles.FACTS_SYSTEM_PROMPT:
            return "A claim for damages between two neighbours."
        reply = state["reply"]
        return reply(messages[1]["content"]) if callable(reply) else reply

    # judgments imports its siblings by bare name (as zeeker loads them), so
    # the module to patch is the one it holds, not resources.summarization.
    monkeypatch.setattr(judgments.summarization, "make_client", lambda: object())
    monkeypatch.setattr(judgments.summarization, "resolve_model", lambda: "test-model")
    monkeypatch.setattr(judgments.summarization, "_call_once", call_once)
    monkeypatch.setattr(judgments, "PRINCIPLES_ENABLED", True)
    monkeypatch.setattr(judgments, "PRINCIPLES_SINCE", "2026-01-01")
    monkeypatch.setattr(judgments, "PRINCIPLES_MAX_PER_RUN", 5)
    # These tests fix the scope to the Supreme Court, so that NEW_DC stands
    # for an out-of-scope judgment; the default scope is every court
    # (test_default_scope_includes_the_state_courts).
    monkeypatch.setattr(judgments, "PRINCIPLES_COURTS", SUPREME_COURT)
    state["calls"] = calls
    return state


def rows(table, where="1=1"):
    return list(table.db["citation_principles"].rows_where(where, order_by="cited_case"))


class TestImport:
    def test_off_by_default(self, table):
        assert judgments._run_phase4_import(table) == judgments._phase4_import_stats()
        assert "citation_principles" not in table.db.table_names()

    def test_imports_and_links(self, table, importing):
        stats = judgments._run_phase4_import(table)
        assert stats == {"imported": 4, "import_skipped": 1, "import_linked": 3, "import_failed": 0}
        by_case = {(r["source_url"][-13:], r["cited_case"]): r for r in rows(table)}

        suria = by_case[("2025_SGHC_156", "Re Suria Shaik Aziz [2023] 5 SLR 1272")]
        assert suria["judgment_id"] == ARIFFIN["id"]
        assert suria["cited_judgment_id"] == SURIA["id"] and suria["cited_link_tier"] == "unique"
        assert suria["cited_citation"] == "[2023] 5 SLR 1272"
        assert suria["source"] == "sg-legalcite"

        uzn = by_case[("2025_SGHC_156", "UZN v UZM [2021] SGCA 10")]
        assert uzn["cited_judgment_id"] == UZN["id"] and uzn["cited_link_tier"] == "exact"

        foreign = by_case[("2025_SGHC_156", "Donoghue v Stevenson [1932] AC 562")]
        assert foreign["cited_judgment_id"] is None and foreign["cited_link_tier"] is None

    def test_citing_judgment_outside_the_catalog_keeps_a_stable_id(self, table, importing):
        judgments._run_phase4_import(table)
        (row,) = rows(table, "source_url like '%2019_SGHC_999'")
        assert row["judgment_id"] == judgments.make_id(row["source_url"])
        assert table.count_where("id = ?", [row["judgment_id"]]) == 0

    def test_no_judgment_text_reaches_the_table(self, table, importing):
        judgments._run_phase4_import(table)
        assert "Paragraph" not in table.db["citation_principles"].columns_dict
        dump = json.dumps(rows(table))
        assert "second incident" not in dump

    def test_second_run_adds_nothing(self, table, importing):
        judgments._run_phase4_import(table)
        stats = judgments._run_phase4_import(table)
        assert stats["imported"] == 0 and stats["import_failed"] == 0
        assert table.db["citation_principles"].count == 4

    def test_counts_rows_not_fts_trigger_changes(self, table, importing):
        # In a deployed database the table has an FTS index with triggers.
        judgments._ensure_principles_table(table.db).enable_fts(
            ["cited_case", "key_principle"], create_triggers=True
        )
        assert judgments._run_phase4_import(table)["imported"] == 4

    def test_max_rows(self, table, importing, monkeypatch):
        monkeypatch.setattr(judgments, "LEGALCITE_MAX_ROWS", 2)
        assert judgments._run_phase4_import(table)["imported"] == 2

    def test_missing_file_is_reported_not_raised(self, table, importing, monkeypatch):
        monkeypatch.setattr(judgments, "LEGALCITE_CSV", "/nonexistent/legalcite.csv")
        assert judgments._run_phase4_import(table)["import_failed"] == 1

    def test_wrong_file_is_reported_not_raised(self, table, importing, monkeypatch, tmp_path):
        bad = tmp_path / "bad.csv"
        bad.write_text("a,b\n1,2\n")
        monkeypatch.setattr(judgments, "LEGALCITE_CSV", str(bad))
        stats = judgments._run_phase4_import(table)
        assert stats["import_failed"] == 1 and stats["imported"] == 0

    def test_no_judgments_table(self, importing):
        assert judgments._run_phase4_import(None)["import_failed"] == 1

    def test_report_citation_is_relinked_for_a_citer_that_predates_the_match(
        self, table, importing, monkeypatch, tmp_path
    ):
        # Two rows cite the same string. For the 2022 citer the 2023 judgment
        # is impossible, so only the later citer links to it.
        early = "https://www.elitigation.sg/gd/s/2022_SGHC_7"
        csv_path = write_csv(
            tmp_path / "two.csv",
            [record(), record(URL=early, Full_Reference="[2022] SGHC 7")],
        )
        table.insert(judgment("[2022] SGHC 7", "A v B", "2022-01-10"))
        monkeypatch.setattr(judgments, "LEGALCITE_CSV", csv_path)
        judgments._run_phase4_import(table)
        linked = {r["citing_citation"]: r["cited_judgment_id"] for r in rows(table)}
        assert linked == {"[2025] SGHC 156": SURIA["id"], "[2022] SGHC 7": None}


class TestExtract:
    def test_extracts_for_judgments_in_scope(self, table, llm):
        stats = judgments._run_phase4_extract(table)
        assert stats["principles"] == 2 and stats["principle_judgments"] == 1
        assert stats["principles_backlog"] == 0
        got = rows(table)
        assert {r["judgment_id"] for r in got} == {NEW["id"]}
        assert [r["cited_judgment_id"] for r in got] == [SURIA["id"], UZN["id"]]
        assert [r["precedential_weight"] for r in got] == ["Comity", "Binding"]
        assert all(r["source"] == "zeeker-llm" and r["model"] == "test-model" for r in got)
        assert all(
            r["fragment_id"] == f"{NEW['id']}_0001" and r["paragraph_number"] == 2 for r in got
        )
        assert all(r["facts"] == "A claim for damages between two neighbours." for r in got)
        (marked,) = table.rows_where("id = ?", [NEW["id"]])
        assert marked["principles_extracted_at"]

    def test_counts_rows_not_fts_trigger_changes(self, table, llm):
        judgments._ensure_principles_table(table.db).enable_fts(
            ["cited_case", "key_principle"], create_triggers=True
        )
        assert judgments._run_phase4_extract(table)["principles"] == 2

    def test_scope_is_the_courts_and_the_cutoff(self, table, llm):
        judgments._run_phase4_extract(table)
        untouched = table.rows_where("id in (?, ?)", [NEW_DC["id"], ARIFFIN["id"]])
        assert all(r["principles_extracted_at"] is None for r in untouched)

    def test_default_scope_includes_the_state_courts(self, table, llm, monkeypatch):
        default = judgments.DEFAULT_PRINCIPLES_COURTS.split(",")
        monkeypatch.setattr(judgments, "PRINCIPLES_COURTS", default)
        assert "SGDC" in default
        judgments._run_phase4_extract(table)
        (dc,) = table.rows_where("id = ?", [NEW_DC["id"]])
        assert dc["principles_extracted_at"] is not None
        uzn = [r for r in rows(table) if r["judgment_id"] == NEW_DC["id"]]
        assert uzn and uzn[0]["precedential_weight"] == "Binding"

    def test_since_can_be_widened(self, table, llm, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_SINCE", "")
        stats = judgments._run_phase4_extract(table)
        # Ariffin, plus the two cited judgments, which have no fragments and
        # so complete with no rows.
        assert stats["principle_judgments"] == 4
        assert ARIFFIN["id"] in {r["judgment_id"] for r in rows(table)}

    def test_judgments_the_import_covers_are_left_to_it(self, table, llm, importing, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_SINCE", "")
        stats = judgments._run_phase4(table)
        assert stats["imported"] == 4
        assert not rows(table, f"judgment_id = '{ARIFFIN['id']}' and source = 'zeeker-llm'")

    def test_second_run_does_nothing(self, table, llm):
        judgments._run_phase4_extract(table)
        before = len(llm["calls"])
        stats = judgments._run_phase4_extract(table)
        assert stats["principle_judgments"] == 0 and len(llm["calls"]) == before

    def test_judgment_without_citations_is_marked_done(self, table, llm):
        table.db.execute("delete from judgments_fragments where judgment_id = ?", [NEW["id"]])
        stats = judgments._run_phase4_extract(table)
        assert stats["principles"] == 0 and stats["principle_judgments"] == 1
        assert llm["calls"] == []

    def test_llm_failure_leaves_the_judgment_for_later(self, table, llm):
        llm["error"] = TimeoutError("endpoint down")
        stats = judgments._run_phase4_extract(table)
        assert stats["principles_failed"] == 1 and stats["principles_backlog"] == 1
        assert rows(table) == []
        state = judgments.load_principles_state()
        assert state["failures"][NEW["id"]]["count"] == 1

        llm["error"] = None
        stats = judgments._run_phase4_extract(table)
        assert stats["principles"] == 2
        assert judgments.load_principles_state()["failures"] == {}

    def test_unusable_replies_do_not_mark_the_judgment_done(self, table, llm):
        llm["reply"] = "{}"
        stats = judgments._run_phase4_extract(table)
        assert stats["principle_judgments"] == 0 and stats["principles_failed"] == 1
        assert stats["principles_backlog"] == 1
        assert rows(table) == []
        (unmarked,) = table.rows_where("id = ?", [NEW["id"]])
        assert unmarked["principles_extracted_at"] is None
        failure = judgments.load_principles_state()["failures"][NEW["id"]]
        assert failure["count"] == 1 and "2 of 2 replies unusable" in failure["last_error"]

    def test_partial_rows_are_kept_and_replaced_when_a_retry_completes(self, table, llm):
        # First attempt: one usable reply, one not. The usable row is kept
        # but the judgment is not marked done.
        llm["reply"] = lambda user: GOOD_REPLY if "Suria" in user.split("\n")[0] else "garbage"
        stats = judgments._run_phase4_extract(table)
        assert stats["principles"] == 1 and stats["principle_judgments"] == 0
        assert [r["cited_judgment_id"] for r in rows(table)] == [SURIA["id"]]
        (unmarked,) = table.rows_where("id = ?", [NEW["id"]])
        assert unmarked["principles_extracted_at"] is None

        # The retry answers everything: both rows, marked, failure cleared.
        llm["reply"] = GOOD_REPLY
        stats = judgments._run_phase4_extract(table)
        assert stats["principles"] == 2 and stats["principle_judgments"] == 1
        assert len(rows(table)) == 2
        (marked,) = table.rows_where("id = ?", [NEW["id"]])
        assert marked["principles_extracted_at"]
        assert judgments.load_principles_state()["failures"] == {}

    def test_a_rerun_corrects_a_row_instead_of_keeping_the_first_answer(self, table, llm):
        judgments._run_phase4_extract(table)
        before = {r["id"]: r["key_principle"] for r in rows(table)}
        table.db.execute("UPDATE judgments SET principles_extracted_at = NULL")
        llm["reply"] = json.dumps(
            {
                "key_principle": "A corrected statement of the principle the case stands for.",
                "issue": "Whether the first answer was wrong.",
                "issue_group": "Professional conduct",
            }
        )
        judgments._run_phase4_extract(table)
        after = {r["id"]: r["key_principle"] for r in rows(table)}
        assert after.keys() == before.keys()  # same pairs, same ids
        assert set(after.values()) == {
            "A corrected statement of the principle the case stands for."
        }

    def test_a_rerun_drops_rows_the_model_now_says_are_not_relied_on(self, table, llm):
        judgments._run_phase4_extract(table)
        table.db.execute("UPDATE judgments SET principles_extracted_at = NULL")
        llm["reply"] = '{"key_principle": ""}'
        stats = judgments._run_phase4_extract(table)
        assert stats["principle_judgments"] == 1 and rows(table) == []

    def test_extraction_never_touches_imported_rows(self, table, llm, importing, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_SINCE", "")
        judgments._run_phase4_import(table)
        imported = rows(table, "source = 'sg-legalcite'")
        # Force extraction onto a judgment the import covers, as an operator
        # widening the scope by hand might.
        monkeypatch.setattr(judgments.legalcite, "SOURCE", "none-covered")
        judgments._run_phase4_extract(table)
        assert rows(table, "source = 'sg-legalcite'") == imported
        assert rows(table, f"judgment_id = '{ARIFFIN['id']}' and source = 'zeeker-llm'")

    def test_repeated_failures_are_quarantined(self, table, llm, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_MAX_RETRIES", 2)
        llm["error"] = TimeoutError("endpoint down")
        judgments._run_phase4_extract(table)
        judgments._run_phase4_extract(table)
        calls = len(llm["calls"])
        stats = judgments._run_phase4_extract(table)
        assert stats["principles_quarantined"] == 1 and len(llm["calls"]) == calls

    def test_stops_after_consecutive_failures(self, table, llm, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_MAX_CONSECUTIVE_FAILURES", 2)
        monkeypatch.setattr(judgments, "PRINCIPLES_MAX_PER_RUN", 50)
        for n in range(6):
            j = judgment(f"[2026] SGHC {100 + n}", f"X{n} v Y{n}", f"2026-05-{n + 1:02d}")
            table.insert(j)
            table.db["judgments_fragments"].insert_all(
                fragments_for(j, ["See UZN v UZM [2021] SGCA 10."])
            )
        llm["error"] = TimeoutError("endpoint down")
        assert judgments._run_phase4_extract(table)["principles_failed"] == 2

    def test_batch_cap(self, table, llm, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_MAX_PER_RUN", 1)
        monkeypatch.setattr(judgments, "PRINCIPLES_SINCE", "")
        stats = judgments._run_phase4_extract(table)
        assert stats["principle_judgments"] == 1 and stats["principles_backlog"] == 3

    def test_disabled(self, table, llm, monkeypatch):
        monkeypatch.setattr(judgments, "PRINCIPLES_ENABLED", False)
        assert judgments._run_phase4_extract(table)["principle_judgments"] == 0
        assert llm["calls"] == []

    def test_no_llm_reports_the_backlog(self, table, llm, monkeypatch):
        monkeypatch.setattr(judgments.summarization, "make_client", lambda: None)
        stats = judgments._run_phase4_extract(table)
        assert stats["principle_judgments"] == 0 and stats["principles_backlog"] == 1

    def test_no_table(self):
        assert judgments._run_phase4_extract(None) == judgments._phase4_extract_stats()


def test_table_schema_and_indexes(table):
    created = judgments._ensure_principles_table(table.db)
    assert created.pks == ["id"]
    assert list(created.columns_dict) == list(principles.PRINCIPLE_COLUMNS)
    indexed = {tuple(i.columns) for i in created.indexes}
    assert {("judgment_id",), ("cited_judgment_id",), ("source",)} <= indexed
    row = legalcite.map_row(record(), "NOW")
    assert set(row) == set(principles.PRINCIPLE_COLUMNS)


class TestCaution:
    """Every row carries a visible warning, whichever writer made it."""

    def test_imported_rows_carry_the_legalcite_warning(self, table, importing):
        judgments._run_phase4_import(table)
        got = {r["caution"] for r in rows(table)}
        assert got == {legalcite.CAUTION}
        assert "44 sample rows" in legalcite.CAUTION

    def test_extracted_rows_carry_the_zeeker_warning(self, table, llm):
        judgments._run_phase4_extract(table)
        extracted = [r for r in rows(table) if r["source"] == principles.SOURCE]
        assert extracted and {r["caution"] for r in extracted} == {principles.CAUTION}

    def test_a_table_made_before_the_column_is_upgraded(self, table):
        db = table.db
        old_columns = {k: v for k, v in principles.PRINCIPLE_COLUMNS.items() if k != "caution"}
        db["citation_principles"].create(old_columns, pk="id")
        base = {k: None for k in old_columns}
        db["citation_principles"].insert_all(
            [
                {**base, "id": "a", "source": legalcite.SOURCE},
                {**base, "id": "b", "source": principles.SOURCE},
            ]
        )
        judgments._ensure_principles_table(db)
        got = {r["id"]: r["caution"] for r in db["citation_principles"].rows}
        assert got == {"a": legalcite.CAUTION, "b": principles.CAUTION}
        # Running it again changes nothing.
        judgments._ensure_principles_table(db)
        assert {r["id"]: r["caution"] for r in db["citation_principles"].rows} == got


def test_imported_rows_get_a_court_and_weight(table, importing):
    """The file has no court or weight columns; both come from the linker
    and the court hierarchy, as for extracted rows."""
    judgments._run_phase4_import(table)
    by_case = {r["cited_case"]: r for r in rows(table) if r["source_url"].endswith("2025_SGHC_156")}
    suria = by_case["Re Suria Shaik Aziz [2023] 5 SLR 1272"]
    assert (suria["cited_court_level"], suria["precedential_weight"]) == (
        principles.COURT_LEVEL_NAMES[SURIA["court"]],
        principles.precedential_weight(SURIA["court"], ARIFFIN["court"]),
    )
    uzn = by_case["UZN v UZM [2021] SGCA 10"]
    assert (uzn["cited_court_level"], uzn["precedential_weight"]) == (
        "Singapore Court of Appeal",
        "Binding",
    )
    foreign = by_case["Donoghue v Stevenson [1932] AC 562"]
    assert foreign["cited_court_level"] is None and foreign["precedential_weight"] is None


def test_court_from_url():
    assert judgments._court_from_url("https://www.elitigation.sg/gd/s/2021_SGHCA_12") == "SGHCA"
    assert judgments._court_from_url("https://example.test/x") == ""
