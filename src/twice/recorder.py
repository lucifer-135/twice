"""Records every AWS call that a handler makes, and injects faults around them.

This module also runs inside Lambda, so it imports only the standard library and
botocore.
"""

import inspect
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache, partial
from pathlib import Path
from typing import Protocol

from botocore.client import BaseClient
from botocore.exceptions import ClientError

from twice.faults import Fault, FaultKind, TwiceCrash

NOT_PROJECT_FOLDERS = {".venv", "envs", "site-packages"}


@dataclass
class CallRecord:
    """One AWS call. `index` counts from 1 within its invocation.

    `unprocessed_items` holds the part of a BatchWriteItem that DynamoDB refused.
    `region` is that of the client, which a handler can set by itself.
    """

    invocation: str
    index: int
    service: str
    operation: str
    params: dict
    file: str
    line: int
    via_powertools: bool
    applied: bool = False
    error: str | None = None
    unprocessed_items: dict = field(default_factory=dict)
    region: str | None = None


class Gate(Protocol):
    """Decides when each of several concurrent invocations may go on."""

    def before_call(self, invocation: str) -> None: ...


_shared_invocation: str | None = None
_thread_invocation = threading.local()


def set_current_invocation(invocation: str | None, shared: bool = True) -> None:
    """Name the invocation that the next AWS calls belong to.

    A shared name also covers threads that the handler starts itself. Concurrent
    invocations each need their own name, so there it covers only this thread.
    """
    global _shared_invocation
    _shared_invocation = invocation if shared else None
    _thread_invocation.name = None if shared else invocation


def current_invocation() -> str | None:
    return getattr(_thread_invocation, "name", None) or _shared_invocation


class Recorder:
    """While active, sees every boto3 call in the process and can make it fail.

    `on_applied` is called after each call that took effect, before any fault that
    follows it. The AWS calls that it makes itself are neither recorded nor changed.
    Set `gate` while several invocations run at once.
    """

    def __init__(
        self,
        project_root: Path,
        entry_function: Callable,
        faults: list[Fault],
        on_deadline: Callable[[str], None] | None = None,
        on_crash: Callable[[], None] | None = None,
        on_applied: Callable[[CallRecord], None] | None = None,
    ) -> None:
        self.calls: list[CallRecord] = []
        self.crash_fired: dict[str, bool] = {}
        self.unmodeled: list[str] = []
        self.gate: Gate | None = None
        self._project_root = project_root.resolve()
        self._entry_definition = _definition_of(entry_function)
        self._faults = {(fault.invocation, fault.call): fault for fault in faults}
        self._on_deadline = on_deadline
        self._on_crash = on_crash
        self._on_applied = on_applied
        self._thread = threading.local()
        self._past_deadline: set[str] = set()
        self._call_counts: defaultdict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def __enter__(self) -> "Recorder":
        self._original = BaseClient._make_api_call

        def make_api_call(client, operation_name, api_params):
            if getattr(self._thread, "is_observing", False):
                return self._original(client, operation_name, api_params)
            return self._call(client, operation_name, api_params)

        BaseClient._make_api_call = make_api_call
        return self

    def __exit__(self, *exception_info: object) -> None:
        BaseClient._make_api_call = self._original

    def _call(self, client: BaseClient, operation: str, params: dict) -> dict:
        invocation = current_invocation()
        if invocation is None:
            reason = "call from an unknown thread"
            self.unmodeled.append(reason)
            raise RuntimeError(reason)
        if self.crash_fired.get(invocation):
            # A dead process runs no cleanup code, so calls in `finally` blocks
            # must not reach AWS either.
            raise TwiceCrash(f"{invocation} has already crashed")
        if self.gate:
            self.gate.before_call(invocation)

        if operation == "TransactWriteItems" and "ClientRequestToken" in params:
            # DynamoDB ignores a repeat with the same token for 10 minutes. Moto
            # does not, so a safe handler would look like a duplicate.
            self.unmodeled.append("TransactWriteItems with its own ClientRequestToken")

        record = self._start_record(client, invocation, operation, params)
        fault = self._faults.get((invocation, record.index))
        kind = fault.kind if fault else None
        dies_after_this_call = (
            kind == FaultKind.CRASH_AFTER or invocation in self._past_deadline
        )

        if kind == FaultKind.CRASH_BEFORE:
            self._crash(record)
        if kind == FaultKind.ERROR:
            raise _injected_error(client, record, after_apply=False)

        response, error = None, None
        try:
            response = self._original(client, operation, params)
        except Exception as raised:
            error = raised
            record.error = _error_code(raised)
        else:
            record.applied = True
            refused = response.get("UnprocessedItems") or {}
            record.unprocessed_items = _copy_containers(refused)
            self._observe(record)

        if dies_after_this_call:
            self._crash(record)
        if kind == FaultKind.ERROR_AFTER_APPLY:
            raise _injected_error(client, record, after_apply=True)
        if kind == FaultKind.TIMEOUT_AFTER:
            self._past_deadline.add(invocation)
            if self._on_deadline:
                self._on_deadline(invocation)
        if kind == FaultKind.PAUSE_AFTER:
            time.sleep(fault.pause_ms / 1000)
        if error is not None:
            raise error
        return response

    def _observe(self, record: CallRecord) -> None:
        if not self._on_applied:
            return
        self._thread.is_observing = True
        try:
            self._on_applied(record)
        finally:
            self._thread.is_observing = False

    def _start_record(
        self, client: BaseClient, invocation: str, operation: str, params: dict
    ) -> CallRecord:
        file, line, via_powertools = self._find_caller()
        with self._lock:
            self._call_counts[invocation] += 1
            record = CallRecord(
                invocation=invocation,
                index=self._call_counts[invocation],
                service=client.meta.service_model.service_name,
                operation=operation,
                params=_copy_containers(params),
                file=file,
                line=line,
                via_powertools=via_powertools,
                region=client.meta.region_name,
            )
            self.calls.append(record)
        return record

    def _crash(self, record: CallRecord) -> None:
        self.crash_fired[record.invocation] = True
        if self._on_crash:
            # On Lambda this ends the process, so nothing below it runs.
            self._on_crash()
        raise TwiceCrash(f"{record.invocation} crashed at call {record.index}")

    def _find_caller(self) -> tuple[str, int, bool]:
        """Find the project line behind a call, and whether Powertools made it."""
        via_powertools = False
        frame = sys._getframe(1)
        while frame:
            if is_project_file(frame.f_code.co_filename, self._project_root):
                return frame.f_code.co_filename, frame.f_lineno, via_powertools
            module = frame.f_globals.get("__name__", "")
            if module.split(".")[0] == "aws_lambda_powertools":
                via_powertools = True
            frame = frame.f_back
        # For example a decorator that makes its call before the handler runs.
        return *self._entry_definition, via_powertools


