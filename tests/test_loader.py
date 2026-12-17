import sys

import boto3
import pytest

from twice.config import ConfigError
from twice.loader import load_handler

COUNTING_HANDLER = """
COUNT = 0

def handler(event, context):
    global COUNT
    COUNT += 1
    return COUNT
"""

HANDLER_WITH_SEEN_SET = """
from {module} import SEEN

def handler(event, context):
    SEEN.add(event["messageId"])
    return len(SEEN)
"""


@pytest.fixture
def write(tmp_path, restore_process):
    def write_file(relative_path, source):
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    return write_file


def test_warm_load_keeps_module_state(write):
    entry = write("app.py", COUNTING_HANDLER)
    load_handler(entry, "handler", fresh=True)

    results = [load_handler(entry, "handler", fresh=False)({}, None) for _ in range(2)]

    assert results == [1, 2]


def test_warm_load_without_an_earlier_load_imports_the_handler(write):
    entry = write("app.py", COUNTING_HANDLER)

    assert load_handler(entry, "handler", fresh=False)({}, None) == 1


def test_fresh_load_resets_module_state(write):
    entry = write("app.py", COUNTING_HANDLER)

    results = [load_handler(entry, "handler", fresh=True)({}, None) for _ in range(2)]

    assert results == [1, 1]


def test_two_instances_are_isolated(write):
    entry = write("app.py", COUNTING_HANDLER)
    first = load_handler(entry, "handler", fresh=True, instance="i1")
    second = load_handler(entry, "handler", fresh=True, instance="i2")

    first({}, None)

    assert first.__globals__ is not second.__globals__
    assert load_handler(entry, "handler", fresh=False, instance="i1") is first
    assert second({}, None) == 1


@pytest.mark.parametrize(
    ("helper_file", "module"),
    [("helper.py", "helper"), ("services/ledger.py", "services.ledger")],
)
def test_fresh_load_reimports_helper_module(write, helper_file, module):
    write(helper_file, "SEEN = set()\n")
    entry = write("app.py", HANDLER_WITH_SEEN_SET.format(module=module))

    fresh_results = [
        load_handler(entry, "handler", fresh=True)({"messageId": message_id}, None)
        for message_id in ("m1", "m2")
    ]
    warm = load_handler(entry, "handler", fresh=True)
    warm_results = [warm({"messageId": message_id}, None) for message_id in ("m1", "m2")]

    assert fresh_results == [1, 1]
    assert warm_results == [1, 2]


def test_fresh_load_reimports_module_of_a_folder_without_init(write):
    """`from services import ledger` finds an old copy through the cached folder."""
    write("services/ledger.py", "SEEN = set()\n")
    entry = write(
        "app.py",
        HANDLER_WITH_SEEN_SET.format(module="services").replace(
            "import SEEN", "import ledger\nSEEN = ledger.SEEN"
        ),
    )

    results = [
        load_handler(entry, "handler", fresh=True)({"messageId": message_id}, None)
        for message_id in ("m1", "m2")
    ]

    assert results == [1, 1]


def test_instances_get_separate_helper_modules(write):
    write("helper.py", "")
    entry = write("app.py", "import helper\ndef handler(event, context): pass\n")

    first = load_handler(entry, "handler", fresh=True, instance="i1")
    second = load_handler(entry, "handler", fresh=True, instance="i2")

    assert first.__globals__["helper"] is not second.__globals__["helper"]


def test_fresh_load_keeps_modules_loaded_before_first_load(write, tmp_path):
    write("shared_settings.py", "")
    sys.path.insert(0, str(tmp_path))
    import shared_settings

    entry = write(
        "app.py",
        "import boto3, shared_settings\ndef handler(event, context): pass\n",
    )
    for _ in range(2):
        handler = load_handler(entry, "handler", fresh=True)

        assert handler.__globals__["boto3"] is boto3
        assert handler.__globals__["shared_settings"] is shared_settings


def test_same_named_helpers_in_two_folders_are_not_mixed_up(write):
    source = "import helper\ndef handler(event, context): return helper.NAME\n"
    write("orders/helper.py", "NAME = 'orders'\n")
    write("refunds/helper.py", "NAME = 'refunds'\n")
    orders = write("orders/app.py", source)
    refunds = write("refunds/app.py", source)

    results = [
        load_handler(entry, "handler", fresh=True)({}, None)
        for entry in (orders, refunds, orders)
    ]

    assert results == ["orders", "refunds", "orders"]


def test_handler_reads_env_at_import(write, monkeypatch):
    monkeypatch.setenv("TABLE_NAME", "Stock")
    entry = write(
        "app.py",
        "import os\nTABLE = os.environ['TABLE_NAME']\n"
        "def handler(event, context): return TABLE\n",
    )

    assert load_handler(entry, "handler", fresh=True)({}, None) == "Stock"


def test_missing_function_is_a_config_error(write):
    entry = write("app.py", COUNTING_HANDLER)

    with pytest.raises(ConfigError, match=r"app\.py has no function 'main'"):
        load_handler(entry, "main", fresh=True)


def test_module_keeps_its_name_in_a_new_environment(tmp_path, restore_process):
    """Powertools puts the name of the module into the key of each request."""
    (tmp_path / "app.py").write_text(
        "def handler(event, context): return __name__", encoding="utf-8"
    )

    names = [
        load_handler(tmp_path / "app.py", "handler", fresh=True, instance=name)({}, None)
        for name in ("i1", "i2")
    ]

    assert names[0] == names[1]
