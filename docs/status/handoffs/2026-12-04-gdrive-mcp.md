# Handoff: Google Drive MCP connector (4 December 2026)

Read with the design: [superpowers/specs/2026-12-04-gdrive-mcp-connector-design.md](../../design/specs/2026-12-04-gdrive-mcp-connector-design.md).
Status: design agreed with Mayur; **no product code written yet**; Google Cloud setup started, not finished.

## Why

Interview readiness (interview 4 Dec, 5 pm): be able to explain end to end how an agent reaches an
external, private source over MCP (discovery, auth, isolation, tool calls) and **how much external
context the system can take in without flooding the model** (cap in context, full text saved as an
Artifact, compaction later).

## What was discussed and decided

1. Suggested MCP integrations ranked by what each teaches: public stdio MCP (protocol, phase 6),
   Google Drive read-only with OAuth (auth + private data, phase 8), ContextForge as an MCP server
   (server side), Gmail draft-only (gated writes). Drive chosen first.
2. Read Cimba's design doc **04-ai-integration-orchestration-framework.md** (Box folder "Cimba
   System Design", file id 2490634677257). Doc 23 (data connections) is a different feature,
   not read.
3. Cimba's model: `Integration` catalog, `IntegrationAuthentication` (AES-256-GCM tokens, Redis
   cache, refresh lease), `IntegrationTools` synced from MCP `tools/list`, `IntegrationShareMapping`
   and `IntegrationToolsExclusionMapping` (admin access control), `AgenticStep` write-confirmation
   card. Drive at Cimba was a **hybrid**: Google's hosted MCP plus 5 in-house REST write tools.
   Decisions worth repeating in interviews: one generic MCP client (a new MCP app is one config
   row), two-layer tool gate, refresh 60 s before expiry, signed OAuth state + PKCE.
