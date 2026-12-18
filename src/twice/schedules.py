"""Lists the deliveries and failures that a handler must survive."""

import json
from dataclasses import asdict, dataclass, field

from twice.config import HandlerConfig
from twice.faults import FaultKind
from twice.turnstile import interleavings

ENVIRONMENTS = ("warm", "cold")
# Simpler tests that the benchmark compares Twice with.
NAIVE = "naive"
INVOCATION = "invocation"
BASELINES = (NAIVE, INVOCATION)
PARTIAL_BATCH = "partial_batch"
CONCURRENT = "concurrent"
TWO_MESSAGES = "conflict"
# The sender sends the same request again, and SQS gives it a new messageId.
PRODUCER_RETRY = "producer_retry"
CALL_FAULTS = (
    FaultKind.CRASH_BEFORE,
    FaultKind.CRASH_AFTER,
    FaultKind.ERROR,
    FaultKind.ERROR_AFTER_APPLY,
    FaultKind.TIMEOUT_AFTER,
)


@dataclass(frozen=True)
class MessageSpec:
    """A message of a schedule. `body_index` picks one of the config's `all_bodies`."""

    ref: str
    body_index: int
    message_id: str


@dataclass(frozen=True)
class Step:
    """One planned event: `deliver` a batch, or a `fault` in an invocation.

    A delivery with `after` set to "visibility_timeout" starts once that timeout
    has passed. Without a `receive_count`, the queue counts by itself.
    """

    op: str
    invocation: str
    batch: list[str] = field(default_factory=list)
    kind: FaultKind | None = None
    call: int | None = None
    after: str | None = None
    receive_count: int | None = None


@dataclass(frozen=True)
class Schedule:
    """One experiment on a handler.

    Messages that no step delivers arrive when the steps are over.
    A redelivery after a fault is not a step, because the queue causes it: the
    runner delivers again until every message is deleted or dead-lettered.
    With an `interleaving`, the deliveries run at the same time and make their AWS
    calls in that order.
    """

    id: str
    handler: str
    kind: str
    env: str
    messages: list[MessageSpec]
    steps: list[Step]
    interleaving: list[str] | None = None


def to_json(schedule: Schedule) -> str:
    return json.dumps(asdict(schedule), indent=2)


def from_json(text: str) -> Schedule:
    document = json.loads(text)
    document["messages"] = [MessageSpec(**spec) for spec in document["messages"]]
    document["steps"] = [_step_from_json(step) for step in document["steps"]]
    return Schedule(**document)


def _step_from_json(step: dict) -> Step:
    kind = FaultKind(step["kind"]) if step["kind"] else None
    return Step(**{**step, "kind": kind})


def clean_schedule(cfg: HandlerConfig, schedule_id: str) -> Schedule:
    """Deliver every sample message once, in batches, with nothing going wrong."""
    messages = _messages(cfg)
    refs = [message.ref for message in messages]
    batches = [
        refs[start : start + cfg.batch_size]
        for start in range(0, len(refs), cfg.batch_size)
    ]
    return Schedule(
        id=schedule_id,
        handler=cfg.name,
        kind="clean",
        env="warm",
        messages=messages,
        steps=[
            Step("deliver", f"i{number}", batch)
            for number, batch in enumerate(batches, start=1)
        ],
    )


def enumerate_schedules(
    cfg: HandlerConfig, clean_call_count: int, single_call_count: int | None = None
) -> list[Schedule]:
    """List every schedule with one duplicate, one fault or two deliveries at once.

    `clean_call_count` is the number of AWS calls that the handler makes for the
    first batch when nothing goes wrong. `single_call_count` is that number for the
    first message alone, and may be left out when a batch holds one message.
    """
    if single_call_count is None:
        single_call_count = clean_call_count
    second_message_calls = clean_call_count > single_call_count
    schedules = []
    for env in ENVIRONMENTS:
        schedules.append(_duplicate(cfg, env))
        for call in range(1, clean_call_count + 1):
            for kind in CALL_FAULTS:
                schedules.append(_single_fault(cfg, env, kind, call))
        schedules.append(_single_fault(cfg, env, FaultKind.CRASH_AT_END))
        if _has_partial_batches(cfg) and second_message_calls:
            schedules.append(_partial_batch(cfg, env, call=single_call_count + 1))
    orders = interleavings(
        single_call_count, single_call_count, cap=cfg.max_interleavings
    )
    schedules += [
        _concurrent(cfg, order, number) for number, order in enumerate(orders, start=1)
    ]
    if clean_call_count:
        # A handler without AWS calls has no effect that a retry could repeat.
        schedules.append(_producer_retry(cfg, "warm"))
        schedules.append(_producer_retry(cfg, "cold", orders[0] if orders else None))
    return schedules


def enumerate_conflicts(
    cfg: HandlerConfig, first_calls: int, second_calls: int
) -> list[Schedule]:
    """List the orders in which two different messages can be handled at once.

    The counts are the AWS calls that the handler makes for each message alone. If it
    makes none for one of them, that message cannot get in the way of the other.
    """
    if not first_calls or not second_calls:
        return []
    orders = interleavings(first_calls, second_calls, cap=cfg.max_interleavings)
    messages = _conflicting_messages(cfg)
    return [
        Schedule(
            id=f"{cfg.name}-{TWO_MESSAGES}-cold-o{number}",
            handler=cfg.name,
            kind=TWO_MESSAGES,
            env="cold",
            messages=messages,
            steps=[
                Step("deliver", "i1", [messages[0].ref]),
                Step("deliver", "i2", [messages[1].ref]),
            ],
            interleaving=order,
        )
        for number, order in enumerate(orders, start=1)
    ]


