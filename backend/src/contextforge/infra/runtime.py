"""Composition root for the real model, web tools and selectable application persistence."""

import logging
import os
import sqlite3
from collections.abc import Callable, Mapping
from functools import cache
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import boto3  # type: ignore[import-untyped]
import httpx
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph_checkpoint_aws import DynamoDBSaver  # type: ignore[import-untyped]
from pydantic import SecretStr

from contextforge.core.context.budgets import load_budgets
from contextforge.core.entities.model_call import Stage
from contextforge.core.integration_config import load_integrations
from contextforge.core.llm.base import ModelClient
from contextforge.core.llm.config import ModelRoute, ModelsConfig, load_models_config
from contextforge.core.llm.recording import PriceTable
from contextforge.core.llm.scripted import ScriptedModel
from contextforge.core.queue import InProcessQueue, Queue
from contextforge.core.repositories.memory import Repositories
from contextforge.core.resilience import ResilientCalls, RetryPolicy
from contextforge.core.services.integrations import IntegrationService
from contextforge.core.settings import Settings
from contextforge.core.storage import BlobStore, MemoryBlobStore
from contextforge.infra.aws import S3Blobs, SqsQueue, dynamo_repositories
from contextforge.infra.gemini import GeminiModel, RequestPacer
from contextforge.infra.mcp_client import McpClient
from contextforge.infra.oauth import OAuthClient
from contextforge.infra.token_cipher import TokenCipher
from contextforge.infra.tracing import RequestTracer, langsmith_client
from contextforge.infra.web import PublicWebClient, web_tools
from contextforge.worker.dependencies import WorkerDependencies
from contextforge.worker.tools.read_artifact import ReadArtifactTool
from contextforge.worker.tools.sql_query import SqlQueryTool

logger = logging.getLogger(__name__)


def aws_session(settings: Settings) -> Any:
    """The boto3 session for the configured profile (or the default chain) and region."""
    if settings.aws_profile:
        return boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)
    return boto3.Session(region_name=settings.aws_region)


def build_worker(settings: Settings) -> WorkerDependencies:
    session = aws_session(settings)
    repositories, blobs, queue = _persistence(session, settings)
    models = load_models_config(settings.models_config_path)
    routes = stage_routes(models, settings)
    model: ModelClient = ScriptedModel({})
    if settings.model_backend == "gemini":
        model = research_model_client(settings, models)
    web = PublicWebClient(
        provider=settings.search_provider,
        api_key=_secret(settings.serper_api_key),
        tavily_api_key=_secret(settings.tavily_api_key),
        limit=settings.search_max_results,
        timeout=settings.web_timeout_seconds,
        max_bytes=settings.web_max_bytes,
        max_chars=settings.web_max_chars,
    )
    tracer = _tracer(settings, models.prices)
    return WorkerDependencies(
        repositories=repositories,
        blobs=blobs,
        queue=queue,
        model=tracer.model(model),
        budgets=load_budgets(),
        tools=tracer.tools(
            {
                "sql_query": SqlQueryTool(repositories.artifacts, blobs),
                "read_artifact": ReadArtifactTool(
                    repositories.artifacts, blobs, settings.web_max_chars
                ),
                **web_tools(web, repositories, blobs),
            }
        ),
        tracer=tracer,
        price_version=models.price_version,
        prices=models.prices,
        model_provider=settings.model_backend,
        routes=routes,
        settings=settings,
        integrations=_integrations(settings, repositories),
    )


def _integrations(settings: Settings, repositories: Repositories) -> IntegrationService:
    catalog = load_integrations(settings.integrations_config_path)
    local_credentials = {
        "CONTEXTFORGE_GDRIVE_CLIENT_ID": _secret(settings.gdrive_client_id),
        "CONTEXTFORGE_GDRIVE_CLIENT_SECRET": _secret(settings.gdrive_client_secret),
    }
    credential_names = {
        name for app in catalog.values() for name in (app.client_id_env, app.client_secret_env)
    }
    credentials = {
        name: value
        for name in credential_names
        if (value := local_credentials.get(name) or os.getenv(name))
    }
    key = _secret(settings.token_key)
    # Connector callers share the HTTP pool. Provider cookies must stay out of later users' calls.
    cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=()))
    http = httpx.Client(cookies=cookies)
    timeout = settings.web_timeout_seconds
    return IntegrationService(
        catalog,
        repositories,
        oauth=OAuthClient(http, credentials, settings.oauth_redirect_url, timeout=timeout),
        mcp=McpClient(http, timeout=timeout, max_bytes=settings.connector_max_bytes),
        cipher=TokenCipher(key) if key else None,
        resilience=ResilientCalls(
            RetryPolicy(settings.mcp_retry_delays_seconds, settings.mcp_retry_jitter_fraction),
            failure_threshold=settings.mcp_circuit_failure_threshold,
            open_seconds=settings.mcp_circuit_open_seconds,
        ),
    )


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value else None


def stage_routes(models: ModelsConfig, settings: Settings) -> dict[Stage, ModelRoute]:
    """config/models.yaml's model and fallbacks per stage, with the settings' overrides: the
    planner's apply to plan, lead and cite, the executor's to execute."""
    routes = {Stage(name): stage.route for name, stage in models.stages.items()}
    overrides = (
        (
            (Stage.PLAN, Stage.LEAD, Stage.CITE),
            settings.planner_model,
            settings.planner_fallbacks,
        ),
        ((Stage.EXECUTE,), settings.executor_model, settings.executor_fallbacks),
    )
    for stages, model, fallbacks in overrides:
        for stage in stages:
            route = routes[stage]
            routes[stage] = ModelRoute(
                model or route.primary, _model_ids(fallbacks) or route.fallbacks, route.max_tokens
            )
    return routes


