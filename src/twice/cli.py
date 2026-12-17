"""The `twice` command."""

import argparse
import io
import json
import sys
import webbrowser
from pathlib import Path

import pytest

from twice.schedules import BASELINES

CANNOT_JUDGE = 2


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # A Windows console may use a code page without "₹" or an item's own text.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")

    arguments = _parse(argv)
    if arguments.command == "report":
        return _report(arguments)
    if arguments.command == "bench":
        return _bench(arguments)
    if not arguments.config.is_file():
        print(f"twice: there is no file {arguments.config}", file=sys.stderr)
        return CANNOT_JUDGE
    if arguments.command == "confirm":
        return _confirm(arguments)
    return _scan(arguments.config, arguments.out, arguments.handlers)


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="twice",
        description="Find messages that an SQS-triggered handler applies twice or "
        "loses.",
    )
    commands = parser.add_subparsers(
        dest="command", required=True, metavar="COMMAND"
    )
    scan = commands.add_parser(
        "scan",
        help="run every schedule of every handler",
        description="Exit code 0: no finding. 1: at least one finding. 2: at least "
        "one handler could not be judged.",
    )
    scan.add_argument(
        "handlers", nargs="*", metavar="HANDLER", help="default: every handler"
    )
    confirm = commands.add_parser(
        "confirm",
        help="repeat one finding on real AWS, in a stack that is deleted afterwards",
        description="Deploys a stack to your own AWS account, which can cost money. "
        "Exit code 0: confirmed. 1: not reproduced. 2: not confirmable, or an error.",
    )
    confirm.add_argument("finding_id", metavar="FINDING")
    confirm.add_argument(
        "--keep-stack", action="store_true", help="do not delete the stack"
    )
    confirm.add_argument("--region", help="default: the Region of your AWS profile")
    report = commands.add_parser(
        "report", help="write the page again, with later results such as confirm/"
    )
    report.add_argument(
        "--open", action="store_true", help="open the page in your browser"
    )
    report.add_argument(
        "--intro", type=Path, metavar="PATH", help="HTML to show above the results"
    )
    bench = commands.add_parser(
        "bench", help="run handlers with known bugs, and count what is found"
    )
    bench.add_argument(
        "--specs", type=Path, default=Path("bench/specs.yaml"), metavar="PATH"
    )
    bench.add_argument(
        "--baseline",
        choices=["twice", *BASELINES],
        default="twice",
        help="twice: every schedule. naive: only a second delivery. invocation: "
        "only crashes of a whole invocation. (default: twice)",
    )
    for command in (scan, confirm):
        command.add_argument(
            "--config", type=Path, default=Path("twice.toml"), metavar="PATH"
        )
    for command in (scan, confirm, report, bench):
        command.add_argument(
            "--out", type=Path, default=Path("twice-report"), metavar="DIR"
        )
    return parser.parse_args(argv)


def _scan(config: Path, out: Path, handlers: list[str]) -> int:
    targets = [f"{config}::{handler}" for handler in handlers] or [str(config)]
    options = ["--twice", "--twice-config", str(config), "--twice-out", str(out)]
    # The plugin prints one line for each bug instead of one for each schedule. The
    # warning says that Twice itself was imported before pytest, which is harmless.
    options += ["-q", "--tb=no", "-rN"]
    options += ["-W", "ignore::pytest.PytestAssertRewriteWarning"]
    exit_code = pytest.main([*options, *targets])
    if exit_code not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return CANNOT_JUDGE
    print(f"Report: {out / 'index.html'}")
    if json.loads((out / "unmodeled.json").read_text(encoding="utf-8")):
        return CANNOT_JUDGE
    return int(exit_code)


def _report(arguments: argparse.Namespace) -> int:
    from twice.report.writer import write_page

    if not (arguments.out / "findings.json").is_file():
        print(
            f"twice: {arguments.out} holds no scan; run `twice scan` first",
            file=sys.stderr,
        )
        return CANNOT_JUDGE
    intro = None
    if arguments.intro:
        try:
            intro = arguments.intro.read_text(encoding="utf-8")
        except OSError as error:
            print(f"twice: {error}", file=sys.stderr)
            return CANNOT_JUDGE
    write_page(arguments.out, intro)
    page = arguments.out / "index.html"
    print(f"Report: {page}")
    if arguments.open:
        webbrowser.open(page.resolve().as_uri())
    return 0


def _bench(arguments: argparse.Namespace) -> int:
    # Imported here, because the other commands do not need it.
    from twice.bench import run_bench

    if not arguments.specs.is_file():
        print(f"twice: there is no file {arguments.specs}", file=sys.stderr)
        return CANNOT_JUDGE
    table = run_bench(arguments.specs, arguments.baseline)
    print(table.to_markdown())
    is_baseline = arguments.baseline in BASELINES
    name = f"bench-{arguments.baseline}.json" if is_baseline else "bench.json"
    arguments.out.mkdir(parents=True, exist_ok=True)
    (arguments.out / name).write_text(table.to_json(), encoding="utf-8")
    print(f"Saved in {arguments.out / name}. `twice report` adds it to the page.")
    return 0


def _confirm(arguments: argparse.Namespace) -> int:
    # Imported here, because `twice scan` does not need it.
    from botocore.exceptions import BotoCoreError, ClientError

    from twice.config import ConfigError, load_config
    from twice.confirm.run import run_confirm, write_result
    from twice.confirm.stack import ConfirmError
    from twice.redact import redact_text

    try:
        result = run_confirm(
            arguments.finding_id,
            arguments.out,
            load_config(arguments.config),
            keep_stack=arguments.keep_stack,
            region=arguments.region,
        )
    except (BotoCoreError, ClientError, ConfigError, ConfirmError) as error:
        print(f"twice: {redact_text(str(error))}", file=sys.stderr)
        return CANNOT_JUDGE
    path = write_result(result, arguments.out)
    print(f"{result.status}  {result.finding_id}  {redact_text(result.note)}".rstrip())
    print(f"Saved in {path}")
    return {"CONFIRMED": 0, "NOT_REPRODUCED": 1}.get(result.status, CANNOT_JUDGE)
