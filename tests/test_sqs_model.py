from decimal import Decimal

import pytest

from twice.events import SqsMessage
from twice.sqs_model import Queue, apply_outcome

ONLY_M2_FAILED = {"batchItemFailures": [{"itemIdentifier": "m2"}]}


def queue_with(*refs, max_receive_count=3):
    queue = Queue(max_receive_count)
    for ref in refs:
        queue.add(SqsMessage(ref=ref, message_id=ref, body="{}"))
    return queue


@pytest.mark.parametrize(
    ("raised", "response", "report_failures", "deleted", "returned"),
    [
        pytest.param(True, None, False, [], ["m1", "m2"], id="raised_rbif_off"),
        pytest.param(True, None, True, [], ["m1", "m2"], id="raised_rbif_on"),
        pytest.param(
            False, ONLY_M2_FAILED, False, ["m1", "m2"], [], id="return_ignored_rbif_off"
        ),
        pytest.param(False, ONLY_M2_FAILED, True, ["m1"], ["m2"], id="partial_valid"),
        pytest.param(
            False,
            {"batchItemFailures": []},
            True,
            ["m1", "m2"],
            [],
            id="empty_list_is_success",
        ),
        pytest.param(
            False,
            {"batchItemFailures": None},
            True,
            ["m1", "m2"],
            [],
            id="null_list_is_success",
        ),
        pytest.param(False, None, True, ["m1", "m2"], [], id="none_is_success"),
        pytest.param(False, {}, True, ["m1", "m2"], [], id="empty_object_is_success"),
        pytest.param(
            False,
            {"batchItemFailures": [{"itemIdentifier": ""}]},
            True,
            [],
            ["m1", "m2"],
            id="empty_identifier_invalid",
        ),
        pytest.param(
            False,
            {"batchItemFailures": [{"itemIdentifier": "zz"}]},
            True,
            [],
            ["m1", "m2"],
            id="unknown_id_invalid",
        ),
        pytest.param(
            False,
            {"batchItemFailures": [{"itemId": "m2"}]},
            True,
            [],
            ["m1", "m2"],
            id="wrong_key_invalid",
        ),
        pytest.param(
            False,
            {"batchItemFailures": ["m2"]},
            True,
            [],
            ["m1", "m2"],
            id="bare_id_invalid",
        ),
        pytest.param(
            False, b"not json", True, [], ["m1", "m2"], id="bytes_not_json_invalid"
        ),
        pytest.param(
            False, b"not json", False, ["m1", "m2"], [], id="bytes_are_serialisable"
        ),
        pytest.param(
            False, object(), True, [], ["m1", "m2"], id="not_serialisable_invalid"
        ),
        pytest.param(
            False, {1, 2}, False, [], ["m1", "m2"], id="not_serialisable_rbif_off"
        ),
        pytest.param(
            False,
            {"left": Decimal("40")},
            False,
            ["m1", "m2"],
            [],
            id="decimal_is_serialisable",
        ),
    ],
)
def test_apply_outcome(raised, response, report_failures, deleted, returned):
    """Rules: https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html"""
    queue = queue_with("m1", "m2")
    batch = queue.receive_batch(2)

    result = apply_outcome(queue, batch, raised, response, report_failures)

    assert result.deleted == deleted
    assert result.returned == returned
    assert result.dead_lettered == []
    assert queue.refs("deleted") == deleted


def test_failed_items_are_matched_by_message_id_and_reported_by_ref():
    queue = Queue(max_receive_count=3)
    queue.add(SqsMessage("m1", "id-1", "{}"))
    queue.add(SqsMessage("m2", "id-2", "{}"))
    response = {"batchItemFailures": [{"itemIdentifier": "id-2"}]}

    result = apply_outcome(queue, queue.receive_batch(2), False, response, True)

    assert result.deleted == ["m1"]
    assert result.returned == ["m2"]


def test_receive_increments_receive_count():
    queue = queue_with("m1")

    first_count = queue.receive_batch(1)[0].receive_count
    queue.make_visible()
    second_count = queue.receive_batch(1)[0].receive_count

    assert (first_count, second_count) == (1, 2)


def test_returned_message_stays_hidden_until_made_visible():
    queue = queue_with("m1")
    apply_outcome(queue, queue.receive_batch(1), True, None, False)

    assert queue.receive_batch(1) == []
    queue.make_visible()

    assert [received.message.ref for received in queue.receive_batch(1)] == ["m1"]


def test_receive_batch_takes_at_most_batch_size_in_order():
    queue = queue_with("m1", "m2", "m3")

    assert [received.message.ref for received in queue.receive_batch(2)] == ["m1", "m2"]
    assert [received.message.ref for received in queue.receive_batch(2)] == ["m3"]


def test_returned_message_goes_to_dlq_after_max_receives():
    queue = queue_with("m1", max_receive_count=3)
    results = []
    for _ in range(3):
        results.append(apply_outcome(queue, queue.receive_batch(1), True, None, False))
        queue.make_visible()

    assert [result.returned for result in results] == [["m1"], ["m1"], []]
    assert [result.dead_lettered for result in results] == [[], [], ["m1"]]
    assert queue.refs("dlq") == ["m1"]
    assert queue.receive_batch(1) == []


def test_queue_is_quiescent_when_every_message_is_deleted_or_dead_lettered():
    queue = queue_with("m1", "m2", max_receive_count=1)
    batch = queue.receive_batch(2)
    assert not queue.is_quiescent()

    apply_outcome(queue, batch, False, ONLY_M2_FAILED, True)

    assert queue.refs("deleted") == ["m1"]
    assert queue.refs("dlq") == ["m2"]
    assert queue.is_quiescent()
