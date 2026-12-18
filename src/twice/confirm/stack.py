"""Deploys the stack of one finding, sends its messages and reads what they did."""

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep

import boto3
from botocore.client import BaseClient

from twice.confirm.local_setup import LocalSetup
from twice.effects import index_items, scan_table

STACK_PREFIX = "twice-confirm-"
POLL_SECONDS = 5
RECEIVE_WAIT_SECONDS = 5
SQS_BATCH_LIMIT = 10


class ConfirmError(Exception):
    """A confirm run that could not be carried out."""


@dataclass(frozen=True)
class PlannedMessage:
    """A message to send, and the last delivery of it in the local run.

    `returned` says whether the handler came to a normal end in that delivery.
    """

    body: str
    role: str | None
    receive_count: int
    returned: bool


@dataclass(frozen=True)
class Attempt:
    """What one run on AWS did. `sent` maps each SQS message ID to its plan."""

    sent: dict[str, PlannedMessage]
    lines: list[dict]
    completed: bool
    tables: dict[str, dict[str, dict]]
    outbound_counts: dict[str, int]
    dlq_count: int


def stack_name_for(handler: str) -> str:
    # CloudFormation allows no underscores.
    return STACK_PREFIX + handler.replace("_", "-")


def run_sam(*arguments: str) -> None:
    sam = shutil.which("sam")
    if sam is None:
        raise ConfirmError("the AWS SAM CLI (sam) is not installed")
    finished = subprocess.run([sam, *arguments], check=False)
    if finished.returncode:
        raise ConfirmError(f"sam {arguments[0]} ended with code {finished.returncode}")


def delete_stack(name: str, region: str) -> None:
    if not name.startswith(STACK_PREFIX):
        raise ValueError(f"Twice does not delete {name}, which is not its own stack")
    try:
        run_sam("delete", "--stack-name", name, "--no-prompts", "--region", region)
    except ConfirmError as error:
        raise ConfirmError(
            f"{error}. The stack {name} may still exist in {region}; delete it in the "
            "CloudFormation console"
        ) from error


class ConfirmStack:
    """A deployed stack. Its tables and topics have the stack's name as a prefix."""

    def __init__(self, name: str, region: str, setup: LocalSetup) -> None:
        self.name = name
        self.region = region
        self._setup = setup

    def deploy(self, template_file: Path) -> None:
        run_sam(
            "deploy",
            "--template-file",
            str(template_file),
            "--stack-name",
            self.name,
            "--region",
            self.region,
            "--capabilities",
            "CAPABILITY_IAM",
            "--resolve-s3",
            "--no-confirm-changeset",
            "--no-fail-on-empty-changeset",
        )
        self._outputs = read_outputs(self._client("cloudformation"), self.name)
        self._dynamodb = self._client("dynamodb")
        self._sqs = self._client("sqs")
        self._logs = self._client("logs")

    def run(self, messages: list[PlannedMessage], time_limit: int) -> Attempt:
        """Start from the first items, send the messages and wait for the end."""
        self._restore_first_state()
        sent = self._send(messages)
        deadline = monotonic() + time_limit
        completed = wait_for_lines(
            self._read_log, sent, deadline
        ) and self._wait_for_empty_queue(deadline)
        self.last_attempt = Attempt(
            sent=sent,
            lines=[line for line in self._read_log() if line["messageId"] in sent],
            completed=completed,
            tables={
                table: index_items(
                    scan_table(self._dynamodb, self._name_of(table)),
                    description["KeySchema"],
                )
                for table, description in self._setup.tables.items()
            },
            outbound_counts={
                f"sns:{topic}": self._take_all(self._outputs[f"SinkQueueUrl{number}"])
                for number, topic in enumerate(self._setup.topics, start=1)
            },
            dlq_count=self._take_all(self._outputs["DlqUrl"]),
        )
        return self.last_attempt

    @property
    def outputs(self) -> dict[str, str]:
        return self._outputs

    @property
    def logs(self) -> BaseClient:
        return self._logs

    def table_name(self, table: str) -> str:
        return self._name_of(table)

    def _client(self, service: str) -> BaseClient:
        return boto3.client(service, region_name=self.region)

    def _name_of(self, resource: str) -> str:
        return f"{self.name}-{resource}"

    def _restore_first_state(self) -> None:
        """Undo earlier runs. A marker that they left would make this one skip."""
        for table, description in self._setup.tables.items():
            table_name = self._name_of(table)
            keys = [part["AttributeName"] for part in description["KeySchema"]]
            for item in scan_table(self._dynamodb, table_name):
                self._dynamodb.delete_item(
                    TableName=table_name, Key={key: item[key] for key in keys}
                )
            for item in self._setup.items[table]:
                self._dynamodb.put_item(TableName=table_name, Item=item)
        for output, value in self._outputs.items():
            if output == "DlqUrl" or output.startswith("SinkQueueUrl"):
                self._take_all(value)

    def _send(self, messages: list[PlannedMessage]) -> dict[str, PlannedMessage]:
        sent = {}
        for start in range(0, len(messages), SQS_BATCH_LIMIT):
            batch = messages[start : start + SQS_BATCH_LIMIT]
            response = self._sqs.send_message_batch(
                QueueUrl=self._outputs["TriggerQueueUrl"],
                Entries=[
                    _batch_entry(number, message)
                    for number, message in enumerate(batch)
                ],
            )
            if response.get("Failed"):
                raise ConfirmError(f"SQS refused a message: {response['Failed'][0]}")
            for entry in response["Successful"]:
                sent[entry["MessageId"]] = batch[int(entry["Id"])]
        return sent

    def _read_log(self) -> list[dict]:
        return read_log(self._logs, self._outputs["LogGroupName"])

    def _wait_for_empty_queue(self, deadline: float) -> bool:
        names = [
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
        ]
        empty_in_a_row = 0
        while monotonic() < deadline:
            counts = self._sqs.get_queue_attributes(
                QueueUrl=self._outputs["TriggerQueueUrl"], AttributeNames=names
            )["Attributes"]
            is_empty = all(counts[name] == "0" for name in names)
            empty_in_a_row = empty_in_a_row + 1 if is_empty else 0
            # The counts are approximate, so one look is not enough.
            if empty_in_a_row == 2:
                return True
            sleep(POLL_SECONDS)
        return False

    def _take_all(self, queue_url: str) -> int:
        """Count the messages of a queue by taking them out.

        The counts in the queue's attributes can lag behind.
        """
        message_ids = set()
        while True:
            messages = self._sqs.receive_message(
                QueueUrl=queue_url,
                MaxNumberOfMessages=SQS_BATCH_LIMIT,
                WaitTimeSeconds=RECEIVE_WAIT_SECONDS,
            ).get("Messages", [])
            if not messages:
                return len(message_ids)
            for message in messages:
                message_ids.add(message["MessageId"])
                self._sqs.delete_message(
                    QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"]
                )


