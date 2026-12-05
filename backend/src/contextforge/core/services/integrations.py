"""OAuth lifecycle, private connection access, and the shared MCP tool catalog."""

import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from weakref import WeakValueDictionary

from contextforge.core.entities import Entity
from contextforge.core.entities.integration import (
    ConnectionStatus,
    Integration,
    IntegrationConnection,
    IntegrationTokens,
    IntegrationTool,
    ToolPermission,
)
from contextforge.core.integration_ports import (
    IntegrationProviderError,
    IntegrationUnauthorized,
    IntegrationUnavailable,
    McpProvider,
    OAuthProvider,
    TokenEncryption,
)
from contextforge.core.repositories.memory import Repositories
from contextforge.core.resilience import CircuitOpen, ResilientCalls
from contextforge.core.services.application import ServiceError

STATE_TTL_SECONDS = 600
_TOOL_MAX_AGE = timedelta(days=1)
_REFRESH_BEFORE = timedelta(seconds=60)
_MODEL_TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")


class IntegrationView(Entity):
    integration_id: str
    name: str
    status: ConnectionStatus | None
    account_label: str | None
    configured: bool


class IntegrationToolView(Entity):
    """One synced tool as the Integrations page lists it. ``offered`` is whether research tasks
    get it: only READ tools are, and only while the user's connection is on."""

    name: str
    model_name: str
    description: str
    permission: ToolPermission
    offered: bool


@dataclass(frozen=True)
class AuthorizationRequest:
    url: str = field(repr=False)
    state: str = field(repr=False)


@dataclass(frozen=True)
class _PendingAuthorization:
    user_id: str
    integration_id: str
    verifier: str = field(repr=False)
    expires_at: datetime


