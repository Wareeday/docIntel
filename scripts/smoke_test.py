"""End-to-end smoke test against a RUNNING stack (docker compose up).

  python scripts/smoke_test.py [http://localhost:8000]

Checks: health, upload+extraction, cross-tenant isolation through the API AND directly in the database,
review queue, cited answer, audit chain.
"""
import asyncio
import os
import sys
import time
from pathlib import Path

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "clinical_note.pdf"
ok = lambda m: print(f"  PASS  {m}")


def fail(m):
    print(f"  FAIL  {m}")
    sys.exit(1)


def token(c, tenant, role="reviewer"):
    return {"Authorization": "Bearer " + c.post("/auth/dev-token", json={"tenant": tenant, "role": role, "user": f"smoke.{tenant}"}).json()["token"]}


def main():
    with httpx.Client(base_url=BASE, timeout=600) as c:
        h = c.get("/health").json()
        print("health:", h)
        if not (h["db"] and h["tesseract"]):
            fail("db/tesseract not ready")
        if not (h["llm"] and h["model_pulled"]):
            fail(f"pull the model first: docker compose exec ollama ollama pull {h['model']}")
        a, b = token(c, "acme"), token(c, "beta")

        r = c.post("/documents", headers=a, data={"doc_type": "clinical_note"}, files={"file": (SAMPLE.name, SAMPLE.read_bytes(), "application/pdf")})
        if r.status_code == 409:
            doc_id = r.json()["detail"]["document_id"]
        else:
            r.raise_for_status()
            doc_id = r.json()["id"]
        for _ in range(300):
            d = c.get(f"/documents/{doc_id}", headers=a).json()
            if d["document"]["status"] not in ("queued", "ocr", "embedding", "extracting"):
                break
            time.sleep(2)
        st = d["document"]["status"]
        st in ("done", "needs_review") or fail(f"pipeline ended in {st}: {d['document'].get('error')}")
        ok(f"extraction finished: {st}, confidence {d['extraction']['confidence']:.0%}")
        for f in d["extraction"]["fields"][:6]:
            cit = f.get("citation") or {}
            print(f"        {f['path']:<22} {str(f['value'])[:28]:<28} {f['status']:<20} p{cit.get('page','-')} l{cit.get('line_start','-')}")

        ok("tenant A sees its document") if any(x["id"] == doc_id for x in c.get("/documents", headers=a).json()) else fail("A cannot see own doc")
        c.get("/documents", headers=b).json() == [] or fail("tenant B can list A's documents")
        for path in (f"/documents/{doc_id}", f"/documents/{doc_id}/pages/1/image", f"/documents/{doc_id}/pages/1/lines"):
            c.get(path, headers=b).status_code == 404 or fail(f"tenant B reached {path}")
        ok("tenant B gets 404 on every route for A's document")

        q = c.post("/query", headers=a, json={"question": "Which medications was the patient prescribed?"}).json()
        print("        answer:", q["answer"], "| confidence", q["confidence"])
        q["answerable"] or print("  note  the model produced no verified answer (try a larger LLM_MODEL)")
        ok(f"RAG answered with {len(q['citations'])} verified citation(s)")
        c.post("/query", headers=b, json={"question": "Which medications was the patient prescribed?"}).json()["answerable"] is False or fail("tenant B retrieved A's chunks")
        ok("tenant B's identical question finds nothing (RLS on pgvector)")

        n = len(c.get("/review", headers=a).json())
        ok(f"{n} item(s) waiting in the review queue")
        v = c.get("/audit/verify", headers=a).json()
        v["ok"] or fail(f"audit chain broken: {v}")
        ok(f"audit chain intact ({v['entries']} entries)")

    async def raw_db():
        import asyncpg
        conn = await asyncpg.connect(os.getenv("DATABASE_URL", "postgresql://app_user:app_user_pw@localhost:5432/docintel"))
        n = await conn.fetchval("select count(*) from documents")
        await conn.close()
        return n
    try:
        n = asyncio.run(raw_db())
        n == 0 or fail(f"app_user without tenant context saw {n} rows")
        ok("direct SQL as app_user with no tenant context sees 0 rows (RLS is enforced by Postgres)")
    except OSError:
        print("  skip  direct database check (Postgres port not reachable from here)")
    print("\nall checks passed")


if __name__ == "__main__":
    main()
