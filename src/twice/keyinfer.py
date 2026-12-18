"""Guess which field of a message names the request, from what a clean run wrote.

A handler that keeps a message from running twice must key that check on something.
The SQS messageId changes when the sender sends the same request again, so the
right key is a field of the body. This module matches the values of the body with
the keys and conditions of the writes, and proposes a field only when one ranks
clearly above the others. The proposal is shown to the developer, never applied.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass

from twice.effects import plain_params
from twice.runner import RunResult

# Checked against the Powertools documentation for SQS record bodies.
POWERTOOLS_JMESPATH_TEMPLATE = "powertools_json(body).{path}"

CONDITION_OR_DEDUP_KEY = 3
ITEM_KEY = 2
PLAIN_ATTRIBUTE = 1
SHORT_STRING = 4
WRITE_OPERATIONS = {"PutItem", "UpdateItem", "DeleteItem", "TransactWriteItems"}
PLACEHOLDER = re.compile(r":[A-Za-z0-9_]+")
NOT_EXISTS = re.compile(r"attribute_not_exists\s*\(\s*([^\s)]+)\s*\)")


@dataclass(frozen=True)
class Candidate:
    path: str
    score: int
    evidence: list[str]


@dataclass(frozen=True)
class KeyInference:
    candidates: list[Candidate]
    chosen: str | None
    jmespath: str | None
    abstained_reason: str | None


@dataclass(frozen=True)
class _WrittenValue:
    value: object
    score: int
    where: str


def infer_business_key(clean: RunResult, bodies: list[str]) -> KeyInference:
    """Rank the fields of the first message body by how the handler used them."""
    leaves = _leaves(bodies[0]) if bodies else None
    if leaves is None:
        return _abstain([], "the message body is not a JSON object")
    written = list(_written_values(clean))
    candidates = []
    for path, value in leaves.items():
        if _carries_little_information(value, leaves):
            continue
        matches = [w for w in written if _same(w.value, value)]
        if matches:
            score = max(match.score for match in matches)
            evidence = list(dict.fromkeys(match.where for match in matches))
            candidates.append(Candidate(path, score, evidence))
    candidates.sort(key=lambda candidate: (-candidate.score, candidate.path))
    return _choose(candidates)


def _choose(candidates: list[Candidate]) -> KeyInference:
    if not candidates:
        return _abstain([], "no field of the body appears in a key or a condition")
    best = candidates[0]
    if best.score < CONDITION_OR_DEDUP_KEY:
        # An item key alone is weak: the key of a stock row is no request key, and
        # deduplicating on it would drop every other request for the same row.
        return _abstain(candidates, "no field of the body is used in a condition")
    tied = [c.path for c in candidates if c.score == best.score]
    if len(tied) > 1:
        return _abstain(candidates, f"{' and '.join(tied)} rank the same")
    jmespath = POWERTOOLS_JMESPATH_TEMPLATE.format(path=best.path)
    return KeyInference(candidates, best.path, jmespath, None)


def _abstain(candidates: list[Candidate], reason: str) -> KeyInference:
    return KeyInference(candidates, None, None, reason)


def _leaves(body: str) -> dict[str, object] | None:
    """Map the JSON path of each leaf of the body to its value."""
    try:
        document = json.loads(body)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    leaves: dict[str, object] = {}
    _collect(document, "", leaves)
    return leaves


def _collect(value: object, path: str, leaves: dict[str, object]) -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            _collect(item, f"{path}.{name}" if path else name, leaves)
    elif isinstance(value, list):
        for number, item in enumerate(value):
            _collect(item, f"{path}[{number}]", leaves)
    else:
        leaves[path] = value


def _carries_little_information(value: object, leaves: dict[str, object]) -> bool:
    """Booleans, 0, 1 and empty values match by chance; so do short strings that
    occur more than once in the body."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, int | float) and value in (0, 1):
        return True
    if isinstance(value, str) and len(value) < SHORT_STRING:
        same = Counter(v for v in leaves.values() if isinstance(v, str))
        return not value or same[value] > 1
    return False


def _same(written: object, value: object) -> bool:
    # True == 1 in Python, and a key must not match a flag.
    if isinstance(written, bool) or isinstance(value, bool):
        return False
    if isinstance(value, int | float) and isinstance(written, int | float):
        return written == value
    return type(written) is type(value) and written == value


def _written_values(clean: RunResult):
    """Yield every value that the writes of the clean run used as a key, in a
    condition or as an attribute, with its score."""
    key_names = _key_names(clean)
    for call in clean.calls:
        if call.service != "dynamodb" or call.operation not in WRITE_OPERATIONS:
            continue
        params = plain_params(call)
        if call.operation == "TransactWriteItems":
            parts = [p for item in params["TransactItems"] for p in item.values()]
        else:
            parts = [params]
        for part in parts:
            yield from _part_values(part, key_names, f"call {call.index}")


def _part_values(part: dict, key_names: dict[str, set[str]], call: str):
    table = part["TableName"].rsplit("/", 1)[-1]
    condition = part.get("ConditionExpression") or ""
    condition = condition if isinstance(condition, str) else ""
    names = part.get("ExpressionAttributeNames", {})
    must_not_exist = {names.get(n, n) for n in NOT_EXISTS.findall(condition)}
    for attribute, value in (part.get("Key") or {}).items():
        yield _key_value(table, attribute, value, must_not_exist, call)
    for attribute, value in (part.get("Item") or {}).items():
        if attribute in must_not_exist:
            yield _key_value(table, attribute, value, must_not_exist, call)
        elif attribute in key_names.get(table, set()):
            yield _WrittenValue(value, ITEM_KEY, f"{table}.{attribute} is the item key ({call})")
        else:
            yield _WrittenValue(value, PLAIN_ATTRIBUTE, f"{table}.{attribute} ({call})")
    values = part.get("ExpressionAttributeValues", {})
    for placeholder in set(PLACEHOLDER.findall(condition)):
        if placeholder in values:
            yield _WrittenValue(
                values[placeholder],
                CONDITION_OR_DEDUP_KEY,
                f"{placeholder} in the condition on {table} ({call})",
            )


def _key_value(table, attribute, value, must_not_exist, call) -> _WrittenValue:
    if attribute in must_not_exist:
        where = f"{table}.{attribute} in an attribute_not_exists condition ({call})"
        return _WrittenValue(value, CONDITION_OR_DEDUP_KEY, where)
    return _WrittenValue(value, ITEM_KEY, f"{table}.{attribute} is the item key ({call})")


def _key_names(clean: RunResult) -> dict[str, set[str]]:
    """Read the key attributes of each table from the item keys of the snapshot."""
    names = {}
    for table, items in clean.snapshot.tables.items():
        for key in items:
            names[table] = set(json.loads(key))
            break
    return names
