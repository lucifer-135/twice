"""The turnstile decides which of two deliveries may make its next AWS call."""

import threading

import pytest

from twice.faults import TwiceCrash
from twice.turnstile import Turnstile, interleavings, run_concurrent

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
                log.append(f"{name}-start")
                if callable(work):
                    return work(call)
                for number in range(1, work + 1):
                    call(number)
                return f"{name} is done"

            return invoke

        targets = {name: target(name, work) for name, work in invocations.items()}
        results = run_concurrent(targets, turnstile, timeout_s)
        return log, results

    return run


def calls(log):
    return [entry for entry in log if not entry.endswith("-start")]


def test_turnstile_follows_order(race):
    log, results = race(["i1", "i2", "i2", "i1"], i1=2, i2=2)

    assert calls(log) == ["i1-1", "i2-1", "i2-2", "i1-2"]
    assert results == {
        "i1": ("returned", "i1 is done"),
        "i2": ("returned", "i2 is done"),
    }


def test_turnstile_gates_code_before_first_call(race):
    """Python code before the first AWS call can read or change shared state too."""
    log, _ = race(["i2", "i1", "i1", "i2"], i1=2, i2=2)

    assert log[:3] == ["i2-start", "i2-1", "i1-start"]


def test_turnstile_skips_finished_invocation(race):
    log, results = race(["i1", "i1", "i2"], i1=1, i2=1)

    assert calls(log) == ["i1-1", "i2-1"]
    assert {outcome for outcome, _ in results.values()} == {"returned"}


def test_calls_beyond_the_order_run_in_arrival_order(race):
    """The second delivery can take a path that the clean run did not show."""
    log, results = race(["i1", "i2"], i1=2, i2=2)

    assert calls(log) == ["i1-1", "i2-1", "i1-2", "i2-2"]
    assert {outcome for outcome, _ in results.values()} == {"returned"}


@pytest.mark.parametrize("ending", [TwiceCrash, SystemExit])
def test_turnstile_releases_on_crash(race, ending):
    def crash(call):
        call(1)
        raise ending

    log, results = race(["i1", "i2", "i1", "i2"], i1=crash, i2=2)

    assert results["i1"][0] == "crashed"
    assert results["i2"] == ("returned", "i2 is done")
    assert calls(log) == ["i1-1", "i2-1", "i2-2"]


def test_an_exception_is_a_result(race):
    error = ValueError("no key")

    def fail(call):
        call(1)
        raise error

    _, results = race(["i1", "i2"], i1=fail, i2=1)

    assert results["i1"] == ("raised", error)
    assert results["i2"][0] == "returned"


def test_invocation_that_never_ends_is_hung(race):
    """Nothing may go on after the run, because then the mock of AWS is gone."""
    release = threading.Event()
    threads = []

    def wait(call):
        threads.append(threading.current_thread())
        call(1)
        release.wait()
        call(2)

    log, results = race(["i1", "i2"], timeout_s=0.2, i1=wait, i2=1)
    release.set()
    threads[0].join(TIMEOUT_S)

    assert results == {"i1": ("hung", None), "i2": ("hung", None)}
    assert log == ["i1-start", "i1-1"]
    assert not threads[0].is_alive()


def test_hung_invocation_is_stopped_outside_its_calls(race):
    """It can also be busy with code that never asks the turnstile."""
    threads = []

    def loop(call):
        threads.append(threading.current_thread())
        while True:
            pass

    _, results = race(["i1", "i2"], timeout_s=0.2, i1=loop, i2=1)
    threads[0].join(TIMEOUT_S)

    assert results["i1"] == ("hung", None)
    assert not threads[0].is_alive()


@pytest.mark.parametrize(
    ("first", "second", "total"),
    [(2, 2, 6), (3, 3, 20), (1, 3, 4), (1, 0, 1), (0, 0, 0)],
)
def test_interleavings_count(first, second, total):
    orders = interleavings(first, second, cap=100)

    assert len(orders) == total
    assert len({tuple(order) for order in orders}) == total
    for order in orders:
        assert (order.count("i1"), order.count("i2")) == (first, second)


def test_interleavings_start_with_the_fewest_switches():
    def rank(order):
        switches = sum(one != other for one, other in zip(order, order[1:]))
        return switches, order

    orders = interleavings(4, 3, cap=100)

    assert orders == sorted(orders, key=rank)
    assert orders[0] == ["i1"] * 4 + ["i2"] * 3


def test_interleavings_stop_at_the_cap():
    """All orders of 40 calls would not fit into memory."""
    orders = interleavings(20, 20, cap=5)

    assert len(orders) == 5
    assert orders[:2] == [
        ["i1"] * 20 + ["i2"] * 20,
        ["i2"] * 20 + ["i1"] * 20,
    ]


def test_third_order_of_two_calls_each_is_the_classic_race():
    """The IDs of schedules and the video rely on this position."""
    assert interleavings(2, 2, cap=3)[2] == ["i1", "i2", "i2", "i1"]
