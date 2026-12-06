"""asyncpg pool + tenant-scoped transactions.

Every request runs inside a transaction that first sets app.tenant_id / app.user_role with
set_config(..., is_local=true). Postgres RLS policies read those settings, so even a bug in an
API query cannot read or write another tenant's rows.
"""
import json
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg

from .config import settings

_pool: asyncpg.Pool | None = None


async def _init_conn(conn: asyncpg.Connection) -> None:
    for t in ("jsonb", "json"):
        await conn.set_type_codec(t, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def init_pool() -> None:
    global _pool
    # statement_cache_size=0 keeps this compatible with Supabase's transaction pooler (pgbouncer)
    _pool = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=10,
                                      init=_init_conn, statement_cache_size=0)


async def close_pool() -> None:
    if _pool:
        await _pool.close()


async def ping() -> bool:
    try:
        async with _pool.acquire() as c:
            return await c.fetchval("select 1") == 1
    except Exception:
        return False


@asynccontextmanager
async def tenant_tx(tenant_id: UUID, role: str = "member"):
    assert _pool is not None, "database pool not initialised"
    async with _pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("select set_config('app.tenant_id', $1, true), set_config('app.user_role', $2, true)",
                               str(tenant_id), role)
            yield conn
