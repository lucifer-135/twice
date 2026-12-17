"""Turns a finding into a test that fails until the handler is fixed."""

import json
from pathlib import Path

from twice.classifier import RISK, Finding
from twice.config import ConfigError, load_config
from twice.oracle import Violation
from twice.redact import redact_text
from twice.scan import HandlerScan, Scan, ScheduleFailure
from twice.schedules import Schedule, from_json, to_json

TEST_TEMPLATE = '''"""Twice finding {finding_id}: {sentence}"""

from pathlib import Path

from twice import replay


def test_twice_{name}():
    schedule = Path(__file__).with_name("{schedule_id}.json")
    assert replay(schedule, {config_path}) == []
'''


def run_saved_schedule(schedule_path: Path, config_path: Path) -> list[Violation]:
    """Run one schedule on the handler as it is now, for twice.replay."""
    schedule = from_json(schedule_path.read_text(encoding="utf-8"))
    config = load_config(config_path)
    if schedule.handler not in config.handlers:
        raise ConfigError(f"{config_path} has no handler.{schedule.handler}")

    scan = Scan()
    cfg = config.handlers[schedule.handler]
    handler_scan = HandlerScan(cfg, config.contracts, scan)
    # This makes the clean runs that the schedule is compared with.
    handler_scan.list_schedules()
    try:
        handler_scan.run(schedule)
    except ScheduleFailure:
        if scan.unmodeled_handlers:
            # An empty list would say that the handler is fixed.
            raise
    return scan.violations()


def write_regression_tests(scan: Scan, config_path: str, out_dir: Path) -> None:
    """Write a test for each bug. A RISK has none, because no schedule shows it."""
    for group in scan.groups:
        if group.lead.verdict != RISK:
            schedule = scan.schedules[group.lead.schedule_id]
            write_regression_test(group.lead, schedule, config_path, out_dir)


def write_regression_test(
    finding: Finding, schedule: Schedule, config_path: str, out_dir: Path
) -> Path:
    """Write the test and a copy of its schedule, and return the path of the test.

    The test needs `config_path` as the scan got it, so it runs in the same folder as
    the scan did.
    """
    folder = out_dir / "regression"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{schedule.id}.json").write_text(to_json(schedule), encoding="utf-8")

    name = finding.id.replace("-", "_")
    sentence = redact_text(finding.sentence)
    source = TEST_TEMPLATE.format(
        finding_id=finding.id,
        sentence=sentence.replace("\\", "\\\\").replace('"', '\\"'),
        name=name,
        schedule_id=schedule.id,
        # A JSON string is also a Python string.
        config_path=json.dumps(config_path, ensure_ascii=False),
    )
    path = folder / f"test_twice_{name}.py"
    path.write_text(source, encoding="utf-8")
    return path
