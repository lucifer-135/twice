"""Says how often each effect may happen."""

from collections.abc import Set
from fnmatch import fnmatchcase

from twice.config import Contract
from twice.effects import EffectClass, resource_of
from twice.recorder import CallRecord
from twice.runner import RunResult


def contract_for(
    resource: str,
    effect: EffectClass,
    overrides: dict[str, str],
    idempotency_tables: Set[str] = frozenset(),
) -> Contract:
    """Return the developer's contract for a resource, or else the default.

    When several patterns match, the longest one wins, because it says the most.
    """
    matching = [pattern for pattern in overrides if fnmatchcase(resource, pattern)]
    if matching:
        return Contract(overrides[max(matching, key=len)])
    if effect is EffectClass.OBSERVABILITY or resource in idempotency_tables:
        return Contract.MAY_DUPLICATE
    return Contract.EXACTLY_ONCE


def detect_idempotency_tables(run: RunResult) -> set[str]:
    """Find the tables in which Powertools keeps its own idempotency records."""
    return {
        resource_of(call)
        for call in run.calls
        if call.service == "dynamodb"
        and call.via_powertools
        and {"status", "expiration"} <= _attributes_set_by(call)
    }


def _attributes_set_by(call: CallRecord) -> set[str]:
    if call.operation == "PutItem":
        return set(call.params["Item"])
    if call.operation == "UpdateItem":
        return set(call.params.get("ExpressionAttributeNames", {}).values())
    return set()
