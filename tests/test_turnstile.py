"""The turnstile decides which of two deliveries may make its next AWS call."""

import threading

import pytest

from twice.faults import TwiceCrash

turnstile_module = pytest.importorskip(
    "twice.turnstile", reason="twice/turnstile.py does not exist yet"
)
Turnstile = turnstile_module.Turnstile
interleavings = turnstile_module.interleavings
run_concurrent = turnstile_module.run_concurrent

# Long enough for a slow machine, and short enough to notice a wait that never ends.
TIMEOUT_S = 2.0


@pytest.fixture
def race():
    """Run invocations that write down each call, and return the log and the results.

    Each invocation is given by its number of calls, or by a function that gets
    `call` and makes the calls itself.
    """

    def run(order, timeout_s=TIMEOUT_S, **invocations):
        turnstile = Turnstile(order)
        log = []

        def target(name, work):
            def call(number):
                turnstile.before_call(name)
                log.append(f"{name}-{number}")

            def invoke():
                turnstile.enter(name)
                log.append(f"{name}-start")
                try:
                    if callable(work):
                        return work(call)
                    for number in range(1, work + 1):
                        call(number)
                    return f"{name} is done"
                finally:
                    turnstile.invocation_done(name)

            return invoke

        targets = {name: target(name, work) for name, work in invocations.items()}
        results = run_concurrent(targets, turnstile, timeout_s)
        return log, results, turnstile

    return run


def calls(log):
    return [entry for entry in log if not entry.endswith("-start")]


def test_turnstile_follows_order(race):
    log, results, turnstile = race(["i1", "i2", "i2", "i1"], i1=2, i2=2)

    assert calls(log) == ["i1-1", "i2-1", "i2-2", "i1-2"]
    assert turnstile.realised == ["i1", "i2", "i2", "i1"]
    assert results == {
        "i1": ("returned", "i1 is done"),
        "i2": ("returned", "i2 is done"),
    }


def test_turnstile_gates_code_before_first_call(race):
    """Python code before the first AWS call can read or change shared state too."""
    log, _, _ = race(["i2", "i1", "i1", "i2"], i1=2, i2=2)

    assert log[:3] == ["i2-start", "i2-1", "i1-start"]


def test_turnstile_skips_finished_invocation(race):
    log, results, _ = race(["i1", "i1", "i2"], i1=1, i2=1)

    assert calls(log) == ["i1-1", "i2-1"]
    assert {outcome for outcome, _ in results.values()} == {"returned"}


def test_calls_beyond_the_order_still_run(race):
    """The second delivery can take a path that the clean run did not show."""
    log, results, turnstile = race(["i1", "i2"], i1=2, i2=2)

    assert sorted(calls(log)) == ["i1-1", "i1-2", "i2-1", "i2-2"]
    assert calls(log)[:2] == ["i1-1", "i2-1"]
    assert sorted(turnstile.realised) == ["i1", "i1", "i2", "i2"]
    assert {outcome for outcome, _ in results.values()} == {"returned"}


def test_turnstile_releases_on_crash(race):
    def crash(call):
        call(1)
        raise TwiceCrash

    log, results, _ = race(["i1", "i2", "i1", "i2"], i1=crash, i2=2)

    assert results["i1"][0] == "crashed"
    assert results["i2"] == ("returned", "i2 is done")
    assert calls(log) == ["i1-1", "i2-1", "i2-2"]


def test_an_exception_is_a_result(race):
    error = ValueError("no key")

    def fail(call):
        call(1)
        raise error

    _, results, _ = race(["i1", "i2"], i1=fail, i2=1)

    assert results["i1"] == ("raised", error)
    assert results["i2"][0] == "returned"


def test_invocation_that_never_ends_is_hung(race):
    release = threading.Event()

    def wait(call):
        call(1)
        release.wait()

    try:
        _, results, _ = race(["i1", "i2"], timeout_s=0.5, i1=wait, i2=1)
    finally:
        release.set()

    assert results["i1"][0] == "hung"


@pytest.mark.parametrize(
    ("first", "second", "total"), [(2, 2, 6), (3, 3, 20), (1, 0, 1)]
)
def test_interleavings_count(first, second, total):
    orders, counted = interleavings(first, second)

    assert (len(orders), counted) == (total, total)
    assert len({tuple(order) for order in orders}) == total
    for order in orders:
        assert (order.count("i1"), order.count("i2")) == (first, second)


def test_interleavings_start_with_the_fewest_switches():
    def count_switches(order):
        return sum(one != other for one, other in zip(order, order[1:], strict=False))

    orders, total = interleavings(3, 3, cap=5)

    assert (len(orders), total) == (5, 20)
    assert [count_switches(order) for order in orders] == [1, 1, 2, 2, 2]
    assert orders[0] == ["i1", "i1", "i1", "i2", "i2", "i2"]


def test_third_order_of_two_calls_each_is_the_classic_race():
    """The IDs of schedules and the video rely on this position."""
    orders, _ = interleavings(2, 2)

    assert orders[2] == ["i1", "i2", "i2", "i1"]
