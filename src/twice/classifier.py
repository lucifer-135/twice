"""Names the hazard behind each violation, and says what it means for the user."""

import json
import re
from collections.abc import Callable, Set
from dataclasses import dataclass
from pathlib import Path

from twice.config import HandlerConfig
from twice.effects import (
    has_not_exists_condition,
    item_key,
    outbound_effects,
    plain_params,
    state_writes,
)
from twice.faults import FaultKind
from twice.oracle import DUPLICATED, LOST, Violation
from twice.recorder import CallRecord
from twice.runner import RunResult
from twice.schedules import Schedule

# The more specific mechanism comes first.
PRECEDENCE = [
    "TW07a",
    "TW07b",
    "TW08",
    "TW09",
    "TW03",
    "TW04",
    "TW06",
    "TW02",
    "TW05",
    "TW01",
]


@dataclass(frozen=True)
class Finding:
    """One violation of one schedule, with its hazard ID and its line of code.

    `id` stays the same from scan to scan, so that a proof on AWS keeps matching.
    """

    id: str
    handler: str
    tw_id: str | None
    secondary: list[str]
    verdict: str
    resource: str
    key: str | None
    file: str
    line: int
    sentence: str
    schedule_id: str


@dataclass(frozen=True)
class FindingGroup:
    """All findings of one bug. `members` holds their IDs, the lead's included."""

    lead: Finding
    members: list[str]


@dataclass(frozen=True)
class Evidence:
    """Everything that the rules below may look at."""

    violation: Violation
    schedule: Schedule
    faulted: RunResult
    clean: RunResult
    counterpart_ok: bool | None
    markers: Set[str]


def classify(
    violation: Violation,
    schedule: Schedule,
    faulted: RunResult,
    clean: RunResult,
    cfg: HandlerConfig,
    counterpart_ok: bool | None,
    markers: Set[str],
    number: int = 1,
) -> Finding:
    """Turn a violation into a finding.

    `counterpart_ok` says whether the same schedule passed in the other environment,
    warm or cold, and is None when there is none. `markers` names the resources in
    which the handler notes that a message is done. `number` counts the violations
    of one schedule.
    """
    evidence = Evidence(violation, schedule, faulted, clean, counterpart_ok, markers)
    matching = [
        tw_id for tw_id in PRECEDENCE if tw_id in RULES and RULES[tw_id](evidence)
    ]
    file, line = _find_line(evidence, cfg.project_root)
    return Finding(
        id=f"{schedule.id}-v{number}",
        handler=schedule.handler,
        tw_id=matching[0] if matching else None,
        secondary=matching[1:],
        verdict=violation.verdict,
        resource=violation.resource,
        key=violation.key,
        file=file,
        line=line,
        sentence=consequence_sentence(violation, clean, cfg.phrases),
        schedule_id=schedule.id,
    )


def _is_repeated_effect(evidence: Evidence) -> bool:
    """TW01: the effect has nothing that stops a second delivery."""
    return evidence.violation.verdict == DUPLICATED


def _is_marked_before_effect(evidence: Evidence) -> bool:
    """TW02: the message was marked as done, and its effect had not happened yet."""
    if evidence.violation.verdict != LOST:
        return False
    if evidence.schedule.env == "warm" and evidence.counterpart_ok:
        # Only a module that outlived the failed invocation can hold this mark.
        return True
    failed = {
        step.invocation for step in evidence.schedule.steps if step.op == "fault"
    }
    return any(
        _is_marker_write(call, evidence)
        for call in evidence.faulted.calls
        if call.invocation in failed
    )


def _is_read_then_write_race(evidence: Evidence) -> bool:
    """TW03: two invocations read the same item before either of them wrote it."""
    if evidence.violation.verdict != DUPLICATED:
        return False
    if evidence.schedule.kind != "concurrent":
        return False
    invocations = {call.invocation for call in evidence.faulted.calls}
    racing = [
        invocation
        for invocation in invocations
        if _writes_what_it_read(evidence.faulted, invocation)
    ]
    return len(racing) > 1


