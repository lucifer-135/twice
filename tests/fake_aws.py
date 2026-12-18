"""Stands in for SAM, CloudFormation, Lambda and its logs in confirm tests.

The queues, tables and topics are moto's. Lambda runs the real shim from the bundle
that Twice staged, one batch each time that the code under test sleeps.
"""

import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import boto3
from moto import mock_aws

from twice.confirm import evidence, stack


class ProcessEnded(BaseException):
    """Stands for os._exit, which a test could not survive."""


def end_process(status):
    raise ProcessEnded(status)


class FakeAws:
    """`before_delivery` may be set to a function that gets each batch first."""

    def __init__(self, monkeypatch):
        self.sam_commands = []
        self.before_delivery = None
        self._monkeypatch = monkeypatch
        self._mock = None
        self._lines = []
        self._deliveries = 0
        monkeypatch.setattr(os, "_exit", end_process)
        monkeypatch.setattr(stack, "run_sam", self._run_sam)
        monkeypatch.setattr(stack, "read_outputs", lambda *_: self._outputs)
        monkeypatch.setattr(stack, "read_log", lambda *_: list(self._lines))
        monkeypatch.setattr(evidence, "query_invocations", self._query_invocations)
        monkeypatch.setattr(stack, "sleep", lambda seconds: self._deliver())
        monkeypatch.setattr(stack, "RECEIVE_WAIT_SECONDS", 0)

    def close(self):
        if self._mock:
            self._mock.stop()
            self._mock = None

    def _run_sam(self, command, *arguments):
        self.sam_commands.append([command, *arguments])
        if command == "delete":
            self.close()
        if command == "deploy":
            template_file = Path(arguments[arguments.index("--template-file") + 1])
            region = arguments[arguments.index("--region") + 1]
            self._monkeypatch.setenv("AWS_DEFAULT_REGION", region)
            # Only now, so that the setup fixture's own mock was a separate one.
            self._mock = mock_aws()
            self._mock.start()
            self._create_stack(
                template_file, arguments[arguments.index("--stack-name") + 1]
            )

    def _create_stack(self, template_file, stack_name):
        template = json.loads(template_file.read_text(encoding="utf-8"))
        resources = template["Resources"]
        self._stack_name = stack_name
        self._refs = {
            "AWS::StackName": stack_name,
            "Function": stack_name,
            "LogGroup": f"/aws/lambda/{stack_name}",
        }
        # Others refer to the queues.
        for name in sorted(
            resources, key=lambda name: resources[name]["Type"] != "AWS::SQS::Queue"
        ):
            properties = resources[name].get("Properties", {})
            self._create(name, properties, resources[name]["Type"])
        self._set_dead_letter_queue(resources["TriggerQueue"]["Properties"])
        self._outputs = {
            name: self._refs[output["Value"]["Ref"]]
            for name, output in template["Outputs"].items()
        }

        function = resources["Function"]["Properties"]
        for name, value in function["Environment"]["Variables"].items():
            text = self._refs[value["Ref"]] if isinstance(value, dict) else value
            self._monkeypatch.setenv(name, text)
        self._monkeypatch.syspath_prepend(str(template_file.parent / "bundle"))
        self._batch_size = function["Events"]["Trigger"]["Properties"]["BatchSize"]

    def _create(self, name, properties, kind):
        if kind == "AWS::SQS::Queue":
            queue = boto3.client("sqs").create_queue(QueueName=f"stack-{name}")
            self._refs[name] = queue["QueueUrl"]
        elif kind == "AWS::DynamoDB::Table":
            table = self._full_name(properties["TableName"])
            boto3.client("dynamodb").create_table(**(properties | {"TableName": table}))
            self._refs[name] = table
        elif kind == "AWS::SNS::Topic":
            topic = self._full_name(properties["TopicName"])
            created = boto3.client("sns").create_topic(Name=topic)
            self._refs[name] = created["TopicArn"]
        elif kind == "AWS::SNS::Subscription":
            boto3.client("sns").subscribe(
                TopicArn=self._refs[properties["TopicArn"]["Ref"]],
                Protocol="sqs",
                Endpoint=self._queue_arn(properties["Endpoint"]["Fn::GetAtt"][0]),
                Attributes={"RawMessageDelivery": "true"},
            )

    def _full_name(self, value):
        return value["Fn::Sub"].replace("${AWS::StackName}", self._stack_name)

    def _queue_arn(self, name):
        answer = boto3.client("sqs").get_queue_attributes(
            QueueUrl=self._refs[name], AttributeNames=["QueueArn"]
        )
        return answer["Attributes"]["QueueArn"]

    def _set_dead_letter_queue(self, trigger_queue):
        policy = {
            "deadLetterTargetArn": self._queue_arn("DeadLetterQueue"),
            "maxReceiveCount": trigger_queue["RedrivePolicy"]["maxReceiveCount"],
        }
        boto3.client("sqs").set_queue_attributes(
            QueueUrl=self._refs["TriggerQueue"],
            Attributes={"RedrivePolicy": json.dumps(policy)},
        )

    def _deliver(self):
        """Hand one batch of waiting messages to the function."""
        sqs, queue_url = boto3.client("sqs"), self._refs["TriggerQueue"]
        messages = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=self._batch_size,
            AttributeNames=["All"],
            MessageAttributeNames=["All"],
        ).get("Messages", [])
        if not messages:
            return
        if self.before_delivery:
            self.before_delivery(messages)
        succeeded = self._invoke(messages)
        for message in messages:
            handle = {"QueueUrl": queue_url, "ReceiptHandle": message["ReceiptHandle"]}
            if succeeded:
                sqs.delete_message(**handle)
            else:
                sqs.change_message_visibility(**handle, VisibilityTimeout=0)

    def _invoke(self, messages):
        self._deliveries += 1
        # A new execution environment each time, as after a crash.
        for module in ("twice_shim", os.environ["TWICE_TARGET"].partition(":")[0]):
            sys.modules.pop(module, None)
        importlib.invalidate_caches()
        shim = importlib.import_module("twice_shim")
        self._monkeypatch.setattr(shim, "print", self._log, raising=False)
        event = {"Records": [_to_record(message) for message in messages]}
        context = SimpleNamespace(aws_request_id=str(self._deliveries))
        try:
            shim.handler(event, context)
        except (ProcessEnded, Exception):
            return False
        return True

    def _query_invocations(self, *arguments, **options):
        """Answer the Logs Insights query from the lines that the shim printed."""
        return [
            {"messageId": line["messageId"], "receiveCount": str(line["receiveCount"])}
            for line in self._lines
            if line["twice"] == "invoke"
        ]

    def _log(self, line, flush):
        self._lines.append(json.loads(line))


def _to_record(message):
    return {
        "messageId": message["MessageId"],
        "body": message["Body"],
        "attributes": message["Attributes"],
        "messageAttributes": {
            name: {"stringValue": value["StringValue"]}
            for name, value in message.get("MessageAttributes", {}).items()
        },
    }
