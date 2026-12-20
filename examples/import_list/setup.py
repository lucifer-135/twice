"""Empty tables for the requests and for the summaries of the imports."""

import os

import boto3


def create_resources():
    dynamodb = boto3.client("dynamodb")
    for table, key in {"Requests": "request_id", "Summaries": "list_id"}.items():
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    os.environ["REQUESTS_TABLE"] = "Requests"
    os.environ["SUMMARIES_TABLE"] = "Summaries"
