"""Reads twice.toml, the file that describes the handlers to test."""

import json
import re
import tomllib
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

REQUIRED_KEYS = {"entry", "setup", "messages"}
OPTIONAL_KEYS = {
    "batch_size",
    "report_batch_item_failures",
    "max_receive_count",
    "visibility_timeout_seconds",
    "function_timeout_seconds",
    "max_interleavings",
    "conflict_message",
    "phrases",
    "markers",
    "python_env",
}


class Contract(Enum):
    """How often an effect may happen, as written under [contracts]."""

    EXACTLY_ONCE = "exactly-once"
    MUST_HAPPEN = "must-happen"
    MAY_DUPLICATE = "may-duplicate"


class ConfigError(Exception):
    """twice.toml describes something that Twice or Lambda would not accept."""


@dataclass(frozen=True)
class HandlerConfig:
    name: str
    entry_file: Path
    entry_function: str
    setup_file: Path
    setup_function: str
    bodies: list[str]
    batch_size: int = 1
    report_batch_item_failures: bool = False
    max_receive_count: int = 3
    visibility_timeout_seconds: int = 30
    function_timeout_seconds: int = 10
    # Two deliveries of 7 calls each already have 3,432 orders, and each one takes a
    # run. All orders of up to 5 calls each fit in here.
    max_interleavings: int = 500
    # Another message that may arrive at the same moment as the first sample message.
    conflict_body: str | None = None
    phrases: dict[str, str] = field(default_factory=dict)
    markers: list[str] = field(default_factory=list)
    python_env: str | None = None
    root: Path | None = None

    @property
    def project_root(self) -> Path:
        """The folder whose files count as the project's own code."""
        return self.root or self.entry_file.parent

    @property
    def all_bodies(self) -> list[str]:
        """The sample messages, and the conflict message behind them."""
        return self.bodies + ([self.conflict_body] if self.conflict_body else [])

    def __post_init__(self) -> None:
        # Lambda rejects an SQS trigger whose queue would redeliver a message
        # while the function may still be working on it.
        if self.function_timeout_seconds > self.visibility_timeout_seconds:
            raise ConfigError(
                f"handler.{self.name}: function_timeout_seconds must not exceed "
                "visibility_timeout_seconds"
            )
        if self.max_interleavings < 0:
            raise ConfigError(
                f"handler.{self.name}: max_interleavings must be 0 or more"
            )
        if self.batch_size > len(self.bodies):
            noun = "message" if len(self.bodies) == 1 else "messages"
            raise ConfigError(
                f"handler.{self.name}: batch_size ({self.batch_size}) exceeds "
                f"the {len(self.bodies)} sample {noun}"
            )


@dataclass(frozen=True)
class TwiceConfig:
    handlers: dict[str, HandlerConfig]
    contracts: dict[str, str]
    root: Path


def load_config(path: Path) -> TwiceConfig:
    """Load twice.toml. Paths inside it are relative to its own folder."""
    root = path.resolve().parent
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    handlers = {
        name: _load_handler(name, table, root)
        for name, table in document.get("handler", {}).items()
    }
    contracts = document.get("contracts", {})
    _check_contracts(contracts)
    return TwiceConfig(handlers, contracts, root)


def _check_contracts(contracts: dict[str, str]) -> None:
    allowed = [contract.value for contract in Contract]
    for resource, contract in contracts.items():
        if contract not in allowed:
            raise ConfigError(
                f"contracts: {resource} is {contract!r}; use {', '.join(allowed)}"
            )


def _load_handler(name: str, table: dict, root: Path) -> HandlerConfig:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        # The name becomes part of file names and of pytest node IDs.
        raise ConfigError(f"handler.{name!r}: use only letters, digits, _ and -")
    missing = REQUIRED_KEYS - table.keys()
    if missing:
        raise ConfigError(f"handler.{name}: missing {', '.join(sorted(missing))}")
    unknown = table.keys() - REQUIRED_KEYS - OPTIONAL_KEYS
    if unknown:
        raise ConfigError(f"handler.{name}: unknown {', '.join(sorted(unknown))}")

    entry_file, entry_function = split_reference(name, "entry", table["entry"])
    setup_file, setup_function = split_reference(name, "setup", table["setup"])
    if not (root / entry_file).resolve().is_relative_to(root):
        # What lies outside counts as an installed library, which stays in memory
        # after a simulated crash. A cold start would not be one.
        raise ConfigError(
            f"handler.{name}: entry {entry_file} lies outside the folder of the "
            "config file; move twice.toml to a folder above the handler"
        )
    settings = {key: table[key] for key in OPTIONAL_KEYS & table.keys()}
    conflict_message = settings.pop("conflict_message", None)
    return HandlerConfig(
        name=name,
        entry_file=root / entry_file,
        entry_function=entry_function,
        setup_file=root / setup_file,
        setup_function=setup_function,
        bodies=_load_bodies(root / table["messages"]),
        conflict_body=_load_body(root / conflict_message) if conflict_message else None,
        root=root,
        **settings,
    )


def split_reference(name: str, key: str, reference: str) -> tuple[str, str]:
    # Split at the last colon, because a Windows path can start with "C:".
    file_path, _, function = reference.rpartition(":")
    if not file_path.endswith(".py") or not function:
        raise ConfigError(
            f"handler.{name}: {key} must look like path/file.py:function, "
            f"not {reference!r}"
        )
    return file_path, function


def _load_bodies(messages_file: Path) -> list[str]:
    messages = json.loads(messages_file.read_text(encoding="utf-8"))
    if not isinstance(messages, list):
        raise ConfigError(f"{messages_file} must hold a JSON list of message bodies")
    return [_body_text(message) for message in messages]


def _load_body(message_file: Path) -> str:
    message = json.loads(message_file.read_text(encoding="utf-8"))
    if isinstance(message, list):
        raise ConfigError(f"{message_file} must hold one message body and no list")
    return _body_text(message)


def _body_text(message: object) -> str:
    return message if isinstance(message, str) else json.dumps(message)
