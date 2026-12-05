"""Builds the FastAPI app: wiring, middleware, and routers. Routes live in ``api.routes``."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from contextforge.api.errors import InternalErrorEnvelope, install_error_handlers
from contextforge.api.routes import artifacts, chats, health, integrations, me, requests
from contextforge.core.logging import configure as configure_logging
from contextforge.core.services.application import Application
from contextforge.core.settings import Settings
from contextforge.infra.runtime import build_checkpointer, build_worker
from contextforge.worker.consumer import QueueConsumer
from contextforge.worker.dependencies import WorkerDependencies, secret_values
from contextforge.worker.runner import RequestRunner

BUILD = "web-research-v3"


def create_app(
    settings: Settings | None = None, *, worker_dependencies: WorkerDependencies | None = None
) -> FastAPI:
    config = settings or Settings()
    if worker_dependencies is None:
        worker_dependencies = build_worker(config)
    checkpointer, close_checkpointer = build_checkpointer(config)
    runner = RequestRunner(worker_dependencies, checkpointer)
    service = Application(worker_dependencies, config.dev_user_id, worker_dependencies.integrations)
    consumer = QueueConsumer(worker_dependencies, runner)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service.me()
        if config.run_worker:
            consumer.start()
        yield
        consumer.stop()
        if not consumer.running:
            close_checkpointer()

    app = FastAPI(title="ContextForge", lifespan=lifespan)
    app.state.service, app.state.consumer, app.state.settings = service, consumer, config
    app.state.build_info = _build_info(config, worker_dependencies)
    # Added first, so it sits inside CORS: the 500 envelope gets the CORS headers too.
    app.add_middleware(InternalErrorEnvelope)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "Idempotency-Key", "Authorization"],
    )
    install_error_handlers(app)
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, integrations.OAuthAccessLogFilter) for f in access_log.filters):
        access_log.addFilter(integrations.OAuthAccessLogFilter())
    for module in (health, me, chats, requests, artifacts, integrations):
        app.include_router(module.router)
    return app


def _build_info(config: Settings, worker_dependencies: WorkerDependencies) -> dict[str, str]:
    """What ``/health`` reports about this process besides its pid."""
    # "gemini" when real models are called, "scripted" when none is.
    model_label = config.model_backend
    return {
        "build": BUILD,
        "webToolCallLimit": str(worker_dependencies.budgets.web_tool_call_budget),
        "backend": config.backend,
        "model": model_label,
        "search": config.search_provider,
    }


def main() -> None:
    import uvicorn

    # The worker runs in this process; without this its INFO records (plan, task, report
    # progress, each with its request and task id) were dropped.
    settings = Settings()
    configure_logging(settings.backend_log_path, secrets=tuple(secret_values(settings)))
    logging.getLogger(__name__).info("starting API; build=%s", BUILD)
    uvicorn.run(create_app(settings), host="127.0.0.1", port=8000, log_config=None)
