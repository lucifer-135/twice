import json
import logging
import shutil
from dataclasses import asdict, replace
from types import SimpleNamespace

import boto3
import pytest
from botocore.stub import Stubber
from fake_aws import FakeAws
from runs import BENCH, REQUEST, bench_source, read_json, write_scan_project

from twice.cli import main
from twice.config import load_config
from twice.confirm import run as confirm
from twice.confirm import stack
from twice.confirm.faultplan import ConfirmPlan
from twice.confirm.local_setup import LocalSetup
from twice.confirm.stack import Attempt, PlannedMessage, read_log, read_outputs
from twice.faults import FaultKind
from twice.outcomes import Outcome
from twice.redact import redact_strings, redact_text
from twice.schedules import MessageSpec, Schedule, Step

REQUESTS_ARE_MARKERS = 'markers = ["dynamodb:Requests"]'
TW01 = "tw01_blanket_dispatch"
TW02 = "tw02_marker_before_dispatch"
TW06 = "tw06_notify_before_commit"
NAME = "twice-confirm-tw01-blanket-dispatch"
CRASH = f"{TW01}-crash_after-warm-k1-v1"

DISPATCH_WITH_A_TIMESTAMP = """
import json
import os
import time
import boto3

def handler(event, context):
    request = json.loads(event["Records"][0]["body"])
    boto3.client("dynamodb").update_item(
        TableName=os.environ["STOCK_TABLE"],
        Key={"depot_id": {"S": request["depot_id"]}},
        UpdateExpression="ADD blankets :change SET updated_at = :now",
        ExpressionAttributeValues={
            ":change": {"N": "-40"},
            ":now": {"N": str(int(time.time()))},
        },
    )
"""


@pytest.fixture
def aws(monkeypatch, restore_process):
    fake = FakeAws(monkeypatch)
    yield fake
    fake.close()


@pytest.fixture(scope="module")
def finished_scans():
    """Reports by what was scanned, because many tests start from the same one."""
    return {}


@pytest.fixture
def scanned(tmp_path, tmp_path_factory, restore_process, finished_scans):
    """Scan one handler, and return the folder of its project."""

    def scan(name, source=None, settings="", messages=(REQUEST,)):
        source = source or bench_source(name)
        wanted = (name, source, settings, messages)
        if wanted not in finished_scans:
            folder = tmp_path_factory.mktemp("scan")
            config = write_scan_project(
                folder, {name: source}, settings=settings, messages=messages
            )
            main(["scan", "--config", str(config), "--out", str(folder / "report")])
            finished_scans[wanted] = folder
        return shutil.copytree(finished_scans[wanted], tmp_path / "project")

    return scan


def confirm_finding(folder, finding_id, **options):
    config = load_config(folder / "twice.toml")
    return confirm.run_confirm(finding_id, folder / "report", config, **options)


def edit_finding(folder, finding_id, **changes):
    path = folder / "report" / "findings.json"
    findings = read_json(path)
    for finding in findings:
        if finding["id"] == finding_id:
            finding.update(changes)
    path.write_text(json.dumps(findings), encoding="utf-8")


# Whole runs against the stand-in for AWS.


def test_status_confirmed_when_numbers_match(scanned, aws):
    folder = scanned(TW01)

    result = confirm_finding(folder, CRASH)

    assert result.status == "CONFIRMED"
    assert result.aws_numbers["Stock d-1 blankets"] == 0
    assert result.local_clean["Stock d-1 blankets"] == 40
    assert result.aws_numbers == result.local_faulted
    assert result.receive_count_2_seen
    assert result.last_delivery_matches
    assert (result.aws_dlq_count, result.local_dlq_count) == (0, 0)
    assert result.stack_name == "twice-confirm-tw01-blanket-dispatch"
    assert result.region == "ap-south-1"


