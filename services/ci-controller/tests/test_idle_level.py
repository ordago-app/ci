"""`level: idle` (ADR 0103): a job that starts only on an idle pool and gives way."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest
from fastapi.testclient import TestClient
from src.admission import job_priority
from src.config import ConfigError, ControllerConfig
from src.docker_adapter import IDLE_RUN_LABEL, DockerAdapter, LaneInfo
from src.idle import QUEUED_JOBS, Activity
from src.ledger import Ledger
from src.metrics import MetricsStore
from src.models import (
    BUDGET_FULL,
    IDLE_HELD,
    REVIEW_CHANGES_REQUESTED,
    AdmitDecision,
    QueuedJob,
    Reservation,
)
from src.scheduler import LocalScheduler
from src.scheduler_api import create_scheduler_app
from src.scheduler_client import HttpScheduler

from tests.test_controller import _controller
from tests.test_scheduler_parity import _TestClientTransport
from tests.two_host_fleet import TWO_HOST_CONFIG, Clock

REPO = "ordago-app/ordago-apps"
QUIET, YIELD, FINISH = 900, 600, 12600

IDLE_RULES = f"""\
idle_admission:
  quiet_seconds: {QUIET}
  yield_after_seconds: {YIELD}
  finish_after_seconds: {FINISH}
priority_rules:
  - level: urgent
    project: ordago-apps
    workflows: [Deploy]
  - level: idle
    project: ordago-apps
    classes: [heavy]
    except_branches: ["release/*", main]
