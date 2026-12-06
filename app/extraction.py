"""Background pipeline for one uploaded document.

queued -> ocr -> embedding -> extracting -> done | needs_review | failed

The LLM call happens OUTSIDE any database transaction so a slow model never holds a connection.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import UUID

from . import audit, embeddings, llm, ocr, rag, verify
from .chunking import make_chunks
from .config import settings
from .db import tenant_tx
from .schemas import DOC_TYPES, DocTypeSpec, extraction_model

log = logging.getLogger("docintel.pipeline")
MAX_REVIEW_ITEMS_PER_DOC = 50
_SLOTS = asyncio.Semaphore(2)          # bound concurrent OCR/LLM jobs on a small free-tier box

SYSTEM_PROMPT = """You are an information-extraction engine for regulated documents ({label}).
Return JSON with two keys: "data" and "citations".

Rules:
1. Use ONLY facts stated in the document. Never guess, infer, or use outside knowledge. If a value is not present, use null (or []).
2. Copy text values verbatim. Do not paraphrase, summarise or normalise wording.
3. Dates must be ISO-8601 (YYYY-MM-DD). Numbers must be plain numbers with no currency symbols or thousands separators.
4. For EVERY non-null value in "data" add one entry to "citations":
   - field_path: where the value sits in data, e.g. patient_name, policies[0].policy_number, skills[2]
   - quote: a short verbatim excerpt from the document that contains the value (do NOT include the [pX:lY] markers)
   - page, line_start, line_end: taken from the [pX:lY] markers of the lines you quoted
   - confidence: 0 to 1
The document lines are prefixed with markers like [p1:l7] = page 1, line 7."""


def render_lines(lines: list[tuple[int, int, str]]) -> str:
    return "\n".join(f"[p{p}:l{n}] {t}" for p, n, t in lines)


async def _set_status(tenant_id: UUID, role: str, doc_id: UUID, status: str, error: str | None = None):
    async with tenant_tx(tenant_id, role) as c:
        await c.execute("update documents set status=$2, error=$3 where id=$1", doc_id, status, error)


def _query_for(spec: DocTypeSpec) -> str:
    return "; ".join(f"{n} {(f.description or '')}" for n, f in spec.model.model_fields.items())


async def _select_text(conn, doc_id: UUID, lines: list[tuple[int, int, str]], spec: DocTypeSpec) -> str:
    """Whole document if it fits the model's context; otherwise the most relevant chunks (hybrid retrieval)."""
    full = render_lines(lines)
    if len(full) <= settings.extract_max_chars:
        return full
    hits = await rag.retrieve(conn, _query_for(spec), k=14, doc_ids=[doc_id])
    keep: dict[tuple[int, int], str] = {}
    for h in hits:
        for i, t in enumerate(h["text"].split("\n")):
            keep[(h["page"], h["line_start"] + i)] = t
    ordered = [(p, n, t) for (p, n), t in sorted(keep.items())]
    return render_lines(ordered)[: settings.extract_max_chars]


async def process_document(tenant_id: UUID, doc_id: UUID, actor: str, role: str = "member") -> None:
    try:
        async with _SLOTS:
            await _pipeline(tenant_id, doc_id, actor, role)
    except Exception as e:  # noqa: BLE001 - last-resort handler, recorded for the operator and the audit trail
        log.exception("pipeline failed for %s", doc_id)
        msg = f"{type(e).__name__}: {e}"[:500]
        await _set_status(tenant_id, role, doc_id, "failed", msg)
        async with tenant_tx(tenant_id, role) as c:
            await audit.log(c, tenant_id, actor, "document.failed", "document", doc_id, {"error": type(e).__name__})


