"""The blanket app's HTTP API, app/api/handler.py."""

import json
import os
import time
import uuid
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from twice.loader import load_handler

APP = Path(__file__).parent.parent / "app"
NEW_CLAIM = {"depot_id": "depot-1", "shelter_id": "shelter-1", "badge": "badge-1"}


@pytest.fixture
def call(restore_process):
    """Send a request to the API, as API Gateway passes it on."""
    with mock_aws():
        load_handler(APP / "setup.py", "create_tables", fresh=True)()
        queue = boto3.client("sqs").create_queue(QueueName="claims")
        os.environ["QUEUE_URL"] = queue["QueueUrl"]
        handler = load_handler(
            APP / "api" / "handler.py", "handler", fresh=True, project_root=APP
        )

        def send(route, body=None, **path):
            text = body if isinstance(body, str | None) else json.dumps(body)
            event = {"routeKey": route, "pathParameters": path, "body": text}
            response = handler(event, None)
            return response["statusCode"], json.loads(response["body"])

        send.handler = handler
        yield send


@pytest.fixture
def drive_id(call):
    _, drive = call("POST /api/drives")
    return drive["drive_id"]


def send_claim(call, drive_id, **changes):
    body = {"request_id": str(uuid.uuid4())} | NEW_CLAIM | changes
    return call("POST /api/drives/{drive_id}/claims", body, drive_id=drive_id)


def read_drive(call, drive_id):
    return call("GET /api/drives/{drive_id}", drive_id=drive_id)


def queued_messages():
    """Take every message out of the queue."""
    answer = boto3.client("sqs").receive_message(
        QueueUrl=os.environ["QUEUE_URL"], MaxNumberOfMessages=10
    )
    return [json.loads(message["Body"]) for message in answer.get("Messages", [])]


def work_off_queue():
    """Let the message handler do what is in the queue."""
    worker = load_handler(
        APP / "worker" / "claims.py", "handler", fresh=True, project_root=APP
    )
    for message in queued_messages():
        worker({"Records": [{"body": json.dumps(message)}]}, None)


def test_new_drive_has_three_depots(call):
    status, drive = call("POST /api/drives")

    assert status == 201
    assert {one["depot_id"]: one["blankets"] for one in drive["depots"]} == {
        "depot-1": 120,
        "depot-2": 80,
        "depot-3": 40,
    }
    assert len(drive["drive_id"]) == 10
    day = 24 * 60 * 60
    assert drive["expires_at"] == pytest.approx(time.time() + day, abs=60)
    assert read_drive(call, drive["drive_id"]) == (200, drive)


def test_drives_do_not_share_their_blankets(call, drive_id):
    _, other = call("POST /api/drives")
    send_claim(call, drive_id)
    work_off_queue()

    assert read_drive(call, other["drive_id"]) == (200, other)


def test_api_sends_the_request_id_it_got(call, drive_id):
    """A repeat of the same request must be recognised by the message handler."""
    request_id = str(uuid.uuid4())

    status, answer = send_claim(call, drive_id, request_id=request_id)

    assert (status, answer) == (202, {"request_id": request_id})
    _, drive = read_drive(call, drive_id)
    assert queued_messages() == [
        NEW_CLAIM
        | {
            "kind": "claim",
            "drive_id": drive_id,
            "request_id": request_id,
            "blankets": 40,
            "expires_at": drive["expires_at"],
        }
    ]


def test_cancel_says_nothing_about_blankets(call, drive_id):
    route = "POST /api/drives/{drive_id}/claims/{request_id}/cancel"
    request_id = str(uuid.uuid4())

    status, _ = call(route, drive_id=drive_id, request_id=request_id)

    assert status == 202
    [message] = queued_messages()
    assert message.keys() == {"kind", "drive_id", "request_id", "expires_at"}
    assert (message["kind"], message["request_id"]) == ("cancel", request_id)


