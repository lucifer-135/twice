import json
import re
import webbrowser
from dataclasses import asdict, fields
from pathlib import Path

import pytest
from runs import REQUEST, bench_source, read_json, write_scan_project

from twice import cli
from twice import scan as scan_module
from twice.classifier import Finding, FindingGroup
from twice.cli import main
from twice.faults import FaultKind
from twice.outcomes import Outcome
from twice.report import writer
from twice.report.writer import (
    clean_handlers,
    code_context,
    default_finding,
    message_fields,
    timeline,
    timeline_siblings,
    write_page,
    write_report,
)
from twice.schedules import (
    CONCURRENT,
    PARTIAL_BATCH,
    PRODUCER_RETRY,
    TWO_MESSAGES,
    MessageSpec,
    Schedule,
    Step,
)

PAGE_FILES = {"index.html", "app.js", "style.css", "data.js"}
DATA_KEYS = {
    "findings",
    "groups",
    "schedules",
    "outcomes",
    "coverage",
    "bench",
    "confirm",
    "clean",
    "default_finding",
    "intro",
}


def crash(handler, call, env="warm", kind=FaultKind.CRASH_AFTER):
    return Schedule(
        id=f"{handler}-{kind}-{env}-k{call}",
        handler=handler,
        kind=kind.value,
        env=env,
        messages=[MessageSpec("m1", 0, "m1-a")],
        steps=[
            Step("deliver", "i1", ["m1"]),
            Step("fault", "i1", kind=kind, call=call),
        ],
    )


def concurrent(handler, number):
    return Schedule(
        id=f"{handler}-concurrent-cold-o{number}",
        handler=handler,
        kind="concurrent",
        env="cold",
        messages=[MessageSpec("m1", 0, "m1-a")],
        steps=[Step("deliver", name, ["m1"]) for name in ("i1", "i2")],
        interleaving=["i1", "i2"],
    )


def finding(schedule, line=3):
    return Finding(
        id=f"{schedule.id}-v1",
        handler=schedule.handler,
        tw_id="TW01",
        secondary=[],
        verdict="DUPLICATED",
        resource="dynamodb:Stock",
        key='{"depot_id": "d-1"}',
        file="handler.py",
        line=line,
        sentence="40 blankets taken out twice",
        schedule_id=schedule.id,
    )


def outcome(schedule, verdicts=(), numbers=None):
    numbers = numbers or {"Stock d-1 blankets": 40}
    return Outcome(
        schedule_id=schedule.id,
        verdicts=list(verdicts),
        start={name: 80 for name in numbers},
        numbers=numbers,
        exactly_once=[],
        dlq_count=0,
        calls=[],
        deliveries=[],
        masked=[],
        multiset_tables=[],
    )


def by_id(*schedules):
    return {schedule.id: schedule for schedule in schedules}


def lead(schedule):
    return FindingGroup(finding(schedule), [f"{schedule.id}-v1"])


def read_data(folder):
    text = (folder / "data.js").read_text(encoding="utf-8")
    assert text.startswith("window.TWICE_DATA = ")
    return json.loads(text.removeprefix("window.TWICE_DATA = ").strip().rstrip(";"))


@pytest.fixture
def write(tmp_path):
    """Write a report with one faulty and one passing handler."""
    (tmp_path / "handler.py").write_text("1\n2\n3\n4\n5\n6\n", encoding="utf-8")
    bad, good = crash("bad", 1), crash("good", 1)

    def run(numbers=None, **options):
        out = tmp_path / "report"
        write_report(
            [finding(bad)],
            [lead(bad)],
            by_id(bad, good),
            {
                bad.id: outcome(bad, ["DUPLICATED"], numbers),
                good.id: outcome(good),
            },
            options.pop("coverage", {}),
            options.pop("bench", None),
            out,
            source_root=tmp_path,
            **options,
        )
        return out

    return run


