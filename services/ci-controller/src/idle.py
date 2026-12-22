from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from src.models import REVIEW_CHANGES_REQUESTED, QueuedJob

# A dispatcher plans every few seconds. After a gap this long nobody was reporting
# demand, so the time in it cannot count as quiet; and a waiting job no plan has named
# for this long has left the queue.
STALE_SECONDS = 120.0

# Activity.busy_with
UNREAD_QUEUE = "unread_queue"
RUNNING_LANES = "running_lanes"
QUEUED_JOBS = "queued_jobs"
RUNNING_REVIEWS = "running_reviews"
RAM_HOLD = "ram_hold"
NO_PLANS = "no_plans"


@dataclass(frozen=True)
class Activity:
    """What a dispatcher may know of everybody's work: durations, never a job."""

    # Host -> seconds the longest-waiting job that could run there has waited.
    waiting: dict[str, float]
    quiet_seconds: float
    # What last restarted the quiet clock; None until something has.
    busy_with: str | None


@dataclass
class _Wait:
    since: float
    seen: float
    hosts: frozenset[str]

    @property
    def seconds(self) -> float:
        """Up to the last plan that named the job: one that vanished stops ageing."""
        return self.seen - self.since


class PoolActivity:
    """What `idle`-level jobs need to know about everybody else's work (ADR 0103): how
    long the pool has been quiet, and how long other jobs have waited on each host.

    Kept by the scheduler because only it sees every dispatcher's jobs. In memory like
    the ledger: a restart starts the quiet clock again, so it delays an idle job and
    never starts one early."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._last_busy = clock()
        self._last_plan = self._last_busy
        self._busy_with: str | None = None
        self._waits: dict[int, _Wait] = {}

    def quiet_seconds(self, busy_with: str | None) -> float:
        """Record what this plan found the pool busy with, and return how long it has
        been quiet."""
        now = self._clock()
        if busy_with is None and now - self._last_plan > STALE_SECONDS:
            busy_with = NO_PLANS
        if busy_with is not None:
            self._last_busy = now
            self._busy_with = busy_with
        self._last_plan = now
        return now - self._last_busy

    def note(self, deferred: list[tuple[QueuedJob, frozenset[str]]], *, planned: set[int]) -> None:
        """Track the jobs waiting for a host's capacity, each with the hosts that could
        take it. A planned job that no host is holding back stops waiting. Heads the
        review rejected do not count: their result cannot merge."""
        now = self._clock()
        held_back = {
            job.job_id: hosts
            for job, hosts in deferred
            if hosts and job.review != REVIEW_CHANGES_REQUESTED
        }
        for job_id in planned - held_back.keys():
            self._waits.pop(job_id, None)
        for job_id, hosts in held_back.items():
            known = self._waits.get(job_id)
            since = now if known is None else known.since
            self._waits[job_id] = _Wait(since=since, seen=now, hosts=hosts)
        self._waits = {j: w for j, w in self._waits.items() if now - w.seen <= STALE_SECONDS}

    def read(self) -> Activity:
        now = self._clock()
        longest: dict[str, float] = {}
        for wait in self._waits.values():
            if now - wait.seen > STALE_SECONDS:
                continue
            for host in wait.hosts:
                longest[host] = max(longest.get(host, 0.0), wait.seconds)
        return Activity(longest, now - self._last_busy, self._busy_with)
