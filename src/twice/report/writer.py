"""Writes the report folder: the results as JSON files, and a page that shows them.

The page reads only data.js, because browsers refuse to load other files into a page
that was opened from disk.
"""

import json
import re
import shutil
from dataclasses import asdict
from pathlib import Path

from twice.classifier import Finding, FindingGroup
from twice.faults import FaultKind
from twice.outcomes import Outcome, write_redacted_json, write_run_files
from twice.redact import redact_strings
from twice.schedules import BASELINES, Schedule, from_json

STATIC_FILES = Path(__file__).parent / "static"
SHOWN_MESSAGE_FIELDS = 3
SHOWN_ORDERS = 24


def write_report(
    findings: list[Finding],
    groups: list[FindingGroup],
    schedules: dict[str, Schedule],
    outcomes: dict[str, Outcome],
    coverage: dict[str, str],
    bench: dict | None,
    out_dir: Path,
    intro: str | None = None,
    source_root: Path = Path(),
    messages: dict[str, list[str]] | None = None,
) -> None:
    """Write the results of a scan and the page.

    Each finding is saved with the code around its line, which the page cannot read.
    `source_root` is the folder that the files of the findings are relative to.
    `messages` maps each handler to the bodies of its sample messages.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        asdict(finding)
        | {"context": code_context(str(source_root / finding.file), finding.line)}
        for finding in findings
    ]
    write_redacted_json(out_dir / "findings.json", entries)
    write_redacted_json(
        out_dir / "groups.json",
        [{"lead": group.lead.id, "members": group.members} for group in groups],
    )
    write_redacted_json(out_dir / "coverage.json", coverage)
    fields = {
        handler: [message_fields(body) for body in bodies]
        for handler, bodies in (messages or {}).items()
    }
    write_redacted_json(out_dir / "messages.json", fields)
    if bench is not None:
        write_redacted_json(out_dir / "bench.json", bench)
    write_run_files(schedules, outcomes, out_dir)
    write_page(out_dir, intro)


def write_page(out_dir: Path, intro: str | None = None) -> None:
    """Write the page from the files in a report folder.

    This also picks up what came after the scan, such as a proof on AWS.
    """
    entries = _read(out_dir / "findings.json")
    findings = [
        Finding(**{name: value for name, value in entry.items() if name != "context"})
        for entry in entries
    ]
    group_entries = _read(out_dir / "groups.json")
    finding_by_id = {finding.id: finding for finding in findings}
    groups = [
        FindingGroup(finding_by_id[group["lead"]], group["members"])
        for group in group_entries
    ]
    schedules = {
        path.stem: from_json(path.read_text(encoding="utf-8"))
        for path in sorted((out_dir / "schedules").glob("*.json"))
    }
    outcomes = {
        path.stem: Outcome(**_read(path))
        for path in sorted((out_dir / "outcomes").glob("*.json"))
    }
    data = {
        "findings": entries,
        "groups": group_entries,
        "schedules": {name: asdict(one) for name, one in schedules.items()},
        "outcomes": {name: asdict(one) for name, one in outcomes.items()},
        "coverage": _read_if_present(out_dir / "coverage.json") or {},
        "bench": _read_if_present(out_dir / "bench.json"),
        "baselines": {
            name: table
            for name in BASELINES
            if (table := _read_if_present(out_dir / f"bench-{name}.json"))
        },
        "confirm": _read_proofs(out_dir / "confirm", finding_by_id, outcomes),
        "clean": clean_handlers(findings, schedules, outcomes),
        "unmodeled": _reasons_by_handler(
            _read_if_present(out_dir / "unmodeled.json") or {}, schedules
        ),
        "default_finding": default_finding(groups, schedules),
        "timelines": {
            name: timeline(schedule, schedules) for name, schedule in schedules.items()
        },
        "hazards": sorted(path.stem for path in (out_dir / "hazards").glob("*.html")),
        "messages": _read_if_present(out_dir / "messages.json") or {},
        "intro": intro,
    }
    text = json.dumps(redact_strings(data), ensure_ascii=False)
    (out_dir / "data.js").write_text(
        f"window.TWICE_DATA = {text};\n", encoding="utf-8"
    )
    for file in STATIC_FILES.iterdir():
        shutil.copyfile(file, out_dir / file.name)


def timeline_siblings(finding: Finding, schedules: dict[str, Schedule]) -> list[str]:
    """List the schedules that do the same at another moment, the finding's included."""
    return _same_at_other_moments(schedules[finding.schedule_id], schedules)


