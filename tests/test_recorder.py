import importlib.util
import inspect
import threading
from types import SimpleNamespace

import boto3
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from moto import mock_aws

from twice.faults import Fault, FaultKind, TwiceCrash
from twice.recorder import Recorder, set_current_invocation

PUT_ONE_ITEM = """
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
"""

PUT_THREE_ITEMS = """
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    for key in "abc":
        client.put_item(TableName="Stock", Item={"id": {"S": key}})
"""

ADD_WITH_RETRY_ON_THROTTLING = """
import boto3
from botocore.exceptions import ClientError

def handler(event, context):
    client = boto3.client("dynamodb")
    for attempt in range(2):
        try:
            client.update_item(
                TableName="Stock",
                Key={"id": {"S": "a"}},
                UpdateExpression="ADD taken :n",
                ExpressionAttributeValues={":n": {"N": "40"}},
            )
            return
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code != "ProvisionedThroughputExceededException":
                raise
"""


@pytest.fixture
def stock():
    """Moto with a Stock table, read through a client the recorder never sees."""
    with mock_aws():
        client = boto3.client("dynamodb")
        client.create_table(
            TableName="Stock",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        def items():
            return {
                item["id"]["S"]: item for item in client.scan(TableName="Stock")["Items"]
            }

        yield items


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Write handler files into a project folder and run them under a Recorder."""
    root = tmp_path / "project"
    root.mkdir()

    def write(source, name="app.py", folder=root):
        path = folder / name
        path.write_text(source, encoding="utf-8")
        return path

    def load(source):
        path = write(source)
        spec = importlib.util.spec_from_file_location("app_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.handler

    def run(source, *faults, **options):
        handler = load(source)
        raised = None
        with Recorder(root, handler, list(faults), **options) as recorder:
            set_current_invocation("i1")
            try:
                handler({}, None)
            except BaseException as error:
                raised = error
        return recorder, raised

    return SimpleNamespace(root=root, write=write, load=load, run=run)


def fault(kind, call=1, **options):
    return Fault(kind, invocation="i1", call=call, **options)


def line_of(source, text):
    return next(
        number
        for number, line in enumerate(source.splitlines(), start=1)
        if text in line
    )


def test_records_call_made_with_client_created_in_function(stock, project):
    recorder, _ = project.run(PUT_ONE_ITEM)

    [call] = recorder.calls
    assert (call.invocation, call.index) == ("i1", 1)
    assert (call.service, call.operation) == ("dynamodb", "PutItem")
    assert call.params == {"TableName": "Stock", "Item": {"id": {"S": "a"}}}
    assert call.file.endswith("app.py")
    assert call.line == line_of(PUT_ONE_ITEM, "put_item")
    assert call.applied is True
    assert call.error is None
    assert call.via_powertools is False


def test_records_call_made_with_module_level_client(stock, project):
    source = """
import boto3
client = boto3.client("dynamodb")

def handler(event, context):
    client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
"""
    recorder, _ = project.run(source)

    [call] = recorder.calls
    assert (call.service, call.operation) == ("dynamodb", "PutItem")
    assert call.line == line_of(source, "put_item")


def test_records_failed_call_with_its_error_code(stock, project):
    recorder, raised = project.run(PUT_ONE_ITEM.replace('"Stock"', '"Missing"'))

    [call] = recorder.calls
    assert isinstance(raised, ClientError)
    assert call.applied is False
    assert call.error == "ResourceNotFoundException"


def test_observer_sees_each_applied_call_and_is_not_recorded(stock, project):
    stored_after = []

    def look(call):
        items = boto3.client("dynamodb").scan(TableName="Stock")["Items"]
        stored_after.append((call.index, len(items)))

    recorder, raised = project.run(
        PUT_THREE_ITEMS,
        fault(FaultKind.CRASH_AFTER, call=2),
        on_applied=look,
    )

    assert isinstance(raised, TwiceCrash)
    assert stored_after == [(1, 1), (2, 2)]
    assert [call.operation for call in recorder.calls] == ["PutItem"] * 2


@pytest.mark.parametrize("kind", [FaultKind.CRASH_BEFORE, FaultKind.ERROR])
def test_observer_is_not_called_for_a_call_without_effect(stock, project, kind):
    seen = []

    project.run(PUT_ONE_ITEM, fault(kind), on_applied=seen.append)

    assert seen == []


def test_original_method_is_restored_on_exit(stock, project):
    original = BaseClient._make_api_call

    project.run(PUT_ONE_ITEM, fault(FaultKind.CRASH_AFTER))

    assert BaseClient._make_api_call is original


def test_crash_after_applies_then_raises(stock, project):
    source = """
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    try:
        client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
    except Exception:
        pass
"""
    recorder, raised = project.run(source, fault(FaultKind.CRASH_AFTER))

    assert isinstance(raised, TwiceCrash)
    assert recorder.calls[0].applied is True
    assert "a" in stock()


def test_crash_before_does_not_apply(stock, project):
    recorder, raised = project.run(PUT_ONE_ITEM, fault(FaultKind.CRASH_BEFORE))

    assert isinstance(raised, TwiceCrash)
    assert recorder.calls[0].applied is False
    assert stock() == {}


def test_error_raises_client_error_without_apply(stock, project):
    recorder, raised = project.run(PUT_ONE_ITEM, fault(FaultKind.ERROR))

    assert isinstance(raised, ClientError)
    assert raised.response["Error"]["Code"] == "ProvisionedThroughputExceededException"
    # Handlers may catch client.exceptions.<name>, so the modelled class matters.
    assert type(raised).__name__ == "ProvisionedThroughputExceededException"
    assert recorder.calls[0].error == "ProvisionedThroughputExceededException"
    assert stock() == {}


def test_error_after_apply_applies_and_raises(stock, project):
    recorder, raised = project.run(PUT_ONE_ITEM, fault(FaultKind.ERROR_AFTER_APPLY))

    assert isinstance(raised, ClientError)
    assert raised.response["Error"]["Code"] == "InternalServerError"
    assert raised.response["ResponseMetadata"]["HTTPStatusCode"] == 500
    assert recorder.calls[0].applied is True
    assert recorder.calls[0].error == "InternalServerError"
    assert "a" in stock()


@pytest.mark.parametrize("kind", [FaultKind.ERROR, FaultKind.ERROR_AFTER_APPLY])
def test_other_services_fail_as_unavailable(stock, project, kind):
    source = """
import boto3

def handler(event, context):
    boto3.client("sns").create_topic(Name="drive-events")
"""
    recorder, raised = project.run(source, fault(kind))

    assert raised.response["Error"]["Code"] == "ServiceUnavailable"
    assert recorder.calls[0].applied is (kind is FaultKind.ERROR_AFTER_APPLY)


@pytest.mark.parametrize("kind", [FaultKind.ERROR, FaultKind.ERROR_AFTER_APPLY])
def test_retry_after_throttling_is_not_a_duplicate(stock, project, kind):
    project.run(ADD_WITH_RETRY_ON_THROTTLING, fault(kind))

    assert stock()["a"]["taken"] == {"N": "40"}


def test_calls_from_worker_thread_are_recorded(stock, project):
    source = """
from concurrent.futures import ThreadPoolExecutor
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    with ThreadPoolExecutor() as pool:
        item = {"id": {"S": "a"}}
        pool.submit(client.put_item, TableName="Stock", Item=item).result()
"""
    recorder, raised = project.run(source, fault(FaultKind.CRASH_AFTER))

    assert isinstance(raised, TwiceCrash)
    assert [call.invocation for call in recorder.calls] == ["i1"]
    assert "a" in stock()


def test_upload_with_a_body_that_cannot_be_copied_is_recorded(stock, project):
    source = """
import boto3

def handler(event, context):
    boto3.client("s3").upload_file(__file__, "receipts", "app.py")
"""
    boto3.client("s3").create_bucket(
        Bucket="receipts",
        CreateBucketConfiguration={"LocationConstraint": "ap-south-1"},
    )
    recorder, raised = project.run(source)

    assert raised is None
    [call] = recorder.calls
    assert (call.service, call.operation) == ("s3", "PutObject")
    assert call.params["Key"] == "app.py"


def test_call_from_thread_without_invocation_is_refused(stock, project):
    handler = project.load(PUT_ONE_ITEM)
    errors = []

    def call_without_invocation():
        try:
            handler({}, None)
        except RuntimeError as error:
            errors.append(str(error))

    with Recorder(project.root, handler, []) as recorder:
        set_current_invocation("i1", shared=False)
        thread = threading.Thread(target=call_without_invocation)
        thread.start()
        thread.join()
        handler({}, None)

    assert errors == ["call from an unknown thread"]
    assert recorder.unmodeled == ["call from an unknown thread"]
    assert [call.invocation for call in recorder.calls] == ["i1"]


TRANSACTION = """
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    put = {"Put": {"TableName": "Stock", "Item": {"id": {"S": "a"}}}}
    client.transact_write_items(TransactItems=[put])
"""


def test_own_request_token_is_unmodeled(stock, project):
    own_token = TRANSACTION.replace("[put]", '[put], ClientRequestToken="r-1001"')

    with_token, _ = project.run(own_token)
    without_token, _ = project.run(TRANSACTION)

    [reason] = with_token.unmodeled
    assert "ClientRequestToken" in reason
    assert without_token.unmodeled == []
    assert "ClientRequestToken" not in without_token.calls[0].params


def test_unprocessed_batch_items_are_kept(stock, project, monkeypatch):
    """DynamoDB may refuse part of a batch without an error, unlike moto."""
    original = BaseClient._make_api_call

    def refuse_second_item(client, operation, params):
        refused = {"PutRequest": {"Item": {"id": {"S": "b"}}}}
        response = original(client, operation, params)
        return response | {"UnprocessedItems": {"Stock": [refused]}}

    monkeypatch.setattr(BaseClient, "_make_api_call", refuse_second_item)
    recorder, _ = project.run("""
import boto3

def handler(event, context):
    puts = [{"PutRequest": {"Item": {"id": {"S": key}}}} for key in "ab"]
    response = boto3.client("dynamodb").batch_write_item(RequestItems={"Stock": puts})
    response["UnprocessedItems"].clear()
""")

    assert recorder.calls[0].unprocessed_items == {
        "Stock": [{"PutRequest": {"Item": {"id": {"S": "b"}}}}]
    }


def test_crash_flag_set_when_handler_swallows_it(stock, project):
    source = """
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    try:
        client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
    except:
        pass
"""
    recorder, raised = project.run(source, fault(FaultKind.CRASH_AFTER))

    assert raised is None
    assert recorder.crash_fired["i1"] is True


def test_make_api_call_signature_guard():
    """Twice replaces this private botocore method, so a change must be noticed."""
    parameters = inspect.signature(BaseClient._make_api_call).parameters

    assert list(parameters) == ["self", "operation_name", "api_params"]


def test_timeout_after_runs_one_more_call_then_crashes(stock, project):
    deadlines = []

    recorder, raised = project.run(
        PUT_THREE_ITEMS, fault(FaultKind.TIMEOUT_AFTER), on_deadline=deadlines.append
    )

    assert isinstance(raised, TwiceCrash)
    assert deadlines == ["i1"]
    assert sorted(stock()) == ["a", "b"]
    assert [call.applied for call in recorder.calls] == [True, True]


def test_pause_after_waits_once_the_call_is_applied(stock, project, monkeypatch):
    pauses = []
    monkeypatch.setattr(
        "twice.recorder.time.sleep", lambda seconds: pauses.append((seconds, *stock()))
    )

    _, raised = project.run(PUT_ONE_ITEM, fault(FaultKind.PAUSE_AFTER, pause_ms=1500))

    assert raised is None
    assert pauses == [(1.5, "a")]


def test_no_cleanup_call_after_crash(stock, project):
    source = """
import boto3

def handler(event, context):
    client = boto3.client("dynamodb")
    try:
        client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
    finally:
        client.put_item(TableName="Stock", Item={"id": {"S": "cleanup"}})
"""
    recorder, raised = project.run(source, fault(FaultKind.CRASH_AFTER))

    assert isinstance(raised, TwiceCrash)
    assert list(stock()) == ["a"]
    assert len(recorder.calls) == 1


def test_fault_fires_only_for_its_own_call(stock, project):
    _, raised = project.run(PUT_THREE_ITEMS, fault(FaultKind.CRASH_BEFORE, call=3))

    assert isinstance(raised, TwiceCrash)
    assert sorted(stock()) == ["a", "b"]


def test_call_in_helper_module_attributed_to_helper_line(stock, project, monkeypatch):
    helper = """
import boto3

def save():
    client = boto3.client("dynamodb")
    client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
"""
    project.write(helper, "twice_test_helper.py")
    monkeypatch.syspath_prepend(project.root)

    recorder, _ = project.run("""
import twice_test_helper

def handler(event, context):
    twice_test_helper.save()
""")

    [call] = recorder.calls
    assert call.file.endswith("twice_test_helper.py")
    assert call.line == line_of(helper, "put_item")


def test_call_in_installed_library_attributed_to_handler_line(
    stock, project, monkeypatch
):
    library_folder = project.root / ".venv" / "lib"
    library_folder.mkdir(parents=True)
    project.write(
        """
import boto3

def save():
    client = boto3.client("dynamodb")
    client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
""",
        "twice_test_library.py",
        folder=library_folder,
    )
    monkeypatch.syspath_prepend(library_folder)
    source = """
import twice_test_library

def handler(event, context):
    twice_test_library.save()
"""
    recorder, _ = project.run(source)

    [call] = recorder.calls
    assert call.file.endswith("app.py")
    assert call.line == line_of(source, "twice_test_library.save")


def test_call_outside_project_falls_back_to_entry_definition(
    stock, project, tmp_path, monkeypatch
):
    project.write(
        """
import functools
import boto3

def save_first(function):
    @functools.wraps(function)
    def wrapper(event, context):
        client = boto3.client("dynamodb")
        client.put_item(TableName="Stock", Item={"id": {"S": "a"}})
        return function(event, context)
    return wrapper
""",
        "twice_test_decorator.py",
        folder=tmp_path,
    )
    monkeypatch.syspath_prepend(tmp_path)
    source = """
from twice_test_decorator import save_first

@save_first
def handler(event, context):
    pass
"""
    recorder, _ = project.run(source)

    [call] = recorder.calls
    assert call.file.endswith("app.py")
    assert call.line == line_of(source, "def handler")


def test_only_calls_made_by_powertools_itself_are_marked(stock, project):
    source = """
from types import SimpleNamespace
import boto3
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer, IdempotencyConfig, idempotent_function,
)

store = DynamoDBPersistenceLayer(table_name="Stock")
context = SimpleNamespace(get_remaining_time_in_millis=lambda: 10_000)
config = IdempotencyConfig(lambda_context=context)

@idempotent_function(
    data_keyword_argument="record", persistence_store=store, config=config
)
def process(record):
    client = boto3.client("dynamodb")
    client.put_item(TableName="Stock", Item={"id": {"S": "a"}})

def handler(event, context):
    process(record="r-1001")
"""
    recorder, _ = project.run(source)

    assert [(call.operation, call.via_powertools) for call in recorder.calls] == [
        ("PutItem", True),
        ("PutItem", False),
        ("UpdateItem", True),
    ]
