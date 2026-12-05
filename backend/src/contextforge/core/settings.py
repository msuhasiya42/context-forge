"""Validated local settings. Credentials use provider environment/default chains."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CONTEXTFORGE_", env_file=".env", extra="ignore", protected_namespaces=()
    )
    # "aws": records in DynamoDB, files in S3, work on SQS (the default, so connections and
    # chats survive a restart); "memory": everything in process, lost on restart (tests).
    backend: Literal["memory", "aws"] = "aws"
    # "gemini": real models, every stage on Google Gemini; "scripted": no model (tests, offline).
    model_backend: Literal["gemini", "scripted"] = "gemini"
    aws_region: str = "ap-southeast-2"
    aws_profile: str | None = None
    dynamodb_table: str = "contextforge"
    s3_bucket: str = "contextforge-441186132531-apse2"
    sqs_queue_url: str | None = None
    # Graph checkpoints: the local SQLite file by default; "dynamodb" (large ones offloaded to
    # S3) lets any worker resume a request another worker started, and needs the
    # checkpoint table to exist.
    checkpoint_store: Literal["sqlite", "dynamodb"] = "sqlite"
    checkpoint_path: Path = Path(".data/checkpoints.sqlite")
    checkpoint_table: str = "contextforge-checkpoints"
    # Checkpoints are only needed while a request can still resume; DynamoDB TTL and an S3
    # lifecycle rule on ``checkpoints/`` remove them after this many days.
    checkpoint_ttl_days: int = Field(default=7, ge=1, le=365)
    # The model per stage and the price table; the eval harness points this at a config's file.
    models_config_path: Path = Path("config/models.yaml")
    integrations_config_path: Path = Path("config/integrations.yaml")
    token_key: SecretStr | None = None
    gdrive_client_id: SecretStr | None = None
    gdrive_client_secret: SecretStr | None = None
    oauth_redirect_url: str = "http://localhost:8000/integrations/oauth/callback"
    integrations_page_url: str = "http://localhost:5173/integrations"

    backend_log_path: Path = Path("backend.log")
    dev_user_id: str = "local-user"
    dev_token: SecretStr | None = None
    cors_origins: list[str] = ["http://localhost:5173"]
    search_provider: Literal["duckduckgo", "serper", "tavily"] = "duckduckgo"
    serper_api_key: SecretStr | None = Field(default=None, validation_alias="SERPER_API_KEY")
    # Tavily search, and Tavily Extract as the fallback reader for pages our own fetch cannot read.
    tavily_api_key: SecretStr | None = Field(default=None, validation_alias="TAVILY_API_KEY")
    # Google Gemini (OpenAI-compatible API) for every gemini-* model in config/models.yaml: all
    # research stages since F17, and the offline judge. The worker refuses to start without it
    # while a research stage routes to Gemini. The free tier allows a few requests a minute, so
    # call starts are spaced at least the interval apart across the process.
    gemini_api_key: SecretStr | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_min_interval_seconds: float = Field(default=4.5, ge=0)
    # Overrides of the config/models.yaml stage models: the planner's for plan and cite, the
    # executor's for execute (compress keeps its own). Fallbacks are comma-separated model ids
    # that replace the stage's fallbacks; empty or unset keeps config/models.yaml's.
    planner_model: str | None = None
    executor_model: str | None = None
    planner_fallbacks: str | None = None
    executor_fallbacks: str | None = None
    # Read timeout of every Gemini call: plan, lead, report and the judge think at length, and a
    # call that times out falls back to the stage's next model.
    planner_timeout_seconds: int = Field(default=120, ge=1, le=300)
    model_retries: int = Field(default=1, ge=0, le=2)
    request_max_usd: float = Field(default=1.0, gt=0)
    call_reserve_usd: float = Field(default=0.10, gt=0)
    request_deadline_seconds: int = Field(default=900, ge=1, le=1800)
    # Wall clock per research task, retries included. Past it the researcher may only return
    # what it has found, and a failed attempt is not retried.
    task_deadline_seconds: int = Field(default=120, ge=10, le=900)
    # Connected-app (MCP) read calls: waits before each retry of a transient failure, plus up
    # to jitter_fraction of each at random; JSON in the environment, e.g. [5, 15, 30].
    mcp_retry_delays_seconds: tuple[float, ...] = (5.0, 15.0, 30.0)
    mcp_retry_jitter_fraction: float = Field(default=0.4, ge=0, le=1)
    # Transient failures in a row that open an app's circuit, and how long it stays open.
    mcp_circuit_failure_threshold: int = Field(default=4, ge=1, le=20)
    mcp_circuit_open_seconds: float = Field(default=60.0, ge=1, le=600)
    search_max_results: int = Field(default=5, ge=1, le=10)
    web_timeout_seconds: int = Field(default=15, ge=1, le=60)
    web_max_bytes: int = Field(default=1_000_000, ge=1024)
    web_max_chars: int = Field(default=12_000, ge=100)
    # The most bytes read from one connected-app (MCP) response. A model call holds about 40k
    # tokens and sees 12k characters of one result, so 2 MB of text is already far more than a
    # task can read; anything larger is refused rather than held in memory and stored.
    connector_max_bytes: int = Field(default=2_000_000, ge=1024)
    # Our own switch, not LANGSMITH_TRACING: exporting that turns on the LangSmith SDK's global
    # auto-tracing, which would send LangGraph's full state (requests, pages) to LangSmith.
    model_tracing: bool = False
    # Developer machines only: put prompts and model and tool outputs on trace runs.
    trace_content: bool = False
    langsmith_api_key: SecretStr | None = Field(default=None, validation_alias="LANGSMITH_API_KEY")
    langsmith_project: str = Field(default="contextforge", validation_alias="LANGSMITH_PROJECT")
    # Store each ModelCall's exact prompt and answer as JSON in the blob store, for the Deep Dive
    # (GET .../model-calls/{id}/transcript). They hold user data and fetched page text: turn this
    # off for a shared deployment. Known secret values are redacted from them either way.
    record_transcripts: bool = True
    verify_web_claims: bool = True
    research_reports: bool = True
    web_tool_calls_per_task: int = Field(default=12, ge=1, le=50)
    # How many tool calls of one model turn run at the same time (searches, page reads, app
    # reads). Each researcher has its own pool, so the request-wide peak is this times the
    # researchers running at once; 1 runs them one after another.
    tool_calls_in_parallel: int = Field(default=4, ge=1, le=16)
    run_worker: bool = True
    sse_poll_seconds: float = Field(default=1, gt=0)
