"""Server-side OAuth code exchange, PKCE S256, and refresh over verified TLS."""

import base64
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timedelta

import httpx
from pydantic import BaseModel, Field, ValidationError

from contextforge.core.entities.integration import Integration, IntegrationTokens
from contextforge.core.integration_ports import IntegrationProviderError, OAuthGrant

_GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")


class _TokenResponse(BaseModel):
    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str | None = Field(default=None, min_length=1, repr=False)
    expires_in: int = Field(gt=0, le=315_360_000)
    token_type: str = "Bearer"
    scope: str | None = None
    id_token: str | None = Field(default=None, repr=False)

    def tokens(self, now: datetime, previous_refresh_token: str = "") -> IntegrationTokens:
        refresh_token = self.refresh_token or previous_refresh_token
        if not refresh_token or self.token_type.lower() != "bearer":
            raise IntegrationProviderError("The provider did not return renewable OAuth tokens.")
        return IntegrationTokens(
            access_token=self.access_token,
            refresh_token=refresh_token,
            expires_at=now + timedelta(seconds=self.expires_in),
        )


class OAuthClient:
    def __init__(
        self,
        http: httpx.Client,
        credentials: Mapping[str, str],
        redirect_url: str,
        *,
        timeout: float = 15,
    ) -> None:
        self._http, self._credentials = http, credentials
        self._redirect_url, self._timeout = redirect_url, timeout

    def configured(self, integration: Integration) -> bool:
        return bool(
            self._credentials.get(integration.client_id_env)
            and self._credentials.get(integration.client_secret_env)
        )

    def authorization_url(self, integration: Integration, state: str, verifier: str) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        return str(
            httpx.URL(integration.auth.authorization_endpoint).copy_merge_params(
                {
                    "response_type": "code",
                    "client_id": self._credentials[integration.client_id_env],
                    "redirect_uri": self._redirect_url,
                    "scope": " ".join(integration.auth.scopes),
                    "state": state,
                    "code_challenge": challenge.decode().rstrip("="),
                    "code_challenge_method": "S256",
                    "access_type": "offline",
                    "prompt": "consent",
                }
            )
        )

    def exchange(
        self, integration: Integration, code: str, verifier: str, now: datetime
    ) -> OAuthGrant:
        response = self._request(
            integration,
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": self._redirect_url,
            },
        )
        scopes = response.scope.split() if response.scope is not None else integration.auth.scopes
        label = None
        if integration.auth.token_endpoint == _GOOGLE_TOKEN_ENDPOINT and response.id_token:
            label = _google_email(
                response.id_token, self._credentials[integration.client_id_env], now
            )
        return OAuthGrant(response.tokens(now), scopes, label)

    def refresh(
        self, integration: Integration, refresh_token: str, now: datetime
    ) -> IntegrationTokens:
        response = self._request(
            integration, {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )
        return response.tokens(now, refresh_token)

    def _request(self, integration: Integration, form: dict[str, str]) -> _TokenResponse:
        if not self.configured(integration):
            raise IntegrationProviderError("OAuth credentials are not configured.")
        try:
            response = self._http.post(
                integration.auth.token_endpoint,
                data={
                    **form,
                    "client_id": self._credentials[integration.client_id_env],
                    "client_secret": self._credentials[integration.client_secret_env],
                },
                timeout=self._timeout,
                follow_redirects=False,
            )
            response.raise_for_status()
            return _TokenResponse.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError):
            raise IntegrationProviderError("The provider could not issue OAuth tokens.") from None


def _google_email(id_token: str, client_id: str, now: datetime) -> str | None:
    # OIDC Core 3.1.3.7 allows direct TLS token-endpoint validation in the code flow.
    # This email labels the connection. The ContextForge identity comes from its own session.
    try:
        _, claims, _ = id_token.split(".")
        data = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
    except (ValueError, UnicodeError):
        raise IntegrationProviderError("Google returned an invalid account identifier.") from None
    if not isinstance(data, dict):
        raise IntegrationProviderError("Google returned an invalid account identifier.")
    exp = data.get("exp")
    if (
        data.get("iss") not in _GOOGLE_ISSUERS
        or data.get("aud") != client_id
        or type(exp) is not int
        or exp <= now.timestamp()
    ):
        raise IntegrationProviderError("Google returned an invalid account identifier.")
    email = data.get("email")
    return email if isinstance(email, str) and data.get("email_verified") is True else None
