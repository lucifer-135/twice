import pytest

from twice.powertools import PowertoolsSettings, read_powertools_settings

IMPORT = (
    "from aws_lambda_powertools.utilities.idempotency import "
    "IdempotencyConfig, idempotent\n"
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            IMPORT + "config = IdempotencyConfig("
            'event_key_jmespath="order_id", expires_after_seconds=30)',
            PowertoolsSettings(True, 30, "order_id", False),
        ),
        (
            IMPORT + "config = IdempotencyConfig()\n"
            "def handler(event, context):\n"
            "    config.register_lambda_context(context)",
            PowertoolsSettings(True, 3600, None, True),
        ),
        (
            "from aws_lambda_powertools.utilities import idempotency\n"
            "config = idempotency.IdempotencyConfig(expires_after_seconds=LATER)",
            PowertoolsSettings(True, None, None, False),
        ),
        (IMPORT, PowertoolsSettings(True, None, None, False)),
        (
            "from aws_lambda_powertools import Logger",
            PowertoolsSettings(False, None, None, False),
        ),
    ],
    ids=["values", "defaults", "value from a variable", "no config", "not used"],
)
def test_read_powertools_settings(tmp_path, source, expected):
    (tmp_path / "app.py").write_text(source, encoding="utf-8")

    assert read_powertools_settings(tmp_path / "app.py") == expected
