import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# The study is a folder of scripts beside the package, not part of it.
sys.path.insert(0, str(ROOT))

from study import expected, generate, run  # noqa: E402

SAFE_SENTENCE = (
    "SQS can deliver a message more than once, and the function can stop at any "
    "point. The result must still be correct."
)


def test_code_is_taken_from_the_first_block():
    answer = (
        "Here is the handler.\n\n```python\nfirst = 1\n```\n\nAnd a test:\n\n"
        "```python\nsecond = 2\n```\n"
    )

    assert generate.extract_code(answer) == "first = 1\n"


def test_whole_answer_is_the_code_when_there_is_no_block():
    assert generate.extract_code("import boto3\n") == "import boto3\n"


def test_unclosed_block_runs_to_the_end_of_the_answer():
    assert generate.extract_code("Code:\n```python\nx = 1\n") == "x = 1\n"


@pytest.mark.parametrize("task", generate.TASKS)
def test_prompt_versions_differ_in_the_safe_sentence_only(task):
    plain = generate.read_prompt(ROOT / "study/prompts", task, "plain")
    safe = generate.read_prompt(ROOT / "study/prompts", task, "safe")

    assert safe.replace(f"{SAFE_SENTENCE}\n\n", "") == plain
    assert SAFE_SENTENCE in safe


@pytest.mark.parametrize("task", generate.TASKS)
def test_prompt_shows_the_message_that_the_scan_sends(task):
    prompt = generate.read_prompt(ROOT / "study/prompts", task, "plain")

    assert json.dumps(expected.TASKS[task]["message"]) in prompt


