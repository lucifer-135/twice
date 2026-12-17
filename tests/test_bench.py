import json
import os
import sys

import pytest
from runs import BENCH, bench_source

from twice import bench
from twice.bench import BenchCase, BenchRow, BenchTable, load_specs, run_bench, score
from twice.classifier import Finding
from twice.cli import main

SPECS = BENCH / "specs.yaml"
HAZARDS = [
    "tw01",
    "tw02",
    "tw03",
    "tw04",
    "tw05",
    "tw06",
    "tw07a",
    "tw07b",
    "tw08",
    "tw09",
    "pt_1038",
    "pt_4759",
]
CONTROLS = [
    "tw01_fixed",
    "tw03_fixed",
    "tw05_business_key_fixed",
    "rbif_correct",
    "powertools_correct",
    "control_overwrite",
]


@pytest.fixture(scope="module")
def rows():
    """Run the benchmark once for each baseline, and find its rows by case."""
    tables = {}
    modules, path = dict(sys.modules), list(sys.path)

    def run(baseline):
        if baseline not in tables:
            table = run_bench(SPECS, baseline)
            tables[baseline] = {row.case_id: row for row in table.rows}
        return tables[baseline]

    yield run
    sys.modules.clear()
    sys.modules.update(modules)
    sys.path[:] = path


@pytest.fixture
def write_specs(tmp_path):
    """Write a small benchmark with one case, built on a bench handler."""

    def write(source, **case):
        (tmp_path / "bench").mkdir()
        (tmp_path / "bench" / "app.py").write_text(source, encoding="utf-8")
        (tmp_path / "bench" / "setup_depot.py").write_text(
            (BENCH / "setup_depot.py").read_text(encoding="utf-8"), encoding="utf-8"
        )
        request = {"request_id": "r-1001", "depot_id": "d-1", "quantity": 40}
        document = {
            "defaults": {
                "setup": "setup_depot.py:create_resources",
                "bodies": [request],
                "settings": {},
            },
            "cases": [{"id": "case", "handler": "app.py:handler"} | case],
        }
        specs = tmp_path / "bench" / "specs.yaml"
        # YAML reads JSON as well.
        specs.write_text(json.dumps(document), encoding="utf-8")
        return specs

    return write


def finding(verdict="LOST", resource="dynamodb:Stock", tw_id="TW02"):
    return Finding(
        id="case-crash_after-warm-k1-v1",
        handler="case",
        tw_id=tw_id,
        secondary=[],
        verdict=verdict,
        resource=resource,
        key=None,
        file="app.py",
        line=1,
        sentence="Never happened: 40 blankets taken out",
        schedule_id="case-crash_after-warm-k1",
    )


def case(**values):
    defaults = {
        "id": "case",
        "handler": "app.py:handler",
        "setup": "setup_depot.py:create_resources",
        "bodies": ["{}"],
        "settings": {},
        "expected_tw": "TW02",
        "expected_verdict": "LOST",
        "expected_resource": "dynamodb:Stock",
    }
    return BenchCase(**(defaults | values))


CONTROL = {"expected_tw": None, "expected_verdict": None, "expected_resource": None}


def test_specs_count():
    cases = load_specs(SPECS)

    hazards = [case for case in cases if case.expected_tw]
    controls = [case for case in cases if not case.expected_tw]
    assert [case.id for case in hazards] == HAZARDS
    assert [case.id for case in controls] == CONTROLS
    for hazard in hazards:
        assert hazard.expected_resource
        assert hazard.expected_verdict in ("DUPLICATED", "LOST", "RISK")


def test_bench_meets_check(rows):
    table = rows("twice")

    assert sum(table[name].detected for name in HAZARDS) >= 9
    assert [name for name in CONTROLS if table[name].false_positive] == []


def test_twice_names_every_bug_that_it_finds(rows):
    table = rows("twice")

    found = [name for name in HAZARDS if table[name].detected]
    assert [name for name in found if not table[name].classified] == []
    # A miss stays in the table, with its reason.
    assert all(table[name].note for name in HAZARDS if name not in found)


def test_every_control_is_judged(rows):
    """A control that did not run would look like one without a false alarm."""
    assert {name: rows("twice")[name].note for name in CONTROLS} == dict.fromkeys(
        CONTROLS, ""
    )


def test_naive_baseline_misses_concurrency(rows):
    assert not rows("naive")["tw03"].detected
    assert not rows("naive")["tw04"].detected


def test_invocation_baseline_misses_mid_handler(rows):
    assert not rows("invocation")["tw02"].detected
    assert not rows("invocation")["tw06"].detected


def test_naive_baseline_scores_tw01(rows):
    assert rows("naive")["tw01"].detected


def test_baselines_skip_messageid_check(rows):
    assert not rows("naive")["tw05"].detected
    assert not rows("invocation")["tw05"].detected


def test_invocation_baseline_detects_without_tw_id(rows):
    for name in ("tw04", "tw07a"):
        row = rows("invocation")[name]
        assert (row.detected, row.classified) == (True, False)


def test_powertools_knows_a_request_after_a_crash_at_the_end(rows):
    """Its record is complete then, so the second delivery changes nothing."""
    assert rows("invocation")["tw08"].found_tw is None


