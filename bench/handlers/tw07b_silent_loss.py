"""Hides the failure of one request, so Lambda deletes its message as a success."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        try:
            dispatch_once(json.loads(record["body"]))
        except Exception as error:
            print(f"Skipped {record['messageId']}: {error}")
    return {"batchItemFailures": []}


def dispatch_once(request):
    mark_done = {
        "TableName": os.environ["REQUESTS_TABLE"],
        "Item": {"request_id": {"S": request["request_id"]}, "status": {"S": "done"}},
        "ConditionExpression": "attribute_not_exists(request_id)",
    }
    take_blankets = {
        "TableName": os.environ["STOCK_TABLE"],
        "Key": {"depot_id": {"S": request["depot_id"]}},
        "UpdateExpression": "ADD blankets :change",
        "ExpressionAttributeValues": {":change": {"N": str(-request["quantity"])}},
    }
    try:
        dynamodb.transact_write_items(
            TransactItems=[{"Put": mark_done}, {"Update": take_blankets}]
        )
    except dynamodb.exceptions.TransactionCanceledException as error:
        # The reasons follow the order of TransactItems.
        mark_done_reason = error.response["CancellationReasons"][0]["Code"]
        if mark_done_reason != "ConditionalCheckFailed":
            raise
