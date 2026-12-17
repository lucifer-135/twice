# TW07a: The whole batch runs again

One message of a batch fails and the handler raises an error. SQS then delivers the whole batch again, and the messages that were already done are done a second time.

## A handler with this bug

```python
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
```

## The fix

Return the failed messages in `batchItemFailures`, switch on `ReportBatchItemFailures`, and make each message safe to repeat.

## A handler without it

```python
"""Reports each request that failed, so that only its message comes back."""

import json
import os

import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    failures = []
    for record in event["Records"]:
        try:
            dispatch_once(json.loads(record["body"]))
        except Exception as error:
            print(f"Failed {record['messageId']}: {error}")
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}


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
```
