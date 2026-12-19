"""The pytest plugin. `pytest --twice` runs the schedules of twice.toml as tests.

pytest loads this module in every project that has Twice installed. The rest of
Twice imports boto3 and moto, so it is only imported when --twice is given.
"""

import io
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from twice.collector import MarkedRun

MARKED_RUN = "_twice_marked_run"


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
    config.addinivalue_line(
        "markers",
        "twice(handler): under --twice, run the test once for every schedule of this "
        "handler of twice.toml",
    )
    if not config.option.twice:
        return
    from twice.collector import SCAN
    from twice.leftovers import keep_stderr
    from twice.scan import Scan, find_problem_with_folder

    keep_stderr()
    if isinstance(sys.stdout, io.TextIOWrapper):
        # The first runs of a handler print past pytest's capture. A character that
        # a Windows code page lacks would look like an error of the handler.
        sys.stdout.reconfigure(errors="replace")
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


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    marker = metafunc.definition.get_closest_marker("twice")
    if marker is None or not metafunc.config.option.twice:
        return
    from twice.collector import list_marked_runs

    config_path = _absolute(metafunc.config, metafunc.config.option.twice_config)
    runs = list_marked_runs(metafunc.config, config_path, marker.kwargs["handler"])
    metafunc.fixturenames.append(MARKED_RUN)
    metafunc.parametrize(MARKED_RUN, runs, ids=[run.schedule.id for run in runs])


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Judge the schedule before a fixture of the test starts a simulated AWS."""
    run = _marked_run(item)
    if run:
        from twice.collector import VIOLATED, has_violation

        item.stash[VIOLATED] = has_violation(run)


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> object:
    run = _marked_run(pyfuncitem)
    if not run:
        return (yield)
    from twice.collector import VIOLATED
    from twice.marked import MarkedTestError, ScheduleProxy, replaced_entry

    proxy = ScheduleProxy(run.cfg, run.schedule)
    name = pyfuncitem.originalname
    try:
        with replaced_entry(run.cfg, proxy):
            result = yield
    except MarkedTestError:
        raise
    except (Exception, pytest.fail.Exception):
        if pyfuncitem.stash[VIOLATED]:
            raise
        pyfuncitem.warn(
            pytest.PytestWarning(
                f"test {name} failed under schedule {run.schedule.id} without a "
                "contract violation"
            )
        )
        return True
    if not proxy.was_called:
        pyfuncitem.warn(
            pytest.PytestWarning(f"test {name} never called the handler {run.cfg.name}")
        )
    return result


def _marked_run(item: pytest.Item) -> "MarkedRun | None":
    callspec = getattr(item, "callspec", None)
    return callspec.params.get(MARKED_RUN) if callspec else None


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
