from dataclasses import replace

import pytest
from runs import (
    BENCH,
    CLOCK_START,
    REQUEST,
    SECOND_REQUEST,
    bench_source,
    clean,
    read_json,
    write_scan_project,
)

from twice.classifier import classify, message_id_keys
from twice.cli import main
from twice.oracle import Violation
from twice.runner import run_schedule
from twice.schedules import enumerate_schedules, unexplored_kinds

NOTICE_PHRASE = 'phrases."sns:drive-events" = "Van notice sent"'
REQUESTS_ARE_MARKERS = 'markers = ["dynamodb:Requests"]'
BATCH_OF_TWO = "batch_size = 2"
PARTIAL_FAILURES = "batch_size = 2\nreport_batch_item_failures = true"
BOTH_REQUESTS = (REQUEST, SECOND_REQUEST)

LOG_EACH_MESSAGE = """
import boto3

def handler(event, context):
    for record in event["Records"]:
        item = {"id": {"S": record["messageId"]}, "body": {"S": record["body"]}}
        boto3.client("dynamodb").put_item(TableName="Dedup", Item=item)
"""

CHECK_MESSAGE_ID_THEN_WRITE = """
import boto3

def handler(event, context):
    dynamodb = boto3.client("dynamodb")
    key = {"id": {"S": event["Records"][0]["messageId"]}}
    if "Item" not in dynamodb.get_item(TableName="Dedup", Key=key):
        dynamodb.put_item(TableName="Dedup", Item=key)
"""

POWERTOOLS_ON_MESSAGE_ID = """
import boto3
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)

config = IdempotencyConfig(event_key_jmespath="messageId")
store = DynamoDBPersistenceLayer(table_name="IdempotencyTable")

@idempotent_function(
    data_keyword_argument="record", config=config, persistence_store=store
)
def save(record):
    item = {"request_id": {"S": "r-1001"}}
    boto3.client("dynamodb").put_item(TableName="Requests", Item=item)

def handler(event, context):
    config.register_lambda_context(context)
    for record in event["Records"]:
        save(record=record)
"""


class ScanResult:
    """The files that one `twice scan` wrote."""

    def __init__(self, folder, exit_code):
        self.exit_code = exit_code
        self._folder = folder

    @property
    def findings(self):
        return read_json(self._folder, "findings.json")

    @property
    def groups(self):
        return read_json(self._folder, "groups.json")

    def found(self, verdict):
        """Return each bug with this verdict, as hazard, resource and sentence."""
        return {
            (finding["tw_id"], finding["resource"], finding["sentence"])
            for finding in self.findings
            if finding["verdict"] == verdict
        }

    def of_schedule(self, schedule_id):
        return [
            finding
            for finding in self.findings
            if finding["schedule_id"] == schedule_id
        ]


@pytest.fixture
def scan_case(tmp_path, restore_process):
    """Run `twice scan` on one bench case, with its settings from the bench specs."""

    def scan(name, settings="", messages=(REQUEST,)):
        sources = {name: bench_source(name)}
        config = write_scan_project(
            tmp_path, sources, messages=messages, settings=settings
        )
        report = tmp_path / "report"
        exit_code = main(["scan", "--config", str(config), "--out", str(report)])
        return ScanResult(report, exit_code)

    return scan


def test_tw02_marker_before_dispatch_loses_the_request(scan_case):
    case = "tw02_marker_before_dispatch"
    result = scan_case(case, REQUESTS_ARE_MARKERS)

    sentence = "Never happened: 40 blankets taken out"
    assert result.found("LOST") == {("TW02", "dynamodb:Stock", sentence)}
    crashes = {
        call: result.of_schedule(f"{case}-crash_after-warm-k{call}")
        for call in (1, 2, 3)
    }
    assert [finding["tw_id"] for finding in crashes[2]] == ["TW02"]
    # Before the marker nothing has happened yet, and after the dispatch all has.
    assert crashes[1] == crashes[3] == []


