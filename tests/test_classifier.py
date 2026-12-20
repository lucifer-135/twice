from dataclasses import replace

import pytest
from runs import BENCH, clean, find_schedule, run

from twice.classifier import (
    Finding,
    classify,
    consequence_sentence,
    group_findings,
)
from twice.effects import Snapshot
from twice.oracle import Mask, Violation, compute_mask, judge
from twice.recorder import CallRecord
from twice.runner import InvocationLog, RunResult
from twice.schedules import Schedule, Step

DEPOT_1 = '{"depot_id": "d-1"}'
DUPLICATED_STOCK = Violation("dynamodb:Stock", DEPOT_1, "DUPLICATED", False, 1, 2)
LOST_STOCK = Violation("dynamodb:Stock", DEPOT_1, "LOST", True, 1, 0)


def classify_run(cfg, kind, env="warm", call=None, counterpart_ok=False, markers=()):
    """Run a schedule, judge it, and classify its only violation."""
    reference, schedule = clean(cfg), find_schedule(cfg, kind, env, call)
    faulted = run(cfg, kind, env, call)
    mask = compute_mask(reference, clean(cfg, days_later=1))
    [violation] = judge(reference, faulted, mask, overrides={})
    return classify(
        violation, schedule, faulted, reference, cfg, counterpart_ok, set(markers)
    )


# Constructed runs, for behaviour whose bench cases come later.


def call(invocation, operation, params, **settings):
    values = {"file": "app.py", "line": 7, "via_powertools": False, "applied": True}
    return CallRecord(
        invocation, 1, "dynamodb", operation, params, **(values | settings)
    )


def update_stock(invocation, line=7):
    key = {"depot_id": {"S": "d-1"}}
    return call(
        invocation, "UpdateItem", {"TableName": "Stock", "Key": key}, line=line
    )


def read_request(invocation):
    key = {"request_id": {"S": "r-1001"}}
    return call(invocation, "GetItem", {"TableName": "Requests", "Key": key})


def mark_request(invocation, **settings):
    item = {"request_id": {"S": "r-1001"}}
    return call(
        invocation, "PutItem", {"TableName": "Requests", "Item": item} | settings
    )


def save_powertools_record(invocation, status, expiration):
    return call(
        invocation,
        "UpdateItem",
        {
            "TableName": "IdempotencyTable",
            "Key": {"id": {"S": "k"}},
            "UpdateExpression": "SET #expiry = :expiry, #status = :status",
            "ExpressionAttributeNames": {"#expiry": "expiration", "#status": "status"},
            "ExpressionAttributeValues": {
                ":expiry": {"N": str(expiration)},
                ":status": {"S": status},
            },
        },
        via_powertools=True,
    )


def result(*calls, invocations=(), dlq=()):
    return RunResult(
        schedule_id="s",
        calls=list(calls),
        snapshot=Snapshot(
            tables={
                "Stock": {DEPOT_1: {"depot_id": "d-1", "blankets": 40}},
                "Requests": {'{"request_id": "r-1001"}': {"request_id": "r-1001"}},
            }
        ),
        invocations=list(invocations),
        dlq=list(dlq),
        deleted=[],
        warnings=[],
        unmodeled=[],
        initial_snapshot=Snapshot(),
    )


def delivery(name, started_at, outcome="returned", exception_type=None):
    return InvocationLog(name, {"m1": 1}, started_at, outcome, exception_type, None)


def classify_constructed(
    cfg,
    violation,
    faulted,
    kind="crash_after",
    env="warm",
    counterpart_ok=False,
    reference=None,
):
    steps = [Step("fault", "i1", kind=kind, call=1)]
    schedule = Schedule(f"app-{kind}-{env}", "app", kind, env, [], steps)
    return classify(
        violation,
        schedule,
        faulted,
        reference or result(update_stock("i1")),
        cfg,
        counterpart_ok,
        markers={"dynamodb:IdempotencyTable"},
    )


@pytest.fixture
def depot_project(project):
    def write(source="def handler(event, context): pass", **settings):
        return project(source, setup_file=BENCH / "setup_depot.py", **settings)

    return write


def test_blanket_crash_is_tw01_with_count_sentence(blanket_dispatch):
    phrases = {"dynamodb:Stock": "{delta} blankets taken out"}
    cfg = replace(blanket_dispatch, phrases=phrases)

    assert classify_run(cfg, "crash_after", call=1) == Finding(
        id="tw01_blanket_dispatch-crash_after-warm-k1-v1",
        handler="tw01_blanket_dispatch",
        tw_id="TW01",
        secondary=[],
        verdict="DUPLICATED",
        resource="dynamodb:Stock",
        key=DEPOT_1,
        file="handlers/tw01_blanket_dispatch.py",
        line=14,
        sentence="40 blankets taken out twice",
        schedule_id="tw01_blanket_dispatch-crash_after-warm-k1",
    )


