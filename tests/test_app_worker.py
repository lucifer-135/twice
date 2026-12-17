"""The blanket app's message handler, app/worker/claims.py.

The builder writes that file by hand. Until it exists, these tests are skipped.
"""

import json
from pathlib import Path

import boto3
import pytest
from botocore.client import BaseClient
from moto import mock_aws

from twice.config import load_config
from twice.loader import load_handler

APP = Path(__file__).parent.parent / "app"
CLAIMS = APP / "worker" / "claims.py"
DRIVE = "abcdefghij"
OTHER_DRIVE = "zyxwvutsrq"

needs_claims = pytest.mark.skipif(
    not CLAIMS.exists(), reason="the builder has not written app/worker/claims.py yet"
)


@pytest.fixture
def drive(restore_process):
    """A new drive: 120, 80 and 40 blankets."""
    with mock_aws():
        load_handler(APP / "setup.py", "create_drive", fresh=True)()
        yield


@pytest.fixture
def handle(drive):
    """Give one message to the handler, as SQS does with a batch size of 1."""
    handler = load_handler(CLAIMS, "handler", fresh=True, project_root=APP)

    def run(message, message_id="m1"):
        body = json.dumps(message)
        return handler({"Records": [{"messageId": message_id, "body": body}]}, None)

    return run


@pytest.fixture
def on_aws_call(monkeypatch):
    """Let a test step in at each AWS call, whatever way the handler makes it.

    `step_in(client, operation, make_call)` returns the result of the call or raises.
    """

    def install(step_in):
        original = BaseClient._make_api_call

        def replacement(client, operation, params):
            return step_in(
                client, operation, lambda: original(client, operation, params)
            )

        monkeypatch.setattr(BaseClient, "_make_api_call", replacement)

    return install


def claim(depot_id="depot-1", request_id="r-1", drive_id=DRIVE):
    return {
        "kind": "claim",
        "drive_id": drive_id,
        "request_id": request_id,
        "expires_at": 1_797_645_600,
        "depot_id": depot_id,
        "shelter_id": "shelter-1",
        "badge": "badge-1",
        "blankets": 40,
    }


def cancel(request_id="r-1", **more):
    return {
        "kind": "cancel",
        "drive_id": DRIVE,
        "request_id": request_id,
        "expires_at": 1_797_645_600,
        **more,
    }


def count_stock():
    """Return the blankets of each depot, by drive and depot."""
    items = boto3.resource("dynamodb").Table("AppStock").scan()["Items"]
    return {(item["drive_id"], item["depot_id"]): item["blankets"] for item in items}


def blankets_in(depot_id):
    return count_stock()[DRIVE, depot_id]


def list_requests():
    """Return the status of each request."""
    items = boto3.resource("dynamodb").Table("AppRequests").scan()["Items"]
    return {item["request_id"]: item["status"] for item in items}


def cancel_transactions(count):
    """Build a `step_in` that makes the first transactions fail with a conflict."""
    failures = []

    def step_in(client, operation, make_call):
        if operation != "TransactWriteItems" or len(failures) == count:
            return make_call()
        failures.append(operation)
        raise client.exceptions.TransactionCanceledException(
            {
                "Error": {
                    "Code": "TransactionCanceledException",
                    "Message": "Transaction cancelled, see the cancellation reasons",
                },
                "CancellationReasons": [
                    {"Code": "None"},
                    {"Code": "TransactionConflict", "Message": "Ongoing transaction"},
                ],
            },
            operation,
        )

    return step_in


# The sample data, which needs no handler


def test_new_drive_holds_three_depots(drive):
    assert count_stock() == {
        (DRIVE, "depot-1"): 120,
        (DRIVE, "depot-2"): 80,
        (DRIVE, "depot-3"): 40,
    }


def test_twice_gets_the_messages_that_the_api_sends():
    handlers = load_config(APP / "twice.toml").handlers

    [last_bundle] = handlers["claim_last_bundle"].bodies
    [on_empty_depot] = handlers["claim_on_empty_depot"].bodies
    [cancelled] = handlers["cancel_claim"].bodies
    expected = claim("depot-3", request_id="r-3001")
    assert json.loads(last_bundle) == json.loads(on_empty_depot) == expected
    assert json.loads(cancelled) == cancel("r-3001")
    other = json.loads(handlers["claim_last_bundle"].conflict_body)
    assert other.keys() == expected.keys()
    assert (other["depot_id"], other["request_id"]) == ("depot-3", "r-3002")


