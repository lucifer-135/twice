"""Repeats one finding on real AWS and compares the numbers with the local run."""

import json
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import boto3

from twice.classifier import RISK
from twice.config import HandlerConfig, TwiceConfig
from twice.confirm.bundle import stage_bundle, unbundled_imports
from twice.confirm.evidence import collect_evidence, console_links, redact
from twice.confirm.faultplan import ConfirmPlan
from twice.confirm.local_setup import LocalSetup, read_local_setup
from twice.confirm.stack import (
    Attempt,
    ConfirmError,
    ConfirmStack,
    PlannedMessage,
    delete_stack,
    has_line,
    stack_name_for,
)
from twice.confirm.template import build_template
from twice.effects import index_items
from twice.faults import FaultKind
from twice.outcomes import Outcome, numbers_from, write_json, write_redacted_json
from twice.redact import redact_strings
from twice.schedules import Schedule, from_json

CONFIRMED = "CONFIRMED"
NOT_REPRODUCED = "NOT_REPRODUCED"
NOT_CONFIRMABLE = "NOT_CONFIRMABLE"

CONCURRENT = "concurrent"
CRASH_KINDS = (
    FaultKind.CRASH_BEFORE,
    FaultKind.CRASH_AFTER,
    FaultKind.CRASH_AT_END,
)
CONFIRMABLE_KINDS = (
    *CRASH_KINDS,
    FaultKind.ERROR,
    FaultKind.ERROR_AFTER_APPLY,
    CONCURRENT,
)
MAX_ATTEMPTS = 3
# Marks the messages that get the fault, so that the others meet none, as locally.
FAULTED_ROLE = "a"


@dataclass(frozen=True)
class ConfirmResult:
    """The proof for one finding. `note` says why there is none."""

    finding_id: str
    status: str
    aws_numbers: dict[str, float]
    local_faulted: dict[str, float]
    local_clean: dict[str, float]
    receive_count_2_seen: bool
    stack_name: str
    aws_dlq_count: int
    local_dlq_count: int
    last_delivery_matches: bool
    region: str
    ran_at: str
    note: str = ""
    # What AWS showed besides the numbers; written to evidence/, not to confirm/.
    evidence: dict | None = None


@dataclass(frozen=True)
class Comparison:
    """One attempt on AWS, held against the local run."""

    status: str
    aws_numbers: dict[str, float]
    receive_count_2_seen: bool
    last_delivery_matches: bool
    dlq_count: int


NO_COMPARISON = Comparison(
    NOT_CONFIRMABLE,
    aws_numbers={},
    receive_count_2_seen=False,
    last_delivery_matches=False,
    dlq_count=0,
)


def run_confirm(
    finding_id: str,
    report_dir: Path,
    config: TwiceConfig,
    keep_stack: bool = False,
    region: str | None = None,
) -> ConfirmResult:
    findings = _read_findings(report_dir)
    finding = _find(finding_id, findings, report_dir)
    cfg = config.handlers[finding["handler"]]
    schedule_id = finding["schedule_id"]
    schedule_file = report_dir / "schedules" / f"{schedule_id}.json"
    schedule = from_json(schedule_file.read_text(encoding="utf-8"))
    faulted = _read_outcome(report_dir, schedule_id)
    clean = _read_outcome(report_dir, f"{cfg.name}-clean-a")
    region = region or boto3.Session().region_name
    if region is None:
        raise ConfirmError("no AWS Region is set; name one with --region")

    setup = read_local_setup(cfg)
    stack = ConfirmStack(stack_name_for(cfg.name), region, setup)
    note = why_not_confirmable(finding, schedule, cfg, setup, faulted, clean)
    if not note and schedule.kind == CONCURRENT and _trusts_message_id(cfg, findings):
        note = (
            "the handler knows a message by its messageId, and on AWS two messages "
            "with IDs of their own stand in for two deliveries of one"
        )
    comparison, evidence = NO_COMPARISON, None
    if not note:
        comparison, evidence = _run_on_aws(
            stack, cfg, schedule, setup, faulted, clean, keep_stack, finding
        )
    return ConfirmResult(
        finding_id=finding_id,
        status=comparison.status,
        aws_numbers=comparison.aws_numbers,
        local_faulted=faulted.numbers,
        local_clean=clean.numbers,
        receive_count_2_seen=comparison.receive_count_2_seen,
        stack_name=stack.name,
        aws_dlq_count=comparison.dlq_count,
        local_dlq_count=faulted.dlq_count,
        last_delivery_matches=comparison.last_delivery_matches,
        region=region,
        ran_at=datetime.now(UTC).isoformat(timespec="seconds"),
        note=note,
        evidence=evidence,
    )


def write_result(result: ConfirmResult, report_dir: Path) -> Path:
    """Write the proof to confirm/, and what AWS showed besides to evidence/."""
    path = report_dir / "confirm" / f"{result.finding_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    proof = asdict(result)
    evidence = proof.pop("evidence")
    write_redacted_json(path, proof)
    if evidence is not None:
        evidence_path = report_dir / "evidence" / f"{result.finding_id}.json"
        evidence_path.parent.mkdir(parents=True, exist_ok=True)
        write_redacted_json(evidence_path, evidence)
    return path


