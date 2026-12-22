# 0104 — A lane borrows its repo's git objects from a mirror on its host

**Summary:** A host may name a bare, full mirror per repo; only that repo's lanes mount it, read-only, as a git alternate. The machine's owner fills it; no credential reaches the host.
**Binds:** services/ci-controller/src/config.py, services/ci-controller/src/docker_adapter.py
**Status:** accepted
**Date:** 2026-12-22

## Context

Every lane starts with an empty workspace, so every job downloads its repo again. For one
consumer a shallow checkout is about 120 MB. One lane host ran 180 of those jobs in a day,
over a line shared with a household.

## Decision

`hosts.<host>.repo_mirrors` maps `owner/name` to a path on that host. The adapter binds it
read-only at a fixed container path and sets `GIT_ALTERNATE_OBJECT_DIRECTORIES`, which git,
and so `actions/checkout`, reads without any change to a workflow.

- **Keyed on the job's repo**, not a `shared_mounts` entry: those reach every lane on the
  host, and a mirror can hold one org's private code.
- **Read-only**, unlike the package caches: a job must not alter what later jobs check out.
- **The mirror must not be shallow.** git tells GitHub it has a commit found in an
  alternate, and GitHub then leaves out everything that commit's history reaches. A shallow
  mirror lacks part of that, and the checkout would miss objects.
- **The owner of the machine creates and refreshes it**, by pushing into it from a clone
  they already keep. A lane host holds no secrets (invariant 2), so it never fetches.
- A stale mirror only costs a larger download. An absent one costs a warning: git goes on
  without it.

## Measured

2026-12-22, same commit, from GitHub, workspace `.git` after the checkout: 119 MB with no
mirror, 5.6 MB with a mirror one day old, 8.8 MB with one seven days old. Fetch time 18 s
against 4 s. `git fsck --connectivity-only` found nothing missing.

## Consequences

Mirrors must never prune objects a running lane may still read: set `gc.pruneExpire never`.
