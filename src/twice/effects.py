"""Says what each AWS call does, and photographs the state that calls leave."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto

import boto3
from boto3.dynamodb.conditions import AttributeBase, ConditionBase
from boto3.dynamodb.types import Binary, TypeDeserializer
from botocore.client import BaseClient

from twice.recorder import CallRecord


class EffectClass(Enum):
    READ = auto()
    STATE_WRITE = auto()
    OUTBOUND = auto()
    OBSERVABILITY = auto()
    OTHER = auto()


READ_PREFIXES = (
    "BatchGet",
    "Describe",
    "Get",
    "Head",
    "List",
    "Query",
    "Scan",
    "TransactGet",
)

EFFECTS = {
    ("dynamodb", "PutItem"): EffectClass.STATE_WRITE,
    ("dynamodb", "UpdateItem"): EffectClass.STATE_WRITE,
    ("dynamodb", "DeleteItem"): EffectClass.STATE_WRITE,
    ("dynamodb", "TransactWriteItems"): EffectClass.STATE_WRITE,
    ("dynamodb", "BatchWriteItem"): EffectClass.STATE_WRITE,
    ("s3", "PutObject"): EffectClass.STATE_WRITE,
    ("s3", "DeleteObject"): EffectClass.STATE_WRITE,
    ("sns", "Publish"): EffectClass.OUTBOUND,
    ("sqs", "SendMessage"): EffectClass.OUTBOUND,
    ("sqs", "SendMessageBatch"): EffectClass.OUTBOUND,
    ("ses", "SendEmail"): EffectClass.OUTBOUND,
    ("sesv2", "SendEmail"): EffectClass.OUTBOUND,
    ("events", "PutEvents"): EffectClass.OUTBOUND,
    ("stepfunctions", "StartExecution"): EffectClass.OUTBOUND,
    ("lambda", "Invoke"): EffectClass.OUTBOUND,
    ("cloudwatch", "PutMetricData"): EffectClass.OBSERVABILITY,
    ("logs", "CreateLogGroup"): EffectClass.OBSERVABILITY,
    ("logs", "CreateLogStream"): EffectClass.OBSERVABILITY,
    ("logs", "PutLogEvents"): EffectClass.OBSERVABILITY,
}

# The parameter that names what a call acts on. DynamoDB calls on several tables
# and EventBridge entries are read separately.
TARGET_PARAMETERS = {
    "dynamodb": ("TableName",),
    "s3": ("Bucket",),
    "sns": ("TopicArn", "TargetArn"),
    "sqs": ("QueueUrl",),
    "ses": ("Source",),
    "sesv2": ("FromEmailAddress",),
    "stepfunctions": ("stateMachineArn",),
    "lambda": ("FunctionName",),
    "cloudwatch": ("Namespace",),
    "logs": ("logGroupName",),
}

DYNAMODB_TYPE_NAMES = {"S", "N", "B", "SS", "NS", "BS", "M", "L", "NULL", "BOOL"}
ATTRIBUTE_MAPS = {"Item", "Key", "ExpressionAttributeValues", "ExclusiveStartKey"}


def classify_call(service: str, operation: str) -> EffectClass:
    if operation.startswith(READ_PREFIXES):
        return EffectClass.READ
    return EFFECTS.get((service, operation), EffectClass.OTHER)


def resource_of(call: CallRecord) -> str:
    """Name what a call acts on, such as "dynamodb:Stock"."""
    return f"{call.service}:{'+'.join(_targets(call)) or call.operation}"


def call_label(call: CallRecord) -> str:
    """Describe a call in plain words for the report."""
    targets = _targets(call)
    verb = {
        EffectClass.READ: "reads",
        EffectClass.STATE_WRITE: "writes to",
        EffectClass.OUTBOUND: "sends to",
        EffectClass.OBSERVABILITY: "reports to",
    }.get(classify_call(call.service, call.operation))
    if not targets or not verb:
        return f"calls {call.service} {call.operation}"

    *others, last = targets
    names = f"{', '.join(others)} and {last}" if others else last
    together = " together" if others and "TransactItems" in call.params else ""
    return f"{verb} {names}{together}"


def _targets(call: CallRecord) -> list[str]:
    params = call.params
    if "TransactItems" in params:
        names = [part["TableName"] for part in _transaction_parts(params)]
    elif call.service == "dynamodb" and "RequestItems" in params:
        names = list(params["RequestItems"])
    elif call.service == "events" and "Entries" in params:
        names = [entry.get("EventBusName", "default") for entry in params["Entries"]]
    else:
        candidates = TARGET_PARAMETERS.get(call.service, ())
        names = [params[name] for name in candidates if name in params]
    return list(dict.fromkeys(_last_segment(name) for name in names))


def _last_segment(name: str) -> str:
    """Shorten an ARN or a queue URL to the name at its end."""
    if name.startswith(("arn:", "https://", "http://")):
        return re.split("[:/]", name)[-1]
    return name


def _transaction_parts(params: dict) -> list[dict]:
    """Return the Put, Update, Delete or ConditionCheck inside each item."""
    return [part for item in params["TransactItems"] for part in item.values()]


def plain_params(call: CallRecord) -> dict:
    """Return the call's parameters with DynamoDB values as plain Python values.

    A client sends typed values, such as {"S": "r-1001"}. A `Table` resource is
    recorded before boto3 converts its plain values. Both come out the same here.
    """
    if call.service != "dynamodb":
        return call.params
    return _plain_tree(call.params)


def _plain_tree(value: object) -> object:
    if isinstance(value, dict):
        return {
            name: _plain_attributes(item)
            if name in ATTRIBUTE_MAPS
            else _plain_tree(item)
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [_plain_tree(item) for item in value]
    return value


def _plain_attributes(attributes: dict) -> dict:
    if all(_is_typed(value) for value in attributes.values()):
        deserialize = TypeDeserializer().deserialize
        attributes = {name: deserialize(value) for name, value in attributes.items()}
    return {name: _plain_value(value) for name, value in attributes.items()}


def _is_typed(value: object) -> bool:
    return (
        isinstance(value, dict)
        and len(value) == 1
        and not DYNAMODB_TYPE_NAMES.isdisjoint(value)
    )


def _plain_value(value: object) -> object:
    """Turn boto3's own types into ones that compare and print simply."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, Binary):
        return value.value
    if isinstance(value, dict):
        return {name: _plain_value(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_plain_value(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(_plain_value(item) for item in value)
    return value


def state_writes(call: CallRecord) -> list[tuple[str, dict | str]]:
    """List what a call changed: each resource, with an item, its key or an object key.

    Writes that did not take effect are left out: a condition that failed, a
    cancelled transaction, and batch items that DynamoDB refused.
    """
    if (
        not call.applied
        or classify_call(call.service, call.operation) is not EffectClass.STATE_WRITE
    ):
        return []
    if call.service == "s3":
        return [(resource_of(call), call.params["Key"])]
    return [
        (f"dynamodb:{_last_segment(table)}", write.get("Item") or write["Key"])
        for table, write in _dynamodb_writes(call)
    ]


def _dynamodb_writes(call: CallRecord) -> list[tuple[str, dict]]:
    params = plain_params(call)
    if call.operation == "TransactWriteItems":
        return [
            (part["TableName"], part)
            for item in params["TransactItems"]
            for kind, part in item.items()
            if kind != "ConditionCheck"
        ]
    if call.operation == "BatchWriteItem":
        refused = _plain_tree(call.unprocessed_items)
        return [
            (table, write)
            for table, requests in params["RequestItems"].items()
            for request in requests
            if request not in refused.get(table, [])
            for write in request.values()
        ]
    return [(params["TableName"], params)]


def outbound_effects(call: CallRecord) -> list[tuple[str, dict]]:
    """List every message that a call sent, as a resource with the message's fields."""
    if (
        not call.applied
        or classify_call(call.service, call.operation) is not EffectClass.OUTBOUND
    ):
        return []
    if call.operation == "PutEvents":
        return [
            (
                f"events:{_last_segment(entry.get('EventBusName', 'default'))}",
                _without(entry, "EventBusName"),
            )
            for entry in call.params["Entries"]
        ]
    if call.operation == "SendMessageBatch":
        # An entry's Id only serves to match it with its own result.
        return [
            (resource_of(call), _without(entry, "Id"))
            for entry in call.params["Entries"]
        ]
    message = _without(call.params, *TARGET_PARAMETERS[call.service])
    return [(resource_of(call), message)]


def _without(fields: dict, *names: str) -> dict:
    return {name: value for name, value in fields.items() if name not in names}


def has_not_exists_condition(call: CallRecord, key_attribute: str) -> bool:
    """Say whether a write only succeeds when its item does not exist yet."""
    if "TransactItems" in call.params:
        conditional_writes = _transaction_parts(call.params)
    else:
        conditional_writes = [call.params]
    return any(
        key_attribute in _attributes_that_must_not_exist(write)
        for write in conditional_writes
    )


def _attributes_that_must_not_exist(write: dict) -> set[str]:
    condition = write.get("ConditionExpression", "")
    if isinstance(condition, ConditionBase):
        return _not_exists_names(condition)
    names = re.findall(r"attribute_not_exists\s*\(\s*([^\s)]+)\s*\)", condition)
    placeholders = write.get("ExpressionAttributeNames", {})
    return {placeholders.get(name, name) for name in names}


def _not_exists_names(condition: ConditionBase) -> set[str]:
    expression = condition.get_expression()
    if expression["operator"] == "attribute_not_exists":
        return {
            value.name
            for value in expression["values"]
            if isinstance(value, AttributeBase)
        }
    return {
        name
        for part in expression["values"]
        if isinstance(part, ConditionBase)
        for name in _not_exists_names(part)
    }


def item_key(item: dict, key_names: Iterable[str]) -> str:
    """Write the key of an item as text, in the form that snapshots use."""
    return json.dumps({name: item[name] for name in key_names}, sort_keys=True)


@dataclass
class Snapshot:
    """Everything in the mocked account.

    `tables` maps a table and an item key, as JSON, to the item. `buckets` maps a
    bucket and an object key to the object's ETag, which changes with its content.
    """

    tables: dict[str, dict[str, dict]] = field(default_factory=dict)
    buckets: dict[str, dict[str, str]] = field(default_factory=dict)


def take_snapshot() -> Snapshot:
    """Read every table and bucket in the default Region of the active mock."""
    return Snapshot(read_tables(), _read_buckets())


def read_tables() -> dict[str, dict[str, dict]]:
    """Map each table and item key, as JSON, to the item with plain values."""
    client = boto3.client("dynamodb")
    tables = {}
    for names in client.get_paginator("list_tables").paginate():
        for table in names["TableNames"]:
            schema = client.describe_table(TableName=table)["Table"]["KeySchema"]
            tables[table] = index_items(scan_table(client, table), schema)
    return tables


def scan_table(client: BaseClient, table: str) -> list[dict]:
    """Return every item of a table, with the typed values that DynamoDB sends."""
    pages = client.get_paginator("scan").paginate(TableName=table, ConsistentRead=True)
    return [item for page in pages for item in page["Items"]]


def index_items(typed_items: list[dict], key_schema: list[dict]) -> dict[str, dict]:
    """Map the key of each item, as JSON, to the item with plain values."""
    key_names = [part["AttributeName"] for part in key_schema]
    items = [_plain_attributes(item) for item in typed_items]
    return {item_key(item, key_names): item for item in items}


def _read_buckets() -> dict[str, dict[str, str]]:
    client = boto3.client("s3")
    return {
        bucket["Name"]: {
            stored["Key"]: stored["ETag"]
            for page in client.get_paginator("list_objects_v2").paginate(
                Bucket=bucket["Name"]
            )
            for stored in page.get("Contents", [])
        }
        for bucket in client.list_buckets()["Buckets"]
    }
