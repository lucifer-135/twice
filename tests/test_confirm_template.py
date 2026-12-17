import ast
import logging

import boto3
import pytest

from twice.config import ConfigError
from twice.confirm.bundle import stage_bundle, unbundled_imports
from twice.confirm.faultplan import ConfirmPlan
from twice.confirm.template import build_template
from twice.faults import FaultKind

CRASH = ConfirmPlan(FaultKind.CRASH_AFTER, call=1)
TOPIC_ARN = "arn:aws:sns:ap-south-1:123456789012:drive-events"
ENV_MAP = {"STOCK_TABLE": "Stock", "TOPIC_ARN": TOPIC_ARN}
TWO_BODIES = ['{"request_id": "r-1"}', '{"request_id": "r-2"}']
ACCOUNT_DETAILS = {"IndexArn", "TableArn", "ItemCount", "IndexStatus"}


@pytest.fixture
def tables(depot):
    """Describe the depot's Stock table and one table with both index types."""
    client = boto3.client("dynamodb")
    client.create_table(
        TableName="Requests.v2",
        KeySchema=[
            {"AttributeName": "request_id", "KeyType": "HASH"},
            {"AttributeName": "created", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "request_id", "AttributeType": "S"},
            {"AttributeName": "created", "AttributeType": "N"},
            {"AttributeName": "depot_id", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "by-depot",
                "KeySchema": [{"AttributeName": "depot_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
        LocalSecondaryIndexes=[
            {
                "IndexName": "by-depot-in-request",
                "KeySchema": [
                    {"AttributeName": "request_id", "KeyType": "HASH"},
                    {"AttributeName": "depot_id", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return {
        name: client.describe_table(TableName=name)["Table"]
        for name in ("Stock", "Requests.v2")
    }


def build(cfg, tables, topics=("drive-events",), env_map=ENV_MAP, plan=CRASH):
    return build_template(cfg, plan, tables, list(topics), env_map)


def only(template, resource_type):
    [resource] = all_of(template, resource_type)
    return resource["Properties"]


def all_of(template, resource_type):
    return [
        resource
        for resource in template["Resources"].values()
        if resource["Type"] == resource_type
    ]


def sqs_event(template):
    [event] = only(template, "AWS::Serverless::Function")["Events"].values()
    return event["Properties"]


def test_template_values(project, tables):
    template = build(project(""), tables)

    trigger = template["Resources"]["TriggerQueue"]["Properties"]
    assert trigger["VisibilityTimeout"] == 30
    assert trigger["RedrivePolicy"]["maxReceiveCount"] == 3
    function = only(template, "AWS::Serverless::Function")
    assert function["Timeout"] == 10
    assert function["Handler"] == "twice_shim.handler"
    assert function["CodeUri"] == "bundle/"
    assert function["Runtime"] == "python3.14"
    event = sqs_event(template)
    assert event["BatchSize"] == 1
    assert event["MaximumBatchingWindowInSeconds"] == 0
    assert event["ScalingConfig"] == {"MaximumConcurrency": 2}
    assert only(template, "AWS::Logs::LogGroup")["RetentionInDays"] == 1
    assert template["Transform"] == "AWS::Serverless-2016-10-31"
    assert {
        "TriggerQueueUrl",
        "DlqUrl",
        "SinkQueueUrl1",
        "FunctionName",
        "LogGroupName",
    } == template["Outputs"].keys()


def test_tables_keep_their_keys_and_indexes(project, tables):
    template = build(project(""), tables)

    stock, requests = [
        table["Properties"] for table in all_of(template, "AWS::DynamoDB::Table")
    ]
    assert stock["TableName"] == {"Fn::Sub": "${AWS::StackName}-Stock"}
    assert stock["BillingMode"] == "PAY_PER_REQUEST"
    assert stock["KeySchema"] == [{"AttributeName": "depot_id", "KeyType": "HASH"}]
    assert "GlobalSecondaryIndexes" not in stock
    [global_index] = requests["GlobalSecondaryIndexes"]
    assert global_index == {
        "IndexName": "by-depot",
        "KeySchema": [{"AttributeName": "depot_id", "KeyType": "HASH"}],
        "Projection": {"ProjectionType": "KEYS_ONLY"},
    }
    [local_index] = requests["LocalSecondaryIndexes"]
    assert local_index["IndexName"] == "by-depot-in-request"
    assert ACCOUNT_DETAILS.isdisjoint(local_index)
    assert len(requests["AttributeDefinitions"]) == 3


def test_environment_points_at_the_stack_resources(project, tables):
    cfg = project("")
    template = build(cfg, tables)

    function = only(template, "AWS::Serverless::Function")
    variables = function["Environment"]["Variables"]
    stock = template["Resources"][variables["STOCK_TABLE"]["Ref"]]
    assert stock["Properties"]["TableName"]["Fn::Sub"].endswith("-Stock")
    topic = template["Resources"][variables["TOPIC_ARN"]["Ref"]]
    assert topic["Properties"]["TopicName"]["Fn::Sub"].endswith("-drive-events")
    assert variables["TWICE_TARGET"] == "app:handler"
    assert ConfirmPlan.from_env(variables["TWICE_FAULT_PLAN"]) == CRASH


def test_environment_variable_without_a_resource_is_refused(project, tables):
    with pytest.raises(ConfigError, match="OTHER_TABLE"):
        build(project(""), tables, env_map={"OTHER_TABLE": "Nowhere"})


def test_function_may_use_only_the_stack_resources(project, tables):
    template = build(project(""), tables)

    policies = only(template, "AWS::Serverless::Function")["Policies"]
    assert [list(policy) for policy in policies] == [
        ["DynamoDBCrudPolicy"],
        ["DynamoDBCrudPolicy"],
        ["SNSPublishMessagePolicy"],
    ]
    named = [policy["DynamoDBCrudPolicy"]["TableName"] for policy in policies[:2]]
    assert all(
        template["Resources"][name["Ref"]]["Type"] == "AWS::DynamoDB::Table"
        for name in named
    )


def test_each_topic_is_counted_through_its_own_queue(project, tables):
    template = build(project(""), tables, topics=["drive-events", "audit"])

    subscriptions = all_of(template, "AWS::SNS::Subscription")
    assert len(subscriptions) == 2
    assert all(entry["Properties"]["RawMessageDelivery"] for entry in subscriptions)
    endpoints = [entry["Properties"]["Endpoint"] for entry in subscriptions]
    assert endpoints[0] != endpoints[1]
    policies = all_of(template, "AWS::SQS::QueuePolicy")
    assert len(policies) == 2
    for policy in policies:
        [statement] = policy["Properties"]["PolicyDocument"]["Statement"]
        assert statement["Principal"] == {"Service": "sns.amazonaws.com"}
        assert statement["Action"] == "sqs:SendMessage"
        assert "aws:SourceArn" in statement["Condition"]["ArnEquals"]
    assert "SinkQueueUrl2" in template["Outputs"]


def test_log_group_goes_with_the_stack(project, tables):
    template = build(project(""), tables)

    function = template["Resources"]["Function"]
    name = only(template, "AWS::Logs::LogGroup")["LogGroupName"]
    assert name == {"Fn::Sub": "/aws/lambda/${AWS::StackName}"}
    assert function["Properties"]["FunctionName"] == {"Ref": "AWS::StackName"}
    # Otherwise Lambda may create the group first, and outside the stack.
    assert function["DependsOn"] == "LogGroup"


def test_template_rejects_timeout_above_visibility(project, tables):
    cfg = project("")
    # HandlerConfig refuses this pair itself, so it is set behind its back.
    object.__setattr__(cfg, "function_timeout_seconds", 40)

    with pytest.raises(ConfigError, match="app"):
        build(cfg, tables)


def test_template_batch_uses_window(project, tables):
    template = build(project("", bodies=TWO_BODIES, batch_size=2), tables)

    assert sqs_event(template)["BatchSize"] == 2
    assert sqs_event(template)["MaximumBatchingWindowInSeconds"] == 5


def test_template_rbif_only_when_configured(project, tables):
    plain = build(project(""), tables)
    partial = build(project("", report_batch_item_failures=True), tables)

    assert "FunctionResponseTypes" not in sqs_event(plain)
    assert sqs_event(partial)["FunctionResponseTypes"] == ["ReportBatchItemFailures"]


@pytest.mark.parametrize(
    ("visibility", "settings", "warns"),
    [
        (59, {}, True),
        (60, {}, False),
        (60, {"bodies": TWO_BODIES, "batch_size": 2}, True),
        (65, {"bodies": TWO_BODIES, "batch_size": 2}, False),
    ],
)
def test_warns_below_the_recommended_visibility_timeout(
    project, tables, caplog, visibility, settings, warns
):
    cfg = project("", visibility_timeout_seconds=visibility, **settings)
    with caplog.at_level(logging.WARNING, logger="twice"):
        build(cfg, tables)

    assert bool(caplog.records) is warns


def test_unbundled_imports(tmp_path):
    (tmp_path / "app.py").write_text(
        "import json\nimport boto3\nimport depot.stock\nfrom helpers import save\n"
    )
    (tmp_path / "helpers.py").write_text(
        "import app\nfrom botocore.exceptions import ClientError\nimport more\n"
    )
    (tmp_path / "more.py").write_text(
        "def lazy():\n    from aws_lambda_powertools.utilities import batch\n"
    )
    (tmp_path / "unused.py").write_text("import requests\n")

    assert unbundled_imports(tmp_path / "app.py") == {
        "aws_lambda_powertools",
        "depot",
    }


def test_bundle_includes_helper_modules(project, tmp_path):
    cfg = project("import helpers\n")
    (tmp_path / "helpers.py").write_text("LIMIT = 1\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not code", encoding="utf-8")

    bundle = stage_bundle(cfg, tmp_path / "build" / "bundle")

    staged = {path.relative_to(bundle).as_posix() for path in bundle.rglob("*.*")}
    assert staged == {
        "app.py",
        "helpers.py",
        "setup_aws.py",
        "twice_shim.py",
        "twice/__init__.py",
        "twice/faults.py",
        "twice/recorder.py",
        "twice/confirm/__init__.py",
        "twice/confirm/faultplan.py",
    }
    assert (bundle / "helpers.py").read_text(encoding="utf-8") == "LIMIT = 1\n"
    # The real package pulls in moto, which the function does not have.
    assert (bundle / "twice" / "__init__.py").read_bytes() == b""
    assert (bundle / "twice" / "confirm" / "__init__.py").read_bytes() == b""


def test_bundle_has_no_moto_or_pytest_imports(blanket_dispatch, tmp_path):
    bundle = stage_bundle(blanket_dispatch, tmp_path / "bundle")

    for file in bundle.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported = {node.module.split(".")[0]}
            else:
                continue
            assert imported.isdisjoint({"moto", "pytest"}), file
