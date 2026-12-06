# DocIntel

Compliance-grade, multi-tenant **OCR → structured JSON** and **citation-verified RAG** for messy documents
(clinical notes, ACORD insurance certificates, rebate contracts, resumes). Every extracted value carries the
exact **page and line** it came from, a **confidence score**, and anything doubtful lands in a **human review queue**.

Runs entirely on open-source software, on your own machine. **Cost: $0.** Documents never leave the box.

```
 browser UI ──► FastAPI ──► Postgres + pgvector  (Row-Level Security: tenant isolation enforced by the DB)
                  │  ├─► pdfplumber / pypdfium2 + Tesseract   born-digital text layer, or OCR for scans
                  │  ├─► fastembed (bge-small, 384-d)         local embeddings
                  │  └─► Ollama (qwen2.5, JSON-schema output) local LLM
                  └─► verifier: re-finds every quote in the OCR lines, checks the value, scores, routes
```

| Layer | Tool | Licence |
|---|---|---|
| API | FastAPI, Pydantic v2, asyncpg | MIT / BSD |
| Database | PostgreSQL + pgvector (+ optional Supabase, same SQL) | PostgreSQL / Apache |
| OCR | pdfplumber, pypdfium2, Tesseract | MIT / Apache |
| Embeddings | fastembed (BAAI/bge-small-en-v1.5) | Apache / MIT |
| LLM | Ollama + Qwen2.5 (7B is Apache-2.0; check the licence of any other model you swap in) | MIT / Apache |
| UI | Vanilla JS, no build step, no external requests | - |

## Quick start (Docker)

```bash
cp .env.example .env
docker compose up -d --build
docker compose exec ollama ollama pull qwen2.5:7b-instruct     # one-time, ~4.7 GB. Low RAM? qwen2.5:3b-instruct
open http://localhost:8000                                      # sign in as Acme Health / reviewer
```

Upload `samples/clinical_note.pdf` (type: Clinical note). Try `samples/clinical_note_scanned.pdf` too: it is
an image-only PDF, so it goes through Tesseract and you will see lower OCR confidence carried into the score.
All samples are **synthetic** (no real patient data).

Verify the whole stack, including tenant isolation, from the command line:

```bash
pip install httpx asyncpg && python scripts/smoke_test.py
```

If you change `db/*.sql` after the first start: `docker compose down -v && docker compose up -d`.

## How trust is established

1. **Grounded generation.** The LLM sees the document as numbered lines (`[p1:l7] ...`) and must return Pydantic-typed JSON
   *plus* one citation per value: a verbatim quote and its page/line.
2. **Re-location.** The verifier finds the quote again in the OCR'd lines (fuzzy, OCR-tolerant). If the model got the
   page/line wrong the citation is **corrected from the quote**; if the quote does not exist, the value is rejected.
3. **Value check.** The value must be supported by the quoted text: dates in any common format, numbers regardless of
   formatting, identifiers and names **exactly** (a one-character difference is a different value).
4. **Confidence** = citation match x OCR quality x damped model self-confidence, heavily penalised if the value is unsupported.
5. **Routing.** Below `REVIEW_THRESHOLD` (default 0.75), uncited, unverifiable, or missing *required* fields become review items
   with the evidence attached. Reviewers approve, correct (re-validated against the schema) or reject; each decision is audited.
6. **RAG answers** are claim-by-claim: every claim needs a quote that is found again in the source; unverifiable claims are
   dropped, numbers in a claim must appear in its evidence, weak retrieval abstains. Low confidence goes to the same queue.

## Multi-tenancy and audit

* Every table has `tenant_id` and **forced RLS**. The API connects as `app_user` (cannot bypass RLS) and, per transaction, runs
  `set_config('app.tenant_id', ...)`. A bug in an API query still cannot cross tenants, and pgvector search is covered too.
* Review decisions are restricted to `reviewer`/`admin` **in the database**, not only in the API. Only admins can delete.
* `audit_log` is append-only for the app role and **hash-chained** per tenant (`/audit/verify`). Entries hold ids and counts only, never PHI.
* Uploads are size-limited, content-sniffed, stored under `DATA_DIR/<tenant>/`; responses are `no-store`; strict CSP; all document text is HTML-escaped in the UI.
* `DELETE /documents/{id}` erases file, lines, chunks, embeddings, extraction and review items (admin only, audited).

## Auth

Dev: `POST /auth/dev-token` (only when `APP_ENV=dev`). Production: send a JWT signed HS256 with your secret. With **Supabase Auth**,
set `JWT_SECRET` to the project's JWT secret and put `tenant_id` and `app_role` (`member|reviewer|admin`) in `app_metadata`.

## Using Supabase instead of the local Postgres

Free tier works: run `db/001_schema.sql` in the SQL editor (pgvector is available), set `DATABASE_URL` to the connection string of
the **`app_user`** role (change its password first), and keep `statement_cache_size=0` (already set) for the pooler. Create tenants
with `insert into tenants`. Documents are still stored on `DATA_DIR`; swap to Supabase Storage if you deploy statelessly.

## Run without Docker

```bash
sudo apt install tesseract-ocr postgresql-16-pgvector      # or your platform's equivalent
pip install -r requirements.txt
psql -U postgres -c "create database docintel" && psql -U postgres -d docintel -f db/001_schema.sql -f db/002_seed_dev.sql
ollama pull qwen2.5:7b-instruct
uvicorn app.main:app --reload
```

## API

| | |
|---|---|
| `POST /documents` | multipart `file` + `doc_type`; returns 202, processing runs in the background |
| `GET /documents`, `GET /documents/{id}` | list; document + extraction (`data`, per-field `fields` with citation, bboxes, confidence) |
| `GET /documents/{id}/pages/{n}/image` / `/lines` | rendered page / OCR lines with boxes |
| `GET /review?status=open`, `POST /review/{id}/resolve` | queue; `{action: approve|correct|reject, value?}` |
| `POST /query` | `{question, document_ids?}` -> answer with verified citations |
| `GET /audit`, `GET /audit/verify` | trail, chain verification |
| `POST /documents/{id}/reprocess`, `DELETE /documents/{id}` | admin |

Interactive docs at `/docs`.

## Add a document type

Write a Pydantic model in `app/schemas.py`, register it in `DOC_TYPES` with its required fields. No other change needed:
the JSON schema constrains the LLM, the verifier and the UI are generic.

## Tests

```bash
pip install -r requirements-dev.txt && python scripts/make_samples.py && pytest -q
```
`tests/test_core.py` covers quote location, OCR tolerance, fabricated-evidence rejection, value checks, scoring and routing on real
native and scanned PDFs. `tests/test_schemas.py` covers the contracts. `scripts/smoke_test.py` covers the live stack.

## Limits you should know about

* Not a certified product. For real PHI/financial data you still need TLS, disk encryption, backups, access reviews, a BAA where required, and a security review.
* A small local LLM misses things. That is by design handled as *review items*, not silent errors; use a larger model for better recall.
* Claim verification checks that the quote exists and numbers match; it is not full entailment checking. An NLI model is the natural next step.
* Two-column layouts can merge columns into one line; tables are read line by line. Handwriting needs a different OCR engine.
* pgvector HNSW with very selective filters can return fewer than `k` rows at large scale (`hnsw.iterative_scan` in pgvector 0.8 helps).
# docIntel
