import pytest
from conftest import BENCH
from runs import clean, run

from twice.effects import Snapshot
from twice.recorder import CallRecord
from twice.runner import RunResult

# The oracle is written by hand after these tests. Until it exists, they are skipped.
oracle = pytest.importorskip("twice.oracle", exc_type=ModuleNotFoundError)

DEPOT_1 = '{"depot_id": "d-1"}'
NO_MASK = oracle.Mask(paths=set())

UPDATE_STOCK = {
    "TableName": "Stock",
    "Key": {"depot_id": {"S": "d-1"}},
    "UpdateExpression": "ADD blankets :change",
    "ExpressionAttributeValues": {":change": {"N": "-40"}},
}


def write(operation="UpdateItem", params=UPDATE_STOCK, **outcome):
    outcome = {"applied": True} | outcome
    return CallRecord(
        "i1", 1, "dynamodb", operation, params, "app.py", 1, False, **outcome
    )


def result(blankets, *calls, dlq=()):
    """A run that left this many blankets in depot d-1 after these calls."""
    item = {"depot_id": "d-1", "blankets": blankets}
    return RunResult(
        schedule_id="s",
        calls=list(calls),
        snapshot=Snapshot(tables={"Stock": {DEPOT_1: item}}),
        invocations=[],
        dlq=list(dlq),
        deleted=[],
        warnings=[],
        unmodeled=[],
    )


def mask_of(cfg):
    return oracle.compute_mask(clean(cfg), clean(cfg, days_later=1))


def judge_against_clean(cfg, faulted):
    return oracle.judge(clean(cfg), faulted, mask_of(cfg), overrides={})


def test_mask_ignores_time_and_uuid_fields(project):
    cfg = project("""
import time
import uuid
import boto3

def handler(event, context):
    boto3.client("dynamodb").put_item(
        TableName="Log",
        Item={
            "id": {"S": "a"},
            "processed_at": {"N": str(time.time())},
            "request_id": {"S": str(uuid.uuid4())},
            "quantity": {"N": "40"},
        },
    )
""")
    first, second = clean(cfg), clean(cfg, days_later=1)

    mask = oracle.compute_mask(first, second)

    assert mask.paths == {
        'dynamodb:Log|{"id": "a"}|processed_at',
        'dynamodb:Log|{"id": "a"}|request_id',
    }
    assert mask.multiset_tables == set()
    assert oracle.judge(first, second, mask, overrides={}) == []


def test_full_overwrite_put_is_not_a_violation(bench_config):
    cfg = bench_config("control_overwrite")

    assert judge_against_clean(cfg, run(cfg, "duplicate")) == []


def test_update_add_twice_is_duplicated(blanket_dispatch):
    faulted = run(blanket_dispatch, "crash_after", call=1)

    assert judge_against_clean(blanket_dispatch, faulted) == [
        oracle.Violation("dynamodb:Stock", DEPOT_1, "DUPLICATED", False, 1, 2)
    ]


def test_update_add_twice_with_table_resource(project):
    cfg = project(
        """
import json
import boto3

stock = boto3.resource("dynamodb").Table("Stock")

def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        stock.update_item(
            Key={"depot_id": request["depot_id"]},
            UpdateExpression="ADD blankets :change",
            ExpressionAttributeValues={":change": -request["quantity"]},
        )
""",
        setup_file=BENCH / "setup_depot.py",
    )

    assert judge_against_clean(cfg, run(cfg, "crash_after", call=1)) == [
        oracle.Violation("dynamodb:Stock", DEPOT_1, "DUPLICATED", False, 1, 2)
    ]


def test_outbound_count_duplicated(project):
    cfg = project(
        """
import os
import boto3

def handler(event, context):
    boto3.client("sns").publish(TopicArn=os.environ["TOPIC_ARN"], Message="van")
""",
        setup_file=BENCH / "setup_depot.py",
    )

    assert judge_against_clean(cfg, run(cfg, "crash_at_end")) == [
        oracle.Violation("sns:drive-events", None, "DUPLICATED", False, 1, 2)
    ]


