from decimal import Decimal
from pathlib import Path

import boto3
import pytest
from boto3.dynamodb.conditions import Attr

from twice.effects import (
    EffectClass,
    call_label,
    classify_call,
    has_not_exists_condition,
    outbound_effects,
    plain_params,
    resource_of,
    state_writes,
    take_snapshot,
)
from twice.events import SqsMessage, make_event, make_record
from twice.recorder import CallRecord, Recorder, set_current_invocation

REQUEST = '{"request_id": "r-1001", "depot_id": "d-1", "quantity": 40}'
TOPIC_ARN = "arn:aws:sns:ap-south-1:123456789012:drive-events"
PUT_REQUEST = {"Put": {"TableName": "Requests", "Item": {"request_id": {"S": "r-1001"}}}}
UPDATE_STOCK = {"Update": {"TableName": "Stock", "Key": {"depot_id": {"S": "d-1"}}}}


def call(service, operation, **params):
    return CallRecord("i1", 1, service, operation, params, "app.py", 1, False)


def record_calls(function):
    with Recorder(Path(__file__).parent, function, []) as recorder:
        set_current_invocation("i1")
        function()
    return recorder.calls


def deliver(handler, receive_count=1):
    message = SqsMessage("m1", "id-1", REQUEST)
    handler(make_event([make_record(message, receive_count, "arn:aws:sqs:::q")]), None)


@pytest.mark.parametrize(
    ("service", "operation", "expected"),
    [
        ("dynamodb", "GetItem", EffectClass.READ),
        ("dynamodb", "BatchGetItem", EffectClass.READ),
        ("dynamodb", "TransactGetItems", EffectClass.READ),
        ("s3", "HeadObject", EffectClass.READ),
        ("dynamodb", "UpdateItem", EffectClass.STATE_WRITE),
        ("dynamodb", "TransactWriteItems", EffectClass.STATE_WRITE),
        ("s3", "PutObject", EffectClass.STATE_WRITE),
        ("sns", "Publish", EffectClass.OUTBOUND),
        ("sqs", "SendMessage", EffectClass.OUTBOUND),
        ("sesv2", "SendEmail", EffectClass.OUTBOUND),
        ("cloudwatch", "PutMetricData", EffectClass.OBSERVABILITY),
        ("logs", "PutLogEvents", EffectClass.OBSERVABILITY),
        ("kms", "Decrypt", EffectClass.OTHER),
        ("sns", "SendEmail", EffectClass.OTHER),
    ],
)
def test_classify_call_examples(service, operation, expected):
    assert classify_call(service, operation) is expected


def test_resource_of_sns_uses_topic_name():
    publish = call("sns", "Publish", TopicArn=TOPIC_ARN, Message="van")

    assert resource_of(publish) == "sns:drive-events"


@pytest.mark.parametrize(
    ("made_call", "expected"),
    [
        (call("dynamodb", "PutItem", TableName="Stock"), "dynamodb:Stock"),
        (
            call(
                "sqs",
                "SendMessage",
                QueueUrl="https://sqs.ap-south-1.amazonaws.com/123456789012/vans",
            ),
            "sqs:vans",
        ),
        (call("s3", "PutObject", Bucket="receipts", Key="a/b"), "s3:receipts"),
        (call("cloudwatch", "PutMetricData", Namespace="Drive"), "cloudwatch:Drive"),
        (call("events", "PutEvents", Entries=[{"Source": "app"}]), "events:default"),
        (call("sts", "GetCallerIdentity"), "sts:GetCallerIdentity"),
        (
            call(
                "dynamodb",
                "TransactWriteItems",
                TransactItems=[PUT_REQUEST, UPDATE_STOCK],
            ),
            "dynamodb:Requests+Stock",
        ),
    ],
)
def test_resource_of_names_the_target(made_call, expected):
    assert resource_of(made_call) == expected


def test_plain_params_same_for_client_and_resource(depot):
    def put_both_ways():
        boto3.client("dynamodb").put_item(
            TableName="Requests",
            Item={
                "request_id": {"S": "r-1001"},
                "quantity": {"N": "40"},
                "weight": {"N": "1.5"},
                "depots": {"SS": ["d-2", "d-1"]},
                "address": {"M": {"floor": {"N": "2"}, "lift": {"BOOL": False}}},
                "photo": {"B": b"jpg"},
            },
        )
        boto3.resource("dynamodb").Table("Requests").put_item(
            Item={
                "request_id": "r-1001",
                "quantity": 40,
                "weight": Decimal("1.5"),
                "depots": {"d-1", "d-2"},
                "address": {"floor": 2, "lift": False},
                "photo": b"jpg",
            }
        )

    by_client, by_resource = record_calls(put_both_ways)

    assert plain_params(by_client) == plain_params(by_resource)
    item = plain_params(by_client)["Item"]
    assert item["quantity"] == 40
    assert isinstance(item["quantity"], int)
    assert item["weight"] == 1.5
    assert isinstance(item["weight"], float)
    assert item["depots"] == ["d-1", "d-2"]
    assert item["address"] == {"floor": 2, "lift": False}


