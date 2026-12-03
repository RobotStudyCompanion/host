"""Routines (step 7): things the robot does by itself for a while.

:class:`~rsc_host.routines.runner.RoutineRunner` runs one at a time.
:class:`~rsc_host.routines.waiting.Waiting` is the only one so far: what the
robot does while it works on an answer.
"""
from __future__ import annotations

from rsc_host.routines.runner import RoutineRunner, Run, register_routine_verbs
from rsc_host.routines.waiting import Waiting

__all__ = ["RoutineRunner", "Run", "Waiting", "register_routine_verbs"]
