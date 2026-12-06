"""Tamper-evident audit trail: each row's hash covers the previous row's hash (per tenant)."""
import hashlib
import json
from datetime import datetime, timezone
from uuid import UUID


def _canonical(tenant_id, actor, action, entity, entity_id, detail, ts) -> str:
    return json.dumps({"tenant": str(tenant_id), "actor": actor, "action": action, "entity": entity,
                       "entity_id": entity_id, "detail": detail, "ts": ts.isoformat()},
                      sort_keys=True, separators=(",", ":"), default=str)


async def log(conn, tenant_id: UUID, actor: str, action: str, entity: str, entity_id=None, detail: dict | None = None):
    """Call inside the request's tenant transaction. Keep `detail` free of PHI/PII (ids, counts, paths only)."""
    detail = detail or {}
    await conn.execute("select pg_advisory_xact_lock(hashtext($1))", f"audit:{tenant_id}")   # serialise the chain
    prev = await conn.fetchval("select hash from audit_log order by id desc limit 1") or "GENESIS"
    ts = datetime.now(timezone.utc)
    h = hashlib.sha256((prev + _canonical(tenant_id, actor, action, entity, str(entity_id) if entity_id else None, detail, ts)).encode()).hexdigest()
    await conn.execute(
        "insert into audit_log (tenant_id, actor, action, entity, entity_id, detail, created_at, prev_hash, hash) "
        "values ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        tenant_id, actor, action, entity, str(entity_id) if entity_id else None, detail, ts, prev, h)


async def verify_chain(conn, tenant_id: UUID) -> dict:
    rows = await conn.fetch("select * from audit_log order by id")
    prev = "GENESIS"
    for r in rows:
        expect = hashlib.sha256((prev + _canonical(tenant_id, r["actor"], r["action"], r["entity"],
                                                   r["entity_id"], r["detail"], r["created_at"])).encode()).hexdigest()
        if r["prev_hash"] != prev or r["hash"] != expect:
            return {"ok": False, "entries": len(rows), "broken_at_id": r["id"]}
        prev = r["hash"]
    return {"ok": True, "entries": len(rows), "head": prev[:16]}