def test_tw02_from_timeout_after_call_1(scan_case):
    """A timeout lets the marker write through and stops the dispatch."""
    case = "tw02_marker_before_dispatch"
    result = scan_case(case, REQUESTS_ARE_MARKERS)

    [timeout] = result.of_schedule(f"{case}-timeout_after-warm-k1")
    assert (timeout["verdict"], timeout["tw_id"]) == ("LOST", "TW02")
    [group] = [
        group for group in result.groups if timeout["id"] in group["members"]
    ]
    assert group["lead"] == f"{case}-crash_after-warm-k2-v1"


def test_tw05_message_id_as_key_is_a_risk_and_a_retry_proves_it(scan_case, capsys):
    result = scan_case("tw05_messageid_dedup")

    [finding] = [one for one in result.findings if one["verdict"] == "RISK"]
    assert finding["id"] == "tw05_messageid_dedup-clean-a-v1"
    assert finding["tw_id"] == "TW05"
    assert finding["resource"] == "dynamodb:Dedup"
    assert finding["sentence"] == (
        "Deduplicates on the SQS messageId; "
        "a producer retry with a new messageId runs again"
    )
    source = bench_source("tw05_messageid_dedup").splitlines()
    assert "transact_write_items" in source[finding["line"] - 1]
    # Every redelivery passes; only the same request with a new messageId doubles.
    proven = [one for one in result.findings if one["verdict"] == "DUPLICATED"]
    assert {one["tw_id"] for one in proven} == {"TW05"}
    assert all("producer_retry" in one["schedule_id"] for one in proven)
    assert result.exit_code == 1
    assert "TW05" in capsys.readouterr().out


def test_tw06_notice_before_the_commit_goes_out_twice(scan_case):
    settings = f"{REQUESTS_ARE_MARKERS}\n{NOTICE_PHRASE}"
    result = scan_case("tw06_notify_before_commit", settings)

    assert result.found("DUPLICATED") == {
        ("TW06", "sns:drive-events", "Van notice sent twice")
    }
    assert result.found("LOST") == set()
    # The read at the start stops a second delivery once the work is complete.
    assert result.of_schedule("tw06_notify_before_commit-duplicate-cold") == []
    assert result.of_schedule("tw06_notify_before_commit-crash_at_end-warm") == []


def test_tw07a_whole_batch_is_replayed(scan_case):
    result = scan_case("tw07a_batch_replay", BATCH_OF_TWO, BOTH_REQUESTS)

    for env in ("warm", "cold"):
        [finding] = result.of_schedule(f"tw07a_batch_replay-partial_batch-{env}")
        assert (finding["verdict"], finding["tw_id"]) == ("DUPLICATED", "TW07a")
        assert finding["key"] == '{"depot_id": "d-1"}'
        assert finding["sentence"] == "40 blankets taken out twice"
    [crash] = result.of_schedule("tw07a_batch_replay-crash_after-warm-k1")
    assert crash["tw_id"] == "TW01"


def test_tw07b_empty_response_loses_the_failed_message(scan_case):
    result = scan_case("tw07b_silent_loss", PARTIAL_FAILURES, BOTH_REQUESTS)

    # The transaction that failed would have written to Requests as well.
    [_, finding] = result.of_schedule("tw07b_silent_loss-partial_batch-warm")
    assert finding["resource"] == "dynamodb:Stock"
    assert (finding["verdict"], finding["tw_id"]) == ("LOST", "TW07b")
    assert finding["key"] == '{"depot_id": "d-2"}'
    # The message was deleted as a success, so it is in no dead-letter queue.
    assert finding["sentence"] == "Never happened: 40 blankets taken out"
    assert {tw_id for tw_id, _, _ in result.found("LOST")} == {"TW07b"}
    assert result.found("DUPLICATED") == set()


def test_hidden_failure_without_partial_responses_is_not_tw07b(scan_case):
    """Lambda does not read the response then, so it is not what lost the message."""
    result = scan_case("tw07b_silent_loss", BATCH_OF_TWO, BOTH_REQUESTS)

    assert {tw_id for tw_id, _, _ in result.found("LOST")} == {None}