def test_status_not_reproduced_when_numbers_equal_clean(scanned, aws):
    folder = scanned(TW01)

    def give_back_blankets(messages):
        """Undo the first dispatch, as if the crash had come before it."""
        if messages[0]["Attributes"]["ApproximateReceiveCount"] == "2":
            stock = boto3.resource("dynamodb").Table(f"{NAME}-Stock")
            stock.put_item(Item={"depot_id": "d-1", "blankets": 80})

    aws.before_delivery = give_back_blankets

    result = confirm_finding(folder, CRASH)

    assert result.status == "NOT_REPRODUCED"
    assert result.aws_numbers == result.local_clean


def test_lost_effect_is_confirmed(scanned, aws):
    folder = scanned(TW02, settings=REQUESTS_ARE_MARKERS)

    result = confirm_finding(folder, f"{TW02}-crash_after-warm-k2-v1")

    assert result.status == "CONFIRMED"
    assert result.aws_numbers["Stock d-1 blankets"] == 80


def test_notifications_are_counted(scanned, aws):
    folder = scanned(TW06, settings=REQUESTS_ARE_MARKERS)

    result = confirm_finding(folder, f"{TW06}-crash_after-warm-k2-v1")

    assert result.status == "CONFIRMED"
    assert result.aws_numbers["drive-events notifications"] == 2


def test_fault_hits_only_the_messages_that_it_hit_locally(scanned, aws):
    """Locally the second message arrives later and meets no fault."""
    second = REQUEST.replace("r-1001", "r-1002").replace("d-1", "d-2")
    folder = scanned(TW01, messages=(REQUEST, second))

    result = confirm_finding(folder, CRASH)

    assert result.status == "CONFIRMED"
    assert result.aws_numbers["Stock d-2 blankets"] == 40


def test_masked_values_do_not_block_confirm(scanned, aws):
    folder = scanned("app", source=DISPATCH_WITH_A_TIMESTAMP)

    result = confirm_finding(folder, "app-crash_after-warm-k1-v1")

    assert result.status == "CONFIRMED"
    assert "Stock d-1 updated_at" not in result.aws_numbers


def test_stack_is_deployed_and_deleted(scanned, aws):
    folder = scanned(TW01)

    confirm_finding(folder, CRASH, region="eu-west-1")

    deploy, delete = aws.sam_commands
    assert deploy[0] == "deploy"
    assert "--resolve-s3" in deploy
    assert "--no-confirm-changeset" in deploy
    assert deploy[deploy.index("--region") + 1] == "eu-west-1"
    assert deploy[deploy.index("--capabilities") + 1] == "CAPABILITY_IAM"
    assert delete == [
        "delete", "--stack-name", NAME, "--no-prompts", "--region", "eu-west-1",
    ]  # fmt: skip


def test_kept_stack_is_not_deleted(scanned, aws):
    confirm_finding(scanned(TW01), CRASH, keep_stack=True)

    assert [command[0] for command in aws.sam_commands] == ["deploy"]


def test_stack_is_deleted_after_an_error(scanned, aws, monkeypatch):
    def fail(*arguments):
        raise stack.ConfirmError("broken")

    monkeypatch.setattr(stack.ConfirmStack, "run", fail)

    with pytest.raises(stack.ConfirmError, match="broken"):
        confirm_finding(scanned(TW01), CRASH)

    assert [command[0] for command in aws.sam_commands] == ["deploy", "delete"]


def test_only_twice_confirm_stacks_are_deleted(monkeypatch):
    commands = []
    monkeypatch.setattr(stack, "run_sam", lambda *command: commands.append(command))

    with pytest.raises(ValueError, match="garmi-check"):
        stack.delete_stack("garmi-check", "ap-south-1")

    assert commands == []


# What cannot be confirmed. Nothing is deployed then.


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"resource": "s3:photos"}, "s3:photos"),
        ({"resource": "events:default"}, "events:default"),
        ({"verdict": "RISK"}, "no number"),
    ],
)
def test_not_confirmable_for_s3_finding(scanned, aws, changes, reason):
    folder = scanned(TW01)
    edit_finding(folder, CRASH, **changes)

    result = confirm_finding(folder, CRASH)

    assert result.status == "NOT_CONFIRMABLE"
    assert reason in result.note
    assert aws.sam_commands == []


