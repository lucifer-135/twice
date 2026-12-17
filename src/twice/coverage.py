"""Says how much of a handler's possible failures a scan tried, and what it did not."""

import math
from dataclasses import dataclass

from twice.config import HandlerConfig
from twice.schedules import unexplored_kinds

INTERLEAVING_CAP = 2000
NEVER_EXPLORED = [
    "two faults in one run",
    "faults on paths the clean run did not take",
    "races between two different messages",
    "HTTP and other unmodelled calls",
]


@dataclass(frozen=True)
class CoverageStats:
    """`interleavings_total` counts every order of the calls of two deliveries.

    Only `cap` of them run. `reduction_applied` says that orders which cannot differ
    were left out.
    """

    single_fault_run: int
    single_fault_total: int
    interleavings_run: int
    interleavings_total: int
    reduction_applied: bool
    not_explored: list[str]
    cap: int = INTERLEAVING_CAP


def coverage_line(stats: CoverageStats, findings: int) -> str:
    reduction = ", after equivalence reduction" if stats.reduction_applied else ""
    line = (
        f"explored {stats.single_fault_run:,} of {stats.single_fault_total:,} "
        f"single-fault schedules and {stats.interleavings_run:,} of "
        f"{stats.interleavings_total:,} two-delivery interleavings "
        f"(cap {stats.cap:,}), over observed SDK-call sequences{reduction}; "
        f"not explored: {', '.join(stats.not_explored) or 'none'}"
    )
    if findings:
        return line
    return (
        f"{line}. 0 findings means no violation in the schedules explored, "
        "not that the handler is idempotent."
    )


def count_interleavings(call_count: int) -> int:
    """Count the orders of two deliveries that make this many calls each."""
    # Without a call there is nothing to put in order.
    return math.comb(2 * call_count, call_count) if call_count else 0


def list_unexplored(cfg: HandlerConfig) -> list[str]:
    return NEVER_EXPLORED + unexplored_kinds(cfg)
