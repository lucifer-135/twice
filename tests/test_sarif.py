import json
from pathlib import Path

from runs import bench_source, write_scan_project

from twice.classifier import Finding
from twice.cli import main
from twice.sarif import to_sarif

DOCS = Path(__file__).parent.parent / "docs" / "hazards"


def finding(tw_id="TW01", verdict="DUPLICATED", file="handlers\\app.py", line=12):
    return Finding(
        id=f"h-crash_after-warm-k1-v{line}",
        handler="h",
        tw_id=tw_id,
        secondary=[],
        verdict=verdict,
        resource="dynamodb:Stock",
        key=None,
        file=file,
        line=line,
        sentence="40 blankets taken out twice",
        schedule_id="h-crash_after-warm-k1",
    )


def test_sarif_has_rule_and_location():
    document = to_sarif([finding()])

    [run] = document["runs"]
    [result] = run["results"]
    assert document["version"] == "2.1.0"
    assert result["ruleId"] == "TW01"
    assert result["level"] == "error"
    location = result["locations"][0]["physicalLocation"]
    assert location["artifactLocation"]["uri"] == "handlers/app.py"
    assert location["region"]["startLine"] == 12
    assert [rule["id"] for rule in run["tool"]["driver"]["rules"]] == ["TW01"]
    assert "40 blankets taken out twice" in result["message"]["text"]


def test_risk_is_a_warning_and_unclassified_has_a_rule():
    document = to_sarif([finding("TW05", "RISK"), finding(None, "LOST", line=3)])

    [run] = document["runs"]
    assert [r["level"] for r in run["results"]] == ["warning", "error"]
    assert {rule["id"] for rule in run["tool"]["driver"]["rules"]} == {
        "TW05",
        "unclassified",
    }


def test_every_rule_link_points_to_a_hazard_page():
    ids = ["TW01", "TW02", "TW03", "TW04", "TW05", "TW06", "TW07a", "TW07b"]
    ids += ["TW08", "TW09", "TW10", "TW11"]

    rules = to_sarif([finding(tw_id) for tw_id in ids])["runs"][0]["tool"]["driver"]["rules"]

    for rule in rules:
        page = rule["helpUri"].rsplit("/", 1)[-1]
        assert (DOCS / page).is_file(), page


def test_scan_writes_sarif(tmp_path, restore_process):
    config = write_scan_project(tmp_path, {"tw01": bench_source("tw01_blanket_dispatch")})
    sarif = tmp_path / "out" / "twice.sarif"

    code = main(
        [
            "scan",
            "--config",
            str(config),
            "--out",
            str(tmp_path / "report"),
            "--sarif",
            str(sarif),
        ]
    )

    assert code == 1
    results = json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]["results"]
    assert {result["ruleId"] for result in results} == {"TW01"}
    assert all(r["locations"][0]["physicalLocation"]["region"]["startLine"] for r in results)


def test_paths_start_at_the_current_folder(tmp_path, monkeypatch, restore_process):
    """GitHub matches a path from the repository's root, where the workflow runs."""
    project = tmp_path / "service"
    project.mkdir()
    config = write_scan_project(project, {"tw01": bench_source("tw01_blanket_dispatch")})
    monkeypatch.chdir(tmp_path)
    out, sarif = tmp_path / "report", tmp_path / "twice.sarif"

    main(["scan", "--config", str(config), "--out", str(out), "--sarif", str(sarif)])

    results = json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]["results"]
    uris = {
        result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        for result in results
    }
    assert uris == {"service/tw01.py"}


def test_failed_scan_exports_no_old_findings(tmp_path, restore_process):
    config = write_scan_project(tmp_path, {"tw01": bench_source("tw01_blanket_dispatch")})
    out, sarif = tmp_path / "report", tmp_path / "twice.sarif"
    main(["scan", "--config", str(config), "--out", str(out)])

    code = main(
        ["scan", "nobody", "--config", str(config), "--out", str(out)]
        + ["--sarif", str(sarif)]
    )

    assert code == 2
    assert not sarif.exists()