@pytest.mark.parametrize("schedule", ["duplicate-warm", "timeout_after-warm-k1"])
def test_not_confirmable_for_duplicate_timeout_and_risk_findings(
    scanned, aws, schedule
):
    folder = scanned(TW01)
    edit_finding(folder, CRASH, schedule_id=f"{TW01}-{schedule}")

    assert confirm_finding(folder, CRASH).status == "NOT_CONFIRMABLE"
    assert aws.sam_commands == []


def test_not_confirmable_for_python_env_handler(scanned, aws):
    folder = scanned(TW01)
    config = load_config(folder / "twice.toml")
    config.handlers[TW01] = replace(config.handlers[TW01], python_env="pt1266")

    result = confirm.run_confirm(CRASH, folder / "report", config)

    assert (result.status, aws.sam_commands) == ("NOT_CONFIRMABLE", [])


def test_not_confirmable_for_unbundled_package(scanned, aws):
    source = "import aws_lambda_powertools\n" + bench_source(TW01)
    folder = scanned(TW01, source=source)

    result = confirm_finding(folder, CRASH)

    assert (result.status, aws.sam_commands) == ("NOT_CONFIRMABLE", [])
    assert "aws_lambda_powertools" in result.note


def test_not_confirmable_when_numbers_do_not_differ(scanned, aws):
    folder = scanned(TW01)
    outcomes = folder / "report" / "outcomes"
    crash = outcomes / f"{TW01}-crash_after-warm-k1.json"
    clean = read_json(outcomes / f"{TW01}-clean-a.json")
    crash.write_text(
        json.dumps(read_json(crash) | {"numbers": clean["numbers"]}), encoding="utf-8"
    )

    result = confirm_finding(folder, CRASH)

    assert (result.status, aws.sam_commands) == ("NOT_CONFIRMABLE", [])


def test_not_confirmable_when_the_handler_gets_no_table_name(scanned, aws):
    """The stack gives its tables other names, so a fixed one leads nowhere."""
    source = bench_source(TW01).replace('os.environ["STOCK_TABLE"]', '"Stock"')
    setup = (BENCH / "setup_depot.py").read_text(encoding="utf-8")
    folder = scanned(TW01, source=source)
    (folder / "setup_depot.py").write_text(
        setup.replace('os.environ["STOCK_TABLE"] = "Stock"', ""), encoding="utf-8"
    )

    result = confirm_finding(folder, CRASH)

    assert (result.status, aws.sam_commands) == ("NOT_CONFIRMABLE", [])
    assert "Stock" in result.note


def test_unknown_finding_is_an_error(scanned, aws):
    with pytest.raises(stack.ConfirmError, match="no finding nothing-v1"):
        confirm_finding(scanned(TW01), "nothing-v1")


# The fault plan and the messages of a schedule.


def concurrent_schedule(interleaving):
    return Schedule(
        id="h-concurrent-cold-o3",
        handler="h",
        kind="concurrent",
        env="cold",
        messages=[MessageSpec("m1", 0, "m1-a")],
        steps=[Step("deliver", name, ["m1"]) for name in ("i1", "i2")],
        interleaving=interleaving,
    )


@pytest.mark.parametrize(
    ("interleaving", "call"),
    [(["i1", "i2", "i2", "i1"], 1), (["i2", "i2", "i1", "i1"], 2)],
)
def test_tw03_plan_values(interleaving, call):
    plan = confirm.plan_fault(concurrent_schedule(interleaving), timeout_seconds=10)

    assert plan == ConfirmPlan(
        FaultKind.PAUSE_AFTER, call=call, role="a", pause_ms=5000
    )


