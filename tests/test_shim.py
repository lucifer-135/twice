import importlib
import json
import os
import subprocess
import sys
import textwrap

import boto3
import pytest
from botocore.exceptions import ClientError
from runs import BENCH, REQUEST

from twice.confirm.bundle import stage_bundle
from twice.confirm.faultplan import ConfirmPlan
from twice.events import FakeContext, SqsMessage, make_event, make_record
from twice.faults import FaultKind

QUEUE_ARN = "arn:aws:sqs:ap-south-1:123456789012:trigger"


class ProcessEnded(BaseException):
    """Stands for the end of the process, which a test could not survive."""


@pytest.fixture
def load_shim(depot, monkeypatch):
    """Import the shim as Lambda does: target and plan are set before."""
    monkeypatch.syspath_prepend(str(BENCH / "handlers"))

    def end_process(status):
        raise ProcessEnded(status)

    monkeypatch.setattr(os, "_exit", end_process)

    def load(plan, target="tw01_blanket_dispatch:handler"):
        monkeypatch.setenv("TWICE_TARGET", target)
        monkeypatch.setenv("TWICE_FAULT_PLAN", plan.to_env())
        sys.modules.pop("twice.confirm.twice_shim", None)
        return importlib.import_module("twice.confirm.twice_shim")

    return load


def event(receive_count=1, role=None, ids=("m1",)):
    records = [
        make_record(SqsMessage(ref=name, message_id=name, body=REQUEST), 1, QUEUE_ARN)
        for name in ids
    ]
    for record in records:
        record["attributes"]["ApproximateReceiveCount"] = str(receive_count)
        if role:
            record["messageAttributes"]["twice-role"] = {
                "stringValue": role,
                "dataType": "String",
            }
    return make_event(records)


def context():
    return FakeContext("twice-confirm", 10, lambda: 0.0)


def blankets():
    item = boto3.client("dynamodb").get_item(
        TableName="Stock", Key={"depot_id": {"S": "d-1"}}
    )
    return int(item["Item"]["blankets"]["N"])


def log_lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_plan_survives_the_environment_variable():
    plan = ConfirmPlan(
        FaultKind.PAUSE_AFTER, call=1, on_receive_count=2, role="a", pause_ms=5000
    )

    assert ConfirmPlan.from_env(plan.to_env()) == plan


def test_shim_crashes_only_on_first_receive(load_shim):
    shim = load_shim(ConfirmPlan(FaultKind.CRASH_AFTER, call=1))

    with pytest.raises(ProcessEnded):
        shim.handler(event(receive_count=1), context())
    assert blankets() == 40

    shim.handler(event(receive_count=2), context())
    assert blankets() == 0


def test_shim_crash_before_makes_no_call(load_shim):
    shim = load_shim(ConfirmPlan(FaultKind.CRASH_BEFORE, call=1))

    with pytest.raises(ProcessEnded):
        shim.handler(event(), context())

    assert blankets() == 80


def test_shim_crash_at_end_comes_after_the_work(load_shim, capsys):
    shim = load_shim(ConfirmPlan(FaultKind.CRASH_AT_END, call=None))

    with pytest.raises(ProcessEnded):
        shim.handler(event(), context())
    assert blankets() == 40
    assert [line["twice"] for line in log_lines(capsys)] == ["invoke"]

    shim.handler(event(receive_count=2), context())
    assert [line["twice"] for line in log_lines(capsys)] == ["invoke", "end"]


def test_shim_error_raises_client_error_without_call(load_shim, capsys):
    shim = load_shim(ConfirmPlan(FaultKind.ERROR, call=1))

    with pytest.raises(ClientError) as raised:
        shim.handler(event(), context())

    assert (
        raised.value.response["Error"]["Code"]
        == "ProvisionedThroughputExceededException"
    )
    assert blankets() == 80
    assert [line["twice"] for line in log_lines(capsys)] == ["invoke", "raised"]


def test_shim_error_after_apply_makes_the_call(load_shim):
    shim = load_shim(ConfirmPlan(FaultKind.ERROR_AFTER_APPLY, call=1))

    with pytest.raises(ClientError):
        shim.handler(event(), context())

    assert blankets() == 40


def test_pause_is_only_for_the_message_with_the_role(load_shim, monkeypatch):
    pauses = []
    monkeypatch.setattr("twice.recorder.time.sleep", pauses.append)
    plan = ConfirmPlan(FaultKind.PAUSE_AFTER, call=1, role="a", pause_ms=5000)
    shim = load_shim(plan)

    shim.handler(event(), context())
    assert pauses == []
    shim.handler(event(role="a"), context())
    assert pauses == [5.0]


def test_warm_invocation_counts_its_calls_from_one(load_shim):
    shim = load_shim(ConfirmPlan(FaultKind.CRASH_AFTER, call=1, on_receive_count=2))

    shim.handler(event(receive_count=1), context())
    with pytest.raises(ProcessEnded):
        shim.handler(event(receive_count=2), context())


def test_shim_log_lines_are_pure_json(load_shim, capsys):
    shim = load_shim(ConfirmPlan(FaultKind.CRASH_AFTER, call=9))

    shim.handler(event(ids=("m1", "m2")), context())

    ids = ["m1", "m2"]
    lines = log_lines(capsys)
    # The times show whether two invocations overlapped.
    times = [line.pop("at") for line in lines]
    assert times == sorted(times) and all(isinstance(one, float) for one in times)
    assert lines == [
        {"twice": "invoke", "messageId": name, "receiveCount": 1, "batch": ids}
        for name in ids
    ] + [{"twice": "end", "messageId": name, "receiveCount": 1} for name in ids]


def test_shim_returns_what_the_handler_returns(load_shim, tmp_path, monkeypatch):
    (tmp_path / "partial_handler.py").write_text(
        "def handler(event, context):\n"
        '    return {"batchItemFailures": [{"itemIdentifier": "m1"}]}\n',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    plan = ConfirmPlan(FaultKind.CRASH_AFTER, call=1)
    shim = load_shim(plan, target="partial_handler:handler")

    response = shim.handler(event(), context())

    assert response == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_bundle_crashes_a_real_process(project, tmp_path):
    """Run the staged files alone, with a handler that tries to survive."""
    cfg = project(
        textwrap.dedent("""
            import boto3

            def handler(event, context):
                try:
                    boto3.client("sns").publish(TopicArn="arn", Message="hello")
                except BaseException:
                    pass
                finally:
                    print("cleanup")
        """)
    )
    bundle = stage_bundle(cfg, tmp_path / "bundle")
    runner = tmp_path / "runner" / "invoke.py"
    runner.parent.mkdir()
    runner.write_text(
        textwrap.dedent(f"""
            import sys
            from types import SimpleNamespace

            sys.path.insert(0, {str(bundle)!r})
            import twice
            import twice_shim

            assert twice.__file__.startswith({str(bundle)!r})
            assert "moto" not in sys.modules
            twice_shim.handler({event()!r}, SimpleNamespace(aws_request_id="1"))
        """),
        encoding="utf-8",
    )
    plan = ConfirmPlan(FaultKind.CRASH_BEFORE, call=1)
    environment = os.environ | {
        "TWICE_TARGET": "app:handler",
        "TWICE_FAULT_PLAN": plan.to_env(),
    }

    result = subprocess.run(
        [sys.executable, str(runner)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 1, result.stderr
    assert result.stderr == ""
    [line] = result.stdout.splitlines()
    assert json.loads(line)["twice"] == "invoke"
