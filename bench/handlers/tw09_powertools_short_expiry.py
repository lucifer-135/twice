"""Forgets a finished request after 30 seconds, before SQS can deliver it again."""

import json
import os

import boto3
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)

dynamodb = boto3.client("dynamodb")
config = IdempotencyConfig(
    event_key_jmespath="powertools_json(body).request_id",
    expires_after_seconds=30,
)
store = DynamoDBPersistenceLayer(table_name=os.environ["IDEMPOTENCY_TABLE"])


def handler(event, context):
    config.register_lambda_context(context)
    for record in event["Records"]:
        dispatch(record=record)


@idempotent_function(
    data_keyword_argument="record", config=config, persistence_store=store
)
def dispatch(record):
    request = json.loads(record["body"])
    dynamodb.update_item(
        TableName=os.environ["STOCK_TABLE"],
        Key={"depot_id": {"S": request["depot_id"]}},
        UpdateExpression="ADD blankets :change",
        ExpressionAttributeValues={":change": {"N": str(-request["quantity"])}},
    )
