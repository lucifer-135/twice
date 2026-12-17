"""Short ways to run a handler config in tests."""

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from twice.runner import run_clean, run_schedule
from twice.schedules import enumerate_schedules

BENCH = Path(__file__).parent.parent / "bench"
REQUEST = '{"request_id": "r-1001", "depot_id": "d-1", "quantity": 40}'
# From the other depot, so that each message changes an item of its own.
SECOND_REQUEST = '{"request_id": "r-1002", "depot_id": "d-2", "quantity": 40}'
CLOCK_START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")


def clean(cfg, days_later=0):
    start = CLOCK_START + timedelta(days=days_later)
    return run_clean(cfg, start, f"{cfg.name}-clean-{'b' if days_later else 'a'}")


def run(cfg, kind, env="warm", call=None):
    return run_schedule(find_schedule(cfg, kind, env, call), cfg, CLOCK_START)


def find_schedule(cfg, kind, env="warm", call=None):
    """Return the one enumerated schedule with this kind, environment and call."""
    suffix = f"-k{call}" if call else ""
    [schedule] = [
        schedule
        for schedule in enumerate_schedules(cfg, clean_call_count=call or 0)
        if schedule.id == f"{cfg.name}-{kind}-{env}{suffix}"
    ]
    return schedule


def write_scan_project(
    folder,
    sources,
    phrase="{delta} blankets taken out",
    messages=(REQUEST,),
    settings="",
):
    """Write a twice.toml with one handler for each source, on the bench depot.

    `settings` holds more lines for every handler, as they stand in twice.toml.
    """
    shutil.copy(BENCH / "setup_depot.py", folder)
    (folder / "messages.json").write_text(json.dumps(messages), encoding="utf-8")
    tables = []
    for name, source in sources.items():
        (folder / f"{name}.py").write_text(source, encoding="utf-8")
        tables.append(f"""
[handler.{name}]
entry = "{name}.py:handler"
setup = "setup_depot.py:create_resources"
messages = "messages.json"
phrases."dynamodb:Stock" = "{phrase}"
{settings}
""")
    config_path = folder / "twice.toml"
    config_path.write_text("".join(tables), encoding="utf-8")
    return config_path


def bench_source(name):
    return (BENCH / "handlers" / f"{name}.py").read_text(encoding="utf-8")


def read_json(*path_parts):
    return json.loads(Path(*path_parts).read_text(encoding="utf-8"))