def test_write_report_files(write):
    out = write(bench={"rows": []})

    assert PAGE_FILES | {"findings.json", "bench.json"} <= {
        path.name for path in out.iterdir()
    }
    assert (out / "schedules" / "bad-crash_after-warm-k1.json").is_file()
    assert (out / "outcomes" / "good-crash_after-warm-k1.json").is_file()
    [entry] = read_json(out, "findings.json")
    assert {field.name for field in fields(Finding)} <= set(entry)


def test_report_files_have_no_account_id(write):
    queue = "https://sqs.ap-south-1.amazonaws.com/123456789012/requests"

    out = write(numbers={queue: 1})

    written = [path for path in out.rglob("*") if path.is_file()]
    assert all(b"123456789012" not in path.read_bytes() for path in written)
    saved = read_json(out, "outcomes", "bad-crash_after-warm-k1.json")
    assert list(saved["numbers"]) == [queue.replace("123456789012", "<account>")]


def test_data_js_holds_report_data(write):
    data = read_data(write(coverage={"bad": "explored 1 of 1"}))

    assert DATA_KEYS <= set(data)
    assert data["intro"] is None
    assert data["coverage"] == {"bad": "explored 1 of 1"}
    assert data["clean"] == {"good": ["good-crash_after-warm-k1"]}
    assert data["default_finding"] == "bad-crash_after-warm-k1-v1"
    assert data["timelines"]["bad-crash_after-warm-k1"] == ["bad-crash_after-warm-k1"]
    assert data["timelines"].keys() == data["schedules"].keys()
    assert data["groups"] == [
        {
            "lead": "bad-crash_after-warm-k1-v1",
            "members": ["bad-crash_after-warm-k1-v1"],
        }
    ]


def test_intro_is_kept_as_html(write):
    assert read_data(write(intro="<h2>Judge this</h2>"))["intro"] == (
        "<h2>Judge this</h2>"
    )


def test_report_without_bench_and_coverage(write):
    out = write()

    assert not (out / "bench.json").exists()
    data = read_data(out)
    assert (data["bench"], data["coverage"]) == (None, {})


def test_message_fields_are_the_first_simple_values():
    body = {
        "request_id": "r-1001",
        "items": [1, 2],
        "quantity": 40,
        "urgent": True,
        "note": None,
        "depot_id": "d-1",
    }

    assert message_fields(json.dumps(body)) == {
        "request_id": "r-1001",
        "quantity": 40,
        "urgent": True,
    }
    assert message_fields("[1, 2]") == {}
    assert message_fields("hello") == {}


def test_page_has_the_fields_of_each_message(write):
    bodies = {"bad": ['{"id": "r-1", "queue": "123456789012"}', "plain text"]}

    out = write(messages=bodies)

    expected = {"bad": [{"id": "r-1", "queue": "<account>"}, {}]}
    assert read_json(out, "messages.json") == expected
    write_page(out)
    assert read_data(out)["messages"] == expected


def test_report_from_before_the_message_fields(write):
    out = write()
    (out / "messages.json").unlink()

    write_page(out)

    assert read_data(out)["messages"] == {}


def test_findings_json_has_context(write):
    [entry] = read_json(write(), "findings.json")

    assert entry["context"] == [[number, str(number)] for number in range(1, 6)]


@pytest.mark.parametrize(
    ("line", "numbers"), [(3, [1, 2, 3, 4, 5]), (1, [1, 2, 3]), (6, [4, 5, 6])]
)
def test_code_context_lines(tmp_path, line, numbers):
    file = tmp_path / "handler.py"
    file.write_text("a\n  b\nc\nd\ne\nf\n", encoding="utf-8")

    context = code_context(str(file), line, radius=2)

    assert [number for number, _ in context] == numbers
    assert (2, "  b") in context or line == 6


def test_code_context_of_missing_file(tmp_path):
    assert code_context(str(tmp_path / "gone.py"), 3) == []


