"""Builds what Lambda passes to an SQS-triggered handler: the event and context."""

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import uuid4


@dataclass(frozen=True)
class SqsMessage:
    """A message on the queue. `ref` is Twice's own name for it, such as m1."""

    ref: str
    message_id: str
    body: str
    attributes: dict[str, str] = field(default_factory=dict)


def make_record(
    message: SqsMessage,
    receive_count: int,
    queue_arn: str,
    region: str = "ap-south-1",
) -> dict:
    """Build the record of one delivery. SQS sends every attribute as a string."""
    return {
        "messageId": message.message_id,
        # SQS issues a new receipt handle each time it delivers a message.
        "receiptHandle": f"{message.message_id}-receive-{receive_count}",
        "body": message.body,
        "attributes": {
            **message.attributes,
            "ApproximateReceiveCount": str(receive_count),
        },
        "messageAttributes": {},
        "eventSource": "aws:sqs",
        "eventSourceARN": queue_arn,
        "awsRegion": region,
    }


def make_event(records: list[dict]) -> dict:
    return {"Records": records}


class FakeContext:
    """The Lambda context of one invocation, timed by the clock it is given."""

    memory_limit_in_mb = 128

    def __init__(
        self, function_name: str, timeout_seconds: int, now: Callable[[], float]
    ) -> None:
        self.function_name = function_name
        self.invoked_function_arn = (
            f"arn:aws:lambda:ap-south-1:123456789012:function:{function_name}"
        )
        self.aws_request_id = str(uuid4())
        self._now = now
        self._deadline = now() + timeout_seconds

    def get_remaining_time_in_millis(self) -> int:
        # Epoch seconds as floats are slightly off: 1 ms can come out as 0.99993.
        # Truncating would report 0, which means that the time is up.
        remaining = round((self._deadline - self._now()) * 1000)
        return max(remaining, 0)
