"""Writes a page about each kind of bug that Twice names.

    uv run python scripts/gen_hazard_docs.py

The examples are the handlers of the benchmark, so the pages cannot drift away from
the code that Twice is measured with. The Markdown pages go to docs/hazards/. The web
pages go next to a report, because they use its stylesheet.
"""

import html
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent


@dataclass(frozen=True)
class Hazard:
    title: str
    what_happens: str
    fix: str
    bug: str = ""
    # A handler without the bug, when there is one.
    fixed_file: str = ""
    fixed: str = ""


HAZARDS = {
    "TW01": Hazard(
        "Nothing stops a second run from doing it again",
        "SQS delivers a message at least once. The handler changes a number on every "
        "delivery, so a second delivery changes it twice.",
        "Store the ID of the request in the same transaction as the change, on the "
        "condition that it is not there yet.",
        fixed_file="bench/handlers/tw01_blanket_dispatch_fixed.py",
    ),
    "TW02": Hazard(
        "Marked as done before the work was done",
        "The handler first notes that the request is done and then does the work. When "
        "the process dies in between, the next delivery finds the note and skips the "
        "work. Nobody does it any more.",
        "Write the note and the change in one transaction, so that neither exists "
        "without the other.",
        fixed_file="bench/handlers/tw01_blanket_dispatch_fixed.py",
    ),
    "TW03": Hazard(
        "Two runs read the same old value",
        "Two deliveries of one message run at the same time. Both look for the note of "
        "an earlier run, neither finds one, and both do the work. A test that delivers "
        "one message after the other never shows this.",
        "Let the write itself check the condition, instead of an earlier read.",
        fixed_file="bench/handlers/tw03_blanket_return_race_fixed.py",
    ),
    "TW04": Hazard(
        "What it remembers is lost with the process",
        "The handler keeps the finished requests in a variable. Lambda can send the "
        "second delivery to a new execution environment, where that variable is empty.",
        "Keep the finished requests in a table, and write to it in the same "
        "transaction as the change.",
        fixed_file="bench/handlers/tw01_blanket_dispatch_fixed.py",
    ),
    "TW05": Hazard(
        "The message ID stands for the request",
        "The handler recognises a repeat by the ID that SQS gave the message. When the "
        "sender tries again, the same request arrives in a message with a new ID, and "
        "the handler takes it for a new request. No repeat of one message can show "
        "this, so Twice also sends the same body again with a new ID.",
        "Recognise a repeat by an ID that the sender made and keeps when it tries "
        "again.",
        fixed_file="bench/handlers/tw05_business_key_fixed.py",
    ),
    "TW06": Hazard(
        "Sent before it was marked as sent",
        "The handler publishes a notice and stores afterwards that it did. When the "
        "process dies in between, the next delivery publishes the notice again.",
        "A notice cannot be part of a DynamoDB transaction. Store in the transaction "
        "that the notice is due, send it from there, and give it the ID of the "
        "request, so that the receiver can drop a repeat.",
    ),
    "TW07a": Hazard(
        "The whole batch runs again",
        "One message of a batch fails and the handler raises an error. SQS then "
        "delivers the whole batch again, and the messages that were already done are "
        "done a second time.",
        "Return the failed messages in `batchItemFailures`, switch on "
        "`ReportBatchItemFailures`, and make each message safe to repeat.",
        fixed_file="bench/handlers/rbif_correct.py",
    ),
    "TW07b": Hazard(
        "A failed message is reported as done",
        "The handler catches the error of one message and returns normally. Lambda "
        "takes the batch for a success and deletes the failed message with it.",
        "Return the failed messages in `batchItemFailures`, and switch on "
        "`ReportBatchItemFailures`.",
        fixed_file="bench/handlers/rbif_correct.py",
    ),
    "TW08": Hazard(
        "The lock of a dead run is never released",
        "Powertools for AWS Lambda locks a request while a handler works on it. "
        "Without the context of the invocation it does not know when that invocation "
        "must have ended. After a crash the lock looks alive, each retry is refused, "
        "and the message ends in the dead-letter queue.",
        "Call `config.register_lambda_context(context)` at the start of the handler.",
        fixed_file="bench/handlers/powertools_correct.py",
    ),
    "TW09": Hazard(
        "The record of the first run expired too early",
        "Powertools keeps the record of a finished request for a limited time. Here it "
        "is shorter than the time in which SQS can deliver the message again, so a "
        "late delivery counts as new.",
        "Set `expires_after_seconds` to more than the visibility timeout multiplied by "
        "`maxReceiveCount`. The default is one hour.",
        fixed_file="bench/handlers/powertools_correct.py",
    ),
    "TW10": Hazard(
        "Two messages used the same old value",
        "Two different messages arrive at the same time, such as two claims for the "
        "last bundle. Both read the count before either of them changes it, and both "
        "take the bundle.",
        "Give the change a condition of its own, such as `blankets >= :number`. A "
        "condition on the request ID does not help, because the two requests differ.",
        fixed_file="examples/claims/claim_last_bundle_fixed.py",
    ),
    "TW11": Hazard(
        "The second run wrote another result",
        "The handler writes down what this run did, such as how many requests were "
        "new. On a second delivery nothing is new any more, so it writes 0 over the "
        "right number. The requests themselves are safe, but the summary is wrong.",
        "Write only what follows from the message, so that each delivery writes the "
        "same. A value that must count what changed belongs in the same transaction "
        "as the change.",
        fixed_file="examples/import_list/import_list_fixed.py",
    ),
}