def _model_ids(text: str | None) -> tuple[str, ...]:
    """Comma-separated model ids, blanks dropped."""
    return tuple(part.strip() for part in (text or "").split(",") if part.strip())


def _persistence(session: Any, settings: Settings) -> tuple[Repositories, BlobStore, Queue]:
    """In-memory records, files and queue, or DynamoDB, S3 and SQS in AWS mode. The AWS clients
    keep the SDK's default retries: one throttle or reset must not fail a request."""
    if settings.backend != "aws":
        return Repositories.in_memory(), MemoryBlobStore(), InProcessQueue()
    if not settings.sqs_queue_url:
        raise ValueError("AWS mode requires CONTEXTFORGE_SQS_QUEUE_URL.")
    config = Config(connect_timeout=5)
    return (
        dynamo_repositories(session.client("dynamodb", config=config), settings.dynamodb_table),
        S3Blobs(session.client("s3", config=config), settings.s3_bucket),
        SqsQueue(
            session.client("sqs", config=config),
            settings.sqs_queue_url,
            visibility_timeout_seconds=settings.request_deadline_seconds + 60,
        ),
    )


def build_checkpointer(settings: Settings) -> tuple[BaseCheckpointSaver[Any], Callable[[], None]]:
    """The graph checkpointer and what closes it. With ``checkpoint_store`` "dynamodb", DynamoDB
    with checkpoints over 350 KB offloaded to S3 under ``checkpoints/``, so a worker on any
    machine resumes a request another started; reads are strongly consistent, so a resume right
    after a crash sees every write. Otherwise the local SQLite file, which only a process on the
    same disk can resume."""
    if settings.checkpoint_store == "dynamodb":
        session = aws_session(settings)
        _require_table(session, settings.checkpoint_table)
        saver = DynamoDBSaver(
            table_name=settings.checkpoint_table,
            session=session,
            boto_config=Config(connect_timeout=5),
            ttl_seconds=settings.checkpoint_ttl_days * 86_400,
            s3_offload_config={"bucket_name": settings.s3_bucket, "key_prefix": "checkpoints"},
            consistent_read=True,
        )
        return saver, lambda: None
    settings.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(settings.checkpoint_path, check_same_thread=False)
    return SqliteSaver(connection), connection.close


def _require_table(session: Any, table: str) -> None:
    """``ValueError`` at startup when the checkpoint table is missing, rather than every request
    failing at its first checkpoint write."""
    try:
        session.client("dynamodb").describe_table(TableName=table)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        raise ValueError(
            f"Checkpoint table {table} not found: run scripts/create_checkpoint_table.py."
        ) from exc


def research_model_client(settings: Settings, models: ModelsConfig) -> GeminiModel:
    """The research stages' model client: Gemini, with each stage's reasoning effort.
    ``ValueError`` at startup when no key is set, rather than every request failing on its first
    call."""
    if settings.gemini_api_key is None:
        raise ValueError("Set CONTEXTFORGE_GEMINI_API_KEY: every research stage runs on Gemini.")
    efforts = {Stage(name): stage.effort for name, stage in models.stages.items()}
    return gemini_model(settings, settings.gemini_api_key, efforts)


def gemini_model(
    settings: Settings, api_key: SecretStr, efforts: Mapping[Stage, str]
) -> GeminiModel:
    """Gemini with one read timeout for every stage: the planner's, as plan, lead, report and
    the judge think at length and a call that times out falls back to the next model. Every
    client shares the process's pacer."""
    http = httpx.Client(timeout=httpx.Timeout(settings.planner_timeout_seconds, connect=5))
    return GeminiModel(
        http,
        api_key,
        base_url=settings.gemini_base_url,
        pacer=gemini_pacer(settings.gemini_min_interval_seconds),
        efforts=efforts,
    )


def judge_model_client(settings: Settings, reasoning_effort: str | None = None) -> GeminiModel:
    """The offline judge's model client. ``ValueError`` without a Gemini key."""
    if settings.gemini_api_key is None:
        raise ValueError("Set CONTEXTFORGE_GEMINI_API_KEY: the judge runs on Gemini.")
    efforts = {Stage.JUDGE: reasoning_effort} if reasoning_effort else {}
    return gemini_model(settings, settings.gemini_api_key, efforts)


@cache
def gemini_pacer(min_interval: float) -> RequestPacer:
    """One pacer per process, so every Gemini client built (the worker's, and the judge's:
    calibration builds one per model) shares the free tier's request rate. It spaces call
    starts across parallel researchers; it does not wait for a call to finish."""
    return RequestPacer(min_interval)


def _tracer(settings: Settings, prices: PriceTable) -> RequestTracer:
    """The LangSmith tracer when CONTEXTFORGE_MODEL_TRACING is on and a key is set; otherwise
    one that traces nothing."""
    if not settings.model_tracing:
        return RequestTracer()
    if settings.langsmith_api_key is None:
        logger.warning("CONTEXTFORGE_MODEL_TRACING is on but LANGSMITH_API_KEY is not set.")
        return RequestTracer()
    content = settings.trace_content
    client = langsmith_client(
        settings.langsmith_api_key.get_secret_value(), include_content=content
    )
    return RequestTracer(client, settings.langsmith_project, include_content=content, prices=prices)
