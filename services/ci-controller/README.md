# ci-controller

Dynamic, capacity-admitted ephemeral GitHub Actions runners for the homelab.

## What it does

Polls each allowlisted repo's Actions queue (outbound, every `POLL_INTERVAL_SECONDS`),
classifies each queued job by its `runs-on` label, and admits jobs against a
**RAM-budget-per-class** ledger. Admitted jobs get a freshly-minted, single-use
registration token and a one-job (`--ephemeral`) runner container spawned via a
**scoped docker-socket-proxy**. When a lane finishes, its container auto-removes and
its RAM reservation frees. Excess jobs stay queued on GitHub (back-pressure).

Supersedes the static pools in `services/github-actions-runner` (which become
`ci-controller` config). Automated review uses no lane: `github-review` polls for new
heads itself.

## Architecture: scheduler + dispatcher, one ledger, multiple hosts

Two containers, split along the credential line (see
[ADR 0025](../../docs/decisions/0025-ci-scheduler-dispatcher-split.md)):

- **`ci-controller`** (this image, default command) — holds the GitHub App key and the
  `docker-socket-proxy` reach. Polls GitHub, mints JIT registration tokens, spawns and
  reaps lane containers.
- **`ci-scheduler`** (same image, `python -m src.scheduler_main`, port 8001) — holds
  **no credentials and no Docker reach**. Owns the reservation ledger, capacity gates,
  host health bookkeeping and placement decisions.

`ci-controller` talks to the scheduler over HTTP (`/plan`, `/lanes`, `/lanes/adopt`,
`/lanes/{id}`, `GET /holds`). Which transport it uses is one env var: `CI_SCHEDULER_URL` set (as
`compose.yml` sets it here, to `http://ci-scheduler:8001`) selects `HttpScheduler`;
**unset**, `src/main.py` falls back to an in-process `LocalScheduler` and no `ci-scheduler`
container is needed at all — the single-operator, single-container deployment this
service shipped as before the split.

Either way there is **one ledger and one metrics DB**, even when a job ends up scheduled on
another host. `personal/ci-controller.yml`'s
`hosts:` map names each host's own `docker-socket-proxy` endpoint, allowed job classes, and
CPU weight; every host-agnostic knob (RAM budget, lane ceiling, disk budget, RAM floor, load
ceiling, work dirs, mounts, lane env) is inherited from the top-level config unless a host
overrides it. Each tick `ci-controller` health-checks every host — it owns the Docker reach, so host
health is its bookkeeping, not the scheduler's — and a host that stops responding is
skipped for admission and its in-flight lanes are reaped and recorded as `infra_failure`
rather than disappearing silently. It passes the healthy set to the scheduler, which picks,
among the enabled, healthy hosts whose `allowed_classes` admit a job's class, the one with
the most free reservation headroom, ties broken by host name — deterministic, so a replay
of recorded jobs is reproducible.

Today's second host, `powervaro-ci`, is the operator's desktop running a dedicated,
ansible-managed WSL distro reachable over the tailnet — **opportunistic capacity, never a
peer**: it is `light`-class only (see ADR 0016) and its absence must degrade admission back to
`powerserver` alone, never fail a job outright. See
[ADR 0016](../../docs/decisions/0016-opportunistic-second-ci-host.md) for why two controllers
were rejected, the host-selection tie-break, the class-affinity sequencing, and the isolation
choice for the second host.

## Config

`personal/ci-controller.yml` (mounted read-only). Key knobs:
- `ram_budget_mb` — the only hard gate. Raise after the RAM upgrade.
- `max_concurrent_lanes` — blunt secondary ceiling against CPU thrash.
- `classes` — per-class `ram_mb`, `needs_kvm`, `needs_android_sdk`, `work_disk`, `group_add`.
- `repos[].project` — the project slug; its GitHub `owner/name` is resolved from
  `personal/repos.yml`, mounted beside this file. The App that mints registration
  tokens has a different installation id under each owning account, so the owner
  is read from the one place it is written.
- `repos[].label_class` — the allowlist + label→class map (also the ACL).
- `hosts` — per-host `docker_endpoint`, `allowed_classes`, `cpu_shares`, plus optional
  overrides of any of the above (see "Architecture" above and ADR 0016).
- `hosts.<host>.repo_mirrors` — `owner/name` → absolute path of a bare, full mirror on that
  host, lent read-only to that repo's lanes so a checkout downloads only what is new.
  Optional; the machine's owner fills it. See
  [ADR 0104](../../docs/decisions/0104-a-lane-borrows-its-repos-objects.md).
