import json

import boto3
import pytest
from botocore.stub import Stubber
from runs import read_json
from test_confirm_run import (  # noqa: F401  (pytest fixtures)
    CRASH,
    TW01,
    aws,
    confirm_finding,
    finished_scans,
    scanned,
)

from twice.confirm import evidence
from twice.confirm import run as confirm

GROUP = "/aws/lambda/twice-confirm-tw01-blanket-dispatch-Handler"
STOCK_KEY = json.dumps({"depot_id": "d-1"})


def stubbed_logs(rows, status="Complete"):
    logs = boto3.client("logs", region_name="ap-south-1")
    stubber = Stubber(logs)
    stubber.add_response(
        "start_query",
        {"queryId": "q-1"},
        {
            "logGroupName": GROUP,
            "startTime": 100,
            "endTime": 200,
            "queryString": evidence.QUERY,
        },
    )
    stubber.add_response(
        "get_query_results", {"status": "Running", "results": []}, {"queryId": "q-1"}
    )
    stubber.add_response(
        "get_query_results",
        {
            "status": status,
            "results": [
                [{"field": name, "value": value} for name, value in row.items()]
                for row in rows
            ],
        },
        {"queryId": "q-1"},
    )
    stubber.activate()
    return logs, stubber


ROWS = [
    {
        "@timestamp": "2026-12-19 10:00:01.000",
        "messageId": "id-1",
        "receiveCount": "1",
        "@ptr": "p1",
    },
    {
        "@timestamp": "2026-12-19 10:01:05.000",
        "messageId": "id-1",
        "receiveCount": "2",
        "@ptr": "p2",
    },
]


def test_query_text_exact():
    assert evidence.QUERY == (
        'fields @timestamp, messageId, receiveCount | filter twice = "invoke" '
        "| sort @timestamp asc"
    )


def test_query_waits_until_complete():
    logs, stubber = stubbed_logs(ROWS)

    lines = evidence.query_invocations(logs, GROUP, 100, 200, sleep=lambda _: None)

    stubber.assert_no_pending_responses()
    assert lines == [
        {"@timestamp": "2026-12-19 10:00:01.000", "messageId": "id-1", "receiveCount": "1"},
        {"@timestamp": "2026-12-19 10:01:05.000", "messageId": "id-1", "receiveCount": "2"},
    ]


def test_query_gives_up_after_90_seconds():
    logs = boto3.client("logs", region_name="ap-south-1")
    stubber = Stubber(logs)
    stubber.add_response("start_query", {"queryId": "q-1"})
    for _ in range(4):
        stubber.add_response("get_query_results", {"status": "Running", "results": []})
    stubber.activate()
    times = iter([0, 30, 60, 95, 125])

    with pytest.raises(evidence.EvidenceError, match="90 s"):
        evidence.query_invocations(
            logs, GROUP, 100, 200, sleep=lambda _: None, clock=lambda: next(times)
        )


def test_failed_query_is_an_error():
    logs, _ = stubbed_logs([], status="Failed")

    with pytest.raises(evidence.EvidenceError, match="Failed"):
        evidence.query_invocations(logs, GROUP, 100, 200, sleep=lambda _: None)


def test_changed_item_is_picked():
    before = {STOCK_KEY: {"depot_id": "d-1", "blankets": 80}, '{"depot_id": "d-2"}': {}}
    after = {STOCK_KEY: {"depot_id": "d-1", "blankets": 0}, '{"depot_id": "d-2"}': {}}

    assert evidence.changed_item(before, after) == (before[STOCK_KEY], after[STOCK_KEY])


def test_evidence_is_redacted():
    leaky = evidence.Evidence(
        finding_id="f",
        log_lines=[{"messageId": "arn:aws:sqs:ap-south-1:123456789012:q"}],
        receive_counts=[1, 2],
        item_before={"owner": "123456789012"},
        item_after={"blankets": 0},
        console_links=["https://x/123456789012/y"],
        note="",
    )

    clean = evidence.redact(leaky)

    assert clean.log_lines == [{"messageId": "<arn>"}]
    assert clean.item_before == {"owner": "<account>"}
    assert clean.console_links == ["https://x/<account>/y"]
    assert clean.receive_counts == [1, 2]


def test_evidence_written_next_to_confirm_result(scanned, aws):
    folder = scanned(TW01)

    result = confirm_finding(folder, CRASH)
    confirm.write_result(result, folder / "report")

    assert (folder / "report" / "confirm" / f"{CRASH}.json").is_file()
    written = read_json(folder / "report" / "evidence" / f"{CRASH}.json")
    assert written["finding_id"] == CRASH
    assert written["receive_counts"] == [1, 2]
    assert written["item_before"]["blankets"] == 80
    assert written["item_after"]["blankets"] == 0
    # The stack is gone, so a link into the console would lead nowhere.
    assert written["console_links"] == []


def test_console_links_only_for_a_kept_stack(scanned, aws):
    folder = scanned(TW01)

    result = confirm_finding(folder, CRASH, keep_stack=True)

    links = result.evidence["console_links"]
    assert any("cloudwatch" in link for link in links)
    assert any("dynamodb" in link for link in links)


def test_no_evidence_for_a_finding_that_was_not_tried(scanned, aws):
    folder = scanned(TW01)
    result = confirm_finding(folder, f"{TW01}-duplicate-warm-v1")

    path = confirm.write_result(result, folder / "report")

    assert result.evidence is None
    assert not (path.parent.parent / "evidence").exists()


def test_query_runs_again_until_the_late_lines_are_there():
    """Logs Insights can lag behind the log that the confirm run has read."""
    logs = boto3.client("logs", region_name="ap-south-1")
    stubber = Stubber(logs)
    for count in (1, 2):
        stubber.add_response("start_query", {"queryId": f"q-{count}"})
        rows = [
            [{"field": name, "value": value} for name, value in row.items()]
            for row in ROWS[:count]
        ]
        stubber.add_response(
            "get_query_results", {"status": "Complete", "results": rows}
        )
    stubber.activate()

    lines = evidence.query_invocations(
        logs, GROUP, 100, 200, expected=2, sleep=lambda _: None
    )

    assert [line["receiveCount"] for line in lines] == ["1", "2"]


def test_aws_error_in_the_query_keeps_the_proof():
    """The numbers are proven by then, and a run on AWS is not free to repeat."""
    logs = boto3.client("logs", region_name="ap-south-1")
    stubber = Stubber(logs)
    stubber.add_client_error("start_query", "AccessDeniedException", "not allowed")
    stubber.activate()

    collected = evidence.collect_evidence(
        "f", {"id-1"}, logs, GROUP, 100, ({}, {}), [], expected=1
    )

    assert collected.log_lines == []
    assert "AccessDeniedException" in collected.note
