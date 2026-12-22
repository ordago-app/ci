from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from src.models import REVIEW_CHANGES_REQUESTED, Decision, DeferDecision

# A dispatcher plans every few seconds. After a gap this long nobody was reporting
# demand, so the time in it cannot count as quiet; and a waiting job no plan has named
# for this long has left the queue.
STALE_SECONDS = 120.0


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
        self._waits: dict[int, _Wait] = {}

    def quiet_seconds(self, *, busy: bool) -> float:
        """Record this plan's verdict on the pool and return how long it has been quiet."""
        now = self._clock()
        if busy or now - self._last_plan > STALE_SECONDS:
            self._last_busy = now
        self._last_plan = now
        return now - self._last_busy

    def note(self, decisions: list[Decision], idle_jobs: set[int]) -> None:
        """Track the jobs a host's capacity held back. Idle jobs do not count, nor do
        heads the review rejected: their result cannot merge."""
        now = self._clock()
        for d in decisions:
            job = d.job
            if (
                isinstance(d, DeferDecision)
                and d.gates_by_host
                and job.job_id not in idle_jobs
                and job.review != REVIEW_CHANGES_REQUESTED
            ):
                known = self._waits.get(job.job_id)
                self._waits[job.job_id] = _Wait(
                    since=now if known is None else known.since,
                    seen=now,
                    hosts=frozenset(d.gates_by_host),
                )
            else:
                self._waits.pop(job.job_id, None)
        self._waits = {j: w for j, w in self._waits.items() if now - w.seen <= STALE_SECONDS}

    def waiting(self) -> dict[str, float]:
        """Host -> seconds the longest-waiting job that could run there has waited."""
        now = self._clock()
        longest: dict[str, float] = {}
        for wait in self._waits.values():
            if now - wait.seen > STALE_SECONDS:
                continue
            for host in wait.hosts:
                longest[host] = max(longest.get(host, 0.0), wait.seconds)
        return longest