def test_plain_params_reads_values_inside_a_transaction():
    transaction = call(
        "dynamodb", "TransactWriteItems", TransactItems=[PUT_REQUEST, UPDATE_STOCK]
    )

    put, update = plain_params(transaction)["TransactItems"]

    assert put["Put"]["Item"] == {"request_id": "r-1001"}
    assert update["Update"]["Key"] == {"depot_id": "d-1"}


def test_plain_params_keeps_plain_maps_that_only_look_typed():
    put = call("dynamodb", "PutItem", Item={"id": "a", "size": {"S": 1}})

    assert plain_params(put)["Item"] == {"id": "a", "size": {"S": 1}}


def test_plain_params_leaves_other_services_alone():
    publish = call("sns", "Publish", Item={"id": {"S": "a"}})

    assert plain_params(publish) == {"Item": {"id": {"S": "a"}}}


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"ConditionExpression": "attribute_not_exists(request_id)"}, True),
        (
            {
                "ConditionExpression": "attribute_not_exists( #id ) OR expires < :now",
                "ExpressionAttributeNames": {"#id": "request_id"},
            },
            True,
        ),
        ({"ConditionExpression": Attr("request_id").not_exists()}, True),
        (
            {
                "ConditionExpression": Attr("request_id").not_exists()
                | Attr("expires").lt(5)
            },
            True,
        ),
        (
            {
                "TransactItems": [
                    UPDATE_STOCK,
                    {
                        "Put": {
                            "ConditionExpression": "attribute_not_exists(request_id)"
                        }
                    },
                ]
            },
            True,
        ),
        ({"ConditionExpression": "attribute_not_exists(status)"}, False),
        ({"ConditionExpression": "attribute_exists(request_id)"}, False),
        ({"ConditionExpression": Attr("request_id").exists()}, False),
        ({}, False),
    ],
)
def test_not_exists_condition_found_in_both_styles(params, expected):
    put = call("dynamodb", "PutItem", **params)

    assert has_not_exists_condition(put, "request_id") is expected


@pytest.mark.parametrize(
    ("made_call", "expected"),
    [
        (call("dynamodb", "GetItem", TableName="Requests"), "reads Requests"),
        (call("dynamodb", "UpdateItem", TableName="Stock"), "writes to Stock"),
        (
            call(
                "dynamodb",
                "TransactWriteItems",
                TransactItems=[PUT_REQUEST, UPDATE_STOCK],
            ),
            "writes to Requests and Stock together",
        ),
        (call("sns", "Publish", TopicArn=TOPIC_ARN), "sends to drive-events"),
        (call("kms", "Decrypt"), "calls kms Decrypt"),
    ],
)
def test_call_label_examples(made_call, expected):
    assert call_label(made_call) == expected


def test_snapshot_after_depot_setup(depot):
    stock = take_snapshot().tables["Stock"]

    assert stock['{"depot_id": "d-1"}'] == {"depot_id": "d-1", "blankets": 80}
    assert isinstance(stock['{"depot_id": "d-1"}']["blankets"], int)
    assert stock['{"depot_id": "d-2"}']["blankets"] == 80


def test_snapshot_lists_empty_tables_and_bucket_objects(depot):
    s3 = boto3.client("s3")
    s3.create_bucket(
        Bucket="receipts",
        CreateBucketConfiguration={"LocationConstraint": "ap-south-1"},
    )
    s3.put_object(Bucket="receipts", Key="r-1001", Body=b"one")
    before = take_snapshot()
    s3.put_object(Bucket="receipts", Key="r-1001", Body=b"two")
    after = take_snapshot()

    assert before.tables["Requests"] == {}
    assert list(before.buckets["receipts"]) == ["r-1001"]
    assert before.buckets["receipts"] != after.buckets["receipts"]


def test_blanket_dispatch_clean_effects(load_bench_handler):
    handler = load_bench_handler("tw01_blanket_dispatch")

    [update] = record_calls(lambda: deliver(handler))

    assert classify_call(update.service, update.operation) is EffectClass.STATE_WRITE
    assert resource_of(update) == "dynamodb:Stock"
    assert take_snapshot().tables["Stock"]['{"depot_id": "d-1"}']["blankets"] == 40


def test_blanket_dispatch_takes_blankets_again_on_redelivery(load_bench_handler):
    handler = load_bench_handler("tw01_blanket_dispatch")

    deliver(handler)
    deliver(handler, receive_count=2)

    assert take_snapshot().tables["Stock"]['{"depot_id": "d-1"}']["blankets"] == 0


