import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from runs import bench_source, read_json, write_scan_project

from twice import replay
from twice.classifier import Finding
from twice.cli import main
from twice.config import ConfigError
from twice.regress import write_regression_test
from twice.schedules import MessageSpec, Schedule, Step

pytest_plugins = ["pytester"]

EXAMPLE = Path(__file__).parent.parent / "examples" / "claims"
LEAD = "tw01-crash_after-warm-k1"
TEST_FILE = "test_twice_tw01_crash_after_warm_k1_v1.py"


@pytest.fixture
def scan(pytester, restore_process):
    """Run `twice scan` in a project, and return its regression folder."""

    def run(sources, **options):
        write_scan_project(pytester.path, sources, **options)
        main(["scan"])
        return pytester.path / "twice-report" / "regression"

    return run


def test_generated_test_fails_then_passes(scan, pytester):
    own_tests = pytester.mkdir("tests")

    folder = scan({"tw01": bench_source("tw01_blanket_dispatch")})

    assert {file.name for file in folder.iterdir()} == {TEST_FILE, f"{LEAD}.json"}
    assert list(own_tests.iterdir()) == []
    failed = pytester.runpytest(folder / TEST_FILE)
    failed.assert_outcomes(failed=1)
    failed.stdout.fnmatch_lines("*DUPLICATED*")

    fixed = bench_source("tw01_blanket_dispatch_fixed")
    (pytester.path / "tw01.py").write_text(fixed, encoding="utf-8")
    pytester.runpytest(folder / TEST_FILE).assert_outcomes(passed=1)


def test_concurrent_lead_is_earliest_interleaving(scan, pytester):
    """The test of a race replays the failing order with the fewest changes of turn."""
    race = bench_source("tw03_blanket_return_race")

    folder = scan({"tw03": race}, phrase="{delta} blankets put back")

    [schedule] = folder.glob("*.json")
    assert read_json(schedule)["interleaving"] == ["i1", "i2", "i2", "i1"]
    [test_file] = folder.glob("*.py")
    pytester.runpytest(test_file).assert_outcomes(failed=1)


def test_replay_conflict_schedule(pytester, restore_process):
    """A race of two messages is judged by both of their orders, as in the scan."""
    shutil.copytree(EXAMPLE, pytester.path, dirs_exist_ok=True)
    main(["scan", "claim_last_bundle"])
    folder = pytester.path / "twice-report" / "regression"
    schedule = folder / "claim_last_bundle-conflict-cold-o3.json"

    [violation] = replay(schedule, "twice.toml")

    assert (violation.verdict, violation.resource) == ("CONFLICT", "dynamodb:Stock")
    fixed = (EXAMPLE / "claim_last_bundle_fixed.py").read_text(encoding="utf-8")
    (pytester.path / "claim_last_bundle.py").write_text(fixed, encoding="utf-8")
    assert replay(schedule, "twice.toml") == []


def test_replay_names_a_second_message_that_is_gone(pytester, restore_process):
    shutil.copytree(EXAMPLE, pytester.path, dirs_exist_ok=True)
    main(["scan", "claim_last_bundle"])
    folder = pytester.path / "twice-report" / "regression"
    config = pytester.path / "twice.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("conflict_message", "# was"), encoding="utf-8")

    with pytest.raises(ConfigError, match="has no conflict_message"):
        replay(folder / "claim_last_bundle-conflict-cold-o3.json", "twice.toml")


def test_generated_test_says_what_it_guards(scan):
    folder = scan({"tw01": bench_source("tw01_blanket_dispatch")})

    assert (folder / TEST_FILE).read_text(encoding="utf-8").splitlines() == [
        '"""Twice finding tw01-crash_after-warm-k1-v1: 40 blankets taken out twice"""',
        "",
        "from pathlib import Path",
        "",
        "from twice import replay",
        "",
        "",
        "def test_twice_tw01_crash_after_warm_k1_v1():",
        f'    schedule = Path(__file__).with_name("{LEAD}.json")',
        '    assert replay(schedule, "twice.toml") == []',
    ]


def test_generated_test_is_python_whatever_the_names_hold(tmp_path):
    finding = Finding(
        id="app-duplicate-warm-v1",
        handler="app",
        tw_id="TW01",
        secondary=[],
        verdict="DUPLICATED",
        resource="dynamodb:Stock",
        key=None,
        file="app.py",
        line=1,
        sentence='Told "\\new depot" of 123456789012 twice, said """it"""',
        schedule_id="app-duplicate-warm",
    )
    schedule = Schedule(
        id="app-duplicate-warm",
        handler="app",
        kind="duplicate",
        env="warm",
        messages=[MessageSpec("m1", 0, "m1-a")],
        steps=[Step("deliver", "i1", ["m1"])],
    )

    file = write_regression_test(finding, schedule, "bench\\new.toml", tmp_path)

    source = file.read_text(encoding="utf-8")
    compile(source, str(file), "exec")
    assert '"bench\\\\new.toml"' in source
    # The user may publish the report folder.
    assert "123456789012" not in source


def test_risk_finding_has_no_regression_test(scan, pytester):
    folder = scan({"tw05": bench_source("tw05_messageid_dedup")})

    findings = read_json(pytester.path, "twice-report", "findings.json")
    [risk] = [finding for finding in findings if finding["verdict"] == "RISK"]
    # The producer retry proves the bug, and only that schedule gets a test.
    names = [path.name for path in folder.iterdir()]
    assert names
    assert not any(risk["schedule_id"] in name for name in names)
    assert all("producer_retry" in name for name in names if name.endswith(".json"))


def test_replay_refuses_a_handler_that_it_cannot_judge(scan, pytester):
    """No violation would read as a fixed handler."""
    folder = scan({"tw01": bench_source("tw01_blanket_dispatch")})
    source = "import urllib.request\n\ndef handler(event, context):\n"
    source += "    urllib.request.urlopen('http://example.com')\n"
    (pytester.path / "tw01.py").write_text(source, encoding="utf-8")

    with pytest.raises(Exception, match="UNMODELED: example.com:80"):
        replay(folder / f"{LEAD}.json")


def test_replay_names_a_handler_that_is_gone(scan, pytester):
    folder = scan({"tw01": bench_source("tw01_blanket_dispatch")})
    write_scan_project(pytester.path, {"other": "def handler(event, context): pass"})

    with pytest.raises(Exception, match="twice.toml has no handler.tw01"):
        replay(folder / f"{LEAD}.json")


def test_importing_twice_stays_cheap():
    """pytest imports this package in every project that has Twice installed."""
    code = "import sys, twice.plugin; assert 'boto3' not in sys.modules"

    subprocess.run([sys.executable, "-c", code], check=True)