"""
CONFIG = TWO_HOST_CONFIG + IDLE_RULES


def _job(job_id: int, label: str = "heavy", **over) -> QueuedJob:
    run_id = 1000 + job_id
    fields = {
        "labels": ["self-hosted", label, f"run-{run_id}"],
        "workflow": "E2E",
        "run_id": run_id,
        "branch": "feat/x",
        **over,
    }
    return QueuedJob(job_id=job_id, repo=REPO, **fields)


HEAVY = _job(1)
LIGHT = _job(2, "ordago-ci")


@pytest.fixture()
def config(write_config) -> ControllerConfig:
    return ControllerConfig.load(write_config(CONFIG))


class Pool:
    """A scheduler ticked every 15 s, as a dispatcher does."""

    def __init__(self, config: ControllerConfig) -> None:
        self.clock = Clock()
        self.healthy: set[str] | None = None
        self.scheduler = LocalScheduler(config, Ledger(), self.clock)

    def plan(self, *jobs: QueuedJob, reviews: int = 0, complete: bool = True) -> dict[int, str]:
        decisions = self.scheduler.plan(
            list(jobs),
            {},
            self.healthy,
            review_sessions=reviews,
            ram_offers={},
            queue_complete=complete,
        )
        return {
            d.job.job_id: "admit" if isinstance(d, AdmitDecision) else d.reason for d in decisions
        }

    def run(self, seconds: int, *jobs: QueuedJob, **kwargs) -> dict[int, str]:
        for _ in range(seconds // 15):
            self.clock.now += 15
            verdicts = self.plan(*jobs, **kwargs)
        return verdicts


@pytest.fixture()
def pool(config) -> Pool:
    return Pool(config)


# --- starting -------------------------------------------------------------------------


def test_an_idle_job_starts_only_after_the_pool_has_been_quiet_long_enough(pool) -> None:
    assert pool.plan(HEAVY) == {1: IDLE_HELD}, "a restarted scheduler has seen no quiet yet"
    assert pool.run(QUIET - 15, HEAVY) == {1: IDLE_HELD}
    assert pool.run(15, HEAVY) == {1: "admit"}


def _lane(pool: Pool) -> None:
    pool.scheduler.adopt(Reservation("l", 9, REPO, "light", 700, False, host="host-b"))


def _hold(pool: Pool) -> None:
    pool.scheduler.put_hold("build", host="host-b", ram_mb=100, ttl_seconds=60)


@pytest.mark.parametrize(
    "disturb",
    [
        lambda pool: pool.run(15, HEAVY, LIGHT),
        lambda pool: pool.run(15, HEAVY, reviews=1),
        lambda pool: pool.run(15, HEAVY, complete=False),
        lambda pool: (_lane(pool), pool.run(15, HEAVY), pool.scheduler.release("l")),
        lambda pool: (_hold(pool), pool.run(15, HEAVY), pool.scheduler.release_hold("build")),
        lambda pool: setattr(pool.clock, "now", pool.clock.now + 300),
    ],
    ids=["queued job", "review", "unread queue", "lane on another host", "hold", "no plans"],
)
def test_any_other_work_restarts_the_quiet_clock(pool, disturb) -> None:
    pool.run(QUIET, HEAVY)
    disturb(pool)

    assert pool.run(QUIET - 15, HEAVY) == {1: IDLE_HELD}
    assert pool.run(30, HEAVY) == {1: "admit"}


def test_a_job_no_host_here_can_run_is_not_work(pool) -> None:
    hosted = _job(3, labels=["ubuntu-latest"])

    assert pool.run(QUIET + 15, HEAVY, hosted)[1] == "admit"


@pytest.mark.parametrize(
    "host_b",
    [{"enabled": False}, {"allowed_orgs": ["other"]}, {}],
    ids=["disabled", "another org's", "unreachable"],
)
def test_a_job_whose_only_host_cannot_take_it_is_not_work(pool, host_b) -> None:
    """A desktop asleep for the night must not hold idle jobs until morning."""
    pool.scheduler.config.hosts["host-a"].allowed_classes = ["heavy"]
    for key, value in host_b.items():
        setattr(pool.scheduler.config.hosts["host-b"], key, value)
    pool.healthy = {"host-a", "host-b"} if host_b else {"host-a"}

    assert pool.run(QUIET + 15, HEAVY, LIGHT)[1] == "admit"


def test_the_scheduler_says_why_the_pool_is_not_idle(pool) -> None:
    pool.run(15, HEAVY, LIGHT)
    pool.run(60, HEAVY)

    activity = pool.scheduler.activity()
    assert (activity.quiet_seconds, activity.busy_with) == (60, QUEUED_JOBS)


def test_other_jobs_start_at_once_beside_a_held_idle_job(pool) -> None:
    assert pool.plan(HEAVY, LIGHT) == {2: "admit", 1: IDLE_HELD}


# --- which jobs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("job", "level"),
    [
        (HEAVY, "idle"),
        (LIGHT, "normal"),
        (_job(1, branch="release/1.0"), "normal"),
        (_job(1, branch="main"), "normal"),
        (_job(1, branch=None), "idle"),
        (_job(1, branch="release/1.0", from_fork=True), "idle"),
        (_job(1, workflow="Deploy"), "urgent"),
        (_job(1, workflow="Deploy", from_fork=True), "idle"),
        (_job(1, review=REVIEW_CHANGES_REQUESTED), "idle"),
        (_job(1, labels=["self-hosted", "heavy"]), "idle"),
    ],
)
def test_which_jobs_are_idle(config, job, level) -> None:
    """A job not trusted with priority (fork, unpinned, rejected) cannot escape by it."""
    assert job_priority(job, config.class_for(job.repo, job.labels), config) == level


def test_an_idle_rule_needs_its_timings(write_config) -> None:
    rules = "priority_rules:\n  - {level: idle, project: ordago-apps, classes: [heavy]}\n"
    with pytest.raises(ConfigError, match="needs `idle_admission`"):
        ControllerConfig.load(write_config(TWO_HOST_CONFIG + rules))


def test_an_idle_rule_names_known_classes(write_config) -> None:
    with pytest.raises(ConfigError, match="classes references unknown class 'huge'"):
        ControllerConfig.load(write_config(CONFIG.replace("[heavy]", "[huge]")))


# --- how long others have waited ------------------------------------------------------


def _fill(pool: Pool, host: str, ram_mb: int) -> None:
    pool.scheduler.adopt(Reservation(f"full-{host}", 90, REPO, "light", ram_mb, False, host=host))


def test_waiting_is_the_longest_wait_per_host_and_ignores_idle_and_rejected_jobs(pool) -> None:
    _fill(pool, "host-a", 11000)
    _fill(pool, "host-b", 6000)
    rejected = _job(4, "ordago-ci", review=REVIEW_CHANGES_REQUESTED)

    pool.run(60, HEAVY, rejected)
    assert pool.scheduler.activity().waiting == {}

    assert pool.run(15, HEAVY, LIGHT)[2] == BUDGET_FULL
    pool.run(300, HEAVY, LIGHT, _job(5, "ordago-ci"))
    assert pool.scheduler.activity().waiting == {"host-a": 300.0, "host-b": 300.0}


def test_a_job_too_big_for_a_host_is_not_waiting_for_it(pool) -> None:
    """Stopping a lane there would free nothing it can use. A hold counts against the fit."""
    _fill(pool, "host-a", 11000)
    pool.scheduler.put_hold("build", host="host-b", ram_mb=5500, ttl_seconds=600)

    assert pool.run(60, _job(6, branch="main"))[6] == BUDGET_FULL
    assert pool.scheduler.activity().waiting == {"host-a": 45.0}


def test_a_job_that_left_the_queue_stops_waiting(pool) -> None:
    _fill(pool, "host-a", 11000)
    _fill(pool, "host-b", 6000)
    pool.run(300, LIGHT)
    pool.run(60)
    assert pool.scheduler.activity().waiting["host-a"] == 285.0, (
        "it does not age after its last plan"
    )

    pool.run(90)
    assert pool.scheduler.activity().waiting == {}


def test_a_job_that_got_its_lane_stops_waiting(pool) -> None:
    _fill(pool, "host-a", 11000)
    _fill(pool, "host-b", 6000)
    pool.run(300, LIGHT)
    pool.scheduler.release("full-host-a")

    assert pool.run(15, LIGHT) == {2: "admit"}
    assert pool.scheduler.activity().waiting == {}


def test_waiting_and_the_unread_queue_flag_cross_the_wire(pool) -> None:
    client = TestClient(create_scheduler_app(pool.scheduler))
    remote = HttpScheduler("http://s", transport=_TestClientTransport(client), retries=1)
    _fill(pool, "host-a", 11000)
    _fill(pool, "host-b", 6000)
    pool.run(60, LIGHT)
    assert remote.activity().waiting == {"host-a": 45.0, "host-b": 45.0}

    pool.scheduler.release("full-host-a")
    pool.scheduler.release("full-host-b")
    pool.run(QUIET + 15, HEAVY)
    (held,) = remote.plan([HEAVY], {}, None, review_sessions=0, ram_offers={}, queue_complete=False)
    assert held.reason == IDLE_HELD


# --- giving way -----------------------------------------------------------------------


@pytest.fixture()
def dispatcher(write_config, monkeypatch):
    """A controller on host-a with one idle-level lane running, and the scheduler's
    answer to "how long has anyone waited" in the test's hands."""
    from src import controller as controller_module

    clock = Clock(100_000.0)
    monkeypatch.setattr(controller_module, "_now", clock)
    text = CONFIG.replace("host-a", "powerserver")
    ctrl, github, docker = _controller(write_config, [], config_text=text)
    lane = LaneInfo(
        "lane", 1, "cid", "heavy", "powerserver", started_at=clock.now, idle_run=(REPO, 1001)
    )
    docker.list_lanes.return_value = [lane]
    ctrl.waits = {}
    monkeypatch.setattr(ctrl.scheduler, "activity", lambda: Activity(ctrl.waits, 0.0, None))
    return ctrl, github, docker, clock


