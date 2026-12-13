---
name: maintaining-decisions
description: Use when writing or editing a file in docs/decisions/, before proposing a change in an area a past decision may cover, when reviewing a diff against past decisions, or when asked to recheck, clean up, consolidate, dedupe or enforce a repo's decisions. Defines the decision metadata block (Summary, Binds, Recheck), the generated index, and three maintenance passes — recheck, consolidate, enforce.
---

# Maintaining decisions

`docs/decisions/` holds the durable *why*: one decision per file, written when a plan retires
(`managing-plans-lifecycle`). Left alone, the folder rots in three ways: it grows past what an
agent reads, so settled questions get re-argued or silently undone; its *Revisit when*
triggers fire and nobody notices; and the rules it states stay prose that nothing checks.
This skill keeps it usable.

> **Layering.** The repo's own instructions (`AGENTS.md` or equivalent) win wherever they
> differ: folder name, language, how the index is generated, who approves a plan.

## The metadata block

Every decision opens with a block between the `# Title` and the first `## ` heading:

```markdown
# Feed reads a per-user read model, not the source documents

**Summary:** each feed is one query on a per-user projection that only the backend writes
**Binds:** server/projections/**, shared/models/feed*
**Recheck:** 2027-06-01
```

- **`Summary`** — required. One line (≤ 160 characters): the decision itself — what we do or
  never do — not its topic. "Feeds read a projection only the backend writes", never
  "About feeds".
- **`Binds`** — optional. Comma-separated, repo-root-relative globs of the code or config the
  decision constrains. Every glob must match at least one tracked file. Omit for a process or
  product decision with no files. This is what lets a reviewer match a diff to the decision.
- **`Recheck`** — optional `YYYY-MM-DD`, only when the *Revisit when* is settled by time
  passing (a soak, a dated upstream change). Most triggers are events, not dates: leave it out.
- **`Superseded-by`** — optional slug, on a decision kept only for its history. Most
  superseded decisions are deleted instead.

Other `**Key:**` lines a repo already uses (`Date`, `Category`) stay below the new ones. The
body keeps the ADR-lite sections: **Context / Decision / Rejected alternatives / What this
binds / Revisit when**.

## The index

`docs/decisions/_index.md` is **generated** from the blocks — one row per decision: link,
summary, binds, recheck — and never edited by hand. The generator also validates: a missing
summary, a malformed date or a glob that matches no file fails it. Where CI exists, run the
validation on changes to the folder and regenerate the index on the base branch, as with a
plans map.

**Before proposing anything in an area, read its rows in the index.** Open the file only for
the why.

## Using decisions in review

Before pushing, list the decisions whose `Binds` match a changed file and hand them to the
reviewer. A change that contradicts one is either a bug or a reason to revisit the decision —
the PR says which. Never let a diff undo a decision silently.

## Three maintenance passes

Each pass files plans or makes one sweep commit; none silently rewrites a decision's meaning.

### Recheck — often, cheap

Read every *Revisit when* and `Recheck`. For each trigger that has fired — the date passed, the
upstream feature shipped, the threshold was crossed — file an `ideas/` plan to reconsider the
decision, citing the evidence. Most triggers are events, so read the trigger text; a date
check alone misses them. A trigger that never settles ("next time someone adds X") is a
checklist: move it into *What this binds*.

### Consolidate — monthly

Verify each decision against the current code, then in one sweep commit:
- rewrite what **contradicts the code** (the code moved on; the decision must say so, or the
  code is a bug — then file a plan instead);
- fix **stale** paths, names and numbers;
- **merge** decisions that repeat each other into one file and fix every inbound link;
- **cut** what restates the implementation, and decisions whose why is now recoverable from
  git or an enforced check;
- keep each block's `Summary` and `Binds` in step, and regenerate the index.

### Enforce — when a rule keeps costing

For each rule in *What this binds* with no test, lint, CI check or access rule behind it, file
an `ideas/` plan for the check, ranked by what breaking it has already cost (incidents and
bugs the decision cites). One check often covers several decisions (a dependency deny-list
closes every "never add library X"). Once a check enforces a rule, shrink the decision to its
why and point at the check.

## Anti-patterns

- **A Summary that names the topic** ("Caching") instead of the decision ("Cache keys carry a
  renderer version").
- **`Binds: **`** or globs nobody verified. A glob that matches nothing guards nothing.
- **Hand-editing `_index.md`.**
- **A Recheck date invented for a trigger that is an event.** It turns into a false alarm.
- **Fixing a contradiction by editing the decision when the code is the bug.** Verify which
  side is wrong first.
- **Writing a decision that restates the implementation** — `managing-plans-lifecycle` says
  the same at birth; consolidate enforces it later.
