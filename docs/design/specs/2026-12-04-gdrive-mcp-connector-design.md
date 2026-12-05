# Google Drive MCP connector: design

Decided 4 December 2026 with Mayur. Adapted from Cimba's integration framework (Box, Cimba System
Design doc 04), simplified for a system with no admins.

## Intent

Let a user connect their own Google Drive and have research tasks read it through Google's hosted
MCP server, so the system shows end to end how an agent reaches external, private sources over MCP
and how large external content is kept out of the model's context.

## Goals, non-goals

- Goal: one on/off switch per user per app. ON = OAuth sign-in, then the app's read tools are
  offered to research tasks. OFF = the user's connection and tokens are deleted.
- Goal: per-user isolation for many users; tokens encrypted in a database field.
- Goal: the MCP client is generic, so Jira is one more config entry.
- Non-goals: admins, sharing, per-user or per-tool switches, write tools, token revocation at the
  provider, Secrets Manager.

## Approaches considered

- **A. Google's hosted Drive MCP (`https://drivemcp.googleapis.com/mcp/v1`) (chosen).** The same
  setup as Cimba; the real remote transport and OAuth. Costs a Google Cloud OAuth client.
- B. Our own Drive MCP server over stdio. Full control, but OAuth moves inside the server and the
  "external MCP app" story weakens; phase 8's own server covers server-side MCP better.
- C. Cimba's hybrid (hosted MCP plus our REST write tools). Only pays off with write tools.

## Data

- `Integration` (config, `backend/config/integrations.yaml`): integration_id, name, enabled
  (developer switch: hides the app from the page and the model, keeps connections), server_url,
  auth {authorization_endpoint, token_endpoint, scopes}, client_id_env, client_secret_env.
- `IntegrationConnection`, one per (user_id, integration_id), exists only while ON:
  account_label, granted_scopes, status ACTIVE | NEEDS_REAUTH, encrypted_tokens (AES-256-GCM of
  access token, refresh token, expires_at; key `CONTEXTFORGE_TOKEN_KEY`), connected_at, updated_at.
- `IntegrationTool`, shared per app, keyed (integration_id, name): description, input_schema,
  output_schema, permission READ | WRITE, synced_at. READ only when the server says
  `readOnlyHint: true`; WRITE tools are never offered (fail safe).
- Sign-in state: a random one-time nonce sent as `state`; the server keeps user_id,
  integration_id and the PKCE verifier under it for 10 minutes. The callback refuses a state
  issued to another user.

## Flows

- ON: `POST /integrations/{id}/connect` returns Google's sign-in URL (PKCE S256). Google redirects
  to `GET /integrations/oauth/callback`, which swaps the code, encrypts and saves the tokens, and
  syncs tools (`initialize`, `tools/list`) when the shared list is missing or older than a day.
- OFF: `DELETE /integrations/{id}` deletes the user's connection (tokens included).
- Use: research tasks get `<integration>_<tool>` tools for every app the user has ON. A call
  refreshes the token 60 s before expiry, opens an MCP session, calls `tools/call`, and maps the
  result to `ToolResult`. A 401 or a dead refresh token sets NEEDS_REAUTH.
- Context: a tool's text is capped at the page cap (12,000 characters) in the model's context; the
  full text is saved as a raw_result Artifact the model can cite by artifactId.

## Left to the builder / known limits

- Application records default to memory, so connections are lost on restart until the DynamoDB
  adapter for the two new repositories is written.
- The API has one dev user; the callback binds to the signed-in user, which is that user today.
- One MCP session per tool call (three HTTP round trips); a session cache is a later optimization.
