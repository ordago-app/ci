"""Priority levels and oldest-first in admission (ADR 0102): who goes first when lanes
are scarce."""

import pytest
from src.admission import evaluate
from src.config import ConfigError, ControllerConfig, RepoConfig
from src.ledger import Ledger
from src.models import (
    BUDGET_FULL,
    REVIEW_CHANGES_REQUESTED,
    REVIEW_HELD,
    REVIEW_PENDING,
    AdmitDecision,
    Decision,
    QueuedJob,
    Reservation,
)

REPO = "alvaro-francisco-gil/homelab"

# 3000 MB: room for one node (2000) plus one light (700), or four lights.
BASE = """\
ram_budget_mb: 3000
max_concurrent_lanes: 10
default_class: light
default_host: powerserver
runner_image: homelab/github-actions-runner:latest
work_dirs:
  ssd: /mnt/ci-ssd/ci-controller
  hdd: /opt/personal/github-actions/ci-controller
classes:
  light:
    ram_mb: 700
  node:
    ram_mb: 2000
review_admission:
  cheap_classes: [light]
  session_host: powerserver
  session_ram_mb: 600
repos:
  - project: homelab
    label_class:
      homelab: light
      node: node
"""

RULES = """\
priority_rules:
  - level: urgent
    project: homelab
    workflows: [Deploy]
  - level: urgent
    project: homelab
    workflows: [Web]
    branches: [main]
  - level: high
    project: homelab
    branches: ["release/*"]
    except_classes: [node]
"""


def _cfg(write_config, rules: str = RULES) -> ControllerConfig:
    return ControllerConfig.load(write_config(BASE + rules))


def _job(
    job_id: int,
    *,
    workflow: str = "CI",
    branch: str | None = "feat/x",
    label: str = "homelab",
    review: str | None = None,
    pinned: bool = True,
    from_fork: bool = False,
    queued_at: float | None = None,
) -> QueuedJob:
    run_id = 1000 + job_id
    return QueuedJob(
        job_id=job_id,
        repo=REPO,
        labels=["self-hosted", label] + ([f"run-{run_id}"] if pinned else []),
        workflow=workflow,
        run_id=run_id,
        head_sha=f"sha{job_id}",
        review=review,
        branch=branch,
        from_fork=from_fork,
        queued_at=queued_at,
    )


def _one_light_left() -> Ledger:
    ledger = Ledger()
    ledger.add(Reservation("busy", 99, REPO, "light", 2300, False, host="powerserver"))
    return ledger


def _order(decisions: list[Decision]) -> list[int]:
    return [d.job.job_id for d in decisions]


def _verdicts(decisions: list[Decision]) -> dict[int, str]:
    return {
        d.job.job_id: ("admit" if isinstance(d, AdmitDecision) else d.reason) for d in decisions
    }


def test_urgent_then_high_then_normal_take_the_last_lane(write_config) -> None:
    decisions = evaluate(
        [_job(1), _job(2, branch="release/1.0"), _job(3, workflow="Deploy")],
        _one_light_left(),
        _cfg(write_config),
    )

    assert _order(decisions) == [3, 2, 1]
    assert _verdicts(decisions) == {3: "admit", 2: BUDGET_FULL, 1: BUDGET_FULL}


def test_a_small_urgent_job_goes_ahead_of_a_bigger_normal_one(write_config) -> None:
    """Priority outranks largest-first: this is the wait it exists to remove."""
    ledger = Ledger()
    ledger.add(Reservation("busy", 99, REPO, "light", 1000, False, host="powerserver"))

    decisions = evaluate(
        [_job(1, label="node"), _job(2, workflow="Deploy")], ledger, _cfg(write_config)
    )

    assert _verdicts(decisions) == {2: "admit", 1: BUDGET_FULL}


def test_priority_holds_no_capacity_for_a_job_that_does_not_fit(write_config) -> None:
    """No drain mode: an urgent job too big for the space left does not idle it."""
    ledger = Ledger()
    ledger.add(Reservation("busy", 99, REPO, "light", 2000, False, host="powerserver"))

    decisions = evaluate(
        [_job(1), _job(2, workflow="Deploy", label="node")], ledger, _cfg(write_config)
    )

    assert _verdicts(decisions) == {2: BUDGET_FULL, 1: "admit"}


