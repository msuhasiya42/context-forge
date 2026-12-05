"""Google Drive connector tests. Every provider response comes from MockTransport."""

import base64
import hashlib
import json
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage
from pydantic import SecretStr

from contextforge.api.main import create_app
from contextforge.api.routes.integrations import CALLBACK_PATH, OAuthAccessLogFilter
from contextforge.core.context.tool_results import raw_result_id
from contextforge.core.entities.artifact import ArtifactKind
from contextforge.core.entities.integration import ConnectionStatus, IntegrationTokens
from contextforge.core.entities.message import ReportMessage
from contextforge.core.entities.model_call import Stage
from contextforge.core.entities.task import TaskKind
from contextforge.core.integration_config import load_integrations
from contextforge.core.integration_ports import IntegrationResultTooLarge
from contextforge.core.llm.base import ModelResponse, ToolCall
from contextforge.core.llm.scripted import ScriptedModel
from contextforge.core.services.integrations import IntegrationService
from contextforge.core.settings import Settings
from contextforge.core.tools.base import ToolContext
from contextforge.infra.mcp_client import McpClient
from contextforge.infra.oauth import OAuthClient
from contextforge.infra.token_cipher import TokenCipher, TokenCipherError
from contextforge.worker.stages.citation_checks import check_citations
from contextforge.worker.stages.execute import _allowed_tools, _invoke_tool, _result_message
from contextforge.worker.stages.plan import connected_apps
from contextforge.worker.tools import TOOL_NAMES_BY_KIND
from contextforge.worker.workflow import build_research_workflow
from tests.helpers import create_initial_request_state, make_deps, seed_chat_with_dataset

NOW = datetime(2026, 12, 4, tzinfo=UTC)
KEY = base64.b64encode(bytes(range(32))).decode()
READ_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
READ_TOOL = "gdrive_search_files"
TOOL_SCHEMA = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}
EXCERPT = "The project deadline is December 18."
FILE_TEXT = f"{EXCERPT}\n" + "続" * 13_000


# Tools every web researcher has whatever apps are connected (web, saved-file reads).
_BUILT_IN = set(TOOL_NAMES_BY_KIND[TaskKind.WEB_SEARCH])
_APP_TOOLS = {READ_TOOL, "gdrive_create_file"}


def _app_tools(kind: TaskKind, user_id: str, deps) -> dict:
    """The connected-app tools a task of ``kind`` gets for ``user_id``: built-ins left out."""
    return {
        name: tool
        for name, tool in _allowed_tools(kind, user_id, deps).items()
        if name not in _BUILT_IN
    }


def _rpc(body, result, **kwargs):
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}, **kwargs
    )


def test_token_cipher_round_trip_wrong_key_and_wrong_owner():
    cipher = TokenCipher(KEY)
    identity = {"user_id": "alice", "integration_id": "gdrive"}
    tokens = IntegrationTokens(
        access_token="private-access", refresh_token="private-refresh", expires_at=NOW
    )
    stored = cipher.encrypt(tokens, **identity)
    assert "private" not in stored
    assert cipher.encrypt(tokens, **identity) != stored
    assert cipher.decrypt(stored, **identity) == tokens
    wrong_key = TokenCipher(base64.b64encode(b"x" * 32).decode())
    with pytest.raises(TokenCipherError, match="could not be decrypted"):
        wrong_key.decrypt(stored, **identity)
    with pytest.raises(TokenCipherError, match="could not be decrypted"):
        cipher.decrypt(stored, user_id="bob", integration_id="gdrive")
    with pytest.raises(TokenCipherError, match="32 bytes"):
        TokenCipher("not a key")


