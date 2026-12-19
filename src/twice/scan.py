"""Runs the schedules of a handler, judges each one, and keeps the results."""

import shutil
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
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
from twice.config import ConfigError, HandlerConfig
from twice.conflict import judge_conflict, run_serial
from twice.contracts import detect_idempotency_tables
from twice.keyinfer import KeyInference, infer_business_key
from twice.coverage import (
    CoverageStats,
    count_interleavings,
    coverage_line,
    covers_every_order,
    list_unexplored,
)
from twice.oracle import CONFLICT, Mask, Violation, compute_mask, judge
from twice.outcomes import Outcome, outcome_of, write_redacted_json
from twice.report.writer import write_report
from twice.runner import RunResult, run_clean, run_schedule
from twice.schedules import (
    CONCURRENT,
    TWO_MESSAGES,
    Schedule,
    clean_schedule,
    enumerate_conflicts,
    enumerate_schedules,
    serial_schedule,
)

CLOCK_START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")
# The second clean run starts later, so that values made from the time differ. After
# whole days or hours, a time of day or its minutes would be the same again.
CLEAN_RUN_DISTANCE = timedelta(days=1, hours=1, minutes=7, seconds=13)

UNMODELED = "UNMODELED"
# The folders that each scan empties.
SCAN_FOLDERS = ("schedules", "outcomes", "regression")


class ScheduleFailure(Exception):
    """A schedule found something. The message is all that the user has to read."""


class HandlerFails(Exception):
    """A handler that never works, so there is nothing to compare its runs with."""


