import pytest
from conftest import BENCH
from runs import clean

from twice.contracts import Contract, contract_for, detect_idempotency_tables
from twice.effects import EffectClass

POWERTOOLS_HANDLER = """
import boto3
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer, IdempotencyConfig, idempotent_function,
)

config = IdempotencyConfig()
store = DynamoDBPersistenceLayer(table_name="IdempotencyTable")

@idempotent_function(
    data_keyword_argument="record", persistence_store=store, config=config
)
def process(record):
    boto3.client("dynamodb").put_item(
        TableName="Requests",
        Item={
            "request_id": {"S": "r-1001"},
            "status": {"S": "open"},
            "expiration": {"N": "1"},
        },
    )

def handler(event, context):
    config.register_lambda_context(context)
    process(record=event["Records"][0]["body"])
"""


@pytest.mark.parametrize(
    ("resource", "effect", "overrides", "expected"),
    [
        ("dynamodb:Stock", EffectClass.STATE_WRITE, {}, Contract.EXACTLY_ONCE),
        ("sns:drive-events", EffectClass.OUTBOUND, {}, Contract.EXACTLY_ONCE),
        ("cloudwatch:Drive", EffectClass.OBSERVABILITY, {}, Contract.MAY_DUPLICATE),
        (
            "dynamodb:IdempotencyTable",
            EffectClass.STATE_WRITE,
            {"dynamodb:IdempotencyTable": "may-duplicate"},
            Contract.MAY_DUPLICATE,
        ),
        (
            "cloudwatch:Drive",
            EffectClass.OBSERVABILITY,
            {"cloudwatch:*": "must-happen"},
            Contract.MUST_HAPPEN,
        ),
        (
            "dynamodb:AuditLog",
            EffectClass.STATE_WRITE,
            {"dynamodb:*": "may-duplicate", "dynamodb:AuditLog": "must-happen"},
            Contract.MUST_HAPPEN,
        ),
    ],
)
def test_defaults_and_override(resource, effect, overrides, expected):
    assert contract_for(resource, effect, overrides) is expected


def test_idempotency_table_may_duplicate_unless_overridden():
    table = "dynamodb:IdempotencyTable"

    def contract(overrides):
        return contract_for(table, EffectClass.STATE_WRITE, overrides, {table})

    assert contract({}) is Contract.MAY_DUPLICATE
    assert contract({table: "exactly-once"}) is Contract.EXACTLY_ONCE


def test_powertools_table_detected(project):
    """Requests has the same attributes, but the handler itself writes them."""
    cfg = project(POWERTOOLS_HANDLER, setup_file=BENCH / "setup_depot.py")

    run = clean(cfg)

    assert "Requests" in {call.params["TableName"] for call in run.calls}
    assert detect_idempotency_tables(run) == {"dynamodb:IdempotencyTable"}


def test_no_table_detected_without_powertools(blanket_dispatch):
    assert detect_idempotency_tables(clean(blanket_dispatch)) == set()