def test_tw03_sends_the_same_body_twice():
    schedule = concurrent_schedule(["i2", "i1", "i1", "i2"])
    deliveries = [
        {"invocation": "i1", "receive_counts": {"m1": 1}, "outcome": "raised"},
        {"invocation": "i2", "receive_counts": {"m1": 1}, "outcome": "returned"},
    ]

    messages = confirm.plan_messages(schedule, deliveries, ["body"])

    # i2 makes the first call, so its message is the one that pauses.
    assert messages == [
        PlannedMessage("body", role="a", receive_count=1, returned=True),
        PlannedMessage("body", role=None, receive_count=1, returned=False),
    ]


# The verdict on constructed attempts.


def outcome(numbers, dlq_count=0):
    return Outcome(
        schedule_id="s",
        verdicts=[],
        start={},
        numbers=numbers,
        exactly_once=["dynamodb:Stock"],
        dlq_count=dlq_count,
        calls=[],
        deliveries=[],
        masked=[],
        multiset_tables=[],
    )


def line(kind, message="id-1", receive_count=1, batch=("id-1",)):
    values = {"twice": kind, "messageId": message, "receiveCount": receive_count}
    return values | ({"batch": list(batch)} if kind == "invoke" else {})


FIRST_CRASHES = [line("invoke"), line("invoke", receive_count=2)]
SECOND_ENDS = [*FIRST_CRASHES, line("end", receive_count=2)]
RETRIED = {"id-1": PlannedMessage("b", role="a", receive_count=2, returned=True)}


def attempt(blankets, lines=SECOND_ENDS, dlq_count=0, sent=RETRIED, completed=True):
    return Attempt(
        sent=sent,
        lines=lines,
        completed=completed,
        tables={"Stock": {'{"depot_id": "d-1"}': {"depot_id": "d-1", "n": blankets}}},
        outbound_counts={},
        dlq_count=dlq_count,
    )


def is_confirmed(one_attempt, faulted=80, clean=40, kind="crash_after"):
    local = outcome({"Stock d-1 n": faulted})
    reference = outcome({"Stock d-1 n": clean})
    return confirm.compare(one_attempt, kind, local, reference).status == "CONFIRMED"


def test_matching_attempt_is_confirmed():
    assert is_confirmed(attempt(80))
    assert not is_confirmed(attempt(40))
    assert not is_confirmed(attempt(0))


def test_number_that_a_clean_run_gives_too_proves_nothing():
    assert not is_confirmed(attempt(80), faulted=80, clean=80)


def test_lost_not_confirmed_when_dlq_count_differs():
    assert not is_confirmed(attempt(80, dlq_count=1))


def test_lost_not_confirmed_without_last_end_line():
    assert not is_confirmed(attempt(80, lines=FIRST_CRASHES))


def test_not_confirmed_when_the_last_delivery_should_have_failed():
    failing = {"id-1": replace(RETRIED["id-1"], returned=False)}

    assert is_confirmed(attempt(80, lines=FIRST_CRASHES, sent=failing))
    assert not is_confirmed(attempt(80, sent=failing))


def test_crash_needs_a_second_receive():
    once = {"id-1": replace(RETRIED["id-1"], receive_count=1)}
    lines = [line("invoke"), line("end")]

    assert not is_confirmed(attempt(80, lines=lines, sent=once))
    assert is_confirmed(attempt(80, lines=lines, sent=once), kind="error")


def test_attempt_that_ran_out_of_time_is_not_confirmed():
    assert not is_confirmed(attempt(80, completed=False))


def test_lost_notification_not_confirmed_when_sent():
    local = replace(
        outcome({"drive-events notifications": 0}), exactly_once=["sns:drive-events"]
    )
    clean = replace(local, numbers={"drive-events notifications": 1})
    sent_once = replace(attempt(80), outbound_counts={"sns:drive-events": 1})
    never_sent = replace(attempt(80), outbound_counts={"sns:drive-events": 0})

    assert confirm.compare(sent_once, "error", local, clean).status == "NOT_REPRODUCED"
    assert confirm.compare(never_sent, "error", local, clean).status == "CONFIRMED"


