import pytest

from twice.runner import run_schedule
from twice.scan import CLOCK_START, HandlerScan, Scan, ScheduleFailure
from twice.schedules import CONCURRENT, enumerate_schedules

MARKED = {"markers": ["dynamodb:Requests"]}


def scan_schedules(cfg, is_wanted):
    """Run the wanted schedules of a handler, and return their findings."""
    scan = Scan()
    handler_scan = HandlerScan(cfg, {}, scan)
    for schedule in handler_scan.list_schedules():
        if not is_wanted(schedule):
            continue
        try:
            handler_scan.run(schedule)
        except ScheduleFailure:
            # findings() returns what it found.
            pass
    assert scan.unmodeled_handlers == {}
    return scan.findings()


def scan_one_delivery_at_a_time(cfg):
    return scan_schedules(cfg, lambda schedule: schedule.kind != CONCURRENT)


def scan_races(cfg):
    return scan_schedules(cfg, lambda schedule: schedule.kind == CONCURRENT)


def list_races(cfg, clean_call_count, single_call_count=None):
    return [
        schedule
        for schedule in enumerate_schedules(cfg, clean_call_count, single_call_count)
        if schedule.kind == CONCURRENT
    ]


def run_race(cfg, number, calls):
    """Run the order with this number, for two deliveries of this many calls each."""
    return run_schedule(list_races(cfg, calls)[number - 1], cfg, CLOCK_START)


# The schedules


def test_concurrent_ids_are_unique(bench_config):
    races = list_races(bench_config("tw03_blanket_return_race"), clean_call_count=2)

    prefix = "tw03_blanket_return_race-concurrent-cold-o"
    assert [race.id for race in races] == [f"{prefix}{n}" for n in range(1, 7)]
    assert races[2].interleaving == ["i1", "i2", "i2", "i1"]


def test_batch_handler_interleaves_one_message(bench_config):
    cfg = bench_config("tw07a_batch_replay", bodies=["{}", "{}"], batch_size=2)

    races = list_races(cfg, clean_call_count=6, single_call_count=3)

    assert len(races) == 20
    assert all(step.batch == ["m1"] for race in races for step in race.steps)


def test_number_of_races_has_a_limit(bench_config):
    cfg = bench_config("tw03_blanket_return_race", max_interleavings=4)

    assert len(list_races(cfg, clean_call_count=2)) == 4


def test_handler_without_calls_has_no_race(blanket_dispatch):
    assert list_races(blanket_dispatch, clean_call_count=0) == []


# The runs


def test_both_deliveries_run_in_the_order_of_the_schedule(bench_config):
    run = run_race(bench_config("tw03_blanket_return_race"), number=3, calls=2)

    assert [call.invocation for call in run.calls] == ["i1", "i2", "i2", "i1"]
    assert [log.id for log in run.invocations] == ["i1", "i2"]
    assert [log.receive_counts for log in run.invocations] == [{"m1": 1}, {"m1": 1}]
    assert run.deleted == ["m1"]


def test_failed_delivery_of_a_race_comes_back(project):
    """The delivery that loses the race fails, and the queue sends it again."""
    source = """
import boto3
from botocore.exceptions import ClientError

dynamodb = boto3.client("dynamodb")

def handler(event, context):
    count = event["Records"][0]["attributes"]["ApproximateReceiveCount"]
    try:
        dynamodb.put_item(
            TableName="Log",
            Item={"id": {"S": "done"}},
            ConditionExpression="attribute_not_exists(id)",
        )
    except ClientError:
        if count == "1":
            raise
"""
    run = run_race(project(source), number=1, calls=1)

    assert [(log.id, log.outcome) for log in run.invocations] == [
        ("i1", "returned"),
        ("i2", "raised"),
        ("i3", "returned"),
    ]
    assert run.invocations[2].receive_counts == {"m1": 2}


