"""Dies on the first delivery of a message and survives the second one."""

import json
import os


def handler(event, context):
    for record in event["Records"]:
        receive_count = record["attributes"]["ApproximateReceiveCount"]
        line = {"messageId": record["messageId"], "receiveCount": int(receive_count)}
        print(json.dumps(line), flush=True)
        if receive_count == "1":
            os._exit(1)
