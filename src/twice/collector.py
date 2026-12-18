"""Turns every schedule of every handler into a pytest item."""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from twice.config import ConfigError, HandlerConfig, load_config
from twice.scan import HandlerFails, HandlerScan, Scan, ScheduleFailure
from twice.schedules import TWO_MESSAGES, Schedule

SCAN = pytest.StashKey[Scan]()
HANDLERS = pytest.StashKey[dict[str, HandlerScan]]()
VIOLATED = pytest.StashKey[bool]()


def handler_scan(
    config: pytest.Config, cfg: HandlerConfig, contracts: dict[str, str]
) -> HandlerScan:
    """Return the one scan of a handler, which twice.toml and marked tests share."""
    scans = config.stash.setdefault(HANDLERS, {})
    if cfg.name not in scans:
        scans[cfg.name] = HandlerScan(cfg, contracts, config.stash[SCAN])
    return scans[cfg.name]


@dataclass(frozen=True)
class MarkedRun:
    """One schedule that a marked test runs under."""

    scan: HandlerScan
    cfg: HandlerConfig
    schedule: Schedule


def list_marked_runs(
    config: pytest.Config, config_path: Path, handler: str
) -> list[MarkedRun]:
    try:
        settings = load_config(config_path)
        if handler not in settings.handlers:
            raise ConfigError(f"{config_path.name} has no handler {handler!r}")
        cfg = settings.handlers[handler]
        scan = handler_scan(config, cfg, settings.contracts)
        schedules = scan.list_schedules()
    except (ConfigError, HandlerFails, OSError, ValueError) as error:
        raise pytest.Collector.CollectError(str(error)) from error
    # The test knows its own message only, so a second request would always break it.
    return [
        MarkedRun(scan, cfg, schedule)
        for schedule in schedules
        if schedule.kind != TWO_MESSAGES
    ]


def has_violation(run: MarkedRun) -> bool:
    try:
        run.scan.run(run.schedule)
    except ScheduleFailure:
        return True
    return False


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
        self.handler_scan = handler_scan(self.config, handler_config, contracts)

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
