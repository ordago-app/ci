# 0102 — Priority levels order admission, and equal jobs go oldest first

**Summary:** Pool config rules rank pinned jobs urgent, high or normal ahead of review rank and size; equal jobs go oldest first; urgent and high never evict a lane or hold capacity.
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
   one, because its result cannot merge; while github-review is unreachable its state is
   unknown, so it does. A fork's head never gets one either: its author picks the branch
   and workflow names the rules match.
4. **`urgent` and `high` evict nothing and hold nothing.** Every lane finishes except an
   `idle`-level one, which gives way to any waiting job ([ADR 0103](0103-idle-level-jobs-yield.md)). A job that does
   not fit is passed over, and smaller jobs behind it may run.

## Rejected

- **A label in `runs-on`.** Every workflow would carry pool policy, and the consumers' label
  checks refuse conditional labels, which a release PR and a feature PR of the same workflow
  would need.
- **Pre-empting running lanes for a higher level.** It discards work and records green jobs as failures.
- **Holding space for a big priority job.** ADR 0027 rejected this partly because GitHub
  could give the held space to another job; the run pin has since removed that reason,
  but the cost of idle RAM remains. Measure first:
  [`reserve-room-for-heavy-release-jobs`](../plans/ideas/reserve-room-for-heavy-release-jobs.md).

## Consequences

- Normal jobs wait longer while priority jobs queue. A rule that matches most traffic
  prioritises nothing, so keep the rules narrow.
- Rules match workflow names as text: renaming a workflow drops its priority silently.
  `/status` shows each waiting job's level.
- Anyone who can push to a repo can name a branch or workflow to match its rules. All they
  gain is a place in the queue. Dispatchers report those names, so operators sharing a
  pool agree on the rules together.
- **Upgrade the dispatcher and scheduler together, this once.** The job they exchange has
  new fields that an older process refuses: while they differ, ticks fail, nothing is
  admitted, and the dispatcher restarts after repeated failures. From this version on,
  both ignore job fields they do not know.
- The dispatcher reads at most 50 runs per waiting status, newest first, so in a deeper
  backlog neither age nor priority reaches the runs past that
  ([`queued-run-missing-from-the-listing`](../plans/ideas/queued-run-missing-from-the-listing.md)).