def _is_warm_state(evidence: Evidence) -> bool:
    """TW04: only the memory of a warm environment stops a second delivery."""
    return (
        evidence.violation.verdict == DUPLICATED
        and evidence.schedule.env == "cold"
        and evidence.counterpart_ok is True
    )


def _is_sent_before_marker(evidence: Evidence) -> bool:
    """TW06: the message goes out before the handler notes that it is done."""
    if evidence.violation.verdict != DUPLICATED:
        return False
    order = []
    for call in evidence.clean.calls:
        if _is_marker_write(call, evidence):
            order.append("marker")
        elif _is_message_to(call, evidence.violation.resource):
            order.append("message")
    return order[:1] == ["message"] and "marker" in order


def _is_locked_by_powertools(evidence: Evidence) -> bool:
    """TW08: Powertools refused every retry, because the first try looked alive."""
    retries = evidence.faulted.invocations[1:]
    return (
        evidence.violation.verdict == LOST
        and evidence.violation.dlq
        and bool(retries)
        and all(
            retry.exception_type == "IdempotencyAlreadyInProgressError"
            for retry in retries
        )
    )


def _is_record_expired(evidence: Evidence) -> bool:
    """TW09: Powertools had forgotten the message when it was delivered again."""
    if evidence.violation.verdict != DUPLICATED:
        return False
    repeats = _calls_on(evidence.violation, evidence.faulted)
    if not repeats:
        return False
    repeated_in = repeats[-1].invocation
    started_at = {
        invocation.id: invocation.started_at
        for invocation in evidence.faulted.invocations
    }
    return any(
        fields.get("status") == "COMPLETED"
        and fields.get("expiration", float("inf")) < started_at[repeated_in]
        for call in evidence.faulted.calls
        if call.via_powertools and call.applied and call.invocation != repeated_in
        for fields in [_fields_set_by_update(call)]
    )


# TW05, TW07a and TW07b need schedules and checks that do not exist yet.
RULES: dict[str, Callable[[Evidence], bool]] = {
    "TW01": _is_repeated_effect,
    "TW02": _is_marked_before_effect,
    "TW03": _is_read_then_write_race,
    "TW04": _is_warm_state,
    "TW06": _is_sent_before_marker,
    "TW08": _is_locked_by_powertools,
    "TW09": _is_record_expired,
}


def _is_marker_write(call: CallRecord, evidence: Evidence) -> bool:
    """Say whether a write notes that a message is done.

    Either the resource is known to hold such notes, or the write only succeeds
    when its item does not exist yet.
    """
    for resource, _ in state_writes(call):
        if resource in evidence.markers:
            return True
        table = evidence.clean.snapshot.tables.get(resource.removeprefix("dynamodb:"))
        key_names = json.loads(next(iter(table))) if table else ()
        if any(has_not_exists_condition(call, name) for name in key_names):
            return True
    return False


def _is_message_to(call: CallRecord, resource: str) -> bool:
    return any(target == resource for target, _ in outbound_effects(call))


def _writes_what_it_read(run: RunResult, invocation: str) -> bool:
    """Say whether an invocation reads an item, then writes it without a condition."""
    read_items = []
    for call in run.calls:
        if call.invocation != invocation:
            continue
        if call.operation == "GetItem":
            params = plain_params(call)
            read_items.append((f"dynamodb:{params['TableName']}", params["Key"]))
        elif not _has_condition(call):
            for resource, written in state_writes(call):
                if any(
                    resource == read_resource and key.items() <= written.items()
                    for read_resource, key in read_items
                ):
                    return True
    return False


def _has_condition(call: CallRecord) -> bool:
    parts = [
        part for item in call.params.get("TransactItems", []) for part in item.values()
    ]
    return any("ConditionExpression" in part for part in [call.params, *parts])


def _fields_set_by_update(call: CallRecord) -> dict[str, object]:
    """Return the attributes that an update sets to a value it brings along."""
    params = plain_params(call)
    names = params.get("ExpressionAttributeNames", {})
    values = params.get("ExpressionAttributeValues", {})
    pairs = re.findall(r"(#?\w+)\s*=\s*(:\w+)", params.get("UpdateExpression", ""))
    return {names.get(name, name): values.get(value) for name, value in pairs}


