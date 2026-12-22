import itertools
import re
from collections import defaultdict
from datetime import UTC, datetime
from unittest.mock import MagicMock

import docker.errors
import pytest
import requests
from src.config import ControllerConfig
from src.docker_adapter import (
    CLASS_LABEL,
    HOST_LABEL,
    JOB_LABEL,
    LANE_LABEL,
    REVIEW_INSTANCE_LABEL,
    DockerAdapter,
    DockerPool,
    RunnerImageMissing,
)
from src.models import AdmitDecision, QueuedJob

from tests.conftest import VALID_CONFIG


def _adapter(write_config, host="powerserver", host_config=None, suffix_factory=None):
    """Adapter with a deterministic lane-id suffix, so tests can assert exact ids.

    Production takes the adapter's own random suffix; the tests that care about it
    build a DockerAdapter directly instead of going through here.
    """
    cfg = ControllerConfig.load(write_config(VALID_CONFIG))
    client = MagicMock()
    resolved = host_config or cfg.resolved_hosts()[host]
    counter = itertools.count(1)
    adapter = DockerAdapter(
        client=client,
        config=cfg,
        host=host,
        host_config=resolved,
        suffix_factory=suffix_factory or (lambda: f"{next(counter):06x}"),
    )
    return adapter, client, cfg


def test_spawn_light_lane(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    job = QueuedJob(
        job_id=42, repo="alvaro-francisco-gil/homelab", labels=["self-hosted", "homelab"]
    )
    decision = AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)

    lane_id, _container_id = adapter.spawn(decision, registration_token="ARRT")

    assert lane_id == "powerserver-cici-42-000001"
    _, kwargs = client.containers.run.call_args
    assert kwargs["name"] == "github-runner-powerserver-cici-42-000001"
    assert kwargs["network"] == "homelab"
    assert kwargs["auto_remove"] is True
    assert kwargs["labels"] == {
        LANE_LABEL: "powerserver-cici-42-000001",
        JOB_LABEL: "42",
        CLASS_LABEL: "light",
        HOST_LABEL: "powerserver",
    }
    assert kwargs["environment"]["RUNNER_REGISTRATION_TOKEN"] == "ARRT"
    assert kwargs["environment"]["RUNNER_REPOSITORY"] == "alvaro-francisco-gil/homelab"
    assert kwargs["environment"]["RUNNER_EPHEMERAL"] == "1"
    assert kwargs["environment"]["RUNNER_LABELS"] == "self-hosted,homelab"
    assert kwargs["environment"]["SKIP_ANDROID_SDK"] == "1"  # light class: no SDK
    # lane_env from config is merged in (cache-path parity with the static runner pool)
    assert kwargs["environment"]["PNPM_HOME"] == "/cache/pnpm"
    assert kwargs["environment"]["GRADLE_USER_HOME"] == "/cache/gradle"
    assert "devices" not in kwargs or not kwargs["devices"]
    # work dir: bind the SSD base (owned by uid 1000) and let the runner create its own
    # per-lane subdir inside it — avoids docker auto-creating a root-owned per-lane dir.
    assert kwargs["volumes"]["/mnt/ci-ssd/ci-controller"] == {"bind": "/runner-base", "mode": "rw"}
    assert kwargs["environment"]["RUNNER_WORKDIR"] == "/runner-base/powerserver-cici-42-000001-work"
    assert kwargs["environment"]["RUNNER_NAME"] == "powerserver-cici-42-000001"


def _volume_mode_kwargs(write_config):
    """Spawn one lane on a host configured work_dir_mode=volume."""
    cfg = ControllerConfig.load(write_config(VALID_CONFIG))
    resolved = cfg.resolved_hosts()["powerserver"].model_copy(update={"work_dir_mode": "volume"})
    adapter, client, _ = _adapter(write_config, host_config=resolved)
    decision = AdmitDecision(
        job=QueuedJob(job_id=42, repo="alvaro-francisco-gil/homelab", labels=["self-hosted"]),
        class_name="light",
        ram_mb=700,
        needs_kvm=False,
    )
    adapter.spawn(decision, registration_token="ARRT")
    _, kwargs = client.containers.run.call_args
    return kwargs


