"""Runs a team's own test once for every schedule of the handler that it names.

A test marked with `@pytest.mark.twice(handler="orders")` calls its handler as always.
Under --twice that call runs a whole schedule instead, with the crashes and the
deliveries in it, and then the test's own assertions look at the result.
"""

import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace

from twice.config import HandlerConfig
from twice.runner import run_in_place
from twice.schedules import Schedule


class MarkedTestError(Exception):
    """The marked test and twice.toml do not fit together."""


class ScheduleProxy:
    """Stands in for the entry function, and runs the schedule for each call."""

    def __init__(self, cfg: HandlerConfig, schedule: Schedule) -> None:
        self._cfg = cfg
        self._schedule = schedule
        self.was_called = False

    def __call__(self, event: dict, context: object = None) -> object:
        """Return what the last delivery that came to an end returned."""
        self.was_called = True
        records = event["Records"]
        if len(records) != len(self._cfg.bodies):
            raise MarkedTestError(
                f"the test passes {len(records)} records, and handler."
                f"{self._cfg.name} in the config file has {len(self._cfg.bodies)}"
            )
        cfg = replace(self._cfg, bodies=[record["body"] for record in records])
        run = run_in_place(_with_ids_of(records, self._schedule), cfg)
        if run.unmodeled:
            raise MarkedTestError(f"Twice cannot judge: {', '.join(run.unmodeled)}")
        returned = [log for log in run.invocations if log.outcome == "returned"]
        return returned[-1].response if returned else None


def _with_ids_of(records: list[dict], schedule: Schedule) -> Schedule:
    """Keep the message IDs of the test, because its assertions can name them."""
    messages, seen = [], set()
    for message in schedule.messages:
        # A repeat by the sender has the same body, and an ID of its own.
        if message.body_index not in seen:
            seen.add(message.body_index)
            message_id = records[message.body_index].get("messageId")
            message = replace(message, message_id=message_id or message.message_id)
        messages.append(message)
    return replace(schedule, messages=messages)


@contextmanager
def replaced_entry(cfg: HandlerConfig, proxy: Callable) -> Iterator[None]:
    """Put the proxy wherever a loaded module holds the entry function."""
    entry_file = cfg.entry_file.resolve()
    originals = {
        id(vars(module)[cfg.entry_function])
        for module in _modules()
        if _is_file(module, entry_file) and cfg.entry_function in vars(module)
    }
    places = [
        (module, name, value)
        for module in _modules()
        for name, value in list(vars(module).items())
        if id(value) in originals
    ]
    try:
        for module, name, _ in places:
            setattr(module, name, proxy)
        yield
    finally:
        for module, name, value in places:
            setattr(module, name, value)


def _modules() -> list:
    return [module for module in list(sys.modules.values()) if hasattr(module, "__dict__")]


def _is_file(module: object, file) -> bool:
    location = getattr(module, "__file__", None)
    return bool(location) and type(file)(location).resolve() == file
