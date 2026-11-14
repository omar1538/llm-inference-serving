"""Stepped load: the number of users changes in stages.

This is the test that shows autoscaling. Load goes up in steps until the
first replica is saturated, stays there long enough for a second replica to
start, then drops so the scale-down is visible too.

    LLM_API_KEY=... locust -f loadtest/ramp.py --host http://<server> --headless

Stages are "seconds:users" pairs and can be overridden:
    STAGES="60:2,120:6,180:14,120:2" locust -f loadtest/ramp.py ...
"""

from __future__ import annotations

import os

from locust import LoadTestShape
from locustfile import ChatUser

# Locust looks for the user class in the file it is started with.
__all__ = ["ChatUser", "SteppedLoad"]

DEFAULT_STAGES = "60:2,120:6,240:14,180:2"


def parse_stages(spec: str) -> list[tuple[int, int]]:
    stages = []
    for part in spec.split(","):
        seconds, users = part.strip().split(":")
        stages.append((int(seconds), int(users)))
    return stages


class SteppedLoad(LoadTestShape):
    stages = parse_stages(os.environ.get("STAGES", DEFAULT_STAGES))

    def tick(self):
        elapsed = self.get_run_time()
        end = 0
        for seconds, users in self.stages:
            end += seconds
            if elapsed < end:
                return users, users  # (target users, spawn rate per second)
        return None  # all stages done: stop the test
