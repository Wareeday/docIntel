"""Citation-verified RAG.

retrieve  : pgvector cosine + Postgres full-text, fused with Reciprocal Rank Fusion (all under RLS)
answer    : the LLM must return claims, each with a verbatim quote + page/line. Every claim is re-located in
            the OCR'd lines; claims whose evidence cannot be found are DROPPED, never shown. Numbers in a claim
            must appear in its evidence. Low confidence or no evidence -> human review queue.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from collections import defaultdict
from statistics import mean
from uuid import UUID

from . import audit, embeddings, llm, verify
from .config import settings
from .db import tenant_tx
from .schemas import RagAnswer

HYBRID_SQL = """
with sem as (
  select id, row_number() over (order by embedding <=> $1::text::vector) as r
  from chunks where ($3::uuid[] is null or document_id = any($3))
  order by embedding <=> $1::text::vector limit 40
), lex as (
  select id, row_number() over (order by ts_rank_cd(tsv, q) desc) as r
  from chunks, to_tsquery('english', $2) q
  where $2 <> '' and tsv @@ q and ($3::uuid[] is null or document_id = any($3))
  order by ts_rank_cd(tsv, q) desc limit 40
), fused as (
  select coalesce(sem.id, lex.id) as id,
         coalesce(1.0 / (60 + sem.r), 0) + coalesce(1.0 / (60 + lex.r), 0) as score
  from sem full join lex on sem.id = lex.id
)
select c.id, c.document_id, d.filename, c.page, c.line_start, c.line_end, c.text,
       1 - (c.embedding <=> $1::text::vector) as sim, f.score
from fused f join chunks c on c.id = f.id join documents d on d.id = c.document_id
order by f.score desc limit $4
"""

SYSTEM_PROMPT = """You answer questions using ONLY the numbered passages provided. Lines look like [D1 p3:l12] text
(document D1, page 3, line 12).
Return JSON: answerable, claims, confidence.
- Each claim is ONE factual statement with: source (e.g. D1), page, line_start, line_end, and quote (a short
  verbatim excerpt from those lines that supports the statement).
