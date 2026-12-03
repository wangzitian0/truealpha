"""Governed research access context contracts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field, model_validator
from truealpha_contracts.common import AwareDatetime
from truealpha_contracts.common import FrozenModel as StrictFrozenModel


class AuthenticationMethod(StrEnum):
    BROWSER_SESSION = "browser_session"
    DELEGATED_MCP = "delegated_mcp"
    DELEGATED_MCP_OAUTH = "delegated_mcp_oauth"
    SERVICE_IDENTITY = "service_identity"


class PrincipalKind(StrEnum):
    MEMBER = "member"
    ADMINISTRATOR = "administrator"
    SERVICE = "service"


class AccessContext(StrictFrozenModel):
    context_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    authentication_method: AuthenticationMethod
    principal_kind: PrincipalKind
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    delegated_by_service_principal_id: str | None = None
    delegation_id: str | None = None

    @model_validator(mode="after")
    def validate_context(self) -> AccessContext:
        if self.expires_at <= self.issued_at:
            raise ValueError("expires_at must be after issued_at")
        delegated = self.authentication_method in {
            AuthenticationMethod.DELEGATED_MCP,
            AuthenticationMethod.DELEGATED_MCP_OAUTH,
        }
        if delegated != bool(self.delegation_id and self.delegated_by_service_principal_id):
            raise ValueError("delegated MCP contexts require delegation and service identities")
        return self
