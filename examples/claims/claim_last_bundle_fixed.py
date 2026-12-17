"""Checks in the write itself whether the depot still has enough blankets."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        if count_blankets(request["depot_id"]) >= request["quantity"]:
            claim(request)


def count_blankets(depot_id):
    stock = dynamodb.get_item(
        TableName=os.environ["STOCK_TABLE"], Key={"depot_id": {"S": depot_id}}
    )
    return int(stock["Item"]["blankets"]["N"])


def claim(request):
    mark_done = {
        "TableName": os.environ["REQUESTS_TABLE"],
        "Item": {"request_id": {"S": request["request_id"]}, "status": {"S": "done"}},
        "ConditionExpression": "attribute_not_exists(request_id)",
    }
    take_blankets = {
        "TableName": os.environ["STOCK_TABLE"],
        "Key": {"depot_id": {"S": request["depot_id"]}},
        "UpdateExpression": "ADD blankets :change",
        "ConditionExpression": "blankets >= :needed",
        "ExpressionAttributeValues": {
            ":change": {"N": str(-request["quantity"])},
            ":needed": {"N": str(request["quantity"])},
        },
    }
    try:
        dynamodb.transact_write_items(
            TransactItems=[{"Put": mark_done}, {"Update": take_blankets}]
        )
    except dynamodb.exceptions.TransactionCanceledException as error:
        if "ConditionalCheckFailed" not in codes_of(error):
            raise
        # An earlier delivery has done it, or another volunteer was faster.


def codes_of(error):
    return [reason["Code"] for reason in error.response["CancellationReasons"]]