def _calls_on(violation: Violation, run: RunResult) -> list[CallRecord]:
    """Return the calls that did the effect of a violation."""
    key_names = json.loads(violation.key) if _has_item_key(violation) else ()

    def is_same_item(written: dict | str) -> bool:
        if violation.key is None:
            return True
        if isinstance(written, str):
            return written == violation.key
        return item_key(written, key_names) == violation.key

    return [
        call
        for call in run.calls
        if _is_message_to(call, violation.resource)
        or any(
            resource == violation.resource and is_same_item(written)
            for resource, written in state_writes(call)
        )
    ]


def _has_item_key(violation: Violation) -> bool:
    return violation.key is not None and violation.resource.startswith("dynamodb:")


def _find_line(evidence: Evidence, project_root: Path) -> tuple[str, int]:
    """Return the line that did the effect once more, or that should have done it."""
    in_faulted = _calls_on(evidence.violation, evidence.faulted)
    in_clean = _calls_on(evidence.violation, evidence.clean)
    if evidence.violation.verdict == LOST:
        call = (in_clean or in_faulted)[-1]
    else:
        call = (in_faulted or in_clean)[-1]
    file = Path(call.file)
    if file.is_absolute() and file.is_relative_to(project_root):
        file = file.relative_to(project_root)
    return file.as_posix(), call.line


def consequence_sentence(
    violation: Violation, clean: RunResult, phrases: dict[str, str]
) -> str:
    """Say in plain words what happened, such as "40 blankets taken out twice"."""
    effect = _describe_effect(violation, clean, phrases)
    if violation.verdict == DUPLICATED:
        return f"{effect} twice"
    if violation.verdict == LOST:
        ending = " (message parked in the DLQ)" if violation.dlq else ""
        return f"Never happened: {effect}{ending}"
    return f"{effect} ended in a different state"


def _describe_effect(
    violation: Violation, clean: RunResult, phrases: dict[str, str]
) -> str:
    phrase = phrases.get(violation.resource)
    if phrase and "{delta}" in phrase:
        change = _find_change(violation, clean)
        phrase = phrase.replace("{delta}", f"{change:g}") if change else None
    if phrase:
        return phrase
    service, _, name = violation.resource.partition(":")
    if service in ("dynamodb", "s3"):
        return f"{name} updated"
    return f"Notification to {name} sent"


def _find_change(violation: Violation, clean: RunResult) -> float | None:
    """Return by how much the clean run changed the first number of the item."""
    table = violation.resource.removeprefix("dynamodb:")
    after = clean.snapshot.tables.get(table, {})
    before = clean.initial_snapshot.tables.get(table, {})
    if violation.key is not None:
        after = {violation.key: after.get(violation.key, {})}
    for key, item in after.items():
        for attribute, value in item.items():
            if attribute in json.loads(key) or not _is_number(value):
                continue
            change = abs(value - before.get(key, {}).get(attribute, 0))
            if change:
                return change
    return None


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def group_findings(
    findings: list[Finding], schedules: dict[str, Schedule]
) -> list[FindingGroup]:
    """Put the findings of one bug together, led by the easiest one to follow."""
    groups: dict[tuple, list[Finding]] = {}
    for finding in findings:
        bug = (
            finding.handler,
            finding.verdict,
            finding.resource,
            finding.key,
            finding.tw_id,
            finding.file,
            finding.line,
        )
        groups.setdefault(bug, []).append(finding)

    enumeration = list(schedules)

    def difficulty(finding: Finding) -> tuple[bool, int, int]:
        schedule = schedules[finding.schedule_id]
        is_warm_crash = (schedule.kind, schedule.env) == (FaultKind.CRASH_AFTER, "warm")
        fault_calls = [step.call or 0 for step in schedule.steps if step.op == "fault"]
        return (
            not is_warm_crash,
            min(fault_calls, default=0) if is_warm_crash else 0,
            enumeration.index(finding.schedule_id),
        )

    return [
        FindingGroup(
            lead=min(members, key=difficulty),
            members=[finding.id for finding in members],
        )
        for members in groups.values()
    ]