def test_an_idle_run_is_cancelled_once_someone_has_waited_long_enough(dispatcher) -> None:
    ctrl, github, _docker, _clock = dispatcher
    ctrl.waits = {"powerserver": YIELD - 1, "host-b": 99_999}
    ctrl.tick()
    github.cancel_run.assert_not_called()

    ctrl.waits = {"powerserver": YIELD}
    ctrl.tick()
    github.cancel_run.assert_called_once_with(REPO, 1001, only_on={"lane"})


def test_giving_way_is_recorded(dispatcher, tmp_path) -> None:
    ctrl, _github, _docker, _clock = dispatcher
    ctrl.metrics = MetricsStore(str(tmp_path / "m.db"))
    ctrl.waits = {"powerserver": YIELD}

    ctrl.tick()

    rows = sqlite3.connect(tmp_path / "m.db").execute(
        "SELECT job_id, reason FROM events WHERE kind='cancel'"
    )
    assert [tuple(r) for r in rows] == [(1, "idle_yielded")]


def test_an_unknown_age_does_not_protect_a_run(dispatcher) -> None:
    ctrl, github, docker, _clock = dispatcher
    (lane,) = docker.list_lanes.return_value
    docker.list_lanes.return_value = [dataclasses.replace(lane, started_at=None)]
    ctrl.waits = {"powerserver": YIELD}

    ctrl.tick()

    github.cancel_run.assert_called_once()


