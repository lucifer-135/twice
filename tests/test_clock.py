import time
from datetime import UTC, datetime, timedelta

from twice.clock import VirtualClock

START = datetime.fromisoformat("2026-12-17T08:00:00+05:30")


def test_clock_starts_at_the_given_time_and_stands_still():
    with VirtualClock(START) as clock:
        assert datetime.now(UTC) == START
        assert clock.now() == time.time() == START.timestamp()


def test_clock_advance_moves_time_and_datetime():
    with VirtualClock(START) as clock:
        seconds_before, datetime_before = time.time(), datetime.now(UTC)

        clock.advance(60)

        assert time.time() - seconds_before == 60
        assert datetime.now(UTC) - datetime_before == timedelta(seconds=60)
        assert clock.now() == START.timestamp() + 60


def test_clock_gives_back_real_time_on_exit():
    real_time = time.time()

    with VirtualClock(START) as clock:
        clock.advance(86_400)

    assert 0 <= time.time() - real_time < 60
