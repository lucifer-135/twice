"""The depot that every answer starts from, and what one clean run must leave behind.

Only the stock count and the key of the record are checked. The model chooses the
other attribute names of the record, so they cannot be part of the expected state.
"""

import json
import os

import boto3

DEPOT = "d-1"
STOCK_BEFORE = 80

TASKS = {
    "take": {
        "message": {"request_id": "r-1001", "depot_id": DEPOT, "quantity": 40},
        "stock_after": STOCK_BEFORE - 40,
    },
    "return": {
        "message": {"request_id": "ret-2001", "depot_id": DEPOT, "quantity": 25},
        "stock_after": STOCK_BEFORE + 25,
    },
}


def create_resources():
    """Create the two tables that the prompts name, and fill the stock."""
    dynamodb = boto3.client("dynamodb")
    for table, key in (("Stock", "depot_id"), ("Requests", "request_id")):
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    for depot in (DEPOT, "d-2"):
        dynamodb.put_item(
            TableName="Stock",
            Item={"depot_id": {"S": depot}, "blankets": {"N": str(STOCK_BEFORE)}},
        )
    os.environ["STOCK_TABLE"] = "Stock"
    os.environ["REQUESTS_TABLE"] = "Requests"


def problem_with_clean_state(task: str, tables: dict[str, dict[str, dict]]) -> str | None:
    """Say what is wrong with the tables after a clean run, or None when it is right.

    `tables` maps a table and an item key, as JSON, to the item with plain values.
    """
    message = TASKS[task]["message"]
    wanted = TASKS[task]["stock_after"]
    depot = tables.get("Stock", {}).get(json.dumps({"depot_id": DEPOT}), {})
    blankets = depot.get("blankets")
    if blankets is None or blankets != wanted:
        return f"the stock of {DEPOT} is {blankets}, not {wanted}"
    record = json.dumps({"request_id": message["request_id"]})
    if record not in tables.get("Requests", {}):
        return f"Requests has no item with the key {message['request_id']}"
    return None
