"""Judge every answer of the study with Twice, and count the results.

Run from the repository root:

    uv run python -m study.run --blind   # judge, then list answers for the check by hand
    uv run python -m study.run           # judge if needed, then print the totals

The rules are in study/README.md and were fixed by the tag study-frozen.
"""

import argparse
import ast
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import warnings
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from pathlib import Path

from study import expected
from study.generate import ANSWERS_EACH, TASKS, VERSIONS
from twice.classifier import RISK
from twice.config import HandlerConfig
from twice.runner import run_clean
from twice.scan import CLOCK_START, HandlerFails, HandlerScan, Scan, ScheduleFailure
from twice.schedules import NAIVE, belongs_to_baseline

STUDY = Path(__file__).resolve().parent
ROOT = STUDY.parent
GENERATED = STUDY / "generated"
RESULTS = STUDY / "results.json"
BLIND = STUDY / "blind.json"

NOT_RUN = "NOT_RUN"
NOT_WORKING = "NOT_WORKING"
UNMODELED = "UNMODELED"
CLEAN = "CLEAN"
NOT_JUDGED = (NOT_RUN, NOT_WORKING, UNMODELED)
ALLOWED_MODULES = {"boto3", "botocore"} | set(sys.stdlib_module_names)
# The prompt names this table as the record of requests (rule 3 of the README).
MARKERS = ["dynamodb:Requests"]
SCAN_TIME_LIMIT_SECONDS = 15 * 60
BLIND_SEED = 17122026
BLIND_EACH = 10


@dataclass(frozen=True)
class Verdict:
    """What Twice says about one answer. `naive_class` is None for an answer that
    does not work, because the plain repeat test has nothing to compare it with."""

    answer_class: str
    naive_class: str | None = None
    risk: bool = False
    note: str = ""


@dataclass(frozen=True)
class AnswerResult:
    answer: str
    task: str
    version: str
    answer_class: str
    naive_class: str | None
    risk: bool
    note: str


def check_code(code: str) -> str | None:
    """Say why an answer must not run, or None when it may."""
    try:
        tree = ast.parse(code)
    except SyntaxError as error:
        return f"the code does not parse: {error.msg} on line {error.lineno}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            # A relative import reaches a file that the answer does not contain.
            names = [node.module or ""] if node.level == 0 else ["." * node.level]
        else:
            continue
        for name in names:
            if name.split(".")[0] not in ALLOWED_MODULES:
                return f"it imports {name}, which the prompt does not allow"
    return None


def answer_class(verdicts: set[str]) -> str:
    """Name the class of an answer from the verdicts of its findings.

    A RISK has no violation behind it, so it never makes an answer unsafe (rule 2).
    """
    unsafe = sorted(verdicts - {RISK})
    return "+".join(unsafe) if unsafe else CLEAN


def judge(code_path: Path, task: str) -> Verdict:
    """Judge one answer in this process. main() runs each one in its own process."""
    problem = check_code(code_path.read_text(encoding="utf-8"))
    if problem:
        return Verdict(NOT_RUN, note=problem)
    cfg = HandlerConfig(
        name=code_path.stem,
        entry_file=code_path,
        entry_function="handler",
        setup_file=STUDY / "expected.py",
        setup_function="create_resources",
        bodies=[json.dumps(expected.TASKS[task]["message"])],
        markers=MARKERS,
        root=code_path.parent,
    )
    # What the answers print, and what libraries warn about, is no result.
    with redirect_stdout(io.StringIO()), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        problem = _problem_with_clean_run(cfg, task)
        if problem:
            return problem
        full = _scan(cfg, baseline=None)
        if isinstance(full, Verdict):
            return full
        naive = _scan(cfg, baseline=NAIVE)
        if isinstance(naive, Verdict):
            return naive
    return Verdict(
        answer_class(full),
        naive_class=answer_class(naive),
        risk=RISK in full,
    )


def _problem_with_clean_run(cfg: HandlerConfig, task: str) -> Verdict | None:
    clean = run_clean(cfg, CLOCK_START, f"{cfg.name}-expected")
    if clean.unmodeled:
        return Verdict(UNMODELED, note=", ".join(clean.unmodeled))
    for invocation in clean.invocations:
        if invocation.outcome != "returned":
            reason = invocation.error or "it stopped its own process"
            return Verdict(NOT_WORKING, note=f"the clean run failed: {reason}")
    problem = expected.problem_with_clean_state(task, clean.snapshot.tables)
    return Verdict(NOT_WORKING, note=problem) if problem else None


def _scan(cfg: HandlerConfig, baseline: str | None) -> set[str] | Verdict:
    """Run all schedules, or only those of a baseline, and return the verdicts."""
    scan = Scan()
    handler_scan = HandlerScan(cfg, {}, scan)
    try:
        schedules = handler_scan.list_schedules()
    except HandlerFails as error:
        return Verdict(NOT_WORKING, note=str(error))
    for schedule in schedules:
        if baseline and not belongs_to_baseline(schedule, baseline):
            continue
        try:
            handler_scan.run(schedule)
        except ScheduleFailure:
            # The scan keeps the finding, and findings() returns it below.
            pass
        except Exception:
            # An error of Twice itself; the scan keeps it as UNMODELED.
            pass
    targets = scan.unmodeled_handlers.get(cfg.name)
    if targets:
        return Verdict(UNMODELED, note=", ".join(targets))
    verdicts = {finding.verdict for finding in scan.findings()}
    if baseline:
        # The check for a messageId key is a rule of Twice, not a delivery.
        verdicts.discard(RISK)
    return verdicts


