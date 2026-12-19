"""The HTTP API of the blanket app.

It never changes the count of a depot. A claim or a cancel becomes a message, and
worker/claims.py does the work. Nothing that a visitor types is stored: depots,
shelters and badges come from fixed lists, and any other value is refused.
"""

import json
import os
import re
import secrets
import string
import time

import boto3

# This client takes and returns plain Python values.
dynamodb = boto3.resource("dynamodb").meta.client
sqs = boto3.client("sqs")

DEPOTS = {"depot-1": 120, "depot-2": 80, "depot-3": 40}
SHELTERS = ("shelter-1", "shelter-2", "shelter-3")
BADGES = ("badge-1", "badge-2", "badge-3", "badge-4")
BLANKETS_PER_CLAIM = 40
DRIVE_SECONDS = 24 * 60 * 60
# Each look at a drive reads all its requests. The blankets last for 6 claims, so
# this leaves room for many that are cancelled or find an empty depot.
REQUESTS_PER_DRIVE = 200
# As crypto.randomUUID() makes them in the browser.
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Refused(Exception):
    """A request that the API does not accept."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def handler(event, context):
    path = event.get("pathParameters") or {}
    try:
        status, answer = ROUTES[event["routeKey"]](path, event.get("body"))
    except Refused as refusal:
        status, answer = refusal.status, {"error": str(refusal)}
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        # DynamoDB returns each number as a Decimal. Here they are all whole.
        "body": json.dumps(answer, default=int),
    }


def create_drive(path, body):
    """Give a visitor a drive of their own. Whoever knows its ID can use it."""
    letters = string.ascii_lowercase + string.digits
    drive_id = "".join(secrets.choice(letters) for _ in range(10))
    expires_at = int(time.time()) + DRIVE_SECONDS
    depots = [
        {
            "drive_id": drive_id,
            "depot_id": depot_id,
            "blankets": blankets,
            "start": blankets,
            "expires_at": expires_at,
        }
        for depot_id, blankets in DEPOTS.items()
    ]
    dynamodb.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": os.environ["STOCK_TABLE"], "Item": depot}}
            for depot in depots
        ]
    )
    return 201, describe_drive(drive_id, depots, requests=[])


def get_drive(path, body):
    drive_id = path["drive_id"]
    drive = read_drive(drive_id)
    if not all(depot["count_check"]["matches"] for depot in drive["depots"]):
        # A claim can land between the two queries. A real mistake is still there.
        drive = read_drive(drive_id)
    return 200, drive


def claim_blankets(path, body):
    drive_id = path["drive_id"]
    request = parse_claim(body)
    [depot, *_] = read_depots(drive_id)
    refuse_when_full(drive_id, REQUESTS_PER_DRIVE)
    return send(
        "claim",
        drive_id,
        depot["expires_at"],
        **request,
        blankets=BLANKETS_PER_CLAIM,
    )


def cancel_claim(path, body):
    """Ask for a cancel. What goes back is read from the stored request, not sent."""
    drive_id, request_id = path["drive_id"], path["request_id"]
    if not UUID.fullmatch(request_id):
        raise Refused(400, "request_id must be a UUID")
    [depot, *_] = read_depots(drive_id)
    # A cancel that comes before its claim is stored as well. The higher limit lets a
    # visitor cancel what was claimed before the drive was full.
    refuse_when_full(drive_id, 2 * REQUESTS_PER_DRIVE)
    return send("cancel", drive_id, depot["expires_at"], request_id=request_id)


ROUTES = {
    "POST /api/drives": create_drive,
    "GET /api/drives/{drive_id}": get_drive,
    "POST /api/drives/{drive_id}/claims": claim_blankets,
    "POST /api/drives/{drive_id}/claims/{request_id}/cancel": cancel_claim,
}


def parse_claim(body):
    try:
        request = json.loads(body or "")
    except ValueError as error:
        raise Refused(400, "the body must be JSON") from error

    allowed = {"depot_id": DEPOTS, "shelter_id": SHELTERS, "badge": BADGES}
    fields = {"request_id", *allowed}
    if not isinstance(request, dict) or request.keys() != fields:
        raise Refused(400, f"the body must have the fields {', '.join(sorted(fields))}")
    for name, value in request.items():
        if not isinstance(value, str):
            raise Refused(400, f"{name} must be a text")
        if name in allowed and value not in allowed[name]:
            raise Refused(400, f"{name} must be one of {', '.join(allowed[name])}")
    if not UUID.fullmatch(request["request_id"]):
        raise Refused(400, "request_id must be a UUID")
    return request


def send(kind, drive_id, expires_at, request_id, **fields):
    message = {
        "kind": kind,
        "drive_id": drive_id,
        "request_id": request_id,
        "expires_at": expires_at,
        **fields,
    }
    sqs.send_message(
        QueueUrl=os.environ["QUEUE_URL"], MessageBody=json.dumps(message, default=int)
    )
    return 202, {"request_id": request_id}


def read_drive(drive_id):
    depots = read_depots(drive_id)
    requests = query_all(os.environ["REQUESTS_TABLE"], drive_id)
    return describe_drive(drive_id, depots, requests)


def read_depots(drive_id):
    depots = query_all(os.environ["STOCK_TABLE"], drive_id)
    # DynamoDB can take days to delete what has expired.
    if not depots or depots[0]["expires_at"] <= time.time():
        raise Refused(404, "there is no such drive, or it is over")
    return depots


def refuse_when_full(drive_id, limit):
    """Refuse a request beyond the limit. Those still in the queue do not count."""
    answer = dynamodb.query(
        TableName=os.environ["REQUESTS_TABLE"],
        KeyConditionExpression="drive_id = :drive_id",
        ExpressionAttributeValues={":drive_id": drive_id},
        Select="COUNT",
        Limit=limit,
    )
    if answer["Count"] >= limit:
        raise Refused(409, "this drive is full; start a new one")


def query_all(table, drive_id):
    """Read every item of a drive, with all writes that ended before this call."""
    pages = dynamodb.get_paginator("query").paginate(
        TableName=table,
        KeyConditionExpression="drive_id = :drive_id",
        ExpressionAttributeValues={":drive_id": drive_id},
        ConsistentRead=True,
    )
    return [item for page in pages for item in page["Items"]]


def describe_drive(drive_id, depots, requests):
    return {
        "drive_id": drive_id,
        "expires_at": depots[0]["expires_at"],
        "depots": [
            {
                "depot_id": depot["depot_id"],
                "blankets": depot["blankets"],
                "count_check": check_count(depot, requests),
            }
            for depot in depots
        ],
        "requests": [
            {
                name: value
                for name, value in request.items()
                if name not in ("drive_id", "expires_at")
            }
            for request in requests
        ],
    }


def check_count(depot, requests):
    """Add up the claims that stand, and compare them with what is on the shelf."""
    claimed = sum(
        request["blankets"]
        for request in requests
        if request["status"] == "claimed" and request["depot_id"] == depot["depot_id"]
    )
    return {
        "start": depot["start"],
        "claimed": claimed,
        "on_shelf": depot["blankets"],
        "matches": depot["start"] - claimed == depot["blankets"],
    }
