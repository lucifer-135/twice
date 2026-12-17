"""Turns every schedule of every handler into a pytest item."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from twice.config import ConfigError, HandlerConfig, load_config
from twice.scan import HandlerFails, HandlerScan, Scan, ScheduleFailure
from twice.schedules import Schedule

SCAN = pytest.StashKey[Scan]()


class TwiceFile(pytest.File):
    """The twice.toml file."""

    def collect(self) -> Iterator["TwiceHandler"]:
        try:
            config = load_config(self.path)
        except (ConfigError, OSError, ValueError) as error:
            raise self.CollectError(f"{self.path.name}: {error}") from error
        if not config.handlers:
            raise self.CollectError(f"{self.path.name} has no handler.<name> table")
        for name, handler_config in config.handlers.items():
            yield TwiceHandler.from_parent(
                self,
                name=name,
                handler_config=handler_config,
                contracts=config.contracts,
            )


class TwiceHandler(pytest.Collector):
    """One handler of twice.toml."""

    def __init__(
        self, *, handler_config: HandlerConfig, contracts: dict[str, str], **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.handler_scan = HandlerScan(
            handler_config, contracts, self.config.stash[SCAN]
        )

    def collect(self) -> Iterator["TwiceItem"]:
        try:
            schedules = self.handler_scan.list_schedules()
        except HandlerFails as error:
            raise self.CollectError(str(error)) from error
        for schedule in schedules:
            yield TwiceItem.from_parent(self, name=schedule.id, schedule=schedule)


class TwiceItem(pytest.Item):
    """One schedule. It fails when the handler breaks a contract."""

    def __init__(self, *, schedule: Schedule, **kwargs) -> None:
        super().__init__(**kwargs)
        self._schedule = schedule

    def runtest(self) -> None:
        self.parent.handler_scan.run(self._schedule)

    def repr_failure(self, excinfo: pytest.ExceptionInfo) -> object:
        if isinstance(excinfo.value, ScheduleFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo)

    def reportinfo(self) -> tuple[Path, int | None, str]:
        return self.path, None, self.name