- Do not state anything the passages do not support. Copy numbers exactly.
- If the passages do not contain the answer, set answerable=false and claims=[]. Never guess."""


async def retrieve(conn, question: str, k: int = 8, doc_ids: list[UUID] | None = None) -> list[dict]:
    vec = embeddings.to_pgvector(await asyncio.to_thread(embeddings.embed_query, question))
    toks = [t for t in re.findall(r"[a-z0-9]+", question.lower()) if len(t) > 2][:12]
    await conn.execute("set local hnsw.ef_search = 100")        # keep recall up when RLS/doc filters are selective
    rows = await conn.fetch(HYBRID_SQL, vec, " | ".join(toks), doc_ids, k)
    return [dict(r) for r in rows]


def _context(hits: list[dict]) -> tuple[str, dict[str, UUID]]:
    labels: dict[str, str] = {}
    names: dict[str, str] = {}
    lines: dict[str, dict[tuple[int, int], str]] = defaultdict(dict)
    for h in hits:
        label = labels.setdefault(str(h["document_id"]), f"D{len(labels) + 1}")
        names[label] = h["filename"]
        for i, t in enumerate(h["text"].split("\n")):
            lines[label][(h["page"], h["line_start"] + i)] = t
    out = []
    for label, rows in lines.items():
        out.append(f"--- {label} ({names[label]}) ---")
        prev = None
        for (p, n), t in sorted(rows.items()):
            if prev and (p, n) != (prev[0], prev[1] + 1):
                out.append("...")
            out.append(f"[{label} p{p}:l{n}] {t}")
            prev = (p, n)
    return "\n".join(out), {v: UUID(k) for k, v in labels.items()}


async def _queue(tenant_id, role, actor, reason: str, confidence: float, evidence: dict) -> str:
    async with tenant_tx(tenant_id, role) as c:
        rid = await c.fetchval(
            "insert into review_items (tenant_id, kind, reason, confidence, evidence) values ($1,'rag_answer',$2,$3,$4) returning id",
            tenant_id, reason, confidence, evidence)
        await audit.log(c, tenant_id, actor, "review.queued", "review_item", rid, {"kind": "rag_answer"})
    return str(rid)


async def answer(tenant_id: UUID, role: str, actor: str, question: str, doc_ids: list[UUID] | None, top_k: int) -> dict:
    async with tenant_tx(tenant_id, role) as c:
        hits = await retrieve(c, question, top_k, doc_ids)
        await audit.log(c, tenant_id, actor, "rag.query", "query", None,
                        {"q_sha": hashlib.sha256(question.encode()).hexdigest()[:16], "hits": len(hits)})
    top_sim = max((h["sim"] for h in hits), default=0.0)

    def abstain(reason: str, conf: float = 0.0) -> dict:
        return {"answer": None, "answerable": False, "confidence": conf, "needs_review": True,
                "reason": reason, "citations": [], "review_item_id": None}

    async def abstain_and_queue(reason: str, conf: float = 0.0, extra: dict | None = None) -> dict:
        res = abstain(reason, conf)
        res["review_item_id"] = await _queue(tenant_id, role, actor, reason, conf, {"question": question, **(extra or {})})
        return res

    if not hits or top_sim < settings.min_retrieval_sim:
        return await abstain_and_queue("No sufficiently relevant passage found in the indexed documents")

    context, label_to_doc = _context(hits)
    parsed = await llm.chat_model(RagAnswer, SYSTEM_PROMPT, f"Question: {question}\n\nPASSAGES:\n{context}")
    if not parsed.answerable or not parsed.claims:
        return await abstain_and_queue("The documents do not contain a supported answer", parsed.confidence)

    # -- verify every claim against the document's real OCR lines (only pages that were retrieved)
    pairs = sorted({(h["document_id"], h["page"]) for h in hits}, key=lambda x: (str(x[0]), x[1]))
    async with tenant_tx(tenant_id, role) as c:
        rows = await c.fetch(
            "select l.document_id, l.page, l.line_no, l.text, l.conf, l.bbox, d.filename from doc_lines l "
            "join unnest($1::uuid[], $2::int[]) as w(d, p) on l.document_id = w.d and l.page = w.p "
            "join documents d on d.id = l.document_id order by l.document_id, l.page, l.line_no",
            [d for d, _ in pairs], [p for _, p in pairs])
    pages: dict[UUID, dict[int, list[verify.LineRef]]] = defaultdict(lambda: defaultdict(list))
    filenames: dict[UUID, str] = {}
    for r in rows:
        pages[r["document_id"]][r["page"]].append(verify.LineRef(r["line_no"], r["text"], r["conf"], tuple(r["bbox"])))
        filenames[r["document_id"]] = r["filename"]

    kept, citations, dropped = [], [], 0
    for cl in parsed.claims:
        doc_id = label_to_doc.get(cl.source)
        loc = doc_id and verify.locate_anywhere(cl.quote, pages[doc_id], cl.page, (cl.line_start, cl.line_end))
        if not loc:
            dropped += 1
            continue
        nums_ok = verify.numbers_supported(cl.statement, loc.text)
        conf = verify.field_confidence(loc.score, loc.ocr_conf, parsed.confidence, nums_ok, loc.relocated)
        kept.append(conf)
        n = len(citations) + 1
        citations.append({"n": n, "statement": cl.statement, "document_id": str(doc_id), "filename": filenames[doc_id],
                          "page": loc.page, "line_start": loc.line_start, "line_end": loc.line_end,
                          "quote": loc.text, "bboxes": loc.bboxes, "confidence": conf,
                          "numbers_supported": nums_ok})

    if not kept:
        return await abstain_and_queue("None of the model's claims could be verified in the source documents", parsed.confidence)

    coverage = len(kept) / (len(kept) + dropped)
    confidence = round(mean(kept) * coverage * min(1.0, top_sim / 0.55), 4)
    text = " ".join(f"{c['statement']} [{c['n']}]" for c in citations)
    needs_review = confidence < settings.review_threshold
    item_id = None
    if needs_review:
        item_id = await _queue(tenant_id, role, actor, f"Low-confidence answer ({confidence:.0%})", confidence,
                               {"question": question, "answer": text, "citations": citations, "dropped_claims": dropped})
    return {"answer": text, "answerable": True, "confidence": confidence, "needs_review": needs_review,
            "reason": f"{dropped} unverifiable claim(s) removed" if dropped else None,
            "citations": citations, "review_item_id": item_id}