def test_priority_outranks_a_pending_review(write_config) -> None:
    decisions = evaluate(
        [_job(1), _job(2, workflow="Deploy", review=REVIEW_PENDING)],
        _one_light_left(),
        _cfg(write_config),
    )

    assert _verdicts(decisions) == {2: "admit", 1: BUDGET_FULL}


def test_a_rejected_head_gets_no_priority(write_config) -> None:
    """Its result cannot merge, so it stays held while anything else waits."""
    ledger = Ledger()
    ledger.add(Reservation("busy", 99, REPO, "light", 1500, False, host="powerserver"))

    decisions = evaluate(
        [
            _job(1, workflow="Deploy", review=REVIEW_CHANGES_REQUESTED),
            _job(2, label="node"),
        ],
        ledger,
        _cfg(write_config),
    )

    assert _verdicts(decisions) == {2: BUDGET_FULL, 1: REVIEW_HELD}


def test_an_unpinned_job_gets_no_priority(write_config) -> None:
    """GitHub could hand its lane to any job with the same labels."""
    decisions = evaluate(
        [_job(1), _job(2, workflow="Deploy", pinned=False)],
        _one_light_left(),
        _cfg(write_config),
    )

    assert _verdicts(decisions) == {1: "admit", 2: BUDGET_FULL}


def test_a_forks_head_gets_no_priority(write_config) -> None:
    """A fork's author names the branch and the workflow, so a rule would trust them."""
    decisions = evaluate(
        [_job(1), _job(2, workflow="Web", branch="main", from_fork=True)],
        _one_light_left(),
        _cfg(write_config),
    )

    assert _verdicts(decisions) == {1: "admit", 2: BUDGET_FULL}


def test_equal_jobs_are_admitted_oldest_first(write_config) -> None:
    """GitHub lists runs newest first; the queue must not become a stack."""
    decisions = evaluate(
        [_job(3, queued_at=300.0), _job(4), _job(2, queued_at=200.0), _job(1, queued_at=100.0)],
        _one_light_left(),
        _cfg(write_config),
    )

    assert _order(decisions) == [1, 2, 3, 4], "an unknown age sorts last"


def test_size_still_beats_age(write_config) -> None:
    decisions = evaluate(
        [_job(1, queued_at=1.0), _job(2, label="node", queued_at=2.0)],
        Ledger(),
        _cfg(write_config),
    )

    assert _order(decisions) == [2, 1]


@pytest.mark.parametrize(
    ("workflow", "branch", "class_name", "level"),
    [
        ("Deploy", "anything", "light", "urgent"),
        ("Deploy", None, "light", "urgent"),
        ("Deploy", "release/1.0", "light", "urgent"),  # two rules match: the first wins
        ("Web", "main", "light", "urgent"),
        ("Web", "feat/x", "light", "normal"),
        ("Web", None, "light", "normal"),
        ("Web", "release/1.0", "light", "high"),
        ("CI", "release/1.0", "light", "high"),
        ("CI", "my-release/1.0", "light", "normal"),
        ("CI", "release/1.0", "node", "normal"),
        ("Deploy", "main", None, "normal"),
    ],
)
def test_rule_matching(write_config, workflow, branch, class_name, level) -> None:
    assert _cfg(write_config).priority_for(REPO, workflow, branch, class_name) == level


def test_a_rule_does_not_reach_another_repo(write_config) -> None:
    config = _cfg(write_config)
    config.repos.append(RepoConfig(project="other", repo="o/other"))

    assert config.priority_for("o/other", "Deploy", "main", "light") == "normal"
    assert config.priority_for("not/configured", "Deploy", "main", "light") == "normal"


def test_no_rules_means_everything_is_normal(write_config) -> None:
    assert _cfg(write_config, "").priority_for(REPO, "Deploy", "main", "light") == "normal"


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ("{level: urgent, project: nope, workflows: [X]}", "unknown project 'nope'"),
        ("{level: urgent, project: homelab}", "needs `workflows`, `branches` or `classes`"),
        (
            "{level: high, project: homelab, workflows: [X], except_classes: [huge]}",
            "unknown class 'huge'",
        ),
        ("{level: high, project: homelab, workflows: [X], branch: [main]}", "branch"),
        ("{level: normal, project: homelab, workflows: [X]}", "level"),
    ],
)
def test_a_malformed_rule_refuses_to_load(write_config, rule, message) -> None:
    with pytest.raises(ConfigError, match=message):
        _cfg(write_config, f"priority_rules:\n  - {rule}\n")
