"""Ask each model of models.json for handlers, and keep every answer as it came.

Run from the repository root with an AWS profile that may call Bedrock:

    uv run python -m study.generate

An answer that already exists is never asked for again, so a run that stops halfway
can be started again without replacing anything.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path

import boto3

STUDY = Path(__file__).resolve().parent
TASKS = ("take", "return")
VERSIONS = ("plain", "safe")
ANSWERS_EACH = 5

# The first fenced block, with or without a language name. A block that is never
# closed runs to the end of the answer, because the model stopped inside it.
FIRST_BLOCK = re.compile(r"```[^\n]*\n(.*?)(?:```|\Z)", re.DOTALL)


def extract_code(answer: str) -> str:
    """Return the text of the first fenced code block, or the whole answer."""
    block = FIRST_BLOCK.search(answer)
    return block.group(1) if block else answer


def read_prompt(prompts: Path, task: str, version: str) -> str:
    return (prompts / f"{task}-{version}.md").read_text(encoding="utf-8")


def generate(
    models: list[dict],
    prompts: Path,
    out: Path,
    client_for: Callable[[dict], object],
) -> None:
    """Write each answer to <task>/<version>/<alias>-<n>.txt and its code to .py.

    File names use the alias, because Bedrock model IDs can contain ":", which
    Windows does not allow in a file name.
    """
    for model in models:
        bedrock = client_for(model)
        for task in TASKS:
            for version in VERSIONS:
                prompt = read_prompt(prompts, task, version)
                for number in range(1, ANSWERS_EACH + 1):
                    path = out / task / version / f"{model['alias']}-{number}.txt"
                    if path.exists():
                        continue
                    _ask(bedrock, model, prompt, path, out / "usage.jsonl")


def _ask(bedrock, model: dict, prompt: str, path: Path, usage_log: Path) -> None:
    # Default settings: no inferenceConfig, no system prompt and no tools.
    response = bedrock.converse(
        modelId=model["model_id"],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
    )
    blocks = response["output"]["message"]["content"]
    answer = "".join(block.get("text", "") for block in blocks)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(answer, encoding="utf-8", newline="")
    path.with_suffix(".py").write_text(
        extract_code(answer), encoding="utf-8", newline=""
    )
    usage = {
        "answer": path.relative_to(usage_log.parent).as_posix(),
        "model_id": model["model_id"],
        "stop_reason": response.get("stopReason"),
        "input_tokens": response["usage"]["inputTokens"],
        "output_tokens": response["usage"]["outputTokens"],
    }
    with usage_log.open("a", encoding="utf-8") as log:
        log.write(json.dumps(usage) + "\n")


def main() -> None:
    models = json.loads((STUDY / "models.json").read_text(encoding="utf-8"))["models"]

    def client_for(model: dict):
        return boto3.client("bedrock-runtime", region_name=model["region"])

    generate(models, STUDY / "prompts", STUDY / "generated", client_for)


if __name__ == "__main__":
    main()
