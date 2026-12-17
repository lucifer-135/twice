"""The ways in which Twice can make an invocation fail.

This module also runs inside Lambda, so it imports only the standard library.
"""

from dataclasses import dataclass
from enum import StrEnum


class FaultKind(StrEnum):
    CRASH_BEFORE = "crash_before"
    CRASH_AFTER = "crash_after"
    ERROR = "error"
    ERROR_AFTER_APPLY = "error_after_apply"
    # The runner acts on this one, because it belongs to no AWS call.
    CRASH_AT_END = "crash_at_end"
    TIMEOUT_AFTER = "timeout_after"
    PAUSE_AFTER = "pause_after"


@dataclass(frozen=True)
class Fault:
    """One failure, at AWS call number `call` (from 1) of an invocation."""

    kind: FaultKind
    invocation: str
    call: int | None = None
    pause_ms: int = 0


class TwiceCrash(BaseException):
    """The simulated death of the process.

    It is a BaseException so that a handler's `except Exception` cannot stop it,
    just as it could not stop a real crash.
    """
