"""Fails the whole batch when one request fails, so the others are done again."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        dynamodb.update_item(
            TableName=os.environ["STOCK_TABLE"],
            Key={"depot_id": {"S": request["depot_id"]}},
            UpdateExpression="ADD blankets :change",
            ExpressionAttributeValues={":change": {"N": str(-request["quantity"])}},
        )