class IntegrationService:
    def __init__(
        self,
        catalog: dict[str, Integration],
        repositories: Repositories,
        *,
        oauth: OAuthProvider,
        mcp: McpProvider,
        cipher: TokenEncryption | None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        resilience: ResilientCalls | None = None,
    ) -> None:
        self._catalog, self._oauth, self._mcp, self._cipher = catalog, oauth, mcp, cipher
        # Retries and a circuit breaker per app for read-tool calls; None calls once.
        self._resilience = resilience
        self._connections = repositories.integration_connections
        self._tools = repositories.integration_tools
        self._now = now
        self._pending: dict[str, _PendingAuthorization] = {}
        self._state_lock = threading.Lock()
        self._lock_guard = threading.Lock()
        self._connection_locks: WeakValueDictionary[tuple[str, str], threading.Lock] = (
            WeakValueDictionary()
        )
        self._sync_locks = {integration_id: threading.Lock() for integration_id in catalog}

    def list_for(self, user_id: str) -> list[IntegrationView]:
        result = []
        for app in self._catalog.values():
            if app.enabled:
                connection = self._connections.get(user_id, app.integration_id)
                result.append(
                    IntegrationView(
                        integration_id=app.integration_id,
                        name=app.name,
                        status=connection.status if connection else None,
                        account_label=connection.account_label if connection else None,
                        configured=self._cipher is not None and self._oauth.configured(app),
                    )
                )
        return result

    def start_connect(self, user_id: str, integration_id: str) -> AuthorizationRequest:
        app = self._enabled(integration_id)
        self._require_config(app)
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        url = self._oauth.authorization_url(app, state, verifier)
        with self._connection_lock(user_id, integration_id), self._state_lock:
            now = self._now()
            self._prune_states(now)
            self._pending[state] = _PendingAuthorization(
                user_id, integration_id, verifier, now + timedelta(seconds=STATE_TTL_SECONDS)
            )
        return AuthorizationRequest(url, state)

    def complete_connect(self, user_id: str, state: str, code: str | None) -> None:
        pending = self._check_state(user_id, state)
        with self._connection_lock(user_id, pending.integration_id):
            # Recheck under the connection lock so OFF and simultaneous callbacks can't race
            # the state consumption and commit. Consume even if the provider denies the grant.
            self._check_state(user_id, state, consume=True)
            app = self._enabled(pending.integration_id)
            cipher = self._require_config(app)
            if not code:
                raise ServiceError(400, "oauth_denied", "Google sign-in was canceled or denied.")
            try:
                grant = self._oauth.exchange(app, code, pending.verifier, self._now())
                encrypted = cipher.encrypt(
                    grant.tokens, user_id=user_id, integration_id=app.integration_id
                )
                self._sync_tools(app, grant.tokens.access_token)
            except IntegrationProviderError:
                raise ServiceError(
                    502,
                    "integration_connect_failed",
                    "The provider could not connect this account.",
                ) from None
            now = self._now()
            self._connections.save(
                IntegrationConnection(
                    user_id=user_id,
                    integration_id=app.integration_id,
                    account_label=grant.account_label,
                    granted_scopes=grant.granted_scopes,
                    status=ConnectionStatus.ACTIVE,
                    encrypted_tokens=encrypted,
                    connected_at=now,
                    updated_at=now,
                )
            )
            self._clear_states(user_id, app.integration_id)

    def disconnect(self, user_id: str, integration_id: str) -> None:
        self._enabled(integration_id)
        with self._connection_lock(user_id, integration_id):
            self._connections.delete(user_id, integration_id)
            self._clear_states(user_id, integration_id)

    def tools_for(self, integration_id: str) -> list[IntegrationToolView]:
        """The app's shared synced tool list, READ tools first, each by name; empty until the
        first connection syncs it."""
        self._enabled(integration_id)
        tools = sorted(
            self._tools.list_for(integration_id),
            key=lambda t: (t.permission != ToolPermission.READ, t.name),
        )
        return [
            IntegrationToolView(
                name=t.name,
                model_name=t.model_name,
                description=t.description,
                permission=t.permission,
                offered=t.permission == ToolPermission.READ,
            )
            for t in tools
        ]

    def read_tools(self, user_id: str) -> list[IntegrationTool]:
        return [
            tool
            for app in self._catalog.values()
            if app.enabled and self._active_connection(user_id, app.integration_id) is not None
            for tool in self._tools.list_for(app.integration_id)
            if tool.permission == ToolPermission.READ
        ]

    def call_read_tool(
        self,
        user_id: str,
        tool: IntegrationTool,
        arguments: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """The read tool's result. Transient failures are retried with backoff behind the app's
        circuit breaker (read tools are safe to repeat), never waiting past ``deadline``, a
        ``time.monotonic()`` value; an open circuit fails at once with a message for the model."""
        app = self._enabled(tool.integration_id)
        # Recheck the current grant and catalog even when the model chose a previously offered tool.
        if tool.permission != ToolPermission.READ or not any(
            current.name == tool.name
            and current.permission == ToolPermission.READ
            and current.input_schema == tool.input_schema
            for current in self._tools.list_for(app.integration_id)
        ):
            raise ServiceError(
                403, "integration_tool_unavailable", "This read tool is unavailable."
            )
        connection, tokens = self._access_tokens(user_id, app)

        def call() -> dict[str, Any]:
            return self._mcp.call_tool(app.server_url, tokens.access_token, tool.name, arguments)

        try:
            if self._resilience is None:
                return call()
            return self._resilience.call(
                app.integration_id,
                call,
                is_transient=lambda exc: isinstance(exc, IntegrationUnavailable),
                retry_after=lambda exc: getattr(exc, "retry_after", None),
                deadline=deadline,
            )
        except CircuitOpen as exc:
            raise IntegrationUnavailable(
                f"{app.name} is failing right now and calls to it are paused for about "
                f"{max(1, round(exc.retry_in_seconds))}s. Use other sources or return what "
                "you have."
            ) from None
        except IntegrationUnauthorized:
            with self._connection_lock(user_id, app.integration_id):
                # A delayed 401 must not overwrite a reconnect, disconnect, or newer refresh.
                if self._connections.get(user_id, app.integration_id) == connection:
                    self._mark_reauth(connection)
            raise _reauth_required() from None

    def _access_tokens(
        self, user_id: str, app: Integration
    ) -> tuple[IntegrationConnection, IntegrationTokens]:
        integration_id = app.integration_id
        with self._connection_lock(user_id, integration_id):
            connection = self._active_connection(user_id, integration_id)
            if connection is None:
                raise _reauth_required()
            cipher = self._require_config(app)
            try:
                tokens = cipher.decrypt(
                    connection.encrypted_tokens, user_id=user_id, integration_id=integration_id
                )
                now = self._now()
                if tokens.expires_at > now + _REFRESH_BEFORE:
                    return connection, tokens
                tokens = self._oauth.refresh(app, tokens.refresh_token, now)
                encrypted = cipher.encrypt(tokens, user_id=user_id, integration_id=integration_id)
            except IntegrationProviderError:
                self._mark_reauth(connection)
                raise _reauth_required() from None
            updated = connection.model_copy(
                update={"encrypted_tokens": encrypted, "updated_at": self._now()}
            )
            self._connections.save(updated)
            return updated, tokens

    def _mark_reauth(self, connection: IntegrationConnection) -> None:
        self._connections.save(
            connection.model_copy(
                update={"status": ConnectionStatus.NEEDS_REAUTH, "updated_at": self._now()}
            )
        )

    def _active_connection(self, user_id: str, integration_id: str) -> IntegrationConnection | None:
        connection = self._connections.get(user_id, integration_id)
        if connection is not None and connection.status == ConnectionStatus.ACTIVE:
            return connection
        return None

    def _sync_tools(self, app: Integration, access_token: str) -> None:
        integration_id = app.integration_id
        with self._sync_locks[integration_id]:
            last_sync = self._tools.synced_at(integration_id)
            if last_sync is not None and self._now() - last_sync < _TOOL_MAX_AGE:
                return
            definitions = self._mcp.list_tools(app.server_url, access_token)
            now = self._now()
            tools = [_tool_definition(app, definition, now) for definition in definitions]
            if len({tool.name for tool in tools}) != len(tools):
                raise IntegrationProviderError("The MCP server returned duplicate tool names.")
            self._tools.replace(integration_id, tools, now)

    def _connection_lock(self, user_id: str, integration_id: str) -> threading.Lock:
        key = user_id, integration_id
        with self._lock_guard:
            lock = self._connection_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._connection_locks[key] = lock
            return lock

    def _check_state(
        self, user_id: str, state: str, *, consume: bool = False
    ) -> _PendingAuthorization:
        with self._state_lock:
            self._prune_states(self._now())
            pending = self._pending.get(state)
            if pending is None or pending.user_id != user_id:
                raise ServiceError(400, "invalid_oauth_state", "Start Google sign-in again.")
            if consume:
                del self._pending[state]
            return pending

    def _prune_states(self, now: datetime) -> None:
        self._pending = {state: p for state, p in self._pending.items() if now < p.expires_at}

    def _clear_states(self, user_id: str, integration_id: str) -> None:
        with self._state_lock:
            self._pending = {
                state: p
                for state, p in self._pending.items()
                if (p.user_id, p.integration_id) != (user_id, integration_id)
            }

    def _enabled(self, integration_id: str) -> Integration:
        app = self._catalog.get(integration_id)
        if app is None or not app.enabled:
            raise ServiceError(404, "integration_not_found", "Integration not found.")
        return app

    def _require_config(self, app: Integration) -> TokenEncryption:
        if self._cipher is None or not self._oauth.configured(app):
            raise ServiceError(503, "integration_unconfigured", "The connector is not configured.")
        return self._cipher


def _reauth_required() -> ServiceError:
    return ServiceError(409, "integration_reauth", "Connect this integration again to use it.")


def _tool_definition(
    app: Integration, definition: dict[str, Any], now: datetime
) -> IntegrationTool:
    name = definition.get("name")
    if not isinstance(name, str) or not _MODEL_TOOL_NAME.fullmatch(f"{app.integration_id}_{name}"):
        raise IntegrationProviderError("The MCP server returned an invalid tool name.")
    schema = definition.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise IntegrationProviderError("The MCP server returned an invalid tool input schema.")
    output = definition.get("outputSchema")
    description = definition.get("description")
    annotations = definition.get("annotations")
    read_only = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
    return IntegrationTool(
        integration_id=app.integration_id,
        name=name,
        description=description if isinstance(description, str) else "",
        input_schema=schema,
        output_schema=output if isinstance(output, dict) else None,
        permission=ToolPermission.READ if read_only else ToolPermission.WRITE,
        synced_at=now,
    )
