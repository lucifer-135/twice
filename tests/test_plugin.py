import pytest
from runs import REQUEST, bench_source, read_json, write_scan_project

pytest_plugins = ["pytester"]

COUNT_REQUESTS = """
import time
import boto3

def handler(event, context):
    boto3.client("dynamodb").put_item(
        TableName="Requests",
        Item={
            "request_id": {"S": "r-1001"},
            "quantity": {"N": "40"},
            "updated_at": {"N": str(int(time.time()))},
        },
    )
"""

PUBLISH_ON_FIRST_RECEIVE = """
import os
import boto3

def handler(event, context):
    if event["Records"][0]["attributes"]["ApproximateReceiveCount"] == "1":
        boto3.client("sns").publish(TopicArn=os.environ["TOPIC_ARN"], Message="van")
"""


@pytest.fixture
def scan(pytester, restore_process):
    """Run `pytest --twice` in a project that holds these handlers."""

    def run(sources, *arguments):
        write_scan_project(pytester.path, sources)
        return pytester.runpytest("--twice", *arguments)

    return run


@pytest.fixture
def scan_bench(scan):
    def run(*names, arguments=()):
        return scan({name: bench_source(name) for name in names}, *arguments)

    return run


def outcome(pytester, schedule_id):
    return read_json(
        pytester.path, "twice-report", "outcomes", f"{schedule_id}.json"
    )


def test_twice_flag_off_adds_no_items(pytester):
    write_scan_project(pytester.path, {"app": "def handler(event, context): pass"})

    result = pytester.runpytest()

    result.assert_outcomes()
    assert not (pytester.path / "twice-report").exists()


def test_twice_flag_on_runs_blanket_schedules(scan_bench):
    result = scan_bench("tw01_blanket_dispatch", arguments=["-v"])

    outcomes = result.parseoutcomes()
    assert outcomes["failed"] >= 1
    assert outcomes["passed"] >= 1
    result.stdout.fnmatch_lines(
        [
            "twice.toml::tw01_blanket_dispatch::tw01_blanket_dispatch-duplicate-warm*",
            "40 blankets taken out twice",
            '  DUPLICATED dynamodb:Stock {"depot_id": "d-1"}: '
            "1 in the clean run, 2 in this run",
        ]
    )


def test_named_config_is_collected(scan_bench):
    result = scan_bench("control_overwrite", arguments=["twice.toml"])

    assert result.ret == 0
    result.stdout.no_fnmatch_line("*found no collectors*")


def test_session_writes_schedules_and_outcomes(scan_bench, pytester):
    scan_bench("tw01_blanket_dispatch")

    report = pytester.path / "twice-report"
    schedules = {path.stem for path in (report / "schedules").iterdir()}
    outcomes = {path.stem for path in (report / "outcomes").iterdir()}
    # 2 clean runs and 2 races, then warm and cold: 5 faults at the only call, 1
    # crash at the end and 1 duplicate; then 2 producer retries.
    assert len(schedules) == 2 + 2 + 2 * 7 + 2
    assert outcomes == schedules
    clean = outcome(pytester, "tw01_blanket_dispatch-clean-a")
    crashed = outcome(pytester, "tw01_blanket_dispatch-crash_after-warm-k1")
    assert clean["numbers"]["Stock d-1 blankets"] == 40
    assert crashed["numbers"]["Stock d-1 blankets"] == 0
    assert (clean["verdicts"], crashed["verdicts"]) == ([], ["DUPLICATED"])
    assert "dynamodb:Stock" in crashed["exactly_once"]
    assert [call["label"] for call in crashed["calls"]] == ["writes to Stock"] * 2


def test_faults_cover_the_calls_of_the_first_message_only(pytester, restore_process):
    """The clean run handles both messages, but a fault can only hit the first."""
    write_scan_project(
        pytester.path,
        {"control_overwrite": bench_source("control_overwrite")},
        messages=[REQUEST, REQUEST.replace("r-1001", "r-1002")],
    )

    result = pytester.runpytest("--twice")

    result.assert_outcomes(passed=2 + 2 * 7 + 2)


def test_findings_name_the_schedule_and_the_violation(scan_bench, pytester):
    scan_bench("tw01_blanket_dispatch")

    findings = read_json(pytester.path, "twice-report", "findings.json")
    assert {
        "id": "tw01_blanket_dispatch-duplicate-warm-v1",
        "handler": "tw01_blanket_dispatch",
        "tw_id": "TW01",
        "secondary": [],
        "verdict": "DUPLICATED",
        "resource": "dynamodb:Stock",
        "key": '{"depot_id": "d-1"}',
        "file": "tw01_blanket_dispatch.py",
        "line": 14,
        "sentence": "40 blankets taken out twice",
        "schedule_id": "tw01_blanket_dispatch-duplicate-warm",
        "context": [
            [12, "    for record in event[\"Records\"]:"],
            [13, "        request = json.loads(record[\"body\"])"],
            [14, "        dynamodb.update_item("],
            [15, "            TableName=os.environ[\"STOCK_TABLE\"],"],
            [16, "            Key={\"depot_id\": {\"S\": request[\"depot_id\"]}},"],
        ],
    } in findings
    [group] = read_json(pytester.path, "twice-report", "groups.json")
    assert group["lead"] == "tw01_blanket_dispatch-crash_after-warm-k1-v1"
    assert sorted(group["members"]) == sorted(finding["id"] for finding in findings)