def test_plain_duplicate_is_tw01(blanket_dispatch):
    assert classify_run(blanket_dispatch, "duplicate").tw_id == "TW01"


def test_cold_duplicate_with_clean_warm_run_is_tw04(blanket_dispatch):
    finding = classify_run(
        blanket_dispatch, "duplicate", env="cold", counterpart_ok=True
    )

    assert (finding.tw_id, finding.secondary) == ("TW04", ["TW01"])


def test_tw02_after_a_marker_write(depot_project):
    cfg = depot_project("""
import boto3

client = boto3.client("dynamodb")
KEY = {"request_id": {"S": "r-1001"}}

def handler(event, context):
    if "Item" in client.get_item(TableName="Requests", Key=KEY):
        return
    client.put_item(TableName="Requests", Item=KEY)
    client.update_item(
        TableName="Stock",
        Key={"depot_id": {"S": "d-1"}},
        UpdateExpression="ADD blankets :change",
        ExpressionAttributeValues={":change": {"N": "-40"}},
    )
""")

    finding = classify_run(
        cfg, "crash_before", call=3, markers=["dynamodb:Requests"]
    )

    assert (finding.tw_id, finding.verdict) == ("TW02", "LOST")
    # The line of the write that never ran, as the clean run made it.
    assert (finding.file, finding.line) == ("app.py", 11)


def test_tw02_in_memory_mark(depot_project):
    cfg = depot_project("""
import boto3

seen = set()

def handler(event, context):
    body = event["Records"][0]["body"]
    if body in seen:
        return
    seen.add(body)
    boto3.client("dynamodb").update_item(
        TableName="Stock",
        Key={"depot_id": {"S": "d-1"}},
        UpdateExpression="ADD blankets :change",
        ExpressionAttributeValues={":change": {"N": "-40"}},
    )
""")

    assert classify_run(cfg, "error", call=1, counterpart_ok=True).tw_id == "TW02"
    assert classify_run(cfg, "error", call=1, counterpart_ok=False).tw_id is None


NOTIFY_THEN_MARK = """
import os
import boto3

client = boto3.client("dynamodb")
KEY = {"request_id": {"S": "r-1001"}}

def handler(event, context):
    if "Item" in client.get_item(TableName="Requests", Key=KEY):
        return
    boto3.client("sns").publish(TopicArn=os.environ["TOPIC_ARN"], Message="van")
    client.put_item(
        TableName="Requests",
        Item=KEY,
        ConditionExpression="attribute_not_exists(request_id)",
    )
"""


def test_tw06_message_sent_before_the_marker_write(depot_project):
    finding = classify_run(depot_project(NOTIFY_THEN_MARK), "crash_after", call=2)

    assert (finding.tw_id, finding.secondary) == ("TW06", ["TW01"])
    assert finding.resource == "sns:drive-events"


def publish(invocation):
    topic = "arn:aws:sns:ap-south-1:123456789012:drive-events"
    params = {"TopicArn": topic, "Message": "van"}
    return CallRecord(
        invocation, 1, "sns", "Publish", params, "app.py", 5, False, applied=True
    )


def test_message_sent_after_the_marker_write_is_not_tw06(depot_project):
    """Powertools marks the message as in progress before the handler sends it."""
    in_progress = save_powertools_record("i1", "INPROGRESS", 90)
    completed = save_powertools_record("i1", "COMPLETED", 90)

    finding = classify_constructed(
        depot_project(),
        Violation("sns:drive-events", None, "DUPLICATED", False, 1, 2),
        result(in_progress, publish("i1"), publish("i2")),
        reference=result(in_progress, publish("i1"), completed),
    )

    assert (finding.tw_id, finding.secondary) == ("TW01", [])


def test_marker_of_a_retry_does_not_explain_a_loss(depot_project):
    """Only a mark made by the invocation that failed can hide its message."""
    lost = Violation("dynamodb:Stock", DEPOT_1, "LOST", False, 1, 0)
    marked_by = {
        name: classify_constructed(
            depot_project(),
            lost,
            result(save_powertools_record(name, "COMPLETED", 90)),
        ).tw_id
        for name in ("i1", "i2")
    }

    assert marked_by == {"i1": "TW02", "i2": None}


@pytest.mark.parametrize(
    ("last_error", "expected"),
    [("IdempotencyAlreadyInProgressError", "TW08"), ("ValueError", None)],
)
def test_tw08_from_in_progress_errors(depot_project, last_error, expected):
    retries = [
        delivery("i2", 0, "raised", "IdempotencyAlreadyInProgressError"),
        delivery("i3", 0, "raised", last_error),
    ]
    faulted = result(invocations=[delivery("i1", 0, "crashed"), *retries], dlq=["m1"])

    finding = classify_constructed(depot_project(), LOST_STOCK, faulted)

    assert finding.tw_id == expected


