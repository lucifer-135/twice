"""One depot with a last bundle of 40 blankets."""

import os

import boto3


def create_resources():
    dynamodb = boto3.client("dynamodb")
    for table, key in {"Stock": "depot_id", "Requests": "request_id"}.items():
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    dynamodb.put_item(
        TableName="Stock", Item={"depot_id": {"S": "d-1"}, "blankets": {"N": "40"}}
    )
    os.environ["STOCK_TABLE"] = "Stock"
    os.environ["REQUESTS_TABLE"] = "Requests"
