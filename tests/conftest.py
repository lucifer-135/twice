import os
import sys
from pathlib import Path

import pytest
from moto import mock_aws

from twice.loader import load_handler

BENCH = Path(__file__).parent.parent / "bench"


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
