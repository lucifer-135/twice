"""Sums up each schedule in numbers that a report and a run on AWS can both use."""

import json
from collections import Counter
from collections.abc import Callable, Set
from dataclasses import asdict, dataclass
from pathlib import Path

from twice.config import Contract
from twice.contracts import contract_for
from twice.effects import EffectClass, call_label, outbound_effects
from twice.oracle import Mask
from twice.recorder import CallRecord
from twice.redact import redact_strings
from twice.runner import RunResult
from twice.schedules import Schedule


@dataclass(frozen=True)
class Outcome:
    """What one schedule did, without anything that differs on every run.

    `numbers` maps a name such as "Stock d-1 blankets" to its final value, and
    `start` to its value before the first delivery. `calls` describes each AWS call in
    order, with the numbers that it changed. `dlq_count` is the number of messages
    that ended in the dead-letter queue.
    """

    schedule_id: str
    verdicts: list[str]
    start: dict[str, float]
    numbers: dict[str, float]
    exactly_once: list[str]
    dlq_count: int
    calls: list[dict]
    deliveries: list[dict]
    masked: list[str]
    multiset_tables: list[str]


def outcome_of(
    run: RunResult,
    clean: RunResult,
    mask: Mask,
    verdicts: list[str],
    overrides: dict[str, str],
    idempotency_tables: Set[str],
) -> Outcome:
    exactly_once = {
        resource
        for resource, effect in _resources(run) | _resources(clean)
        if contract_for(resource, effect, overrides, idempotency_tables)
        is Contract.EXACTLY_ONCE
    }

    def numbers_of(tables: dict, calls: list[CallRecord]) -> dict[str, float]:
        return numbers_from(
            tables,
            _count_outbound(calls),
            exactly_once,
            mask.paths,
            mask.multiset_tables,
        )

    start_tables = clean.initial_snapshot.tables
    return Outcome(
        schedule_id=run.schedule_id,
        verdicts=verdicts,
        start=numbers_of(start_tables, []),
        numbers=numbers_of(run.snapshot.tables, run.calls),
        exactly_once=sorted(exactly_once),
        dlq_count=len(run.dlq),
        calls=_describe_calls(run, start_tables, numbers_of),
        deliveries=[
            {
                "invocation": invocation.id,
                "receive_counts": invocation.receive_counts,
                "outcome": invocation.outcome,
            }
            for invocation in run.invocations
        ],
        masked=sorted(mask.paths),
        multiset_tables=sorted(mask.multiset_tables),
    )


def _describe_calls(
    run: RunResult,
    start_tables: dict,
    numbers_of: Callable[[dict, list[CallRecord]], dict[str, float]],
) -> list[dict]:
    """Say for each call whether it took effect, and the numbers that it changed.

    A number that is gone after the call, such as that of a deleted item, is None.
    """
    described = []
    tables, before = start_tables, numbers_of(start_tables, [])
    for position, call in enumerate(run.calls, start=1):
        tables = run.tables_after.get((call.invocation, call.index), tables)
        after = numbers_of(tables, run.calls[:position])
        described.append(
            {
                "invocation": call.invocation,
                "label": call_label(call),
                "line": call.line,
                "applied": call.applied,
                "error": call.error,
                "numbers": {
                    name: after.get(name)
                    for name in before | after
                    if after.get(name) != before.get(name)
                },
            }
        )
        before = after
    return described


def numbers_from(
    tables: dict[str, dict[str, dict]],
    outbound_counts: dict[str, int],
    exactly_once: Set[str],
    masked: Set[str],
    multiset_tables: Set[str],
) -> dict[str, float]:
    """Name every number that must be the same after each run.

    A resource that got no message has the number 0, so that a lost message is a
    number and not a gap. In a table with random keys only the items are counted.
    """
    numbers: dict[str, float] = {}
    for table, items in tables.items():
        resource = f"dynamodb:{table}"
        if resource not in exactly_once:
            continue
        if resource in multiset_tables:
            numbers[f"{table} items"] = len(items)
            continue
        for key, item in items.items():
            key_values = " ".join(str(value) for value in json.loads(key).values())
            for attribute, value in item.items():
                if _is_number(value) and f"{resource}|{key}|{attribute}" not in masked:
                    numbers[f"{table} {key_values} {attribute}"] = value

    for resource in exactly_once:
        service, _, name = resource.partition(":")
        if service not in ("dynamodb", "s3"):
            numbers[f"{name} notifications"] = outbound_counts.get(resource, 0)
    return numbers


def write_run_files(
    schedules: dict[str, Schedule], outcomes: dict[str, Outcome], out_dir: Path
) -> None:
    for folder in ("schedules", "outcomes"):
        (out_dir / folder).mkdir(parents=True, exist_ok=True)
    for schedule_id, schedule in schedules.items():
        write_redacted_json(
            out_dir / "schedules" / f"{schedule_id}.json", asdict(schedule)
        )
    for schedule_id, outcome in outcomes.items():
        write_redacted_json(
            out_dir / "outcomes" / f"{schedule_id}.json", asdict(outcome)
        )


def write_json(path: Path, document: object) -> None:
    text = json.dumps(document, indent=2, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")


def write_redacted_json(path: Path, document: object) -> None:
    """Write a file of the report, which the user may publish."""
    write_json(path, redact_strings(document))


def _resources(run: RunResult) -> set[tuple[str, EffectClass]]:
    """Return every table, bucket and message target of a run."""
    stored = [f"dynamodb:{table}" for table in run.snapshot.tables]
    stored += [f"s3:{bucket}" for bucket in run.snapshot.buckets]
    return {(resource, EffectClass.STATE_WRITE) for resource in stored} | {
        (resource, EffectClass.OUTBOUND) for resource in _count_outbound(run.calls)
    }


def _count_outbound(calls: list[CallRecord]) -> Counter:
    return Counter(resource for call in calls for resource, _ in outbound_effects(call))


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