def test_a_lane_that_is_not_idle_level_is_never_cancelled(dispatcher) -> None:
    ctrl, github, docker, _clock = dispatcher
    (lane,) = docker.list_lanes.return_value
    docker.list_lanes.return_value = [dataclasses.replace(lane, idle_run=None)]
    ctrl.waits = {"powerserver": 99_999}

    ctrl.tick()

    github.cancel_run.assert_not_called()


def test_a_run_close_to_done_is_let_finish(dispatcher) -> None:
    ctrl, github, _docker, clock = dispatcher
    ctrl.waits = {"powerserver": 99_999}
    clock.now += FINISH

    ctrl.tick()

    github.cancel_run.assert_not_called()


def test_a_cancel_is_repeated_only_while_the_lane_stays(dispatcher) -> None:
    ctrl, github, _docker, clock = dispatcher
    github.cancel_run.side_effect = [RuntimeError("502"), True]
    ctrl.waits = {"powerserver": YIELD}
    ctrl.tick()
    clock.now += 300
    ctrl.tick()
    assert github.cancel_run.call_count == 1

    clock.now += 300
    ctrl.tick()
    assert github.cancel_run.call_count == 2


def test_an_older_scheduler_does_not_stop_the_tick(dispatcher, monkeypatch, caplog) -> None:
    ctrl, github, _docker, _clock = dispatcher

    def _missing() -> Activity:
        raise KeyError("/activity")

    monkeypatch.setattr(ctrl.scheduler, "activity", _missing)
    ctrl.tick()
    assert ctrl.status()["quiet_seconds"] is None

    github.cancel_run.assert_not_called()
    assert "will not give way" in caplog.text


def test_a_failed_queue_read_reaches_the_scheduler(dispatcher, monkeypatch) -> None:
    ctrl, github, _docker, _clock = dispatcher
    seen: list[bool] = []
    plan = ctrl.scheduler.plan
    monkeypatch.setattr(
        ctrl.scheduler, "plan", lambda *a, **k: seen.append(k["queue_complete"]) or plan(*a, **k)
    )
    ctrl.tick()
    github.list_queued_jobs.side_effect = RuntimeError("502")
    ctrl.tick()

    assert seen == [True, False]


@pytest.mark.parametrize(
    ("job", "stamped"),
    [
        (HEAVY, (REPO, 1001)),
        (_job(1, branch="main"), None),
        (_job(1, labels=["self-hosted", "heavy"]), None),
    ],
    ids=["idle", "exempt branch", "unpinned"],
)
def test_the_run_to_cancel_is_on_the_container(config, job, stamped) -> None:
    """So a restarted dispatcher still knows which lanes give way."""
    from unittest.mock import MagicMock

    client = MagicMock()
    host = config.resolved_hosts()["host-a"]
    adapter = DockerAdapter(client, config, "host-a", host)
    adapter.spawn(AdmitDecision(job, "heavy", 4000, False, host="host-a"), "TOKEN")
    labels = client.containers.run.call_args.kwargs["labels"]
    assert (IDLE_RUN_LABEL in labels) == (stamped is not None)

    client.containers.list.return_value = [MagicMock(id="c", labels=labels, attrs={})]
    assert adapter.list_lanes()[0].idle_run == stamped
