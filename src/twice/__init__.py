"""Twice finds duplicated and lost effects in SQS-triggered Lambda handlers."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from twice.oracle import Violation


def replay(
    schedule_path: str | Path, config_path: str | Path = "twice.toml"
) -> list[Violation]:
    """Run a saved schedule again and return its violations, none if it is fixed."""
    # Imported here, because pytest loads this package in every project that has Twice
    # installed, and the rest of Twice imports boto3 and moto.
    from twice.regress import run_saved_schedule

    return run_saved_schedule(Path(schedule_path), Path(config_path))
