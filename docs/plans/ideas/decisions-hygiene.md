# Decisions hygiene: first audit of `docs/decisions/`

**Priority:** low

The first read of every decision against the code, made when the Summary/Binds blocks and
the generated `_index.md` landed (2026-12-13). Most findings share one cause: the ADRs below
0100 were imported from homelab and still describe homelab's files, make targets and CI.
Nothing here changes a decision; each bullet is a doc fix, a merge, or a check to add.

## Contradicts the code

- **0026-ci-fabric-tailnet** says the lane-host iptables allowlist "is kept". `roles/ci_lane_host/tasks/main.yml`
  ("Retire the old DOCKER-USER rules", measured 2026-08-27) removed it as a control that could not fire.
- **0026-ci-fabric-tailnet** "Known gap": the socket proxy shared the `homelab` network with lanes.
  `services/ci-controller/compose.yml` now keeps `docker-socket-proxy` off that network, so the gap is
  closed but the ADR still reads open, and the fix has no recorded decision.
- **0022-ci-runs-only-the-services-a-change-touches** describes a `changes` job, `scripts/ci_changed_services.py`,
  `EXTRA_DEPS` and `test_workflow_path_filters.py`. None exist here: `.github/workflows/pytest.yml` runs a
  static matrix on GitHub-hosted runners on purpose. Mark it as homelab's rationale, or delete it here.
- **0015, 0017, 0018, 0020, 0027** cite `make ci-report`, `make ci-status`, `make ci-lane-up/down`. This
  repo has no Makefile; `scripts/ci_status.py` and `python -m src.ci_bench` are what exists.

## Stale facts

- Dead links: ADR 0016 (from 0017, 0018, 0020, 0023, 0025, 0026) and ADR 0002 (from 0026) stay in
  homelab by design (see 0100). Point them at 0100, or drop the link and keep the name.
- Missing files cited as if local: `docs/topology.md` (0012), `docs/ci-capacity-report.md` (0015, 0027),
  `docs/runbook.md` (0022, 0026), `docs/plans/ready/ci-controller-scheduler-split.md` (0025),
  `personal/ci-controller.yml` (0015), `inventory/group_vars/all.yml` (0025).
- **0020-node-class-split-by-measured-per-job-footprint**: tier table gives `node_heavy` 7500; 0027 and
  `docs/plans/ideas/lane-memory-cap.md` use 8600. Its consequence "per-job numbers unreliable until reap
  events record the job actually run" was fixed by 0018.
- **0032-review-aware-admission-binds-through-a-run-pin**: "ordago-apps … untiered until their workflows
  add the pin" is out of date; ordago-apps' workflows now carry `run-${{ github.run_id }}`.
- **0012-powerserver-ci-scratch-nvme-and-ram-ceiling** is one machine's hardware record and binds no file
  here. Decide whether it belongs to that operator's own records instead.

## Merge candidates

- **0025-ci-scheduler-dispatcher-split** and **0100-one-scheduler-one-ledger** both state the credential
  split and the single ledger. 0025 also carries homelab-only deploy detail (network, state path). Fold its
  still-true parts into 0100 and leave 0025 as history, or retire it.
- **0020**'s "attribution trap" section is superseded by **0018** (observed attribution) and **0032**
  (run pin). Keep the tier table, point at those two for attribution.

## Triggers that fired

- **0015** consequence "this ADR does not prove the second host is warranted": fired; the second host
  (0017) and the federated pool (0025, 0100) exist.
- **0020** "Revisit after a fuller window": fired; 0027 and 0032 cite thousands of attributed lanes and the
  `node_heavy` reserve moved, but 0020 was not re-run or updated.
- **0026** "this needs its own decision" (the powerserver proxy gap): fired; fixed in compose without one.
- **0027** "revisit if the heavy tail is unmoved": unknown, no report in this repo.
- **0017** "if the lent host's contribution is negligible, replace the box": unknown, same reason.
- **0100** "revisit if a third participant appears": not fired; two operators.

## Rules with no check

- **0015** decision 4: a capacity-gate change must cite a section of the generated report. Nothing checks
  it, and the config lives in each operator's private store. Cost cited: 8 config versions in 47 days.
- **0015** decision 2: reserves never lowered toward p50. No check. Cost cited: the 2026-08-07 overcommit
  outage (box unreachable ~35 min).
- **0012** decision 3: `disk_budget_gb` must track the mounted disk. `scripts/validate_pool_config.py` does
  not look at it. Cost cited: concurrency silently throttled to ~3 lanes.
- **0023**: a remote host must not run `work_dir_mode: bind`. The `test_deploy_wiring` guard it names lives
  in homelab; here only `test_config.py` rejects an unknown mode. Cost cited: a lane host filled 40 GB and
  had to be recreated.
- **0020**: the tier-label change lands only after the config is deployed. A process rule; cost cited: the
  emulator suite booking 700 MB while using 7 GB.