async def _pipeline(tenant_id: UUID, doc_id: UUID, actor: str, role: str) -> None:
    async with tenant_tx(tenant_id, role) as c:
        doc = await c.fetchrow("select * from documents where id=$1", doc_id)
        if not doc:
            return
        for t in ("chunks", "doc_lines", "extractions"):                 # idempotent re-processing
            await c.execute(f"delete from {t} where document_id=$1", doc_id)
        await c.execute("update documents set status='ocr', error=null where id=$1", doc_id)
    spec = DOC_TYPES[doc["doc_type"]]

    # 1) OCR / text layer -------------------------------------------------------------------
    pages = await asyncio.to_thread(ocr.parse_file, Path(doc["storage_path"]))
    lines = [(p.number, i, l.text) for p in pages for i, l in enumerate(p.lines, start=1)]
    if not lines:
        raise ValueError("No text could be read from this document")

    # 2) persist lines + chunks + embeddings --------------------------------------------------
    chunks = make_chunks(lines)
    vectors = await asyncio.to_thread(embeddings.embed_passages, [c.text for c in chunks])
    async with tenant_tx(tenant_id, role) as c:
        await c.executemany(
            "insert into doc_lines (tenant_id, document_id, page, line_no, text, conf, source, bbox) "
            "values ($1,$2,$3,$4,$5,$6,$7,$8)",
            [(tenant_id, doc_id, p.number, i, l.text, l.conf, l.source, list(l.bbox))
             for p in pages for i, l in enumerate(p.lines, start=1)])
        await c.executemany(
            "insert into chunks (tenant_id, document_id, page, line_start, line_end, text, embedding) "
            "values ($1,$2,$3,$4,$5,$6,$7::text::vector)",
            [(tenant_id, doc_id, ch.page, ch.line_start, ch.line_end, ch.text, embeddings.to_pgvector(v))
             for ch, v in zip(chunks, vectors)])
        await c.execute("update documents set page_count=$2, page_dims=$3, status=$4 where id=$1",
                        doc_id, len(pages), [round(p.aspect, 5) for p in pages],
                        "extracting" if spec.model else "done")
        if spec.model is None:
            await audit.log(c, tenant_id, actor, "document.indexed", "document", doc_id, {"pages": len(pages)})
            return

        text = await _select_text(c, doc_id, lines, spec)

    # 3) grounded extraction (no DB connection held while the model thinks) -------------------
    Model = extraction_model(spec)
    user = f"Document type: {spec.label}\n\nDOCUMENT:\n{text}"
    result = await llm.chat_model(Model, SYSTEM_PROMPT.replace("{label}", spec.label), user)
    data = result.data.model_dump(mode="json")
    citations = [c.model_dump() for c in result.citations]

    # 4) verify every value against the real text; score; route ---------------------------------
    refs = {p.number: [verify.LineRef(i, l.text, l.conf, l.bbox) for i, l in enumerate(p.lines, start=1)] for p in pages}
    fields = verify.verify_extraction(data, citations, refs, spec.required)
    confidence = verify.overall_confidence(fields)
    flagged = [f for f in fields if f.status != "verified"]

    async with tenant_tx(tenant_id, role) as c:
        ex_id = await c.fetchval(
            "insert into extractions (tenant_id, document_id, doc_type, data, fields, confidence, status, model) "
            "values ($1,$2,$3,$4,$5,$6,$7,$8) returning id",
            tenant_id, doc_id, spec.key, data, [f.as_dict() for f in fields], confidence,
            "needs_review" if flagged else "auto_approved", settings.llm_model)
        for f in flagged[:MAX_REVIEW_ITEMS_PER_DOC]:
            await c.execute(
                "insert into review_items (tenant_id, kind, document_id, extraction_id, field_path, reason, proposed, confidence, evidence) "
                "values ($1,'extraction_field',$2,$3,$4,$5,$6,$7,$8)",
                tenant_id, doc_id, ex_id, f.path, "; ".join(f.reasons) or f.status, {"value": f.value}, f.confidence, f.citation)
        if len(flagged) > MAX_REVIEW_ITEMS_PER_DOC:
            await c.execute(
                "insert into review_items (tenant_id, kind, document_id, extraction_id, field_path, reason, confidence) "
                "values ($1,'pipeline_error',$2,$3,'(document)',$4,$5)", tenant_id, doc_id, ex_id,
                f"{len(flagged) - MAX_REVIEW_ITEMS_PER_DOC} more low-confidence fields; review the document manually", confidence)
        await c.execute("update documents set status=$2 where id=$1", doc_id, "needs_review" if flagged else "done")
        await audit.log(c, tenant_id, actor, "extraction.complete", "document", doc_id,
                        {"fields": len(fields), "flagged": len(flagged), "model": settings.llm_model})
