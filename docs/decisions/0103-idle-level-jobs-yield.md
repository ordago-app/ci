# 0103 — Idle-level jobs start on an idle pool and give way

**Summary:** A priority rule with `level: idle` holds its jobs until the whole pool has been quiet for a set time, and cancels their run once another job has waited too long for the host, unless it is nearly done.
**Binds:** services/ci-controller/src/idle.py, services/ci-controller/src/admission.py, services/ci-controller/src/controller.py, services/ci-controller/src/config.py
**Status:** accepted
**Date:** 2026-12-22

## Context

On 2026-12-21 an agent dispatched one consumer's full Android suite "off-hours", going by
the clock. The pool was busy: the job queued for almost two hours and started as soon as it
fitted. It then held 10.4 of the main host's 11 GB for hours while 15 jobs waited. That
repo had a script that says whether CI is idle and a rule to ask it first; nothing enforced
either. Asking first would not have been enough: a run of hours that starts on an idle pool
still blocks whatever arrives after it.

## Decision

1. **`level: idle` in `priority_rules`, below `normal`.** Rules can also select by `classes`
   and carve out `except_branches`, so a release's own run of the same job stays `normal`.
   Jobs not trusted with priority (a fork, an unpinned job, a rejected head) are still held
   by an idle rule, and a fork's branch name cannot exempt it.
2. **The scheduler decides when the pool is idle**, because only it sees every operator's
   jobs. For `quiet_seconds` there must have been no lane on any host, no other queued job
   the pool could run, no review container and no RAM hold. What it knows it cannot see counts
   as busy: a queue a dispatcher failed to read, no plans from anybody, its own restart. A job that only a disabled or unreachable host takes does not count, or
   a desktop asleep for the night would hold idle jobs until morning. `/status` shows how
   long the pool has been quiet and what last made it busy.
3. **A running idle-level job gives way.** Once another job has waited
   `yield_after_seconds` for its host, and would fit there, the run is cancelled. Heads the
   review rejected do not count as waiting. After `finish_after_seconds` the run is let finish:
   stopping it would throw away hours to save minutes. An unpinned one is held but never
   gives way: its lane may be running another run's job.
4. **The credential line holds.** The scheduler only reports how long jobs have waited per
   host (`GET /activity`). The dispatcher that spawned the lane cancels its own org's run.
   The run id is a label on the container, so it survives a restart.
5. **The timings are required config**, with no default.

## Rejected

- **Asking `is CI idle?` before dispatching.** Advice to agents, already skipped once, and
  it says nothing about work that arrives later.
- **Yielding at once.** A two-minute lint would cost hours of progress. The wait before
  yielding and the let-finish time are the middle ground.
- **Requeueing a cancelled run automatically.** A loop that spends needs a stop. Whoever
  wants the result dispatches it again, and the pool holds it until it fits.

## Consequences

- An idle job can be dispatched at any time; it waits in GitHub's queue, which drops a job
  after 24 hours.
- On a pool that is never quiet it never runs, and a long one may be cancelled repeatedly.
  The cure is shorter jobs.
- Its wait is by design, so per-class queue-wait figures for a class with an idle rule no
  longer measure capacity.
- GitHub cancels whole runs. A run with another job in progress is left alone, but queued
  siblings go with it, so point idle rules only at workflows whose every job may be
  cancelled.
- A repo whose queue can never be read holds every idle job for good (`unread_queue`).
- If one of several dispatchers stops, the others' plans keep the quiet clock running. An
  idle job may then start over work nobody reported; it still gives way later.
- Deploy dispatcher and scheduler together. An older scheduler has no `/activity`: the
  dispatcher logs an error and nothing gives way. An older dispatcher cannot say its queue
  was read, so its idle jobs stay held.