def test_aws_numbers_use_local_rule():
    """Which numbers count depends on the effect contract, also on AWS."""
    orders = {"Orders": {'{"id": "o-1"}': {"id": "o-1", "amount": 40}}}
    on_aws = replace(attempt(80), tables=orders)
    local = outcome({"Orders o-1 amount": 40})
    exactly_once = replace(local, exactly_once=["dynamodb:Orders"])
    not_exactly_once = replace(local, exactly_once=[])
    clean = outcome({"Orders o-1 amount": 20})

    counted = confirm.compare(on_aws, "crash_after", exactly_once, clean)
    left_out = confirm.compare(on_aws, "crash_after", not_exactly_once, clean)

    assert (counted.status, counted.aws_numbers) == (
        "CONFIRMED",
        {"Orders o-1 amount": 40},
    )
    assert "Orders o-1 amount" not in left_out.aws_numbers


@pytest.mark.parametrize(
    ("numbers", "attempts", "status"),
    [
        ([40, 40, 80], 3, "CONFIRMED"),
        ([80], 1, "CONFIRMED"),
        ([40, 40, 40, 80], 3, "NOT_REPRODUCED"),
    ],
)
def test_tw03_retried_until_confirmed(numbers, attempts, status):
    lines = crossing(1.0, 4.0, 2.0, 3.0)
    waiting = [attempt(number, lines=lines, sent=AT_ONCE) for number in numbers]
    made = []

    def make_attempt():
        made.append(waiting.pop(0))
        return made[-1]

    evidence = confirm.repeat_until_confirmed(
        make_attempt,
        concurrent_schedule(["i1", "i2", "i2", "i1"]),
        outcome({"Stock d-1 n": 80}),
        outcome({"Stock d-1 n": 40}),
    )

    assert (len(made), evidence.status) == (attempts, status)


@pytest.mark.parametrize(
    ("batch", "attempts"), [(("id-1",), 3), (("id-2", "id-1"), 1)]
)
def test_batch_is_retried_only_when_it_arrived_split(batch, attempts):
    schedule = Schedule(
        "s", "h", "crash_after", "warm", [], [Step("deliver", "i1", ["m1", "m2"])]
    )
    sent = {name: RETRIED["id-1"] for name in ("id-1", "id-2")}
    lines = [line("invoke", batch=batch)]
    made = []

    def make_attempt():
        made.append(attempt(40, lines=lines, sent=sent))
        return made[-1]

    confirm.repeat_until_confirmed(
        make_attempt, schedule, outcome({"Stock d-1 n": 80}), outcome({})
    )

    assert len(made) == attempts


def test_attempt_that_ran_out_of_time_is_not_repeated():
    """Its messages may still be in the queue and would mix with the next try."""
    waiting = [attempt(40, completed=False), attempt(80)]

    comparison = confirm.repeat_until_confirmed(
        lambda: waiting.pop(0),
        concurrent_schedule(["i1", "i2", "i2", "i1"]),
        outcome({"Stock d-1 n": 80}),
        outcome({"Stock d-1 n": 40}),
    )

    assert (comparison.status, len(waiting)) == ("NOT_REPRODUCED", 1)


# Reading and waiting.


@pytest.fixture
def small_stack(monkeypatch):
    """A stack with one queue and no tables, whose SQS client is a stand-in."""
    monkeypatch.setattr(stack, "sleep", lambda seconds: None)
    small = stack.ConfirmStack(NAME, "ap-south-1", LocalSetup({}, {}, [], {}))
    small._outputs = {"TriggerQueueUrl": "https://queue"}
    return small


def test_queue_must_look_empty_twice_in_a_row(small_stack):
    looks = ["0", "1", "0", "0", "1"]

    def get_queue_attributes(QueueUrl, AttributeNames):
        visible, hidden = AttributeNames
        return {"Attributes": {visible: "0", hidden: looks.pop(0)}}

    small_stack._sqs = SimpleNamespace(get_queue_attributes=get_queue_attributes)

    assert small_stack._wait_for_empty_queue(deadline=10**9)
    assert looks == ["1"]
    assert not small_stack._wait_for_empty_queue(deadline=0)