def serial_schedule(cfg: HandlerConfig, order: str) -> Schedule:
    """Deliver the two conflicting messages one after the other: "ab" or "ba"."""
    messages = _conflicting_messages(cfg)
    in_order = messages if order == "ab" else messages[::-1]
    return Schedule(
        id=f"{cfg.name}-serial-{order}",
        handler=cfg.name,
        kind="clean",
        # As in a conflict, where each message gets an environment of its own.
        env="cold",
        messages=messages,
        steps=[
            Step("deliver", f"i{number}", [message.ref])
            for number, message in enumerate(in_order, start=1)
        ],
    )


def belongs_to_baseline(schedule: Schedule, baseline: str) -> bool:
    """Say whether a simpler test would run this schedule too.

    `naive` only delivers each message a second time. `invocation` only stops whole
    invocations, before their first call or after their last one.
    """
    if baseline == NAIVE:
        return (schedule.kind, schedule.env) == ("duplicate", "warm")
    is_before_first_call = schedule.kind == FaultKind.CRASH_BEFORE and any(
        step.call == 1 for step in schedule.steps
    )
    return is_before_first_call or schedule.kind == FaultKind.CRASH_AT_END


def unexplored_kinds(cfg: HandlerConfig) -> list[str]:
    """Name the kinds of schedule that the settings of a handler rule out."""
    if _has_partial_batches(cfg):
        return []
    return ["partial batch (needs batch_size > 1 and 2 sample messages)"]


def _has_partial_batches(cfg: HandlerConfig) -> bool:
    return cfg.batch_size > 1 and len(cfg.bodies) > 1


def _duplicate(cfg: HandlerConfig, env: str) -> Schedule:
    messages = _messages(cfg)
    batch = _first_batch(cfg, messages)
    return Schedule(
        id=f"{cfg.name}-duplicate-{env}",
        handler=cfg.name,
        kind="duplicate",
        env=env,
        messages=messages,
        steps=[
            Step("deliver", "i1", batch),
            # SQS can deliver a message again although it was handled, so this is
            # a second first receive and not a retry.
            Step("deliver", "i2", batch, after="visibility_timeout", receive_count=1),
        ],
    )


def _single_fault(
    cfg: HandlerConfig, env: str, kind: FaultKind, call: int | None = None
) -> Schedule:
    messages = _messages(cfg)
    call_suffix = f"-k{call}" if call else ""
    return Schedule(
        id=f"{cfg.name}-{kind}-{env}{call_suffix}",
        handler=cfg.name,
        kind=kind.value,
        env=env,
        messages=messages,
        steps=[
            Step("deliver", "i1", _first_batch(cfg, messages)),
            Step("fault", "i1", kind=kind, call=call),
        ],
    )


def _partial_batch(cfg: HandlerConfig, env: str, call: int) -> Schedule:
    """Deliver two messages together and fail at the first call of the second one."""
    messages = _messages(cfg)
    return Schedule(
        id=f"{cfg.name}-{PARTIAL_BATCH}-{env}",
        handler=cfg.name,
        kind=PARTIAL_BATCH,
        env=env,
        messages=messages,
        steps=[
            Step("deliver", "i1", [message.ref for message in messages[:2]]),
            Step("fault", "i1", kind=FaultKind.ERROR, call=call),
        ],
    )


def _concurrent(cfg: HandlerConfig, interleaving: list[str], number: int) -> Schedule:
    """Deliver the first message twice at once, as SQS does on rare occasions.

    Lambda runs the two deliveries in two environments, so both start cold.
    """
    messages = _messages(cfg)
    first = [messages[0].ref]
    return Schedule(
        id=f"{cfg.name}-{CONCURRENT}-cold-o{number}",
        handler=cfg.name,
        kind=CONCURRENT,
        env="cold",
        messages=messages,
        steps=[
            Step("deliver", "i1", first),
            Step("deliver", "i2", first, receive_count=1),
        ],
        interleaving=interleaving,
    )


def _producer_retry(
    cfg: HandlerConfig, env: str, interleaving: list[str] | None = None
) -> Schedule:
    """Send the first message again as a new message with the same body.

    Warm: the retry arrives after the first message was handled. Cold: both run at
    once, in the simplest order of their calls, each in an environment of its own.
    One order is enough here, because two different messageIds never meet in one
    key; races of the same request are what the concurrent schedules cover.
    """
    first, *others = _messages(cfg)
    retry = MessageSpec(f"{first.ref}r", first.body_index, f"{first.message_id}-retry")
    return Schedule(
        id=f"{cfg.name}-{PRODUCER_RETRY}-{env}",
        handler=cfg.name,
        kind=PRODUCER_RETRY,
        env=env,
        messages=[first, retry, *others],
        steps=[
            Step("deliver", "i1", [first.ref]),
            Step("deliver", "i2", [retry.ref]),
        ],
        interleaving=interleaving if env == "cold" else None,
    )


def _first_batch(cfg: HandlerConfig, messages: list[MessageSpec]) -> list[str]:
    return [message.ref for message in messages[: cfg.batch_size]]


def _messages(cfg: HandlerConfig) -> list[MessageSpec]:
    return [
        MessageSpec(ref=f"m{number}", body_index=number - 1, message_id=f"m{number}-a")
        for number in range(1, len(cfg.bodies) + 1)
    ]


def _conflicting_messages(cfg: HandlerConfig) -> list[MessageSpec]:
    """Return the first sample message and the conflict message."""
    last = len(cfg.all_bodies) - 1
    return [MessageSpec("m1", 0, "m1-a"), MessageSpec("m2", last, "m2-a")]