def test_clean_handlers_excludes_unmodeled():
    bad, unmodeled, unfinished = crash("bad", 1), crash("odd", 1), crash("stuck", 1)
    good = [crash("good", call) for call in (1, 2, 10)]
    clean_run = Schedule("good-clean-a", "good", "clean", "warm", [], [])
    outcomes = {
        bad.id: outcome(bad, ["DUPLICATED"]),
        unmodeled.id: outcome(unmodeled, ["UNMODELED"]),
        clean_run.id: outcome(clean_run),
        **{schedule.id: outcome(schedule) for schedule in good},
    }

    clean = clean_handlers(
        [finding(bad)], by_id(bad, unmodeled, unfinished, clean_run, *good), outcomes
    )

    # Without an outcome, Twice itself failed in that schedule.
    assert clean == {"good": [schedule.id for schedule in good]}


def test_default_finding_has_most_crash_points():
    one = crash("one", 1)
    three = [crash("three", call) for call in (1, 2, 3)]
    also_three = [crash("also", call) for call in (1, 2, 3)]
    race = concurrent("race", 1)
    schedules = by_id(one, *three, *also_three, race)

    def opens_on(*leads):
        return default_finding([lead(schedule) for schedule in leads], schedules)

    assert opens_on(race, one, three[1]) == f"{three[1].id}-v1"
    assert opens_on(three[1], also_three[0]) == f"{three[1].id}-v1"
    assert opens_on(race) == f"{race.id}-v1"
    assert opens_on() is None


def test_timeline_siblings_for_blanket_crash():
    wanted = [crash("tw02", call) for call in range(1, 12)]
    others = [
        crash("tw02", 1, env="cold"),
        crash("tw02", 1, kind=FaultKind.CRASH_BEFORE),
        crash("tw01", 1),
    ]
    schedules = by_id(*others, *reversed(wanted))

    siblings = timeline_siblings(finding(wanted[1]), schedules)

    assert siblings == [schedule.id for schedule in wanted]


def test_timeline_siblings_of_a_race_and_of_a_duplicate():
    races = [concurrent("app", number) for number in (1, 2, 10)]
    duplicate = Schedule("app-duplicate-warm", "app", "duplicate", "warm", [], [])
    schedules = by_id(*reversed(races), duplicate)

    assert timeline_siblings(finding(races[0]), schedules) == [
        race.id for race in races
    ]
    assert timeline_siblings(finding(duplicate), schedules) == [duplicate.id]


def test_timeline_of_a_race_stays_short():
    """A page with hundreds of buttons would help nobody."""
    races = [concurrent("app", number) for number in range(1, 101)]
    schedules = by_id(*races)
    first = [race.id for race in races[:24]]

    assert timeline(races[0], schedules) == first
    assert timeline(races[49], schedules) == [*first, races[49].id]


def test_risk_of_the_clean_run_has_no_other_moment():
    runs = [Schedule(f"a-clean-{n}", "a", "clean", "warm", [], []) for n in "ab"]

    assert timeline_siblings(finding(runs[0]), by_id(*runs)) == ["a-clean-a"]


def test_timeline_of_a_crash_covers_every_moment():
    """A crash before call 2 is the same moment as a crash after call 1."""
    before = [crash("tw02", n, kind=FaultKind.CRASH_BEFORE) for n in (1, 2, 3)]
    after = [crash("tw02", n) for n in (1, 2, 3)]
    late = [crash("tw02", n, kind=FaultKind.TIMEOUT_AFTER) for n in (1, 2, 3)]
    schedules = by_id(*before, *after, *late, crash("tw02", 1, env="cold"))

    def ids(*chosen):
        return [schedule.id for schedule in chosen]

    assert timeline(after[1], schedules) == ids(before[0], *after)
    assert timeline(before[1], schedules) == ids(*before, after[2])
    assert timeline(late[1], schedules) == ids(*late)


