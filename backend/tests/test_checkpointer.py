"""Which graph checkpointer the app runs on: DynamoDB in AWS mode, local SQLite otherwise."""

import pytest
from botocore.exceptions import ClientError
from langgraph.checkpoint.sqlite import SqliteSaver

from contextforge.core.settings import Settings
from contextforge.infra import runtime


def test_memory_mode_checkpoints_to_the_local_sqlite_file(tmp_path) -> None:
    settings = Settings(_env_file=None, backend="memory", checkpoint_path=tmp_path / "c.sqlite")
    saver, close = runtime.build_checkpointer(settings)
    assert isinstance(saver, SqliteSaver) and (tmp_path / "c.sqlite").exists()
    close()


class _Session:
    def __init__(self, *, table_exists: bool) -> None:
        self.table_exists = table_exists

    def client(self, name: str) -> "_Session":
        return self

    def describe_table(self, TableName: str) -> dict:  # noqa: N803 (boto3's name)
        if not self.table_exists:
            error = {"Error": {"Code": "ResourceNotFoundException", "Message": "not found"}}
            raise ClientError(error, "DescribeTable")
        return {"Table": {"TableName": TableName}}


def test_the_dynamodb_store_checkpoints_to_dynamodb_with_s3_offload_and_ttl(monkeypatch) -> None:
    built: dict = {}
    monkeypatch.setattr(runtime, "DynamoDBSaver", lambda **kwargs: built.update(kwargs) or "saver")
    session = _Session(table_exists=True)
    monkeypatch.setattr(runtime, "aws_session", lambda settings: session)
    settings = Settings(
        _env_file=None,
        backend="aws",
        checkpoint_store="dynamodb",
        checkpoint_table="cf-checkpoints",
        s3_bucket="cf-bucket",
        checkpoint_ttl_days=3,
    )
    saver, _ = runtime.build_checkpointer(settings)
    assert saver == "saver"
    assert built["table_name"] == "cf-checkpoints" and built["session"] is session
    assert built["ttl_seconds"] == 3 * 86_400
    assert built["s3_offload_config"] == {"bucket_name": "cf-bucket", "key_prefix": "checkpoints"}
    # A resume right after a crash must read every write the dead worker made.
    assert built["consistent_read"] is True


def test_the_dynamodb_store_refuses_to_start_without_the_checkpoint_table(monkeypatch) -> None:
    monkeypatch.setattr(runtime, "aws_session", lambda settings: _Session(table_exists=False))
    with pytest.raises(ValueError, match="create_checkpoint_table"):
        runtime.build_checkpointer(
            Settings(_env_file=None, backend="aws", checkpoint_store="dynamodb")
        )
