import os
import subprocess
import sys

import pytest
from runs import bench_source, read_json, write_scan_project

from twice import scan as scan_module
from twice.cli import main

CALL_A_WEBSITE = """
import urllib.request

def handler(event, context):
    urllib.request.urlopen("http://example.com")
"""


@pytest.fixture
def scan(tmp_path, restore_process):
    """Run `twice scan` on a project that holds these handlers."""

    def run(sources, *handlers):
        config_path = write_scan_project(tmp_path, sources)
        report = tmp_path / "report"
        return main(
            ["scan", "--config", str(config_path), "--out", str(report), *handlers]
        )

    return run


def scan_in_subprocess(folder, **environment):
    return subprocess.run(
        [sys.executable, "-m", "twice", "scan"],
        cwd=folder,
        env=environment,
        capture_output=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (bench_source("tw01_blanket_dispatch"), 1),
        (bench_source("control_overwrite"), 0),
        (CALL_A_WEBSITE, 2),
        ("def handler(event, context): raise ValueError", 2),
    ],
    ids=["finding", "no finding", "unmodeled", "fails without a fault"],
)
def test_scan_exit_codes(scan, source, expected):
    assert scan({"app": source}) == expected


def test_scan_prints_each_bug_once(scan, capsys):
    scan({"tw01": bench_source("tw01_blanket_dispatch")})

    output = capsys.readouterr().out
    [line] = [line for line in output.splitlines() if "40 blankets taken" in line]
    # Both races, and warm and cold every schedule except crash_before and error,
    # which fail before the write.
    assert line == (
        "40 blankets taken out twice  TW01  tw01.py:14  "
        "tw01-crash_after-warm-k1-v1  seen in 14 schedules"
    )


def test_scan_says_why_a_handler_cannot_be_judged(scan, capsys):
    scan({"app": "def handler(event, context): raise ValueError('no key')"})

    assert "app fails without any fault" in capsys.readouterr().out


def test_schedule_that_breaks_twice_itself_is_not_a_finding(scan, capsys, monkeypatch):
    def fail(*arguments):
        raise TypeError("no such thing")

    monkeypatch.setattr(scan_module, "judge", fail)

    assert scan({"app": bench_source("control_overwrite")}) == 2
    assert "UNMODELED: TypeError: no such thing" in capsys.readouterr().out


def test_scan_names_the_unmodeled_host(scan, tmp_path, capsys):
    scan({"app": CALL_A_WEBSITE})

    lines = capsys.readouterr().out.splitlines()
    assert lines.count("UNMODELED: example.com:80  app") == 1

    unmodeled = read_json(tmp_path, "report", "unmodeled.json")
    assert set(map(tuple, unmodeled.values())) == {("example.com:80",)}


def test_scan_without_config_exits_with_2(tmp_path, capsys):
    missing = tmp_path / "twice.toml"

    assert main(["scan", "--config", str(missing)]) == 2
    assert "twice.toml" in capsys.readouterr().err


def test_scan_runs_only_the_named_handler(scan, tmp_path):
    sources = {
        name: bench_source(name)
        for name in ("control_overwrite", "tw01_blanket_dispatch")
    }

    assert scan(sources, "control_overwrite") == 0
    outcomes = (tmp_path / "report" / "outcomes").iterdir()
    assert all(path.name.startswith("control_overwrite") for path in outcomes)
    assert scan(sources, "no_such_handler") == 2


def test_second_scan_replaces_results_and_keeps_the_aws_proof(scan, tmp_path):
    report = tmp_path / "report"
    scan({"old": bench_source("control_overwrite")})
    for folder in ("confirm", "hazards"):
        (report / folder).mkdir()
        (report / folder / "proof.json").write_text("{}", encoding="utf-8")

    scan({"new": bench_source("control_overwrite")})

    assert not (report / "outcomes" / "old-clean-a.json").exists()
    assert (report / "outcomes" / "new-clean-a.json").exists()
    assert (report / "confirm" / "proof.json").exists()
    assert (report / "hazards" / "proof.json").exists()


def test_scan_refuses_to_empty_a_folder_that_is_no_report(scan, tmp_path):
    own_file = tmp_path / "report" / "schedules" / "buses.json"
    own_file.parent.mkdir(parents=True)
    own_file.write_text("{}", encoding="utf-8")

    assert scan({"app": bench_source("control_overwrite")}) == 2
    assert own_file.exists()


def test_scan_works_without_aws_config(tmp_path):
    write_scan_project(
        tmp_path, {"tw01_blanket_dispatch": bench_source("tw01_blanket_dispatch")}
    )
    environment = {
        name: value for name, value in os.environ.items() if "AWS_" not in name
    }

    finished = scan_in_subprocess(
        tmp_path,
        **environment,
        AWS_CONFIG_FILE=str(tmp_path / "missing"),
        AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "missing"),
    )

    output = finished.stdout.decode("utf-8")
    assert finished.returncode == 1, output
    assert "warning" not in output


