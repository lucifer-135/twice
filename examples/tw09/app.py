"""Example for `twice config`: a record that expires before SQS stops redelivering."""

import json
import os

from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)

persistence = DynamoDBPersistenceLayer(table_name=os.environ["IDEMPOTENCY_TABLE"])
config = IdempotencyConfig(
    event_key_jmespath="request_id",
    expires_after_seconds=30,
)


@idempotent_function(
    data_keyword_argument="request", persistence_store=persistence, config=config
)
def take_blankets(request):
    print(f"taking {request['quantity']} blankets from {request['depot_id']}")


def handler(event, context):
    config.register_lambda_context(context)
    for record in event["Records"]:
        take_blankets(request=json.loads(record["body"]))