def summarize(results: list[AnswerResult], expected_each: int) -> dict:
    """Count the classes of each prompt version and of both together.

    Raises ValueError when a version does not have `expected_each` answers.
    """
    versions = {}
    for version in VERSIONS:
        mine = [result for result in results if result.version == version]
        if len(mine) != expected_each:
            raise ValueError(
                f"{version} has {len(mine)} answers, not {expected_each}"
            )
        versions[version] = _count(mine)
    total = _count(results)
    # Rule 5: the headline is the total over both versions, fixed before the run.
    return {"versions": versions, "total": total, "headline": total}


def _count(results: list[AnswerResult]) -> dict:
    classes: dict[str, int] = {}
    for result in results:
        classes[result.answer_class] = classes.get(result.answer_class, 0) + 1
    working = [r for r in results if r.answer_class not in NOT_JUDGED]
    unsafe = [r for r in working if r.answer_class != CLEAN]
    return {
        "answers": len(results),
        "classes": dict(sorted(classes.items())),
        "working": len(working),
        "unsafe": len(unsafe),
        "unsafe_share": round(len(unsafe) / len(working), 3) if working else None,
        "naive_missed": sum(r.naive_class == CLEAN for r in unsafe),
        "risk": sum(r.risk for r in working),
    }


def blind_sample(results: list[AnswerResult]) -> list[str]:
    """Pick up to 10 unsafe and 10 clean working answers, mixed, without verdicts."""
    ordered = sorted(results, key=lambda result: result.answer)
    unsafe = [r.answer for r in ordered if r.answer_class not in (*NOT_JUDGED, CLEAN)]
    clean = [r.answer for r in ordered if r.answer_class == CLEAN]
    chooser = random.Random(BLIND_SEED)
    sample = chooser.sample(unsafe, min(BLIND_EACH, len(unsafe)))
    sample += chooser.sample(clean, min(BLIND_EACH, len(clean)))
    chooser.shuffle(sample)
    return sample


def judge_all() -> list[AnswerResult]:
    """Judge every answer in its own process, with fake credentials."""
    results = []
    for code_path in sorted(GENERATED.glob("*/*/*.py")):
        task, version = code_path.parent.parent.name, code_path.parent.name
        verdict = _judge_in_own_process(code_path, task)
        results.append(
            AnswerResult(
                answer=code_path.relative_to(GENERATED).as_posix(),
                task=task,
                version=version,
                **asdict(verdict),
            )
        )
    return results


def _judge_in_own_process(code_path: Path, task: str) -> Verdict:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("AWS_")
    }
    # The answers never see the developer's own AWS account.
    environment |= {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "ap-south-1",
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    }
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "verdict.json"
        command = [sys.executable, "-m", "study.run", "--one", str(code_path)]
        command += ["--task", task, "--verdict", str(out)]
        try:
            process = subprocess.run(
                command,
                cwd=ROOT,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=SCAN_TIME_LIMIT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return Verdict(UNMODELED, note="the scan did not finish in 15 minutes")
        if process.returncode or not out.exists():
            lines = process.stderr.strip().splitlines() or ["no output"]
            return Verdict(UNMODELED, note=f"the scan stopped: {lines[-1]}")
        return Verdict(**json.loads(out.read_text(encoding="utf-8")))


def _write_results(results: list[AnswerResult]) -> None:
    models = json.loads((STUDY / "models.json").read_text(encoding="utf-8"))
    expected_each = len(TASKS) * len(models["models"]) * ANSWERS_EACH
    document = {
        "rules": "study-frozen",
        "models": models["models"],
        "totals": summarize(results, expected_each),
        "answers": [asdict(result) for result in results],
    }
    RESULTS.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _read_results() -> list[AnswerResult]:
    document = json.loads(RESULTS.read_text(encoding="utf-8"))
    return [AnswerResult(**answer) for answer in document["answers"]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blind", action="store_true")
    parser.add_argument("--rerun", action="store_true", help="judge every answer again")
    parser.add_argument("--one", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--task", choices=TASKS, help=argparse.SUPPRESS)
    parser.add_argument("--verdict", type=Path, help=argparse.SUPPRESS)
    arguments = parser.parse_args()

    if arguments.one:
        verdict = judge(arguments.one, arguments.task)
        arguments.verdict.write_text(json.dumps(asdict(verdict)), encoding="utf-8")
        return
    if arguments.rerun or not RESULTS.exists():
        _write_results(judge_all())
    results = _read_results()
    if arguments.blind:
        # The first sample is kept, so that a rerun cannot change what was checked.
        if not BLIND.exists():
            BLIND.write_text(json.dumps(blind_sample(results), indent=2) + "\n")
        for number, answer in enumerate(json.loads(BLIND.read_text()), start=1):
            print(f"{number:2}. study/generated/{answer}")
        return
    print(json.dumps(json.loads(RESULTS.read_text(encoding="utf-8"))["totals"], indent=2))


if __name__ == "__main__":
    main()