def test_volume_mode_gives_the_lane_an_anonymous_volume_docker_can_reclaim(
    write_config,
) -> None:
    """Source=None is the entire point: it is what makes the volume per-container.

    A NAMED volume would survive the lane and need an explicit delete through the
    VOLUMES capability, which the lane-host socket proxy denies — so it would leak
    exactly like the bind mount this mode replaces, only less visibly.
    """
    kwargs = _volume_mode_kwargs(write_config)

    mounts = kwargs["mounts"]
    assert len(mounts) == 1, f"expected exactly one lane volume, got {mounts}"
    spec = dict(mounts[0])
    assert spec["Type"] == "volume"
    assert spec["Source"] is None, (
        f"a named volume outlives its lane and the proxy denies VOLUMES: {spec}"
    )
    assert spec["Target"] == "/runner-work"
    # auto_remove is what actually drops the anonymous volume with the container.
    assert kwargs["auto_remove"] is True


def test_volume_mode_does_not_bind_a_host_work_dir(write_config) -> None:
    """The leak was the host path itself, so the mode must remove it, not add beside it.

    Caches are a separate concern (shared_mounts) and must survive the switch: a
    volume-mode lane still needs its pnpm/gradle stores or every job refetches.
    """
    kwargs = _volume_mode_kwargs(write_config)

    binds = kwargs["volumes"]
    assert "/runner-base" not in [v["bind"] for v in binds.values()], (
        f"volume mode must not bind a host work dir: {binds}"
    )
    assert kwargs["environment"]["RUNNER_WORKDIR"].startswith("/runner-work/"), (
        "the workspace must live inside the volume, not beside it"
    )
    # ...and the caches are still there.
    assert binds["/mnt/ci-ssd/pnpm-store"] == {"bind": "/cache/pnpm", "mode": "rw"}


def test_bind_mode_sends_no_mounts_at_all(write_config) -> None:
    """powerserver's containers must stay byte-identical to before this option existed."""
    adapter, client, _ = _adapter(write_config)
    decision = AdmitDecision(
        job=QueuedJob(job_id=42, repo="alvaro-francisco-gil/homelab", labels=["self-hosted"]),
        class_name="light",
        ram_mb=700,
        needs_kvm=False,
    )
    adapter.spawn(decision, registration_token="ARRT")
    _, kwargs = client.containers.run.call_args

    assert "mounts" not in kwargs, (
        "an empty Mounts list is still a payload change on the host that does not need it"
    )


def _kwargs_with_mirror(write_config, job_repo: str) -> dict:
    host_config = (
        ControllerConfig.load(write_config(VALID_CONFIG))
        .resolved_hosts()["powerserver"]
        .model_copy(update={"repo_mirrors": {"acme/app": "/srv/mirrors/app.git"}})
    )
    adapter, client, _ = _adapter(write_config, host_config=host_config)
    job = QueuedJob(job_id=7, repo=job_repo, labels=["self-hosted"])
    adapter.spawn(
        AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False),
        registration_token="T",
    )
    return client.containers.run.call_args.kwargs


def test_a_lane_gets_its_own_repos_mirror_read_only(write_config) -> None:
    kwargs = _kwargs_with_mirror(write_config, "acme/app")
    assert kwargs["volumes"]["/srv/mirrors/app.git"] == {
        "bind": "/cache/repo-mirror.git",
        "mode": "ro",
    }
    assert (
        kwargs["environment"]["GIT_ALTERNATE_OBJECT_DIRECTORIES"]
        == "/cache/repo-mirror.git/objects"
    )


def test_a_lane_never_sees_another_repos_mirror(write_config) -> None:
    """A mirror can hold private code, and lanes of several orgs share a host."""
    kwargs = _kwargs_with_mirror(write_config, "other/repo")
    assert "/srv/mirrors/app.git" not in kwargs["volumes"]
    assert "GIT_ALTERNATE_OBJECT_DIRECTORIES" not in kwargs["environment"]


def test_spawn_uses_the_hosts_own_runner_image(write_config) -> None:
    """A lane host's image is not powerserver's, so spawn must not hardcode the latter.

    The lane host builds :light (no Android SDK, which its allowed_classes forbid it
    from needing). Running the top-level :latest tag there 404s -- the proxy denies
    IMAGES and BUILD, so the controller cannot pull or build a missing image.
    """
    cfg = ControllerConfig.load(write_config(VALID_CONFIG))
    host_config = cfg.resolved_hosts()["powerserver"].model_copy(
        update={"runner_image": "homelab/github-actions-runner:light"}
    )
    adapter, client, _ = _adapter(write_config, host_config=host_config)
    job = QueuedJob(
        job_id=7, repo="alvaro-francisco-gil/homelab", labels=["self-hosted", "homelab"]
    )
    decision = AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)

    adapter.spawn(decision, registration_token="T")

    args, _ = client.containers.run.call_args
    assert args[0] == "homelab/github-actions-runner:light"


