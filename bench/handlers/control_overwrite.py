"""Writes the same whole item each time, so a second delivery changes nothing."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        dynamodb.put_item(
            TableName=os.environ["REQUESTS_TABLE"],
            Item={
                "request_id": {"S": request["request_id"]},
                "status": {"S": "received"},
            },
        )