def test_message_that_sqs_refuses_is_an_error(small_stack):
    answer = {"Failed": [{"Id": "0", "Code": "InternalError"}]}
    small_stack._sqs = SimpleNamespace(send_message_batch=lambda **_: answer)

    with pytest.raises(stack.ConfirmError, match="InternalError"):
        small_stack.run([RETRIED["id-1"]], time_limit=300)


def test_failure_of_sam_is_an_error(monkeypatch):
    failed = SimpleNamespace(returncode=1)
    monkeypatch.setattr(stack.shutil, "which", lambda name: "sam")
    monkeypatch.setattr(stack.subprocess, "run", lambda *_, **__: failed)

    with pytest.raises(stack.ConfirmError, match="sam deploy ended with code 1"):
        stack.run_sam("deploy")
    with pytest.raises(stack.ConfirmError, match=f"{NAME} may still exist"):
        stack.delete_stack(NAME, "ap-south-1")


def test_missing_sam_is_an_error(monkeypatch):
    monkeypatch.setattr(stack.shutil, "which", lambda name: None)

    with pytest.raises(stack.ConfirmError, match="not installed"):
        stack.run_sam("deploy")


@pytest.mark.parametrize(("visibility", "limit"), [(30, 300), (200, 520)])
def test_wait_allows_for_each_visibility_timeout(
    scanned, aws, monkeypatch, visibility, limit
):
    """The message comes back once, so its second receive is the last one."""
    folder = scanned(TW01, settings=f"visibility_timeout_seconds = {visibility}")
    limits = []
    original = stack.ConfirmStack.run

    def note_limit(self, messages, time_limit):
        limits.append(time_limit)
        return original(self, messages, time_limit)

    monkeypatch.setattr(stack.ConfirmStack, "run", note_limit)

    confirm_finding(folder, CRASH)

    assert limits == [limit]


@pytest.fixture
def run_twice(monkeypatch):
    """Let every confirm use its stack a second time, and keep both attempts."""
    attempts = []
    original = stack.ConfirmStack.run

    def run(self, *arguments):
        attempts.extend(original(self, *arguments) for _ in range(2))
        return attempts[-1]

    monkeypatch.setattr(stack.ConfirmStack, "run", run)
    return attempts


def test_reseed_empties_tables_first(scanned, aws, run_twice):
    """A marker of an earlier run would make the handler skip the message."""
    folder = scanned(TW02, settings=REQUESTS_ARE_MARKERS)
    markers = []

    def count_markers(messages):
        table = f"{stack.stack_name_for(TW02)}-Requests"
        markers.append(boto3.client("dynamodb").scan(TableName=table)["Count"])

    aws.before_delivery = count_markers

    result = confirm_finding(folder, f"{TW02}-crash_after-warm-k2-v1")

    assert result.status == "CONFIRMED"
    # The first and the second receive, in both runs.
    assert markers == [0, 1, 0, 1]


def test_leftovers_in_the_queues_are_not_counted(scanned, aws, monkeypatch):
    """Someone may stop a run on a kept stack before it has emptied the queues."""
    folder = scanned(TW06, settings=REQUESTS_ARE_MARKERS)
    original = stack.ConfirmStack.deploy

    def deploy_with_leftovers(self, template_file):
        original(self, template_file)
        for output in ("SinkQueueUrl1", "DlqUrl"):
            self._sqs.send_message(QueueUrl=self._outputs[output], MessageBody="old")

    monkeypatch.setattr(stack.ConfirmStack, "deploy", deploy_with_leftovers)

    result = confirm_finding(folder, f"{TW06}-crash_after-warm-k2-v1")

    assert (result.status, result.aws_dlq_count) == ("CONFIRMED", 0)


def test_log_lines_of_earlier_run_are_ignored(scanned, aws, run_twice):
    confirm_finding(scanned(TW01), CRASH)

    first, second = run_twice
    assert len(first.lines) == len(second.lines) == 3
    assert {line["messageId"] for line in second.lines} == set(second.sent)


