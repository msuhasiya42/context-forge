"""The signed-in user's integration catalog and OAuth connect/disconnect routes."""

import hmac
import logging
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import RedirectResponse

from contextforge.api.deps import ServiceDep, SettingsDep, authorized
from contextforge.core.entities import Entity
from contextforge.core.services.application import ServiceError
from contextforge.core.services.integrations import (
    STATE_TTL_SECONDS,
    IntegrationToolView,
    IntegrationView,
)

router = APIRouter(prefix="/integrations", tags=["integrations"])
CALLBACK_PATH = "/integrations/oauth/callback"


class ConnectResponse(Entity):
    authorization_url: str


@router.get("", dependencies=[Depends(authorized)])
def list_integrations(service: ServiceDep, response: Response) -> list[IntegrationView]:
    response.headers["Cache-Control"] = "no-store"
    return service.integrations.list_for(service.user_id)


@router.get("/{integration_id}/tools", dependencies=[Depends(authorized)])
def list_tools(integration_id: str, service: ServiceDep) -> list[IntegrationToolView]:
    return service.integrations.tools_for(integration_id)


@router.post("/{integration_id}/connect", dependencies=[Depends(authorized)])
def connect(
    integration_id: str, service: ServiceDep, settings: SettingsDep, response: Response
) -> ConnectResponse:
    flow = service.integrations.start_connect(service.user_id, integration_id)
    response.headers["Cache-Control"] = "no-store"
    if settings.dev_token is not None:
        # A top-level Google redirect cannot send the SPA's Authorization header.
        response.set_cookie(
            _cookie_name(flow.state),
            _callback_proof(settings.dev_token.get_secret_value(), service.user_id, flow.state),
            max_age=STATE_TTL_SECONDS,
            path=CALLBACK_PATH,
            secure=urlsplit(settings.oauth_redirect_url).scheme == "https",
            httponly=True,
            samesite="lax",
        )
    return ConnectResponse(authorization_url=flow.url)


@router.get("/oauth/callback")
def oauth_callback(
    request: Request,
    service: ServiceDep,
    settings: SettingsDep,
    state: str,
    code: str | None = None,
    error: str | None = None,
    authorization: Annotated[str | None, Header()] = None,
) -> RedirectResponse:
    cookie = _cookie_name(state)
    if settings.dev_token is not None:
        proof = _callback_proof(settings.dev_token.get_secret_value(), service.user_id, state)
        if not hmac.compare_digest(request.cookies.get(cookie, "").encode(), proof.encode()):
            authorized(settings, authorization)
    return_url = httpx.URL(settings.integrations_page_url)
    try:
        service.integrations.complete_connect(
            service.user_id, state, code if error is None else None
        )
    except ServiceError as exc:
        outcome = {"oauth_denied": "denied", "integration_connect_failed": "failed"}.get(exc.code)
        if outcome is None:
            raise
        return_url = return_url.copy_merge_params({"oauth": outcome})
    response = RedirectResponse(
        str(return_url),
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    if settings.dev_token is not None:
        response.delete_cookie(cookie, path=CALLBACK_PATH)
    return response


@router.delete("/{integration_id}", status_code=204, dependencies=[Depends(authorized)])
def disconnect(integration_id: str, service: ServiceDep) -> None:
    service.integrations.disconnect(service.user_id, integration_id)


def _cookie_name(state: str) -> str:
    return f"contextforge_oauth_{state}"


def _callback_proof(secret: str, user_id: str, state: str) -> str:
    return hmac.digest(
        secret.encode(), f"oauth-callback:{user_id}:{state}".encode(), "sha256"
    ).hex()


class OAuthAccessLogFilter(logging.Filter):
    """Uvicorn access records must leave OAuth query parameters out of the logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            path, _, _ = args[2].partition("?")
            if path == CALLBACK_PATH:
                record.args = (*args[:2], path, *args[3:])
        return True
