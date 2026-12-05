"""Boundaries between connector orchestration and the OAuth, transport, and cipher adapters."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from contextforge.core.entities.integration import Integration, IntegrationTokens


class IntegrationProviderError(Exception):
    """A sanitized provider or credential failure safe to surface to the worker."""


class IntegrationUnauthorized(IntegrationProviderError):
    """The MCP server refused the current access token."""


class IntegrationUnavailable(IntegrationProviderError):
    """A transient failure worth retrying: a timeout, a dropped connection, HTTP 429 or 5xx.
    ``retry_after`` is the server's Retry-After in seconds, when it sent one."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class IntegrationResultTooLarge(IntegrationProviderError):
    """The MCP response passed the byte cap; reading stopped there and nothing was kept."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(
            f"The result is larger than the {max_bytes / 1_000_000:g} MB limit, so it was not "
            "read. Ask for a smaller part, such as one file or a narrower search, or use other "
            "sources."
        )
        self.max_bytes = max_bytes


@dataclass(frozen=True)
class OAuthGrant:
    tokens: IntegrationTokens = field(repr=False)
    granted_scopes: list[str]
    account_label: str | None


class OAuthProvider(Protocol):
    def configured(self, integration: Integration) -> bool: ...

    def authorization_url(self, integration: Integration, state: str, verifier: str) -> str: ...

    def exchange(
        self, integration: Integration, code: str, verifier: str, now: datetime
    ) -> OAuthGrant: ...

    def refresh(
        self, integration: Integration, refresh_token: str, now: datetime
    ) -> IntegrationTokens: ...


class McpProvider(Protocol):
    def list_tools(self, server_url: str, access_token: str) -> list[dict[str, Any]]: ...

    def call_tool(
        self, server_url: str, access_token: str, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]: ...


class TokenEncryption(Protocol):
    def encrypt(self, tokens: IntegrationTokens, *, user_id: str, integration_id: str) -> str: ...

    def decrypt(
        self, encrypted: str, *, user_id: str, integration_id: str
    ) -> IntegrationTokens: ...
