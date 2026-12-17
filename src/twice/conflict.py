"""Finds results that two messages can only give when they run at the same time.

Each message may be handled correctly on its own, however often it is delivered, and
two of them can still get in each other's way. There is no single right result to
compare with, because either message may come first. So a run is right when it ends
as one of the two orders does. This is known as serializability in databases.
"""

from collections.abc import Set
from dataclasses import replace
from datetime import datetime

from twice.config import HandlerConfig
from twice.oracle import CONFLICT, Mask, Violation, judge
from twice.runner import RunResult, run_schedule
from twice.schedules import serial_schedule


def run_serial(cfg: HandlerConfig, order: str, clock_start: datetime) -> RunResult:
    """Handle the two messages one after the other, with nothing going wrong.

    `order` is "ab" to start with the first sample message, or "ba".
    """
    return run_schedule(serial_schedule(cfg, order), cfg, clock_start)


def judge_conflict(
    ab: RunResult,
    ba: RunResult,
    run: RunResult,
    mask: Mask,
    overrides: dict[str, str],
    idempotency_tables: Set[str],
) -> list[Violation]:
    """List what differs from the nearer serial order, or nothing if one matches."""
    differences = [
        judge(serial, run, mask, overrides, idempotency_tables) for serial in (ab, ba)
    ]
    # min() returns the first one on a tie, which is "ab".
    return [
        replace(violation, verdict=CONFLICT)
        for violation in min(differences, key=len)
    ]
