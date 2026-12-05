"""Create the DynamoDB table the graph checkpointer writes to, with TTL on; safe to re-run.

Usage (from backend/): uv run python scripts/create_checkpoint_table.py

The table holds LangGraph's own items (``CHECKPOINT_<thread>`` and ``WRITES_<thread>#...``
partitions); application code never reads it. Checkpoints over 350 KB go to the app bucket
under ``checkpoints/``, which the saver gives a lifecycle rule on first use.
"""

from contextforge.core.settings import Settings
from contextforge.infra.runtime import aws_session


def main() -> None:
    settings = Settings()
    dynamodb = aws_session(settings).client("dynamodb")
    table = settings.checkpoint_table
    if table in dynamodb.list_tables()["TableNames"]:
        print(f"{table} exists")
    else:
        dynamodb.create_table(
            TableName=table,
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
        )
        dynamodb.get_waiter("table_exists").wait(TableName=table)
        print(f"{table} created")
    ttl = dynamodb.describe_time_to_live(TableName=table)["TimeToLiveDescription"]
    if ttl["TimeToLiveStatus"] in ("ENABLED", "ENABLING"):
        print(f"TTL on attribute {ttl.get('AttributeName')}")
    else:
        dynamodb.update_time_to_live(
            TableName=table, TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"}
        )
        print("TTL enabled on attribute ttl")


if __name__ == "__main__":
    main()
