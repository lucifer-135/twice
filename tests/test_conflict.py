"""Two different messages at the same moment, such as two claims on the last bundle."""

from pathlib import Path

import pytest
from runs import BENCH, CLOCK_START, REQUEST, read_json

from twice.classifier import group_findings
from twice.cli import main
from twice.config import ConfigError, load_config
from twice.conflict import judge_conflict, run_serial
from twice.oracle import Mask
from twice.runner import run_schedule
from twice.scan import HandlerFails, HandlerScan, Scan, ScheduleFailure
from twice.schedules import PRODUCER_RETRY, TWO_MESSAGES

EXAMPLE = Path(__file__).parent.parent / "examples" / "claims" / "twice.toml"
OTHER_REQUEST = REQUEST.replace("r-1001", "r-1002")

CLAIM_WITHOUT_CHECK = """
import json, os
import boto3

dynamodb = boto3.client("dynamodb")

def handler(event, context):
    request = json.loads(event["Records"][0]["body"])
    key = {"depot_id": {"S": request["depot_id"]}}
    depot = dynamodb.get_item(TableName="Stock", Key=key)["Item"]
    if "claimed_by" in depot:
        return
    dynamodb.update_item(
        TableName="Stock",
        Key=key,
        UpdateExpression="SET claimed_by = :volunteer",
        ExpressionAttributeValues={":volunteer": {"S": request["request_id"]}},
    )
    boto3.client("sns").publish(
        TopicArn=os.environ["TOPIC_ARN"], Message=f"claimed by {request['request_id']}"
    )
"""


@pytest.fixture
def claims(restore_process):
    return load_config(EXAMPLE).handlers


@pytest.fixture
def contracts():
    return load_config(EXAMPLE).contracts


@pytest.fixture
def on_depot(project):
    """Build the config of a handler on the bench depot, with a second message."""

    def build(source, **settings):
        defaults = {
            "setup_file": BENCH / "setup_depot.py",
            "bodies": [REQUEST],
            "conflict_body": OTHER_REQUEST,
        }
        return project(source, **(defaults | settings))

    return build


def scan_handler(cfg, is_wanted=lambda schedule: True, contracts=None):
    """Run the wanted schedules, and return the scan with the schedules that ran."""
    scan = Scan()
    handler_scan = HandlerScan(cfg, contracts or {}, scan)
    ran = [one for one in handler_scan.list_schedules() if is_wanted(one)]
    for schedule in ran:
        try:
            handler_scan.run(schedule)
        except ScheduleFailure:
            # The scan keeps what it found.
            pass
    assert scan.unmodeled_handlers == {}
    return scan, ran


def is_conflict(schedule):
    return schedule.kind == TWO_MESSAGES


# The example


def test_conflict_found_in_four_of_six(claims, contracts):
    cfg = claims["claim_last_bundle"]

    scan, conflicts = scan_handler(cfg, is_conflict, contracts)

    assert len(conflicts) == 6
    findings = scan.findings()
    assert [finding.schedule_id for finding in findings] == [
        f"claim_last_bundle-conflict-cold-o{number}" for number in (3, 4, 5, 6)
    ]
    assert {one.resource for one in findings} == {"dynamodb:Stock"}
    assert {(one.verdict, one.tw_id) for one in findings} == {("CONFLICT", "TW10")}
    for conflict in conflicts[2:]:
        run = run_schedule(conflict, cfg, CLOCK_START)
        [stock] = run.snapshot.tables["Stock"].values()
        assert stock["blankets"] == -40


def test_conflict_is_one_bug_and_names_its_line(claims, contracts):
    scan, _ = scan_handler(claims["claim_last_bundle"], is_conflict, contracts)

    [group] = group_findings(scan.findings(), scan.schedules)

    assert group.lead.schedule_id == "claim_last_bundle-conflict-cold-o3"
    assert group.lead.sentence == (
        "Stock ended in a state that neither order of the two messages gives"
    )
    source = (EXAMPLE.parent / group.lead.file).read_text(encoding="utf-8")
    assert "transact_write_items" in source.splitlines()[group.lead.line - 1]


def test_conflict_example_passes_every_other_schedule(claims):
    """Only this check can find the fault."""
    scan, others = scan_handler(
        claims["claim_last_bundle"], lambda schedule: not is_conflict(schedule)
    )

    assert {"duplicate", "crash_after", "concurrent"} <= {one.kind for one in others}
    assert scan.findings() == []