@pytest.mark.parametrize(
    ("status", "expiration", "expected"),
    [("COMPLETED", 30, "TW09"), ("INPROGRESS", 30, "TW01"), ("COMPLETED", 90, "TW01")],
)
def test_tw09_from_late_duplicate(depot_project, status, expiration, expected):
    """Only a completed record that had expired lets Powertools run it again."""
    faulted = result(
        update_stock("i1"),
        save_powertools_record("i1", status, expiration),
        update_stock("i2"),
        invocations=[delivery("i1", 0, "crashed"), delivery("i2", 60)],
    )

    finding = classify_constructed(depot_project(), DUPLICATED_STOCK, faulted)

    assert finding.tw_id == expected


CONDITION = {"ConditionExpression": "attribute_not_exists(request_id)"}


@pytest.mark.parametrize(
    ("condition", "expected", "secondary"),
    [({}, "TW03", ["TW01"]), (CONDITION, "TW01", [])],
)
def test_precedence_picks_first_match(depot_project, condition, expected, secondary):
    invocations = ("i1", "i2")
    faulted = result(
        *[read_request(name) for name in invocations],
        *[mark_request(name, **condition) for name in invocations],
        *[update_stock(name) for name in invocations],
    )

    finding = classify_constructed(
        depot_project(), DUPLICATED_STOCK, faulted, "concurrent", counterpart_ok=None
    )

    assert (finding.tw_id, finding.secondary) == (expected, secondary)


def test_tw03_needs_the_race_in_both_invocations(depot_project):
    faulted = result(
        read_request("i1"), mark_request("i1"), update_stock("i1"), update_stock("i2")
    )

    finding = classify_constructed(
        depot_project(), DUPLICATED_STOCK, faulted, "concurrent", counterpart_ok=None
    )

    assert finding.tw_id == "TW01"


def test_tw04_never_assigned_to_concurrent(depot_project):
    finding = classify_constructed(
        depot_project(),
        DUPLICATED_STOCK,
        result(update_stock("i1"), update_stock("i2")),
        "concurrent",
        env="cold",
        counterpart_ok=None,
    )

    assert "TW04" not in [finding.tw_id, *finding.secondary]


def test_other_value_after_as_many_writes_is_tw11(depot_project):
    diverged = Violation("dynamodb:Stock", DEPOT_1, "DIVERGED", False, 1, 1)

    finding = classify_constructed(
        depot_project(), diverged, result(update_stock("i1"))
    )

    assert (finding.tw_id, finding.secondary) == ("TW11", [])
    assert finding.sentence == "Stock updated with another result"


def put_stock(invocation, **settings):
    item = {"depot_id": {"S": "d-1"}, "blankets": {"N": "0"}}
    return call(invocation, "PutItem", {"TableName": "Stock", "Item": item} | settings)


def read_stock(invocation, depot="d-1"):
    key = {"depot_id": {"S": depot}}
    return call(invocation, "GetItem", {"TableName": "Stock", "Key": key})


@pytest.mark.parametrize(
    ("calls", "expected", "secondary"),
    [
        ([put_stock("i1"), put_stock("i2")], "TW11", ["TW01"]),
        # It reads another item, so the old value is not part of the new one.
        ([put_stock("i1"), read_stock("i2", "d-2"), put_stock("i2")], "TW11", ["TW01"]),
        # It takes 40 from what it read, which is the effect a second time.
        ([read_stock("i1"), put_stock("i1"), read_stock("i2"), put_stock("i2")], "TW01", []),
        (
            [
                call("i1", "Scan", {"TableName": "Stock"}),
                put_stock("i1"),
                call("i2", "Scan", {"TableName": "Stock"}),
                put_stock("i2"),
            ],
            "TW01",
            [],
        ),
        ([put_stock("i1"), update_stock("i2")], "TW01", []),
    ],
)
def test_tw11_only_when_the_new_value_replaces_the_old_one(
    depot_project, calls, expected, secondary
):
    finding = classify_constructed(depot_project(), DUPLICATED_STOCK, result(*calls))

    assert (finding.tw_id, finding.secondary) == (expected, secondary)


def test_duplicate_points_at_the_last_write(depot_project):
    faulted = result(update_stock("i1", line=7), update_stock("i2", line=9))

    finding = classify_constructed(depot_project(), DUPLICATED_STOCK, faulted)

    assert finding.line == 9


