"""Names the hazard behind each violation, and says what it means for the user."""

import ast
import hashlib
import json
import re
from collections.abc import Callable, Set
from dataclasses import dataclass
from pathlib import Path

from twice.config import HandlerConfig
from twice.effects import (
    EffectClass,
    classify_call,
    has_not_exists_condition,
    item_key,
    outbound_effects,
    plain_params,
    resource_of,
    state_writes,
)
from twice.faults import FaultKind
from twice.oracle import CONFLICT, DIVERGED, DUPLICATED, LOST, Violation
from twice.recorder import CallRecord
from twice.runner import RunResult
from twice.schedules import CONCURRENT, PARTIAL_BATCH, PRODUCER_RETRY, Schedule
from twice.sqs_model import parse_batch_response

RISK = "RISK"
# Services whose content can end wrong. The others receive messages.
STORES = ("dynamodb", "s3")

# The more specific mechanism comes first.
PRECEDENCE = [
    "TW10",
    # Only a producer retry can show it, and that schedule shows nothing else.
    "TW05",
    "TW07a",
    "TW07b",
    "TW08",
    "TW09",
    "TW03",
    "TW04",
    "TW06",
    "TW02",
    "TW11",
    "TW01",
]


@dataclass(frozen=True)
class Finding:
    """One violation of one schedule, with its hazard ID and its line of code.

    A RISK has no violation: the clean run shows a hazard that no schedule can reach.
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
    cfg: HandlerConfig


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
    evidence = Evidence(
        violation, schedule, faulted, clean, counterpart_ok, markers, cfg
    )
    matching = [
        tw_id for tw_id in PRECEDENCE if tw_id in RULES and RULES[tw_id](evidence)
    ]
    file, line = _find_line(evidence)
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
    failed = _failed_invocations(evidence.schedule)
    return any(
        _is_marker_write(call, evidence)
        # One transaction for both leaves no gap between the mark and the effect.
        and evidence.violation.resource not in dict(state_writes(call))
        for call in evidence.faulted.calls
        if call.invocation in failed
    )


def _is_read_then_write_race(evidence: Evidence) -> bool:
    """TW03: two invocations read the same item before either of them wrote it."""
    if evidence.violation.verdict != DUPLICATED:
        return False
    if evidence.schedule.kind != CONCURRENT:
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


def _is_batch_replayed(evidence: Evidence) -> bool:
    """TW07a: a message that was done came back, because its neighbour failed."""
    if evidence.violation.verdict != DUPLICATED:
        return False
    if evidence.schedule.kind != PARTIAL_BATCH:
        return False
    done_before_the_fault = evidence.schedule.steps[0].batch[0]
    return any(
        done_before_the_fault in retry.receive_counts
        for retry in evidence.faulted.invocations[1:]
    )


def _is_failure_unreported(evidence: Evidence) -> bool:
    """TW07b: the response named no failure, so the failed message was deleted."""
    if evidence.violation.verdict != LOST:
        return False
    if not evidence.cfg.report_batch_item_failures:
        return False
    failed = _failed_invocations(evidence.schedule)
    return any(
        invocation.id in failed
        and invocation.outcome == "returned"
        and parse_batch_response(invocation.response, batch_ids=[]).kind
        == "all_success"
        for invocation in evidence.faulted.invocations
    )


def _is_conflict(evidence: Evidence) -> bool:
    """TW10: two different messages used the same old value."""
    return evidence.violation.verdict == CONFLICT


def _is_new_message_id(evidence: Evidence) -> bool:
    """TW05 proven: the same request ran twice because it came with a new messageId.

    Without such a schedule, message_id_risks still reports TW05 as a RISK.
    """
    if (
        evidence.schedule.kind != PRODUCER_RETRY
        or evidence.violation.verdict != DUPLICATED
    ):
        return False
    # A handler with no check at all doubles here too, but that is TW01.
    message_ids = [message.message_id for message in evidence.schedule.messages]
    return bool(message_id_keys(evidence.faulted, message_ids))


def _is_overwritten_result(evidence: Evidence) -> bool:
    """TW11: the second delivery writes another result over the first one."""
    violation, run = evidence.violation, evidence.faulted
    if violation.verdict == DIVERGED:
        return True
    if violation.verdict != DUPLICATED or violation.key is None:
        return False
    # A handler that reads the item first may add to its old value, which is TW01.
    return all(
        call.operation in ("PutItem", "PutObject")
        for call in _calls_on(violation, run)
    ) and not any(_may_read(call, violation) for call in run.calls)


RULES: dict[str, Callable[[Evidence], bool]] = {
    "TW01": _is_repeated_effect,
    "TW02": _is_marked_before_effect,
    "TW03": _is_read_then_write_race,
    "TW04": _is_warm_state,
    "TW05": _is_new_message_id,
    "TW06": _is_sent_before_marker,
    "TW07a": _is_batch_replayed,
    "TW07b": _is_failure_unreported,
    "TW08": _is_locked_by_powertools,
    "TW09": _is_record_expired,
    "TW10": _is_conflict,
    "TW11": _is_overwritten_result,
}


def message_id_risks(
    clean: RunResult, cfg: HandlerConfig, message_ids: list[str]
) -> list[Finding]:
    """Turn each use of the messageId as a key into a TW05 finding."""
    return [
        Finding(
            id=f"{clean.schedule_id}-v{number}",
            handler=cfg.name,
            tw_id="TW05",
            secondary=[],
            verdict=RISK,
            resource=resource,
            key=None,
            file=_relative_file(call.file, cfg.project_root),
            line=call.line,
            sentence="Deduplicates on the SQS messageId; "
            "a producer retry with a new messageId runs again",
            schedule_id=clean.schedule_id,
        )
        for number, (resource, call) in enumerate(
            message_id_keys(clean, message_ids), start=1
        )
    ]


def message_id_keys(
    run: RunResult, message_ids: list[str]
) -> list[tuple[str, CallRecord]]:
    """Find the tables, and the writes to them, that know a message by its messageId.

    An item under that key is not enough, because it can be a plain log entry. The
    handler must also look whether the item exists, by a condition or by reading it
    first. Each line of code is listed once.
    """
    read_items: list[tuple[str, dict]] = []
    found: dict[tuple[str, str, int], CallRecord] = {}
    for call in run.calls:
        if call.operation == "GetItem":
            read_items.append((resource_of(call), plain_params(call)["Key"]))
        for resource, written in state_writes(call):
            key = _key_of(written, resource, run)
            if not any(_holds_message_id(value, message_ids) for value in key.values()):
                continue
            if (resource, key) in read_items or any(
                has_not_exists_condition(call, name) for name in key
            ):
                found.setdefault((resource, call.file, call.line), call)
    return [(resource, call) for (resource, _, _), call in found.items()]


def _key_of(written: dict | str, resource: str, run: RunResult) -> dict:
    """Return the key attributes of a written DynamoDB item."""
    table = run.snapshot.tables.get(resource.removeprefix("dynamodb:"))
    if not table or isinstance(written, str):
        return {}
    return {name: written[name] for name in json.loads(next(iter(table)))}


def _holds_message_id(value: object, message_ids: list[str]) -> bool:
    if value in message_ids:
        return True
    # Powertools stores "<function name>#<MD5 of the key as JSON>".
    _, _, stored_hash = str(value).rpartition("#")
    return stored_hash in {
        hashlib.md5(json.dumps(message_id).encode(), usedforsecurity=False).hexdigest()
        for message_id in message_ids
    }


def _failed_invocations(schedule: Schedule) -> set[str]:
    return {step.invocation for step in schedule.steps if step.op == "fault"}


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


def _may_read(call: CallRecord, violation: Violation) -> bool:
    """Say whether a call reads the item of a violation, or a list that may hold it."""
    if classify_call(call.service, call.operation) is not EffectClass.READ:
        return False
    if resource_of(call) != violation.resource:
        return False
    key = plain_params(call).get("Key")
    if isinstance(key, dict):
        key = item_key(key, key)
    return key is None or key == violation.key


def _has_item_key(violation: Violation) -> bool:
    return violation.key is not None and violation.resource.startswith("dynamodb:")


def _find_line(evidence: Evidence) -> tuple[str, int]:
    """Return the line that did the effect once more, or that should have done it."""
    project_root = evidence.cfg.project_root
    in_faulted = _calls_on(evidence.violation, evidence.faulted)
    in_clean = _calls_on(evidence.violation, evidence.clean)
    if not in_faulted and not in_clean:
        # For example a write at import time, which belongs to no delivery.
        return _handler_definition(evidence.cfg)
    if evidence.violation.verdict == LOST:
        call = (in_clean or in_faulted)[-1]
    else:
        call = (in_faulted or in_clean)[-1]
    return _relative_file(call.file, project_root), call.line


def _handler_definition(cfg: HandlerConfig) -> tuple[str, int]:
    module = ast.parse(cfg.entry_file.read_bytes())
    lines = [
        node.lineno
        for node in module.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == cfg.entry_function
    ]
    # An imported handler or a class has no `def` line in this file.
    line = lines[0] if lines else 1
    return _relative_file(str(cfg.entry_file), cfg.project_root), line


def _relative_file(filename: str, project_root: Path) -> str:
    """Leave out the developer's own folders, which do not belong in a report."""
    file = Path(filename)
    if file.is_absolute() and file.is_relative_to(project_root):
        file = file.relative_to(project_root)
    return file.as_posix()


