"""Human-in-the-loop resolution of review items. Every decision is audited and applied to the extraction."""
from __future__ import annotations

import re
from statistics import mean
from uuid import UUID

from fastapi import HTTPException
from pydantic import ValidationError

from . import audit
from .auth import Principal
from .paths import get_path, join, set_path, tokens
from .schemas import DOC_TYPES, ReviewResolve

STATUS = {"approve": "approved", "correct": "corrected", "reject": "rejected"}
FIELD_STATUS = {"approve": "human_verified", "correct": "human_corrected", "reject": "human_rejected"}


def _list_shifter(parent: str, idx: int):
    rx = re.compile(rf"^{re.escape(parent)}\[(\d+)\]")

    def shift(path: str):
        m = rx.match(path)
        if not m:
            return path
        n = int(m.group(1))
        return None if n == idx else f"{parent}[{n - 1 if n > idx else n}]" + path[m.end():]
    return shift


async def _apply_to_extraction(conn, p: Principal, item, body: ReviewResolve) -> None:
    ex = await conn.fetchrow("select * from extractions where id=$1 for update", item["extraction_id"])
    spec = DOC_TYPES[ex["doc_type"]]
    data, fields, path = ex["data"], ex["fields"], item["field_path"]
    field = next((f for f in fields if f["path"] == path), None)
    if field is None:
        raise HTTPException(409, "This field no longer exists in the extraction")
    toks = tokens(path)
    shift = None

    try:
        if body.action == "correct":
            if body.value in (None, ""):
                raise HTTPException(422, "A corrected value is required")
            set_path(data, path, body.value)
        elif body.action == "reject":
            if toks and isinstance(toks[-1], int):              # element of a list: remove + renumber siblings
                parent = join(toks[:-1])
                lst = get_path(data, parent)
                del lst[toks[-1]]
                shift = _list_shifter(parent, toks[-1])
            else:
                set_path(data, path, None)
    except (KeyError, IndexError, TypeError):
        raise HTTPException(409, "Field path does not match the stored data")

    try:                                                          # the corrected JSON must still satisfy the schema
        data = spec.model.model_validate(data).model_dump(mode="json")
    except ValidationError as e:
        err = e.errors()[0]
        raise HTTPException(422, f"Value rejected by schema ({'.'.join(map(str, err['loc']))}): {err['msg']}")

    if shift:
        fields = [dict(f, path=np) for f in fields if (np := shift(f["path"])) is not None]
        for r in await conn.fetch("select id, field_path from review_items where extraction_id=$1 and status='open' and id<>$2",
                                  item["extraction_id"], item["id"]):
            np = shift(r["field_path"] or "")
            if np and np != r["field_path"]:
                await conn.execute("update review_items set field_path=$2 where id=$1", r["id"], np)
    else:
        for f in fields:
            if f["path"] == path:
                f.update(ai_confidence=f["confidence"], confidence=1.0, status=FIELD_STATUS[body.action],
                         value=get_path(data, path), reviewed_by=p.user, reasons=[])

    conf = round(mean(f["confidence"] for f in fields), 4) if fields else 0.0
    await conn.execute("update extractions set data=$2, fields=$3, confidence=$4, updated_at=now() where id=$1",
                       ex["id"], data, fields, conf)


async def resolve(conn, p: Principal, item_id: UUID, body: ReviewResolve) -> dict:
    item = await conn.fetchrow("select * from review_items where id=$1 for update", item_id)
    if not item:
        raise HTTPException(404, "Review item not found")
    if item["status"] != "open":
        raise HTTPException(409, "Already resolved")
    if item["kind"] == "extraction_field" and item["extraction_id"]:
        await _apply_to_extraction(conn, p, item, body)

    await conn.execute(
        "update review_items set status=$2, resolution=$3, resolved_by=$4, resolved_at=now() where id=$1",
        item_id, STATUS[body.action], {"action": body.action, "note": body.note}, p.user)

    if item["extraction_id"]:
        open_n = await conn.fetchval("select count(*) from review_items where extraction_id=$1 and status='open'",
                                     item["extraction_id"])
        await conn.execute("update extractions set status=$2 where id=$1", item["extraction_id"],
                           "needs_review" if open_n else "reviewed")
        await conn.execute("update documents set status=$2 where id=$1 and status in ('needs_review','done')",
                           item["document_id"], "needs_review" if open_n else "done")

    await audit.log(conn, p.tenant_id, p.user, f"review.{body.action}", "review_item", item_id,
                    {"kind": item["kind"], "path": item["field_path"],
                     "document_id": str(item["document_id"]) if item["document_id"] else None})
    return {"id": str(item_id), "status": STATUS[body.action]}
