import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# The study is a folder of scripts beside the package, not part of it.
sys.path.insert(0, str(ROOT))

from study import expected, generate  # noqa: E402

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
