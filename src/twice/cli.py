"""The `twice` command."""

import argparse
import contextlib
import io
import json
import sys
import traceback
import webbrowser
from pathlib import Path

import pytest
import yaml

from twice.cfn_yaml import load_template
from twice.config import load_config
from twice.config_rules import ConfigRuleError, check_rules
from twice.fix import FixError, verify_fix
from twice.powertools import read_powertools_settings
from twice.sarif import write_sarif
from twice.schedules import BASELINES

FOUND = 1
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
    if arguments.command == "config":
        return _config(arguments)
    if not arguments.config.is_file():
        print(f"twice: there is no file {arguments.config}", file=sys.stderr)
        return CANNOT_JUDGE
    if arguments.command == "confirm":
        return _confirm(arguments)
    if arguments.command == "fix":
        return _fix(arguments)
    return _scan(
        arguments.config, arguments.out, arguments.handlers, arguments.sarif
    )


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
    scan.add_argument(
        "--sarif",
        type=Path,
        metavar="PATH",
        help="also write the findings as SARIF, for GitHub code scanning",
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
    config = commands.add_parser(
        "config",
        help="check the SQS trigger of a function in a SAM template",
        description="Reads the template and the handler; runs and deploys nothing. "
        "Exit code 0: nothing reachable. 1: at least one reachable hazard. 2: the "
        "template cannot be read.",
    )
    config.add_argument("--template", type=Path, required=True, metavar="PATH")
    config.add_argument("--function", required=True, metavar="LOGICAL_ID")
    config.add_argument(
        "--handler",
        type=Path,
        metavar="PATH",
        help="default: the file that CodeUri and Handler of the function name",
    )
    fix = commands.add_parser(
        "fix",
        help="propose a fix for one finding and run every schedule on it",
        description="Changes a copy of the handler, never your own file, and saves the "
        "proposal in the report folder. Exit code 0: no finding is left. 1: findings "
        "are left. 2: no template fits, or an error.",
    )
    fix.add_argument("finding_id", metavar="FINDING")
    for command in (scan, confirm, fix):
        command.add_argument(
            "--config", type=Path, default=Path("twice.toml"), metavar="PATH"
        )
    for command in (scan, confirm, fix, report, bench):
        command.add_argument(
            "--out", type=Path, default=Path("twice-report"), metavar="DIR"
        )
    return parser.parse_args(argv)


def _config(arguments: argparse.Namespace) -> int:
    try:
        template = load_template(arguments.template)
        handler = arguments.handler or _handler_file(
            template, arguments.function, arguments.template.parent
        )
        findings = check_rules(
            template,
            arguments.function,
            read_powertools_settings(handler),
            handler.read_text(encoding="utf-8"),
        )
    except (ConfigRuleError, OSError, yaml.YAMLError) as error:
        print(f"twice: {error}", file=sys.stderr)
        return CANNOT_JUDGE
    for finding in findings:
        reachable = "yes" if finding.reachable else "no"
        print(
            f"{finding.rule}  {finding.tw_id or '-'}  reachable in this deployment: "
            f"{reachable}, because {finding.because}\n    {finding.doc_url}"
        )
    if not findings:
        print("No rule applies to this trigger.")
    return FOUND if any(finding.reachable for finding in findings) else 0


def _handler_file(template: dict, function_id: str, folder: Path) -> Path:
    function = template.get("Resources", {}).get(function_id) or {}
    properties = function.get("Properties", {})
    module = str(properties.get("Handler", "")).rsplit(".", 1)[0]
    if not module:
        raise ConfigRuleError(f"{function_id} has no Handler; name one with --handler")
    return folder / str(properties.get("CodeUri", ".")) / f"{module.replace('.', '/')}.py"


def _scan(
    config: Path, out: Path, handlers: list[str], sarif: Path | None = None
) -> int:
    targets = [f"{config}::{handler}" for handler in handlers] or [str(config)]
    options = ["--twice", "--twice-config", str(config), "--twice-out", str(out)]
    # The plugin prints one line for each bug instead of one for each schedule. The
    # warning says that Twice itself was imported before pytest, which is harmless.
    options += ["-q", "--tb=no", "-rN"]
    options += ["-W", "ignore::pytest.PytestAssertRewriteWarning"]
    # The project's own options are for its tests. With -x a scan would end at the
    # first finding.
    options += ["-o", "addopts=", "--maxfail=0"]
    try:
        exit_code = pytest.main([*options, *targets])
    except Exception:
        # pytest lets an error at the end of the session through. Exit code 1 would
        # say that the handler has a finding.
        traceback.print_exc()
        print("twice: an error in Twice itself, so there is no report", file=sys.stderr)
        return CANNOT_JUDGE
    if exit_code not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return CANNOT_JUDGE
    print(f"Report: {out / 'index.html'}")
    if sarif:
        write_sarif(out, load_config(config), sarif)
        print(f"SARIF: {sarif}")
    if json.loads((out / "unmodeled.json").read_text(encoding="utf-8")):
        return CANNOT_JUDGE
    return int(exit_code)


def _fix(arguments: argparse.Namespace) -> int:
    try:
        result = verify_fix(
            arguments.finding_id, arguments.config, arguments.out, _scan_quietly
        )
    except FixError as error:
        print(f"twice: {error}", file=sys.stderr)
        return CANNOT_JUDGE
    print(
        f"{result.tw_id} in {result.handler}, under the same schedules: "
        f"before: {result.before} findings, after: {result.after} findings"
    )
    print(f"Proposed file: {result.fixed_file}")
    print(f"Diff: {result.diff_file}")
    return FOUND if result.after else 0


def _scan_quietly(config: Path, out: Path, handlers: list[str]) -> int:
    """Scan a copy whose report is thrown away, so its messages would mislead."""
    with contextlib.redirect_stdout(io.StringIO()):
        return _scan(config, out, handlers)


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