def test_each_delivery_has_its_own_modules(project, tmp_path):
    """Two Lambda environments share no memory, not even that of helper modules."""
    (tmp_path / "memory.py").write_text("seen = []", encoding="utf-8")
    source = """
import boto3
from memory import seen

dynamodb = boto3.client("dynamodb")

def handler(event, context):
    seen.append(1)
    name = context.aws_request_id
    item = {"id": {"S": name}, "seen": {"N": str(len(seen))}}
    dynamodb.put_item(TableName="Log", Item=item)
"""
    run = run_race(project(source), number=1, calls=1)

    items = [call.params["Item"] for call in run.calls]
    assert [item["seen"]["N"] for item in items] == ["1", "1"]
    assert items[0]["id"] != items[1]["id"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_unknown_thread_in_concurrent_run_is_unmodeled(project):
    """Nothing says which of the two deliveries a thread of the handler belongs to."""
    source = """
import threading
import boto3

dynamodb = boto3.client("dynamodb")

def write():
    dynamodb.put_item(TableName="Log", Item={"id": {"S": "done"}})

def handler(event, context):
    thread = threading.Thread(target=write)
    thread.start()
    thread.join()
"""
    run = run_race(project(source), number=1, calls=1)

    assert run.unmodeled == ["call from an unknown thread"]


def test_race_that_never_ends_is_not_judged(project, monkeypatch):
    monkeypatch.setattr("twice.runner.CONCURRENT_TIMEOUT_S", 0.2)
    source = """
import boto3

dynamodb = boto3.client("dynamodb")

def handler(event, context):
    dynamodb.put_item(TableName="Log", Item={"id": {"S": "done"}})
    while event["Records"][0]["attributes"]["ApproximateReceiveCount"] == "1":
        pass
"""
    run = run_race(project(source), number=1, calls=1)

    assert run.unmodeled == ["two deliveries at once did not end within 0.2 s"]


# The findings


def test_tw03_sequential_schedules_are_clean(bench_config):
    """The handler passes every test that delivers one message after the other."""
    cfg = bench_config("tw03_blanket_return_race")

    assert scan_one_delivery_at_a_time(cfg) == []


def test_tw03_race_caught(bench_config):
    """It doubles the return in each order where both read before either writes."""
    findings = scan_races(bench_config("tw03_blanket_return_race"))

    orders = [finding.schedule_id[-2:] for finding in findings]
    assert orders == ["o3", "o4", "o5", "o6"]
    assert {(one.verdict, one.resource, one.tw_id) for one in findings} == {
        ("DUPLICATED", "dynamodb:Stock", "TW03")
    }


def test_tw03_fixed_twin_has_no_violation(bench_config):
    assert scan_races(bench_config("tw03_blanket_return_race_fixed")) == []


def test_tw04_cold_duplicates_warm_does_not(bench_config):
    findings = scan_one_delivery_at_a_time(bench_config("tw04_warm_cache_dedup"))

    by_schedule = {finding.schedule_id: finding for finding in findings}
    cold = by_schedule["tw04_warm_cache_dedup-duplicate-cold"]
    assert (cold.verdict, cold.tw_id) == ("DUPLICATED", "TW04")
    assert "tw04_warm_cache_dedup-duplicate-warm" not in by_schedule


@pytest.mark.parametrize(
    ("name", "settings", "resource", "tw_id"),
    [
        # Two environments at once never share memory, so the cache is not the reason.
        ("tw04_warm_cache_dedup", {}, "dynamodb:Stock", "TW01"),
        ("tw06_notify_before_commit", MARKED, "sns:drive-events", "TW06"),
        # The obvious fix of a crash leaves a race open.
        ("tw02_marker_before_dispatch", MARKED, "dynamodb:Stock", "TW03"),
    ],
)
def test_hazard_of_other_handlers_in_a_race(
    bench_config, name, settings, resource, tw_id
):
    findings = scan_races(bench_config(name, **settings))

    assert {(one.verdict, one.resource, one.tw_id) for one in findings} == {
        ("DUPLICATED", resource, tw_id)
    }
