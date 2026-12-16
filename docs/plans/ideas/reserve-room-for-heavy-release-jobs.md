# Reserve room for a release's heavy jobs

**Priority:** low
**Gate:** two releases run with ADR 0102's `priority_rules` deployed
**Next:** measure the release PR's `node_heavy` queue wait over those two releases; delete this plan if none exceeds 60 min

## Problem

Priority ([ADR 0102](../../decisions/0102-priority-levels-order-admission.md)) only orders
the queue. A `node_heavy` job needs 78 % of the largest always-on host, so smaller jobs
keep filling the space it waits for. Between 2026-10-17 and 2026-12-16 release PRs' heavy
test waited 165 and 169 min at worst. Replaying those two with no new admissions on one
host gives 45 and 60 min.

## Idea

When an `urgent` or `high` job is deferred `budget_full`, stop admitting lower levels to
the one host where it would fit soonest, until it is admitted. Bound the hold in time, so
a job that never fits cannot idle the host.

ADR 0027 rejected a drain mode on three grounds. The run pin (ADR 0032) answers "it cannot
be enforced", and the waits above answer "no starvation to cure" for this job only. The
third, idle RAM on a host that cannot grow, is the cost to weigh.

## Also measure

- That waits of small and normal priority jobs fell as ADR 0102 predicts.
- That normal jobs' p90 queue wait did not rise past what operators accept.
