"""botocore failures: the AWS error code the storage adapters (DynamoDB, S3, SQS) read.

The AWS error code is read only from a ``ClientError``. botocore's transport errors (a read
timeout, a closed connection) carry no service response.
"""

from botocore.exceptions import ClientError  # type: ignore[import-untyped]


def error_code(exc: BaseException) -> str:
    """The AWS error code of a ``ClientError``; empty for any other exception.

    A ``BotoCoreError`` (a read timeout, a closed connection) carries no service response, so
    an adapter catches ``ClientError`` only and lets those propagate as themselves.
    """
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", ""))
    return ""
