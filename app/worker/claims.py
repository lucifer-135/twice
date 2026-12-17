"""Takes blankets out of a depot for a volunteer, and puts them back after a cancel.

SQS can deliver a message twice, and in another order than it was sent. So no step
trusts what an earlier one read: each write checks for itself whether it still holds.
"""

import json
import os
import random
import time

import boto3

# This client takes and returns plain Python values.
dynamodb = boto3.resource("dynamodb").meta.client

TRIES = 3
REQUEST_FIELDS = (
    "drive_id",
    "request_id",
    "depot_id",
    "shelter_id",
    "badge",
    "blankets",
    "expires_at",
)


def handler(event, context):
    actions = {"claim": claim, "cancel": cancel}
    for record in event["Records"]:
        message = json.loads(record["body"])
        actions[message["kind"]](message)


def claim(message):
    request = {name: message[name] for name in REQUEST_FIELDS}
    request_exists, stock_is_short = write_together(
        store_new(request, "claimed"), take_blankets(request)
    )
    if stock_is_short and not request_exists:
        # If the request exists by now, another delivery has given the answer.
        write_together(store_new(request, "refused"))


def cancel(message):
    key = {name: message[name] for name in ("drive_id", "request_id")}
    for _ in range(TRIES):
        request = read_request(key)
        if request:
            if request["status"] == "claimed":
                # If a check fails, another delivery was faster or the drive is over.
                write_together(mark_cancelled(key), put_back_blankets(request))
            return
        # The claim may still be on its way. This record will stop it.
        record = key | {"expires_at": message["expires_at"]}
        [claim_came_first] = write_together(store_new(record, "cancelled"))
        if not claim_came_first:
            return
    raise RuntimeError(f"request {key['request_id']} kept changing during a cancel")


def read_request(key):
    answer = dynamodb.get_item(
        TableName=os.environ["REQUESTS_TABLE"], Key=key, ConsistentRead=True
    )
    return answer.get("Item")


def write_together(*writes):
    """Do all the writes or none, and say for each one whether its check failed.

    Two transactions on one depot can get in each other's way. Trying again here takes
    a moment; leaving it to SQS would take a whole visibility timeout.
    """
    for tries_left in reversed(range(TRIES)):
        try:
            dynamodb.transact_write_items(TransactItems=list(writes))
            return [False] * len(writes)
        except dynamodb.exceptions.TransactionCanceledException as error:
            # One reason for each write, in the same order.
            reasons = error.response["CancellationReasons"]
            codes = [reason["Code"] for reason in reasons]
            if set(codes) <= {"None", "ConditionalCheckFailed"}:
                return [code == "ConditionalCheckFailed" for code in codes]
            if "TransactionConflict" not in codes or not tries_left:
                raise
            time.sleep(random.uniform(0.05, 0.2))


def store_new(request, status):
    return {
        "Put": {
            "TableName": os.environ["REQUESTS_TABLE"],
            "Item": request | {"status": status},
            "ConditionExpression": "attribute_not_exists(request_id)",
        }
    }


def mark_cancelled(key):
    return {
        "Update": {
            "TableName": os.environ["REQUESTS_TABLE"],
            "Key": key,
            "UpdateExpression": "SET #status = :cancelled",
            "ConditionExpression": "#status = :claimed",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":cancelled": "cancelled",
                ":claimed": "claimed",
            },
        }
    }


def take_blankets(request):
    return {
        "Update": {
            "TableName": os.environ["STOCK_TABLE"],
            "Key": depot_key(request),
            "UpdateExpression": "SET blankets = blankets - :number",
            "ConditionExpression": "blankets >= :number",
            "ExpressionAttributeValues": {":number": request["blankets"]},
        }
    }


def put_back_blankets(request):
    """Put back what the stored request took, whatever the cancel message says."""
    return {
        "Update": {
            "TableName": os.environ["STOCK_TABLE"],
            "Key": depot_key(request),
            "UpdateExpression": "SET blankets = blankets + :number",
            # DynamoDB deletes the depots of a drive that is over.
            "ConditionExpression": "attribute_exists(depot_id)",
            "ExpressionAttributeValues": {":number": request["blankets"]},
        }
    }


def depot_key(request):
    return {name: request[name] for name in ("drive_id", "depot_id")}
