"""Reads what a handler's setup fixture creates, so that a stack can hold the same."""

import os
from dataclasses import dataclass

import boto3
from moto import mock_aws

from twice.config import HandlerConfig
from twice.effects import scan_table
from twice.loader import load_handler
from twice.runner import lambda_environment


@dataclass(frozen=True)
class LocalSetup:
    """The resources of a setup fixture, under the names that it gives them.

    `tables` maps a name to its DescribeTable result and `items` to its first items,
    with typed values. `env_map` maps an environment variable to the table name or
    the topic ARN that it holds.
    """

    tables: dict[str, dict]
    items: dict[str, list[dict]]
    topics: list[str]
    env_map: dict[str, str]


def read_local_setup(cfg: HandlerConfig) -> LocalSetup:
    with lambda_environment(), mock_aws():
        create_resources = load_handler(
            cfg.setup_file,
            cfg.setup_function,
            fresh=True,
            instance="setup",
            project_root=cfg.project_root,
        )
        create_resources()
        dynamodb, sns = boto3.client("dynamodb"), boto3.client("sns")
        names = [
            name
            for page in dynamodb.get_paginator("list_tables").paginate()
            for name in page["TableNames"]
        ]
        topic_arns = [
            topic["TopicArn"]
            for page in sns.get_paginator("list_topics").paginate()
            for topic in page["Topics"]
        ]
        return LocalSetup(
            tables={
                name: dynamodb.describe_table(TableName=name)["Table"] for name in names
            },
            items={name: scan_table(dynamodb, name) for name in names},
            topics=[arn.rpartition(":")[2] for arn in topic_arns],
            env_map={
                variable: value
                for variable, value in os.environ.items()
                if value in names or value in topic_arns
            },
        )
