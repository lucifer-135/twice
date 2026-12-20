"""A second delivery that writes another result over the first one."""

import json
from pathlib import Path

import pytest

from twice.cli import main

EXAMPLE = Path(__file__).parent.parent / "examples" / "import_list" / "twice.toml"


@pytest.fixture
def scan_example(tmp_path, restore_process):
    def scan(handler):
        code = main(
            ["scan", handler, "--config", str(EXAMPLE), "--out", str(tmp_path / "report")]
        )
        return code, *(
            json.loads((tmp_path / "report" / name).read_text(encoding="utf-8"))
            for name in ("findings.json", "groups.json")
        )

    return scan


def test_overwritten_summaries_are_one_bug_with_a_name(scan_example):
    """A crash can come before or after the summary is written."""
    code, findings, groups = scan_example("import_list")

    assert code == 1
    assert {finding["tw_id"] for finding in findings} == {"TW11"}
    assert {finding["verdict"] for finding in findings} == {"DUPLICATED", "DIVERGED"}
    [group] = groups
    assert sorted(group["members"]) == sorted(finding["id"] for finding in findings)
    lead = next(finding for finding in findings if finding["id"] == group["lead"])
    source = (EXAMPLE.parent / lead["file"]).read_text(encoding="utf-8")
    assert "put_item" in source.splitlines()[lead["line"] - 1]


def test_summary_of_the_message_alone_is_safe(scan_example):
    code, findings, groups = scan_example("import_list_fixed")

    assert (code, findings, groups) == (0, [], [])