def _read_findings(report_dir: Path) -> list[dict]:
    path = report_dir / "findings.json"
    if not path.is_file():
        raise ConfirmError(f"{report_dir} holds no scan; run `twice scan` first")
    return json.loads(path.read_text(encoding="utf-8"))


def _find(finding_id: str, findings: list[dict], report_dir: Path) -> dict:
    for finding in findings:
        if finding["id"] == finding_id:
            return finding
    raise ConfirmError(f"{report_dir / 'findings.json'} has no finding {finding_id}")


def _trusts_message_id(cfg: HandlerConfig, findings: list[dict]) -> bool:
    """Say whether the scan saw the handler use the messageId as a key."""
    return any(
        (finding["handler"], finding["verdict"], finding["tw_id"])
        == (cfg.name, RISK, "TW05")
        for finding in findings
    )


def _read_outcome(report_dir: Path, schedule_id: str) -> Outcome:
    path = report_dir / "outcomes" / f"{schedule_id}.json"
    return Outcome(**json.loads(path.read_text(encoding="utf-8")))


def why_not_confirmable(
    finding: dict,
    schedule: Schedule,
    cfg: HandlerConfig,
    setup: LocalSetup,
    faulted: Outcome,
    clean: Outcome,
) -> str:
    """Return the reason, or an empty text when AWS can show the finding."""
    resource = finding["resource"]
    service, _, name = resource.partition(":")
    if finding["verdict"] == RISK:
        return "a risk has no number that a run could show"
    if service not in ("dynamodb", "sns"):
        return f"this version does not confirm effects on {resource}"
    if schedule.kind not in CONFIRMABLE_KINDS:
        return f"AWS cannot be made to repeat a schedule of kind {schedule.kind}"
    if cfg.python_env:
        return f"the handler runs in its own environment, {cfg.python_env}"
    missing = unbundled_imports(cfg.entry_file)
    if missing:
        return f"the function would lack {', '.join(sorted(missing))}"
    if name not in {value.rpartition(":")[2] for value in setup.env_map.values()}:
        return f"the stack renames {name}, and no environment variable passes that on"
    if faulted.numbers == clean.numbers:
        return "the faulted run ends with the same numbers as the clean run"
    return ""


def _run_on_aws(
    stack: ConfirmStack,
    cfg: HandlerConfig,
    schedule: Schedule,
    setup: LocalSetup,
    faulted: Outcome,
    clean: Outcome,
    keep_stack: bool,
    finding: dict,
) -> tuple[Comparison, dict]:
    messages = plan_messages(schedule, faulted.deliveries, cfg.bodies)
    last_receive = max(message.receive_count for message in messages)
    # Each delivery may wait for a whole visibility timeout.
    time_limit = max(300, last_receive * cfg.visibility_timeout_seconds + 120)
    template = build_template(
        cfg,
        plan_fault(schedule, cfg.function_timeout_seconds),
        setup.tables,
        setup.topics,
        setup.env_map,
        runtime=f"python3.{sys.version_info.minor}",
    )
    with tempfile.TemporaryDirectory(prefix="twice-confirm-") as build_dir:
        stage_bundle(cfg, Path(build_dir) / "bundle")
        template_file = Path(build_dir) / "template.json"
        write_json(template_file, template)
        try:
            stack.deploy(template_file)
            started_at = int(time.time()) - 60
            comparison = repeat_until_confirmed(
                lambda: stack.run(messages, time_limit), schedule, faulted, clean
            )
            # Before the stack goes, because deleting it also deletes its log group.
            return comparison, _evidence(stack, setup, finding, started_at, keep_stack)
        finally:
            # Also after an error, because a stack that failed halfway stays too.
            if not keep_stack:
                delete_stack(stack.name, stack.region)


def _evidence(
    stack: ConfirmStack,
    setup: LocalSetup,
    finding: dict,
    started_at: int,
    keep_stack: bool,
) -> dict:
    attempt = stack.last_attempt
    service, _, table = finding["resource"].partition(":")
    items: tuple[dict, dict] = ({}, {})
    if service == "dynamodb" and table in setup.tables:
        key_schema = setup.tables[table]["KeySchema"]
        items = (
            index_items(setup.items[table], key_schema),
            attempt.tables.get(table, {}),
        )
    log_group = stack.outputs["LogGroupName"]
    # A deleted stack takes its log and tables along, so links would lead nowhere.
    links = []
    if keep_stack:
        table_name = stack.table_name(table) if service == "dynamodb" else None
        links = console_links(stack.region, log_group, table_name)
    evidence = collect_evidence(
        finding["id"],
        set(attempt.sent),
        stack.logs,
        log_group,
        started_at,
        items,
        links,
        expected=sum(line["twice"] == "invoke" for line in attempt.lines),
    )
    return asdict(redact(evidence))


