"""Lets Powertools guard a write that may also run again after a crash."""

import json
import os

import boto3
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)

dynamodb = boto3.client("dynamodb")
config = IdempotencyConfig(event_key_jmespath="powertools_json(body).request_id")
store = DynamoDBPersistenceLayer(table_name=os.environ["IDEMPOTENCY_TABLE"])


def handler(event, context):
    config.register_lambda_context(context)
    for record in event["Records"]:
        save_request(record=record)


@idempotent_function(
    data_keyword_argument="record", config=config, persistence_store=store
)
def save_request(record):
    request = json.loads(record["body"])
    dynamodb.put_item(
        TableName=os.environ["REQUESTS_TABLE"],
        Item={
            "request_id": {"S": request["request_id"]},
            "status": {"S": "received"},
        },
    )
