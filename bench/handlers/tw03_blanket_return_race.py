"""Reads whether the request is done, and writes later without checking again."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        if not is_done(request):
            return_blankets(request)


def is_done(request):
    saved = dynamodb.get_item(
        TableName=os.environ["REQUESTS_TABLE"],
        Key={"request_id": {"S": request["request_id"]}},
    )
    return "Item" in saved


def return_blankets(request):
    mark_done = {
        "TableName": os.environ["REQUESTS_TABLE"],
        "Item": {"request_id": {"S": request["request_id"]}, "status": {"S": "done"}},
    }
    add_blankets = {
        "TableName": os.environ["STOCK_TABLE"],
        "Key": {"depot_id": {"S": request["depot_id"]}},
        "UpdateExpression": "ADD blankets :change",
        "ExpressionAttributeValues": {":change": {"N": str(request["quantity"])}},
    }
    dynamodb.transact_write_items(
        TransactItems=[{"Put": mark_done}, {"Update": add_blankets}]
    )