def test_spawn_falls_back_to_the_top_level_runner_image(write_config) -> None:
    """A host that names no image of its own runs the shared one."""
    adapter, client, cfg = _adapter(write_config)
    job = QueuedJob(
        job_id=8, repo="alvaro-francisco-gil/homelab", labels=["self-hosted", "homelab"]
    )
    adapter.spawn(
        AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False),
        registration_token="T",
    )
    args, _ = client.containers.run.call_args
    assert args[0] == cfg.runner_image


def test_spawn_emulator_lane_gets_kvm(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    job = QueuedJob(job_id=7, repo="ordago-app/ordago-apps", labels=["self-hosted", "android-e2e"])
    decision = AdmitDecision(job=job, class_name="emulator", ram_mb=2500, needs_kvm=True)

    adapter.spawn(decision, registration_token="TOK")

    _, kwargs = client.containers.run.call_args
    assert kwargs["devices"] == ["/dev/kvm:/dev/kvm:rwm"]
    assert kwargs["group_add"] == ["994"]
    assert kwargs["environment"]["SKIP_ANDROID_SDK"] == "0"
    # emulator lane: HDD base bound; runner creates its per-lane subdir inside it
    assert kwargs["volumes"]["/opt/personal/github-actions/ci-controller"] == {
        "bind": "/runner-base",
        "mode": "rw",
    }
    assert kwargs["environment"]["RUNNER_WORKDIR"] == "/runner-base/powerserver-cici-7-000001-work"


def test_list_lanes(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.id = "abc123"
    container.labels = {LANE_LABEL: "powerserver-cici-9", JOB_LABEL: "9"}
    client.containers.list.return_value = [container]

    lanes = adapter.list_lanes()

    assert len(lanes) == 1
    assert lanes[0].lane_id == "powerserver-cici-9"
    assert lanes[0].job_id == 9
    assert lanes[0].container_id == "abc123"
    # No class label: this container predates CLASS_LABEL, so its class is unknown
    # rather than assumed — the controller prices unknowns at the largest class.
    assert lanes[0].class_name is None
    _, kwargs = client.containers.list.call_args
    assert kwargs["filters"] == {"label": LANE_LABEL}


def test_spawn_stamps_lane_identity_on_the_container(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    client.containers.run.return_value = MagicMock(id="deadbeef")
    job = QueuedJob(
        job_id=7,
        repo="alvaro-francisco-gil/homelab",
        labels=["self-hosted", "homelab"],
        workflow="CI",
        job_name="pytest",
    )
    decision = AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)

    lane_id, container_id = adapter.spawn(decision, registration_token="ARRT")

    labels = client.containers.run.call_args.kwargs["labels"]
    assert (lane_id, container_id) == ("powerserver-cici-7-000001", "deadbeef")
    assert labels[CLASS_LABEL] == "light"
    assert labels[HOST_LABEL] == "powerserver"


def test_two_lanes_for_the_same_job_get_distinct_identities(write_config) -> None:
    """A job whose lane was stolen is re-admitted while the first lane still runs. Both
    lanes must be able to coexist: same ledger, same Docker daemon, same runner names."""
    adapter, client, _ = _adapter(write_config)
    job = QueuedJob(job_id=7, repo="alvaro-francisco-gil/homelab", labels=["homelab"])
    decision = AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)

    first, _ = adapter.spawn(decision, registration_token="ARRT")
    second, _ = adapter.spawn(decision, registration_token="ARRT")

    calls = client.containers.run.call_args_list
    names = [c.kwargs["name"] for c in calls]
    workdirs = [c.kwargs["environment"]["RUNNER_WORKDIR"] for c in calls]
    assert first != second
    assert len(set(names)) == 2
    assert len(set(workdirs)) == 2


def test_lane_id_keeps_the_host_and_job_prefix(write_config) -> None:
    """The prefix is what makes a lane greppable back to the job that motivated it."""
    adapter, _client, _ = _adapter(write_config)
    job = QueuedJob(job_id=7, repo="alvaro-francisco-gil/homelab", labels=["homelab"])
    decision = AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)

    lane_id, _ = adapter.spawn(decision, registration_token="ARRT")

    assert lane_id.startswith("powerserver-cici-7-")