@lru_cache(maxsize=None)
def is_project_file(filename: str, project_root: Path) -> bool:
    """Say whether a file is the project's own code and not an installed library."""
    if filename.startswith("<"):  # generated code, such as "<string>"
        return False
    path = Path(filename).resolve()
    if not path.is_relative_to(project_root):
        return False
    return NOT_PROJECT_FOLDERS.isdisjoint(path.relative_to(project_root).parts)


def _definition_of(entry_function: Callable) -> tuple[str, int]:
    """Return the file and the `def` line of a function, below its decorators."""
    function = inspect.unwrap(entry_function)
    while isinstance(function, partial):
        function = inspect.unwrap(function.func)
    if not inspect.isroutine(function):
        # An object that can be called, such as one that a framework makes.
        function = inspect.unwrap(type(function).__call__)
    source_lines, first_line = inspect.getsourcelines(function)
    for offset, source_line in enumerate(source_lines):
        if source_line.lstrip().startswith(("def ", "async def ")):
            return inspect.getfile(function), first_line + offset
    return inspect.getfile(function), first_line


def _copy_containers(value: object) -> object:
    """Copy dicts and lists, because botocore changes them during the call.

    Other values stay shared: an S3 body can be an open file, which no copy fits.
    """
    if isinstance(value, dict):
        return {key: _copy_containers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_containers(item) for item in value]
    return value


def _injected_error(
    client: BaseClient, record: CallRecord, after_apply: bool
) -> ClientError:
    if record.service != "dynamodb":
        code, status = "ServiceUnavailable", 503
    elif after_apply:
        # AWS says that a write which returns status 500 may have succeeded.
        # Throttling would mean that it was refused.
        code, status = "InternalServerError", 500
    else:
        code, status = "ProvisionedThroughputExceededException", 400
    record.error = code
    response = {
        "Error": {"Code": code, "Message": "Injected by Twice"},
        "ResponseMetadata": {"HTTPStatusCode": status, "RetryAttempts": 0},
    }
    return client.exceptions.from_code(code)(response, record.operation)


def _error_code(error: Exception) -> str:
    if isinstance(error, ClientError):
        return error.response["Error"]["Code"]
    return type(error).__name__