def test_cli_survives_cp1252_console(tmp_path):
    source = bench_source("tw01_blanket_dispatch").replace(
        "def handler(event, context):\n",
        "def handler(event, context):\n    print('\\u20b9499')\n",
    )
    write_scan_project(tmp_path, {"app": source}, phrase="₹{delta} debited")

    finished = scan_in_subprocess(
        tmp_path, **os.environ | {"PYTHONIOENCODING": "cp1252"}
    )

    assert finished.returncode == 1
    assert "₹499" in finished.stdout.decode("utf-8")
    assert b"UnicodeEncodeError" not in finished.stderr


RETRY_FOR_EVER = """
import boto3
table = boto3.resource("dynamodb").Table("Stock")

def handler(event, context):
    while True:
        try:
            table.put_item(Item={"depot_id": "d-1", "blankets": 40})
            return
        except:
            pass
"""


def test_scan_of_a_handler_that_never_ends_stops_with_a_message(tmp_path):
    """Its bare `except` also swallows the simulated crash."""
    write_scan_project(tmp_path, {"app": RETRY_FOR_EVER})
    command = (
        "from twice import runner; runner.SHORTEST_LIMIT_S = 1; "
        "from twice.cli import main; main(['scan'])"
    )

    finished = subprocess.run(
        [sys.executable, "-c", command],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert finished.returncode == 2
    assert "twice: app did not end within" in finished.stderr


def test_scan_ignores_the_pytest_options_of_the_project(tmp_path, scan):
    """With -x the scan would end at the first finding."""
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -x", encoding="utf-8")

    scan({"app": bench_source("tw01_blanket_dispatch")})

    schedules = list((tmp_path / "report" / "schedules").iterdir())
    outcomes = list((tmp_path / "report" / "outcomes").iterdir())
    assert len(outcomes) == len(schedules) > 5


def test_scan_says_that_an_error_of_twice_is_no_finding(scan, monkeypatch, capsys):
    def fail(*arguments):
        raise IndexError("broken")

    monkeypatch.setattr(scan_module, "group_findings", fail)

    assert scan({"app": bench_source("control_overwrite")}) == 2
    assert "IndexError: broken" in capsys.readouterr().err


WRITE_AT_IMPORT_TIME = """
import uuid
import boto3
table = boto3.resource("dynamodb").Table("Stock")
table.put_item(Item={"depot_id": str(uuid.uuid4()), "blankets": 1})


def handler(event, context):
    table.get_item(Key={"depot_id": "d-1"})
"""


def test_write_at_import_time_is_reported_at_the_handler(scan, tmp_path):
    """No call of a delivery did it, so no call has its line."""
    assert scan({"app": WRITE_AT_IMPORT_TIME}) == 1

    findings = read_json(tmp_path / "report" / "findings.json")
    assert {(one["file"], one["line"]) for one in findings} == {("app.py", 8)}


SHOW_THE_TIME_OF_DAY = """
import time
import boto3
table = boto3.resource("dynamodb").Table("Stock")

def handler(event, context):
    table.put_item(
        Item={"depot_id": "d-1", "blankets": 40, "seen": time.strftime("%H:%M:%S")}
    )
"""


def test_time_of_day_is_no_finding(scan):
    """A handler may write when it ran, and a redelivery runs later."""
    assert scan({"app": SHOW_THE_TIME_OF_DAY}) == 0


PRINT_RUPEES = """
import boto3
table = boto3.resource("dynamodb").Table("Stock")

def handler(event, context):
    print("\u20b940")
    table.put_item(Item={"depot_id": "d-1", "blankets": 40})
"""


def test_handler_may_print_what_the_code_page_lacks(tmp_path):
    """Lambda logs every character, so this is no reason for a handler to fail."""
    write_scan_project(tmp_path, {"app": PRINT_RUPEES})

    finished = subprocess.run(
        [sys.executable, "-m", "pytest", "--twice", "-q"],
        cwd=tmp_path,
        env=os.environ | {"PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
        capture_output=True,
        timeout=120,
        check=False,
    )

    assert finished.returncode == 0, finished.stdout


THREAD_WITHOUT_AN_END = """
import threading, time

def wait_for_ever():
    while True:
        try:
            time.sleep(0.2)
        except BaseException:
            pass

def handler(event, context):
    threading.Thread(target=wait_for_ever).start()
"""


def test_thread_without_an_end_does_not_keep_the_scan_open(tmp_path):
    write_scan_project(tmp_path, {"app": THREAD_WITHOUT_AN_END})
    command = (
        "from twice import runner; runner.THREAD_LIMIT_S = 0.2; "
        "from twice.cli import main; raise SystemExit(main(['scan']))"
    )

    finished = subprocess.run(
        [sys.executable, "-c", command],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
    )

    assert finished.returncode == 2
    assert "a thread of the handler that did not end" in finished.stdout
