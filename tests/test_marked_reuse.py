import pytest
from runs import bench_source, read_json, write_scan_project

from twice.scan import HandlerScan, Scan

pytest_plugins = ["pytester"]

TEST_FILE = """
import boto3
import pytest
import {name} as app
from {name} import handler
from moto import mock_aws
from setup_depot import create_resources

BODY = '{{"request_id": "r-7", "depot_id": "d-1", "quantity": 30}}'
EVENT = {{"Records": [{{"messageId": "from-the-test", "body": BODY}}] * {records}}}


@pytest.mark.twice(handler="{marked}")
@mock_aws
def test_dispatch():
    create_resources()
    {call}
    stock = boto3.client("dynamodb").get_item(
        TableName="Stock", Key={{"depot_id": {{"S": "d-1"}}}}
    )["Item"]["blankets"]["N"]
    assert {claim}
"""


@pytest.fixture
def marked(pytester, restore_process):
    """Run pytest on one handler and one marked test, without collecting the toml."""

    def run(
        name, claim, *arguments, marked=None, call="handler(EVENT, None)", records=1
    ):
        write_scan_project(pytester.path, {name: bench_source(name)})
        source = TEST_FILE.format(
            name=name, claim=claim, marked=marked or name, call=call, records=records
        )
        pytester.makepyfile(test_team=source)
        return pytester.runpytest(*(arguments or ["--twice"]), "test_team.py")

    return run


def test_marked_test_runs_once_per_schedule(marked, pytester):
    fixed = "tw01_blanket_dispatch_fixed"
    result = marked(fixed, 'stock == "50"')

    passed = result.parseoutcomes()["passed"]
    scan = pytester.runpytest("--twice", "--collect-only", "-q", "twice.toml")
    schedules = [line for line in scan.outlines if "::" in line]
    assert passed == len(schedules) > 5
    assert "failed" not in result.parseoutcomes()


def test_marked_test_fails_where_twice_finds_a_violation(marked, pytester):
    result = marked("tw01_blanket_dispatch", 'stock == "50"')

    counts = result.parseoutcomes()
    assert counts["failed"] > 0 and counts["passed"] > 0
    findings = read_json(pytester.path, "twice-report", "findings.json")
    failed = {f["schedule_id"] for f in findings if f["verdict"] == "DUPLICATED"}
    assert counts["failed"] == len(failed)


def test_function_is_replaced_in_its_module_too(marked):
    result = marked(
        "tw01_blanket_dispatch", 'stock == "50"', call="app.handler(EVENT, None)"
    )

    assert result.parseoutcomes()["failed"] > 0


def test_failure_without_violation_is_warning(marked):
    """The handler is right, and only the test asks for something else."""
    result = marked("tw01_blanket_dispatch_fixed", 'stock == "49"')

    counts = result.parseoutcomes()
    assert "failed" not in counts and counts["warnings"] > 0
    result.stdout.fnmatch_lines(
        ["*test test_dispatch failed under schedule * without a contract violation*"]
    )


def test_without_the_flag_the_test_runs_once(marked):
    result = marked("tw01_blanket_dispatch", 'stock == "50"', "-W", "error")

    result.assert_outcomes(passed=1)


def test_unknown_handler_is_an_error(marked):
    result = marked("tw01_blanket_dispatch", "True", marked="nobody")

    assert result.ret != 0
    result.stdout.fnmatch_lines(["*no handler 'nobody'*"])


def test_event_of_another_size_is_an_error(marked):
    result = marked("tw01_blanket_dispatch", "True", records=2)

    assert result.parseoutcomes()["failed"] > 0
    result.stdout.fnmatch_lines(["*passes 2 records*has 1*"])


def test_test_that_never_calls_the_handler_is_a_warning(marked):
    result = marked("tw01_blanket_dispatch", 'stock == "80"', call="pass")

    result.stdout.fnmatch_lines(["*test_dispatch never called the handler*"])


def test_findings_are_not_counted_twice(marked, pytester):
    marked("tw01_blanket_dispatch", 'stock == "50"')
    alone = read_json(pytester.path, "twice-report", "findings.json")

    pytester.runpytest("--twice")

    both = read_json(pytester.path, "twice-report", "findings.json")
    assert sorted(f["id"] for f in both) == sorted(f["id"] for f in alone)


def test_error_of_twice_is_not_remembered_as_a_pass(blanket_dispatch, monkeypatch):
    handler = HandlerScan(blanket_dispatch, {}, Scan())
    schedule = handler.list_schedules()[0]

    def broken(*_):
        raise RuntimeError("a bug in Twice")

    monkeypatch.setattr(handler, "_run_once", broken)

    for _ in range(2):
        with pytest.raises(RuntimeError):
            handler.run(schedule)
