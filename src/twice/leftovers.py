"""Keeps a handler from going on after its delivery is over.

A handler can start a thread that nobody waits for, or never come to an end. After a
run the simulated AWS is gone, so a call that came then could reach a real account.
"""

import os
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import thread as thread_pool
from contextlib import contextmanager
from functools import wraps

from botocore.client import BaseClient

from twice.faults import TwiceCrash
from twice.turnstile import stop_thread

CANNOT_JUDGE = 2

_stopped_threads: set[threading.Thread] = set()
_stderr_copy: int | None = None


def wait_for_threads(known: set[threading.Thread], limit_s: float) -> set:
    """Wait for the threads that are not known, and return those that go on."""
    deadline = time.perf_counter() + limit_s
    leftover = set(threading.enumerate()) - known - {threading.current_thread()}
    for thread in leftover:
        while thread.is_alive() and not _is_idle_pool_worker(thread):
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            # In short steps, because a worker of a pool becomes idle but does not end.
            thread.join(min(remaining, 0.01))
    return {
        thread
        for thread in leftover
        if thread.is_alive() and not _is_idle_pool_worker(thread)
    }


def _is_idle_pool_worker(thread: threading.Thread) -> bool:
    """Say whether a thread waits for work that a ThreadPoolExecutor gives it."""
    frame = sys._current_frames().get(thread.ident)
    return (
        frame is not None
        and frame.f_code.co_filename == thread_pool.__file__
        and frame.f_code.co_name == "_worker"
    )


def stop_for_good(threads: set[threading.Thread]) -> None:
    """Stop threads, and refuse their AWS calls in case they go on all the same.

    A bare `except` in the thread can swallow the stop. Call this while no recorder
    is active, because a recorder puts back what it found at its start.
    """
    if not threads:
        return
    if not _stopped_threads:
        _refuse_calls_of_stopped_threads()
    _stopped_threads.update(threads)
    for thread in threads:
        stop_thread(thread)


def _refuse_calls_of_stopped_threads() -> None:
    original = BaseClient._make_api_call

    @wraps(original)
    def make_api_call(client, operation_name, api_params):
        if threading.current_thread() in _stopped_threads:
            raise TwiceCrash("the run of this thread is over")
        return original(client, operation_name, api_params)

    BaseClient._make_api_call = make_api_call


@contextmanager
def daemon_threads() -> Iterator[None]:
    """Let threads that start in this block not keep the process open.

    A thread takes this setting over from the one that starts it. Python has no
    public way to change it for a thread that runs, such as the main one.
    """
    thread = threading.current_thread()
    was_daemon = thread._daemonic
    thread._daemonic = True
    try:
        yield
    finally:
        thread._daemonic = was_daemon


def keep_stderr() -> None:
    """Note where messages go, before pytest starts to capture what is printed."""
    global _stderr_copy
    if _stderr_copy is None:
        _stderr_copy = os.dup(2)


@contextmanager
def time_limit(handler: str, limit_s: float) -> Iterator[None]:
    """End the whole process when this block takes longer.

    Nothing gentler works: a handler that retries for ever behind a bare `except`
    swallows every exception that could stop it.
    """
    timer = threading.Timer(limit_s, _end_process, [handler, limit_s])
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()


def _end_process(handler: str, limit_s: float) -> None:
    message = (
        f"twice: {handler} did not end within {limit_s:g} s, so the scan stopped "
        "without a report. A loop that retries behind a bare `except:` can do this, "
        "because it also swallows the simulated crash; catch `Exception` there.\n"
    )
    os.write(2 if _stderr_copy is None else _stderr_copy, message.encode())
    os._exit(CANNOT_JUDGE)
