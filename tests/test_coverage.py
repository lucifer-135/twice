import json

import pytest
from runs import REQUEST, read_json, write_scan_project

from twice.cli import main
from twice.coverage import CoverageStats, coverage_line

ZERO_FINDINGS = (
    " 0 findings means no violation in the schedules explored, "
    "not that the handler is idempotent."
)


@pytest.mark.parametrize(
    ("stats", "expected"),
    [
        (
            CoverageStats(10, 10, 20, 20, 500, False, ["two faults", "HTTP effects"]),
            "explored 10 of 10 single-fault schedules and 20 of 20 two-delivery "
            "interleavings (cap 500), over observed SDK-call sequences; "
            "not explored: two faults, HTTP effects",
        ),
        (
            CoverageStats(10, 10, 20, 20, 500, True, ["two faults", "HTTP effects"]),
            "explored 10 of 10 single-fault schedules and 20 of 20 two-delivery "
            "interleavings (cap 500), over observed SDK-call sequences, "
            "after equivalence reduction; not explored: two faults, HTTP effects",
        ),
        (
            CoverageStats(10, 10, 500, 3432, 500, False, []),
            "explored 10 of 10 single-fault schedules and 500 of 3,432 two-delivery "
            "interleavings (cap 500), over observed SDK-call sequences; "
            "not explored: none",
        ),
    ],
    ids=["everything", "reduced", "capped"],
)
def test_coverage_line_text(stats, expected):
    assert coverage_line(stats, findings=1) == expected


def test_coverage_line_zero_calls():
    stats = CoverageStats(4, 4, 0, 0, 500, False, [])

    assert coverage_line(stats, findings=1).endswith("not explored: none")
    assert coverage_line(stats, findings=0).endswith(
        f"not explored: none.{ZERO_FINDINGS}"
    )


@pytest.fixture
def scan(tmp_path, restore_process):
    """Run `twice scan` and return the coverage line of each handler."""

    def run(sources, *handlers, **options):
        config = write_scan_project(tmp_path, sources, **options)
        out = tmp_path / "report"
        main(["scan", "--config", str(config), "--out", str(out), *handlers])
        return read_json(out, "coverage.json")

    return run


def test_scan_counts_what_it_ran(scan):
    """No AWS call: a second delivery and a crash at the end, warm and cold."""
    line = scan({"app": "def handler(event, context): pass"})["app"]

    assert line.startswith("explored 4 of 4 single-fault schedules and 0 of 0")
    assert "partial batch (needs batch_size > 1 and 2 sample messages)" in line
    assert line.endswith(ZERO_FINDINGS)


def test_schedule_that_was_not_judged_is_not_explored(scan):
    source = "import urllib.request\n\ndef handler(event, context):\n"
    source += "    urllib.request.urlopen('http://example.com')\n"

    assert scan({"app": source})["app"].startswith("explored 0 of 4 single-fault")


def test_races_that_did_not_run_are_counted(scan):
    """Two deliveries with two calls each can be ordered in six ways."""
    source = """
import boto3

def handler(event, context):
    dynamodb = boto3.client("dynamodb")
    key = {"depot_id": {"S": "d-1"}}
    dynamodb.get_item(TableName="Stock", Key=key)
    dynamodb.get_item(TableName="Stock", Key=key)
"""

    assert "and 6 of 6 two-delivery interleavings" in scan({"app": source})["app"]


CLAIM = """
import json
import boto3

dynamodb = boto3.client("dynamodb")

def handler(event, context):
    request = json.loads(event["Records"][0]["body"])
    key = {"depot_id": {"S": request["depot_id"]}}
    depot = dynamodb.get_item(TableName="Stock", Key=key)["Item"]
    if "claimed_by" not in depot:
        dynamodb.update_item(
            TableName="Stock",
            Key=key,
            UpdateExpression="SET claimed_by = :volunteer",
            ExpressionAttributeValues={":volunteer": {"S": request["request_id"]}},
        )
"""
READS_AGAIN = """    elif depot["claimed_by"]["S"] != request["request_id"]:
        for _ in range(3):
            dynamodb.get_item(TableName="Stock", Key=key)
"""


def test_conflict_changes_the_coverage_line(scan, tmp_path):
    """The two given messages were tried in every order, and no others were."""
    other = json.dumps(json.loads(REQUEST) | {"request_id": "r-1002"})
    (tmp_path / "other.json").write_text(other, encoding="utf-8")
    both = 'conflict_message = "other.json"'

    plain = scan({"app": CLAIM})["app"]
    tried = scan({"app": CLAIM}, settings=both)["app"]
    capped = scan({"app": CLAIM}, settings=f"{both}\nmax_interleavings = 5")["app"]
    longer = scan({"app": CLAIM + READS_AGAIN}, settings=both)["app"]

    open_races = "races between two different messages"
    assert open_races in plain
    assert open_races not in tried
    assert "races between messages other than the two given" in tried
    assert tried.split(" single-fault")[0] == plain.split(" single-fault")[0]
    # Some orders are missing, or were tried for a part of the calls only.
    assert open_races in capped
    assert open_races in longer