def plan_fault(schedule: Schedule, timeout_seconds: int) -> ConfirmPlan:
    if schedule.kind == CONCURRENT:
        first = schedule.interleaving[0]
        calls_before_the_other = next(
            number
            for number, invocation in enumerate(schedule.interleaving)
            if invocation != first
        )
        # Half the timeout leaves the other invocation time to read and write.
        return ConfirmPlan(
            FaultKind.PAUSE_AFTER,
            call=calls_before_the_other,
            role=FAULTED_ROLE,
            pause_ms=timeout_seconds * 1000 // 2,
        )
    [fault] = [step for step in schedule.steps if step.op == "fault"]
    return ConfirmPlan(fault.kind, call=fault.call, role=FAULTED_ROLE)


def plan_messages(
    schedule: Schedule, deliveries: list[dict], bodies: list[str]
) -> list[PlannedMessage]:
    """List the messages to send, with the last local delivery of each."""
    body_of = {message.ref: bodies[message.body_index] for message in schedule.messages}
    if schedule.kind == CONCURRENT:
        # SQS cannot be made to deliver one message twice at the same moment, so two
        # messages with the same body take its place.
        [ref] = schedule.steps[0].batch
        first = schedule.interleaving[0]
        outcomes = {entry["invocation"]: entry["outcome"] for entry in deliveries}
        [other] = {step.invocation for step in schedule.steps} - {first}
        return [
            PlannedMessage(body_of[ref], role, 1, outcomes[invocation] == "returned")
            for invocation, role in ((first, FAULTED_ROLE), (other, None))
        ]

    faulted_refs = schedule.steps[0].batch
    planned = []
    for ref, body in body_of.items():
        last = [entry for entry in deliveries if ref in entry["receive_counts"]][-1]
        planned.append(
            PlannedMessage(
                body=body,
                role=FAULTED_ROLE if ref in faulted_refs else None,
                receive_count=last["receive_counts"][ref],
                returned=last["outcome"] == "returned",
            )
        )
    return planned


def repeat_until_confirmed(
    make_attempt: Callable[[], Attempt],
    schedule: Schedule,
    faulted: Outcome,
    clean: Outcome,
) -> Comparison:
    """Try again when AWS did not give the run the form that the finding needs.

    It does not promise that two invocations overlap, or that the messages of one
    batch arrive together.
    """
    for _ in range(MAX_ATTEMPTS):
        attempt = make_attempt()
        comparison = compare(attempt, schedule.kind, faulted, clean)
        if comparison.status == CONFIRMED or not attempt.completed:
            break
        if schedule.kind != CONCURRENT and not _arrived_split(attempt, schedule):
            break
    return comparison


def _arrived_split(attempt: Attempt, schedule: Schedule) -> bool:
    batch_size = len(schedule.steps[0].batch)
    return all(len(line.get("batch", [])) < batch_size for line in attempt.lines)


def _overlapped(attempt: Attempt) -> bool:
    """Say whether every delivery began before any of them ended.

    A race needs that. A delivery without both times does not count.
    """
    started, ended = (
        {
            line["messageId"]: line.get("at")
            for line in attempt.lines
            if line["twice"] in kinds and line["receiveCount"] == 1
        }
        for kinds in (("invoke",), ("end", "raised"))
    )
    times = [
        by_message.get(name) for by_message in (started, ended) for name in attempt.sent
    ]
    if None in times:
        return False
    return max(started.values()) < min(ended.values())


def compare(
    attempt: Attempt, kind: str, faulted: Outcome, clean: Outcome
) -> Comparison:
    """Decide whether AWS did the same as the local faulted run.

    The numbers alone are no proof. An untouched stock is what a lost message leaves,
    but also what a function leaves that fails for another reason.
    """
    numbers = numbers_from(
        attempt.tables,
        attempt.outbound_counts,
        set(faulted.exactly_once),
        set(faulted.masked),
        set(faulted.multiset_tables),
    )
    # The local numbers come from a file of the report, so they are redacted too.
    numbers = redact_strings(numbers)
    second_receive_seen = any(
        line["twice"] == "invoke" and line["receiveCount"] == 2
        for line in attempt.lines
    )
    last_delivery_matches = all(
        has_line(attempt.lines, "invoke", message_id, plan)
        and has_line(attempt.lines, "end", message_id, plan) == plan.returned
        for message_id, plan in attempt.sent.items()
    )
    confirmed = (
        attempt.completed
        and numbers == faulted.numbers
        and numbers != clean.numbers
        and attempt.dlq_count == faulted.dlq_count
        and last_delivery_matches
        and (second_receive_seen or kind not in CRASH_KINDS)
        and (kind != CONCURRENT or _overlapped(attempt))
    )
    return Comparison(
        status=CONFIRMED if confirmed else NOT_REPRODUCED,
        aws_numbers=numbers,
        receive_count_2_seen=second_receive_seen,
        last_delivery_matches=last_delivery_matches,
        dlq_count=attempt.dlq_count,
    )