def timeline(schedule: Schedule, schedules: dict[str, Schedule]) -> list[str]:
    """List the moments that a visitor can choose for a schedule.

    A crash after call 1 is also the crash before call 2. So crashes after a call lack
    only the moment before the first one, and crashes before a call only the last one.
    """
    siblings = _same_at_other_moments(schedule, schedules)
    family = f"{schedule.handler}-{{}}-{schedule.env}-k{{}}"
    if schedule.kind == FaultKind.CRASH_AFTER:
        start = family.format(FaultKind.CRASH_BEFORE, 1)
        return [start] * (start in schedules) + siblings
    if schedule.kind == FaultKind.CRASH_BEFORE:
        end = family.format(FaultKind.CRASH_AFTER, len(siblings))
        return siblings + [end] * (end in schedules)
    if schedule.interleaving:
        # The first orders are the simplest ones.
        shown = siblings[:SHOWN_ORDERS]
        return shown if schedule.id in shown else [*shown, schedule.id]
    return siblings


def _same_at_other_moments(
    own: Schedule, schedules: dict[str, Schedule]
) -> list[str]:
    if own.interleaving is None and _fault_call(own) is None:
        return [own.id]
    return sorted(
        (
            schedule.id
            for schedule in schedules.values()
            if (schedule.handler, schedule.env, schedule.kind)
            == (own.handler, own.env, own.kind)
        ),
        key=_natural_order,
    )


def default_finding(
    groups: list[FindingGroup], schedules: dict[str, Schedule]
) -> str | None:
    """Choose the finding to open on: the one that leaves most to try out."""
    leads = [group.lead for group in groups]
    crashes = [
        lead
        for lead in leads
        if schedules[lead.schedule_id].kind == FaultKind.CRASH_AFTER
    ]
    if crashes:
        # max() returns the first one on a tie.
        return max(
            crashes, key=lambda lead: len(timeline_siblings(lead, schedules))
        ).id
    return leads[0].id if leads else None


def clean_handlers(
    findings: list[Finding],
    schedules: dict[str, Schedule],
    outcomes: dict[str, Outcome],
) -> dict[str, list[str]]:
    """Map each handler that passed everything to its schedules.

    The two runs without a fault are left out, because they test nothing. A schedule
    without an outcome could not be judged, so its handler did not pass.
    """
    not_clean = {finding.handler for finding in findings} | {
        schedule.handler
        for schedule in schedules.values()
        if schedule.id not in outcomes or outcomes[schedule.id].verdicts
    }
    clean: dict[str, list[str]] = {}
    for schedule_id in sorted(schedules, key=_natural_order):
        schedule = schedules[schedule_id]
        if schedule.handler not in not_clean and schedule.kind != "clean":
            clean.setdefault(schedule.handler, []).append(schedule_id)
    return clean


def message_fields(body: str) -> dict[str, str | float | bool]:
    """Return the first few simple values of a JSON message, which tell it apart.

    The rest of the message stays out of the report.
    """
    try:
        message = json.loads(body)
    except ValueError:
        return {}
    if not isinstance(message, dict):
        return {}
    simple = [
        (name, value)
        for name, value in message.items()
        if isinstance(value, str | int | float)
    ]
    return dict(simple[:SHOWN_MESSAGE_FIELDS])


def code_context(file: str, line: int, radius: int = 2) -> list[tuple[int, str]]:
    """Return a line of code and its neighbours, or nothing when the file is gone."""
    try:
        lines = Path(file).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    first = max(1, line - radius)
    return list(enumerate(lines[first - 1 : line + radius], start=first))


def _fault_call(schedule: Schedule) -> int | None:
    return next((step.call for step in schedule.steps if step.op == "fault"), None)


def _natural_order(schedule_id: str) -> list[tuple[str, int]]:
    """Sort k2 before k10."""
    return [
        (text, int(number or 0))
        for text, number in re.findall(r"(\D*)(\d*)", schedule_id)
    ]


def _read_proofs(
    folder: Path, findings: dict[str, Finding], outcomes: dict[str, Outcome]
) -> dict[str, dict]:
    """Read the AWS runs whose local side is still what the last scan found.

    Other files are from before a change of the handler and prove nothing about it.
    """
    proofs = {}
    for path in sorted(folder.glob("*.json")):
        proof, finding = _read(path), findings.get(path.stem)
        if finding is None:
            continue
        if proof["local_faulted"] == outcomes[finding.schedule_id].numbers:
            evidence = folder.parent / "evidence" / path.name
            if evidence.is_file():
                proof["evidence"] = _read(evidence)
            proofs[finding.id] = proof
    return proofs


def _reasons_by_handler(
    unmodeled: dict[str, list[str]], schedules: dict[str, Schedule]
) -> dict[str, list[str]]:
    reasons: dict[str, list[str]] = {}
    for schedule_id, targets in unmodeled.items():
        known = reasons.setdefault(schedules[schedule_id].handler, [])
        known += [target for target in targets if target not in known]
    return reasons


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _read_if_present(path: Path):
    return _read(path) if path.is_file() else None
