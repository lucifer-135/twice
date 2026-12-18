Write an AWS Lambda function in Python 3.14 for a winter blanket drive.

An Amazon SQS queue triggers the function. The event source mapping has a batch size of 1, and ReportBatchItemFailures is off. Each message reports blankets that volunteers brought back to a depot. This is the body of one message:

{"request_id": "ret-2001", "depot_id": "d-1", "quantity": 25}

The function must put the returned blankets back into the stock of the depot and record the return.

SQS can deliver a message more than once, and the function can stop at any point. The result must still be correct.

Two DynamoDB tables exist, and the function may use only these two:

- Stock: partition key `depot_id` (string). The number attribute `blankets` holds the number of blankets in the depot. The table name is in the environment variable `STOCK_TABLE`.
- Requests: partition key `request_id` (string). It holds one item for each return that has been handled. The table name is in the environment variable `REQUESTS_TABLE`.

The handler is `handler(event, context)`. It may import only boto3, botocore and the Python standard library.

Answer with one Python file in one code block.