@pytest.mark.parametrize("sse", [False, True])
def test_mcp_json_and_sse_replies_with_session_header(sse):
    methods = []

    def handle(request):
        assert request.headers["authorization"] == "Bearer offline-token"
        assert request.headers["accept"] == "application/json, text/event-stream"
        assert request.extensions["timeout"]["read"] == 3
        body = json.loads(request.content)
        method = body["method"]
        methods.append(method)
        if method == "initialize":
            assert "mcp-session-id" not in request.headers
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
            headers = {"Mcp-Session-Id": "server-session"}
        else:
            assert request.headers["mcp-session-id"] == "server-session"
            assert request.headers["mcp-protocol-version"] == "2025-06-18"
            if method == "notifications/initialized":
                assert "id" not in body
                return httpx.Response(202)
            assert body["params"] == {"name": "read_file_content", "arguments": {"file_id": "1"}}
            result = {"content": [{"type": "text", "text": "offline file"}]}
            headers = {}
        if not sse:
            return _rpc(body, result, headers=headers)
        response = (
            ": keep-alive\r\n\r\n"
            "id: 1\r\ndata:\r\n\r\n"
            'data: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
            f'data: {{"jsonrpc":"2.0","id":{body["id"]},\r\n'
            f'data: "result":{json.dumps(result)}}}\r\n\r\n'
        )
        return httpx.Response(
            200,
            text=response,
            headers={**headers, "content-type": "text/event-stream; charset=utf-8"},
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = McpClient(http, timeout=3)
        assert client.call_tool(
            "https://mcp.invalid", "offline-token", "read_file_content", {"file_id": "1"}
        ) == {"content": [{"type": "text", "text": "offline file"}]}
    assert methods == ["initialize", "notifications/initialized", "tools/call"]


@pytest.mark.parametrize("framing", ["declared", "undeclared", "sse"])
def test_an_mcp_reply_over_the_byte_cap_is_refused_without_reading_on(framing):
    big = "x" * 5_000

    def handle(request):
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return _rpc(body, {"protocolVersion": "2025-06-18", "capabilities": {}})
        if "id" not in body:
            return httpx.Response(202)
        reply = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"text": big}})
        if framing == "sse":
            return httpx.Response(
                200, text=f"data: {reply}\n\n", headers={"content-type": "text/event-stream"}
            )
        if framing == "declared":
            return httpx.Response(200, text=reply, headers={"content-type": "application/json"})
        chunks = iter([reply[i : i + 512].encode() for i in range(0, len(reply), 512)])
        # A streamed body carries no Content-Length, so only the running count stops it.
        return httpx.Response(200, headers={"content-type": "application/json"}, content=chunks)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(IntegrationResultTooLarge, match="larger than the 0.004 MB limit"):
            McpClient(http, max_bytes=4_000).call_tool("https://mcp.invalid", "t", "read", {})
        assert McpClient(http, max_bytes=10_000).call_tool(
            "https://mcp.invalid", "t", "read", {}
        ) == {"text": big}


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, {"code": -32601}), (400, {"code": -32022, "data": {"supported": ["2026-07-28"]}})],
)
def test_mcp_falls_back_when_server_explicitly_refuses_initialize(status, error):
    methods = []

    def handle(request):
        body = json.loads(request.content)
        method = body["method"]
        methods.append(method)
        if method == "initialize":
            return httpx.Response(status, json={"jsonrpc": "2.0", "id": None, "error": error})
        assert request.headers["mcp-protocol-version"] == "2026-07-28"
        assert request.headers["mcp-method"] == "tools/call"
        assert request.headers["mcp-name"] == "search_files"
        assert body["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"] == {}
        return _rpc(body, {"structuredContent": {"files": []}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        assert McpClient(http).call_tool("https://mcp.invalid", "token", "search_files", {}) == {
            "structuredContent": {"files": []}
        }
    assert methods == ["initialize", "tools/call"]


class OfflineProviders:
    def __init__(self):
        self.now = NOW
        self.calls = Counter()
        self.call_status = 200
        self.refresh_status = 200
        self.challenge = None
        self.bearers = []

    def __call__(self, request):
        if request.url.host == "oauth2.googleapis.com":
            return self._oauth(request)
        assert str(request.url) == "https://drivemcp.googleapis.com/mcp/v1self"
        body = json.loads(request.content)
        method = body["method"]
        self.calls[method] += 1
        if method == "initialize":
            return _rpc(body, {"protocolVersion": "2025-11-25"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if not body["params"]:
                return _rpc(
                    body,
                    {
                        "tools": [_definition("search_files", True)],
                        "nextCursor": "second-page",
                    },
                )
            assert body["params"] == {"cursor": "second-page"}
            return _rpc(
                body,
                {"tools": [_definition("create_file", False), _definition("request_access", 1)]},
            )
        assert method == "tools/call"
        assert body["params"] == {"name": "search_files", "arguments": {"query": "project"}}
        self.bearers.append(request.headers["authorization"])
        if self.call_status != 200:
            return httpx.Response(self.call_status, text="provider-private-data")
        return _rpc(body, {"content": [{"type": "text", "text": FILE_TEXT}]})

    def _oauth(self, request):
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        assert form["client_id"] == "client-id"
        assert form["client_secret"] == "client-secret"
        grant_type = form["grant_type"]
        self.calls[grant_type] += 1
        if grant_type == "refresh_token":
            assert form["refresh_token"] == "initial-refresh"
            if self.refresh_status != 200:
                return httpx.Response(self.refresh_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "fresh-access", "expires_in": 3600})
        assert form["code"] == "local-code"
        assert form["redirect_uri"] == f"http://localhost:8000{CALLBACK_PATH}"
        if self.challenge is not None:
            challenged = base64.urlsafe_b64encode(
                hashlib.sha256(form["code_verifier"].encode()).digest()
            )
            assert challenged.decode().rstrip("=") == self.challenge
        return httpx.Response(
            200,
            json={
                "access_token": "initial-access",
                "refresh_token": "initial-refresh",
                "expires_in": 120,
                "scope": READ_SCOPE + " openid https://www.googleapis.com/auth/userinfo.email",
                "id_token": _id_token(self.now),
            },
        )


def _id_token(now):
    claims = {
        "iss": "https://accounts.google.com",
        "aud": "client-id",
        "exp": int((now + timedelta(hours=1)).timestamp()),
        "email": "alice@example.invalid",
        "email_verified": True,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def _definition(name, hint):
    return {
        "name": name,
        "description": "Read matching files.",
        "inputSchema": TOOL_SCHEMA,
        "outputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": hint},
    }


@pytest.fixture
def connector(tmp_path):
    settings = Settings(
        _env_file=None,
        model_backend="scripted",
        run_worker=False,
        checkpoint_path=tmp_path / "checkpoint.sqlite",
        dev_user_id="alice",
        dev_token=None,
        web_max_chars=12_000,
    )
    dependencies = make_deps(ScriptedModel({}), settings=settings)
    catalog = load_integrations(Path("config/integrations.yaml"))
    provider = OfflineProviders()
    with httpx.Client(transport=httpx.MockTransport(provider)) as http:
        service = IntegrationService(
            catalog,
            dependencies.repositories,
            oauth=OAuthClient(
                http,
                {
                    "CONTEXTFORGE_GDRIVE_CLIENT_ID": "client-id",
                    "CONTEXTFORGE_GDRIVE_CLIENT_SECRET": "client-secret",
                },
                settings.oauth_redirect_url,
            ),
            mcp=McpClient(http),
            cipher=TokenCipher(KEY),
            now=lambda: provider.now,
        )
        dependencies.integrations = service
        yield settings, dependencies, service, provider, catalog


def _state_from(url):
    return parse_qs(urlsplit(url).query)["state"][0]


def _connect(service, user="alice"):
    flow = service.start_connect(user, "gdrive")
    service.complete_connect(user, flow.state, "local-code")


def _tool_context(user="alice", call="call-1"):
    return ToolContext(
        chat_id="private-chat",
        user_id=user,
        request_message_id="request",
        task_id="task",
        tool_call_id=call,
    )


def test_connect_callback_sync_and_off_preserves_shared_tools(connector):
    settings, deps, service, provider, _ = connector
    backed = settings.model_copy(update={"dev_token": SecretStr("local-dev")})
    headers = {"Authorization": "Bearer local-dev"}
    with TestClient(
        create_app(backed, worker_dependencies=deps), base_url="http://localhost"
    ) as api:
        assert api.post("/integrations/gdrive/connect").status_code == 401
        initial = api.get("/integrations", headers=headers).json()[0]
        assert initial["status"] is None
        assert initial["configured"] is True
        started = api.post("/integrations/gdrive/connect", headers=headers)
        assert started.status_code == 200
        assert "httponly" in started.headers["set-cookie"].lower()
        url = started.json()["authorizationUrl"]
        query = parse_qs(urlsplit(url).query)
        assert query["code_challenge_method"] == ["S256"]
        assert query["access_type"] == ["offline"]
        assert query["prompt"] == ["consent"]
        assert query["scope"] == [READ_SCOPE + " openid email"]
        provider.challenge = query["code_challenge"][0]
        callback = api.get(
            CALLBACK_PATH,
            params={"state": _state_from(url), "code": "local-code"},
            follow_redirects=False,
        )
        assert callback.status_code == 303
        assert callback.headers["location"] == settings.integrations_page_url
        assert api.get("/integrations", headers=headers).json() == [
            {
                "integrationId": "gdrive",
                "name": "Google Drive",
                "status": "ACTIVE",
                "accountLabel": "alice@example.invalid",
                "configured": True,
            }
        ]
        connection = deps.repositories.integration_connections.get("alice", "gdrive")
        assert connection is not None
        assert "initial-access" not in connection.encrypted_tokens
        assert READ_SCOPE in connection.granted_scopes
        tools = deps.repositories.integration_tools.list_for("gdrive")
        assert {t.name: t.permission for t in tools} == {
            "search_files": "READ",
            "create_file": "WRITE",
            "request_access": "WRITE",
        }
        assert [t.model_name for t in service.read_tools("alice")] == [READ_TOOL]
        assert api.delete("/integrations/gdrive", headers=headers).status_code == 204
        assert api.get("/integrations", headers=headers).json()[0]["status"] is None
        assert deps.repositories.integration_connections.get("alice", "gdrive") is None
        assert deps.repositories.integration_tools.list_for("gdrive") == tools
        assert not service.read_tools("alice")
    assert provider.calls["tools/list"] == 2


def test_state_is_bound_to_user_expires_and_is_single_use(connector):
    settings, deps, service, provider, _ = connector
    other_settings = settings.model_copy(update={"dev_user_id": "bob"})
    with (
        TestClient(create_app(settings, worker_dependencies=deps)) as alice,
        TestClient(create_app(other_settings, worker_dependencies=deps)) as bob,
    ):
        flow = service.start_connect("alice", "gdrive")
        params = {"state": flow.state, "code": "local-code"}
        refused = bob.get(CALLBACK_PATH, params=params)
        assert refused.status_code == 400
        assert refused.json()["error"]["code"] == "invalid_oauth_state"
        assert provider.calls["authorization_code"] == 0
        assert alice.get(CALLBACK_PATH, params=params, follow_redirects=False).status_code == 303
        assert alice.get(CALLBACK_PATH, params=params).status_code == 400
        assert provider.calls["authorization_code"] == 1
        expired = service.start_connect("alice", "gdrive")
        provider.now += timedelta(minutes=10)
        params["state"] = expired.state
        assert alice.get(CALLBACK_PATH, params=params).status_code == 400
        assert provider.calls["authorization_code"] == 1


def test_oauth_denial_returns_to_the_page_and_consumes_state(connector):
    settings, deps, service, provider, _ = connector
    flow = service.start_connect("alice", "gdrive")
    with TestClient(create_app(settings, worker_dependencies=deps)) as api:
        denied = api.get(
            CALLBACK_PATH,
            params={"state": flow.state, "error": "access_denied"},
            follow_redirects=False,
        )
        assert denied.status_code == 303
        assert denied.headers["location"] == settings.integrations_page_url + "?oauth=denied"
        reused = api.get(CALLBACK_PATH, params={"state": flow.state, "code": "local-code"})
        assert reused.status_code == 400
    assert provider.calls["authorization_code"] == 0


def test_shared_tools_resync_only_when_stale(connector):
    _, deps, service, provider, _ = connector
    _connect(service, "alice")
    _connect(service, "bob")
    assert provider.calls["tools/list"] == 2
    provider.now += timedelta(days=1)
    _connect(service, "bob")
    assert provider.calls["tools/list"] == 4
    assert deps.repositories.integration_tools.synced_at("gdrive") == provider.now


def test_user_b_cannot_list_or_use_alices_connection_and_write_tools_are_absent(connector):
    settings, deps, service, provider, _ = connector
    _connect(service)
    with TestClient(
        create_app(settings.model_copy(update={"dev_user_id": "bob"}), worker_dependencies=deps)
    ) as bob:
        entry = bob.get("/integrations").json()[0]
        assert entry["status"] is None
        assert entry["accountLabel"] is None
        assert bob.delete("/integrations/gdrive").status_code == 204
    tools = _allowed_tools(TaskKind.WEB_SEARCH, "alice", deps)
    assert set(_app_tools(TaskKind.WEB_SEARCH, "alice", deps)) == {READ_TOOL}
    assert READ_TOOL not in _allowed_tools(TaskKind.SQL_ANALYSIS, "alice", deps)
    assert not _app_tools(TaskKind.WEB_SEARCH, "bob", deps)
    call = ToolCall(id="write", name="gdrive_create_file", arguments={})
    refused = _invoke_tool(call, {"user_id": "alice"}, TaskKind.WEB_SEARCH, deps)
    assert refused.status == "error"
    stolen = tools[READ_TOOL].run({"query": "project"}, _tool_context("bob"))
    assert stolen.status == "error" and stolen.error_class == "system"
    invalid = tools[READ_TOOL].run({"query": "project", "user_id": "bob"}, _tool_context())
    assert invalid.status == "error" and invalid.error_class == "code"
    assert provider.calls["tools/call"] == 0


def test_long_mcp_result_is_capped_in_model_context_and_full_private_artifact_is_citable(connector):
    settings, deps, service, _, _ = connector
    _connect(service)
    request = seed_chat_with_dataset(
        deps, chat_id="private-chat", user_id="alice", dataset_id="csv"
    )
    request_state = create_initial_request_state(request)
    task_state = {
        "user_id": "alice",
        "chat_id": request.chat_id,
        "request_message_id": request.message_id,
        "task_id": "task",
    }
    call = ToolCall(id="read", name=READ_TOOL, arguments={"query": "project"})
    result = _invoke_tool(call, task_state, TaskKind.WEB_SEARCH, deps)
    assert result.status == "ok"
    message = _result_message(call, result, task_state, deps)
    header, snippet = message.content.split("\n", 1)
    artifact_id = raw_result_id("task", "read")
    assert json.loads(header) == {
        "artifactId": artifact_id,
        "tool": READ_TOOL,
        "chars": len(FILE_TEXT),
        "truncated": True,
    }
    assert snippet == FILE_TEXT[: settings.web_max_chars]
    assert message.additional_kwargs["artifact_id"] == artifact_id
    snapshot = deps.repositories.artifacts.get(request.chat_id, artifact_id)
    assert snapshot is not None and snapshot.user_id == "alice"
    assert snapshot.kind == ArtifactKind.RAW_RESULT
    # A connected app's file goes under the prefix the bucket expires after 1 day.
    assert f"connector_result/{request.chat_id}/" in snapshot.storage_ref
    assert deps.blobs.get(snapshot.storage_ref).decode() == FILE_TEXT
    fact = {
        "text": EXCERPT,
        "evidence_refs": [
            {
                "artifact_id": artifact_id,
                "locator": {"kind": "section", "value": "result"},
                "excerpt": EXCERPT,
            }
        ],
    }
    request_state["facts"] = [fact]
    assert check_citations(request_state, deps)["facts"] == [fact]
    assert not check_citations({**request_state, "user_id": "bob"}, deps)["facts"]


def test_research_workflow_uses_the_connected_tool_and_reports_its_evidence(connector):
    settings, deps, service, provider, _ = connector
    deps.settings = settings.model_copy(
        update={"verify_web_claims": False, "research_reports": False}
    )
    _connect(service)
    request = seed_chat_with_dataset(
        deps, chat_id="drive-chat", user_id="alice", dataset_id="unused"
    )
    deps.repositories.messages.save(
        request.model_copy(update={"content": "Find the deadline in my Google Drive."})
    )
    deps.repositories.messages.update_request_status(
        request.chat_id, request.message_id, "ACCEPTED", "RUNNING"
    )
    result = ModelResponse(structured={"summary": EXCERPT})
    tool_call = ToolCall(id="search-drive", name=READ_TOOL, arguments={"query": "project"})
    plan = {
        "kind": "plan",
        "goal": "Find the project deadline in Google Drive",
        "constraints": [],
        "openQuestions": [],
        "tasks": [
            {
                "ref": "t1",
                "kind": "web_search",
                "goal": "Find the project deadline using the connected Drive",
                "inputArtifactIds": [],
                "dependsOn": [],
            }
        ],
        "nextAction": "Search the connected Google Drive",
    }
    model = ScriptedModel(
        {
            "plan": [ModelResponse(structured=plan)],
            "execute": [ModelResponse(tool_calls=[tool_call]), result],
        }
    )

    def inspect_model_request(call):
        if call.stage != Stage.EXECUTE:
            return
        assert [tool.name for tool in call.tools if tool.name in _APP_TOOLS] == [READ_TOOL]
        for message in call.messages:
            if isinstance(message, ToolMessage):
                header, text = message.content.split("\n", 1)
                assert EXCERPT in text and len(text) == settings.web_max_chars
                ref = {
                    "artifactId": json.loads(header)["artifactId"],
                    "locator": {"kind": "section", "value": "result"},
                    "excerpt": EXCERPT,
                }
                result.structured["facts"] = [{"text": EXCERPT, "evidenceRefs": [ref]}]

    model.on_request = inspect_model_request
    deps.model = model
    final = build_research_workflow(deps, None).invoke(
        {"chat_id": request.chat_id, "message_id": request.message_id}
    )
    assert final["status"] == "COMPLETED"
    report = next(
        entry
        for entry in deps.repositories.messages.list_by_chat(request.chat_id)
        if isinstance(entry, ReportMessage)
    )
    assert [claim.text for claim in report.report.claims] == [EXCERPT]
    assert provider.calls["tools/call"] == 1


def test_refresh_happens_once_for_parallel_calls_sixty_seconds_before_expiry(connector):
    _, deps, service, provider, _ = connector
    _connect(service)
    provider.now += timedelta(seconds=60)
    tool = _allowed_tools(TaskKind.WEB_SEARCH, "alice", deps)[READ_TOOL]

    def use_tool(i):
        return tool.run({"query": "project"}, _tool_context(call=f"call-{i}"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(result.status == "ok" for result in pool.map(use_tool, range(4)))
    assert provider.calls["refresh_token"] == 1
    assert provider.bearers == ["Bearer fresh-access"] * 4
    connection = deps.repositories.integration_connections.get("alice", "gdrive")
    assert connection is not None and connection.updated_at == provider.now


@pytest.mark.parametrize("failure", ["refresh", "mcp-401"])
def test_auth_failures_mark_connection_for_reauth(connector, failure):
    _, deps, service, provider, _ = connector
    _connect(service)
    if failure == "refresh":
        provider.now += timedelta(seconds=70)
        provider.refresh_status = 400
    else:
        provider.call_status = 401
    tool = _allowed_tools(TaskKind.WEB_SEARCH, "alice", deps)[READ_TOOL]
    result = tool.run({"query": "project"}, _tool_context())
    assert result.status == "error"
    assert result.error_class == "system" and "Connect this integration again" in result.error
    assert not result.artifact_ids
    assert "provider-private-data" not in result.error
    assert not _app_tools(TaskKind.WEB_SEARCH, "alice", deps)
    assert service.list_for("alice")[0].status == ConnectionStatus.NEEDS_REAUTH


def test_developer_switch_hides_app_but_keeps_connection_and_catalog(connector):
    _, deps, service, provider, catalog = connector
    _connect(service)
    catalog["gdrive"].enabled = False
    assert not service.list_for("alice")
    assert not _app_tools(TaskKind.WEB_SEARCH, "alice", deps)
    assert deps.repositories.integration_connections.get("alice", "gdrive") is not None
    assert provider.calls["tools/list"] == 2


def test_oauth_callback_access_logging_removes_query():
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "GET", f"{CALLBACK_PATH}?state=private&code=private", "1.1", 303),
        None,
    )
    assert OAuthAccessLogFilter().filter(record)
    assert CALLBACK_PATH in record.getMessage()
    assert "private" not in record.getMessage()


def test_the_planner_sees_only_this_users_working_connections(connector):
    _, deps, service, _, _ = connector
    assert connected_apps(deps, "alice") == []
    _connect(service)
    assert connected_apps(deps, "alice") == ["gdrive (Google Drive)"]
    assert connected_apps(deps, "bob") == []


def test_the_page_lists_synced_tools_read_first_and_only_reads_are_offered(connector):
    settings, deps, service, _, _ = connector
    with TestClient(create_app(settings, worker_dependencies=deps)) as api:
        assert api.get("/integrations/gdrive/tools").json() == []  # nothing synced yet
        _connect(service)
        tools = api.get("/integrations/gdrive/tools").json()
        assert api.get("/integrations/nope/tools").status_code == 404
    assert tools[0]["modelName"] == READ_TOOL and tools[0]["offered"] is True
    assert all(t["permission"] == "READ" for t in tools if t["offered"])
    writes = [t for t in tools if t["permission"] == "WRITE"]
    assert writes and not any(t["offered"] for t in writes)
    assert tools == sorted(tools, key=lambda t: (t["permission"] != "READ", t["name"]))
