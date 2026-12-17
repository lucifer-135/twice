"""The one fault that a confirm run causes on AWS.

This module also runs inside Lambda, so it imports only the standard library.
"""

import json
from dataclasses import asdict, dataclass

from twice.faults import FaultKind


@dataclass(frozen=True)
class ConfirmPlan:
    """A fault at AWS call number `call` (from 1) of one delivery.

    The fault fires only for the receive count given, so that the next delivery
    runs clean. `role` limits it to the message with that `twice-role` attribute.
    A crash at the end belongs to no call.
    """

    kind: FaultKind
    call: int | None
    on_receive_count: int = 1
    role: str | None = None
    pause_ms: int = 0

    def to_env(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_env(cls, text: str) -> "ConfirmPlan":
        values = json.loads(text)
        return cls(**{**values, "kind": FaultKind(values["kind"])})

    def applies_to(self, record: dict) -> bool:
        """Say whether a record from an SQS event gets the fault."""
        receive_count = int(record["attributes"]["ApproximateReceiveCount"])
        if receive_count != self.on_receive_count:
            return False
        if self.role is None:
            return True
        attribute = record["messageAttributes"].get("twice-role", {})
        return attribute.get("stringValue") == self.role