@pytest.mark.parametrize(
    "change",
    [
        {"depot_id": "depot-9"},
        {"shelter_id": "shelter-9"},
        {"badge": "a name"},
        {"badge": ["badge-1"]},
        {"request_id": "r-1"},
        {"request_id": None},
        {"blankets": 4000},
        {"note": "free text"},
    ],
)
def test_api_refuses_unknown_values(call, drive_id, change):
    status, answer = send_claim(call, drive_id, **change)

    assert status == 400
    assert answer["error"]
    assert queued_messages() == []


@pytest.mark.parametrize("body", [None, "", "no JSON", "[]", "{}"])
def test_api_refuses_a_body_that_is_no_claim(call, drive_id, body):
    route = "POST /api/drives/{drive_id}/claims"

    assert call(route, body, drive_id=drive_id)[0] == 400
    assert queued_messages() == []


def test_cancel_needs_a_request_id(call, drive_id):
    route = "POST /api/drives/{drive_id}/claims/{request_id}/cancel"

    assert call(route, drive_id=drive_id, request_id="r-1")[0] == 400


def test_unknown_drive_is_not_found(call):
    assert read_drive(call, "abcdefghij")[0] == 404
    assert send_claim(call, "abcdefghij")[0] == 404
    assert queued_messages() == []


def test_expired_drive_is_not_found(call, drive_id):
    """DynamoDB can take days to delete an item that has expired."""
    stock = boto3.resource("dynamodb").Table("AppStock")
    for item in stock.scan()["Items"]:
        stock.put_item(Item=item | {"expires_at": int(time.time()) - 1})

    assert read_drive(call, drive_id)[0] == 404
    assert send_claim(call, drive_id)[0] == 404


def test_count_check_matches(call, drive_id):
    """One claim that stands and one that was cancelled."""
    _, kept = send_claim(call, drive_id)
    _, cancelled = send_claim(call, drive_id)
    work_off_queue()
    route = "POST /api/drives/{drive_id}/claims/{request_id}/cancel"
    call(route, drive_id=drive_id, request_id=cancelled["request_id"])
    work_off_queue()

    _, drive = read_drive(call, drive_id)

    [depot] = [one for one in drive["depots"] if one["depot_id"] == "depot-1"]
    assert depot["count_check"] == {
        "start": 120,
        "claimed": 40,
        "on_shelf": 80,
        "matches": True,
    }
    assert {one["request_id"]: one["status"] for one in drive["requests"]} == {
        kept["request_id"]: "claimed",
        cancelled["request_id"]: "cancelled",
    }


def test_wrong_count_is_shown_and_not_hidden(call, drive_id):
    boto3.resource("dynamodb").Table("AppStock").update_item(
        Key={"drive_id": drive_id, "depot_id": "depot-3"},
        UpdateExpression="SET blankets = :wrong",
        ExpressionAttributeValues={":wrong": 0},
    )

    _, drive = read_drive(call, drive_id)

    checks = {one["depot_id"]: one["count_check"]["matches"] for one in drive["depots"]}
    assert checks == {"depot-1": True, "depot-2": True, "depot-3": False}


def test_drive_takes_a_limited_number_of_requests(call, drive_id):
    """Each look at a drive reads all its requests, and anyone can send more."""
    limit = call.handler.__globals__["REQUESTS_PER_DRIVE"]
    table = boto3.resource("dynamodb").Table(os.environ["REQUESTS_TABLE"])
    with table.batch_writer() as batch:
        for number in range(limit):
            batch.put_item(Item={"drive_id": drive_id, "request_id": str(number)})

    full = (409, {"error": "this drive is full; start a new one"})
    assert send_claim(call, drive_id) == full
    assert queued_messages() == []
    # A visitor can still cancel what was claimed before the drive was full.
    assert send_cancel(call, drive_id)[0] == 202
    with table.batch_writer() as batch:
        for number in range(limit, 2 * limit):
            batch.put_item(Item={"drive_id": drive_id, "request_id": str(number)})
    # A cancel of an unknown request is stored too, so it has a limit as well.
    assert send_cancel(call, drive_id) == full


def send_cancel(call, drive_id):
    return call(
        "POST /api/drives/{drive_id}/claims/{request_id}/cancel",
        drive_id=drive_id,
        request_id=str(uuid.uuid4()),
    )
