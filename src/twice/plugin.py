"""The pytest plugin. `pytest --twice` runs the schedules of twice.toml as tests.

pytest loads this module in every project that has Twice installed. The rest of
Twice imports boto3 and moto, so it is only imported when --twice is given.
"""

from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("twice", "effects that happen twice or never")
    group.addoption(
        "--twice",
        action="store_true",
        help="test SQS-triggered handlers against redelivery and crashes",
    )
    group.addoption(
        "--twice-config",
        default="twice.toml",
        metavar="PATH",
        help="file that describes the handlers (default: twice.toml)",
    )
    group.addoption(
        "--twice-out",
        default="twice-report",
        metavar="DIR",
        help="folder for the results (default: twice-report)",
    )


def pytest_configure(config: pytest.Config) -> None:
    if not config.option.twice:
        return
    from twice.collector import SCAN
    from twice.scan import Scan, find_problem_with_folder

    problem = find_problem_with_folder(_absolute(config, config.option.twice_out))
    if problem:
        raise pytest.UsageError(problem)
    config.stash[SCAN] = Scan()


def pytest_collect_file(
    file_path: Path, parent: pytest.Collector
) -> pytest.Collector | None:
    config = parent.config
    if not config.option.twice:
        return None
    if file_path.resolve() != _absolute(config, config.option.twice_config):
        return None
    from twice.collector import TwiceFile

    return TwiceFile.from_parent(parent, path=file_path)


def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    if not config.option.twice or config.option.collectonly:
        return
    from twice.collector import SCAN
    from twice.regress import write_regression_tests

    scan = config.stash[SCAN]
    out_dir = _absolute(config, config.option.twice_out)
    source_root = _absolute(config, config.option.twice_config).parent
    scan.write(out_dir, source_root)
    write_regression_tests(scan, config.option.twice_config, out_dir)


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter, config: pytest.Config
) -> None:
    if not config.option.twice or config.option.collectonly:
        return
    from twice.collector import SCAN

    if config.option.tbstyle == "no":
        # `twice scan` hides the text of each schedule. An error in twice.toml or in
        # a handler that never works has no line below, so it is shown here.
        for report in terminalreporter.getreports("error"):
            terminalreporter.write_line(report.longreprtext)
    for line in config.stash[SCAN].describe():
        terminalreporter.write_line(line)


def _absolute(config: pytest.Config, path: str) -> Path:
    return (config.invocation_params.dir / path).resolve()
