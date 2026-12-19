"""Runs one schedule against mocked AWS until its queue is quiet."""

import os
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache, partial

import botocore.session
from moto import mock_aws

from twice.clock import VirtualClock
from twice.config import HandlerConfig
from twice.effects import (
    EffectClass,
    Snapshot,
    classify_call,
    read_tables,
    take_snapshot,
)
from twice.events import FakeContext, SqsMessage, make_event, make_record
from twice.faults import Fault, FaultKind, TwiceCrash
from twice.leftovers import (
    daemon_threads,
    stop_for_good,
    time_limit,
    wait_for_threads,
)
from twice.loader import load_handler, noting_imports
from twice.recorder import CallRecord, Recorder, set_current_invocation
from twice.schedules import Schedule, Step, clean_schedule
from twice.sqs_model import Queue, QueueMessage, apply_outcome
from twice.turnstile import Turnstile, run_concurrent

DEFAULT_REGION = "ap-south-1"
CONCURRENT_TIMEOUT_S = 30.0
# A delivery takes milliseconds. The limit is only for a handler that never ends.
SHORTEST_LIMIT_S = 60.0
THREAD_LIMIT_S = 5.0


@dataclass(frozen=True)
class InvocationLog:
    """One delivery that took place. `outcome` is returned, raised or crashed.

    `error` is the type and the message of an exception that the handler raised.
    """

    id: str
    receive_counts: dict[str, int]
    started_at: float
    outcome: str
    exception_type: str | None
    response: object
    error: str | None = None


@dataclass(frozen=True)
class RunResult:
    """What a schedule did. A run with `unmodeled` entries must not be judged.

    `initial_snapshot` is the state before the first delivery. Only clean runs have
    it, because it is the same for every schedule and takes time to read.
    `tables_after` holds every table after each DynamoDB write that took effect, by
    the invocation and the index of the call.
    """

    schedule_id: str
    calls: list[CallRecord]
    snapshot: Snapshot
    invocations: list[InvocationLog]
    dlq: list[str]
    deleted: list[str]
    warnings: list[str]
    unmodeled: list[str]
    initial_snapshot: Snapshot | None = None
    tables_after: dict[tuple[str, int], dict] = field(default_factory=dict)


def run_clean(
    cfg: HandlerConfig, clock_start: datetime, schedule_id: str
) -> RunResult:
    return run_schedule(clean_schedule(cfg, schedule_id), cfg, clock_start)


def run_schedule(
    schedule: Schedule, cfg: HandlerConfig, clock_start: datetime
) -> RunResult:
    blocked_targets: list[str] = []
    with (
        lambda_environment() as region,
        _shared_service_models(),
        mock_aws(),
        VirtualClock(clock_start) as clock,
        _blocked_network(blocked_targets),
        daemon_threads(),
    ):
        create_resources = load_handler(
            cfg.setup_file,
            cfg.setup_function,
            fresh=True,
            instance="setup",
            project_root=cfg.project_root,
        )
        with noting_imports(cfg.project_root):
            create_resources()
        initial_snapshot = take_snapshot() if schedule.kind == "clean" else None
        run = _Run(schedule, cfg, clock, region)
        run.execute()
        result = run.result(take_snapshot(), blocked_targets)
        return replace(result, initial_snapshot=initial_snapshot)


def run_in_place(schedule: Schedule, cfg: HandlerConfig) -> RunResult:
    """Run a schedule in the simulated AWS that a caller has set up already."""
    blocked_targets: list[str] = []
    with (
        lambda_environment() as region,
        _shared_service_models(),
        VirtualClock(datetime.now(UTC)) as clock,
        _blocked_network(blocked_targets),
        daemon_threads(),
    ):
        run = _Run(schedule, cfg, clock, region)
        run.execute()
        return run.result(take_snapshot(), blocked_targets)


