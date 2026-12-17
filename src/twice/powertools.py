"""Reads a handler's Powertools idempotency settings from its source code."""

import ast
from dataclasses import dataclass
from pathlib import Path

IDEMPOTENCY_MODULE = "aws_lambda_powertools.utilities.idempotency"
DEFAULT_EXPIRES_AFTER_SECONDS = 3600


@dataclass(frozen=True)
class PowertoolsSettings:
    """A value is None when the source does not give it as a plain constant."""

    uses_idempotency: bool
    expires_after_seconds: int | None
    event_key_jmespath: str | None
    registers_context: bool


def read_powertools_settings(handler_file: Path) -> PowertoolsSettings:
    tree = ast.parse(handler_file.read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    config = next(
        (call for call in calls if _called_name(call) == "IdempotencyConfig"), None
    )
    values = {}
    if config:
        values = {"expires_after_seconds": DEFAULT_EXPIRES_AFTER_SECONDS}
        values |= {keyword.arg: _constant(keyword.value) for keyword in config.keywords}
    return PowertoolsSettings(
        uses_idempotency=any(_imports_idempotency(node) for node in ast.walk(tree)),
        expires_after_seconds=values.get("expires_after_seconds"),
        event_key_jmespath=values.get("event_key_jmespath"),
        registers_context=any(
            _called_name(call) == "register_lambda_context" for call in calls
        ),
    )


def _called_name(call: ast.Call) -> str | None:
    """Return the last part of the called name: "c" for both c() and a.b.c()."""
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else None


def _constant(node: ast.expr) -> object:
    return node.value if isinstance(node, ast.Constant) else None


def _imports_idempotency(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif isinstance(node, ast.ImportFrom):
        names = [f"{node.module}.{alias.name}" for alias in node.names]
    else:
        return False
    return any(name.startswith(IDEMPOTENCY_MODULE) for name in names)