def test_the_default_suffix_is_unique_per_spawn(write_config) -> None:
    """Production injects no suffix_factory, so the built-in one must not repeat."""
    cfg = ControllerConfig.load(write_config(VALID_CONFIG))
    client = MagicMock()
    adapter = DockerAdapter(
        client=client,
        config=cfg,
        host="powerserver",
        host_config=cfg.resolved_hosts()["powerserver"],
    )
    job = QueuedJob(job_id=7, repo="alvaro-francisco-gil/homelab", labels=["homelab"])
    decision = AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)

    ids = {adapter.spawn(decision, registration_token="ARRT")[0] for _ in range(50)}

    assert len(ids) == 50
    assert all(re.fullmatch(r"powerserver-cici-7-[0-9a-f]{6}", lane_id) for lane_id in ids)


def test_list_lanes_reads_the_class_label(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.id = "def456"
    container.labels = {
        LANE_LABEL: "powerserver-cici-11",
        JOB_LABEL: "11",
        CLASS_LABEL: "emulator",
    }
    client.containers.list.return_value = [container]

    lanes = adapter.list_lanes()

    assert lanes[0].class_name == "emulator"


def test_remove_ignores_missing(write_config) -> None:
    import docker.errors

    adapter, client, _ = _adapter(write_config)
    client.containers.get.side_effect = docker.errors.NotFound("gone")
    adapter.remove("ghost")  # must not raise


def test_sample_parses_ram_and_cpu(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.stats.return_value = {
        "memory_stats": {"usage": 2961178624, "stats": {"inactive_file": 0}},  # 2824 MiB
        "cpu_stats": {
            "cpu_usage": {"total_usage": 2000000000},
            "system_cpu_usage": 100000000000,
            "online_cpus": 8,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 1000000000},
            "system_cpu_usage": 99000000000,
        },
    }
    client.containers.get.return_value = container
    ram, cpu = adapter.sample("abc")
    assert ram == 2824
    assert round(cpu, 1) == 800.0  # (1e9 delta / 1e9 system delta) * 8 cpus * 100


def test_sample_excludes_reclaimable_page_cache(write_config) -> None:
    """A lane whose usage is mostly page cache must not report it as RAM.

    Regression: CI lanes charged the git checkout + shared pnpm-store reads to
    their cgroup, so `usage` showed >12 GB for jobs that only run `grep`.
    """
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.stats.return_value = {
        "memory_stats": {
            "usage": 13421772800,  # 12800 MiB total charged to the cgroup
            "stats": {"inactive_file": 13212057600},  # 12600 MiB of it page cache
        },
        "cpu_stats": {
            "cpu_usage": {"total_usage": 2000000000},
            "system_cpu_usage": 100000000000,
            "online_cpus": 8,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 1000000000},
            "system_cpu_usage": 99000000000,
        },
    }
    client.containers.get.return_value = container
    ram, _ = adapter.sample("abc")
    assert ram == 200


def test_sample_survives_missing_inactive_file(write_config) -> None:
    """Older daemons omit memory_stats.stats — fall back to raw usage, not a crash."""
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.stats.return_value = {
        "memory_stats": {"usage": 1073741824},  # 1024 MiB, no `stats` key
        "cpu_stats": {
            "cpu_usage": {"total_usage": 2000000000},
            "system_cpu_usage": 100000000000,
            "online_cpus": 8,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 1000000000},
            "system_cpu_usage": 99000000000,
        },
    }
    client.containers.get.return_value = container
    ram, _ = adapter.sample("abc")
    assert ram == 1024


def test_sample_returns_none_when_missing(write_config) -> None:
    import docker.errors

    adapter, client, _ = _adapter(write_config)
    client.containers.get.side_effect = docker.errors.NotFound("gone")
    assert adapter.sample("ghost") is None


def test_spawn_labels_the_lane_with_its_class(write_config) -> None:
    """reconcile() must be able to recover a lane's real class after a restart."""
    adapter, client, _ = _adapter(write_config)
    decision = AdmitDecision(
        job=QueuedJob(job_id=7, repo="alvaro-francisco-gil/homelab", labels=["homelab"]),
        class_name="light",
        ram_mb=700,
        needs_kvm=False,
        work_disk="ssd",
    )

    adapter.spawn(decision, registration_token="tok")

    assert client.containers.run.call_args.kwargs["labels"][CLASS_LABEL] == "light"