def test_conflict_fixed_twin_is_clean(claims):
    scan, schedules = scan_handler(claims["claim_last_bundle_fixed"])

    assert sum(map(is_conflict, schedules)) == 6
    assert scan.findings() == []


# The check


def test_either_serial_order_is_accepted(claims):
    cfg = claims["claim_last_bundle"]
    ab, ba = (run_serial(cfg, order, CLOCK_START) for order in ("ab", "ba"))
    assert ab.snapshot.tables["Requests"] != ba.snapshot.tables["Requests"]

    for run in (ab, ba):
        assert judge_conflict(ab, ba, run, Mask(set()), {}, set()) == []


def test_last_write_wins_is_found_by_its_confirmations(on_depot):
    """The table ends as if one volunteer had come alone, but both were told yes."""
    scan, _ = scan_handler(on_depot(CLAIM_WITHOUT_CHECK), is_conflict)

    findings = scan.findings()
    assert {one.resource for one in findings} == {"sns:drive-events"}
    assert {one.verdict for one in findings} == {"CONFLICT"}
    assert findings[0].sentence == (
        "drive-events received messages that neither order gives"
    )


def test_values_made_from_the_time_are_no_conflict(on_depot):
    source = """
import json, time
import boto3

def handler(event, context):
    request = json.loads(event["Records"][0]["body"])
    boto3.client("dynamodb").put_item(
        TableName="Requests",
        Item={
            "request_id": {"S": request["request_id"]},
            "done_at": {"N": str(time.time())},
        },
    )
"""
    cfg = on_depot(source)
    scan, conflicts = scan_handler(cfg, is_conflict)

    assert len(conflicts) == 2
    assert scan.findings() == []


def test_report_compares_with_both_orders(tmp_path, restore_process):
    """The page needs both serial runs, and the fields of both messages."""
    main(["scan", "--config", str(EXAMPLE), "--out", str(tmp_path)])

    outcomes = {path.stem for path in (tmp_path / "outcomes").iterdir()}
    assert {f"claim_last_bundle-serial-{order}" for order in ("ab", "ba")} <= outcomes
    messages = read_json(tmp_path, "messages.json")["claim_last_bundle"]
    assert [message["request_id"] for message in messages] == ["r-2001", "r-2002"]


# When there is something to check


def test_no_conflict_schedules_without_second_message(blanket_dispatch):
    _, schedules = scan_handler(blanket_dispatch)

    assert not any(map(is_conflict, schedules))


def test_no_conflict_schedules_without_calls(on_depot):
    cfg = on_depot("def handler(event, context):\n    pass\n")

    _, schedules = scan_handler(cfg)

    assert not any(map(is_conflict, schedules))


def test_second_message_is_no_sample_message(on_depot):
    """It must not appear in the schedules of the handler's own messages."""
    cfg = on_depot(CLAIM_WITHOUT_CHECK)

    _, schedules = scan_handler(cfg)

    for schedule in schedules:
        if is_conflict(schedule):
            expected = [0, 1]
        elif schedule.kind == PRODUCER_RETRY:
            # The retry sends the first sample message again, not the second one.
            expected = [0, 0]
        else:
            expected = [0]
        assert [message.body_index for message in schedule.messages] == expected


def test_second_message_that_never_works_is_an_error(on_depot):
    """Both serial orders would end the same, and every conflict would pass."""
    cfg = on_depot(CLAIM_WITHOUT_CHECK, conflict_body="no JSON")

    with pytest.raises(HandlerFails, match="conflict_message fails without any fault"):
        HandlerScan(cfg, {}, Scan()).list_schedules()


# twice.toml


def test_config_reads_the_second_message(claims):
    cfg = claims["claim_last_bundle"]

    assert len(cfg.bodies) == 1
    assert "r-2002" in cfg.conflict_body


def test_config_wants_one_second_message(tmp_path):
    for name in ("first_claim.json", "twice.toml"):
        text = (EXAMPLE.parent / name).read_text(encoding="utf-8")
        (tmp_path / name).write_text(text, encoding="utf-8")
    (tmp_path / "second_claim.json").write_text("[{}, {}]", encoding="utf-8")

    with pytest.raises(ConfigError, match="second_claim.json must hold one message"):
        load_config(tmp_path / "twice.toml")
