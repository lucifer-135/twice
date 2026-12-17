"""Runs the schedules of a handler, judges each one, and keeps the results."""

import shutil
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from twice.classifier import (
    Finding,
    FindingGroup,
    classify,
    consequence_sentence,
    group_findings,
    message_id_risks,
)
from twice.config import HandlerConfig
from twice.contracts import detect_idempotency_tables
from twice.coverage import (
    CoverageStats,
    count_interleavings,
    coverage_line,
    list_unexplored,
)
from twice.oracle import Mask, Violation, compute_mask, judge
from twice.outcomes import Outcome, outcome_of, write_redacted_json
from twice.report.writer import write_report
from twice.runner import RunResult, run_clean, run_schedule
from twice.schedules import (
    CONCURRENT,
    Schedule,
    clean_schedule,
    enumerate_schedules,
)

CLOCK_START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")
# The second clean run starts later, so that values made from the time differ.
CLEAN_RUN_DISTANCE = timedelta(days=1)

UNMODELED = "UNMODELED"
# The folders that each scan empties.
SCAN_FOLDERS = ("schedules", "outcomes", "regression")


class ScheduleFailure(Exception):
    """A schedule found something. The message is all that the user has to read."""


class HandlerFails(Exception):
    """A handler that never works, so there is nothing to compare its runs with."""


@dataclass(frozen=True)
class Reference:
    """What a handler does when nothing goes wrong."""

    clean: RunResult
    mask: Mask
    idempotency_tables: set[str]
    unmodeled: list[str]


@dataclass(frozen=True)
class FailedRun:
    """A schedule with violations, kept until every schedule has run."""

    schedule: Schedule
    run: RunResult
    violations: list[Violation]
    cfg: HandlerConfig
    reference: Reference


@dataclass(frozen=True)
class PlannedScan:
    """Everything that one handler should go through.

    `single_call_count` is the number of AWS calls that it makes for one message.
    """

    cfg: HandlerConfig
    schedules: list[Schedule]
    single_call_count: int