def confirm_result(out, finding_id, local_faulted):
    (out / "confirm").mkdir(exist_ok=True)
    (out / "confirm" / f"{finding_id}.json").write_text(
        json.dumps({"finding_id": finding_id, "local_faulted": local_faulted}),
        encoding="utf-8",
    )


def test_page_shows_only_proofs_of_this_scan(write):
    """A proof stays on disk after a fix, but it says nothing about the new code."""
    out = write()
    current = "bad-crash_after-warm-k1-v1"
    confirm_result(out, current, {"Stock d-1 blankets": 40})
    confirm_result(out, "fixed-crash_after-warm-k1-v1", {"Stock d-1 blankets": 0})

    write_page(out)
    assert list(read_data(out)["confirm"]) == [current]

    confirm_result(out, current, {"Stock d-1 blankets": 0})
    write_page(out)
    assert read_data(out)["confirm"] == {}


def test_page_links_only_to_hazard_pages_that_exist(write):
    out = write()
    assert read_data(out)["hazards"] == []

    (out / "hazards").mkdir()
    (out / "hazards" / "TW02.html").write_text("", encoding="utf-8")
    write_page(out)

    assert read_data(out)["hazards"] == ["TW02"]


def test_page_access_basics(write):
    out = write()
    page = (out / "index.html").read_text(encoding="utf-8")
    style = (out / "style.css").read_text(encoding="utf-8")

    assert re.search(r'<html lang="en"', page)
    assert 'name="viewport"' in page
    assert "prefers-reduced-motion" in style


def test_page_has_the_required_texts(write):
    page = " ".join((write() / "index.html").read_text(encoding="utf-8").split())

    assert (
        "Outcomes come from Twice runs on the handler shown. Nothing runs in your "
        "browser." in page
    )
    assert (
        "Not affiliated with or endorsed by Amazon Web Services. AWS, Amazon SQS, AWS "
        "Lambda and Amazon DynamoDB are trademarks of Amazon.com, Inc. or its "
        "affiliates." in page
    )


def test_page_loads_nothing_from_other_sites(write):
    out = write()

    for name in ("index.html", "app.js", "style.css"):
        text = (out / name).read_text(encoding="utf-8")
        assert not re.search(r"(https?:)?//[a-z0-9-]+\.", text), name


def test_page_has_a_heading_for_every_kind_of_schedule():
    """A kind without one shows up on the page as "undefined"."""
    page = (Path(writer.__file__).parent / "static" / "app.js").read_text("utf-8")
    [headings] = re.findall(r"^const KINDS = \{\n(.*?)^\};", page, re.M | re.S)

    # `twice confirm` alone pauses a handler, so no schedule has that kind.
    planned = {kind.value for kind in FaultKind if kind != FaultKind.PAUSE_AFTER}
    planned |= {"duplicate", PARTIAL_BATCH, CONCURRENT, TWO_MESSAGES, PRODUCER_RETRY}
    assert set(re.findall(r"^  (\w+):", headings, re.M)) == planned


# The commands.


@pytest.fixture
def scanned(tmp_path, restore_process):
    def scan(sources):
        config = write_scan_project(tmp_path, sources)
        main(["scan", "--config", str(config), "--out", str(tmp_path / "report")])
        return tmp_path / "report"

    return scan


def test_scan_writes_the_page(scanned, capsys):
    out = scanned(
        {
            name: bench_source(name)
            for name in ("tw01_blanket_dispatch", "control_overwrite")
        }
    )

    data = read_data(out)
    assert PAGE_FILES <= {path.name for path in out.iterdir()}
    assert str(out / "index.html") in capsys.readouterr().out
    assert data["default_finding"] == "tw01_blanket_dispatch-crash_after-warm-k1-v1"
    assert list(data["clean"]) == ["control_overwrite"]
    assert data["messages"]["tw01_blanket_dispatch"] == [json.loads(REQUEST)]
    first = next(
        entry for entry in data["findings"] if entry["id"] == data["default_finding"]
    )
    assert [first["line"]] == [
        number for number, text in first["context"] if "update_item" in text
    ]