# The benchmark was frozen before these checks existed, so their examples are elsewhere.
EXAMPLES_OUTSIDE_BENCH = {
    "TW10": ROOT / "examples/claims/claim_last_bundle.py",
    "TW11": ROOT / "examples/import_list/import_list.py",
}


def gen_hazard_docs(specs_path: Path, docs_dir: Path, report_dir: Path) -> list[Path]:
    """Write a Markdown page and a web page for each kind of bug with an example."""
    pages = []
    for tw_id, bug_file in _find_examples(specs_path).items():
        hazard = HAZARDS[tw_id]
        hazard = replace(hazard, bug=bug_file.read_text(encoding="utf-8"))
        if hazard.fixed_file:
            fixed = (ROOT / hazard.fixed_file).read_text(encoding="utf-8")
            hazard = replace(hazard, fixed=fixed)
        for path, text in (
            (docs_dir / f"{tw_id}.md", as_markdown(tw_id, hazard)),
            (report_dir / f"{tw_id}.html", as_html(tw_id, hazard)),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            pages.append(path)
    return pages


def _find_examples(specs_path: Path) -> dict[str, Path]:
    """Return the first handler of the benchmark for each ID."""
    examples = {}
    for case in yaml.safe_load(specs_path.read_text(encoding="utf-8"))["cases"]:
        if "expected_tw" in case:
            file, _, _ = case["handler"].partition(":")
            examples.setdefault(case["expected_tw"], specs_path.parent / file)
    return examples | EXAMPLES_OUTSIDE_BENCH


def as_markdown(tw_id: str, hazard: Hazard) -> str:
    parts = [
        f"# {tw_id}: {hazard.title}",
        hazard.what_happens,
        "## A handler with this bug",
        f"```python\n{hazard.bug}```",
        "## The fix",
        hazard.fix,
    ]
    if hazard.fixed:
        parts += ["## A handler without it", f"```python\n{hazard.fixed}```"]
    return "\n\n".join(parts) + "\n"


def as_html(tw_id: str, hazard: Hazard) -> str:
    title = html.escape(f"{tw_id}: {hazard.title}")
    fixed = ""
    if hazard.fixed:
        fixed = f"""
      <h2>A handler without it</h2>
      <pre class="code">{html.escape(hazard.fixed)}</pre>"""
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title>
    <link rel="icon" href="data:,">
    <link rel="stylesheet" href="../style.css">
  </head>
  <body>
    <header class="top">
      <p class="name">Twice report</p>
      <a href="../index.html">Back to the report</a>
    </header>
    <main class="paper hazard">
      <h1>{title}</h1>
      <p>{_prose(hazard.what_happens)}</p>
      <h2>A handler with this bug</h2>
      <pre class="code">{html.escape(hazard.bug)}</pre>
      <h2>The fix</h2>
      <p>{_prose(hazard.fix)}</p>{fixed}
    </main>
  </body>
</html>
"""


def _prose(text: str) -> str:
    """Escape a text and show its `code` as code."""
    pieces = html.escape(text).split("`")
    return "".join(
        f"<code>{piece}</code>" if index % 2 else piece
        for index, piece in enumerate(pieces)
    )


if __name__ == "__main__":
    written = gen_hazard_docs(
        ROOT / "bench" / "specs.yaml",
        ROOT / "docs" / "hazards",
        ROOT / "twice-report" / "hazards",
    )
    print(f"{len(written)} pages written.")
