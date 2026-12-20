"""Writes a summary that is the same after each delivery of the list."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request_list = json.loads(record["body"])
        for request in request_list["requests"]:
            add_request(request)
        dynamodb.put_item(
            TableName=os.environ["SUMMARIES_TABLE"],
            Item={
                "list_id": {"S": request_list["list_id"]},
                "requests": {"N": str(len(request_list["requests"]))},
            },
        )


def add_request(request):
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
        # An earlier delivery of the same list has stored it.
        pass
