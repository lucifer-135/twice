"""A clock that moves only when Twice moves it."""

import time
from datetime import datetime

import time_machine


class VirtualClock:
    """While active, the whole process sees this clock and no real time passes."""

    def __init__(self, start: datetime) -> None:
        self._traveller = time_machine.travel(start, tick=False)

    def __enter__(self) -> "VirtualClock":
        self._coordinates = self._traveller.start()
        return self

    def __exit__(self, *exception_info: object) -> None:
        self._traveller.stop()

    def advance(self, seconds: float) -> None:
        self._coordinates.shift(seconds)

    def now(self) -> float:
        return time.time()
