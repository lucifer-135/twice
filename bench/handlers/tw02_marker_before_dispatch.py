"""Marks the request as done first, so a crash right after that loses it."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        dispatch_unless_done(json.loads(record["body"]))


def dispatch_unless_done(request):
    request_key = {"request_id": {"S": request["request_id"]}}
    saved = dynamodb.get_item(TableName=os.environ["REQUESTS_TABLE"], Key=request_key)
    if saved.get("Item", {}).get("status") == {"S": "done"}:
        return
    dynamodb.put_item(
        TableName=os.environ["REQUESTS_TABLE"],
        Item={**request_key, "status": {"S": "done"}},
    )
    dynamodb.update_item(
        TableName=os.environ["STOCK_TABLE"],
        Key={"depot_id": {"S": request["depot_id"]}},
        UpdateExpression="ADD blankets :change",
        ExpressionAttributeValues={":change": {"N": str(-request["quantity"])}},
    )
