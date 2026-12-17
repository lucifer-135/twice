"""TwiceBench: which known bugs does Twice find, and which correct handlers pass?"""

import argparse
import io
import json
import os
import subprocess
import warnings
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from twice.classifier import RISK, Finding
from twice.config import HandlerConfig, split_reference
from twice.scan import HandlerFails, HandlerScan, Scan, ScheduleFailure
from twice.schedules import BASELINES, belongs_to_baseline

TWICE = "twice"


@dataclass(frozen=True)
class BenchCase:
    """One handler of the benchmark. A correct one has no expected values.

    The expected verdict must land on the expected resource to count as found.
    """

    id: str
    handler: str
    setup: str
    bodies: list[str]
    settings: dict
    expected_tw: str | None = None
    expected_verdict: str | None = None
    expected_resource: str | None = None
    python_env: str | None = None


@dataclass(frozen=True)
class BenchRow:
    """The result of one case. `note` gives the reason for a miss or a false alarm."""

    case_id: str
    expected_tw: str | None
    found_tw: str | None
    detected: bool
    classified: bool
    false_positive: bool
    note: str


@dataclass(frozen=True)
class BenchTable:
    rows: list[BenchRow]
    baseline: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    def to_markdown(self) -> str:
        lines = [
            "| Case | Bug in it | Found | Named as | False alarm | Note |",
            "|---|---|---|---|---|---|",
        ]
        lines += [_markdown_row(row) for row in self.rows]
        return "\n".join([*lines, "", self._summary()])

    def _summary(self) -> str:
        hazards = [row for row in self.rows if row.expected_tw]
        controls = [row for row in self.rows if not row.expected_tw]
        detected = sum(row.detected for row in hazards)
        classified = sum(row.classified for row in hazards)
        alarms = sum(row.false_positive for row in controls)
        return (
            f"Found {detected} of {_count(hazards, 'known bug')}, "
            f"named {classified} of {len(hazards)} correctly, "
            f"and raised {alarms} false {'alarm' if alarms == 1 else 'alarms'} "
            f"on {_count(controls, 'correct handler')}. "
            "Measured on this benchmark only."
        )


def _markdown_row(row: BenchRow) -> str:
    if row.expected_tw:
        cells = [row.expected_tw, _yes_or_no(row.detected), row.found_tw or "none", ""]
    else:
        cells = ["none", "", row.found_tw or "", _yes_or_no(row.false_positive)]
    note = row.note.replace("|", "\\|")
    return f"| {' | '.join([row.case_id, *cells, note])} |"


def _yes_or_no(value: bool) -> str:
    return "yes" if value else "no"


def _count(rows: list[BenchRow], noun: str) -> str:
    return f"{len(rows)} {noun}{'' if len(rows) == 1 else 's'}"