@pytest.mark.parametrize(
    "early_lines",
    [
        [],
        [line("invoke", message="other", receive_count=2)],
        [line("end", message="other", receive_count=2), line("invoke")],
    ],
    ids=["no lines yet", "lines of an earlier run", "first delivery only"],
)
def test_tables_read_only_after_last_delivery(monkeypatch, early_lines):
    """The queue reports 0 from the start, although the message is still hidden."""
    reads = [early_lines, early_lines, SECOND_ENDS]
    monkeypatch.setattr(stack, "sleep", lambda seconds: None)

    assert stack.wait_for_lines(lambda: reads.pop(0), RETRIED, deadline=10**9)
    assert reads == []


def test_waiting_ends_at_the_deadline(monkeypatch):
    monkeypatch.setattr(stack, "sleep", lambda seconds: None)

    assert not stack.wait_for_lines(list, RETRIED, deadline=0)


def test_log_lines_of_lambda_itself_are_skipped():
    logs = boto3.client("logs", region_name="ap-south-1")
    events = [
        {"message": "START RequestId: 1\n"},
        {"message": json.dumps(line("invoke")) + "\n"},
        {"message": '"text"'},
    ]
    with Stubber(logs) as stubber:
        stubber.add_response(
            "filter_log_events",
            {"events": events[:1], "nextToken": "more"},
            {"logGroupName": "/aws/lambda/x", "filterPattern": '{ $.twice = "*" }'},
        )
        stubber.add_response(
            "filter_log_events",
            {"events": events[1:]},
            {
                "logGroupName": "/aws/lambda/x",
                "filterPattern": '{ $.twice = "*" }',
                "nextToken": "more",
            },
        )

        assert read_log(logs, "/aws/lambda/x") == [line("invoke")]


def test_outputs_are_read_by_name():
    client = boto3.client("cloudformation", region_name="ap-south-1")
    described = {
        "StackName": "x",
        "CreationTime": "2026-12-17T00:00:00Z",
        "StackStatus": "CREATE_COMPLETE",
        "Outputs": [{"OutputKey": "DlqUrl", "OutputValue": "https://dlq"}],
    }
    with Stubber(client) as stubber:
        stubber.add_response(
            "describe_stacks", {"Stacks": [described]}, {"StackName": "x"}
        )

        assert read_outputs(client, "x") == {"DlqUrl": "https://dlq"}


# The command and its file.


def test_cli_confirm_reads_config_option(scanned, aws, tmp_path, capsys):
    folder = scanned(TW01)

    exit_code = main(
        [
            "confirm",
            CRASH,
            "--config",
            str(folder / "twice.toml"),
            "--out",
            str(folder / "report"),
        ]
    )

    assert exit_code == 0
    assert "CONFIRMED" in capsys.readouterr().out
    saved = read_json(folder / "report" / "confirm" / f"{CRASH}.json")
    assert saved["status"] == "CONFIRMED"
    assert saved["finding_id"] == CRASH


@pytest.mark.parametrize(
    ("finding", "exit_code"),
    [(f"{TW01}-duplicate-warm-v1", 2), ("nothing-v1", 2)],
)
def test_cli_says_why_nothing_was_confirmed(scanned, aws, capsys, finding, exit_code):
    folder = scanned(TW01)
    paths = ["--config", str(folder / "twice.toml"), "--out", str(folder / "report")]

    assert main(["confirm", finding, *paths]) == exit_code

    captured = capsys.readouterr()
    assert finding in captured.out + captured.err


def test_cli_tells_not_reproduced_from_an_error(scanned, aws, capsys, monkeypatch):
    folder = scanned(TW01)
    command = ["confirm", CRASH, "--config", str(folder / "twice.toml")]
    command += ["--out", str(folder / "report")]
    not_reproduced = replace(confirm.NO_COMPARISON, status="NOT_REPRODUCED")
    monkeypatch.setattr(confirm, "compare", lambda *_: not_reproduced)
    assert main(command) == 1

    def fail(*arguments):
        raise stack.ConfirmError("no access for 123456789012")

    monkeypatch.setattr(stack.ConfirmStack, "run", fail)
    assert main(command) == 2
    assert "no access for <account>" in capsys.readouterr().err


