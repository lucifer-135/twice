"""The `twice` command."""

import argparse
import io
import json
import sys
from pathlib import Path

import pytest

CANNOT_JUDGE = 2


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # A Windows console may use a code page without "₹" or an item's own text.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")

    arguments = _parse(argv)
    return _scan(arguments.config, arguments.out, arguments.handlers)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="twice",
        description="Find messages that an SQS-triggered handler applies twice or "
        "loses.",
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    scan = commands.add_parser(
        "scan",
        help="run every schedule of every handler",
        description="Exit code 0: no finding. 1: at least one finding. 2: at least "
        "one handler could not be judged.",
    )
    scan.add_argument("--config", type=Path, default=Path("twice.toml"), metavar="PATH")
    scan.add_argument("--out", type=Path, default=Path("twice-report"), metavar="DIR")
    scan.add_argument(
        "handlers", nargs="*", metavar="HANDLER", help="default: every handler"
    )
    return parser.parse_args(argv)


def _scan(config: Path, out: Path, handlers: list[str]) -> int:
    if not config.is_file():
        print(f"twice: there is no file {config}", file=sys.stderr)
        return CANNOT_JUDGE
    targets = [f"{config}::{handler}" for handler in handlers] or [str(config)]
    options = ["--twice", "--twice-config", str(config), "--twice-out", str(out)]
    # The plugin prints one line for each bug instead of one for each schedule. The
    # warning says that Twice itself was imported before pytest, which is harmless.
    options += ["-q", "--tb=no", "-rN"]
    options += ["-W", "ignore::pytest.PytestAssertRewriteWarning"]
    exit_code = pytest.main([*options, *targets])
    if exit_code not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return CANNOT_JUDGE
    if json.loads((out / "unmodeled.json").read_text(encoding="utf-8")):
        return CANNOT_JUDGE
    return int(exit_code)