def test_loss_after_a_crash_is_not_tw07b(scan_case):
    """The crash sent no response, and the empty one of the retry hid no failure."""
    settings = f"{REQUESTS_ARE_MARKERS}\nreport_batch_item_failures = true"
    result = scan_case("tw02_marker_before_dispatch", settings)

    case = "tw02_marker_before_dispatch"
    [finding] = result.of_schedule(f"{case}-crash_after-warm-k2")
    assert (finding["tw_id"], finding["secondary"]) == ("TW02", [])


@pytest.mark.parametrize(
    ("redelivered", "expected"), [(["m1", "m2"], "TW07a"), (["m2"], "TW01")]
)
def test_tw07a_needs_the_finished_message_again(bench_config, redelivered, expected):
    case = "tw07a_batch_replay"
    cfg = bench_config(case, batch_size=2, bodies=list(BOTH_REQUESTS))
    [schedule, _] = [
        schedule
        for schedule in enumerate_schedules(cfg, 2, single_call_count=1)
        if schedule.kind == "partial_batch"
    ]
    faulted = run_schedule(schedule, cfg, CLOCK_START)
    retry = replace(
        faulted.invocations[1], receive_counts=dict.fromkeys(redelivered, 2)
    )
    faulted = replace(faulted, invocations=[faulted.invocations[0], retry])
    violation = Violation(
        "dynamodb:Stock", '{"depot_id": "d-1"}', "DUPLICATED", False, 1, 2
    )

    finding = classify(violation, schedule, faulted, clean(cfg), cfg, False, set())

    assert finding.tw_id == expected


def test_partial_batch_fails_at_the_first_call_of_the_second_message(bench_config):
    cfg = bench_config(
        "tw07a_batch_replay", batch_size=2, bodies=[*BOTH_REQUESTS, REQUEST]
    )

    schedules = enumerate_schedules(cfg, clean_call_count=6, single_call_count=3)

    partial = [entry for entry in schedules if entry.kind == "partial_batch"]
    assert [(entry.id, entry.env) for entry in partial] == [
        ("tw07a_batch_replay-partial_batch-warm", "warm"),
        ("tw07a_batch_replay-partial_batch-cold", "cold"),
    ]
    deliver, fault = partial[0].steps
    assert deliver.batch == ["m1", "m2"]
    assert (fault.kind, fault.call) == ("error", 4)


@pytest.mark.parametrize(
    ("batch_size", "clean_calls", "single_calls"),
    [(1, 2, 2), (2, 0, 0), (2, 1, 1)],
    ids=["one message", "no calls", "one call for the whole batch"],
)
def test_no_partial_batch_without_a_call_of_the_second_message(
    bench_config, batch_size, clean_calls, single_calls
):
    cfg = bench_config(
        "tw07a_batch_replay", batch_size=batch_size, bodies=list(BOTH_REQUESTS)
    )

    schedules = enumerate_schedules(cfg, clean_calls, single_calls)

    assert "partial_batch" not in {schedule.kind for schedule in schedules}


def test_partial_batch_not_explored_note(bench_config):
    note = "partial batch (needs batch_size > 1 and 2 sample messages)"
    single = bench_config("tw01_blanket_dispatch")
    batch = bench_config(
        "tw07a_batch_replay", batch_size=2, bodies=list(BOTH_REQUESTS)
    )

    assert unexplored_kinds(single) == [note]
    assert unexplored_kinds(batch) == []


def test_message_id_in_a_log_entry_is_not_a_key(project):
    """The item is written again without a look at it, so nothing is skipped."""
    cfg = project(LOG_EACH_MESSAGE, setup_file=BENCH / "setup_depot.py")

    assert message_id_keys(clean(cfg), ["m1-a"]) == []


@pytest.mark.parametrize(
    "source", [CHECK_MESSAGE_ID_THEN_WRITE, POWERTOOLS_ON_MESSAGE_ID]
)
def test_message_id_key_without_a_condition_of_its_own(project, source):
    cfg = project(source, setup_file=BENCH / "setup_depot.py")

    reference = clean(cfg)

    # Powertools writes its record twice, which is one key and one line of code.
    [(resource, call)] = message_id_keys(reference, ["m1-a"])
    assert resource in ("dynamodb:Dedup", "dynamodb:IdempotencyTable")
    assert call in reference.calls
    assert message_id_keys(reference, ["m2-a"]) == []
