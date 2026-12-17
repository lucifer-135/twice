import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml
from moto import mock_aws
from runs import BENCH, REQUEST

from twice.config import HandlerConfig
from twice.loader import load_handler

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

FAKE_AWS = """
import json, os, sys
from pathlib import Path

folder = Path(__file__).parent
with (folder / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == os.environ["FAKE_AWS_FAILS_AT"]:
    sys.exit("denied")
if sys.argv[1] == "cloudformation":
    print((folder / "outputs.json").read_text())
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
    def build(name, **settings):
        return HandlerConfig(
            name=name,
            entry_file=BENCH / "handlers" / f"{name}.py",
            entry_function="handler",
            setup_file=BENCH / "setup_depot.py",
            setup_function="create_resources",
            root=BENCH,
            **({"bodies": [REQUEST]} | settings),
        )

    return build


@pytest.fixture
def blanket_dispatch(bench_config):
    return bench_config("tw01_blanket_dispatch")


class TemplateLoader(yaml.SafeLoader):
    """Read `!Sub text` as {"Sub": "text"}, because yaml does not know the tags."""


def read_tag(loader, name, node):
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    return {name: loader.construct_sequence(node, deep=True)}


TemplateLoader.add_multi_constructor("!", read_tag)


@pytest.fixture(scope="session")
def load_template():
    def load(path):
        return yaml.load(path.read_text(encoding="utf-8"), TemplateLoader)

    return load


@pytest.fixture
def run_with_fake_aws(tmp_path, monkeypatch):
    """Run a PowerShell script with a stand-in for `aws` and return its calls."""
    if shutil.which("powershell") is None:
        pytest.skip("the scripts need Windows PowerShell")
    fake = tmp_path / "fake-aws"
    fake.mkdir()
    (fake / "fake_aws.py").write_text(FAKE_AWS)
    (fake / "aws.cmd").write_text(f'@"{sys.executable}" "{fake / "fake_aws.py"}" %*\n')
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")

    def prepare(script, output_names):
        # The names come from the template, so a renamed output fails these tests.
        outputs = [
            {"OutputKey": name, "OutputValue": f"the-{name}"} for name in output_names
        ]
        (fake / "outputs.json").write_text(json.dumps(outputs))

        def run(*arguments, fails_at="nothing"):
            monkeypatch.setenv("FAKE_AWS_FAILS_AT", fails_at)
            command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
            result = subprocess.run(
                [*command, "-File", str(script), *map(str, arguments)],
                capture_output=True,
                text=True,
            )
            log = fake / "calls.jsonl"
            lines = log.read_text().splitlines() if log.exists() else []
            return result, [json.loads(line) for line in lines]

        return run

    return prepare