class Scan:
    """The results of every schedule that ran."""

    def __init__(self) -> None:
        self.unmodeled_handlers: dict[str, list[str]] = {}
        self.schedules: dict[str, Schedule] = {}
        self.groups: list[FindingGroup] = []
        self._outcomes: dict[str, Outcome] = {}
        self._failed_runs: list[FailedRun] = []
        self._risks: list[Finding] = []
        self._unmodeled: dict[str, list[str]] = {}
        self._planned: dict[str, PlannedScan] = {}

    def add_handler(self, planned: PlannedScan) -> None:
        self._planned[planned.cfg.name] = planned

    def add_outcome(self, schedule: Schedule, outcome: Outcome) -> None:
        self.schedules[schedule.id] = schedule
        self._outcomes[schedule.id] = outcome

    def add_failed_run(self, failed_run: FailedRun) -> None:
        self._failed_runs.append(failed_run)

    def add_risks(self, risks: list[Finding]) -> None:
        self._risks += risks

    def add_unmodeled(self, schedule: Schedule, targets: list[str]) -> None:
        self.schedules[schedule.id] = schedule
        self._unmodeled[schedule.id] = targets
        known = self.unmodeled_handlers.setdefault(schedule.handler, [])
        known += [target for target in targets if target not in known]

    def violations(self) -> list[Violation]:
        return [
            violation
            for failed_run in self._failed_runs
            for violation in failed_run.violations
        ]

    def findings(self) -> list[Finding]:
        """Classify the violations, which takes the results of every schedule."""
        return [
            finding
            for failed_run in self._failed_runs
            for finding in self._classify(failed_run)
        ] + self._risks

    def _classify(self, failed_run: FailedRun) -> list[Finding]:
        reference, cfg = failed_run.reference, failed_run.cfg
        return [
            classify(
                violation,
                failed_run.schedule,
                failed_run.run,
                reference.clean,
                cfg,
                self._counterpart_ok(failed_run.schedule),
                markers=set(cfg.markers) | reference.idempotency_tables,
                number=number,
            )
            for number, violation in enumerate(failed_run.violations, start=1)
        ]

    def _counterpart_ok(self, schedule: Schedule) -> bool | None:
        """Say whether the same schedule passed in the other environment."""
        if schedule.kind == CONCURRENT:
            return None
        for other in self.schedules.values():
            if (
                other.id in self._outcomes
                and other.env != schedule.env
                and (other.handler, other.kind) == (schedule.handler, schedule.kind)
                and other.steps == schedule.steps
            ):
                return not self._outcomes[other.id].verdicts
        return None

    def write(self, out_dir: Path, source_root: Path) -> None:
        """Replace the last scan. Results of other commands, like confirm/, stay."""
        findings = self.findings()
        self.groups = group_findings(findings, self.schedules)
        for name in SCAN_FOLDERS:
            shutil.rmtree(out_dir / name, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        write_redacted_json(out_dir / "unmodeled.json", self._unmodeled)
        write_report(
            findings,
            self.groups,
            self.schedules,
            self._outcomes,
            coverage={
                name: self._describe_coverage(planned, findings)
                for name, planned in self._planned.items()
            },
            bench=None,
            out_dir=out_dir,
            source_root=source_root,
            messages={
                name: planned.cfg.bodies for name, planned in self._planned.items()
            },
        )

    def _describe_coverage(self, planned: PlannedScan, findings: list[Finding]) -> str:
        judged = self._outcomes.keys() - self._unmodeled.keys()
        one_at_a_time = [one for one in planned.schedules if one.kind != CONCURRENT]
        at_once = [one for one in planned.schedules if one.kind == CONCURRENT]
        stats = CoverageStats(
            single_fault_run=sum(one.id in judged for one in one_at_a_time),
            single_fault_total=len(one_at_a_time),
            interleavings_run=sum(one.id in judged for one in at_once),
            interleavings_total=count_interleavings(planned.single_call_count),
            cap=planned.cfg.max_interleavings,
            reduction_applied=False,
            not_explored=list_unexplored(planned.cfg),
        )
        own_findings = [one for one in findings if one.handler == planned.cfg.name]
        return coverage_line(stats, len(own_findings))

    def describe(self) -> Iterator[str]:
        """Yield a line for each bug and for each handler that was not judged."""
        for group in self.groups:
            lead, count = group.lead, len(group.members)
            yield (
                f"{lead.sentence}  {lead.tw_id or 'unclassified'}  "
                f"{lead.file}:{lead.line}  {lead.id}  "
                f"seen in {count} {'schedule' if count == 1 else 'schedules'}"
            )
        for handler, targets in self.unmodeled_handlers.items():
            yield f"{UNMODELED}: {', '.join(targets)}  {handler}"


class HandlerScan:
    """Runs the schedules of one handler, and compares each with a clean run."""

    def __init__(
        self, cfg: HandlerConfig, contracts: dict[str, str], scan: Scan
    ) -> None:
        self._cfg = cfg
        self._contracts = contracts
        self._scan = scan

    def list_schedules(self) -> list[Schedule]:
        """Run the handler with nothing going wrong, and list what it must survive."""
        self._reference = self._run_clean()
        single_call_count = self._count_calls_of_one_message()
        schedules = enumerate_schedules(
            self._cfg,
            clean_call_count=_count_first_calls(self._reference.clean),
            single_call_count=single_call_count,
        )
        self._scan.add_handler(PlannedScan(self._cfg, schedules, single_call_count))
        return schedules

    def _count_calls_of_one_message(self) -> int:
        cfg = self._cfg
        if cfg.batch_size == 1:
            return _count_first_calls(self._reference.clean)
        alone = replace(cfg, bodies=cfg.bodies[:1], batch_size=1)
        return _count_first_calls(run_clean(alone, CLOCK_START, f"{cfg.name}-alone"))

    def _run_clean(self) -> Reference:
        cfg = self._cfg
        schedules = [
            clean_schedule(cfg, f"{cfg.name}-clean-{run}") for run in ("a", "b")
        ]
        first = run_schedule(schedules[0], cfg, CLOCK_START)
        second = run_schedule(schedules[1], cfg, CLOCK_START + CLEAN_RUN_DISTANCE)
        unmodeled = list(dict.fromkeys(first.unmodeled + second.unmodeled))
        if not unmodeled:
            self._check_that_it_works(first)

        reference = Reference(
            clean=first,
            mask=compute_mask(first, second),
            idempotency_tables=detect_idempotency_tables(first),
            unmodeled=unmodeled,
        )
        for schedule, run in zip(schedules, (first, second), strict=True):
            verdicts = [UNMODELED] if unmodeled else []
            self._record(schedule, run, reference, verdicts)
        if not unmodeled:
            message_ids = [message.message_id for message in schedules[0].messages]
            self._scan.add_risks(message_id_risks(first, cfg, message_ids))
        return reference

    def _check_that_it_works(self, clean: RunResult) -> None:
        # A handler that always fails ends each schedule in the same state as the
        # clean run, so every schedule would pass.
        for invocation in clean.invocations:
            if invocation.outcome != "returned":
                reason = invocation.error or "it stopped its own process"
                break
        else:
            if not clean.dlq:
                return
            reason = f"it reported {', '.join(clean.dlq)} as failed on every delivery"
        raise HandlerFails(
            f"{self._cfg.name} fails without any fault, so there is nothing to compare "
            f"with: {reason}"
        )

    def run(self, schedule: Schedule) -> None:
        """Run and judge one schedule, and raise ScheduleFailure for a finding."""
        if self._reference.unmodeled:
            self._fail_as_unmodeled(schedule, self._reference.unmodeled)
        try:
            self._run_and_judge(schedule)
        except ScheduleFailure:
            raise
        except Exception as error:
            # An error of Twice itself says nothing about the handler.
            reason = f"{type(error).__name__}: {error}"
            self._scan.add_unmodeled(schedule, [reason])
            raise

    def _run_and_judge(self, schedule: Schedule) -> None:
        run = run_schedule(schedule, self._cfg, CLOCK_START)
        if run.unmodeled:
            self._record(schedule, run, self._reference, [UNMODELED])
            self._fail_as_unmodeled(schedule, run.unmodeled)

        violations = judge(
            self._reference.clean,
            run,
            self._reference.mask,
            self._contracts,
            self._reference.idempotency_tables,
        )
        verdicts = [violation.verdict for violation in violations]
        self._record(schedule, run, self._reference, verdicts)
        if not violations:
            return
        self._scan.add_failed_run(
            FailedRun(schedule, run, violations, self._cfg, self._reference)
        )
        phrases = self._cfg.phrases
        raise ScheduleFailure(
            "\n".join(
                f"{consequence_sentence(violation, self._reference.clean, phrases)}\n"
                f"  {_describe(violation)}"
                for violation in violations
            )
        )

    def _fail_as_unmodeled(self, schedule: Schedule, targets: list[str]) -> None:
        self._scan.add_unmodeled(schedule, targets)
        raise ScheduleFailure(f"{UNMODELED}: {', '.join(targets)}")

    def _record(
        self,
        schedule: Schedule,
        run: RunResult,
        reference: Reference,
        verdicts: list[str],
    ) -> None:
        outcome = outcome_of(
            run,
            reference.clean,
            reference.mask,
            verdicts,
            self._contracts,
            reference.idempotency_tables,
        )
        self._scan.add_outcome(schedule, outcome)


def find_problem_with_folder(out_dir: Path) -> str | None:
    """Protect a folder of the user's own from being emptied by a scan."""
    if (out_dir / "findings.json").exists():
        return None
    for name in SCAN_FOLDERS:
        if (out_dir / name).exists():
            return (
                f"{out_dir} has a folder {name!r} but is no Twice report. "
                "Choose another output folder."
            )
    return None


def _count_first_calls(run: RunResult) -> int:
    return sum(call.invocation == "i1" for call in run.calls)


def _describe(violation: Violation) -> str:
    where = " ".join(filter(None, (violation.resource, violation.key)))
    ending = ", and a message is in the dead-letter queue" if violation.dlq else ""
    return (
        f"{violation.verdict} {where}: {violation.clean_count} in the clean run, "
        f"{violation.faulted_count} in this run{ending}"
    )
