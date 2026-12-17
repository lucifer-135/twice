"""Remembers finished requests in memory, which a new environment does not have."""

import json
import os

import boto3
from tw04_seen_cache import seen

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        if request["request_id"] in seen:
            continue
        seen.add(request["request_id"])
        dynamodb.update_item(
            TableName=os.environ["STOCK_TABLE"],
            Key={"depot_id": {"S": request["depot_id"]}},
            UpdateExpression="ADD blankets :change",
            ExpressionAttributeValues={":change": {"N": str(-request["quantity"])}},
        )
