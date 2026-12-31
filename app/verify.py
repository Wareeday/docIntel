"""Citation verification + confidence scoring.

The LLM proposes values and quotes. Nothing is trusted until this module has found the quote in the
OCR'd text of the document, confirmed the value is supported by it, and combined the evidence into a
confidence score. Anything that cannot be verified is routed to human review.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from statistics import mean
from typing import Any, Iterable

from dateutil import parser as dtparser

from .config import settings
from .fuzzy import partial_ratio
from .paths import iter_leaves, normalize_path, parent_paths


@dataclass
class LineRef:
    line_no: int
    text: str
    conf: float = 1.0
    bbox: tuple = (0.0, 0.0, 0.0, 0.0)


@dataclass
class Located:
    page: int
    line_start: int
    line_end: int
    score: float          # 0..1 fuzzy match of the quote against the located lines
    ocr_conf: float       # mean OCR confidence of those lines
    relocated: bool       # True if the model's page/line hint was wrong and we corrected it
    bboxes: list
    text: str             # the document's own text for those lines (authoritative evidence)


def norm(s: Any) -> str:
    s = unicodedata.normalize("NFKC", str(s)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s)).strip()


# ------------------------------------------------------------------ locating quotes
def locate_quote(page: int, quote: str, lines: list[LineRef], hint: tuple[int, int] | None = None,
                 min_score: float | None = None, max_window: int = 8) -> Located | None:
    """Find the smallest run of consecutive lines containing `quote` (fuzzy, OCR-tolerant)."""
    min_score = settings.citation_min_score if min_score is None else min_score
    q = norm(quote)
    if len(q) < 2 or not lines:
        return None
    normed = [norm(l.text) for l in lines]
    hs, he = hint if hint and hint[0] else (None, None)
    he = he or hs

    for size in range(1, min(max_window, len(lines)) + 1):
        best = None
        for i in range(len(lines) - size + 1):
            w = " ".join(normed[i:i + size])
            if len(w) < 0.9 * len(q):          # window too small to hold the quote
                continue
            s = partial_ratio(q, w)
            if s < min_score:
                continue
            dist = abs(lines[i].line_no - hs) if hs is not None else 0
            key = (round(s), -dist)             # best score first, then closest to the model's hint
            if best is None or key > best[0]:
                best = (key, i, s)
        if best:
            _, i, s = best
            win = lines[i:i + size]
            ls, le = win[0].line_no, win[-1].line_no
            relocated = hs is not None and not (le >= hs - 1 and ls <= he + 1)
            return Located(page, ls, le, s / 100.0, mean(l.conf for l in win), relocated,
                           [tuple(l.bbox) for l in win], "\n".join(l.text for l in win))
    return None


def locate_anywhere(quote: str, pages: dict[int, list[LineRef]], hint_page: int,
                    hint_lines: tuple[int, int] | None, min_score: float | None = None) -> Located | None:
    """Try the cited page first, then neighbouring pages (models often get page numbers wrong)."""
    order = sorted(pages, key=lambda p: (abs(p - hint_page), p))
    for p in order:
        loc = locate_quote(p, quote, pages[p], hint_lines if p == hint_page else None, min_score)
        if loc:
            if p != hint_page:
                loc.relocated = True
            return loc
    return None


# ------------------------------------------------------------------ value checks
_DATE_RES = [
    r"\b\d{4}-\d{1,2}-\d{1,2}\b",
    r"\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b",
    r"\b[A-Za-z]{3,9}\.? \d{1,2}(?:st|nd|rd|th)?,? \d{4}\b",
    r"\b\d{1,2}(?:st|nd|rd|th)? (?:of )?[A-Za-z]{3,9}\.?,? \d{4}\b",
]
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")


def dates_in(text: str) -> set[date]:
    """All dates in text. Ambiguous numeric dates (03/04/2024) count under both readings."""
    out: set[date] = set()
    for rx in _DATE_RES:
        for m in re.findall(rx, text):
            for dayfirst in (False, True):
                try:
                    out.add(dtparser.parse(m, dayfirst=dayfirst).date())
                except (ValueError, OverflowError):
                    pass
    return out


def numbers_in(text: str) -> list[float]:
    return [float(x.replace(",", "")) for x in re.findall(r"(?<!\w)[+-]?\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?", text) if x.replace(",", "")]


def numbers_supported(statement: str, evidence: str) -> bool:
    """Every number in a generated statement must appear in its evidence."""
    have = {round(n, 6) for n in numbers_in(evidence)}
    return all(round(n, 6) in have for n in numbers_in(statement))


def value_supported(value: Any, quote: str) -> bool:
    """Is the extracted value literally supported by the quoted text?"""
    if value is None or not quote:
        return False
    if isinstance(value, bool):
        return True                      # a boolean has no literal form; the quote's existence is the evidence
    if isinstance(value, (int, float)):
        return any(abs(n - float(value)) < 1e-6 for n in numbers_in(quote))
    s = str(value).strip()
    if _ISO.fullmatch(s):
        try:
            return date.fromisoformat(s) in dates_in(quote)
        except ValueError:
            return False
    nv, nq = norm(s), norm(quote)
    if not nv:
        return False
    if nv in nq:
        return True
    # Identifiers, amounts, codes: exact only (a one-character difference is a different value).
    # Fuzzy tolerance is reserved for long free text with no digits (line-wrap / spacing noise).
    return not re.search(r"\d", nv) and len(nv) >= 20 and partial_ratio(nv, nq) >= 95


def field_confidence(cite_score: float, ocr_conf: float, llm_conf: float, value_ok: bool,
                     relocated: bool = False) -> float:
    """cite_score x OCR quality x (damped) model self-confidence; unsupported values are heavily penalised."""
    c = cite_score * min(1.0, ocr_conf / 0.85) * (0.7 + 0.3 * llm_conf)
    c *= 1.0 if value_ok else 0.3
    c *= 0.95 if relocated else 1.0
    return round(max(0.0, min(1.0, c)), 4)


# ------------------------------------------------------------------ whole-extraction verification
@dataclass
class FieldResult:
    path: str
    value: Any
    confidence: float
    status: str                          # verified | low_confidence | ungrounded | unverified_citation | missing_required
    reasons: list[str] = field(default_factory=list)
    citation: dict | None = None
    ocr_conf: float = 0.0
    llm_conf: float = 0.0

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _clamp01(x: Any, default: float = 0.5) -> float:
    try:
        return max(0.0, min(1.0, float(x)))
    except (TypeError, ValueError):
        return default


def verify_extraction(data: dict, citations: Iterable[dict], pages: dict[int, list[LineRef]],
                      required: Iterable[str] = (), threshold: float | None = None,
                      min_score: float | None = None) -> list[FieldResult]:
    threshold = settings.review_threshold if threshold is None else threshold
    cmap: dict[str, dict] = {}
    for c in citations:
        cmap.setdefault(normalize_path(c.get("field_path", "")), c)

    results: list[FieldResult] = []
    seen: set[str] = set()
    for path, value in iter_leaves(data):
        seen.add(path)
        cit = cmap.get(path) or next((cmap[a] for a in parent_paths(path) if a in cmap), None)
        if not cit:
            results.append(FieldResult(path, value, 0.0, "ungrounded", ["no citation provided by the model"]))
            continue

        llm_conf = _clamp01(cit.get("confidence"))
        page = int(cit.get("page") or 0)
        ls = int(cit.get("line_start") or 0)
        hint = (ls, int(cit.get("line_end") or ls))
        loc = locate_anywhere(str(cit.get("quote", "")), pages, page, hint, min_score)
        if not loc:
            results.append(FieldResult(path, value, 0.0, "unverified_citation",
                                       ["cited quote was not found in the document"], None, 0.0, llm_conf))
            continue

        ok = value_supported(value, loc.text)
        conf = field_confidence(loc.score, loc.ocr_conf, llm_conf, ok, loc.relocated)
        reasons = []
        if not ok:
            reasons.append("value is not supported by the cited text")
        if loc.ocr_conf < 0.85:
            reasons.append(f"low OCR confidence ({loc.ocr_conf:.0%})")
        if loc.score < 0.95:
            reasons.append(f"quote only approximately matches ({loc.score:.0%})")
        if loc.relocated:
            reasons.append("page/line reference corrected from the quote")
        status = "verified" if conf >= threshold else "low_confidence"
        results.append(FieldResult(
            path, value, conf, status, reasons if status != "verified" else [],
            {"page": loc.page, "line_start": loc.line_start, "line_end": loc.line_end,
             "quote": loc.text, "bboxes": loc.bboxes, "relocated": loc.relocated, "score": round(loc.score, 3)},
            round(loc.ocr_conf, 3), llm_conf))

    for r in required:
        if r not in seen:
            results.append(FieldResult(r, None, 0.0, "missing_required", ["required field was not found in the document"]))
    return results


def overall_confidence(results: list[FieldResult]) -> float:
    return round(mean(r.confidence for r in results), 4) if results else 0.0
