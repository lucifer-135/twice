"""Write findings as SARIF 2.1.0, the format that GitHub code scanning reads."""

import json
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from twice.classifier import Finding
from twice.config import TwiceConfig

SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
INFORMATION_URI = "https://github.com/lucifer-135/twice"
UNCLASSIFIED = "unclassified"
HAZARD_NAMES = {
    "TW01": "Effect repeated on redelivery",
    "TW02": "Marked as done before the effect",
    "TW03": "Read, then write, race",
    "TW04": "Duplicate check kept in memory",
    "TW05": "Duplicate check keyed on the SQS messageId",
    "TW06": "Notice sent before the commit",
    "TW07a": "Whole batch replayed",
    "TW07b": "Failure not reported, message deleted",
    "TW08": "Powertools record left in progress",
    "TW09": "Idempotency record expires too early",
    "TW10": "Two messages use the same old value",
    "TW11": "Second delivery writes another result",
}


def to_sarif(findings: list[Finding]) -> dict:
    """One result for each finding, with the hazard ID as its rule.

    A RISK is a warning, because no schedule showed it; every other finding is an
    error, because a schedule did.
    """
    rule_ids = sorted({finding.tw_id or UNCLASSIFIED for finding in findings})
    return {
        "$schema": SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "Twice",
                        "version": _twice_version(),
                        "informationUri": INFORMATION_URI,
                        "rules": [_rule(rule_id) for rule_id in rule_ids],
                    }
                },
                "results": [_result(finding) for finding in findings],
            }
        ],
    }


def write_sarif(report_dir: Path, config: TwiceConfig, path: Path) -> None:
    """Write the findings of the scan in a report folder to one SARIF file.

    A finding names its file from the handler's folder. GitHub looks for it from the
    repository's root, which is the current folder in a workflow.
    """
    entries = json.loads((report_dir / "findings.json").read_text(encoding="utf-8"))
    findings = [
        Finding(**{name: value for name, value in entry.items() if name != "context"})
        for entry in entries
    ]
    findings = [
        replace(
            finding,
            file=_from_current_folder(
                config.handlers[finding.handler].project_root / finding.file
            ),
        )
        for finding in findings
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(to_sarif(findings), indent=2, ensure_ascii=False)
    path.write_text(text + "\n", encoding="utf-8")


def _from_current_folder(file: Path) -> str:
    file = file.resolve()
    current = Path.cwd().resolve()
    return (file.relative_to(current) if file.is_relative_to(current) else file).as_posix()


def _rule(rule_id: str) -> dict:
    name = HAZARD_NAMES.get(rule_id, "Effect lost or doubled, not classified")
    rule = {"id": rule_id, "shortDescription": {"text": name}}
    if rule_id in HAZARD_NAMES:
        rule["helpUri"] = f"{INFORMATION_URI}/blob/main/docs/hazards/{rule_id}.md"
    return rule


def _result(finding: Finding) -> dict:
    return {
        "ruleId": finding.tw_id or UNCLASSIFIED,
        "level": "warning" if finding.verdict == "RISK" else "error",
        "message": {
            "text": f"{finding.sentence} ({finding.verdict} on {finding.resource}, "
            f"schedule {finding.schedule_id})"
        },
        "partialFingerprints": {"twiceFindingId": finding.id},
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": finding.file.replace("\\", "/")},
                    "region": {"startLine": max(finding.line, 1)},
                }
            }
        ],
    }


def _twice_version() -> str:
    try:
        return version("twice-sqs")
    except PackageNotFoundError:
        return "0.0.0"
