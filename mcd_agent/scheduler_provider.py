"""Local Mautic task provider for the separately installed scheduler."""

from collections.abc import Iterable
from threading import Event

from mcd_agent.config import load_config
from mcd_agent.daemon import scheduler_ticks
from mcd_scheduler_core.runtime import SchedulerWait


def create_ticks(config_path: str, *, single_cycle: bool, stop_event: Event) -> Iterable[SchedulerWait | None]:
    config = load_config(config_path, allow_recover_from_mcc=False)
    return scheduler_ticks(config, single_cycle, scheduler_only=True, stop_event=stop_event)
