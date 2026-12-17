"""Decides whether a faulted run did an effect too often, or not often enough."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Set
from dataclasses import dataclass

from twice.config import Contract
from twice.contracts import contract_for
from twice.effects import EffectClass, item_key, outbound_effects, state_writes
from twice.runner import RunResult

DUPLICATED = "DUPLICATED"
LOST = "LOST"
DIVERGED = "DIVERGED"
# Two messages at the same time gave what neither order of them gives.
CONFLICT = "CONFLICT"

# Takes the place of the item key in a mask path when the keys are random.
ANY_KEY = "*"
PAYLOAD = "payload"

# The path of every value inside an item or a message, with the value as text.
FlatItem = dict[str, str]


@dataclass(frozen=True)
class Mask:
    """What two clean runs do not agree on, so a faulted run may differ there too.

    A path is "{resource}|{item key}|{attribute}" for a stored item and
    "{resource}|payload|{json path}" for a message. The items of `multiset_tables`
    get new keys in every run, so their paths have "*" in place of the item key.
    """

    paths: Set[str]
    multiset_tables: Set[str] = frozenset()

    def joined_with(self, other: "Mask") -> "Mask":
        return Mask(
            self.paths | other.paths, self.multiset_tables | other.multiset_tables
        )


@dataclass(frozen=True)
class Violation:
    """An effect that broke its contract.

    `key` is None for messages and for items with random keys. `dlq` is true when
    the effect is missing and a message ended in the dead-letter queue.
    """

    resource: str
    key: str | None
    verdict: str
    dlq: bool
    clean_count: int
    faulted_count: int


def compute_mask(a: RunResult, b: RunResult) -> Mask:
    """Find the unstable values by comparing two clean runs made at different times."""
    paths: set[str] = set()
    multiset_tables: set[str] = set()

    def mask_unstable(prefix: str, in_a: list[FlatItem], in_b: list[FlatItem]) -> None:
        paths.update(f"{prefix}|{path}" for path in _unstable_paths(in_a, in_b))

    stored_a, stored_b = _stored_items(a), _stored_items(b)
    for resource in stored_a.keys() | stored_b.keys():
        items_a, items_b = stored_a[resource], stored_b[resource]
        if items_a.keys() == items_b.keys():
            for key, item in items_a.items():
                mask_unstable(f"{resource}|{key}", [item], [items_b[key]])
        else:
            # The random part of the key is an unstable value like any other.
            multiset_tables.add(resource)
            mask_unstable(
                f"{resource}|{ANY_KEY}", [*items_a.values()], [*items_b.values()]
            )

    sent_a, sent_b = _sent_messages(a), _sent_messages(b)
    for resource in sent_a.keys() | sent_b.keys():
        mask_unstable(f"{resource}|{PAYLOAD}", sent_a[resource], sent_b[resource])
    return Mask(paths, multiset_tables)


def judge(
    clean: RunResult,
    faulted: RunResult,
    mask: Mask,
    overrides: dict[str, str],
    idempotency_tables: Set[str] = frozenset(),
) -> list[Violation]:
    """List every effect of the faulted run that its contract does not allow."""

    def breaks_contract(violation: Violation, effect: EffectClass) -> bool:
        contract = contract_for(
            violation.resource, effect, overrides, idempotency_tables
        )
        if contract is Contract.MUST_HAPPEN:
            return violation.verdict == LOST
        return contract is Contract.EXACTLY_ONCE

    return [
        violation
        for violation in _compare_state(clean, faulted, mask)
        if breaks_contract(violation, EffectClass.STATE_WRITE)
    ] + [
        violation
        for violation in _compare_messages(clean, faulted, mask)
        if breaks_contract(violation, EffectClass.OUTBOUND)
    ]


def _compare_state(
    clean: RunResult, faulted: RunResult, mask: Mask
) -> Iterator[Violation]:
    clean_state, faulted_state = _stored_items(clean), _stored_items(faulted)
    for resource in sorted(clean_state.keys() | faulted_state.keys()):
        clean_items, faulted_items = clean_state[resource], faulted_state[resource]
        if resource in mask.multiset_tables:
            prefix = f"{resource}|{ANY_KEY}"
            yield from _compare_unkeyed(
                resource,
                _count_contents(clean_items.values(), prefix, mask),
                _count_contents(faulted_items.values(), prefix, mask),
                faulted,
            )
            continue

        key_names = _key_names(resource, clean_items | faulted_items)
        clean_writes = _count_writes(clean, resource, key_names)
        faulted_writes = _count_writes(faulted, resource, key_names)
        for key in sorted(clean_items.keys() | faulted_items.keys()):
            clean_item, faulted_item = (
                _stable_content(items[key], f"{resource}|{key}", mask)
                if key in items
                else None
                for items in (clean_items, faulted_items)
            )
            # Two writes that leave the right state harm nobody. So the state says
            # whether there is a violation, and the writes only say which one.
            if clean_item == faulted_item:
                continue
            clean_count, faulted_count = clean_writes[key], faulted_writes[key]
            if faulted_item is None or faulted_count < clean_count:
                verdict = LOST
            elif faulted_count > clean_count:
                verdict = DUPLICATED
            else:
                verdict = DIVERGED
            yield Violation(
                resource,
                key,
                verdict,
                verdict == LOST and bool(faulted.dlq),
                clean_count,
                faulted_count,
            )


def _compare_messages(
    clean: RunResult, faulted: RunResult, mask: Mask
) -> Iterator[Violation]:
    clean_sent, faulted_sent = _sent_messages(clean), _sent_messages(faulted)
    for resource in sorted(clean_sent.keys() | faulted_sent.keys()):
        prefix = f"{resource}|{PAYLOAD}"
        yield from _compare_unkeyed(
            resource,
            _count_contents(clean_sent[resource], prefix, mask),
            _count_contents(faulted_sent[resource], prefix, mask),
            faulted,
        )


def _compare_unkeyed(
    resource: str, clean: Counter, faulted: Counter, faulted_run: RunResult
) -> Iterator[Violation]:
    """Compare messages, or items with random keys, by how often each content occurs.

    A content that the clean run never had stands for a missing one that came out
    differently. When nothing is missing, it is one effect too many: a message
    "0 left" after "40 left" was sent by a second dispatch.
    """
    repeated = [content for content in clean if faulted[content] > clean[content]]
    missing = [content for content in clean if faulted[content] < clean[content]]
    new = [content for content in faulted if content not in clean]
    missing_count = sum(clean[content] - faulted[content] for content in missing)
    new_count = sum(faulted[content] for content in new)

    def violation(verdict: str, contents: list) -> Violation:
        return Violation(
            resource,
            None,
            verdict,
            verdict == LOST and bool(faulted_run.dlq),
            sum(clean[content] for content in contents),
            sum(faulted[content] for content in contents),
        )

    if new_count > missing_count:
        yield violation(DUPLICATED, [*clean, *new])
    elif repeated:
        yield violation(DUPLICATED, repeated)
    if missing_count > new_count:
        yield violation(LOST, [*missing, *new])
    elif new_count and missing_count == new_count:
        yield violation(DIVERGED, [*missing, *new])


def _stored_items(run: RunResult) -> defaultdict[str, dict[str, FlatItem]]:
    """Return every item and object of the account, by resource and by key."""
    stored: defaultdict[str, dict[str, FlatItem]] = defaultdict(dict)
    for table, items in run.snapshot.tables.items():
        stored[f"dynamodb:{table}"] = {
            key: _flatten(item) for key, item in items.items()
        }
    for bucket, etags in run.snapshot.buckets.items():
        stored[f"s3:{bucket}"] = {
            key: _flatten({"ETag": etag}) for key, etag in etags.items()
        }
    return stored


def _sent_messages(run: RunResult) -> defaultdict[str, list[FlatItem]]:
    sent: defaultdict[str, list[FlatItem]] = defaultdict(list)
    for call in run.calls:
        for resource, fields in outbound_effects(call):
            sent[resource].append(_flatten(fields))
    return sent


def _count_writes(run: RunResult, resource: str, key_names: Set[str]) -> Counter:
    """Count the writes that took effect, per key of the resource."""
    return Counter(
        written if isinstance(written, str) else item_key(written, key_names)
        for call in run.calls
        for written_resource, written in state_writes(call)
        if written_resource == resource
    )


def _key_names(resource: str, keys: Iterable[str]) -> Set[str]:
    """Return the key attributes of a table. The keys of objects have none."""
    first_key = next(iter(keys), None)
    if first_key is None or not resource.startswith("dynamodb:"):
        return frozenset()
    return json.loads(first_key).keys()


def _unstable_paths(in_a: list[FlatItem], in_b: list[FlatItem]) -> Iterator[str]:
    """Return the paths whose values differ between two runs, in whatever order."""
    for path in {path for item in [*in_a, *in_b] for path in item}:
        values_a, values_b = (
            Counter(item.get(path) for item in items) for items in (in_a, in_b)
        )
        if values_a != values_b:
            yield path


def _count_contents(items: Iterable[FlatItem], prefix: str, mask: Mask) -> Counter:
    return Counter(_stable_content(item, prefix, mask) for item in items)


def _stable_content(
    item: FlatItem, prefix: str, mask: Mask
) -> frozenset[tuple[str, str]]:
    return frozenset(
        (path, value)
        for path, value in item.items()
        if f"{prefix}|{path}" not in mask.paths
    )


def _flatten(value: object, path: str = "") -> FlatItem:
    value = _parse_json_container(value)
    if isinstance(value, dict):
        children = value.items()
    elif isinstance(value, list):
        children = enumerate(value)
    else:
        return {path: repr(value)}
    flat: FlatItem = {}
    for name, child in children:
        flat |= _flatten(child, f"{path}.{name}" if path else str(name))
    return flat or {path: repr(value)}


def _parse_json_container(value: object) -> object:
    """Open JSON text, so that one timestamp in it does not hide the rest."""
    if not isinstance(value, str | bytes):
        return value
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    return parsed if isinstance(parsed, dict | list) else value