# Claims


@needs_claims
def test_claim_takes_blankets_once(handle):
    handle(claim())
    handle(claim())

    assert blankets_in("depot-1") == 80
    assert list_requests() == {"r-1": "claimed"}


@needs_claims
def test_claim_is_stored_with_everything_the_page_shows(handle):
    handle(claim())

    [stored] = boto3.resource("dynamodb").Table("AppRequests").scan()["Items"]
    sent = {name: value for name, value in claim().items() if name != "kind"}
    assert stored == sent | {"status": "claimed"}


@needs_claims
def test_same_request_in_two_messages_counts_once(handle):
    """The browser sends a request again after a lost connection."""
    handle(claim(), message_id="m1")
    handle(claim(), message_id="m2")

    assert blankets_in("depot-1") == 80
    assert list_requests() == {"r-1": "claimed"}


@needs_claims
def test_claim_is_refused_when_stock_is_short(handle):
    handle(claim("depot-3", request_id="r-1"))
    handle(claim("depot-3", request_id="r-2"))

    assert blankets_in("depot-3") == 0
    assert list_requests() == {"r-1": "claimed", "r-2": "refused"}


@needs_claims
def test_transaction_conflict_is_tried_again(handle, on_aws_call):
    on_aws_call(cancel_transactions(1))

    handle(claim())

    assert blankets_in("depot-1") == 80
    assert list_requests() == {"r-1": "claimed"}


@needs_claims
def test_transaction_conflict_is_raised_after_three_tries(handle, on_aws_call):
    """SQS then brings the message back, and nobody is told a wrong answer."""
    on_aws_call(cancel_transactions(3))

    with pytest.raises(Exception, match="TransactionCanceled"):
        handle(claim())

    assert blankets_in("depot-1") == 120
    assert list_requests() == {}


@needs_claims
def test_unknown_drive_creates_no_stock(handle):
    before = count_stock()

    handle(claim(drive_id=OTHER_DRIVE))

    assert count_stock() == before


# Cancels


@needs_claims
def test_cancel_returns_blankets_once(handle):
    handle(claim())
    handle(cancel())
    handle(cancel())

    assert blankets_in("depot-1") == 120
    assert list_requests() == {"r-1": "cancelled"}


@needs_claims
def test_cancel_before_claim_blocks_the_claim(handle):
    """A standard queue does not keep the order of its messages."""
    handle(cancel())
    handle(claim())

    assert blankets_in("depot-1") == 120
    assert list_requests() == {"r-1": "cancelled"}


@needs_claims
def test_cancel_that_races_a_claim_reads_again(handle, on_aws_call):
    """The claim lands right after the cancel has read that there is none."""
    reads = []

    def step_in(client, operation, make_call):
        result = make_call()
        if operation == "GetItem":
            reads.append(result)
            if len(reads) == 1:
                handle(claim())
        return result

    on_aws_call(step_in)
    handle(cancel())

    assert "Item" not in reads[0]
    assert blankets_in("depot-1") == 120
    assert list_requests() == {"r-1": "cancelled"}


@needs_claims
def test_cancel_of_a_refused_claim_returns_nothing(handle):
    handle(claim("depot-3", request_id="r-1"))
    handle(claim("depot-3", request_id="r-2"))

    handle(cancel("r-2"))

    assert blankets_in("depot-3") == 0
    assert list_requests() == {"r-1": "claimed", "r-2": "refused"}


@needs_claims
def test_cancel_conflict_is_tried_again(handle, on_aws_call):
    handle(claim())
    on_aws_call(cancel_transactions(1))

    handle(cancel())

    assert blankets_in("depot-1") == 120
    assert list_requests() == {"r-1": "cancelled"}


@needs_claims
def test_cancel_uses_the_stored_depot(handle):
    """A cancel may never say what it gives back."""
    handle(claim("depot-1"))

    handle(cancel(depot_id="depot-2", blankets=80))

    assert blankets_in("depot-1") == 120
    assert blankets_in("depot-2") == 80


@needs_claims
def test_cancel_after_expiry_creates_no_stock(handle):
    handle(claim("depot-1"))
    key = {"drive_id": DRIVE, "depot_id": "depot-1"}
    boto3.resource("dynamodb").Table("AppStock").delete_item(Key=key)

    handle(cancel())

    assert (DRIVE, "depot-1") not in count_stock()
