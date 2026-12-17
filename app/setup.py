"""Builds the tables of the blanket app for a test or a run of Twice.

The names and the keys of the tables are those of template.yaml.
"""

import os

import boto3

DRIVE_ID = "abcdefghij"
EXPIRES_AT = 1_797_645_600
BLANKETS = {"depot-1": 120, "depot-2": 80, "depot-3": 40}
TABLE_SORT_KEYS = {"AppStock": "depot_id", "AppRequests": "request_id"}


def create_drive():
    """Set up a new drive, as POST /api/drives does."""
    _create_tables()
    for depot_id, blankets in BLANKETS.items():
        _put_stock(depot_id, blankets)


def create_drive_with_empty_depot():
    create_drive()
    _put_stock("depot-3", 0)


def create_drive_with_claim():
    """Set up a drive where request r-3001 has taken the last bundle."""
    create_drive_with_empty_depot()
    boto3.client("dynamodb").put_item(
        TableName="AppRequests",
        Item={
            "drive_id": {"S": DRIVE_ID},
            "request_id": {"S": "r-3001"},
            "depot_id": {"S": "depot-3"},
            "shelter_id": {"S": "shelter-1"},
            "badge": {"S": "badge-1"},
            "blankets": {"N": "40"},
            "status": {"S": "claimed"},
            "expires_at": {"N": str(EXPIRES_AT)},
        },
    )


def _create_tables():
    dynamodb = boto3.client("dynamodb")
    for table, sort_key in TABLE_SORT_KEYS.items():
        dynamodb.create_table(
            TableName=table,
            KeySchema=[
                {"AttributeName": "drive_id", "KeyType": "HASH"},
                {"AttributeName": sort_key, "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": name, "AttributeType": "S"}
                for name in ("drive_id", sort_key)
            ],
            BillingMode="PAY_PER_REQUEST",
        )
    os.environ["STOCK_TABLE"] = "AppStock"
    os.environ["REQUESTS_TABLE"] = "AppRequests"


def _put_stock(depot_id, blankets):
    boto3.client("dynamodb").put_item(
        TableName="AppStock",
        Item={
            "drive_id": {"S": DRIVE_ID},
            "depot_id": {"S": depot_id},
            "blankets": {"N": str(blankets)},
            "start": {"N": str(BLANKETS[depot_id])},
            "expires_at": {"N": str(EXPIRES_AT)},
        },
    )
