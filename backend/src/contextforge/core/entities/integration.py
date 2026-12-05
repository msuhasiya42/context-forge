"""Connector configuration, private connections, and shared MCP tool definitions."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import Field, StringConstraints

from contextforge.core.entities import Entity

IntegrationId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$")]


class IntegrationAuth(Entity):
    authorization_endpoint: str
    token_endpoint: str
    scopes: list[str]


class Integration(Entity):
    """Developer-maintained provider configuration."""

    integration_id: IntegrationId
    name: str
    enabled: bool
    server_url: str
    auth: IntegrationAuth
    client_id_env: str
    client_secret_env: str


class ConnectionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    NEEDS_REAUTH = "NEEDS_REAUTH"


class IntegrationConnection(Entity):
    """One user's connected account, keyed by (user_id, integration_id)."""

    user_id: str
    integration_id: str
    account_label: str | None
    granted_scopes: list[str]
    status: ConnectionStatus
    encrypted_tokens: str = Field(repr=False)
    connected_at: datetime
    updated_at: datetime


class IntegrationTokens(Entity):
    """Plaintext credentials used only inside OAuth, the cipher, and the connector service."""

    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)
    expires_at: datetime


class ToolPermission(StrEnum):
    READ = "READ"
    WRITE = "WRITE"


class IntegrationTool(Entity):
    """One MCP operation, shared by every connection to the same integration."""

    integration_id: str
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    permission: ToolPermission
    synced_at: datetime

    @property
    def model_name(self) -> str:
        return f"{self.integration_id}_{self.name}"
