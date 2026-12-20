"""Run the ordinary gateway with an advanceable clock for goal timers only."""
import os
from pathlib import Path
import runpy
import time
from types import SimpleNamespace

from hermes_cli.goals import manager

advance = Path(os.environ["HERMES_HOME"]) / "advance-goal-clock"


def goal_time():
    return time.time() + (901 if advance.exists() else 0)


manager.time = SimpleNamespace(time=goal_time)
runpy.run_module("gateway.run", run_name="__main__")
