"""Takes blankets out and marks the request as done in one transaction."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        dispatch_once(json.loads(record["body"]))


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
