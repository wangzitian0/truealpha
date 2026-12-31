"""Shared FastAPI authentication dependencies for API v1 routes."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.concurrency import run_in_threadpool
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from infra2_sdk.telemetry import bind_log_context
from truealpha_runtime.access import AccessContext, PrincipalKind

from llm_service.mcp_auth import presented_bearer
from llm_service.services import auth_service
from llm_service.services.auth_service import SESSION_COOKIE_NAME, PrincipalRecord, access_context_for

_bearer_scheme = HTTPBearer(auto_error=False)
_session_cookie = APIKeyCookie(name=SESSION_COOKIE_NAME, auto_error=False)


def _has_authorization_header(request: Request) -> bool:
    return any(name.lower() == b"authorization" for name, _ in request.scope.get("headers", ()))


async def get_optional_principal(
    request: Request,
    _bearer_cred: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    _cookie_token: str | None = Security(_session_cookie),
) -> AsyncIterator[PrincipalRecord | None]:
    if _has_authorization_header(request):
        bearer = presented_bearer(request.scope)
        principal = (
            None
            if bearer is None
            else await run_in_threadpool(auth_service.resolve_principal_from_token, None, bearer_token=bearer)
        )
    else:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        principal = await run_in_threadpool(auth_service.resolve_principal_from_token, token, bearer_token=None)
    if principal is None:
        yield None
        return
    with bind_log_context(
        principal_id=principal.principal_id,
        tenant_id=principal.tenant_id,
        principal_kind=principal.principal_kind.value,
    ):
        yield principal


def require_principal(
    principal: PrincipalRecord | None = Depends(get_optional_principal),
) -> PrincipalRecord:
    if principal is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required")
    return principal


def require_admin(principal: PrincipalRecord = Depends(require_principal)) -> PrincipalRecord:
    if principal.principal_kind is not PrincipalKind.ADMINISTRATOR:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="administrator identity required")
    return principal


def require_access_context(principal: PrincipalRecord = Depends(require_principal)) -> AccessContext:
    return access_context_for(principal)
