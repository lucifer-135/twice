import pytest

from twice.events import FakeContext, SqsMessage, make_event, make_record

QUEUE_ARN = "arn:aws:sqs:ap-south-1:123456789012:orders"


class ManualClock:
    """A clock at a real epoch time, where float rounding errors show up."""

    def __init__(self):
        self.seconds = 1_797_474_600.1

    def __call__(self):
        return self.seconds


@pytest.fixture
def clock():
    return ManualClock()


def test_make_record_has_lambda_sqs_shape():
    message = SqsMessage(ref="m1", message_id="id-1", body="plain text")

    record = make_record(message, receive_count=2, queue_arn=QUEUE_ARN)

    assert record["messageId"] == "id-1"
    assert record["body"] == "plain text"
    assert record["attributes"]["ApproximateReceiveCount"] == "2"
    assert record["messageAttributes"] == {}
    assert record["eventSource"] == "aws:sqs"
    assert record["eventSourceARN"] == QUEUE_ARN
    assert record["awsRegion"] == "ap-south-1"
    assert record["receiptHandle"]


def test_make_record_gives_each_receive_its_own_receipt_handle():
    message = SqsMessage(ref="m1", message_id="id-1", body="{}")

    first = make_record(message, receive_count=1, queue_arn=QUEUE_ARN)
    second = make_record(message, receive_count=2, queue_arn=QUEUE_ARN)

    assert first["messageId"] == second["messageId"]
    assert first["receiptHandle"] != second["receiptHandle"]


def test_make_record_keeps_message_attributes_without_changing_the_message():
    message = SqsMessage("m1", "id-1", "{}", {"SentTimestamp": "1797474600000"})

    record = make_record(message, receive_count=1, queue_arn=QUEUE_ARN)

    assert record["attributes"] == {
        "SentTimestamp": "1797474600000",
        "ApproximateReceiveCount": "1",
    }
    assert message.attributes == {"SentTimestamp": "1797474600000"}


def test_make_event_wraps_records():
    assert make_event([{"messageId": "id-1"}]) == {"Records": [{"messageId": "id-1"}]}


def test_fake_context_remaining_time_follows_clock(clock):
    context = FakeContext("orders", timeout_seconds=10, now=clock)

    clock.seconds += 4

    assert context.get_remaining_time_in_millis() == 6000


def test_fake_context_keeps_the_last_millisecond(clock):
    context = FakeContext("orders", timeout_seconds=10, now=clock)

    clock.seconds += 9.999

    assert context.get_remaining_time_in_millis() == 1


def test_fake_context_remaining_time_clamps_at_zero(clock):
    context = FakeContext("orders", timeout_seconds=10, now=clock)

    clock.seconds += 12

    assert context.get_remaining_time_in_millis() == 0


def test_fake_context_identifies_the_function_and_the_invocation(clock):
    first = FakeContext("orders", timeout_seconds=10, now=clock)
    second = FakeContext("orders", timeout_seconds=10, now=clock)

    assert first.function_name == "orders"
    assert first.memory_limit_in_mb == 128
    assert first.invoked_function_arn.endswith(":function:orders")
    assert first.aws_request_id != second.aws_request_id
