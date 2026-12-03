from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from truealpha_runtime.access import AccessContext, AuthenticationMethod, PrincipalKind

pytestmark = pytest.mark.gate


def test_access_context_validation() -> None:
    issued = datetime(2026, 6, 30, 12, 0, tzinfo=UTC)
    expires = issued + timedelta(hours=1)
    ctx = AccessContext(
        context_id="ctx:1",
        principal_id="principal:member:1",
        tenant_id="tenant:alpha",
        session_id="session:1",
        authentication_method=AuthenticationMethod.DELEGATED_MCP_OAUTH,
        principal_kind=PrincipalKind.MEMBER,
        issued_at=issued,
        expires_at=expires,
        delegated_by_service_principal_id="service:mcp-gateway",
        delegation_id="delegation:1",
    )
    assert ctx.principal_kind is PrincipalKind.MEMBER
    assert ctx.authentication_method is AuthenticationMethod.DELEGATED_MCP_OAUTH
    with pytest.raises(ValidationError, match="delegated MCP"):
        AccessContext(
            context_id="ctx:1",
            principal_id="principal:member:1",
            tenant_id="tenant:alpha",
            session_id="session:1",
            authentication_method=AuthenticationMethod.DELEGATED_MCP,
            principal_kind=PrincipalKind.MEMBER,
            issued_at=issued,
            expires_at=expires,
        )
    with pytest.raises(ValidationError, match="expires_at"):
        AccessContext(
            context_id="ctx:1",
            principal_id="principal:service:1",
            tenant_id="tenant:alpha",
            session_id="session:1",
            authentication_method=AuthenticationMethod.SERVICE_IDENTITY,
            principal_kind=PrincipalKind.SERVICE,
            issued_at=expires,
            expires_at=issued,
        )
