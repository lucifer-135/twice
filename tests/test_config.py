import json

import pytest

from twice.config import ConfigError, load_config

REQUIRED_KEYS = """
entry = "src/app.py:handler"
setup = "tests/setup_aws.py:create_resources"
messages = "messages.json"
"""


@pytest.fixture
def write_config(tmp_path):
    """Write a twice.toml with one handler, `orders`, and its sample messages."""

    def write(handler_table=REQUIRED_KEYS, extra_tables="", messages=("one",)):
        (tmp_path / "messages.json").write_text(
            json.dumps(messages, ensure_ascii=False), encoding="utf-8"
        )
        config_path = tmp_path / "twice.toml"
        config_path.write_text(
            f"[handler.orders]\n{handler_table}\n{extra_tables}", encoding="utf-8"
        )
        return config_path

    return write


def test_load_config_reads_handler_and_defaults(write_config, tmp_path):
    config = load_config(write_config())

    orders = config.handlers["orders"]
    assert config.root == orders.project_root == tmp_path
    assert orders.name == "orders"
    assert orders.entry_file == tmp_path / "src" / "app.py"
    assert orders.entry_function == "handler"
    assert orders.setup_file == tmp_path / "tests" / "setup_aws.py"
    assert orders.setup_function == "create_resources"
    assert orders.batch_size == 1
    assert orders.report_batch_item_failures is False
    assert orders.max_receive_count == 3
    assert orders.visibility_timeout_seconds == 30
    assert orders.function_timeout_seconds == 10
    assert orders.max_interleavings == 500
    assert orders.python_env is None


def test_load_config_reads_settings_phrases_and_contracts(write_config):
    config = load_config(
        write_config(
            REQUIRED_KEYS + 'max_receive_count = 5\nmarkers = ["dynamodb:Requests"]',
            '[handler.orders.phrases]\n"dynamodb:Stock" = "{delta} blankets taken out"\n'
            '[contracts]\n"dynamodb:AuditLog" = "must-happen"',
        )
    )

    orders = config.handlers["orders"]
    assert orders.max_receive_count == 5
    assert orders.markers == ["dynamodb:Requests"]
    assert orders.phrases == {"dynamodb:Stock": "{delta} blankets taken out"}
    assert config.contracts == {"dynamodb:AuditLog": "must-happen"}


def test_load_config_rejects_function_timeout_above_visibility(write_config):
    path = write_config(
        REQUIRED_KEYS + "function_timeout_seconds = 40\nvisibility_timeout_seconds = 30"
    )

    with pytest.raises(
        ConfigError,
        match="function_timeout_seconds must not exceed visibility_timeout_seconds",
    ):
        load_config(path)


def test_load_config_rejects_batch_larger_than_messages(write_config):
    path = write_config(REQUIRED_KEYS + "batch_size = 2")

    with pytest.raises(
        ConfigError, match=r"batch_size \(2\) exceeds the 1 sample message"
    ):
        load_config(path)


def test_load_config_rejects_negative_max_interleavings(write_config):
    path = write_config(REQUIRED_KEYS + "max_interleavings = -1")

    with pytest.raises(ConfigError, match="max_interleavings must be 0 or more"):
        load_config(path)


def test_load_config_names_missing_key(write_config):
    path = write_config('entry = "src/app.py:handler"\nmessages = "messages.json"')

    with pytest.raises(ConfigError, match=r"handler\.orders.*setup"):
        load_config(path)


def test_load_config_names_unknown_key(write_config):
    path = write_config(REQUIRED_KEYS + "batchsize = 2")

    with pytest.raises(ConfigError, match=r"handler\.orders.*batchsize"):
        load_config(path)


def test_load_config_rejects_entry_without_function(write_config):
    path = write_config(REQUIRED_KEYS.replace("app.py:handler", "app.py"))

    with pytest.raises(ConfigError, match=r"handler\.orders.*entry.*file\.py:function"):
        load_config(path)


def test_load_config_rejects_messages_that_are_not_a_list(write_config):
    path = write_config(messages={"request_id": "r-1001"})

    with pytest.raises(ConfigError, match=r"messages\.json.*list"):
        load_config(path)


def test_message_bodies_keep_strings_and_encode_objects(write_config):
    path = write_config(messages=[{"request_id": "r-1001"}, "plain text"])

    assert load_config(path).handlers["orders"].bodies == [
        '{"request_id": "r-1001"}',
        "plain text",
    ]


def test_message_bodies_are_read_as_utf8(write_config):
    path = write_config(messages=["₹499"])

    assert load_config(path).handlers["orders"].bodies == ["₹499"]


def test_load_config_rejects_unknown_contract(write_config):
    path = write_config(
        extra_tables='[contracts]\n"dynamodb:AuditLog" = "must-hapen"'
    )

    with pytest.raises(
        ConfigError,
        match="dynamodb:AuditLog.*must-hapen.*exactly-once, must-happen, may-duplicate",
    ):
        load_config(path)


def test_load_config_rejects_a_handler_name_that_is_no_file_name(write_config):
    """Reports are named after the handler, so "../x" would leave their folder."""
    path = write_config()
    path.write_text(
        path.read_text(encoding="utf-8").replace("handler.orders", 'handler."../x"'),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="letters, digits, _ and -"):
        load_config(path)


def test_handler_outside_the_folder_of_the_config_is_refused(write_config):
    """Its helper modules would not count as project code and would stay loaded."""
    path = write_config(REQUIRED_KEYS.replace("src/app.py", "../src/app.py"))

    with pytest.raises(ConfigError, match="move twice.toml to a folder above"):
        load_config(path)
