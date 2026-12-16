# 0102 — Priority levels order admission, and equal jobs go oldest first

**Summary:** Pool config rules rank pinned jobs urgent, high or normal ahead of review rank and size; equal jobs go oldest first; priority never evicts a lane or holds capacity.
**Binds:** services/ci-controller/src/admission.py, services/ci-controller/src/config.py
**Status:** accepted
**Date:** 2026-12-16

## Context

Nothing told the pool that a production deploy matters more than a feature branch's lint.
Measured on one consumer, 2026-10-17 to 2026-12-16 (waits over 10 minutes, pool outages
excluded; "first" replays the same history with the job admitted as soon as any job at
least its size was):

| jobs | waits > 10 min | total wait | if first |
|---|---:|---:|---:|
| release PR checks, small and normal classes | 34 | 1024 min | ~153 min |
| deploys, store announcements, backfills | 16 | 659 min | ~32 min |
| release PR, `node_heavy` and `emulator` | 29 | 1582 min | ~1354 min |

The same data showed the queue running backwards. [ADR 0027](0027-largest-first-admission.md)
left equal-size jobs in arrival order, and arrival order is GitHub's run listing, newest
first. Over 30 days, when a job was admitted while others of its repo and class waited, it
was the newest 65 % of the time and the oldest 21 %.

## Decision

1. **Order: priority level, review rank, reserve (largest first), age (oldest first).**
   No gate, reserve or placement rule changes. A job with no readable age sorts last
   among its equals.
2. **Levels come from `priority_rules` in the pool's config**, matched on project,
   workflow name and head branch, first match wins. The scheduler applies them.
3. **Only pinned jobs get a level**, for ADR 0032's reason: GitHub could hand an unpinned
   job's lane to any job with the same labels. A head with changes requested never gets
   one, because its result cannot merge.
4. **Priority evicts nothing and holds nothing.** A running lane finishes. A job that does
   not fit is passed over, and smaller jobs behind it may run.

## Rejected

- **A label in `runs-on`.** Any repo could promote itself, and the consumers' label checks
  refuse conditional labels, which a release PR and a feature PR of the same workflow
  would need.
- **Pre-empting running lanes.** It discards work and records green jobs as failures.
- **Holding space for a big priority job.** ADR 0027 rejected this partly because GitHub
  could give the held space to another job; the run pin has since removed that reason,
  but the cost of idle RAM remains. Measure first:
  [`reserve-room-for-heavy-release-jobs`](../plans/ideas/reserve-room-for-heavy-release-jobs.md).

## Consequences

- Normal jobs wait longer while priority jobs queue. A rule that matches most traffic
  prioritises nothing, so keep the rules narrow.
- Rules match workflow names as text: renaming a workflow drops its priority silently.
  `/status` shows the level each waiting job got.
- A dispatcher reports the workflow and branch, so levels order work among repos that
  trust each other. Operators sharing a pool agree on the rules together.
- The dispatcher and scheduler must run the same version: the job they exchange has two
  new fields an older process refuses. While they differ, ticks fail and admit nothing;
  running lanes are unaffected.
