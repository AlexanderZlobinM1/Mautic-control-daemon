"""Drive installed providers through the shared scheduler cadence."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.metadata import entry_points
import signal
from threading import Event


PROVIDER_ENTRY_POINTS = "mcd.task_providers.v1"


@dataclass(frozen=True)
class SchedulerWait:
    wakeup: Event
    timeout_seconds: float


class SchedulerRuntime:
    def __init__(self) -> None:
        self.stop_event = Event()
        self._wakeup: Event | None = None

    def request_stop(self, *_: object) -> None:
        self.stop_event.set()
        if self._wakeup is not None:
            self._wakeup.set()

    def run(self, ticks: Iterable[SchedulerWait | None]) -> None:
        for wait in ticks:
            if wait is None:
                continue
            self._wakeup = wait.wakeup
            if not self.stop_event.is_set():
                wait.wakeup.wait(timeout=wait.timeout_seconds)
            wait.wakeup.clear()
            self._wakeup = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--config")
    parser.add_argument("--once", action="store_true", help="Run a single provider cycle")
    parser.add_argument("--check-provider", action="store_true", help="Verify the installed provider without starting it")
    args = parser.parse_args(argv)
    if not args.check_provider and not args.config:
        parser.error("--config is required to run the scheduler")

    providers = tuple(entry_points(group=PROVIDER_ENTRY_POINTS, name=args.provider))
    if len(providers) != 1:
        parser.error(f"expected one installed provider named {args.provider!r}, found {len(providers)}")
    create_ticks = providers[0].load()
    if not callable(create_ticks):
        parser.error(f"installed provider {args.provider!r} is not callable")
    if args.check_provider:
        return 0

    runtime = SchedulerRuntime()
    signal.signal(signal.SIGTERM, runtime.request_stop)
    signal.signal(signal.SIGINT, runtime.request_stop)
    runtime.run(create_ticks(args.config, single_cycle=args.once, stop_event=runtime.stop_event))
    return 0