4. **Simplified for ContextForge (Mayur's decisions):**
   - No admins, no sharing, no per-tool switches.
   - **One on/off toggle per user per app.** ON = OAuth sign-in, tools usable. OFF = delete that
     user's connection and tokens.
   - **Per-user isolation is required** (think 1,000 users): every user connects their own account.
   - `enabled` lives **only on the Integration config**, as the developers' switch: hides the app
     from the page and the model; existing connections are kept.
   - **No token revocation at Google** for now (removed `revocation_endpoint`). Consequence: after
     OFF, Google still lists the grant until the user removes it in their Google account.
   - **Tokens encrypted in a DB field** (AES-256-GCM, key `CONTEXTFORGE_TOKEN_KEY`; KMS on AWS
     later). Not Secrets Manager (~$0.40/secret/month = ~$400/month per app at 1,000 users).
   - Server: **Google's hosted Drive MCP** (approach A), not our own server.
5. Mayur's fallback rule: if Google's MCP needed an access approval, build custom Drive REST tools
   instead. **Checked: no approval or waitlist is needed**, so approach A stands.

## Final data model

- `Integration` (config `backend/config/integrations.yaml`): integration_id, name, enabled,
  server_url, auth {authorization_endpoint, token_endpoint, scopes}, client_id_env,
  client_secret_env.
- `IntegrationConnection`, key (user_id, integration_id), exists only while ON: account_label,
  granted_scopes, status ACTIVE | NEEDS_REAUTH, encrypted_tokens (access, refresh, expires_at),
  connected_at, updated_at. DynamoDB later: `PK=USER#{user_id}`, `SK=CONN#{integration_id}`.
- `IntegrationTool`, shared per app, key (integration_id, name): description, input_schema,
  output_schema, permission READ | WRITE, synced_at. READ only if `readOnlyHint: true`; WRITE is
  never offered until an approval flow exists. Turning one user OFF does not delete the shared list.
- Sign-in state: random one-time nonce as `state`; server keeps user_id, integration_id and the
  PKCE verifier for 10 minutes (verifier never in the URL, unlike Cimba). The callback refuses a
  state issued to another user. `user_id` always comes from the session, never from the model.

## Facts found during setup (Google docs, 4 Dec 2026)

- Server URL `https://drivemcp.googleapis.com/mcp/v1`. **Use `/mcp/v1self`**: `/mcp/v1` relies
  on MCP *form elicitation* (server-driven approval prompts) for sensitive calls, which our client
  will not implement; `v1self` exposes only tools that work without it.
- Tools: search_files, read_file_content, get_file_metadata, list_recent_files, download_file_content,
  list_file_revisions, get_file_permissions, list_shared_drives, get_shared_drive_metadata,
  request_access, plus writes (create_file, copy_file, update_file, trash_file, upload_file_revision).
- OAuth client must have **"Use this client for an AI-powered agent"** ticked, or calls fail.
- Web clients need `access_type=offline` and `prompt=consent` to get a refresh token.
- Scopes: `drive.readonly` (+ `openid email` for the account label from the id_token).
- **Personal mode** onboarding creates a project + agent client that works only for the owner's
  Google account, with no verification. Fine for dev; 1,000 real users need a standard External
  client and Google verification.

## Google Cloud setup: where it stopped

Brave tab "Personal mode onboarding" (console.cloud.google.com/auth/overview/personal…):
Create a new project (`personal-mode-app`), Web application, name typed `contextforge-local`,
"AI-powered agent" already ticked. **Remaining, for Mayur to do or approve:**
1. Authorised redirect URI: `http://localhost:8000/integrations/oauth/callback`.
2. Tick "I agree to the Google API services user data policy" (Mayur's agreement; not done by Claude).
3. Continue; copy Client ID and Secret into `backend/.env` as
   `CONTEXTFORGE_GDRIVE_CLIENT_ID` / `CONTEXTFORGE_GDRIVE_CLIENT_SECRET`.
4. Generate `CONTEXTFORGE_TOKEN_KEY` (32 random bytes, base64).

## How the code fits today (findings)

- Tool protocol: `backend/src/contextforge/core/tools/base.py` (`Tool.run(arguments, ToolContext)`
  is **synchronous**; `ToolResult` error envelope with `code`/`system`).
- Existing entities to rewrite: `backend/src/contextforge/core/entities/integration.py` (unused
  anywhere; old shape with transport/auth kinds, connection_id, credential_ref, tool enabled).
- Tools reach the model via `WorkerDependencies.tools` (static dict, `worker/dependencies.py`) and
  `TOOL_NAMES_BY_KIND` (`worker/tools/__init__.py`); `_allowed_tools` and `_invoke_tool` in
  `worker/stages/execute.py` (~line 850, 915). Both have `task_state["user_id"]`.
- Context handling to reuse: `fetch_url` (`infra/web.py`) caps page text at 12,000 chars
  (`web_max_chars`) and saves the full page as a raw_result Artifact (`_save_snapshot`); rows are
  capped by `core/context/tool_results.py` (50 rows, 20 cols, 200 chars) with overflow offloaded.
- Wiring: `infra/runtime.py::build_worker`; routes registered in `api/main.py`; auth is one dev
  user (`api/deps.py::authorized`, `Application.user_id`); settings in `core/settings.py`
  (`CONTEXTFORGE_` prefix). Repositories: Protocols in `core/repositories/base.py`, in-memory in
  `core/repositories/memory.py` (`Repositories` dataclass; add fields with default factories).
- `cryptography` is in `uv.lock` transitively; add it as a direct dependency.

## Build plan (next session)

1. Entities: rewrite `integration.py` to the final model; `config/integrations.yaml` + loader.
2. `core/crypto` (or `infra/token_cipher.py`): AES-256-GCM encrypt/decrypt of the token JSON.
3. `infra/mcp_client.py`: hand-written sync Streamable HTTP JSON-RPC over httpx — `initialize`,
   `notifications/initialized`, `tools/list`, `tools/call`; handle JSON and SSE replies and the
   `Mcp-Session-Id` header; bearer token; timeout. One session per tool call (KISS).
4. `infra/oauth.py`: PKCE URL (offline + consent), code exchange, refresh, email from id_token.
5. Repositories: connection + tool Protocols and in-memory versions (DynamoDB later).
6. `core/services/integrations.py`: list status per user, start connect, complete connect
   (state/user check, encrypt, save, sync tools if stale), disconnect, access token with refresh
   (lock per user+app; failure → NEEDS_REAUTH).
7. `worker/tools/mcp_tool.py`: adapter; model-facing name `gdrive_search_files`; validate args
   against input_schema; text capped at 12,000 chars in context, full text saved as a raw_result
   Artifact with artifactId header (like fetch_url); untrusted-content note in the description.
8. Execute stage: research (WEB_SEARCH) tasks get the user's connected READ integration tools in
   addition to web tools (`_allowed_tools` gets user_id).
9. API: `GET /integrations`, `POST /integrations/{id}/connect`, `GET /integrations/oauth/callback`,
   `DELETE /integrations/{id}`. Settings + `.env.example`.
10. Tests (offline, httpx MockTransport): cipher round trip; MCP client JSON + SSE; connect/OFF
    flow; user B cannot see or use A's connection; state for another user refused; WRITE tools
    hidden; long file text capped with Artifact saved; 401 → NEEDS_REAUTH.
11. Then: frontend toggle page; live test with the real client.

## Known limits to say out loud

In-memory records lose connections on restart; one dev user today; planner is not yet told which
apps are connected (the executor just sees the tools); one MCP session per call (3 round trips).