def test_naive_baseline_detects_late_duplicate(rows):
    """The duplicate arrives after the visibility timeout, when the record is gone."""
    assert rows("naive")["tw09"].detected


def test_bug_counts_when_verdict_and_resource_match():
    row = score(case(), [finding(tw_id="TW08")])

    assert row == BenchRow("case", "TW02", "TW08", True, False, False, "")


@pytest.mark.parametrize(
    "other", [finding(verdict="DUPLICATED"), finding(resource="dynamodb:Requests")]
)
def test_another_finding_is_not_the_bug(other):
    row = score(case(), [other])

    assert (row.detected, row.classified) == (False, True)
    assert row.note == "No run showed LOST on dynamodb:Stock"


def test_any_finding_on_a_control_is_a_false_alarm():
    row = score(case(**CONTROL), [finding()])

    assert (row.false_positive, row.detected, row.found_tw) == (True, False, "TW02")
    assert row.note == "Never happened: 40 blankets taken out"


def test_clean_control_has_no_note():
    assert score(case(**CONTROL), []) == BenchRow(
        "case", None, None, False, False, False, ""
    )


def test_handler_that_twice_cannot_judge_is_a_miss_with_a_reason(
    write_specs, restore_process
):
    source = "import urllib.request\n\ndef handler(event, context):\n"
    source += "    urllib.request.urlopen('http://example.com')\n"
    specs = write_specs(
        source,
        expected_tw="TW01",
        expected_verdict="DUPLICATED",
        expected_resource="dynamodb:Stock",
    )

    [row] = run_bench(specs).rows

    assert (row.detected, row.note) == (False, "Not judged: example.com:80")


def test_handler_that_never_works_is_a_miss_with_a_reason(write_specs, restore_process):
    specs = write_specs("def handler(event, context): raise ValueError('no key')")

    [row] = run_bench(specs).rows

    assert "fails without any fault" in row.note


def test_missing_environment_is_a_miss_with_a_reason(write_specs):
    specs = write_specs(bench_source("tw01_blanket_dispatch"), python_env="old")

    [row] = run_bench(specs).rows

    assert not row.detected
    assert row.note == "Not run: there is no environment envs/old"


def test_case_with_its_own_environment_runs_there(write_specs, tmp_path, monkeypatch):
    specs = write_specs(
        bench_source("tw01_blanket_dispatch"),
        python_env="old",
        expected_tw="TW01",
        expected_verdict="DUPLICATED",
        expected_resource="dynamodb:Stock",
    )
    folder, name = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
    interpreter = tmp_path / "envs" / "old" / folder / name
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    started = []
    run = bench.subprocess.run

    def run_here(command, **options):
        started.append(command[0])
        return run([sys.executable, *command[1:]], **options)

    monkeypatch.setattr(bench.subprocess, "run", run_here)

    [row] = run_bench(specs, "naive").rows

    assert started == [str(interpreter)]
    assert row == BenchRow("case", "TW01", "TW01", True, True, False, "")


def test_case_that_stops_its_environment_is_a_miss_with_a_reason(
    write_specs, tmp_path, monkeypatch
):
    specs = write_specs("import no_such_package", python_env="old")
    monkeypatch.setattr(bench, "_interpreter", lambda *_: sys.executable)

    [row] = run_bench(specs).rows

    assert row.note == (
        "Not run: ModuleNotFoundError: No module named 'no_such_package'"
    )


def test_table_as_markdown():
    table = BenchTable(
        rows=[
            BenchRow("tw01", "TW01", "TW01", True, True, False, ""),
            BenchRow("tw03", "TW03", None, False, False, False, "a | b"),
            BenchRow("tw01_fixed", None, None, False, False, False, ""),
        ],
        baseline="twice",
    )

    assert table.to_markdown().splitlines() == [
        "| Case | Bug in it | Found | Named as | False alarm | Note |",
        "|---|---|---|---|---|---|",
        "| tw01 | TW01 | yes | TW01 |  |  |",
        "| tw03 | TW03 | no | none |  | a \\| b |",
        "| tw01_fixed | none |  |  | no |  |",
        "",
        "Found 1 of 2 known bugs, named 1 of 2 correctly, "
        "and raised 0 false alarms on 1 correct handler. "
        "Measured on this benchmark only.",
    ]


def test_bench_command_saves_each_baseline_in_its_own_file(
    write_specs, tmp_path, restore_process, capsys
):
    specs = write_specs(
        bench_source("tw01_blanket_dispatch"),
        expected_tw="TW01",
        expected_verdict="DUPLICATED",
        expected_resource="dynamodb:Stock",
    )
    out = tmp_path / "report"
    options = ["--specs", str(specs), "--out", str(out)]

    assert main(["bench", *options]) == 0
    assert main(["bench", *options, "--baseline", "naive"]) == 0

    for name, baseline in (("bench.json", "twice"), ("bench-naive.json", "naive")):
        saved = json.loads((out / name).read_text(encoding="utf-8"))
        assert saved["baseline"] == baseline
        assert saved["rows"][0]["detected"] is True
    assert "Found 1 of 1 known bug" in capsys.readouterr().out


def test_bench_command_without_specs(tmp_path, capsys):
    assert main(["bench", "--specs", str(tmp_path / "no.yaml")]) == 2
    assert "there is no file" in capsys.readouterr().err
