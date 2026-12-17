import os
import socket
from datetime import datetime
from pathlib import Path

import pytest

from twice.config import HandlerConfig
from twice.runner import run_clean, run_schedule
from twice.schedules import enumerate_schedules

BENCH = Path(__file__).parent.parent / "bench"
CLOCK_START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")
REQUEST = '{"request_id": "r-1001", "depot_id": "d-1", "quantity": 40}'

PUT_LOG_ITEM = """
import boto3
client = boto3.client("dynamodb")

def put(key):
    client.put_item(TableName="Log", Item={"id": {"S": key}})
"""

CREATE_LOG_TABLE = """
import boto3

def create_resources():
    boto3.client("dynamodb").create_table(
        TableName="Log",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
"""


@pytest.fixture
def project(tmp_path, restore_process):
    """Build the config of a handler whose source is given as text."""

    def write(source, **settings):
        (tmp_path / "app.py").write_text(source, encoding="utf-8")
        (tmp_path / "setup_aws.py").write_text(CREATE_LOG_TABLE, encoding="utf-8")
        return HandlerConfig(
            name="app",
            entry_file=tmp_path / "app.py",
            entry_function="handler",
            setup_file=tmp_path / "setup_aws.py",
            setup_function="create_resources",
            bodies=settings.pop("bodies", [REQUEST]),
            root=tmp_path,
            **settings,
        )

    return write


@pytest.fixture
def blanket_dispatch(restore_process):
    return HandlerConfig(
        name="tw01_blanket_dispatch",
        entry_file=BENCH / "handlers" / "tw01_blanket_dispatch.py",
        entry_function="handler",
        setup_file=BENCH / "setup_depot.py",
        setup_function="create_resources",
        bodies=[REQUEST],
        root=BENCH,
    )


def run(cfg, kind, env="warm", call=None):
    """Run the one enumerated schedule with this kind, environment and call."""
    suffix = f"-k{call}" if call else ""
    [schedule] = [
        schedule
        for schedule in enumerate_schedules(cfg, clean_call_count=call or 0)
        if schedule.id == f"{cfg.name}-{kind}-{env}{suffix}"
    ]
    return run_schedule(schedule, cfg, CLOCK_START)


def clean(cfg):
    return run_clean(cfg, CLOCK_START, f"{cfg.name}-clean-a")


def blankets_left(result):
    return result.snapshot.tables["Stock"]['{"depot_id": "d-1"}']["blankets"]


def outcomes(result):
    return [invocation.outcome for invocation in result.invocations]


def responses(result):
    return [invocation.response for invocation in result.invocations]


def test_clean_run_blanket_dispatch(blanket_dispatch):
    result = clean(blanket_dispatch)

    assert result.schedule_id == "tw01_blanket_dispatch-clean-a"
    assert blankets_left(result) == 40
    assert result.deleted == ["m1"]
    assert result.dlq == []
    assert outcomes(result) == ["returned"]
    assert [call.operation for call in result.calls] == ["UpdateItem"]
    assert result.warnings == result.unmodeled == []


def test_clean_run_delivers_every_sample_message_in_batches(project):
    cfg = project(
        "def handler(event, context):\n    return len(event['Records'])\n",
        bodies=["one", "two", "three"],
        batch_size=2,
    )

    result = clean(cfg)

    assert responses(result) == [2, 1]
    assert result.deleted == ["m1", "m2", "m3"]


def test_crash_after_then_redelivery_blanket_dispatch(blanket_dispatch):
    result = run(blanket_dispatch, "crash_after", call=1)

    first, second = result.invocations
    assert (first.outcome, first.receive_counts) == ("crashed", {"m1": 1})
    assert (second.outcome, second.receive_counts) == ("returned", {"m1": 2})
    assert second.started_at - first.started_at == 30
    assert blankets_left(result) == 0
    assert result.deleted == ["m1"]


def test_crash_at_end_redelivers(blanket_dispatch):
    result = run(blanket_dispatch, "crash_at_end")

    assert outcomes(result) == ["crashed", "returned"]
    assert blankets_left(result) == 0


def test_duplicate_after_success_uses_receive_count_1(blanket_dispatch):
    result = run(blanket_dispatch, "duplicate")

    first, second = result.invocations
    assert outcomes(result) == ["returned", "returned"]
    assert first.receive_counts == second.receive_counts == {"m1": 1}
    assert second.started_at - first.started_at == 30
    assert blankets_left(result) == 0
    assert result.deleted == ["m1"]


def test_always_failing_handler_ends_in_dlq(project):
    result = clean(project("def handler(event, context):\n    raise ValueError\n"))

    assert outcomes(result) == ["raised"] * 3
    assert result.invocations[0].exception_type == "ValueError"
    assert result.dlq == ["m1"]
    assert result.deleted == []


def test_swallowed_crash_is_treated_as_crash(project):
    source = """
def handler(event, context):
    try:
        put("a")
    except:
        pass
"""
    result = run(project(PUT_LOG_ITEM + source), "crash_after", call=1)

    assert outcomes(result) == ["crashed", "returned"]
    assert result.warnings == ["handler swallowed a simulated crash"]


def test_handler_that_exits_the_process_counts_as_crashed(project):
    result = clean(project("import sys\ndef handler(event, context):\n    sys.exit(1)\n"))

    assert outcomes(result) == ["crashed"] * 3
    assert result.dlq == ["m1"]


COUNTER = """
COUNT = 0

def handler(event, context):
    global COUNT
    COUNT += 1
"""


