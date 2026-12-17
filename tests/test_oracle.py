import pytest
from conftest import BENCH
from runs import clean, run

from twice import oracle
from twice.effects import Snapshot
from twice.recorder import CallRecord
from twice.runner import RunResult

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

    duplicated = result(0, write(), write())
    assert oracle.judge(reference, duplicated, NO_MASK, overrides) == []
    [violation] = oracle.judge(reference, result(80), NO_MASK, overrides)
    assert violation.verdict == "LOST"


def test_may_duplicate_is_ignored():
    overrides = {"dynamodb:Stock": "may-duplicate"}
    reference = result(40, write())

    duplicated = result(0, write(), write())
    assert oracle.judge(reference, duplicated, NO_MASK, overrides) == []
    assert oracle.judge(reference, result(80), NO_MASK, overrides) == []


def test_same_count_different_state_is_diverged():
    assert oracle.judge(
        result(40, write()), result(30, write()), NO_MASK, overrides={}
    ) == [oracle.Violation("dynamodb:Stock", DEPOT_1, "DIVERGED", False, 1, 1)]


def test_idempotency_table_may_differ():
    reference, faulted = result(40, write()), result(0, write(), write())

    assert (
        oracle.judge(
            reference,
            faulted,
            NO_MASK,
            overrides={},
            idempotency_tables={"dynamodb:Stock"},
        )
        == []
    )


def test_missing_item_is_lost_however_often_it_was_written():
    faulted = result(0, write(), write())
    del faulted.snapshot.tables["Stock"][DEPOT_1]

    [violation] = oracle.judge(result(40, write()), faulted, NO_MASK, overrides={})

    assert (violation.verdict, violation.faulted_count) == ("LOST", 2)


def test_second_entry_in_a_list_of_unstable_entries_is_duplicated(project):
    cfg = project("""
import time
import boto3

def handler(event, context):
    boto3.resource("dynamodb").Table("Log").update_item(
        Key={"id": "a"},
        UpdateExpression=(
            "SET history = list_append(if_not_exists(history, :none), :new)"
        ),
        ExpressionAttributeValues={":none": [], ":new": [{"at": int(time.time())}]},
    )
""")

    assert mask_of(cfg).paths == {'dynamodb:Log|{"id": "a"}|history.0.at'}
    assert judge_against_clean(cfg, run(cfg, "duplicate")) == [
        oracle.Violation("dynamodb:Log", '{"id": "a"}', "DUPLICATED", False, 1, 2)
    ]


def test_changed_object_under_a_random_name_is_diverged_and_not_lost(writes_object):
    cfg = writes_object("str(uuid.uuid4())", "receive_count")

    assert judge_against_clean(cfg, run(cfg, "crash_before", call=1)) == [
        oracle.Violation("s3:receipts", None, "DIVERGED", False, 1, 1)
    ]


def test_zero_blankets_left_is_a_value():
    """A duplicated dispatch leaves exactly 0, which must not read as missing."""
    [violation] = oracle.judge(
        result(40, write()), result(0, write(), write()), NO_MASK, overrides={}
    )

    assert violation.verdict == "DUPLICATED"


def test_item_that_the_faulted_run_failed_to_delete_is_lost(project):
    cfg = project("""
import boto3

client = boto3.client("dynamodb")
KEY = {"id": {"S": "a"}}

def handler(event, context):
    client.put_item(TableName="Log", Item=KEY)
    client.delete_item(TableName="Log", Key=KEY)
""", max_receive_count=1)

    assert judge_against_clean(cfg, run(cfg, "crash_before", call=2)) == [
        oracle.Violation("dynamodb:Log", '{"id": "a"}', "LOST", True, 2, 1)
    ]


def test_unstable_value_inside_a_map_hides_only_itself(project):
    cfg = project("""
import time
import boto3

def handler(event, context):
    boto3.resource("dynamodb").Table("Log").update_item(
        Key={"id": "a"},
        UpdateExpression="SET detail = :detail ADD quantity :one",
        ExpressionAttributeValues={
            ":detail": {"at": int(time.time()), "depot": "d-1"}, ":one": 1
        },
    )
""")

    assert mask_of(cfg).paths == {'dynamodb:Log|{"id": "a"}|detail.at'}
    [violation] = judge_against_clean(cfg, run(cfg, "duplicate"))
    assert violation.verdict == "DUPLICATED"


