"""Turns every schedule of every handler into a pytest item, and keeps the results."""

import shutil
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from twice.config import ConfigError, HandlerConfig, load_config
from twice.contracts import detect_idempotency_tables
from twice.oracle import Mask, Violation, compute_mask, judge
from twice.outcomes import Outcome, outcome_of, write_json, write_run_files
from twice.runner import RunResult, run_schedule
from twice.schedules import Schedule, clean_schedule, enumerate_schedules

CLOCK_START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")
# The second clean run starts later, so that values made from the time differ.
CLEAN_RUN_DISTANCE = timedelta(days=1)

UNMODELED = "UNMODELED"


class ScheduleFailure(Exception):
    """A schedule found something. The message is all that the user has to read."""


@dataclass(frozen=True)
class Reference:
    """What a handler does when nothing goes wrong."""

    clean: RunResult
    mask: Mask
    idempotency_tables: set[str]
    unmodeled: list[str]


class Scan:
    """The results of one pytest session."""

    def __init__(self, out_dir: Path) -> None:
        self._out_dir = out_dir
        self._schedules: dict[str, Schedule] = {}
        self._outcomes: dict[str, Outcome] = {}
        self._findings: list[dict] = []
        self._unmodeled: dict[str, list[str]] = {}

    def add_outcome(self, schedule: Schedule, outcome: Outcome) -> None:
        self._schedules[schedule.id] = schedule
        self._outcomes[schedule.id] = outcome

    def add_findings(self, schedule: Schedule, violations: list[Violation]) -> None:
        self._findings += [
            {"schedule_id": schedule.id, "handler": schedule.handler}
            | asdict(violation)
            for violation in violations
        ]

    def add_unmodeled(self, schedule: Schedule, targets: list[str]) -> None:
        self._unmodeled[schedule.id] = targets

    def find_problem_with_folder(self) -> str | None:
        """Protect a folder of the user's own from being emptied by a scan."""
        if (self._out_dir / "findings.json").exists():
            return None
        for name in ("schedules", "outcomes", "regression"):
            if (self._out_dir / name).exists():
                return (
                    f"{self._out_dir} has a folder {name!r} but is no Twice report. "
                    "Choose another output folder."
                )
        return None

    def write(self) -> None:
        """Replace the last scan. Results of other commands, like confirm/, stay."""
        for name in ("schedules", "outcomes", "regression"):
            shutil.rmtree(self._out_dir / name, ignore_errors=True)
        (self._out_dir / "groups.json").unlink(missing_ok=True)

        self._out_dir.mkdir(parents=True, exist_ok=True)
        write_json(self._out_dir / "findings.json", self._findings)
        write_json(self._out_dir / "unmodeled.json", self._unmodeled)
        write_run_files(self._schedules, self._outcomes, self._out_dir)


SCAN = pytest.StashKey[Scan]()


class TwiceFile(pytest.File):
    """The twice.toml file."""

    def collect(self) -> Iterator["TwiceHandler"]:
        try:
            config = load_config(self.path)
        except (ConfigError, OSError, ValueError) as error:
            raise self.CollectError(f"{self.path.name}: {error}") from error
        if not config.handlers:
            raise self.CollectError(f"{self.path.name} has no handler.<name> table")
        for name, handler_config in config.handlers.items():
            yield TwiceHandler.from_parent(
                self,
                name=name,
                handler_config=handler_config,
                contracts=config.contracts,
            )


class TwiceHandler(pytest.Collector):
    """One handler of twice.toml, with the clean runs that its schedules share."""

    def __init__(
        self, *, handler_config: HandlerConfig, contracts: dict[str, str], **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.handler_config = handler_config
        self._contracts = contracts

    def collect(self) -> Iterator["TwiceItem"]:
        self._reference = self._run_clean()
        first_batch_calls = [
            call for call in self._reference.clean.calls if call.invocation == "i1"
        ]
        for schedule in enumerate_schedules(
            self.handler_config, clean_call_count=len(first_batch_calls)
        ):
            yield TwiceItem.from_parent(self, name=schedule.id, schedule=schedule)

    def _run_clean(self) -> Reference:
        cfg = self.handler_config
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
        raise self.CollectError(
            f"{self.name} fails without any fault, so there is nothing to compare "
            f"with: {reason}"
        )

    def run_item(self, schedule: Schedule) -> None:
        """Run and judge one schedule, and raise ScheduleFailure for a finding."""
        scan = self.config.stash[SCAN]
        if self._reference.unmodeled:
            self._fail_as_unmodeled(schedule, self._reference.unmodeled)
        run = run_schedule(schedule, self.handler_config, CLOCK_START)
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
        scan.add_findings(schedule, violations)
        if violations:
            raise ScheduleFailure("\n".join(map(_describe, violations)))

    def _fail_as_unmodeled(self, schedule: Schedule, targets: list[str]) -> None:
        self.config.stash[SCAN].add_unmodeled(schedule, targets)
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
        self.config.stash[SCAN].add_outcome(schedule, outcome)


class TwiceItem(pytest.Item):
    """One schedule. It fails when the handler breaks a contract."""

    def __init__(self, *, schedule: Schedule, **kwargs) -> None:
        super().__init__(**kwargs)
        self._schedule = schedule

    def runtest(self) -> None:
        self.parent.run_item(self._schedule)

    def repr_failure(self, excinfo: pytest.ExceptionInfo) -> object:
        if isinstance(excinfo.value, ScheduleFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo)

    def reportinfo(self) -> tuple[Path, int | None, str]:
        return self.path, None, self.name


def _describe(violation: Violation) -> str:
    where = " ".join(filter(None, (violation.resource, violation.key)))
    ending = ", and a message is in the dead-letter queue" if violation.dlq else ""
    return (
        f"{violation.verdict} {where}: {violation.clean_count} in the clean run, "
        f"{violation.faulted_count} in this run{ending}"
    )