def wait_for_lines(
    read_lines: Callable[[], list[dict]],
    sent: dict[str, PlannedMessage],
    deadline: float,
) -> bool:
    """Wait until the log shows the last delivery of every message.

    Only then do the queue's counts mean anything: they can need a minute to show a
    message that waits for its next delivery.
    """
    while monotonic() < deadline:
        lines = read_lines()
        if all(
            has_line(lines, "invoke", message_id, plan)
            and (not plan.returned or has_line(lines, "end", message_id, plan))
            for message_id, plan in sent.items()
        ):
            return True
        sleep(POLL_SECONDS)
    return False


def has_line(
    lines: list[dict], kind: str, message_id: str, plan: PlannedMessage
) -> bool:
    """Say whether the last planned delivery of a message has begun or ended."""
    expected = (kind, message_id, plan.receive_count)
    return any(
        (line["twice"], line["messageId"], line["receiveCount"]) == expected
        for line in lines
    )


def read_outputs(cloudformation: BaseClient, stack_name: str) -> dict[str, str]:
    [description] = cloudformation.describe_stacks(StackName=stack_name)["Stacks"]
    return {
        output["OutputKey"]: output["OutputValue"] for output in description["Outputs"]
    }


def read_log(logs: BaseClient, log_group: str) -> list[dict]:
    """Return every line that the shim wrote."""
    pages = logs.get_paginator("filter_log_events").paginate(
        logGroupName=log_group, filterPattern='{ $.twice = "*" }'
    )
    lines = [_parse(event["message"]) for page in pages for event in page["events"]]
    return [line for line in lines if isinstance(line, dict) and "twice" in line]


def _parse(text: str) -> object:
    try:
        return json.loads(text)
    except ValueError:
        # Lambda's own lines, such as START and REPORT.
        return None


def _batch_entry(number: int, message: PlannedMessage) -> dict:
    entry = {"Id": str(number), "MessageBody": message.body}
    if message.role:
        entry["MessageAttributes"] = {
            "twice-role": {"DataType": "String", "StringValue": message.role}
        }
    return entry
