"""Writes the SAM template of the stack that confirms one finding on AWS."""

import logging

from twice.config import ConfigError, HandlerConfig
from twice.confirm.faultplan import ConfirmPlan

BATCHING_WINDOW_SECONDS = 5
INDEX_PROPERTIES = ("IndexName", "KeySchema", "Projection")

logger = logging.getLogger("twice")


def build_template(
    cfg: HandlerConfig,
    plan: ConfirmPlan,
    tables: dict[str, dict],
    topics: list[str],
    env_map: dict[str, str],
    runtime: str = "python3.14",
) -> dict:
    """Return the template for a handler, its queues, its tables and its topics.

    `tables` maps a table name to its DescribeTable result. `env_map` maps an
    environment variable to the table name or the topic ARN that it holds locally;
    in the stack it holds the matching resource.
    """
    batching_window = 0 if cfg.batch_size == 1 else BATCHING_WINDOW_SECONDS
    _check_timeouts(cfg, batching_window)
    table_ids = {name: f"Table{n}" for n, name in enumerate(tables, start=1)}
    topic_ids = {name: f"Topic{n}" for n, name in enumerate(topics, start=1)}

    resources = {
        "DeadLetterQueue": {"Type": "AWS::SQS::Queue"},
        "TriggerQueue": _trigger_queue(cfg),
        "LogGroup": {
            "Type": "AWS::Logs::LogGroup",
            "Properties": {
                "LogGroupName": {"Fn::Sub": "/aws/lambda/${AWS::StackName}"},
                "RetentionInDays": 1,
            },
        },
        "Function": {
            "Type": "AWS::Serverless::Function",
            # Lambda would otherwise create the log group itself, and deleting the
            # stack would leave it behind.
            "DependsOn": "LogGroup",
            "Properties": {
                "FunctionName": {"Ref": "AWS::StackName"},
                "CodeUri": "bundle/",
                "Handler": "twice_shim.handler",
                "Runtime": runtime,
                "Timeout": cfg.function_timeout_seconds,
                "MemorySize": 256,
                "Environment": {
                    "Variables": {
                        "TWICE_TARGET": f"{cfg.entry_file.stem}:{cfg.entry_function}",
                        "TWICE_FAULT_PLAN": plan.to_env(),
                        **_resource_variables(env_map, table_ids, topic_ids),
                    }
                },
                "Policies": _policies(table_ids, topic_ids),
                "Events": {"Trigger": _sqs_event(cfg, batching_window)},
            },
        },
    }
    outputs = {
        "TriggerQueueUrl": {"Value": {"Ref": "TriggerQueue"}},
        "DlqUrl": {"Value": {"Ref": "DeadLetterQueue"}},
        "FunctionName": {"Value": {"Ref": "Function"}},
        "LogGroupName": {"Value": {"Ref": "LogGroup"}},
    }
    for name, description in tables.items():
        resources[table_ids[name]] = _table(name, description)
    for number, name in enumerate(topics, start=1):
        resources |= _topic_with_sink(name, number)
        outputs[f"SinkQueueUrl{number}"] = {"Value": {"Ref": f"SinkQueue{number}"}}

    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Transform": "AWS::Serverless-2016-10-31",
        "Description": f"Twice confirms a finding of {cfg.name}. Safe to delete.",
        "Resources": resources,
        "Outputs": outputs,
    }


def _check_timeouts(cfg: HandlerConfig, batching_window: int) -> None:
    timeout, visibility = cfg.function_timeout_seconds, cfg.visibility_timeout_seconds
    if timeout > visibility:
        raise ConfigError(
            f"handler.{cfg.name}: Lambda refuses a queue whose visibility timeout "
            f"({visibility} s) is shorter than the function timeout ({timeout} s)"
        )
    recommended = 6 * timeout + batching_window
    if visibility < recommended:
        logger.warning(
            "handler.%s: the visibility timeout is %s s; AWS recommends at least "
            "%s s for this function",
            cfg.name,
            visibility,
            recommended,
        )


