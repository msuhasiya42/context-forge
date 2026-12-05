"""Synchronous MCP Streamable HTTP supporting JSON and request-scoped SSE."""

import json
import time
from collections.abc import Iterator
from typing import Any

import httpx

from contextforge.core.integration_ports import (
    IntegrationProviderError,
    IntegrationResultTooLarge,
    IntegrationUnauthorized,
    IntegrationUnavailable,
)

_SESSION_VERSION = "2025-11-25"
_SESSION_VERSIONS = {_SESSION_VERSION, "2025-06-18", "2025-03-26"}
_STATELESS_VERSION = "2026-07-28"
_CLIENT = {"name": "ContextForge", "version": "0.1.0"}


class _RpcError(IntegrationProviderError):
    def __init__(self, error: dict[str, Any]) -> None:
        self.code = error.get("code")
        data = error.get("data")
        supported = data.get("supported") if isinstance(data, dict) else None
        self.stateless_supported = (
            self.code == -32022 and isinstance(supported, list) and _STATELESS_VERSION in supported
        )
        super().__init__("The MCP server returned an RPC error.")


class McpClient:
    """``max_bytes`` caps one response body: a file far larger than a model call can read is
    refused at the wire instead of being held in memory and stored."""

    def __init__(
        self, http: httpx.Client, *, timeout: float = 15, max_bytes: int = 2_000_000
    ) -> None:
        self._http, self._timeout, self._max_bytes = http, timeout, max_bytes

    def list_tools(self, server_url: str, access_token: str) -> list[dict[str, Any]]:
        session = self._session(server_url, access_token)
        tools: list[dict[str, Any]] = []
        seen: set[str] = set()
        params: dict[str, Any] = {}
        while True:
            page = session.request("tools/list", params)
            entries = page.get("tools")
            if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
                raise IntegrationProviderError("The MCP server returned an invalid tool list.")
            tools.extend(entries)
            cursor = page.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                raise IntegrationProviderError("The MCP server returned an invalid tool cursor.")
            seen.add(cursor)
            params = {"cursor": cursor}

    def call_tool(
        self, server_url: str, access_token: str, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        return self._session(server_url, access_token).request(
            "tools/call", {"name": name, "arguments": arguments}
        )

    def _session(self, url: str, access_token: str) -> "_Session":
        session = _Session(self._http, url, access_token, self._timeout, self._max_bytes)
        session.initialize()
        return session


class _Session:
    def __init__(
        self, http: httpx.Client, url: str, access_token: str, timeout: float, max_bytes: int
    ) -> None:
        self.http, self.url, self.timeout, self.max_bytes = http, url, timeout, max_bytes
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {access_token}",
        }
        self.version = _SESSION_VERSION
        self.request_id = 0

    def initialize(self) -> None:
        try:
            result = self.request(
                "initialize",
                {"protocolVersion": self.version, "capabilities": {}, "clientInfo": _CLIENT},
            )
        except _RpcError as exc:
            if exc.code != -32601 and not exc.stateless_supported:
                raise
            self.version = _STATELESS_VERSION
            return
        version = result.get("protocolVersion")
        if not isinstance(version, str) or version not in _SESSION_VERSIONS:
            raise IntegrationProviderError("The MCP server uses an unsupported protocol version.")
        self.version = version
        self._post("notifications/initialized", {}, None)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.request_id += 1
        return self._post(method, params, self.request_id)

    def _post(self, method: str, params: dict[str, Any], request_id: int | None) -> dict[str, Any]:
        headers = {**self.headers, "Mcp-Method": method, "MCP-Protocol-Version": self.version}
        if self.version == _STATELESS_VERSION:
            params = {
                **params,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": self.version,
                    "io.modelcontextprotocol/clientInfo": _CLIENT,
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            }
            if method == "tools/call":
                headers["Mcp-Name"] = params["name"]
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            body["id"] = request_id
        deadline = time.monotonic() + self.timeout
        try:
            with self.http.stream(
                "POST",
                self.url,
                json=body,
                headers=headers,
                timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                if response.status_code == 401:
                    raise IntegrationUnauthorized("The MCP server refused the access token.")
                if response.status_code == 429 or response.status_code >= 500:
                    raise IntegrationUnavailable(
                        f"The MCP server is unavailable (HTTP {response.status_code}).",
                        _retry_after(response.headers.get("Retry-After")),
                    )
                if request_id is None:
                    response.raise_for_status()
                    return {}
                reply = _reply(response, request_id, deadline, self.max_bytes)
                error = reply.get("error")
                if isinstance(error, dict):
                    raise _RpcError(error)
                response.raise_for_status()
                result = reply.get("result")
                if not isinstance(result, dict):
                    raise IntegrationProviderError("The MCP server returned an invalid result.")
                if method == "initialize" and (
                    session_id := response.headers.get("Mcp-Session-Id")
                ):
                    self.headers["Mcp-Session-Id"] = session_id
                return result
        except httpx.TimeoutException:
            raise IntegrationUnavailable("The MCP request timed out.") from None
        except httpx.TransportError:
            raise IntegrationUnavailable("The MCP server could not be reached.") from None
        except (httpx.HTTPError, ValueError):
            raise IntegrationProviderError("The MCP request failed.") from None


def _retry_after(value: str | None) -> float | None:
    """Retry-After in seconds; None when absent or an HTTP date, which we do not parse."""
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


def _reply(
    response: httpx.Response, request_id: int, deadline: float, max_bytes: int
) -> dict[str, Any]:
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_bytes:
        raise IntegrationResultTooLarge(max_bytes)
    media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "application/json":
        candidates = iter([json.loads(_capped_body(response, max_bytes))])
    elif media_type == "text/event-stream":
        candidates = _sse_messages(_capped_lines(response, max_bytes), deadline)
    else:
        response.raise_for_status()
        raise IntegrationProviderError("The MCP server returned an unsupported response type.")
    for message in candidates:
        if (
            isinstance(message, dict)
            and message.get("jsonrpc") == "2.0"
            and (
                message.get("id") == request_id
                or (response.is_error and message.get("id") is None and "error" in message)
            )
            and "method" not in message
        ):
            return message
    raise IntegrationProviderError("The MCP response did not contain the requested reply.")


def _capped_body(response: httpx.Response, max_bytes: int) -> bytes:
    """The body, refused as soon as it passes ``max_bytes`` (a server may omit Content-Length
    or send a body longer than it declared)."""
    body = bytearray()
    for chunk in response.iter_bytes():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise IntegrationResultTooLarge(max_bytes)
    return bytes(body)


def _capped_lines(response: httpx.Response, max_bytes: int) -> Iterator[str]:
    """The event stream's lines, refused once their total passes ``max_bytes``."""
    read = 0
    for line in response.iter_lines():
        read += len(line.encode()) + 1
        if read > max_bytes:
            raise IntegrationResultTooLarge(max_bytes)
        yield line


def _sse_messages(lines: Iterator[str], deadline: float) -> Iterator[Any]:
    data: list[str] = []
    for line in lines:
        if time.monotonic() >= deadline:
            raise IntegrationUnavailable("The MCP event stream timed out.")
        if not line:
            payload = "\n".join(data)
            data.clear()
            if payload.strip():
                yield json.loads(payload)
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