- `review_admission` — `cheap_classes` (go first among heads under review),
  `session_host` and `session_ram_mb` (what each running review container is charged).
  Required; see "Review-aware admission" below.
- `priority_rules` — which jobs go first. Optional; see "Admission order" below.

`GITHUB_REVIEW_URL` (required env, `http://github-review:8000` in `compose.yml`) is where
per-head review state is read.

## Admission order

See [ADR 0102](../../docs/decisions/0102-priority-levels-order-admission.md). Every tick
the queue is ordered by priority level (`urgent`, `high`, `normal`, `idle`), then review
rank (see below), then reserve (largest first), then age (oldest first). Each job in turn
is offered the hosts.

```yaml
priority_rules:            # the first matching rule wins
  - level: urgent          # urgent | high | idle; everything unmatched is normal
    project: my-app        # a slug from repos:
    workflows: [Deploy]    # the workflow's `name:`
  - level: high
    project: my-app
    branches: ["release/*"]       # globs on the run's head branch
    except_classes: [emulator]    # classes the rule does not cover
  - level: idle
    project: my-app
    classes: [emulator]
    except_branches: ["release/*"]
```

A job must match every one of `workflows`, `branches` and `classes` that a rule gives.
Only jobs pinned to their run get `urgent` or `high`; a fork's head or one with changes
requested does not. Those levels only order: they evict no lane and hold no capacity back,
so a job needing most of a host can still wait while smaller ones run. Workflow names are
matched as text, so renaming a workflow silently drops its priority.
`deferred[].priority` in `/status` shows each waiting job's level, null where the defer
names no class.

### Jobs that wait for an idle pool

See [ADR 0103](../../docs/decisions/0103-idle-level-jobs-yield.md). `level: idle` needs:

```yaml
idle_admission:
  quiet_seconds: 900          # whole pool quiet this long before one starts
  yield_after_seconds: 600    # another job waited this long for its host: cancel the run
  finish_after_seconds: 12600 # running this long already: let it finish
```

Quiet means no lane on any host, no other queued job the pool could run, no review
container and no RAM hold. Until then the job defers `idle_held`; a scheduler restart
starts the clock again. `/status` says how long the pool has been quiet (`quiet_seconds`)
and what last made it busy (`last_busy_with`). Only point an idle rule at workflows whose
every job may be cancelled: GitHub cancels whole runs. A run that gave way is not requeued (`cancel` event, reason
`idle_yielded`); it needs the runner App's Actions: write.

## Review-aware admission

See [ADR 0032](../../docs/decisions/0032-review-aware-admission-binds-through-a-run-pin.md).
Each tick the controller asks github-review's `GET /heads` for the review state of every
queued job's head and stamps it on the job. Admission then ranks jobs **pinned to their
own run** (`runs-on` carries `run-${{ github.run_id }}`): approved or unreviewed first,
then heads under review (cheap classes before heavy), then heads with changes requested,
which are deferred `review_held` while anything ranked above them waits on a capacity
gate. Largest-first orders jobs within a rank. An unpinned job is not ranked, because
GitHub would hand its lane to any job with the same labels.

While another job waits for a lane, rejected heads' runs with no job in progress and no
lane held by the controller are cancelled (`cancel` events in `metrics.db`). Needs the
runner App's Actions: write.

github-review unreachable: jobs admit without review ranks, with an ERROR log and
`review_state_reachable: false` in `/status`. Never a stall.

Review containers (`claude-review-*`, `codex-review-*`) on `session_host` are counted
every tick and charged `session_ram_mb` each against that host's budget, so reviews and
lanes share one capacity model. `/status` reports the count as `review_sessions`; it is
not part of `ledger_ram_mb`, which sums lanes.

## Host RAM holds

See [ADR 0101](../../docs/decisions/0101-host-ram-holds.md). A **hold** sets RAM aside
on one pool host for work the pool does not schedule, such as an app release or an
emulator run on a machine that also runs lanes. Admission charges active holds against
the host's budget like lanes, so new lanes stop landing there (they defer `budget_full`
or go to another host). **A hold never evicts a running lane.** Lanes that are already
running finish normally, and the CLI waits for them.

Holds have a TTL of 60 s to 12 h, and the scheduler keeps them **in memory**: a
scheduler restart drops every hold. To renew a hold, reserve again under the same name.

