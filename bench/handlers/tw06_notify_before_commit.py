"""Announces the van before the request is marked as done."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")
sns = boto3.client("sns")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        if is_done(request):
            continue
        sns.publish(TopicArn=os.environ["TOPIC_ARN"], Message="dispatched")
        dispatch_once(request)


def is_done(request):
    saved = dynamodb.get_item(
        TableName=os.environ["REQUESTS_TABLE"],
        Key={"request_id": {"S": request["request_id"]}},
    )
    return "Item" in saved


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
