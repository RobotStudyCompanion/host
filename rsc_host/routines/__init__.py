"""Routines (step 7): things the robot does by itself for a while.

:class:`~rsc_host.routines.runner.RoutineRunner` runs one at a time.
:class:`~rsc_host.routines.waiting.Waiting` is what the robot does while it works
on an answer. :class:`~rsc_host.routines.onboarding.Onboarding` is its welcome.
"""
from __future__ import annotations

from rsc_host.routines.onboarding import Onboarding
from rsc_host.routines.runner import RoutineRunner, Run, register_routine_verbs
from rsc_host.routines.waiting import Waiting

__all__ = ["Onboarding", "RoutineRunner", "Run", "Waiting", "register_routine_verbs"]