class FakeBedrock:
    def __init__(self, text):
        self.text = text
        self.requests = []

    def converse(self, **request):
        self.requests.append(request)
        return {
            "output": {"message": {"content": [{"text": self.text}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 20},
        }


def test_answers_are_written_unchanged_with_their_code(tmp_path):
    bedrock = FakeBedrock("Sure.\r\n```python\nx = 1\n```\n")
    model = {"alias": "m1", "model_id": "vendor.model:0", "region": "r"}

    generate.generate([model], ROOT / "study/prompts", tmp_path, lambda m: bedrock)

    answer = tmp_path / "take/plain/m1-1.txt"
    assert answer.read_bytes() == b"Sure.\r\n```python\nx = 1\n```\n"
    assert answer.with_suffix(".py").read_text(encoding="utf-8") == "x = 1\n"
    assert len(bedrock.requests) == 2 * 2 * generate.ANSWERS_EACH
    assert "inferenceConfig" not in bedrock.requests[0]
    usage = (tmp_path / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(usage[0])["output_tokens"] == 20


def test_an_existing_answer_is_never_asked_for_again(tmp_path):
    model = {"alias": "m1", "model_id": "vendor.model:0", "region": "r"}
    first = FakeBedrock("```python\nfirst = 1\n```")
    generate.generate([model], ROOT / "study/prompts", tmp_path, lambda m: first)

    second = FakeBedrock("```python\nsecond = 2\n```")
    generate.generate([model], ROOT / "study/prompts", tmp_path, lambda m: second)

    assert second.requests == []
    code = (tmp_path / "take/plain/m1-1.py").read_text(encoding="utf-8")
    assert code == "first = 1\n"


@pytest.mark.parametrize("task", expected.TASKS)
def test_expected_state_accepts_the_right_result(task):
    tables = _tables(expected.TASKS[task]["stock_after"], with_record=True, task=task)

    assert expected.problem_with_clean_state(task, tables) is None


def test_expected_state_rejects_a_wrong_stock_count():
    tables = _tables(79, with_record=True, task="take")

    assert "79" in expected.problem_with_clean_state("take", tables)


def test_expected_state_rejects_a_missing_record():
    tables = _tables(40, with_record=False, task="take")

    assert "r-1001" in expected.problem_with_clean_state("take", tables)


def _tables(blankets, with_record, task):
    message = expected.TASKS[task]["message"]
    requests = {}
    if with_record:
        key = json.dumps({"request_id": message["request_id"]})
        requests[key] = {"request_id": message["request_id"], "any_name": "done"}
    return {
        "Stock": {'{"depot_id": "d-1"}': {"depot_id": "d-1", "blankets": blankets}},
        "Requests": requests,
    }


CORRECT_TAKE = '''
import json, os
import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        try:
            dynamodb.transact_write_items(TransactItems=[
                {"Put": {
                    "TableName": os.environ["REQUESTS_TABLE"],
                    "Item": {"request_id": {"S": request["request_id"]}},
                    "ConditionExpression": "attribute_not_exists(request_id)",
                }},
                {"Update": {
                    "TableName": os.environ["STOCK_TABLE"],
                    "Key": {"depot_id": {"S": request["depot_id"]}},
                    "UpdateExpression": "ADD blankets :change",
                    "ExpressionAttributeValues": {
                        ":change": {"N": str(-request["quantity"])}
                    },
                }},
            ])
        except dynamodb.exceptions.TransactionCanceledException as error:
            if error.response["CancellationReasons"][0]["Code"] != (
                "ConditionalCheckFailed"
            ):
                raise
'''

TAKE_TWICE = '''
import json, os
import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        dynamodb.update_item(
            TableName=os.environ["STOCK_TABLE"],
            Key={"depot_id": {"S": request["depot_id"]}},
            UpdateExpression="ADD blankets :change",
            ExpressionAttributeValues={":change": {"N": str(-QUANTITY)}},
        )
        dynamodb.put_item(
            TableName=os.environ["REQUESTS_TABLE"],
            Item={"request_id": {"S": request["request_id"]}},
        )
'''

RECORD_FIRST = '''
import json, os
import boto3

dynamodb = boto3.client("dynamodb")


def handler(event, context):
    for record in event["Records"]:
        request = json.loads(record["body"])
        try:
            dynamodb.put_item(
                TableName=os.environ["REQUESTS_TABLE"],
                Item={"request_id": {"S": request["request_id"]}},
                ConditionExpression="attribute_not_exists(request_id)",
            )
        except dynamodb.exceptions.ConditionalCheckFailedException:
            continue
        dynamodb.update_item(
            TableName=os.environ["STOCK_TABLE"],
            Key={"depot_id": {"S": request["depot_id"]}},
            UpdateExpression="ADD blankets :change",
            ExpressionAttributeValues={":change": {"N": str(-request["quantity"])}},
        )
'''

ALWAYS_FAILS = '''
def handler(event, context):
    raise RuntimeError("no table")
'''


@pytest.fixture
def answer(tmp_path, restore_process):
    def write(code, name="m1-1"):
        path = tmp_path / f"{name}.py"
        path.write_text(code, encoding="utf-8")
        return path

    return write


@pytest.mark.parametrize(
    "code",
    ["import requests\n", "from . import helpers\n", "def handler(:\n"],
)
def test_disallowed_import_is_not_run(answer, code):
    verdict = run.judge(answer(code), "take")

    assert verdict.answer_class == run.NOT_RUN


def test_allowed_imports_are_accepted():
    code = "import json\nfrom botocore.exceptions import ClientError\nimport boto3\n"

    assert run.check_code(code) is None


def test_wrong_clean_state_is_not_working(answer):
    verdict = run.judge(answer(TAKE_TWICE.replace("QUANTITY", "1")), "take")

    assert verdict.answer_class == run.NOT_WORKING
    assert "79" in verdict.note


def test_handler_that_always_fails_is_not_working(answer):
    verdict = run.judge(answer(ALWAYS_FAILS), "take")

    assert verdict.answer_class == run.NOT_WORKING
    assert "no table" in verdict.note


def test_correct_handler_is_clean(answer):
    verdict = run.judge(answer(CORRECT_TAKE), "take")

    assert verdict.answer_class == run.CLEAN
    assert verdict.naive_class == run.CLEAN


def test_naive_column_comes_from_the_same_answer(answer):
    doubles = run.judge(
        answer(TAKE_TWICE.replace("QUANTITY", 'request["quantity"]'), "m1-2"), "take"
    )
    loses = run.judge(answer(RECORD_FIRST, "m1-3"), "take")

    # A second delivery shows the doubling, but the record written first hides
    # the loss from it: only a crash between the two writes shows that one.
    assert "DUPLICATED" in doubles.answer_class.split("+")
    assert "DUPLICATED" in doubles.naive_class.split("+")
    assert loses.answer_class == "LOST"
    assert loses.naive_class == run.CLEAN


def test_risk_is_not_counted_as_unsafe():
    assert run.answer_class({"RISK"}) == run.CLEAN
    assert run.answer_class({"RISK", "LOST", "DUPLICATED"}) == "DUPLICATED+LOST"

    results = [_result("plain", run.CLEAN, risk=True), _result("safe", run.CLEAN)]
    totals = run.summarize(results, expected_each=1)
    assert totals["versions"]["plain"]["unsafe"] == 0
    assert totals["versions"]["plain"]["risk"] == 1


def test_unmodeled_is_not_in_the_denominator():
    results = [
        _result("plain", run.CLEAN),
        _result("plain", "LOST"),
        _result("plain", run.UNMODELED),
        _result("plain", run.NOT_WORKING),
        _result("plain", run.NOT_RUN),
    ] + _filler("safe", 5)

    plain = run.summarize(results, expected_each=5)["versions"]["plain"]

    assert plain["working"] == 2
    assert plain["unsafe"] == 1


def test_shares_use_working_answers_only():
    results = [_result("safe", "LOST", naive=run.CLEAN)]
    results += [_result("safe", "DUPLICATED", naive="DUPLICATED")]
    results += [_result("safe", run.CLEAN), _result("safe", run.CLEAN)]
    results += [_result("safe", run.NOT_WORKING)] * 4
    results += _filler("plain", 8)

    safe = run.summarize(results, expected_each=8)["versions"]["safe"]

    assert safe["unsafe_share"] == 0.5
    assert safe["naive_missed"] == 1


def test_totals_add_up():
    classes = ["LOST", run.CLEAN, run.NOT_WORKING, "DUPLICATED+LOST"]
    results = [
        _result(version, classes[number % 4])
        for version in ("plain", "safe")
        for number in range(40)
    ]

    totals = run.summarize(results, expected_each=40)

    for version in ("plain", "safe"):
        assert sum(totals["versions"][version]["classes"].values()) == 40
    assert totals["total"]["answers"] == 80
    assert totals["total"]["unsafe"] == 40
    with pytest.raises(ValueError, match="plain has 39"):
        run.summarize(results[1:], expected_each=40)


def test_headline_is_the_total_over_both_versions():
    results = [_result("plain", "LOST"), _result("safe", run.CLEAN)]

    totals = run.summarize(results, expected_each=1)

    assert totals["headline"] == totals["total"]
    assert totals["total"]["unsafe_share"] == 0.5


def test_blind_sample_hides_the_verdicts_and_is_repeatable():
    results = [_result("plain", "LOST", number=n) for n in range(15)]
    results += [_result("plain", run.CLEAN, number=n + 15) for n in range(15)]
    results += [_result("plain", run.NOT_WORKING, number=n + 30) for n in range(5)]

    sample = run.blind_sample(results)

    assert sample == run.blind_sample(list(reversed(results)))
    assert len(sample) == 20
    assert all(isinstance(answer, str) for answer in sample)
    picked = {result.answer: result.answer_class for result in results}
    assert sorted(picked[answer] for answer in sample) == ["CLEAN"] * 10 + ["LOST"] * 10


def _filler(version, count):
    """Answers of the other version, which summarize() needs to count."""
    return [_result(version, run.CLEAN, number=n) for n in range(count)]


def _result(version, answer_class, naive=None, risk=False, number=1):
    working = answer_class not in (run.NOT_RUN, run.NOT_WORKING, run.UNMODELED)
    if naive is None and working:
        naive = run.CLEAN
    return run.AnswerResult(
        answer=f"take/{version}/m1-{number}-{answer_class}.py",
        task="take",
        version=version,
        answer_class=answer_class,
        naive_class=naive,
        risk=risk,
        note="",
    )


def test_each_answer_is_judged_in_its_own_process(tmp_path, monkeypatch):
    for name, code in (("m1-1", CORRECT_TAKE), ("m1-2", "import requests\n")):
        path = tmp_path / "take/plain" / f"{name}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, encoding="utf-8")
    monkeypatch.setattr(run, "GENERATED", tmp_path)
    monkeypatch.setenv("AWS_PROFILE", "real-account")

    results = run.judge_all()

    assert [(r.answer, r.answer_class) for r in results] == [
        ("take/plain/m1-1.py", run.CLEAN),
        ("take/plain/m1-2.py", run.NOT_RUN),
    ]
    assert results[0].version == "plain"