def load_specs(path: Path) -> list[BenchCase]:
    """Read the cases. A setting of a case replaces the default of the same name."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    defaults = document["defaults"]
    cases = []
    for entry in document["cases"]:
        values = defaults | entry
        values["bodies"] = [json.dumps(body) for body in values["bodies"]]
        values["settings"] = defaults["settings"] | entry.get("settings", {})
        cases.append(BenchCase(**values))
    return cases


def run_bench(specs_path: Path, baseline: str = TWICE) -> BenchTable:
    """Run every case with all schedules of Twice, or only with those of a baseline."""
    rows = []
    for case in load_specs(specs_path):
        if case.python_env:
            rows.append(_run_in_own_environment(case, specs_path, baseline))
        else:
            rows.append(run_case(case, specs_path.resolve().parent, baseline))
    return BenchTable(rows, baseline)


def run_case(case: BenchCase, root: Path, baseline: str) -> BenchRow:
    scan = Scan()
    # bench/twice.toml has no contracts of its own, and neither do the cases.
    handler_scan = HandlerScan(_handler_config(case, root), {}, scan)
    # What the handlers print, and what Powertools warns about, is no result.
    with redirect_stdout(io.StringIO()), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            schedules = handler_scan.list_schedules()
        except HandlerFails as error:
            return score(case, [], problem=f"Not judged: {error}")
        for schedule in schedules:
            if baseline == TWICE or belongs_to_baseline(schedule, baseline):
                try:
                    handler_scan.run(schedule)
                except ScheduleFailure:
                    # The scan keeps it, and findings() returns it below.
                    pass
    findings = scan.findings()
    if baseline != TWICE:
        # The check for a messageId key is a rule of Twice, not a delivery.
        findings = [finding for finding in findings if finding.verdict != RISK]
    targets = scan.unmodeled_handlers.get(case.id)
    problem = f"Not judged: {', '.join(targets)}" if targets else None
    return score(case, findings, problem)


def score(
    case: BenchCase, findings: list[Finding], problem: str | None = None
) -> BenchRow:
    """Compare the findings of a case with what its handler is known to do.

    `problem` says why Twice could not run or judge the handler.
    """
    expected = [
        finding
        for finding in findings
        if (finding.verdict, finding.resource)
        == (case.expected_verdict, case.expected_resource)
    ]
    classified = bool(case.expected_tw) and case.expected_tw in {
        finding.tw_id for finding in findings
    }
    found_tw = case.expected_tw if classified else None
    if findings and not classified:
        found_tw = (expected or findings)[0].tw_id

    note = problem or ""
    if not note and case.expected_tw and not expected:
        note = f"No run showed {case.expected_verdict} on {case.expected_resource}"
    if not note and not case.expected_tw and findings:
        note = findings[0].sentence
    return BenchRow(
        case_id=case.id,
        expected_tw=case.expected_tw,
        found_tw=found_tw,
        detected=bool(case.expected_tw and expected),
        classified=classified,
        false_positive=bool(not case.expected_tw and findings),
        note=note,
    )


def _handler_config(case: BenchCase, root: Path) -> HandlerConfig:
    entry_file, entry_function = split_reference(case.id, "handler", case.handler)
    setup_file, setup_function = split_reference(case.id, "setup", case.setup)
    return HandlerConfig(
        name=case.id,
        entry_file=root / entry_file,
        entry_function=entry_function,
        setup_file=root / setup_file,
        setup_function=setup_function,
        bodies=case.bodies,
        python_env=case.python_env,
        root=root,
        **case.settings,
    )


def _run_in_own_environment(
    case: BenchCase, specs_path: Path, baseline: str
) -> BenchRow:
    """Run a case that needs older packages, with the Python that has them."""
    interpreter = _interpreter(case.python_env, specs_path)
    if not interpreter:
        problem = f"Not run: there is no environment envs/{case.python_env}"
        return score(case, [], problem)
    command = [interpreter, "-m", "twice.bench", "--specs", str(specs_path)]
    command += ["--case", case.id, "--baseline", baseline]
    process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    if process.returncode:
        reason = process.stderr.strip().splitlines()[-1]
        return score(case, [], problem=f"Not run: {reason}")
    return BenchRow(**json.loads(process.stdout))


def _interpreter(python_env: str, specs_path: Path) -> str | None:
    folder = specs_path.resolve().parent.parent / "envs" / python_env
    windows = os.name == "nt"
    path = folder / ("Scripts/python.exe" if windows else "bin/python")
    return str(path) if path.is_file() else None


def main() -> None:
    """Run one case in this Python and print its row, for _run_in_own_environment."""
    parser = argparse.ArgumentParser(prog="python -m twice.bench")
    parser.add_argument("--specs", type=Path, required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--baseline", choices=[TWICE, *BASELINES], default=TWICE)
    arguments = parser.parse_args()
    [case] = [
        case for case in load_specs(arguments.specs) if case.id == arguments.case
    ]
    row = run_case(case, arguments.specs.resolve().parent, arguments.baseline)
    print(json.dumps(asdict(row)))


if __name__ == "__main__":
    main()
