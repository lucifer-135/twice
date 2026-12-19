import os
import socket
import sys
import threading
import time
from dataclasses import replace

import pytest
from botocore.loaders import JSONFileLoader
from runs import CLOCK_START, clean, run

from twice import runner

PUT_LOG_ITEM = """
import boto3
client = boto3.client("dynamodb")

def put(key):
    client.put_item(TableName="Log", Item={"id": {"S": key}})
"""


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
    before = result.initial_snapshot.tables["Stock"]['{"depot_id": "d-1"}']
    assert before["blankets"] == 80


def test_run_keeps_the_tables_after_each_write(bench_config):
    result = run(bench_config("tw02_marker_before_dispatch"), "crash_after", call=1)

    def after(invocation, index):
        tables = result.tables_after[invocation, index]
        stock = tables["Stock"]['{"depot_id": "d-1"}']["blankets"]
        return len(tables["Requests"]), stock

    # The first call only reads, so it has no entry.
    assert list(result.tables_after) == [("i2", 2), ("i2", 3)]
    assert (after("i2", 2), after("i2", 3)) == ((1, 80), (1, 40))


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


@pytest.mark.parametrize("kind", ["duplicate", "crash_at_end"])
def test_messages_after_the_first_batch_arrive_too(project, kind):
    """The clean run handles every message, so a faulted run must get them all."""
    cfg = project(
        "def handler(event, context):\n    return event['Records'][0]['body']\n",
        bodies=["one", "two", "three"],
    )

    result = run(cfg, kind)

    crashed = [None] if kind == "crash_at_end" else ["one"]
    assert responses(result) == [*crashed, "one", "two", "three"]
    assert result.deleted == ["m1", "m2", "m3"]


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


def test_second_run_does_not_read_the_service_models_again(project, monkeypatch):
    """Reading them takes longer than the rest of a run."""
    cfg = project("def handler(event, context): pass\n")
    clean(cfg)
    read_files = []
    original = JSONFileLoader.load_file

    def note_file(loader, path):
        read_files.append(path)
        return original(loader, path)

    monkeypatch.setattr(JSONFileLoader, "load_file", note_file)
    clean(cfg)

    assert read_files == []


def test_endless_queue_stops_at_the_drain_limit(project, monkeypatch):
    """A guard against a fault in Twice itself, so the fault is made by hand."""
    monkeypatch.setattr("twice.runner.Queue.is_quiescent", lambda queue: False)

    result = clean(project("def handler(event, context): pass\n"))

    assert result.warnings == ["drain limit reached"]
    assert len(result.invocations) == 1


USE_ANOTHER_REGION = """
import boto3
client = boto3.client("dynamodb", region_name="us-east-1")

def create_resources():
    client.create_table(
        TableName="Log",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )

def handler(event, context):
    client.put_item(TableName="Log", Item={"id": {"S": "r-1001"}})
"""


def test_table_in_another_region_is_unmodeled(project):
    """The snapshot holds no table of that Region, so every run would look clean."""
    cfg = project(USE_ANOTHER_REGION)

    result = clean(replace(cfg, setup_file=cfg.entry_file))

    [reason] = result.unmodeled
    assert reason == (
        "DynamoDB in us-east-1, while this run reads ap-south-1 "
        "(set AWS_DEFAULT_REGION=us-east-1)"
    )


def test_table_in_another_region_is_judged_when_the_variable_names_it(
    project, monkeypatch
):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    cfg = project(USE_ANOTHER_REGION)

    result = clean(replace(cfg, setup_file=cfg.entry_file))

    assert result.unmodeled == []
    assert len(result.snapshot.tables["Log"]) == 1


def test_helper_imported_inside_the_handler_is_new_on_a_cold_start(project, tmp_path):
    (tmp_path / "late_helper.py").write_text("SEEN = []", encoding="utf-8")
    source = PUT_LOG_ITEM + """
def handler(event, context):
    import late_helper
    late_helper.SEEN.append(1)
    put("x")
    return len(late_helper.SEEN)
"""
    cfg = project(source)

    assert responses(run(cfg, "crash_at_end")) == [None, 1]
    assert responses(run(cfg, "crash_at_end", env="cold")) == [None, 1]
    assert responses(clean(cfg)) == [1]


WRITE_FROM_A_THREAD = PUT_LOG_ITEM + """
import threading, time

def write_late():
    time.sleep(0.3)
    put("late")

def handler(event, context):
    threading.Thread(target=write_late).start()
"""


def test_call_after_the_handler_returned_is_unmodeled(project):
    """Lambda freezes such a thread, so nobody can say whether its call happens."""
    result = clean(project(WRITE_FROM_A_THREAD))

    assert result.unmodeled == ["AWS call from a thread that outlived the handler"]


def test_thread_that_never_ends_cannot_call_aws_after_the_run(project, monkeypatch):
    monkeypatch.setattr(runner, "THREAD_LIMIT_S", 0.2)
    monkeypatch.setattr(sys, "handler_errors", [], raising=False)
    source = PUT_LOG_ITEM + """
import sys, threading, time

def write_for_ever():
    while True:
        try:
            time.sleep(0.5)
            put("late")
        except BaseException as error:
            sys.handler_errors.append(type(error).__name__)
            if len(sys.handler_errors) == 3:
                return

def handler(event, context):
    threading.Thread(target=write_for_ever, name="writer", daemon=True).start()
"""

    result = clean(project(source))
    [writer] = [one for one in threading.enumerate() if one.name == "writer"]
    writer.join(10)

    assert result.unmodeled == ["a thread of the handler that did not end"]
    assert sys.handler_errors == ["TwiceCrash"] * 3


def test_idle_thread_pool_of_a_module_is_no_problem(project):
    source = PUT_LOG_ITEM + """
from concurrent.futures import ThreadPoolExecutor
POOL = ThreadPoolExecutor()

def handler(event, context):
    POOL.submit(put, "x").result()
"""
    started = time.perf_counter()

    result = clean(project(source))

    assert result.unmodeled == []
    assert [call.operation for call in result.calls] == ["PutItem"]
    assert time.perf_counter() - started < runner.THREAD_LIMIT_S


@pytest.mark.parametrize(
    "entry",
    ["functools.partial(work, 'x')", "Worker()"],
    ids=["partial", "object with __call__"],
)
def test_handler_that_is_no_plain_function(project, entry):
    source = PUT_LOG_ITEM + f"""
import functools

def work(key, event, context):
    put(key)

class Worker:
    def __call__(self, event, context):
        put("x")

handler = {entry}
"""

    result = clean(project(source))

    assert outcomes(result) == ["returned"]
    assert [call.operation for call in result.calls] == ["PutItem"]