def consequence_sentence(
    violation: Violation, clean: RunResult, phrases: dict[str, str]
) -> str:
    """Say in plain words what happened, such as "40 blankets taken out twice"."""
    service, _, name = violation.resource.partition(":")
    if violation.verdict == CONFLICT:
        if service in STORES:
            return (
                f"{name} ended in a state that neither order of the two messages gives"
            )
        return f"{name} received messages that neither order gives"
    effect = _describe_effect(violation, clean, phrases)
    if violation.verdict == DUPLICATED:
        return f"{effect} twice"
    if violation.verdict == LOST:
        ending = " (message parked in the DLQ)" if violation.dlq else ""
        return f"Never happened: {effect}{ending}"
    return f"{effect} with another result"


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
    if service in STORES:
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
            first = before.get(key, {}).get(attribute, 0)
            if attribute in json.loads(key) or not (
                _is_number(value) and _is_number(first)
            ):
                continue
            change = abs(value - first)
            if change:
                return change
    return None


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def group_findings(
    findings: list[Finding], schedules: dict[str, Schedule]
) -> list[FindingGroup]:
    """Put the findings of one bug together, led by the easiest one to follow.

    A line that fails for several items is one bug, so the key of the item is left out.
    """
    groups: dict[tuple, list[Finding]] = {}
    for finding in findings:
        bug = (
            finding.handler,
            # The verdict of TW11 only says on which side of the write the crash was.
            finding.verdict if finding.tw_id != "TW11" else None,
            finding.resource,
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
