"""Pure-logic tests (no database, no LLM). Run: pytest -q"""
from pathlib import Path

import pytest

from app import ocr
from app.chunking import make_chunks
from app.paths import get_path, iter_leaves, normalize_path, parent_paths, set_path
from app.verify import (LineRef, field_confidence, locate_anywhere, locate_quote, numbers_supported,
                        overall_confidence, value_supported, verify_extraction)

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def L(*texts, conf=1.0):
    return [LineRef(i, t, conf) for i, t in enumerate(texts, 1)]


# ---------------------------------------------------------------- paths
def test_paths_roundtrip():
    d = {"a": [{"b": 1}, {"b": 2}], "c": None, "s": ["x", "y"]}
    assert normalize_path("data.a.0.b") == "a[0].b"
    assert get_path(d, "a[1].b") == 2
    set_path(d, "a[0].b", 9)
    assert dict(iter_leaves(d)) == {"a[0].b": 9, "a[1].b": 2, "s[0]": "x", "s[1]": "y"}
    assert parent_paths("a[0].b") == ["a[0]", "a"]


# ---------------------------------------------------------------- chunking
def test_chunks_never_cross_pages_and_keep_line_numbers():
    lines = [(1, i, "x" * 100) for i in range(1, 21)] + [(2, i, "y" * 100) for i in range(1, 6)]
    chunks = make_chunks(lines, max_chars=450, overlap_lines=1)
    assert all(c.page in (1, 2) for c in chunks)
    for c in chunks:
        assert len(c.text.split("\n")) == c.line_end - c.line_start + 1
    assert chunks[0].line_start == 1 and chunks[-1].page == 2 and chunks[-1].line_end == 5
    p1 = [c for c in chunks if c.page == 1]
    assert p1[-1].line_end == 20 and all(b.line_start > a.line_start for a, b in zip(p1, p1[1:]))


# ---------------------------------------------------------------- quote location
def test_locate_exact_and_multiline():
    lines = L("Policy Number: GL-7740291", "Policy Effective: 01/01/2025", "EACH OCCURRENCE $1,000,000")
    loc = locate_quote(1, "Policy Effective: 01/01/2025", lines, hint=(2, 2))
    assert (loc.line_start, loc.line_end, loc.relocated) == (2, 2, False) and loc.score == 1.0
    loc = locate_quote(1, "GL-7740291 Policy Effective: 01/01/2025", lines)
    assert (loc.line_start, loc.line_end) == (1, 2)


def test_wrong_line_hint_is_relocated_and_wrong_page_too():
    pages = {1: L("alpha beta", "gamma"), 2: L("Insured: Lone Star Mechanical", "a", "b", "c")}
    loc = locate_quote(2, "Lone Star Mechanical", pages[2], hint=(4, 4))
    assert loc.line_start == 1 and loc.relocated
    loc = locate_anywhere("Lone Star Mechanical", pages, hint_page=1, hint_lines=(1, 1))
    assert loc.page == 2 and loc.relocated


def test_ocr_noise_tolerated_but_fabrication_rejected():
    lines = L("Patient Name: Maria L. Hernandez")
    assert locate_quote(1, "Patient Name: Maria L. Hernandes", lines)            # 1 char OCR slip
    assert locate_quote(1, "Patient Name: Robert Q. Whitfield", lines) is None   # hallucination
    assert locate_quote(1, "a quote that is much longer than the single short line", L("short")) is None


# ---------------------------------------------------------------- value support
@pytest.mark.parametrize("value,quote,ok", [
    ("2025-09-18", "Date of Encounter: 09/18/2025", True),
    ("2025-09-18", "Date of Encounter: September 18, 2025", True),
    ("2025-09-19", "Date of Encounter: 09/18/2025", False),
    (1000000, "EACH OCCURRENCE $1,000,000", True),
    (2000000, "EACH OCCURRENCE $1,000,000", False),
    (5.5, "rebate of 5.5% on net sales", True),
    ("Maria L. Hernandes", "Patient Name: Maria L. Hernandez", False),   # names must match too
    ("GL-7740291", "Policy Number: GL-7740291", True),
    ("GL-7740299", "Policy Number: GL-7740291", False),
    ("Maria L. Hernandez", "Patient Name: Maria L. Hernandez", True),
])
def test_value_supported(value, quote, ok):
    assert value_supported(value, quote) is ok


def test_numbers_guard():
    assert numbers_supported("Payment is due in 30 days", "payable within thirty (30) days")
    assert not numbers_supported("Payment is due in 45 days", "payable within thirty (30) days")