def test_fixed_dispatch_takes_blankets_once(load_bench_handler):
    handler = load_bench_handler("tw01_blanket_dispatch_fixed")

    deliver(handler)
    deliver(handler, receive_count=2)

    tables = take_snapshot().tables
    assert tables["Stock"]['{"depot_id": "d-1"}']["blankets"] == 40
    assert list(tables["Requests"].values()) == [
        {"request_id": "r-1001", "status": "done"}
    ]


def test_control_overwrite_leaves_the_same_state_on_redelivery(load_bench_handler):
    handler = load_bench_handler("control_overwrite")

    deliver(handler)
    after_one = take_snapshot()
    deliver(handler, receive_count=2)

    assert take_snapshot() == after_one
    assert list(after_one.tables["Requests"].values()) == [
        {"request_id": "r-1001", "status": "received"}
    ]


DEPOT_KEY = {"depot_id": {"S": "d-1"}}
ITEM_R1, ITEM_R2 = ({"request_id": {"S": ref}} for ref in ("r-1", "r-2"))


@pytest.mark.parametrize(
    ("made_call", "expected"),
    [
        (
            call("dynamodb", "UpdateItem", TableName="Stock", Key=DEPOT_KEY),
            [("dynamodb:Stock", {"depot_id": "d-1"})],
        ),
        (
            call(
                "dynamodb",
                "TransactWriteItems",
                TransactItems=[
                    {"Put": {"TableName": "Requests", "Item": ITEM_R1}},
                    {"ConditionCheck": {"TableName": "Depots", "Key": DEPOT_KEY}},
                    {"Update": {"TableName": "Stock", "Key": DEPOT_KEY}},
                ],
            ),
            [
                ("dynamodb:Requests", {"request_id": "r-1"}),
                ("dynamodb:Stock", {"depot_id": "d-1"}),
            ],
        ),
        (
            call("s3", "PutObject", Bucket="receipts", Key="r-1.txt", Body=b"x"),
            [("s3:receipts", "r-1.txt")],
        ),
        (call("sns", "Publish", TopicArn=TOPIC_ARN, Message="van"), []),
    ],
)
def test_state_writes_names_each_written_item(made_call, expected):
    made_call.applied = True

    assert state_writes(made_call) == expected


def test_state_writes_leaves_out_what_did_not_take_effect():
    refused = call("dynamodb", "UpdateItem", TableName="Stock", Key=DEPOT_KEY)
    batch = call(
        "dynamodb",
        "BatchWriteItem",
        RequestItems={
            "Requests": [
                {"PutRequest": {"Item": ITEM_R1}},
                {"DeleteRequest": {"Key": ITEM_R2}},
            ]
        },
    )
    batch.applied = True
    batch.unprocessed_items = {"Requests": [{"PutRequest": {"Item": ITEM_R1}}]}

    assert state_writes(refused) == []
    assert state_writes(batch) == [("dynamodb:Requests", {"request_id": "r-2"})]


QUEUE_URL = "https://sqs.ap-south-1.amazonaws.com/123456789012/notices"


@pytest.mark.parametrize(
    ("made_call", "expected"),
    [
        (
            call("sns", "Publish", TopicArn=TOPIC_ARN, Message="van"),
            [("sns:drive-events", {"Message": "van"})],
        ),
        (
            call("sqs", "SendMessage", QueueUrl=QUEUE_URL, MessageBody="a"),
            [("sqs:notices", {"MessageBody": "a"})],
        ),
        (
            call(
                "sqs",
                "SendMessageBatch",
                QueueUrl=QUEUE_URL,
                Entries=[
                    {"Id": "0", "MessageBody": "a"},
                    {"Id": "1", "MessageBody": "b"},
                ],
            ),
            [
                ("sqs:notices", {"MessageBody": "a"}),
                ("sqs:notices", {"MessageBody": "b"}),
            ],
        ),
        (
            call(
                "events",
                "PutEvents",
                Entries=[
                    {"Detail": "{}"},
                    {"Detail": "{}", "EventBusName": "drive"},
                ],
            ),
            [("events:default", {"Detail": "{}"}), ("events:drive", {"Detail": "{}"})],
        ),
        (call("dynamodb", "UpdateItem", TableName="Stock", Key=DEPOT_KEY), []),
    ],
)
def test_outbound_effects_names_each_sent_message(made_call, expected):
    made_call.applied = True

    assert outbound_effects(made_call) == expected


def test_outbound_effects_leaves_out_a_failed_call():
    failed = call("sns", "Publish", TopicArn=TOPIC_ARN, Message="van")

    assert outbound_effects(failed) == []
