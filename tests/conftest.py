import os
import sys
from pathlib import Path

import pytest
from moto import mock_aws

from twice.config import HandlerConfig
from twice.loader import load_handler

BENCH = Path(__file__).parent.parent / "bench"
REQUEST = '{"request_id": "r-1001", "depot_id": "d-1", "quantity": 40}'

CREATE_LOG_TABLE = """
import boto3

def create_resources():
    boto3.client("dynamodb").create_table(
        TableName="Log",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
"""


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    """Keep every test away from the developer's real AWS account."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    # boto3 fails on a profile that is not configured, even when keys are set.
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def restore_process():
    """Undo what loading a handler changes: variables, import path and modules."""
    environment, path, modules = dict(os.environ), list(sys.path), dict(sys.modules)
    yield
    os.environ.clear()
    os.environ.update(environment)
    sys.path[:] = path
    sys.modules.clear()
    sys.modules.update(modules)


@pytest.fixture
def depot(restore_process):
    """Moto with the bench depot: two depots of 80 blankets each."""
    with mock_aws():
        load_handler(BENCH / "setup_depot.py", "create_resources", fresh=True)()
        yield


@pytest.fixture
def load_bench_handler(depot):
    def load(name):
        return load_handler(
            BENCH / "handlers" / f"{name}.py", "handler", fresh=True, project_root=BENCH
        )

    return load


@pytest.fixture
def project(tmp_path, restore_process):
    """Build the config of a handler whose source is given as text."""

    def write(source, **settings):
        (tmp_path / "app.py").write_text(source, encoding="utf-8")
        (tmp_path / "setup_aws.py").write_text(CREATE_LOG_TABLE, encoding="utf-8")
        defaults = {"setup_file": tmp_path / "setup_aws.py", "bodies": [REQUEST]}
        return HandlerConfig(
            name="app",
            entry_file=tmp_path / "app.py",
            entry_function="handler",
            setup_function="create_resources",
            root=tmp_path,
            **(defaults | settings),
        )

    return write


@pytest.fixture
def bench_config(restore_process):
    def build(name):
        return HandlerConfig(
            name=name,
            entry_file=BENCH / "handlers" / f"{name}.py",
            entry_function="handler",
            setup_file=BENCH / "setup_depot.py",
            setup_function="create_resources",
            bodies=[REQUEST],
            root=BENCH,
        )

    return build


@pytest.fixture
def blanket_dispatch(bench_config):
    return bench_config("tw01_blanket_dispatch")
