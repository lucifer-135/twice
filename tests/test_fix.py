import ast
import json
from dataclasses import replace

from runs import REQUEST, SECOND_REQUEST, bench_source, read_json, write_scan_project

from twice.classifier import Finding
from twice.cli import main
from twice.fix import apply_fix

FINDING = Finding(
    id="h-concurrent-cold-v1",
    handler="h",
    tw_id="TW03",
    secondary=[],
    verdict="DUPLICATED",
    resource="dynamodb:Stock",
    key=None,
    file="h.py",
    line=40,
    sentence="40 blankets returned twice",
    schedule_id="h-concurrent-cold",
)
BATCH = 'batch_size = 2\nreport_batch_item_failures = true'


def scan(folder, config):
    return main(["scan", "--config", str(config), "--out", str(folder / "report")])


def test_tw03_fix_adds_the_condition_and_handles_its_failure():
    fixed = apply_fix(FINDING, bench_source("tw03_blanket_return_race"))

    assert '"ConditionExpression": "attribute_not_exists(request_id)"' in fixed
    assert "except dynamodb.exceptions.TransactionCanceledException as error:" in fixed
    assert 'error.response["CancellationReasons"][0]["Code"]' in fixed
    ast.parse(fixed)


def test_tw03_fix_on_a_put_item_call():
    source = '''import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        dynamodb.put_item(
            TableName="Requests",
            Item={"request_id": {"S": record["messageId"]}},
        )
'''
    fixed = apply_fix(FINDING, source)

    assert "ConditionExpression=\"attribute_not_exists(request_id)\"," in fixed
    assert "except dynamodb.exceptions.ConditionalCheckFailedException:" in fixed
    ast.parse(fixed)


def test_no_template_gives_none():
    assert apply_fix(replace(FINDING, tw_id="TW04"), "x = 1\n") is None
    # A TW03 handler with no write that a condition could guard.
    assert apply_fix(FINDING, "def handler(event, context):\n    pass\n") is None


def test_tw07b_fix_reports_the_failed_record():
    fixed = apply_fix(replace(FINDING, tw_id="TW07b"), bench_source("tw07b_silent_loss"))

    assert 'failures.append({"itemIdentifier": record["messageId"]})' in fixed
    assert 'return {"batchItemFailures": failures}' in fixed
    assert "failures = []" in fixed
    ast.parse(fixed)


def test_fix_removes_all_findings_for_tw03_case(tmp_path, restore_process, capsys):
    source = bench_source("tw03_blanket_return_race")
    config = write_scan_project(tmp_path, {"tw03": source}, "{delta} blankets returned")
    assert scan(tmp_path, config) == 1
    [finding_id, *_] = [
        f["id"] for f in read_json(tmp_path, "report", "findings.json")
        if f["tw_id"] == "TW03"
    ]
    capsys.readouterr()

    code = main(
        ["fix", finding_id, "--config", str(config), "--out", str(tmp_path / "report")]
    )

    output = capsys.readouterr().out
    assert code == 0
    assert "before: " in output and "after: 0 findings" in output
    # The user's own file stays as it was; the fix waits next to the report.
    assert (tmp_path / "tw03.py").read_text(encoding="utf-8") == source
    proposal = tmp_path / "report" / "fixes" / "tw03.py"
    assert "attribute_not_exists" in proposal.read_text(encoding="utf-8")
    assert (tmp_path / "report" / "fixes" / "tw03.diff").is_file()


def test_tw07b_fix_is_verified(tmp_path, restore_process, capsys):
    config = write_scan_project(
        tmp_path,
        {"tw07b": bench_source("tw07b_silent_loss")},
        messages=(REQUEST, SECOND_REQUEST),
        settings=BATCH,
    )
    scan(tmp_path, config)
    findings = read_json(tmp_path, "report", "findings.json")
    finding_id = next(f["id"] for f in findings if f["tw_id"] == "TW07b")
    capsys.readouterr()

    code = main(
        ["fix", finding_id, "--config", str(config), "--out", str(tmp_path / "report")]
    )

    output = capsys.readouterr().out
    assert code == 0, output
    assert "after: 0 findings" in output


def test_fix_without_template_says_so(tmp_path, restore_process, capsys):
    config = write_scan_project(tmp_path, {"tw01": bench_source("tw01_blanket_dispatch")})
    scan(tmp_path, config)
    finding_id = read_json(tmp_path, "report", "findings.json")[0]["id"]
    capsys.readouterr()

    code = main(
        ["fix", finding_id, "--config", str(config), "--out", str(tmp_path / "report")]
    )

    assert code == 2
    assert "no fix template" in capsys.readouterr().err
    assert not (tmp_path / "report" / "fixes").exists()
    assert json.loads((tmp_path / "report" / "findings.json").read_text())


TWO_WRITES = '''import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    dynamodb.put_item(TableName="Log", Item={"log_id": {"S": "1"}})
    dynamodb.put_item(TableName="Requests", Item={"request_id": {"S": "2"}})
'''


def test_condition_goes_to_the_write_that_is_wrapped():
    first = apply_fix(replace(FINDING, line=7), TWO_WRITES).splitlines()
    second = apply_fix(replace(FINDING, line=8), TWO_WRITES).splitlines()

    assert first[6] == "    try:" and "attribute_not_exists(log_id)" in first[7]
    assert second[7] == "    try:" and "attribute_not_exists(request_id)" in second[8]
    assert all("\n".join(f).count("attribute_not_exists") == 1 for f in (first, second))


def test_tw07b_report_stands_before_a_continue():
    source = '''def handler(event, context):
    for record in event["Records"]:
        try:
            work(record)
        except Exception:
            continue
'''
    fixed = apply_fix(replace(FINDING, tw_id="TW07b"), source)

    assert fixed.index("failures.append") < fixed.index("continue")
    assert fixed.endswith('    return {"batchItemFailures": failures}\n')


def test_tw03_fix_on_a_table_resource():
    """A Table has no `exceptions`; only its client does."""
    source = '''import boto3

table = boto3.resource("dynamodb").Table("Requests")


def handler(event, context):
    table.put_item(Item={"request_id": "r-1"})
'''
    fixed = apply_fix(FINDING, source)

    assert "except table.meta.client.exceptions.ConditionalCheckFailed" in fixed


def test_fix_goes_to_the_module_that_holds_the_write(tmp_path, restore_process, capsys):
    source = bench_source("tw03_blanket_return_race")
    entry = "from returns import handler as work\n\n\ndef handler(event, context):\n"
    entry += "    work(event, context)\n"
    config = write_scan_project(tmp_path, {"tw03": entry}, "{delta} blankets returned")
    (tmp_path / "returns.py").write_text(source, encoding="utf-8")
    assert scan(tmp_path, config) == 1
    finding_id = read_json(tmp_path, "report", "findings.json")[0]["id"]

    code = main(
        ["fix", finding_id, "--config", str(config), "--out", str(tmp_path / "report")]
    )

    assert code == 0, capsys.readouterr()
    diff = (tmp_path / "report" / "fixes" / "tw03.diff").read_text(encoding="utf-8")
    assert "a/returns.py" in diff
