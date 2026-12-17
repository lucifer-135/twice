"""Says how much of a handler's possible failures a scan tried, and what it did not."""

import math
from dataclasses import dataclass

from twice.config import HandlerConfig
from twice.schedules import Schedule, unexplored_kinds

TWO_FAULTS = "two faults in one run"
OTHER_PATHS = "faults on paths the clean run did not take"
RACES_OF_MESSAGES = "races between two different messages"
OTHER_RACES_OF_MESSAGES = "races between messages other than the two given"
UNMODELED_CALLS = "HTTP and other unmodelled calls"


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
    cap: int
    reduction_applied: bool
    not_explored: list[str]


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


def count_interleavings(first_calls: int, second_calls: int) -> int:
    """Count the orders of two deliveries that make this many calls."""
    if not first_calls or not second_calls:
        # There is nothing to put in order.
        return 0
    return math.comb(first_calls + second_calls, first_calls)


def covers_every_order(conflicts: list[Schedule], call_counts: dict[str, int]) -> bool:
    """Say whether two different messages were tried in every order of their calls.

    `call_counts` maps the ID of each judged schedule to the calls of its run. A race
    can send a handler another way, where it makes more calls than its schedule lists.
    Twice ran those in one order only.
    """
    if not conflicts:
        return False
    order = conflicts[0].interleaving
    total = count_interleavings(order.count("i1"), order.count("i2"))
    return len(conflicts) == total and all(
        conflict.id in call_counts
        and call_counts[conflict.id] <= len(conflict.interleaving)
        for conflict in conflicts
    )


def list_unexplored(cfg: HandlerConfig, covers_conflict: bool) -> list[str]:
    return [
        TWO_FAULTS,
        OTHER_PATHS,
        OTHER_RACES_OF_MESSAGES if covers_conflict else RACES_OF_MESSAGES,
        UNMODELED_CALLS,
        *unexplored_kinds(cfg),
    ]
