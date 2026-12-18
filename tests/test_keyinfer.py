import json
from dataclasses import replace

from runs import CLOCK_START, clean

from twice.keyinfer import POWERTOOLS_JMESPATH_TEMPLATE, infer_business_key
from twice.oracle import DUPLICATED
from twice.runner import run_schedule
from twice.scan import HandlerScan, Scan, ScheduleFailure
from twice.schedules import PRODUCER_RETRY, enumerate_schedules

TWO_KEYS = '''
import json, os
import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        for field in ("request_id", "order_id"):
            dynamodb.put_item(
                TableName=os.environ["REQUESTS_TABLE"],
                Item={"request_id": {"S": request[field]}},
                ConditionExpression="attribute_not_exists(request_id)",
            )
'''

LOW_INFORMATION = '''
import json, os
import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        dynamodb.put_item(
            TableName=os.environ["REQUESTS_TABLE"],
            Item={
                "request_id": {"S": "fixed-key"},
                "amount": {"N": str(request["amount"])},
                "flag": {"BOOL": request["flag"]},
            },
            ConditionExpression="attribute_not_exists(request_id)",
        )
'''

NO_CALLS = '''
def handler(event, context):
    return None
'''


def _write_handler(tmp_path, bench_config, source, **settings):
    path = tmp_path / "handler.py"
    path.write_text(source, encoding="utf-8")
    cfg = bench_config("own", **settings)
    return replace(cfg, entry_file=path, root=tmp_path)


def test_infers_request_id(bench_config):
    cfg = bench_config("tw01_blanket_dispatch_fixed")

    inference = infer_business_key(clean(cfg), cfg.bodies)

    assert inference.chosen == "request_id"
    assert inference.jmespath == "powertools_json(body).request_id"
    assert inference.abstained_reason is None
    best = inference.candidates[0]
    assert (best.path, best.score) == ("request_id", 3)
    assert any("condition" in line for line in best.evidence)


def test_jmespath_comes_from_one_template():
    assert POWERTOOLS_JMESPATH_TEMPLATE == "powertools_json(body).{path}"


def test_abstains_on_tie(tmp_path, bench_config):
    body = '{"request_id": "r-1001", "order_id": "o-5001"}'
    cfg = _write_handler(tmp_path, bench_config, TWO_KEYS, bodies=[body])

    inference = infer_business_key(clean(cfg), cfg.bodies)

    assert inference.chosen is None
    assert inference.jmespath is None
    assert "request_id" in inference.abstained_reason
    assert "order_id" in inference.abstained_reason


def test_ignores_low_information_values(tmp_path, bench_config):
    body = '{"amount": 1, "flag": true}'
    cfg = _write_handler(tmp_path, bench_config, LOW_INFORMATION, bodies=[body])

    inference = infer_business_key(clean(cfg), cfg.bodies)

    assert inference.candidates == []
    assert inference.chosen is None


def test_non_json_body_gives_no_candidates(bench_config):
    cfg = bench_config("tw01_blanket_dispatch_fixed")

    inference = infer_business_key(clean(cfg), ["plain text, not JSON"])

    assert inference.candidates == []
    assert inference.chosen is None
    assert inference.abstained_reason


def test_producer_retry_uses_the_same_body_and_a_new_message_id(bench_config):
    cfg = bench_config("tw01_blanket_dispatch_fixed")

    retries = [
        schedule
        for schedule in enumerate_schedules(cfg, clean_call_count=1)
        if schedule.kind == PRODUCER_RETRY
    ]

    assert [schedule.env for schedule in retries] == ["warm", "cold"]
    for schedule in retries:
        first, retry = schedule.messages[:2]
        assert retry.body_index == first.body_index
        assert retry.message_id == f"{first.message_id}-retry"
    assert retries[0].interleaving is None
    assert retries[1].interleaving


def test_no_producer_retry_without_calls(bench_config):
    cfg = bench_config("tw01_blanket_dispatch_fixed")

    kinds = {s.kind for s in enumerate_schedules(cfg, clean_call_count=0)}

    assert PRODUCER_RETRY not in kinds


def test_correct_handler_passes_producer_retry(bench_config):
    cfg = bench_config("tw05_business_key_fixed")
    scan = Scan()
    handler_scan = HandlerScan(cfg, {}, scan)

    for schedule in handler_scan.list_schedules():
        if schedule.kind == PRODUCER_RETRY:
            handler_scan.run(schedule)


def test_tw05_proven_by_producer_retry(bench_config):
    cfg = bench_config("tw05_messageid_dedup")
    scan = Scan()
    handler_scan = HandlerScan(cfg, {}, scan)
    schedules = handler_scan.list_schedules()

    failed_kinds = set()
    for schedule in schedules:
        try:
            handler_scan.run(schedule)
        except ScheduleFailure:
            failed_kinds.add(schedule.kind)

    assert failed_kinds == {PRODUCER_RETRY}
    proven = [f for f in scan.findings() if f.verdict == DUPLICATED]
    assert proven
    assert {f.tw_id for f in proven} == {"TW05"}
    # The second messageId also leaves a second mark in Dedup.
    assert "dynamodb:Stock" in {f.resource for f in proven}


def test_producer_retry_runs_both_messages(bench_config):
    cfg = bench_config("tw05_messageid_dedup")
    [warm] = [
        s
        for s in enumerate_schedules(cfg, clean_call_count=1)
        if (s.kind, s.env) == (PRODUCER_RETRY, "warm")
    ]

    run = run_schedule(warm, cfg, CLOCK_START)

    stock = run.snapshot.tables["Stock"][json.dumps({"depot_id": "d-1"})]
    assert stock["blankets"] == 0
    assert len(run.invocations) == 2


def test_item_key_alone_is_not_proposed(bench_config):
    cfg = bench_config("tw05_messageid_dedup")

    inference = infer_business_key(clean(cfg), cfg.bodies)

    assert inference.chosen is None
    assert [c.path for c in inference.candidates] == ["depot_id"]
    assert "condition" in inference.abstained_reason


def test_scan_writes_the_inference_and_suggests_a_chosen_key(bench_config, tmp_path):
    scan = Scan()
    for name in ("tw05_messageid_dedup", "tw01_blanket_dispatch_fixed"):
        handler_scan = HandlerScan(bench_config(name), {}, scan)
        for schedule in handler_scan.list_schedules():
            if schedule.kind == PRODUCER_RETRY:
                try:
                    handler_scan.run(schedule)
                except ScheduleFailure:
                    pass

    scan.write(tmp_path / "report", tmp_path)

    keys = json.loads((tmp_path / "report/business_keys.json").read_text())
    assert keys["tw01_blanket_dispatch_fixed"]["chosen"] == "request_id"
    assert keys["tw05_messageid_dedup"]["chosen"] is None
    lines = list(scan.describe())
    [advice] = [line for line in lines if "event_key_jmespath" in line]
    assert "tw05_messageid_dedup" in advice
    assert "could not tell" in advice