def _trigger_queue(cfg: HandlerConfig) -> dict:
    return {
        "Type": "AWS::SQS::Queue",
        "Properties": {
            "VisibilityTimeout": cfg.visibility_timeout_seconds,
            "RedrivePolicy": {
                "deadLetterTargetArn": _arn("DeadLetterQueue"),
                "maxReceiveCount": cfg.max_receive_count,
            },
        },
    }


def _sqs_event(cfg: HandlerConfig, batching_window: int) -> dict:
    properties = {
        "Queue": _arn("TriggerQueue"),
        "BatchSize": cfg.batch_size,
        "MaximumBatchingWindowInSeconds": batching_window,
        "ScalingConfig": {"MaximumConcurrency": 2},
    }
    if cfg.report_batch_item_failures:
        properties["FunctionResponseTypes"] = ["ReportBatchItemFailures"]
    return {"Type": "SQS", "Properties": properties}


def _resource_variables(
    env_map: dict[str, str], table_ids: dict[str, str], topic_ids: dict[str, str]
) -> dict[str, dict]:
    variables = {}
    for variable, value in env_map.items():
        if value.startswith("arn:"):
            resource_id = topic_ids.get(value.rpartition(":")[2])
        else:
            resource_id = table_ids.get(value)
        if resource_id is None:
            raise ConfigError(f"{variable} names {value!r}, which is not in the stack")
        # Ref gives the name of a table and the ARN of a topic, as locally.
        variables[variable] = {"Ref": resource_id}
    return variables


def _policies(table_ids: dict[str, str], topic_ids: dict[str, str]) -> list[dict]:
    return [
        {"DynamoDBCrudPolicy": {"TableName": {"Ref": table_id}}}
        for table_id in table_ids.values()
    ] + [
        {
            "SNSPublishMessagePolicy": {
                "TopicName": {"Fn::GetAtt": [topic_id, "TopicName"]}
            }
        }
        for topic_id in topic_ids.values()
    ]


def _table(name: str, description: dict) -> dict:
    properties = {
        "TableName": _name_in_stack(name),
        "BillingMode": "PAY_PER_REQUEST",
        "KeySchema": description["KeySchema"],
        "AttributeDefinitions": description["AttributeDefinitions"],
    }
    for kind in ("GlobalSecondaryIndexes", "LocalSecondaryIndexes"):
        if description.get(kind):
            # DescribeTable adds sizes and states, which a template may not hold.
            properties[kind] = [
                {key: index[key] for key in INDEX_PROPERTIES}
                for index in description[kind]
            ]
    return {"Type": "AWS::DynamoDB::Table", "Properties": properties}


def _topic_with_sink(name: str, number: int) -> dict[str, dict]:
    """Give a topic a queue of its own, in which its messages can be counted."""
    topic_id, queue_id = f"Topic{number}", f"SinkQueue{number}"
    allow_topic = {
        "Effect": "Allow",
        "Principal": {"Service": "sns.amazonaws.com"},
        "Action": "sqs:SendMessage",
        "Resource": _arn(queue_id),
        "Condition": {"ArnEquals": {"aws:SourceArn": {"Ref": topic_id}}},
    }
    return {
        topic_id: {
            "Type": "AWS::SNS::Topic",
            "Properties": {"TopicName": _name_in_stack(name)},
        },
        queue_id: {"Type": "AWS::SQS::Queue"},
        f"SinkQueuePolicy{number}": {
            "Type": "AWS::SQS::QueuePolicy",
            "Properties": {
                "Queues": [{"Ref": queue_id}],
                "PolicyDocument": {
                    "Version": "2012-10-17",
                    "Statement": [allow_topic],
                },
            },
        },
        f"SinkSubscription{number}": {
            "Type": "AWS::SNS::Subscription",
            # A message published before the queue accepts it would not be counted.
            "DependsOn": f"SinkQueuePolicy{number}",
            "Properties": {
                "TopicArn": {"Ref": topic_id},
                "Protocol": "sqs",
                "Endpoint": _arn(queue_id),
                "RawMessageDelivery": True,
            },
        },
    }


def _name_in_stack(name: str) -> dict:
    return {"Fn::Sub": f"${{AWS::StackName}}-{name}"}


def _arn(resource_id: str) -> dict:
    return {"Fn::GetAtt": [resource_id, "Arn"]}
