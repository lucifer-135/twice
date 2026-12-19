"""Runs two deliveries of a message at the same time, in an order that can be repeated.

Two free threads would meet at a different point in each run, so a race would show up
only by luck. Here one thread runs at a time, and the turn changes only at AWS calls.
What two Lambda environments share is what they read and write through AWS, so the
order of these calls decides how a race ends.
"""

import ctypes
import threading
from collections import deque
from collections.abc import Callable, Iterator
from itertools import islice

from twice.faults import TwiceCrash

OTHER = {"i1": "i2", "i2": "i1"}


class Turnstile:
    """Gives the turn to one invocation at a time.

    An invocation keeps the turn until it asks for the next one or is done, so its own
    code never runs beside that of the other. `order` names who makes each AWS call.
    The invocations may make fewer calls than that or more, because a race can change
    the path of a handler. Turns of an invocation that is done are left out, and calls
    beyond the order go to the one that has waited longest.
    """

    def __init__(self, order: list[str]) -> None:
        self._planned = deque(order)
        self._holder: str | None = None
        self._waiting: list[str] = []
        self._is_closed = False
        self._changed = threading.Condition()

    def enter(self, invocation: str) -> None:
        """Wait at the start of the handler until its first call is the next one.

        This does not use up the turn. Without it, code before the first call would
        run in both threads at once.
        """
        with self._changed:
            self._wait_for_turn(invocation)

    def before_call(self, invocation: str) -> None:
        """Give up the turn, and wait for the one that this call needs."""
        with self._changed:
            self._wait_for_turn(invocation)
            if self._planned:
                self._planned.popleft()

    def invocation_done(self, invocation: str) -> None:
        with self._changed:
            self._planned = deque(name for name in self._planned if name != invocation)
            self._release(invocation)

    def close(self) -> None:
        """End the run: whoever waits for a turn, now or later, crashes instead."""
        with self._changed:
            self._is_closed = True
            self._changed.notify_all()

    def _wait_for_turn(self, invocation: str) -> None:
        self._waiting.append(invocation)
        self._release(invocation)
        self._changed.wait_for(lambda: self._is_closed or self._is_next(invocation))
        self._waiting.remove(invocation)
        if self._is_closed:
            raise TwiceCrash(f"{invocation} was stopped, because the run is over")
        self._holder = invocation

    def _is_next(self, invocation: str) -> bool:
        candidates = self._planned or self._waiting
        return self._holder is None and candidates[0] == invocation

    def _release(self, invocation: str) -> None:
        if self._holder == invocation:
            self._holder = None
        self._changed.notify_all()


def run_concurrent(
    targets: dict[str, Callable[[], object]],
    turnstile: Turnstile,
    timeout_s: float = 30.0,
) -> dict[str, tuple[str, object]]:
    """Run each target in a thread of its own, and say how each one ended.

    The endings are ("returned", value), ("raised", exception), ("crashed", exception)
    and ("hung", None) for a target that was still running after the timeout.
    """
    endings: dict[str, tuple[str, object]] = {}

    def run(name: str, target: Callable[[], object]) -> None:
        try:
            turnstile.enter(name)
            endings[name] = ("returned", target())
        except Exception as error:
            endings[name] = ("raised", error)
        except BaseException as error:
            # TwiceCrash, or sys.exit() in the handler: on Lambda the process is gone.
            endings[name] = ("crashed", error)
        finally:
            turnstile.invocation_done(name)

    threads = {
        name: threading.Thread(target=run, args=(name, target), daemon=True)
        for name, target in targets.items()
    }
    for thread in threads.values():
        thread.start()
    for thread in threads.values():
        thread.join(timeout_s)
        if thread.is_alive():
            # The others have had the same time by now.
            timeout_s = 0

    hung = [name for name, thread in threads.items() if thread.is_alive()]
    if hung:
        turnstile.close()
    for name in hung:
        stop_thread(threads[name])
    return {name: ("hung", None) if name in hung else endings[name] for name in targets}


def stop_thread(thread: threading.Thread) -> None:
    """Raise TwiceCrash inside a running thread.

    The thread would outlive the run and its mock of AWS, and its next call could
    reach a real account. Python has no other way to end a thread from outside.
    """
    ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(thread.ident), ctypes.py_object(TwiceCrash)
    )


def interleavings(first_calls: int, second_calls: int, cap: int) -> list[list[str]]:
    """List up to `cap` orders in which two invocations can make their calls.

    The orders with the fewest changes of turn come first, because they are the
    easiest to follow in a report, and a capped list keeps those. Orders with equally
    many changes are sorted by name.
    """
    calls = {"i1": first_calls, "i2": second_calls}
    orders = (
        order
        for changes in range(first_calls + second_calls)
        for starter in ("i1", "i2")
        for order in _orders(starter, calls, changes)
    )
    return list(islice(orders, cap))


def _orders(
    current: str, calls_left: dict[str, int], changes: int
) -> Iterator[list[str]]:
    """Yield each order that starts with `current` and has this many changes of turn."""
    other = OTHER[current]
    own_calls, other_calls = calls_left[current], calls_left[other]
    # The turn goes to the other one, comes back, and so on. Each turn needs a call.
    own_later_turns, other_turns = changes // 2, (changes + 1) // 2
    if own_calls <= own_later_turns or other_calls < other_turns:
        return
    if changes == 0:
        if other_calls == 0:
            yield [current] * own_calls
        return

    # The last turn of an invocation has to take all the calls that it has left.
    shortest = 1 if own_later_turns else own_calls
    lengths = range(shortest, own_calls - own_later_turns + 1)
    # A longer row of i1 sorts before a shorter one, and for i2 it is the reverse.
    for length in reversed(lengths) if current == "i1" else lengths:
        left = {**calls_left, current: own_calls - length}
        for rest in _orders(other, left, changes - 1):
            yield [current] * length + rest
