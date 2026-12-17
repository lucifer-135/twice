"""The blanket depot that every bench case starts from."""

import os

import boto3

TABLE_KEYS = {
    "Stock": "depot_id",
    "Requests": "request_id",
    "Dedup": "id",
    "IdempotencyTable": "id",
}


def create_resources():
    dynamodb = boto3.client("dynamodb")
    for table, key in TABLE_KEYS.items():
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    for depot in ("d-1", "d-2"):
        dynamodb.put_item(
            TableName="Stock", Item={"depot_id": {"S": depot}, "blankets": {"N": "80"}}
        )
    topic = boto3.client("sns").create_topic(Name="drive-events")

    os.environ["STOCK_TABLE"] = "Stock"
    os.environ["REQUESTS_TABLE"] = "Requests"
    os.environ["DEDUP_TABLE"] = "Dedup"
    os.environ["IDEMPOTENCY_TABLE"] = "IdempotencyTable"
    os.environ["TOPIC_ARN"] = topic["TopicArn"]