```
docker exec ci-scheduler python -m src.hold_cli reserve --name release --host <host> --gb 9 --ttl 2h [--wait 15m]
docker exec ci-scheduler python -m src.hold_cli list
docker exec ci-scheduler python -m src.hold_cli release --name release
```

`reserve` places the hold. It then checks `GET /holds` every 10 s until that host's
`lanes_ram_mb + held_ram_mb <= budget_ram_mb`, printing a line each time the numbers
change. Exit codes:

- `0`: the hold fits (or `--wait 0` was given).
- `75`: `--wait` ran out while lanes were still draining. The hold **is** in place.
- `2`: bad arguments, or the scheduler refused the hold (unknown host, TTL out of
  range, more than the host's whole budget).
- `69`: the scheduler did not answer after 3 attempts.

If the hold disappears while `reserve` is waiting, for example after a scheduler
restart, `reserve` places it again. The CLI talks to `CI_SCHEDULER_URL`, which
defaults to `http://localhost:8001`.

API on the scheduler:

- `PUT /holds/{name}` with body `{host, ram_mb, ttl_seconds}`: creates or renews the
  hold. Answers 422 for an unknown host, a `ram_mb` of 0 or less or over the host's
  ceiling, or a TTL outside 60..43200.
- `DELETE /holds/{name}`: 204, and safe to repeat.
- `GET /holds`: returns `{holds: [{name, host, ram_mb, expires_at, remaining_seconds}],
  hosts: {<host>: {budget_ram_mb, lanes_ram_mb, held_ram_mb}}}`. The budget here is the
  configured ceiling. Expired holds are pruned, so they are never listed or charged.

`/status` reports `hosts[<host>].held_ram_mb` and a top-level `holds` list. `/metrics`
exports `ci_held_ram_mb`. If the scheduler runs an older pin that has no holds API, both
fields are `null` and the metric is left out. They never read as 0.

## Security model

- The controller holds the runner App private key; **lanes never do** (they get only a
  short-lived registration token). Safe because every onboarded repo is private + single-owner.
  The App's Actions: write is used for one call only, cancelling a rejected head's
  still-queued run (`GitHubAdapter.cancel_queued_run`).
- The controller talks to Docker only through `docker-socket-proxy`, scoped to
  container create/start/list/remove. No raw socket, no `exec`, no images/volumes.
- `/metrics` + `/status` are `expose`-only (no Caddy route, no public ingress).

## Ops

- Health: `docker exec ci-controller python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz').status==200 else 1)"`
  (the slim image ships Python, not curl). Same one-liner against `ci-scheduler` on port
  8001 checks the scheduler; both are on `dashboard_health_targets`.
- Live state: `curl http://ci-controller:8000/status` from another homelab container
  (shows the ledger, running lanes, and **why** queued jobs are deferred). Both lists
  carry the job's `class`, `host`, `workflow` and `job_name`, so a reader can answer
  "which *kind* of job is running/waiting, and where" without re-deriving it — that is
  what the dashboard's per-class breakdown is built from. `deferred[].class` is null
  only for `already_running` and `not_allowlisted`, which have no class to name.
  `running[].running_seconds` is the lane's container age, read from the **daemon**
  each reconcile rather than stamped at spawn, so a controller restart does not reset
  the age of a lane that never stopped. `deferred[].waiting_seconds` is measured from
  the first tick that deferred the job and *is* in-memory, so it does reset on a
  restart — the durable version of that history is the `defer` events in `metrics.db`,
  and querying those behind a page that polls every 5s is not a trade worth making.
  Both are null rather than zero when unknown. `deferred[].review` is the head's review
  state, null when github-review has no row for it.
- `hosts[<host>].unhealthy_reason` in `/status` is null for a host that takes lanes.
  Otherwise it says why the host takes none:
  - `unreachable`: the host did not answer ping or list its lanes this tick. After
    `host_unhealthy_ticks` misses in a row, its lanes are reaped.
  - `runner_image_missing`: the host answers, but a spawn found its configured
    `runner_image` absent, and the host's socket proxy cannot pull it (`IMAGES: 0`).
    The host is left out of admission for `runner_image_missing_cooldown_seconds`
    (default 600). After that, one spawn tests it again. Its running lanes are left
    alone. A WARNING names the host and the image when it is benched and when it
    rejoins. Fix: re-apply the `ci_lane_host` role at this pin on that host.
- Onboard a repo: `make ci-onboard REPO=owner/name`.
- Deploy: from the main checkout, `... services.yml --tags ci-controller --diff`.
