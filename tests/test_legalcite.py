"""Tests for resources.legalcite: mapping the SG-LegalCite CSV onto rows."""

from __future__ import annotations

import csv
import io

import pytest

from resources import legalcite

NOW = "2026-12-12T10:00:00"
HEADERS = [
    "Year",
    "Court_Type",
    "Case_Number",
    "URL",
    "Full_Reference",
    "Case Name",
    "Current Court Level",
    "Extract of Facts",
    "Cited Case",
    "Paragraph",
    "Key Principles Illustrated",
    "Issue",
    "Issue Group",
    "Court Level",
    "Precedential Weight (Binding, Comity, or Persuasive)",
]


def record(**overrides) -> dict:
    row = {
        "Year": "2025",
        "Court_Type": "SGHC",
        "Case_Number": "156",
        "URL": "https://www.elitigation.sg/gd/s/2025_SGHC_156",
        "Full_Reference": "[2025] SGHC 156",
        "Case Name": "Re Ariffin Iskandar Sha bin Ali Akbar and other matters",
        "Current Court Level": "Singapore High Court",
        "Extract of Facts": "An applicant was found not yet fit for admission to the Bar.",
        "Cited Case": "Re Suria Shaik Aziz [2023] 5 SLR 1272",
        "Paragraph": "24 The second incident occurred while ...\n25 The AG accepted that ...",
        "Key Principles Illustrated": "Dishonesty is to be distinguished from a lack of academic diligence.",
        "Issue": "Whether the applicant should be admitted to the Bar.",
        "Issue Group": "Admission of Candidate",
        "Court Level": "Singapore High Court",
        "Precedential Weight (Binding, Comity, or Persuasive)": "Comity",
    }
    row.update(overrides)
    return row


def csv_bytes(records, encoding="utf-8", bom=False) -> io.BytesIO:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=HEADERS)
    writer.writeheader()
    writer.writerows(records)
    data = out.getvalue().encode(encoding)
    return io.BytesIO((b"\xef\xbb\xbf" if bom else b"") + data)


class TestNormaliseUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.elitigation.sg/gd/s/2023_SGCA_15",
            "http://elitigation.sg/gd/s/2023_sgca_15/",
            " https://www.elitigation.sg/gd/s/2023_SGCA_015 ",
        ],
    )
    def test_variants_are_one_judgment(self, url):
        assert legalcite.normalise_url(url) == "https://www.elitigation.sg/gd/s/2023_SGCA_15"

    def test_other_urls_are_left_alone(self):
        assert legalcite.normalise_url(" https://example.com/x ") == "https://example.com/x"

    def test_citation_from_url(self):
        url = "https://www.elitigation.sg/gd/s/2023_SGCA_15"
        assert legalcite.citation_from_url(url) == "[2023] SGCA 15"
        assert legalcite.citation_from_url("https://example.com") == ""


class TestFixText:
    def test_utf8_read_as_latin1_is_repaired(self):
        mangled = "the “uplift” approach — s 112".encode("utf-8").decode("latin-1")
        assert legalcite.fix_text(mangled) == "the “uplift” approach — s 112"

    def test_cp1252_punctuation_is_repaired(self):
        mangled = "the “uplift” approach".encode("cp1252").decode("latin-1")
        assert legalcite.fix_text(mangled) == "the “uplift” approach"

    def test_plain_latin1_survives(self):
        assert legalcite.fix_text("café") == "café"

    def test_real_unicode_passes_through(self):
        assert legalcite.fix_text("the “uplift” approach") == "the “uplift” approach"

    def test_whitespace_and_missing_markers(self):
        assert legalcite.fix_text("  a  b\n c ") == "a b c"
        for empty in (None, "", "nan", "NaN", " None "):
            assert legalcite.fix_text(empty) == ""


