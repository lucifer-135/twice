"""A model of one SQS queue and of how Lambda treats each batch from it.

The rules for a finished batch come from the Lambda developer guide:
https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html
"""

import json
from dataclasses import dataclass, field
from decimal import Decimal

from twice.events import SqsMessage


@dataclass
class QueueMessage:
    """A message with its place in the queue.

    `state` is visible, inflight, deleted or dlq (moved to the dead-letter queue).
    """

    message: SqsMessage
    receive_count: int = 0
    state: str = "visible"


class Queue:
    def __init__(self, max_receive_count: int) -> None:
        self.max_receive_count = max_receive_count
        self._messages: list[QueueMessage] = []

    def add(self, message: SqsMessage) -> None:
        self._messages.append(QueueMessage(message))

    def receive_batch(self, batch_size: int) -> list[QueueMessage]:
        visible = [entry for entry in self._messages if entry.state == "visible"]
        batch = visible[:batch_size]
        for entry in batch:
            entry.receive_count += 1
            entry.state = "inflight"
        return batch

    def make_visible(self) -> None:
        """Let the visibility timeout pass for every message in flight."""
        for entry in self._messages:
            if entry.state == "inflight":
                entry.state = "visible"

    def is_quiescent(self) -> bool:
        return all(entry.state in ("deleted", "dlq") for entry in self._messages)

    def refs(self, state: str) -> list[str]:
        return [entry.message.ref for entry in self._messages if entry.state == state]


@dataclass(frozen=True)
class BatchResponse:
    """What a handler's return value means: all_success, partial or invalid."""

    kind: str
    failed_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BatchResult:
    """What happened to each message of a batch, by ref."""

    deleted: list[str]
    returned: list[str]
    dead_lettered: list[str]


def parse_batch_response(response: object, batch_ids: list[str]) -> BatchResponse:
    """Read a return value as Lambda does when ReportBatchItemFailures is on."""
    try:
        sent = json.loads(_serialise(response))
    except (TypeError, ValueError):
        return BatchResponse("invalid")

    if sent is None:
        return BatchResponse("all_success")
    if not isinstance(sent, dict):
        return BatchResponse("invalid")
    failures = sent.get("batchItemFailures")
    if failures is None or failures == []:
        return BatchResponse("all_success")
    if not isinstance(failures, list):
        return BatchResponse("invalid")

    failed_ids = [
        item.get("itemIdentifier") if isinstance(item, dict) else None
        for item in failures
    ]
    if any(failed_id not in batch_ids for failed_id in failed_ids):
        return BatchResponse("invalid")
    return BatchResponse("partial", failed_ids)


def apply_outcome(
    queue: Queue,
    batch: list[QueueMessage],
    raised: bool,
    response: object,
    report_batch_item_failures: bool,
) -> BatchResult:
    """Delete, return or dead-letter each message of a finished invocation."""
    failed_ids = _failed_message_ids(batch, raised, response, report_batch_item_failures)
    result = BatchResult(deleted=[], returned=[], dead_lettered=[])
    for entry in batch:
        ref = entry.message.ref
        if entry.message.message_id not in failed_ids:
            entry.state = "deleted"
            result.deleted.append(ref)
        elif entry.receive_count >= queue.max_receive_count:
            entry.state = "dlq"
            result.dead_lettered.append(ref)
        else:
            # Still in flight: the message comes back after its visibility timeout.
            result.returned.append(ref)
    return result


def _failed_message_ids(
    batch: list[QueueMessage],
    raised: bool,
    response: object,
    report_batch_item_failures: bool,
) -> list[str]:
    batch_ids = [entry.message.message_id for entry in batch]
    if raised or not _can_be_sent(response):
        return batch_ids
    if not report_batch_item_failures:
        return []
    parsed = parse_batch_response(response, batch_ids)
    return batch_ids if parsed.kind == "invalid" else parsed.failed_ids


def _can_be_sent(response: object) -> bool:
    try:
        _serialise(response)
    except (TypeError, ValueError):
        return False
    return True


def _serialise(response: object) -> str | bytes:
    """Encode a return value as the Lambda Python runtime does, or raise."""
    if isinstance(response, bytes):
        return response
    return json.dumps(response, default=_encode_extra_type)


def _encode_extra_type(value: object) -> object:
    # The runtime's own encoder also accepts these two types
    # (awslambdaric/lambda_runtime_marshaller.py); json.dumps alone does not.
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode()
    raise TypeError(f"{type(value).__name__} cannot be sent as JSON")