def test_handler_that_cannot_be_judged_is_not_clean(scanned):
    source = "import urllib.request\n\ndef handler(event, context):\n"
    source += "    urllib.request.urlopen('http://example.com')\n"

    data = read_data(scanned({"app": source}))

    assert data["clean"] == {}
    assert data["unmodeled"] == {"app": ["example.com:80"]}


def test_error_inside_twice_is_not_clean(scanned, monkeypatch):
    def fail(*arguments):
        raise RuntimeError("broken")

    monkeypatch.setattr(scan_module, "judge", fail)

    data = read_data(scanned({"app": bench_source("control_overwrite")}))

    assert data["clean"] == {}
    assert data["unmodeled"] == {"app": ["RuntimeError: broken"]}


def test_page_brings_its_fonts_and_their_licence(write):
    out = write()

    style = (out / "style.css").read_text(encoding="utf-8")
    fonts = re.findall(r'url\("([^"]+)"\)', style)
    licence = (out / "FONTS.txt").read_text(encoding="utf-8")
    assert len(fonts) == 3
    for font in fonts:
        assert (out / font).read_bytes().startswith(b"wOF2")
        assert font in licence
    assert "SIL OPEN FONT LICENSE" in licence


def test_page_compares_the_benchmark_with_simpler_tests(write):
    out = write(bench={"rows": [], "baseline": "twice"})
    assert read_data(out)["baselines"] == {}

    naive = {"rows": [{"case_id": "tw01", "detected": True}], "baseline": "naive"}
    (out / "bench-naive.json").write_text(json.dumps(naive), encoding="utf-8")
    write_page(out)

    assert read_data(out)["baselines"] == {"naive": naive}


def test_report_command_picks_up_newer_files(write, tmp_path, monkeypatch, capsys):
    out = write()
    # The source may be gone, for example when the report was copied.
    (tmp_path / "handler.py").unlink()
    (out / "bench.json").write_text('{"rows": []}', encoding="utf-8")
    intro = tmp_path / "intro.html"
    intro.write_text("<p>₹</p>", encoding="utf-8")
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)

    assert main(["report", "--out", str(out), "--intro", str(intro)]) == 0
    assert opened == []
    data = read_data(out)
    assert (data["bench"], data["intro"]) == ({"rows": []}, "<p>₹</p>")
    assert len(data["findings"][0]["context"]) == 5

    assert main(["report", "--out", str(out), "--open"]) == 0
    assert opened == [(out / "index.html").resolve().as_uri()]


def test_report_command_needs_a_scan_and_the_intro_file(write, tmp_path, capsys):
    assert main(["report", "--out", str(tmp_path / "nothing")]) == cli.CANNOT_JUDGE
    assert "twice scan" in capsys.readouterr().err

    missing = str(tmp_path / "gone.html")
    assert main(["report", "--out", str(write()), "--intro", missing]) == 2
    assert "gone.html" in capsys.readouterr().err


def test_groups_and_findings_survive_a_rewrite(write):
    out = write()
    before = read_data(out)

    write_page(out)

    assert read_data(out) == before
    assert before["findings"][0] == asdict(finding(crash("bad", 1))) | {
        "context": [[number, str(number)] for number in range(1, 6)]
    }


def test_proof_carries_its_evidence(write):
    out = write()
    current = "bad-crash_after-warm-k1-v1"
    confirm_result(out, current, {"Stock d-1 blankets": 40})
    (out / "evidence").mkdir()
    (out / "evidence" / f"{current}.json").write_text(
        json.dumps({"finding_id": current, "receive_counts": [1, 2]}), encoding="utf-8"
    )

    write_page(out)

    assert read_data(out)["confirm"][current]["evidence"]["receive_counts"] == [1, 2]