def test_list_lanes_reports_the_labelled_class(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.id = "cid"
    container.labels = {LANE_LABEL: "p-cici-7", JOB_LABEL: "7", CLASS_LABEL: "emulator"}
    client.containers.list.return_value = [container]

    (lane,) = adapter.list_lanes()

    assert lane.class_name == "emulator"


def test_list_lanes_tolerates_a_lane_spawned_before_the_class_label(write_config) -> None:
    """Lanes already running at deploy time carry no class label; that must not crash."""
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.id = "cid"
    container.labels = {LANE_LABEL: "p-cici-8", JOB_LABEL: "8"}
    client.containers.list.return_value = [container]

    (lane,) = adapter.list_lanes()

    assert lane.class_name is None


def test_cpu_shares_omitted_when_host_config_has_none(write_config) -> None:
    """powerserver's containers must be created byte-identically to today: no cpu_shares."""
    adapter, client, _ = _adapter(write_config)  # powerserver host_config: cpu_shares is None
    decision = AdmitDecision(
        job=QueuedJob(job_id=1, repo="alvaro-francisco-gil/homelab", labels=["homelab"]),
        class_name="light",
        ram_mb=700,
        needs_kvm=False,
    )

    adapter.spawn(decision, registration_token="tok")

    assert "cpu_shares" not in client.containers.run.call_args.kwargs


def test_cpu_shares_present_when_host_config_sets_it(write_config) -> None:
    cfg = ControllerConfig.load(write_config(VALID_CONFIG))
    host_config = cfg.resolved_hosts()["powerserver"].model_copy(update={"cpu_shares": 128})
    adapter, client, _ = _adapter(write_config, host_config=host_config)
    decision = AdmitDecision(
        job=QueuedJob(job_id=1, repo="alvaro-francisco-gil/homelab", labels=["homelab"]),
        class_name="light",
        ram_mb=700,
        needs_kvm=False,
    )

    adapter.spawn(decision, registration_token="tok")

    assert client.containers.run.call_args.kwargs["cpu_shares"] == 128


def test_spawn_labels_the_lane_with_its_host(write_config) -> None:
    cfg = ControllerConfig.load(write_config(VALID_CONFIG))
    host_config = cfg.resolved_hosts()["powerserver"].model_copy(update={"name": "powervaro-ci"})
    adapter, client, _ = _adapter(write_config, host="powervaro-ci", host_config=host_config)
    decision = AdmitDecision(
        job=QueuedJob(job_id=1, repo="alvaro-francisco-gil/homelab", labels=["homelab"]),
        class_name="light",
        ram_mb=700,
        needs_kvm=False,
    )

    adapter.spawn(decision, registration_token="tok")

    assert client.containers.run.call_args.kwargs["labels"][HOST_LABEL] == "powervaro-ci"


def test_list_lanes_reports_the_labelled_host(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.id = "cid"
    container.labels = {LANE_LABEL: "p-cici-7", JOB_LABEL: "7", HOST_LABEL: "powervaro-ci"}
    client.containers.list.return_value = [container]

    (lane,) = adapter.list_lanes()

    assert lane.host == "powervaro-ci"


def test_list_lanes_tolerates_a_lane_spawned_before_the_host_label(write_config) -> None:
    """Same tolerance as class_name: lanes predating HOST_LABEL must not crash."""
    adapter, client, _ = _adapter(write_config)
    container = MagicMock()
    container.id = "cid"
    container.labels = {LANE_LABEL: "p-cici-8", JOB_LABEL: "8"}
    client.containers.list.return_value = [container]

    (lane,) = adapter.list_lanes()

    assert lane.host is None


def test_ping_true_when_daemon_responds(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    client.ping.return_value = True

    assert adapter.ping() is True


def test_ping_false_on_docker_exception(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    client.ping.side_effect = docker.errors.DockerException("dead daemon")

    assert adapter.ping() is False


def test_ping_false_on_connection_error(write_config) -> None:
    """An unreachable tailnet address (e.g. a sleeping desktop) raises this, not a docker error."""
    adapter, client, _ = _adapter(write_config)
    client.ping.side_effect = ConnectionError("no route to host")

    assert adapter.ping() is False


HOSTS_CONFIG = """\
ram_budget_mb: 12000
max_concurrent_lanes: 8
default_class: light
default_host: powerserver
runner_image: homelab/github-actions-runner:latest
work_dirs:
  ssd: /mnt/ci-ssd/ci-controller
  hdd: /opt/personal/github-actions/ci-controller
classes:
  light:
    ram_mb: 700
    work_disk: ssd
review_admission:
  cheap_classes: []
  session_host: powerserver
  session_ram_mb: 600
repos:
  - project: homelab
    label_class:
      homelab: light
hosts:
  powerserver:
    docker_endpoint: tcp://docker-socket-proxy:2375
  powervaro-ci:
    docker_endpoint: tcp://100.64.0.1:2375
    cpu_shares: 128
"""


def test_docker_pool_builds_an_adapter_per_host(write_config) -> None:
    cfg = ControllerConfig.load(write_config(HOSTS_CONFIG))
    # Pre-created, because clients are now built lazily on first use: a factory that
    # populated `clients` on call would leave the dict empty until a host is touched.
    clients = defaultdict(MagicMock)

    def factory(endpoint: str):
        return clients[endpoint]

    pool = DockerPool(cfg, client_factory=factory)

    assert isinstance(pool.for_host("powerserver"), DockerAdapter)
    assert isinstance(pool.for_host("powervaro-ci"), DockerAdapter)
    # An adapter per host, but no client behind any of them yet — see
    # test_pool_construction_never_contacts_a_host for why that matters.
    assert set(clients) == set()


def test_docker_pool_for_host_unknown_raises_key_error(write_config) -> None:
    cfg = ControllerConfig.load(write_config(HOSTS_CONFIG))
    pool = DockerPool(cfg, client_factory=lambda endpoint: MagicMock())

    import pytest

    with pytest.raises(KeyError):
        pool.for_host("nonexistent")


def test_docker_pool_healthy_reports_only_hosts_that_ping(write_config) -> None:
    cfg = ControllerConfig.load(write_config(HOSTS_CONFIG))
    # Pre-created, because clients are now built lazily on first use: a factory that
    # populated `clients` on call would leave the dict empty until a host is touched.
    clients = defaultdict(MagicMock)

    def factory(endpoint: str):
        return clients[endpoint]

    pool = DockerPool(cfg, client_factory=factory)
    clients["tcp://docker-socket-proxy:2375"].ping.return_value = True
    clients["tcp://100.64.0.1:2375"].ping.side_effect = docker.errors.DockerException("asleep")

    healthy, _lanes = pool.snapshot()
    assert healthy == {"powerserver"}


def test_docker_pool_snapshot_skips_down_hosts(write_config) -> None:
    cfg = ControllerConfig.load(write_config(HOSTS_CONFIG))
    # Pre-created, because clients are now built lazily on first use: a factory that
    # populated `clients` on call would leave the dict empty until a host is touched.
    clients = defaultdict(MagicMock)

    def factory(endpoint: str):
        return clients[endpoint]

    pool = DockerPool(cfg, client_factory=factory)
    up = clients["tcp://docker-socket-proxy:2375"]
    down = clients["tcp://100.64.0.1:2375"]
    up.ping.return_value = True
    up.containers.list.return_value = []
    down.ping.side_effect = ConnectionError("unreachable")

    healthy, lanes = pool.snapshot()

    assert set(lanes) == {"powerserver"}
    assert lanes["powerserver"] == []
    # Health and lanes come from the same pass, so they can never disagree.
    assert healthy == set(lanes)


def test_pool_construction_never_contacts_a_host(write_config) -> None:
    """Building the pool must not touch the network.

    Production incident: docker.DockerClient contacts the daemon inside its own
    constructor (_retrieve_server_version), so building every client eagerly meant one
    unreachable lane host raised out of DockerPool.__init__ — before the controller
    reached the health check that exists to skip exactly that host. The controller
    crash-looped at startup and took CI down with it. Every other test injected a fake
    factory, so none of them ever ran the real constructor.
    """
    cfg = ControllerConfig.load(write_config(HOSTS_CONFIG))
    calls: list[str] = []

    def factory(endpoint: str):
        calls.append(endpoint)
        return MagicMock()

    pool = DockerPool(cfg, client_factory=factory)

    assert calls == [], "no client may be built until a host is actually used"

    pool.for_host("powerserver").ping()
    assert calls == ["tcp://docker-socket-proxy:2375"], "only the used host's client is built"


def test_an_unreachable_host_reports_unhealthy_instead_of_raising(write_config) -> None:
    """The real failure path, through the real default factory.

    A host whose name does not resolve must degrade to ping()==False, not an exception.
    `.invalid` is reserved by RFC 2606 and can never resolve, so this needs no network.
    """
    cfg = ControllerConfig.load(
        write_config(
            HOSTS_CONFIG.replace(
                "tcp://100.64.0.1:2375", "tcp://powervaro-ci.does-not-exist.invalid:2375"
            )
        )
    )

    pool = DockerPool(cfg)  # no factory: the real docker.DockerClient path

    healthy, lanes = pool.snapshot()
    assert "powervaro-ci" not in healthy
    assert "powervaro-ci" not in lanes


def test_a_host_that_wakes_up_rejoins_the_pool_on_a_later_tick(write_config) -> None:
    """A failed client build must NOT be cached — the whole point of an opportunistic host.

    The desktop is expected to sleep and wake. If the first failed construction were
    remembered, that host would report unhealthy forever and only a controller restart
    would recover it — silently converting "the desktop was asleep for an hour" into
    "the second host never comes back". Lazy construction alone does not guarantee this:
    an implementation that stored the failure would pass every other test here.
    """
    cfg = ControllerConfig.load(write_config(HOSTS_CONFIG))
    live = MagicMock()
    live.ping.return_value = True
    live.containers.list.return_value = []
    asleep = {"desktop": True}

    def factory(endpoint: str):
        if endpoint == "tcp://100.64.0.1:2375" and asleep["desktop"]:
            raise docker.errors.DockerException("host is asleep")
        return live

    pool = DockerPool(cfg, client_factory=factory)

    healthy, _lanes = pool.snapshot()
    assert "powervaro-ci" not in healthy, "asleep host must be unhealthy"

    asleep["desktop"] = False  # the desktop wakes up
    healthy, lanes = pool.snapshot()

    assert "powervaro-ci" in healthy, "a woken host must rejoin without a controller restart"
    assert lanes["powervaro-ci"] == []


def _lane_container(attrs):
    container = MagicMock()
    container.id = "abc123"
    container.labels = {LANE_LABEL: "powerserver-cici-7", JOB_LABEL: "7"}
    container.attrs = attrs
    return container


def test_lane_info_carries_the_container_start_time(write_config) -> None:
    """Sourced from the daemon, not stamped at spawn: a controller restart must not reset
    the age of a lane that never stopped running."""
    adapter, client, _ = _adapter(write_config)
    client.containers.list.return_value = [
        _lane_container({"State": {"StartedAt": "2026-08-12T15:34:28.228618094Z"}})
    ]

    (lane,) = adapter.list_lanes()

    # Nanosecond precision is truncated to micros; fromisoformat rejects 9 digits.
    expected = datetime(2026, 8, 12, 15, 34, 28, 228618, tzinfo=UTC).timestamp()
    assert lane.started_at == expected


def test_lane_start_time_falls_back_to_created_when_state_has_none(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    client.containers.list.return_value = [_lane_container({"Created": "2026-08-12T15:34:26Z"})]

    (lane,) = adapter.list_lanes()

    assert lane.started_at == datetime(2026, 8, 12, 15, 34, 26, tzinfo=UTC).timestamp()


def test_an_unusable_start_time_is_unknown_rather_than_zero(write_config) -> None:
    """Docker's zero value means the container never started. Parsing it as a real date
    would render the lane as ~2000 years old; None renders as unknown."""
    adapter, client, _ = _adapter(write_config)
    client.containers.list.return_value = [
        _lane_container({"State": {"StartedAt": "0001-01-01T00:00:00Z"}, "Created": "not a date"})
    ]

    (lane,) = adapter.list_lanes()

    assert lane.started_at is None


def test_count_review_sessions_counts_every_reviewer_instances_review_containers(
    write_config,
) -> None:
    """github-review labels each review container with its instance's name, and two
    instances may share a host: every one of them is RAM this host's lanes compete
    for, so the count is by the label's presence, whatever instance set it. Matching
    by name missed every review once the reviewer named them
    `review-<instance>-<account>-<job>`."""
    adapter, client, _ = _adapter(write_config)
    client.containers.list.return_value = [MagicMock(), MagicMock(), MagicMock()]

    assert adapter.count_review_sessions() == 3
    _, kwargs = client.containers.list.call_args
    assert kwargs["filters"] == {"label": REVIEW_INSTANCE_LABEL}
    assert not kwargs.get("all"), "a stopped review container holds no RAM"


ELASTIC_HOSTS_CONFIG = HOSTS_CONFIG.replace(
    "    cpu_shares: 128\n", "    cpu_shares: 128\n    ram_offer_reserve_mb: 1000\n"
)


def _elastic_pool(write_config) -> tuple[DockerPool, MagicMock, MagicMock]:
    cfg = ControllerConfig.load(write_config(ELASTIC_HOSTS_CONFIG))
    clients: defaultdict[str, MagicMock] = defaultdict(MagicMock)
    pool = DockerPool(cfg, client_factory=lambda endpoint: clients[endpoint])
    return pool, clients["tcp://docker-socket-proxy:2375"], clients["tcp://100.64.0.1:2375"]


def test_ram_offers_read_an_elastic_hosts_memtotal_minus_its_reserve(write_config) -> None:
    pool, powerserver, desktop = _elastic_pool(write_config)
    desktop.info.return_value = {"MemTotal": 6 * 1024**3}

    offers = pool.ram_offers({"powerserver", "powervaro-ci"})

    assert offers == {"powervaro-ci": 6 * 1024 - 1000}
    powerserver.info.assert_not_called()  # no reserve, so nothing to read there


def test_ram_offers_never_go_negative(write_config) -> None:
    pool, _powerserver, desktop = _elastic_pool(write_config)
    desktop.info.return_value = {"MemTotal": 512 * 1024**2}

    assert pool.ram_offers({"powervaro-ci"}) == {"powervaro-ci": 0}


def test_an_unreadable_offer_is_zero_not_the_ceiling(write_config) -> None:
    pool, _powerserver, desktop = _elastic_pool(write_config)
    desktop.info.side_effect = docker.errors.DockerException("403 INFO denied")

    assert pool.ram_offers({"powervaro-ci"}) == {"powervaro-ci": 0}


def test_ram_offers_skip_unhealthy_hosts(write_config) -> None:
    pool, _powerserver, desktop = _elastic_pool(write_config)

    assert pool.ram_offers({"powerserver"}) == {}
    desktop.info.assert_not_called()


# --- a host without its runner image ----------------------------------------------------


def _http_error(status: int, url: str, explanation: str) -> docker.errors.APIError:
    response = requests.Response()
    response.status_code = status
    response.url = url
    return docker.errors.APIError(explanation, response=response, explanation=explanation)


def _light_decision() -> AdmitDecision:
    job = QueuedJob(job_id=7, repo="ordago-app/ordago-apps", labels=["ordago-ci"])
    return AdmitDecision(job=job, class_name="light", ram_mb=700, needs_kvm=False)


def test_a_refused_pull_of_a_missing_image_reports_the_image_missing(write_config) -> None:
    """What a lane host's proxy (IMAGES: 0) answers when docker-py falls back to pulling."""
    adapter, client, cfg = _adapter(write_config)
    client.containers.run.side_effect = _http_error(
        403, "http://lane-host:2375/v1.47/images/create?tag=latest&fromImage=x", "Forbidden"
    )

    with pytest.raises(RunnerImageMissing) as exc:
        adapter.spawn(_light_decision(), registration_token="ARRT")

    assert exc.value.host == cfg.default_host
    assert exc.value.image == cfg.runner_image


def test_an_image_that_stays_absent_reports_the_image_missing(write_config) -> None:
    adapter, client, _ = _adapter(write_config)
    client.containers.run.side_effect = docker.errors.ImageNotFound("No such image: x")

    with pytest.raises(RunnerImageMissing):
        adapter.spawn(_light_decision(), registration_token="ARRT")


@pytest.mark.parametrize(
    "error",
    [
        _http_error(403, "http://lane-host:2375/v1.47/containers/create", "Forbidden"),
        _http_error(500, "http://lane-host:2375/v1.47/images/create", "registry down"),
        _http_error(409, "http://lane-host:2375/v1.47/containers/create", "name in use"),
    ],
    ids=["create-forbidden", "pull-500", "name-conflict"],
)
def test_other_spawn_errors_are_not_read_as_a_missing_image(write_config, error) -> None:
    adapter, client, _ = _adapter(write_config)
    client.containers.run.side_effect = error

    with pytest.raises(docker.errors.APIError):
        adapter.spawn(_light_decision(), registration_token="ARRT")