class TestMapRow:
    def test_fields(self):
        row = legalcite.map_row(record(), NOW)
        assert row["source"] == "sg-legalcite"
        assert row["source_url"] == "https://www.elitigation.sg/gd/s/2025_SGHC_156"
        assert row["judgment_id"] == legalcite.make_id(row["source_url"])
        assert row["citing_citation"] == "[2025] SGHC 156"
        assert row["cited_case"] == "Re Suria Shaik Aziz [2023] 5 SLR 1272"
        assert row["key_principle"].startswith("Dishonesty is to be distinguished")
        assert row["issue_group"] == "Admission of Candidate"
        assert row["precedential_weight"] == "Comity"
        assert row["cited_court_level"] == "Singapore High Court"
        assert row["fragment_id"] is None and row["paragraph_number"] is None
        assert row["created_at"] == NOW

    def test_judgment_text_is_never_imported(self):
        row = legalcite.map_row(record(), NOW)
        assert "Paragraph" not in row
        assert not any("second incident" in str(v) for v in row.values())

    def test_judgment_id_matches_the_judgments_table_scheme(self):
        # judgments.make_id(source_url): 12 hex chars of sha256 of the URL.
        from resources import judgments

        row = legalcite.map_row(record(), NOW)
        assert row["judgment_id"] == judgments.make_id(row["source_url"])

    @pytest.mark.parametrize(
        "overrides",
        [
            {"URL": ""},
            {"URL": "https://example.com/not-a-judgment"},
            {"Cited Case": "nan"},
            {"Key Principles Illustrated": "  "},
        ],
    )
    def test_incomplete_pairs_are_skipped(self, overrides):
        assert legalcite.map_row(record(**overrides), NOW) is None

    def test_citation_falls_back_to_the_url(self):
        row = legalcite.map_row(record(Full_Reference=""), NOW)
        assert row["citing_citation"] == "[2025] SGHC 156"

    def test_weight_is_normalised_and_optional(self):
        key = "Precedential Weight (Binding, Comity, or Persuasive)"
        assert (
            legalcite.map_row(record(**{key: " binding "}), NOW)["precedential_weight"] == "Binding"
        )
        assert legalcite.map_row(record(**{key: ""}), NOW)["precedential_weight"] is None

    def test_id_is_stable_and_distinguishes_principles(self):
        a = legalcite.map_row(record(), NOW)
        b = legalcite.map_row(record(), "2027-01-01T00:00:00")
        c = legalcite.map_row(record(**{"Key Principles Illustrated": "Another principle."}), NOW)
        assert a["id"] == b["id"] != c["id"]


class TestIterRows:
    def test_reads_records_with_multiline_cells(self):
        rows = list(legalcite.iter_rows(csv_bytes([record(), record(URL="")]), NOW))
        assert rows[0]["cited_case"] == "Re Suria Shaik Aziz [2023] 5 SLR 1272"
        assert rows[1] is None

    @pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
    def test_either_encoding_gives_the_same_text(self, encoding):
        rec = record(**{"Key Principles Illustrated": "The “uplift” approach applies — always."})
        (row,) = legalcite.iter_rows(csv_bytes([rec], encoding=encoding), NOW)
        assert row["key_principle"] == "The “uplift” approach applies — always."

    def test_byte_order_mark_on_the_header(self):
        (row,) = legalcite.iter_rows(csv_bytes([record()], bom=True), NOW)
        assert row["citing_citation"] == "[2025] SGHC 156"

    def test_wrong_file_is_refused(self):
        with pytest.raises(legalcite.MissingColumnsError):
            list(legalcite.iter_rows(io.BytesIO(b"a,b\n1,2\n"), NOW))

    def test_published_v2_file_layout(self):
        """COMBINED_ALL_CASES_FINAL_V2.csv as published: different header names
        from the README, no cited-court or weight column (values invented)."""
        v2_headers = [
            "Judgment_URL",
            "Judgment_Reference",
            "Year",
            "Court_Type",
            "Case_Number",
            "Case Name",
            "Current Court Level",
            "Fact_Query",
            "Cited Case",
            "Paragraph",
            "Key Principles Illustrated",
            "Issue",
            "Issue Group",
        ]
        rec = {
            "Judgment_URL": "https://www.elitigation.sg/gd/s/2000_SGCA_1",
            "Judgment_Reference": "[2000] SGCA 1",
            "Year": "2000",
            "Court_Type": "SGCA",
            "Case_Number": "1",
            "Case Name": "Alpha v Beta",
            "Current Court Level": "Singapore Court of Appeal",
            "Fact_Query": "A dispute about an invented contract.",
            "Cited Case": "Gamma v Delta [1998]",
            "Paragraph": "INVENTED JUDGMENT TEXT\nover two lines",
            "Key Principles Illustrated": "An invented principle stated for testing only.",
            "Issue": "Whether the invented term applies",
            "Issue Group": "Contract",
        }
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=v2_headers)
        writer.writeheader()
        writer.writerow(rec)
        (row,) = legalcite.iter_rows(io.BytesIO(out.getvalue().encode("utf-8")), NOW)
        assert row["source_url"] == "https://www.elitigation.sg/gd/s/2000_SGCA_1"
        assert row["judgment_id"] == legalcite.make_id(row["source_url"])
        assert row["citing_citation"] == "[2000] SGCA 1"
        assert row["facts"] == "A dispute about an invented contract."
        assert row["cited_case"] == "Gamma v Delta [1998]"
        # The citing court's level must not be taken for the cited court's.
        assert row["cited_court_level"] is None
        assert row["precedential_weight"] is None
        assert "INVENTED JUDGMENT TEXT" not in repr(row)

    def test_readme_name_wins_when_both_are_present(self):
        headers = HEADERS + ["Judgment_URL"]
        rec = record()
        rec["Judgment_URL"] = "https://www.elitigation.sg/gd/s/1999_SGHC_9"
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=headers)
        writer.writeheader()
        writer.writerow(rec)
        (row,) = legalcite.iter_rows(io.BytesIO(out.getvalue().encode("utf-8")), NOW)
        assert row["source_url"] == "https://www.elitigation.sg/gd/s/2025_SGHC_156"