def test_confirm_result_file_is_redacted(scanned, aws, monkeypatch):
    folder = scanned(TW01)
    result = confirm_finding(folder, CRASH)
    leaky = replace(result, note="arn:aws:sqs:ap-south-1:123456789012:q", region="r")

    path = confirm.write_result(leaky, folder / "report")

    proof = asdict(leaky)
    del proof["evidence"]
    assert read_json(path) == proof | {"note": "<arn>"}


def test_redact_account_ids_and_arns():
    text = (
        '"arn:aws:iam::123456789012:role/x" '
        "https://sqs.ap-south-1.amazonaws.com/123456789012/q 1765947600000"
    )

    assert redact_text(text) == (
        '"<arn>" https://sqs.ap-south-1.amazonaws.com/<account>/q 1765947600000'
    )


def test_redaction_leaves_numbers_alone():
    """A number without quotes cannot become "<account>" in a JSON file."""
    document = {"123456789012": [123456789012, "id 123456789012", None]}

    assert redact_strings(document) == {
        "<account>": [123456789012, "id <account>", None]
    }


def test_warning_about_the_timeout_reaches_the_user(scanned, aws, caplog):
    with caplog.at_level(logging.WARNING, logger="twice"):
        confirm_finding(scanned(TW01), CRASH)

    assert "60 s" in caplog.text


def test_account_like_key_matches_its_redacted_local_number():
    """The local numbers come from a file in which 12 digits were replaced."""
    orders = {"Orders": {'{"id": "919876543210"}': {"id": "919876543210", "n": 80}}}
    local = replace(
        outcome({"Orders <account> n": 80}), exactly_once=["dynamodb:Orders"]
    )
    clean = outcome({"Orders <account> n": 40})

    comparison = confirm.compare(
        replace(attempt(80), tables=orders), "crash_after", local, clean
    )

    assert comparison.status == "CONFIRMED"


# Two deliveries at once.


def crossing(*times):
    """Lines of two invocations that start and end at these times."""
    kinds = ("invoke", "id-1"), ("end", "id-1"), ("invoke", "id-2"), ("end", "id-2")
    return [
        line(kind, message) | {"at": at}
        for (kind, message), at in zip(kinds, times, strict=True)
    ]


AT_ONCE = {
    name: PlannedMessage("b", role=role, receive_count=1, returned=True)
    for name, role in (("id-1", "a"), ("id-2", None))
}


def test_race_is_confirmed_only_when_the_deliveries_overlapped():
    """One after the other can end with the same number for another reason."""
    overlapping = attempt(80, lines=crossing(1.0, 4.0, 2.0, 3.0), sent=AT_ONCE)
    in_a_row = attempt(80, lines=crossing(1.0, 2.0, 3.0, 4.0), sent=AT_ONCE)

    assert is_confirmed(overlapping, kind="concurrent")
    assert not is_confirmed(in_a_row, kind="concurrent")
    assert is_confirmed(in_a_row, kind="error")


def test_race_of_a_message_id_handler_is_not_confirmable(scanned, aws):
    """Two messages stand in for one, and their own IDs would let both through."""
    source = bench_source("tw03_blanket_return_race")
    body = 'json.loads(record["body"])'
    assert body in source
    with_message_id = f'{body} | {{"request_id": record["messageId"]}}'
    folder = scanned("app", source=source.replace(body, with_message_id))
    findings = read_json(folder / "report" / "findings.json")
    race = next(one["id"] for one in findings if "-concurrent-" in one["id"])

    result = confirm_finding(folder, race)

    assert result.status == "NOT_CONFIRMABLE"
    assert "messageId" in result.note
