"""Stores the blanket requests of a list, and a summary of the import."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request_list = json.loads(record["body"])
        added = sum(add_request(request) for request in request_list["requests"])
        dynamodb.put_item(
            TableName=os.environ["SUMMARIES_TABLE"],
            Item={
                "list_id": {"S": request_list["list_id"]},
                "added": {"N": str(added)},
            },
        )


def add_request(request):
    """Return whether the request is new."""
    try:
        dynamodb.put_item(
            TableName=os.environ["REQUESTS_TABLE"],
            Item={
                "request_id": {"S": request["request_id"]},
                "quantity": {"N": str(request["quantity"])},
            },
            ConditionExpression="attribute_not_exists(request_id)",
        )
    except dynamodb.exceptions.ConditionalCheckFailedException:
        return False
    return True