@dataclass(frozen=True)
class Reference:
    """What a handler does when nothing goes wrong.

    Two different messages may come in either order. Then `clean` is the run that
    starts with the first one, and `reverse` is the other run.
    """

    clean: RunResult
    mask: Mask
    idempotency_tables: set[str]
    unmodeled: list[str]
    reverse: RunResult | None = None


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
        # Proposals only: Twice never applies an inferred key by itself.
        self.business_keys: dict[str, KeyInference] = {}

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
        write_redacted_json(
            out_dir / "business_keys.json",
            {name: asdict(inference) for name, inference in self.business_keys.items()},
        )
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
                name: planned.cfg.all_bodies for name, planned in self._planned.items()
            },
        )

    def _describe_coverage(self, planned: PlannedScan, findings: list[Finding]) -> str:
        judged = self._outcomes.keys() - self._unmodeled.keys()
        at_once, conflicts = (
            [one for one in planned.schedules if one.kind == kind]
            for kind in (CONCURRENT, TWO_MESSAGES)
        )
        one_at_a_time = [one for one in planned.schedules if not one.interleaving]
        call_counts = {name: len(self._outcomes[name].calls) for name in judged}
        stats = CoverageStats(
            single_fault_run=sum(one.id in judged for one in one_at_a_time),
            single_fault_total=len(one_at_a_time),
            interleavings_run=sum(one.id in judged for one in at_once),
            interleavings_total=count_interleavings(
                planned.single_call_count, planned.single_call_count
            ),
            cap=planned.cfg.max_interleavings,
            reduction_applied=False,
            not_explored=list_unexplored(
                planned.cfg, covers_every_order(conflicts, call_counts)
            ),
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
        retried = {g.lead.handler for g in self.groups if g.lead.tw_id == "TW05"}
        for handler in sorted(retried & self.business_keys.keys()):
            yield _key_advice(handler, self.business_keys[handler])


class HandlerScan:
    """Runs the schedules of one handler, and compares each with a clean run."""

    def __init__(
        self, cfg: HandlerConfig, contracts: dict[str, str], scan: Scan
    ) -> None:
        self._cfg = cfg
        self._contracts = contracts
        self._scan = scan
        self._conflict_reference: Reference | None = None
        self._schedules: list[Schedule] | None = None
        self._failures: dict[str, ScheduleFailure | None] = {}

    def list_schedules(self) -> list[Schedule]:
        """Run the handler with nothing going wrong, and list what it must survive."""
        if self._schedules is None:
            self._schedules = self._plan()
        return self._schedules

    def _plan(self) -> list[Schedule]:
        self._reference = self._run_clean()
        single_call_count = self._count_calls_of_one_message()
        schedules = enumerate_schedules(
            self._cfg,
            clean_call_count=_count_first_calls(self._reference.clean),
            single_call_count=single_call_count,
        )
        if self._cfg.conflict_body:
            self._conflict_reference = self._run_serial()
            schedules += enumerate_conflicts(
                self._cfg,
                first_calls=_count_first_calls(self._conflict_reference.clean),
                second_calls=_count_first_calls(self._conflict_reference.reverse),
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
        if not unmodeled:
            self._scan.business_keys[cfg.name] = infer_business_key(first, cfg.bodies)
        for schedule, run in zip(schedules, (first, second), strict=True):
            verdicts = [UNMODELED] if unmodeled else []
            self._record(schedule, run, reference, verdicts)
        if not unmodeled:
            message_ids = [message.message_id for message in schedules[0].messages]
            self._scan.add_risks(message_id_risks(first, cfg, message_ids))
        return reference

    def _run_serial(self) -> Reference:
        """Run the two conflicting messages in both orders, each at two times."""
        (ab, later_ab), (ba, later_ba) = (
            [
                run_serial(self._cfg, order, start)
                for start in (CLOCK_START, CLOCK_START + CLEAN_RUN_DISTANCE)
            ]
            for order in ("ab", "ba")
        )
        runs = (ab, later_ab, ba, later_ba)
        unmodeled = [target for run in runs for target in run.unmodeled]
        if not unmodeled:
            self._check_that_conflict_message_works(ba)

        reference = Reference(
            clean=ab,
            mask=compute_mask(ab, later_ab).joined_with(compute_mask(ba, later_ba)),
            idempotency_tables=(
                detect_idempotency_tables(ab) | detect_idempotency_tables(ba)
            ),
            unmodeled=list(dict.fromkeys(unmodeled)),
            reverse=ba,
        )
        for order, run in (("ab", ab), ("ba", ba)):
            verdicts = [UNMODELED] if unmodeled else []
            self._record(serial_schedule(self._cfg, order), run, reference, verdicts)
        return reference

    def _check_that_conflict_message_works(self, ba: RunResult) -> None:
        """Check the message that comes first in this run, so nothing stood in its way.

        If it always failed, both orders would end like the first message alone, and
        no conflict could ever show.
        """
        first = ba.invocations[0]
        if first.outcome == "returned" and "m2" not in ba.dlq:
            return
        reason = first.error or "it was not handled"
        raise HandlerFails(
            f"{self._cfg.name} with its conflict_message fails without any fault, so "
            f"there is nothing to compare with: {reason}"
        )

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
        """Run and judge one schedule, and raise ScheduleFailure for a finding.

        A marked test can need the verdict of a schedule that has run already. It gets
        the same one, because a second run would count the finding twice.
        """
        if schedule.id not in self._failures:
            try:
                self._run_once(schedule)
                self._failures[schedule.id] = None
            except ScheduleFailure as failure:
                self._failures[schedule.id] = failure
        failure = self._failures[schedule.id]
        if failure:
            raise failure

    def _run_once(self, schedule: Schedule) -> None:
        reference = self._reference_for(schedule)
        if reference.unmodeled:
            self._fail_as_unmodeled(schedule, reference.unmodeled)
        try:
            self._run_and_judge(schedule, reference)
        except ScheduleFailure:
            raise
        except Exception as error:
            # An error of Twice itself says nothing about the handler.
            reason = f"{type(error).__name__}: {error}"
            self._scan.add_unmodeled(schedule, [reason])
            raise

    def _reference_for(self, schedule: Schedule) -> Reference:
        if schedule.kind != TWO_MESSAGES:
            return self._reference
        if self._conflict_reference is None:
            raise ConfigError(
                f"handler.{self._cfg.name} has no conflict_message, and the schedule "
                f"{schedule.id} needs one"
            )
        return self._conflict_reference

    def _run_and_judge(self, schedule: Schedule, reference: Reference) -> None:
        run = run_schedule(schedule, self._cfg, CLOCK_START)
        if run.unmodeled:
            self._record(schedule, run, reference, [UNMODELED])
            self._fail_as_unmodeled(schedule, run.unmodeled)

        violations = self._judge(run, reference)
        verdicts = [violation.verdict for violation in violations]
        self._record(schedule, run, reference, verdicts)
        if not violations:
            return
        self._scan.add_failed_run(
            FailedRun(schedule, run, violations, self._cfg, reference)
        )
        phrases = self._cfg.phrases
        raise ScheduleFailure(
            "\n".join(
                f"{consequence_sentence(violation, reference.clean, phrases)}\n"
                f"  {_describe(violation)}"
                for violation in violations
            )
        )

    def _judge(self, run: RunResult, reference: Reference) -> list[Violation]:
        rules = (reference.mask, self._contracts, reference.idempotency_tables)
        if reference.reverse:
            return judge_conflict(reference.clean, reference.reverse, run, *rules)
        return judge(reference.clean, run, *rules)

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


def _key_advice(handler: str, inference: KeyInference) -> str:
    if inference.chosen:
        return (
            f"{handler}: key the check on {inference.chosen}; for Powertools, "
            f'event_key_jmespath="{inference.jmespath}" (inferred, check it first)'
        )
    return (
        f"{handler}: Twice could not tell which field names the request "
        f"({inference.abstained_reason}); set event_key_jmespath to that field"
    )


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
    expected_in = (
        "one after the other" if violation.verdict == CONFLICT else "in the clean run"
    )
    return (
        f"{violation.verdict} {where}: {violation.clean_count} {expected_in}, "
        f"{violation.faulted_count} in this run{ending}"
    )