def test_lost_to_dlq_from_constructed_results():
    violations = oracle.judge(
        result(40, write()), result(80, dlq=["m1"]), NO_MASK, overrides={}
    )

    assert violations == [
        oracle.Violation("dynamodb:Stock", DEPOT_1, "LOST", True, 1, 0)
    ]


def test_uuid_keyed_items_compared_as_multiset(project):
    cfg = project("""
import uuid
import boto3

def handler(event, context):
    boto3.client("dynamodb").put_item(
        TableName="Log",
        Item={"id": {"S": str(uuid.uuid4())}, "quantity": {"N": "40"}},
    )
""")

    assert mask_of(cfg).multiset_tables == {"dynamodb:Log"}
    [violation] = judge_against_clean(cfg, run(cfg, "duplicate"))
    assert (violation.resource, violation.verdict) == ("dynamodb:Log", "DUPLICATED")
    assert (violation.clean_count, violation.faulted_count) == (1, 2)
    assert judge_against_clean(cfg, clean(cfg)) == []


def test_cancelled_transaction_is_not_counted():
    cancelled = write(
        "TransactWriteItems",
        {"TransactItems": [{"Update": UPDATE_STOCK}]},
        applied=False,
        error="TransactionCanceledException",
    )

    [violation] = oracle.judge(
        result(40, write()), result(0, cancelled, write()), NO_MASK, overrides={}
    )

    assert violation.verdict == "DIVERGED"
    assert (violation.clean_count, violation.faulted_count) == (1, 1)


def test_each_item_of_an_applied_transaction_is_counted():
    applied = write("TransactWriteItems", {"TransactItems": [{"Update": UPDATE_STOCK}]})

    [violation] = oracle.judge(
        result(40, applied), result(0, applied, applied), NO_MASK, overrides={}
    )

    assert violation == oracle.Violation(
        "dynamodb:Stock", DEPOT_1, "DUPLICATED", False, 1, 2
    )


def test_unprocessed_items_are_not_counted():
    put = {"PutRequest": {"Item": {"depot_id": {"S": "d-1"}, "blankets": {"N": "0"}}}}
    request = {"RequestItems": {"Stock": [put]}}
    refused = write("BatchWriteItem", request, unprocessed_items={"Stock": [put]})
    accepted = write("BatchWriteItem", request)

    [violation] = oracle.judge(
        result(40, accepted), result(0, refused, accepted), NO_MASK, overrides={}
    )

    assert (violation.clean_count, violation.faulted_count) == (1, 1)


def test_must_happen_flags_only_lost():
    overrides = {"dynamodb:Stock": "must-happen"}
    reference = result(40, write())

    assert oracle.judge(reference, result(0, write(), write()), NO_MASK, overrides) == []
    [violation] = oracle.judge(reference, result(80), NO_MASK, overrides)
    assert violation.verdict == "LOST"


def test_may_duplicate_is_ignored():
    overrides = {"dynamodb:Stock": "may-duplicate"}
    reference = result(40, write())

    assert oracle.judge(reference, result(0, write(), write()), NO_MASK, overrides) == []
    assert oracle.judge(reference, result(80), NO_MASK, overrides) == []


def test_same_count_different_state_is_diverged():
    assert oracle.judge(
        result(40, write()), result(30, write()), NO_MASK, overrides={}
    ) == [oracle.Violation("dynamodb:Stock", DEPOT_1, "DIVERGED", False, 1, 1)]


def test_zero_blankets_left_is_a_value():
    """A duplicated dispatch leaves exactly 0, which must not read as missing."""
    [violation] = oracle.judge(
        result(40, write()), result(0, write(), write()), NO_MASK, overrides={}
    )

    assert violation.verdict == "DUPLICATED"
