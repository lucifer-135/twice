"""The Lambda handler of a confirm stack: the developer's handler plus one fault.

It logs with `print`, because Lambda puts a prefix on `logging` lines and a filter
for JSON fields in CloudWatch Logs then finds nothing.
"""

import importlib
import json
import os
import time
from pathlib import Path

from twice.confirm.faultplan import ConfirmPlan
from twice.faults import Fault, FaultKind
from twice.recorder import Recorder, set_current_invocation


def _load_target():
    module, _, function = os.environ["TWICE_TARGET"].partition(":")
    return getattr(importlib.import_module(module), function)


# Imported once per execution environment, as Lambda would do without the shim.
_target = _load_target()
_plan = ConfirmPlan.from_env(os.environ["TWICE_FAULT_PLAN"])


def handler(event, context):
    records = event["Records"]
    batch = [record["messageId"] for record in records]
    for record in records:
        _log("invoke", record, batch=batch)

    faulted = any(_plan.applies_to(record) for record in records)
    try:
        response = _invoke(event, context, faulted)
    except Exception:
        for record in records:
            _log("raised", record)
        raise
    if faulted and _plan.kind == FaultKind.CRASH_AT_END:
        _end_process()

    for record in records:
        _log("end", record)
    return response


def _invoke(event, context, faulted):
    invocation = context.aws_request_id
    faults = []
    if faulted and _plan.kind != FaultKind.CRASH_AT_END:
        faults.append(Fault(_plan.kind, invocation, _plan.call, _plan.pause_ms))
    set_current_invocation(invocation)
    with Recorder(Path(__file__).parent, _target, faults, on_crash=_end_process):
        return _target(event, context)


def _end_process():
    os._exit(1)


def _log(kind, record, **details):
    line = {
        "twice": kind,
        "messageId": record["messageId"],
        "receiveCount": int(record["attributes"]["ApproximateReceiveCount"]),
        "at": time.time(),
        **details,
    }
    # A crash would lose a line that is still in the buffer.
    print(json.dumps(line), flush=True)