def test_line_belongs_to_the_item_of_the_violation(depot_project):
    other_depot = call(
        "i2",
        "UpdateItem",
        {"TableName": "Stock", "Key": {"depot_id": {"S": "d-2"}}},
        line=12,
    )

    finding = classify_constructed(
        depot_project(), DUPLICATED_STOCK, result(update_stock("i1"), other_depot)
    )

    assert finding.line == 7


def sentence(violation, reference, phrase=None):
    phrases = {violation.resource: phrase} if phrase else {}
    return consequence_sentence(violation, reference, phrases)


def test_default_sentence_without_phrase():
    assert sentence(DUPLICATED_STOCK, result()) == "Stock updated twice"


def test_default_sentence_of_a_message():
    lost = Violation("sns:drive-events", None, "LOST", False, 1, 0)

    assert (
        sentence(lost, result()) == "Never happened: Notification to drive-events sent"
    )


def test_lost_sentence_mentions_dlq():
    assert (
        sentence(LOST_STOCK, result())
        == "Never happened: Stock updated (message parked in the DLQ)"
    )


def test_delta_of_an_item_that_the_handler_creates(depot_project):
    reference = clean(
        depot_project("""
import boto3

def handler(event, context):
    boto3.client("dynamodb").put_item(
        TableName="Requests",
        Item={
            "request_id": {"S": "r-1"},
            "open": {"BOOL": True},
            "quantity": {"N": "7"},
        },
    )
""")
    )

    for key in ('{"request_id": "r-1"}', None):
        violation = Violation("dynamodb:Requests", key, "DUPLICATED", False, 1, 2)
        assert sentence(violation, reference, "{delta} booked") == "7 booked twice"


def test_phrase_without_a_number_falls_back_to_the_default():
    """A sentence must not show "{delta}" or a wrong number."""
    request = Violation(
        "dynamodb:Requests", '{"request_id": "r-1001"}', "DUPLICATED", False, 1, 2
    )

    assert sentence(request, result(), "{delta} requests") == "Requests updated twice"


def finding(schedule_id, tw_id="TW01", verdict="DUPLICATED", line=15):
    return Finding(
        id=f"{schedule_id}-v1",
        handler="tw01",
        tw_id=tw_id,
        secondary=[],
        verdict=verdict,
        resource="dynamodb:Stock",
        key=DEPOT_1,
        file="tw01.py",
        line=line,
        sentence="40 blankets taken out twice",
        schedule_id=schedule_id,
    )


def schedules(*definitions):
    return {
        schedule_id: Schedule(schedule_id, "tw01", kind, env, messages=[], steps=[])
        for schedule_id, kind, env in definitions
    }


def test_group_findings_one_bug_one_group():
    planned = schedules(
        ("duplicate-warm", "duplicate", "warm"),
        ("crash_after-cold-k1", "crash_after", "cold"),
        ("crash_after-warm-k1", "crash_after", "warm"),
        ("concurrent-1", "concurrent", "warm"),
    )

    [group] = group_findings([finding(name) for name in planned], planned)

    assert group.lead.id == "crash_after-warm-k1-v1"
    assert sorted(group.members) == sorted(f"{name}-v1" for name in planned)


def test_one_bug_on_several_items_is_one_group():
    """A line that fails for each message of a batch is still one line."""
    planned = schedules(
        ("crash_after-warm-k1", "crash_after", "warm"),
        ("crash_after-warm-k2", "crash_after", "warm"),
    )
    first, second = (finding(name) for name in planned)
    second = replace(second, key='{"depot_id": "d-2"}')

    [group] = group_findings([first, second], planned)

    assert (group.lead, group.members) == (first, [first.id, second.id])


def test_group_without_a_warm_crash_is_led_by_its_first_finding():
    planned = schedules(
        ("duplicate-cold", "duplicate", "cold"), ("crash-cold", "crash_after", "cold")
    )

    [group] = group_findings([finding(name) for name in planned], planned)

    assert group.lead.id == "duplicate-cold-v1"


def test_group_findings_keeps_hazards_apart():
    planned = schedules(
        ("crash_after-warm-k2", "crash_after", "warm"),
        ("concurrent-1", "concurrent", "warm"),
    )
    findings = [
        finding("crash_after-warm-k2", "TW02", "LOST"),
        finding("concurrent-1", "TW03"),
    ]

    assert len(group_findings(findings, planned)) == 2


def test_number_that_was_no_number_before_has_no_change():
    """The sentence then goes without it, and the report is still written."""
    before, after = (
        Snapshot({"Stock": {DEPOT_1: {"depot_id": "d-1", "seen_at": seen_at}}})
        for seen_at in (None, 5)
    )
    reference = RunResult("s", [], after, [], [], [], [], [], initial_snapshot=before)

    sentence = consequence_sentence(
        DUPLICATED_STOCK, reference, {"dynamodb:Stock": "{delta} taken"}
    )

    assert sentence == "Stock updated twice"