class _Run:
    """The queue, the handler and the log of one schedule while it runs."""

    def __init__(
        self, schedule: Schedule, cfg: HandlerConfig, clock: VirtualClock, region: str
    ) -> None:
        self._schedule = schedule
        self._cfg = cfg
        self._clock = clock
        self._region = region
        self._queue_arn = f"arn:aws:sqs:{region}:123456789012:{cfg.name}"
        sent_at = str(round(clock.now() * 1000))
        self._messages = {
            spec.ref: SqsMessage(
                ref=spec.ref,
                message_id=spec.message_id,
                body=cfg.all_bodies[spec.body_index],
                attributes={
                    "SentTimestamp": sent_at,
                    "ApproximateFirstReceiveTimestamp": sent_at,
                },
            )
            for spec in schedule.messages
        }
        self._queue = Queue(cfg.max_receive_count)
        self._known_threads = set(threading.enumerate())
        self._handler = self._import_handler()
        self._environment_ended = False
        fault_steps = [step for step in schedule.steps if step.op == "fault"]
        self._crash_at_end = {
            step.invocation
            for step in fault_steps
            if step.kind == FaultKind.CRASH_AT_END
        }
        self._timed_out: set[str] = set()
        self._started_at = 0.0
        self._recorder = Recorder(
            cfg.project_root,
            self._handler,
            [Fault(step.kind, step.invocation, step.call) for step in fault_steps],
            on_deadline=self._jump_to_deadline,
            on_applied=self._keep_tables,
        )
        self._tables_after: dict[tuple[str, int], dict] = {}
        self._invocations: list[InvocationLog] = []
        self._never_ended = False
        self._thread_problems: list[str] = []
        self._warnings: list[str] = []

    def execute(self) -> None:
        deliveries = [step for step in self._schedule.steps if step.op == "deliver"]
        planned = _unique([ref for step in deliveries for ref in step.batch])
        for ref in planned:
            self._queue.add(self._messages[ref])
        if self._schedule.interleaving:
            self._deliver_at_once(deliveries, self._schedule.interleaving)
        else:
            for step in deliveries:
                self._deliver(step.invocation, self._receive(step))
        for ref in self._messages:
            if ref not in planned:
                self._queue.add(self._messages[ref])
        self._drain()

    def result(self, snapshot: Snapshot, blocked_targets: list[str]) -> RunResult:
        unmodeled = blocked_targets + self._recorder.unmodeled + self._thread_problems
        unmodeled += [
            f"{call.service} {call.operation}"
            for call in self._recorder.calls
            if _is_unmodeled(call)
        ]
        # The snapshot reads the tables of one Region only.
        unmodeled += [
            f"DynamoDB in {call.region}, while this run reads {self._region} "
            f"(set AWS_DEFAULT_REGION={call.region})"
            for call in self._recorder.calls
            if call.service == "dynamodb" and call.region != self._region
        ]
        if self._never_ended:
            unmodeled.append(
                f"two deliveries at once did not end within {CONCURRENT_TIMEOUT_S:g} s"
            )
        return RunResult(
            schedule_id=self._schedule.id,
            calls=self._recorder.calls,
            snapshot=snapshot,
            invocations=self._invocations,
            dlq=_unique(self._queue.refs("dlq")),
            deleted=_unique(self._queue.refs("deleted")),
            warnings=self._warnings,
            unmodeled=_unique(unmodeled),
            tables_after=self._tables_after,
        )

    def _receive(self, step: Step) -> list[QueueMessage]:
        if step.after == "visibility_timeout":
            self._clock.advance(self._cfg.visibility_timeout_seconds)
        if step.receive_count is not None:
            # A duplicate delivery: SQS hands out another copy of the message.
            for ref in step.batch:
                self._queue.add(self._messages[ref])
        return self._queue.receive_batch(len(step.batch))

    def _drain(self) -> None:
        """Redeliver, as SQS does, until no message is left in the queue."""
        limit = self._cfg.max_receive_count * len(self._messages) + 2
        for _ in range(limit):
            if self._queue.is_quiescent():
                return
            self._clock.advance(self._cfg.visibility_timeout_seconds)
            self._queue.make_visible()
            batch = self._queue.receive_batch(self._cfg.batch_size)
            if batch:
                self._deliver(f"i{len(self._invocations) + 1}", batch)
        if not self._queue.is_quiescent():
            self._warnings.append("drain limit reached")

    def _deliver(self, invocation: str, batch: list[QueueMessage]) -> None:
        if self._environment_ended:
            self._handler = self._import_handler()
        self._started_at = self._clock.now()
        set_current_invocation(invocation)
        outcome, value = "returned", None
        limit_s = max(SHORTEST_LIMIT_S, self._cfg.function_timeout_seconds)
        with self._without_leftover_threads():
            try:
                with time_limit(self._cfg.name, limit_s):
                    value = self._call(self._handler, batch)
            except (TwiceCrash, SystemExit):
                outcome = "crashed"
            except Exception as error:
                outcome, value = "raised", error
        self._finish(invocation, batch, outcome, value)

    @contextmanager
    def _without_leftover_threads(self) -> Iterator[None]:
        """Record the calls of a delivery, and wait for the threads that it started."""
        with self._recorder, noting_imports(self._cfg.project_root):
            yield
            calls_in_time = len(self._recorder.calls)
            leftover = wait_for_threads(self._known_threads, THREAD_LIMIT_S)
        if len(self._recorder.calls) > calls_in_time:
            # Lambda freezes the thread once the handler has returned.
            self._thread_problems.append(
                "AWS call from a thread that outlived the handler"
            )
        if leftover:
            self._thread_problems.append("a thread of the handler that did not end")
        stop_for_good(leftover)
        self._known_threads |= leftover

    def _deliver_at_once(self, steps: list[Step], interleaving: list[str]) -> None:
        """Run the deliveries side by side, each in an environment of its own."""
        batches = {step.invocation: self._receive(step) for step in steps}
        # Imported one after the other, because an import is not safe beside another.
        handlers = {invocation: self._import_handler() for invocation in batches}
        self._started_at = self._clock.now()

        def deliver(invocation: str) -> object:
            set_current_invocation(invocation, shared=False)
            return self._call(handlers[invocation], batches[invocation])

        turnstile = Turnstile(interleaving)
        self._recorder.gate = turnstile
        with self._without_leftover_threads():
            endings = run_concurrent(
                {invocation: partial(deliver, invocation) for invocation in batches},
                turnstile,
                CONCURRENT_TIMEOUT_S,
            )
        self._recorder.gate = None
        for invocation, (outcome, value) in endings.items():
            if outcome == "hung":
                self._never_ended = True
                outcome = "crashed"
            self._finish(invocation, batches[invocation], outcome, value)

    def _call(self, handler: Callable, batch: list[QueueMessage]) -> object:
        event = make_event(
            [
                make_record(
                    entry.message, entry.receive_count, self._queue_arn, self._region
                )
                for entry in batch
            ]
        )
        context = FakeContext(
            self._cfg.name, self._cfg.function_timeout_seconds, self._clock.now
        )
        return handler(event, context)

    def _finish(
        self, invocation: str, batch: list[QueueMessage], outcome: str, value: object
    ) -> None:
        """Log a delivery that is over, and tell the queue.

        `value` is what the handler returned, or the exception that it raised.
        """
        if outcome != "crashed" and self._died(invocation):
            outcome = "crashed"
        exception = value if outcome == "raised" else None
        response = value if outcome == "returned" else None
        log = InvocationLog(
            id=invocation,
            receive_counts={entry.message.ref: entry.receive_count for entry in batch},
            started_at=self._started_at,
            outcome=outcome,
            exception_type=type(exception).__name__ if exception else None,
            response=response,
            error=f"{type(exception).__name__}: {exception}" if exception else None,
        )
        self._invocations.append(log)
        # A crash or a timeout ends the Lambda execution environment.
        self._environment_ended = self._schedule.env == "cold" or outcome == "crashed"
        apply_outcome(
            self._queue,
            batch,
            raised=outcome != "returned",
            response=response,
            report_batch_item_failures=self._cfg.report_batch_item_failures,
        )

    def _died(self, invocation: str) -> bool:
        """Say whether a handler that came to its end is dead all the same."""
        if self._recorder.crash_fired.get(invocation):
            self._warnings.append("handler swallowed a simulated crash")
            return True
        return invocation in self._timed_out or invocation in self._crash_at_end

    def _jump_to_deadline(self, invocation: str) -> None:
        self._timed_out.add(invocation)
        deadline = self._started_at + self._cfg.function_timeout_seconds
        self._clock.advance(deadline - self._clock.now())

    def _keep_tables(self, call: CallRecord) -> None:
        """Let the report show which call changed a number."""
        effect = classify_call(call.service, call.operation)
        if call.service == "dynamodb" and effect is EffectClass.STATE_WRITE:
            self._tables_after[call.invocation, call.index] = read_tables()

    def _import_handler(self) -> Callable:
        # Outside the recorder: AWS calls at import time belong to no invocation.
        return load_handler(
            self._cfg.entry_file,
            self._cfg.entry_function,
            fresh=True,
            project_root=self._cfg.project_root,
        )


