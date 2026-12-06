"""JWT auth. Works with Supabase Auth tokens (HS256 + project JWT secret) or the built-in dev token.

Expected claims (top level or under app_metadata): tenant_id (uuid), app_role (member|reviewer|admin).
"""
from dataclasses import dataclass
from uuid import UUID

import jwt
from fastapi import Depends, Header, HTTPException

from .config import settings

ROLES = ("member", "reviewer", "admin")


@dataclass(frozen=True)
class Principal:
    user: str
    tenant_id: UUID
    role: str


def principal(authorization: str | None = Header(default=None)) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    try:
        claims = jwt.decode(authorization[7:], settings.jwt_secret, algorithms=[settings.jwt_algorithm],
                            options={"verify_aud": False})
        meta = claims.get("app_metadata") or {}
        tenant = UUID(str(claims.get("tenant_id") or meta["tenant_id"]))
        role = claims.get("app_role") or meta.get("app_role") or "member"
        if role not in ROLES:
            raise ValueError("bad role")
        return Principal(str(claims.get("sub") or claims.get("email") or "unknown"), tenant, role)
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(401, "Invalid or expired token")


def require_role(*allowed: str):
    def dep(p: Principal = Depends(principal)) -> Principal:
        if p.role not in allowed:
            raise HTTPException(403, f"Requires role: {', '.join(allowed)}")
        return p
    return dep