@pytest.mark.parametrize(("env", "expected"), [("cold", [1, 1]), ("warm", [1, 2])])
def test_cold_env_reimports_per_delivery(project, env, expected):
    cfg = project(COUNTER + "    return COUNT\n")

    assert responses(run(cfg, "duplicate", env)) == expected


def test_crash_resets_warm_module(project):
    cfg = project(PUT_LOG_ITEM + COUNTER + "    put('a')\n    return COUNT\n")

    assert responses(run(cfg, "crash_after", call=1)) == [None, 1]


def test_plain_exception_keeps_warm_module(project):
    cfg = project(PUT_LOG_ITEM + COUNTER + "    put('a')\n    return COUNT\n")

    result = run(cfg, "error", call=1)

    assert outcomes(result) == ["raised", "returned"]
    assert responses(result) == [None, 2]


def test_timeout_after_gives_zero_remaining_time(project):
    source = """
import os

def handler(event, context):
    put("a")
    os.environ["REMAINING"] = str(context.get_remaining_time_in_millis())
    client.put_item(
        TableName="Log",
        Item={"id": {"S": "remaining"}, "ms": {"N": os.environ["REMAINING"]}},
    )
"""
    cfg = project(PUT_LOG_ITEM + source, max_receive_count=1)

    result = run(cfg, "timeout_after", call=1)

    assert outcomes(result) == ["crashed"]
    assert result.snapshot.tables["Log"]['{"id": "remaining"}']["ms"] == 0


def test_return_after_the_deadline_is_still_a_timeout(project):
    cfg = project(PUT_LOG_ITEM + "def handler(event, context):\n    put('a')\n")

    result = run(cfg, "timeout_after", call=1)

    first, second = result.invocations
    assert outcomes(result) == ["crashed", "returned"]
    # 10 s until the deadline, then the 30 s visibility timeout.
    assert second.started_at - first.started_at == 40


def test_record_carries_the_time_it_was_sent(project):
    cfg = project(
        "def handler(event, context):\n    return event['Records'][0]['attributes']\n"
    )

    [attributes] = responses(clean(cfg))

    sent_at = str(round(CLOCK_START.timestamp() * 1000))
    assert attributes == {
        "SentTimestamp": sent_at,
        "ApproximateFirstReceiveTimestamp": sent_at,
        "ApproximateReceiveCount": "1",
    }


def test_http_call_is_unmodeled(project):
    source = """
import urllib.request

def handler(event, context):
    try:
        urllib.request.urlopen("http://example.com")
    except OSError:
        pass
"""
    lookup, connect = socket.getaddrinfo, socket.socket.connect

    result = clean(project(source))

    assert result.unmodeled == ["example.com:80"]
    assert (socket.getaddrinfo, socket.socket.connect) == (lookup, connect)


def test_connection_to_an_address_is_unmodeled(project):
    source = """
import socket

def handler(event, context):
    try:
        socket.create_connection(("192.0.2.1", 5432))
    except OSError:
        pass
"""
    assert clean(project(source)).unmodeled == ["192.0.2.1:5432"]


def test_asyncio_handler_is_modeled(project):
    """On Windows an event loop connects to itself, which is not a network call."""
    source = """
import asyncio

async def work():
    return "done"

def handler(event, context):
    return asyncio.run(work())
"""
    result = clean(project(source))

    assert responses(result) == ["done"]
    assert result.unmodeled == []


def test_call_that_twice_cannot_judge_is_unmodeled(project):
    source = """
import boto3

def handler(event, context):
    boto3.client("sns").create_topic(Name="drive-events")
"""
    assert clean(project(source)).unmodeled == ["sns CreateTopic"]


def test_operation_missing_from_moto_is_unmodeled_even_when_swallowed(project):
    source = """
import boto3

def handler(event, context):
    try:
        boto3.client("dynamodb").describe_table_replica_auto_scaling(TableName="Log")
    except Exception:
        pass
"""
    assert clean(project(source)).unmodeled == [
        "dynamodb DescribeTableReplicaAutoScaling"
    ]


READ_REGIONS = """
import os
import boto3

def handler(event, context):
    boto3.client("dynamodb")
    return [os.environ["AWS_REGION"], os.environ["AWS_DEFAULT_REGION"]]
"""


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ({}, "ap-south-1"),
        ({"AWS_DEFAULT_REGION": "eu-west-1"}, "eu-west-1"),
        ({"AWS_REGION": "eu-west-1"}, "eu-west-1"),
    ],
)
def test_region_set_when_missing(project, monkeypatch, configured, expected):
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    for name, region in configured.items():
        monkeypatch.setenv(name, region)
    environment = dict(os.environ)

    result = clean(project(READ_REGIONS))

    assert responses(result) == [[expected, expected]]
    assert dict(os.environ) == environment


def test_profile_that_is_not_configured_does_not_matter(project, monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "does-not-exist")

    assert outcomes(clean(project(READ_REGIONS))) == ["returned"]
    assert os.environ["AWS_PROFILE"] == "does-not-exist"


def test_endless_queue_stops_at_the_drain_limit(project, monkeypatch):
    """A guard against a fault in Twice itself, so the fault is made by hand."""
    monkeypatch.setattr("twice.runner.Queue.is_quiescent", lambda queue: False)

    result = clean(project("def handler(event, context): pass\n"))

    assert result.warnings == ["drain limit reached"]
    assert len(result.invocations) == 1
