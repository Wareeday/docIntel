"""DocIntel API - compliance-grade OCR-to-JSON and citation-verified RAG (multi-tenant)."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import httpx
import jwt
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from . import audit, db, embeddings, extraction, ocr, rag, review
from .auth import Principal, principal, require_role
from .llm import LLMError
from .config import settings
from .schemas import DOC_TYPES, DevTokenRequest, QueryRequest, ReviewResolve

log = logging.getLogger("docintel")
STATIC = Path(__file__).parent / "static"
DEV_TENANTS = {"acme": UUID("11111111-1111-1111-1111-111111111111"),
               "beta": UUID("22222222-2222-2222-2222-222222222222")}
ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.env != "dev" and settings.jwt_secret.startswith("dev-only"):
        raise RuntimeError("Set JWT_SECRET to a strong secret (or your Supabase JWT secret) when APP_ENV != dev")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    await db.init_pool()
    asyncio.get_running_loop().run_in_executor(None, embeddings.warmup)     # download/load model in the background
    yield
    await db.close_pool()


app = FastAPI(title="DocIntel", version="1.0.0", lifespan=lifespan)


@app.exception_handler(LLMError)
async def llm_unavailable(_, exc: LLMError):
    return JSONResponse({"detail": f"The language model is unavailable: {exc}. Is Ollama running and the model pulled?"}, status_code=503)


@app.middleware("http")
async def security_headers(request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' blob: data:; "
                                               "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
    if not request.url.path.startswith("/static"):
        resp.headers["Cache-Control"] = "no-store"                           # PHI must not be cached by browsers/proxies
    return resp


def _sniff(data: bytes, ext: str) -> bool:
    return {".pdf": data[:5] == b"%PDF-", ".png": data[:8] == b"\x89PNG\r\n\x1a\n",
            ".jpg": data[:3] == b"\xff\xd8\xff", ".jpeg": data[:3] == b"\xff\xd8\xff",
            ".tif": data[:4] in (b"II*\x00", b"MM\x00*"), ".tiff": data[:4] in (b"II*\x00", b"MM\x00*"),
            ".webp": data[:4] == b"RIFF" and data[8:12] == b"WEBP"}.get(ext, False)


# ------------------------------------------------------------------ misc
@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/static/{name}")
async def static_file(name: str):
    f = (STATIC / name).resolve()
    if f.parent != STATIC.resolve() or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f)


@app.get("/health")
async def health():
    llm_ok = model_ok = False
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            r = await c.get(f"{settings.ollama_url}/api/tags")
            llm_ok = r.status_code == 200
            model_ok = any(m.get("name") == settings.llm_model for m in r.json().get("models", []))
    except httpx.HTTPError:
        pass
    return {"db": await db.ping(), "llm": llm_ok, "model_pulled": model_ok, "model": settings.llm_model,
            "tesseract": bool(shutil.which("tesseract")), "env": settings.env}


@app.get("/doc-types")
async def doc_types():
    return [{"key": s.key, "label": s.label, "required": list(s.required)} for s in DOC_TYPES.values()]


@app.post("/auth/dev-token")
async def dev_token(body: DevTokenRequest):
    if settings.env != "dev":
        raise HTTPException(404)
    claims = {"sub": body.user, "tenant_id": str(DEV_TENANTS[body.tenant]), "app_role": body.role,
              "exp": datetime.now(timezone.utc) + timedelta(hours=8)}
    return {"token": jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm),
            "tenant_name": {"acme": "Acme Health", "beta": "Beta Mutual Insurance"}[body.tenant]}


# ------------------------------------------------------------------ documents
@app.post("/documents", status_code=202)
async def upload(background: BackgroundTasks, file: UploadFile = File(...), doc_type: str = Form(...),
                 p: Principal = Depends(principal)):
    if doc_type not in DOC_TYPES:
        raise HTTPException(422, f"doc_type must be one of {list(DOC_TYPES)}")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(415, f"Unsupported file type; allowed: {sorted(ALLOWED_EXT)}")
    limit = settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"File exceeds {settings.max_upload_mb} MB")
    if not _sniff(data, ext):
        raise HTTPException(415, "File content does not match its extension")

    doc_id = uuid4()
    sha = hashlib.sha256(data).hexdigest()
    path = settings.data_dir / str(p.tenant_id) / f"{doc_id}{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    try:
        async with db.tenant_tx(p.tenant_id, p.role) as c:
            await c.execute(
                "insert into documents (id, tenant_id, filename, doc_type, sha256, storage_path, uploaded_by) values ($1,$2,$3,$4,$5,$6,$7)",
                doc_id, p.tenant_id, Path(file.filename).name[:200], doc_type, sha, str(path), p.user)
            await audit.log(c, p.tenant_id, p.user, "document.upload", "document", doc_id, {"doc_type": doc_type, "bytes": len(data)})
    except asyncpg.UniqueViolationError:
        path.unlink(missing_ok=True)
        async with db.tenant_tx(p.tenant_id, p.role) as c:
            existing = await c.fetchval("select id from documents where sha256=$1", sha)
        raise HTTPException(409, {"message": "This exact file was already uploaded", "document_id": str(existing)})
    background.add_task(extraction.process_document, p.tenant_id, doc_id, p.user, p.role)
    return {"id": str(doc_id), "status": "queued"}


@app.get("/documents")
async def list_documents(p: Principal = Depends(principal)):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        rows = await c.fetch(
            "select d.id, d.filename, d.doc_type, d.status, d.page_count, d.error, d.uploaded_by, d.created_at, "
            "e.confidence, e.status as extraction_status, "
            "(select count(*) from review_items r where r.document_id = d.id and r.status = 'open') as open_reviews "
            "from documents d left join extractions e on e.document_id = d.id order by d.created_at desc limit 200")
    return [dict(r) for r in rows]


@app.get("/documents/{doc_id}")
async def get_document(doc_id: UUID, p: Principal = Depends(principal)):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        doc = await c.fetchrow("select id, filename, doc_type, status, page_count, page_dims, error, uploaded_by, created_at "
                               "from documents where id=$1", doc_id)
        if not doc:
            raise HTTPException(404, "Document not found")
        ex = await c.fetchrow("select id, doc_type, data, fields, confidence, status, model, updated_at "
                              "from extractions where document_id=$1", doc_id)
        await audit.log(c, p.tenant_id, p.user, "document.read", "document", doc_id)
    return {"document": dict(doc), "extraction": dict(ex) if ex else None}


async def _doc_page(c, doc_id: UUID, page: int):
    doc = await c.fetchrow("select storage_path, page_count from documents where id=$1", doc_id)
    if not doc or not (1 <= page <= max(doc["page_count"], 1)):
        raise HTTPException(404, "Page not found")
    return doc


@app.get("/documents/{doc_id}/pages/{page}/lines")
async def page_lines(doc_id: UUID, page: int, p: Principal = Depends(principal)):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        await _doc_page(c, doc_id, page)
        rows = await c.fetch("select line_no, text, conf, source, bbox from doc_lines where document_id=$1 and page=$2 order by line_no",
                             doc_id, page)
    return [dict(r) for r in rows]


@app.get("/documents/{doc_id}/pages/{page}/image")
async def page_image(doc_id: UUID, page: int, p: Principal = Depends(principal)):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        doc = await _doc_page(c, doc_id, page)
    png = await asyncio.to_thread(ocr.render_page_png, Path(doc["storage_path"]), page)
    return Response(png, media_type="image/png")


@app.post("/documents/{doc_id}/reprocess", status_code=202)
async def reprocess(doc_id: UUID, background: BackgroundTasks, p: Principal = Depends(require_role("admin"))):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        if not await c.fetchval("select 1 from documents where id=$1", doc_id):
            raise HTTPException(404, "Document not found")
        await c.execute("update documents set status='queued', error=null where id=$1", doc_id)
        await c.execute("delete from review_items where document_id=$1 and kind <> 'rag_answer'", doc_id)
        await audit.log(c, p.tenant_id, p.user, "document.reprocess", "document", doc_id)
    background.add_task(extraction.process_document, p.tenant_id, doc_id, p.user, p.role)
    return {"id": str(doc_id), "status": "queued"}


@app.delete("/documents/{doc_id}", status_code=204)
async def delete_document(doc_id: UUID, p: Principal = Depends(require_role("admin"))):
    """Right-to-erasure: removes the file, lines, chunks, embeddings, extraction and review items."""
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        path = await c.fetchval("delete from documents where id=$1 returning storage_path", doc_id)
        if not path:
            raise HTTPException(404, "Document not found")
        await audit.log(c, p.tenant_id, p.user, "document.delete", "document", doc_id)
    Path(path).unlink(missing_ok=True)
    return Response(status_code=204)


# ------------------------------------------------------------------ review queue
@app.get("/review")
async def list_review(status: str = Query("open", pattern="^(open|approved|corrected|rejected|all)$"),
                      p: Principal = Depends(principal)):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        rows = await c.fetch(
            "select r.id, r.kind, r.document_id, d.filename, r.field_path, r.reason, r.proposed, r.confidence, "
            "r.evidence, r.status, r.created_at, r.resolved_by, r.resolved_at from review_items r "
            "left join documents d on d.id = r.document_id where ($1::text = 'all' or r.status = $1) "
            "order by r.created_at desc limit 200", status)
    return [dict(r) for r in rows]


@app.post("/review/{item_id}/resolve")
async def resolve_review(item_id: UUID, body: ReviewResolve, p: Principal = Depends(require_role("reviewer", "admin"))):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        return await review.resolve(c, p, item_id, body)


# ------------------------------------------------------------------ RAG
@app.post("/query")
async def query(body: QueryRequest, p: Principal = Depends(principal)):
    try:
        ids = [UUID(x) for x in body.document_ids] if body.document_ids else None
    except ValueError:
        raise HTTPException(422, "document_ids must be UUIDs")
    return await rag.answer(p.tenant_id, p.role, p.user, body.question, ids, body.top_k)


# ------------------------------------------------------------------ audit
@app.get("/audit")
async def audit_list(limit: int = Query(100, ge=1, le=500), p: Principal = Depends(require_role("reviewer", "admin"))):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        rows = await c.fetch("select id, actor, action, entity, entity_id, detail, created_at, left(hash, 12) as hash "
                             "from audit_log order by id desc limit $1", limit)
    return [dict(r) for r in rows]


@app.get("/audit/verify")
async def audit_verify(p: Principal = Depends(require_role("reviewer", "admin"))):
    async with db.tenant_tx(p.tenant_id, p.role) as c:
        return await audit.verify_chain(c, p.tenant_id)
