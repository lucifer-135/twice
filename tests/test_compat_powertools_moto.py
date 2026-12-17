"""TwiceBench runs Powertools handlers on moto, so the two must work together."""

from types import SimpleNamespace

import boto3
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)
from moto import mock_aws


@mock_aws
def test_powertools_idempotency_runs_once_on_moto():
    boto3.client("dynamodb").create_table(
        TableName="IdempotencyTable",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    config = IdempotencyConfig(
        event_key_jmespath="order_id",
        # Without a context Powertools warns that it cannot set the in-progress expiry.
        lambda_context=SimpleNamespace(get_remaining_time_in_millis=lambda: 10_000),
    )
    processed_orders = []

    @idempotent_function(
        data_keyword_argument="record",
        persistence_store=DynamoDBPersistenceLayer(table_name="IdempotencyTable"),
        config=config,
    )
    def process(record):
        processed_orders.append(record["order_id"])
        return {"run": len(processed_orders)}

    first_result = process(record={"order_id": "o-1"})
    second_result = process(record={"order_id": "o-1"})

    assert processed_orders == ["o-1"]
    assert first_result == second_result == {"run": 1}