def test_unstable_value_beside_a_random_key_is_ignored(project):
    cfg = project("""
import time
import uuid
import boto3

def handler(event, context):
    boto3.client("dynamodb").put_item(
        TableName="Log",
        Item={"id": {"S": str(uuid.uuid4())}, "at": {"N": str(time.time())}},
    )
""")

    assert judge_against_clean(cfg, run(cfg, "crash_before", call=1)) == []


CREATE_BUCKET = """
import boto3

def create_resources():
    boto3.client("s3").create_bucket(
        Bucket="receipts",
        CreateBucketConfiguration={"LocationConstraint": "ap-south-1"},
    )
"""

WRITE_OBJECT = """
import time
import uuid
import boto3

def handler(event, context):
    receive_count = event["Records"][0]["attributes"]["ApproximateReceiveCount"]
    boto3.client("s3").put_object(Bucket="receipts", Key=KEY, Body=BODY)
"""


@pytest.fixture
def writes_object(project):
    def build(key, body):
        cfg = project(WRITE_OBJECT.replace("KEY", key).replace("BODY", body))
        cfg.setup_file.write_text(CREATE_BUCKET, encoding="utf-8")
        return cfg

    return build


@pytest.mark.parametrize(
    ("key", "body", "expected"),
    [
        ('"r-1001"', 'b"same"', []),
        ('"r-1001"', "str(time.time())", []),
        ("str(uuid.uuid4())", 'b"same"', [("s3:receipts", None, "DUPLICATED", 1, 2)]),
    ],
)
def test_objects_in_a_bucket(writes_object, key, body, expected):
    cfg = writes_object(key, body)

    violations = judge_against_clean(cfg, run(cfg, "duplicate"))

    assert [
        (seen.resource, seen.key, seen.verdict, seen.clean_count, seen.faulted_count)
        for seen in violations
    ] == expected


def sent(*messages, applied=True):
    return [
        CallRecord(
            "i1", 1, "sns", "Publish",
            {"TopicArn": "arn:aws:sns:ap-south-1:123456789012:drive-events",
             "Message": message},
            "app.py", 1, False, applied=applied,
        )
        for message in messages
    ]


def judge_messages(clean_messages, faulted_calls, dlq=()):
    violations = oracle.judge(
        result(40, *sent(*clean_messages)),
        result(40, *faulted_calls, dlq=dlq),
        NO_MASK,
        overrides={},
    )
    assert all(found.resource == "sns:drive-events" for found in violations)
    return [
        (found.verdict, found.clean_count, found.faulted_count, found.dlq)
        for found in violations
    ]


def test_one_message_repeated_and_another_lost_are_two_violations():
    """Both runs send two messages, so a count of the topic alone sees nothing."""
    assert judge_messages(["m1", "m2"], sent("m1", "m1"), dlq=["m2"]) == [
        ("DUPLICATED", 1, 2, False),
        ("LOST", 1, 0, True),
    ]


def test_second_message_with_another_text_is_duplicated():
    assert judge_messages(["40 left"], sent("40 left", "0 left")) == [
        ("DUPLICATED", 1, 2, False)
    ]


def test_message_with_another_text_is_diverged_and_not_lost():
    assert judge_messages(["40 left"], sent("0 left")) == [("DIVERGED", 1, 1, False)]


def test_refused_message_is_not_counted():
    faulted = [*sent("van", applied=False), *sent("van")]

    assert judge_messages(["van"], faulted) == []


def test_unstable_field_inside_a_json_message_is_ignored(project):
    cfg = project(
        """
import json
import os
import time
import boto3

def handler(event, context):
    boto3.client("sns").publish(
        TopicArn=os.environ["TOPIC_ARN"],
        Message=json.dumps({"at": time.time(), "depot": "d-1"}),
    )
""",
        setup_file=BENCH / "setup_depot.py",
    )

    assert mask_of(cfg).paths == {"sns:drive-events|payload|Message.at"}
    assert judge_against_clean(cfg, run(cfg, "crash_before", call=1)) == []