def test_confidence_ordering():
    best = field_confidence(1.0, 1.0, 0.9, True)
    assert best > field_confidence(1.0, 0.6, 0.9, True) > field_confidence(1.0, 0.6, 0.9, False)
    assert field_confidence(1.0, 1.0, 0.9, True, relocated=True) < best


# ---------------------------------------------------------------- full verification
def _pages():
    return {1: L("Patient Name: Maria L. Hernandez", "DOB: 03/14/1962 MRN: 00482913",
                 "Date of Encounter: 09/18/2025", "Allergies: Penicillin (rash), Sulfa drugs")}


def test_verify_extraction_routes_bad_fields_to_review():
    data = {"patient_name": "Maria L. Hernandez", "date_of_birth": "1962-03-14", "mrn": "00482913",
            "encounter_date": "2025-09-19",                # wrong day -> value not supported
            "allergies": ["Penicillin", "Latex"],          # 'Latex' hallucinated
            "provider_name": "Dr. Okafor", "insurer": None}
    cites = [
        {"field_path": "patient_name", "quote": "Patient Name: Maria L. Hernandez", "page": 1, "line_start": 1, "line_end": 1, "confidence": 0.9},
        {"field_path": "date_of_birth", "quote": "DOB: 03/14/1962", "page": 1, "line_start": 4, "line_end": 4, "confidence": 0.9},  # wrong line hint
        {"field_path": "mrn", "quote": "MRN: 00482913", "page": 1, "line_start": 2, "line_end": 2, "confidence": 0.9},
        {"field_path": "encounter_date", "quote": "Date of Encounter: 09/18/2025", "page": 1, "line_start": 3, "line_end": 3, "confidence": 0.95},
        {"field_path": "allergies[0]", "quote": "Allergies: Penicillin (rash)", "page": 1, "line_start": 4, "line_end": 4, "confidence": 0.9},
        {"field_path": "allergies[1]", "quote": "Allergic to latex gloves", "page": 1, "line_start": 4, "line_end": 4, "confidence": 0.9},
    ]
    res = {r.path: r for r in verify_extraction(data, cites, _pages(), required=["patient_name", "insurance_id"])}
    assert res["patient_name"].status == "verified" and res["patient_name"].citation["line_start"] == 1
    assert res["date_of_birth"].status == "verified" and res["date_of_birth"].citation["relocated"]
    assert res["mrn"].status == "verified"
    assert res["encounter_date"].status == "low_confidence"                 # right quote, wrong value
    assert res["allergies[0]"].status == "verified"
    assert res["allergies[1]"].status == "unverified_citation"              # fabricated evidence
    assert res["provider_name"].status == "ungrounded"                      # no citation at all
    assert res["insurance_id"].status == "missing_required"
    assert "insurer" not in res                                             # nulls are not fields
    assert overall_confidence(list(res.values())) < 0.75


# ---------------------------------------------------------------- real documents
def test_native_pdf_end_to_end():
    pages = ocr.parse_file(SAMPLES / "clinical_note.pdf")
    refs = {p.number: [LineRef(i, l.text, l.conf, l.bbox) for i, l in enumerate(p.lines, 1)] for p in pages}
    loc = locate_anywhere("MRN: 00482913", refs, 1, (1, 1))
    assert loc and loc.line_start == 3 and loc.ocr_conf == 1.0 and 0 <= loc.bboxes[0][0] < loc.bboxes[0][2] <= 1


@pytest.mark.skipif(not __import__("shutil").which("tesseract"), reason="tesseract not installed")
def test_scanned_pdf_uses_ocr_and_citations_still_verify():
    pages = ocr.parse_file(SAMPLES / "clinical_note_scanned.pdf")
    assert pages[0].lines[0].source == "ocr"
    refs = {p.number: [LineRef(i, l.text, l.conf, l.bbox) for i, l in enumerate(p.lines, 1)] for p in pages}
    data = {"patient_name": "Maria L. Hernandez", "encounter_date": "2025-09-18"}
    cites = [{"field_path": "patient_name", "quote": "Patient Name: Maria L. Hernandez", "page": 1, "line_start": 2, "line_end": 2, "confidence": .9},
             {"field_path": "encounter_date", "quote": "Date of Encounter: 09/18/2025", "page": 1, "line_start": 4, "line_end": 4, "confidence": .9}]
    res = verify_extraction(data, cites, refs)
    assert all(r.status == "verified" for r in res), [r.as_dict() for r in res]
    assert all(r.ocr_conf < 1.0 for r in res)                               # OCR confidence is carried through