def _is_unmodeled(call: CallRecord) -> bool:
    # Moto raises NotImplementedError for an operation that it does not have.
    return (
        call.error == "NotImplementedError"
        or classify_call(call.service, call.operation) is EffectClass.OTHER
    )


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


@contextmanager
def lambda_environment() -> Iterator[str]:
    """Set what Lambda sets, yield the Region, and undo every change at the end."""
    environment, path = dict(os.environ), list(sys.path)
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or DEFAULT_REGION
    )
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = region
    # A profile is the developer's own; boto3 fails when it is not configured.
    os.environ.pop("AWS_PROFILE", None)
    try:
        yield region
    finally:
        os.environ.clear()
        os.environ.update(environment)
        sys.path[:] = path


@contextmanager
def _shared_service_models() -> Iterator[None]:
    """Keep botocore's service descriptions in memory from one run to the next.

    Every run gets a new boto3 session, and each session would read them from disk
    again, which takes longer than the rest of the run.
    """
    original = botocore.session.create_loader
    botocore.session.create_loader = _cached_loader
    try:
        yield
    finally:
        botocore.session.create_loader = original


_cached_loader = lru_cache(maxsize=None)(botocore.session.create_loader)


@contextmanager
def _blocked_network(blocked_targets: list[str]) -> Iterator[None]:
    """Refuse every connection, and note its target even if the handler hides it."""

    def refuse(target: str) -> None:
        blocked_targets.append(target)
        raise OSError(f"Twice blocks the network during a run: {target}")

    def refuse_lookup(host, port, *args, **kwargs):
        refuse(f"{host}:{port}")

    def refuse_connection(connecting_socket, address):
        if sys._getframe(1).f_code.co_name == "_fallback_socketpair":
            # On Windows an asyncio event loop connects to itself through this.
            return original_connect(connecting_socket, address)
        refuse(":".join(map(str, address[:2])) if type(address) is tuple else address)

    original_lookup, original_connect = socket.getaddrinfo, socket.socket.connect
    socket.getaddrinfo = refuse_lookup
    # Python's socket class inherits `connect`, so this only covers it up.
    socket.socket.connect = refuse_connection
    try:
        yield
    finally:
        socket.getaddrinfo = original_lookup
        del socket.socket.connect