def test_outcome_says_what_each_call_changed(scan_bench, pytester):
    scan_bench("tw01_blanket_dispatch")

    def calls(schedule):
        saved = outcome(pytester, f"tw01_blanket_dispatch-{schedule}")
        assert saved["start"]["Stock d-1 blankets"] == 80
        return saved["calls"]

    def call(invocation, applied, error, left):
        numbers = {} if left is None else {"Stock d-1 blankets": left}
        return {
            "invocation": invocation,
            "label": "writes to Stock",
            "line": 14,
            "applied": applied,
            "error": error,
            "numbers": numbers,
        }

    second_try = call("i2", True, None, 40)
    assert calls("crash_after-warm-k1") == [
        call("i1", True, None, 40),
        call("i2", True, None, 0),
    ]
    assert calls("crash_before-warm-k1") == [call("i1", False, None, None), second_try]
    assert calls("error-warm-k1") == [
        call("i1", False, "ProvisionedThroughputExceededException", None),
        second_try,
    ]
    assert calls("error_after_apply-warm-k1") == [
        call("i1", True, "InternalServerError", 40),
        call("i2", True, None, 0),
    ]


def test_outcome_counts_messages_and_refused_writes(scan_bench, pytester):
    scan_bench("tw06_notify_before_commit", "tw01_blanket_dispatch_fixed")

    notified = outcome(pytester, "tw06_notify_before_commit-duplicate-warm")
    counts = [
        call["numbers"]["drive-events notifications"]
        for call in notified["calls"]
        if "drive-events notifications" in call["numbers"]
    ]
    assert notified["start"]["drive-events notifications"] == 0
    assert counts == list(range(1, len(counts) + 1))
    assert counts[-1] == notified["numbers"]["drive-events notifications"]

    safe = outcome(pytester, "tw01_blanket_dispatch_fixed-crash_after-warm-k1")
    first, second = safe["calls"]
    assert first["numbers"]["Stock d-1 blankets"] == 40
    assert (second["applied"], second["numbers"]) == (False, {})
    assert second["error"] == "TransactionCanceledException"


def test_outcome_lists_real_deliveries(scan_bench, pytester):
    scan_bench("tw01_blanket_dispatch")

    assert outcome(pytester, "tw01_blanket_dispatch-crash_after-warm-k1")[
        "deliveries"
    ] == [
        {"invocation": "i1", "receive_counts": {"m1": 1}, "outcome": "crashed"},
        {"invocation": "i2", "receive_counts": {"m1": 2}, "outcome": "returned"},
    ]


def test_numbers_leave_out_masked_values(scan, pytester):
    result = scan({"app": COUNT_REQUESTS})

    assert result.ret == 0
    clean = outcome(pytester, "app-clean-a")
    assert clean["numbers"]["Requests r-1001 quantity"] == 40
    assert "Requests r-1001 updated_at" not in clean["numbers"]
    assert clean["masked"] == [
        'dynamodb:Requests|{"request_id": "r-1001"}|updated_at'
    ]


def test_lost_topic_is_zero_in_outcome(scan, pytester):
    result = scan({"app": PUBLISH_ON_FIRST_RECEIVE})

    clean = outcome(pytester, "app-clean-a")
    assert clean["numbers"]["drive-events notifications"] == 1
    lost = outcome(pytester, "app-crash_before-warm-k1")
    assert lost["numbers"]["drive-events notifications"] == 0
    assert lost["verdicts"] == ["LOST"]
    result.stdout.fnmatch_lines(
        [
            "Never happened: Notification to drive-events sent",
            "  LOST sns:drive-events: 1 in the clean run, 0 in this run",
        ]
    )


def test_unmodeled_call_is_not_judged(scan, pytester):
    result = scan(
        {
            "app": """
import urllib.request

def handler(event, context):
    try:
        urllib.request.urlopen("http://example.com")
    except OSError:
        pass
"""
        }
    )

    result.stdout.fnmatch_lines(["UNMODELED: example.com:80"])
    unmodeled = read_json(pytester.path, "twice-report", "unmodeled.json")
    assert unmodeled["app-duplicate-warm"] == ["example.com:80"]
    assert read_json(pytester.path, "twice-report", "findings.json") == []


def test_handler_that_fails_without_a_fault_cannot_be_judged(scan):
    """Every schedule would end like the clean run, so every one would pass."""
    result = scan({"app": "def handler(event, context): raise ValueError('no key')"})

    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*app*fails without any fault*ValueError: no key*"])


def test_broken_config_is_reported_in_one_line(scan, pytester):
    pytester.makefile(".toml", twice="[handler.app]\nentry = 'app.py:handler'")

    result = pytester.runpytest("--twice")

    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*handler.app: missing messages, setup*"])
    result.stdout.no_fnmatch_line("*Traceback*")


def test_config_without_handlers_is_an_error(pytester):
    pytester.makefile(".toml", twice="")

    result = pytester.runpytest("--twice")

    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*twice.toml has no handler.*"])


def test_collect_only_keeps_the_last_report(scan_bench, pytester):
    scan_bench("tw01_blanket_dispatch")
    findings = pytester.path / "twice-report" / "findings.json"
    before = findings.read_text(encoding="utf-8")

    pytester.runpytest("--twice", "--collect-only")

    assert findings.read_text(encoding="utf-8") == before
