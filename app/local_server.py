"""Runs the blanket app on this computer, with a simulated AWS account.

    uv run python app/local_server.py

The page, the API and the message handler are the ones that run on AWS. Nothing
leaves the computer, and everything is forgotten when the server stops.
"""

import json
import os
import re
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boto3
from moto import mock_aws

from twice.loader import load_handler

APP = Path(__file__).parent
PORT = 8787


class AppServer(SimpleHTTPRequestHandler):
    """Serves the page, and passes /api/ on as API Gateway does."""

    api = None
    routes = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=APP / "web", **kwargs)

    def do_GET(self):
        if self.path.startswith("/api/"):
            self.call_api()
        else:
            super().do_GET()

    def do_POST(self):
        self.call_api()

    def call_api(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        for pattern, route in self.routes.items():
            match = pattern.fullmatch(f"{self.command} {self.path}")
            if match:
                event = {
                    "routeKey": route,
                    "pathParameters": match.groupdict(),
                    "body": body or None,
                }
                return self.answer(type(self).api(event, None))
        return self.answer({"statusCode": 404, "headers": {}, "body": "{}"})

    def answer(self, response):
        body = response["body"].encode()
        self.send_response(response["statusCode"])
        for name, value in response["headers"].items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Keep the terminal quiet, because the page asks every few seconds."""


def work_off_queue(handler):
    """Give each message to the handler, as the SQS trigger of Lambda does."""
    sqs = boto3.client("sqs")
    queue = os.environ["QUEUE_URL"]
    while True:
        answer = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=1)
        for message in answer.get("Messages", []):
            record = {"messageId": message["MessageId"], "body": message["Body"]}
            try:
                handler({"Records": [record]}, None)
            except Exception as error:
                # Lambda would leave the message in the queue as well.
                print(f"{type(error).__name__}: {error}")
                continue
            sqs.delete_message(QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"])
        time.sleep(0.3)


def main():
    # Made-up values, so that boto3 never looks for real credentials.
    os.environ |= {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "ap-south-1",
    }
    os.environ.pop("AWS_PROFILE", None)
    with mock_aws():
        load_handler(APP / "setup.py", "create_tables", fresh=True)()
        queue = boto3.client("sqs").create_queue(QueueName="claims")
        os.environ["QUEUE_URL"] = queue["QueueUrl"]
        load = {"fresh": True, "project_root": APP}
        api = load_handler(APP / "api/handler.py", "handler", **load)
        AppServer.api = staticmethod(api)
        AppServer.routes = {
            re.compile(re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", route)): route
            for route in api.__globals__["ROUTES"]
        }
        worker = load_handler(APP / "worker/claims.py", "handler", **load)
        threading.Thread(target=work_off_queue, args=[worker], daemon=True).start()
        print(f"Blanket app: http://127.0.0.1:{PORT}")
        ThreadingHTTPServer(("127.0.0.1", PORT), AppServer).serve_forever()


if __name__ == "__main__":
    main()
