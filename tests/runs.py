"""Short ways to run a handler config in tests."""

from datetime import datetime, timedelta

from twice.runner import run_clean, run_schedule
from twice.schedules import enumerate_schedules

CLOCK_START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")


def clean(cfg, days_later=0):
    start = CLOCK_START + timedelta(days=days_later)
    return run_clean(cfg, start, f"{cfg.name}-clean-{'b' if days_later else 'a'}")


def run(cfg, kind, env="warm", call=None):
    """Run the one enumerated schedule with this kind, environment and call."""
    suffix = f"-k{call}" if call else ""
    [schedule] = [
        schedule
        for schedule in enumerate_schedules(cfg, clean_call_count=call or 0)
        if schedule.id == f"{cfg.name}-{kind}-{env}{suffix}"
    ]
    return run_schedule(schedule, cfg, CLOCK_START)
