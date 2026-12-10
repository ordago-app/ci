"""Ranking every listed account, of any kind, by how far behind its budget's pace it is.

The header set below is copied from a real probe of a `claude setup-token`
token on 2026-11-20: it is the only quota signal such a token can read. The
Codex payload is the shape the codex CLI's backend client parses from the
ChatGPT usage endpoint (`rate_limit.primary_window` / `secondary_window`).
"""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from src.config import ConfigError, Credit, QuotaRanking, ReviewConfig
from src.job_store import JobStatus, ReviewJobStore
from src.quota_rank import (
    CODEX_USAGE_URL,
    PROBE_URL,
    WEEK_SECONDS,
    QuotaBook,
    QuotaLedger,
    QuotaProber,
    Window,
    assess,
    credit_cycle,
    next_probe,
    order_chain,
    rank,
    run_free_reads,
    run_probes,
    window_kind,
    windows_from_codex_usage,
    windows_from_headers,
)
from src.worker import ReviewWorker

from tests.helpers import account, login, tick_and_drain, write_config

from .test_provider_failover import ScriptedProvider
from .test_worker_flow import FakeGitHub, FakeWorktrees

NOW = 1_795_100_000.0
HOUR = 3600.0
DAY = 24 * HOUR
MADRID = ZoneInfo("Europe/Madrid")

REAL_HEADERS = {
    "anthropic-ratelimit-unified-5h-status": "allowed",
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
    "anthropic-ratelimit-unified-reset": "1795140000",
    "anthropic-ratelimit-unified-5h-utilization": "0.58",
    "anthropic-ratelimit-unified-7d-reset": "1795298400",
    "anthropic-ratelimit-unified-5h-reset": "1795140000",
    "anthropic-ratelimit-unified-7d-status": "allowed",
    "anthropic-ratelimit-unified-7d-utilization": "0.47",
    "anthropic-ratelimit-unified-status": "allowed",
}

CODEX_USAGE = {
    "plan_type": "plus",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {
            "used_percent": 12,
            "limit_window_seconds": 18000,
            "reset_after_seconds": 9000,
            "reset_at": 1795109000,
        },
        "secondary_window": {
            "used_percent": 40,
            "limit_window_seconds": 604800,
            "reset_after_seconds": 200000,
            "reset_at": 1795300000,
        },
    },
    "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
}

RANKING = {
    "accounts": ["sub-a", "sub-b"],
    "probe_at": ["07:00", "12:01", "17:02"],
    "timezone": "Europe/Madrid",
    "probe_model": "claude-haiku-test",
}

API_ACCOUNT = {
    "kind": "claude",
    "auth": "api_key",
    "credential": {"env": "KEY_API"},
    "model": "m",
    "max_budget_usd": 3,
}
CREDIT = Credit(monthly_usd=200, renews_on_day=21)


def _at(*args: int) -> float:
    return datetime(*args, tzinfo=MADRID).timestamp()  # type: ignore[arg-type]


def weekly(ledger: QuotaLedger, name: str, used: float, hours_left: float) -> None:
    ledger.record(name, "period", Window(used, NOW + hours_left * HOUR, NOW, WEEK_SECONDS))


def book(ledger: QuotaLedger) -> QuotaBook:
    return QuotaBook(ledger)


def credit_book(ledger: QuotaLedger, spent: float) -> QuotaBook:
    return QuotaBook(
        ledger, credits={"api": CREDIT}, timezone="Europe/Madrid", spend=lambda *_: spent
    )


# --- reading ------------------------------------------------------------------


def test_reads_both_windows_from_a_real_probe_response() -> None:
    windows = windows_from_headers(REAL_HEADERS, NOW)

    assert windows["five_hour"] == Window(0.58, 1795140000.0, NOW, 5 * HOUR)
    assert windows["period"] == Window(0.47, 1795298400.0, NOW, WEEK_SECONDS)


def test_a_window_without_its_numbers_is_left_out_not_zeroed() -> None:
    headers = {"anthropic-ratelimit-unified-7d-reset": "1795298400"}

    assert windows_from_headers(headers, NOW) == {}


def test_review_events_name_the_window_they_report() -> None:
    assert window_kind("five_hour") == "five_hour"
    assert window_kind("seven_day") == "period"
    assert window_kind("weekly") == "period"
    assert window_kind("overage") is None


def test_reads_codex_windows_with_the_lengths_the_endpoint_reports() -> None:
    windows = windows_from_codex_usage(CODEX_USAGE, NOW)

    assert windows["five_hour"] == Window(0.12, 1795109000.0, NOW, 18000.0)
    assert windows["period"] == Window(0.40, 1795300000.0, NOW, 604800.0)


def test_a_codex_window_without_reset_at_resets_after_its_countdown() -> None:
    usage = json.loads(json.dumps(CODEX_USAGE))
    del usage["rate_limit"]["secondary_window"]["reset_at"]

    assert windows_from_codex_usage(usage, NOW)["period"].resets_at == NOW + 200000


def test_codex_windows_are_told_apart_by_length_not_by_slot() -> None:
    """A plan reporting only its weekly window, in the primary slot, still ranks."""
    usage = {"rate_limit": {"primary_window": CODEX_USAGE["rate_limit"]["secondary_window"]}}  # type: ignore[index]

    assert set(windows_from_codex_usage(usage, NOW)) == {"period"}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"rate_limit": None},
        {"rate_limit": {"primary_window": {"used_percent": "lots"}}},
        {"rate_limit": {"primary_window": {"used_percent": 5, "reset_at": 1}}},
    ],
)
def test_a_codex_payload_it_cannot_read_is_no_reading(payload) -> None:
    assert windows_from_codex_usage(payload, NOW) == {}


# --- the rule -----------------------------------------------------------------


def test_a_week_seventy_percent_used_with_a_day_left_is_about_0_157_behind_pace() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "sub", used=0.70, hours_left=24)

    verdict = assess(book(ledger).windows("sub", NOW), NOW)

    assert verdict.standing == "usable"
    assert verdict.elapsed == pytest.approx(6 / 7)
    assert verdict.slack == pytest.approx(0.157, abs=1e-3)


def test_an_unspent_credit_two_thirds_through_its_cycle_ranks_first() -> None:
    now = _at(2026, 12, 11)  # 20 of the 30 days from 11-21 to 12-21
    ledger = QuotaLedger()
    ledger.record("sub", "period", Window(0.70, now + DAY, now, WEEK_SECONDS))
    quota = credit_book(ledger, spent=0.0)

    verdict = assess(quota.windows("api", now), now)

    assert verdict.used == 0.0
    assert verdict.slack == pytest.approx(2 / 3)
    assert rank(["sub", "api"], quota, now) == ["api", "sub"]


def test_the_account_furthest_behind_pace_goes_first() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "early", used=0.10, hours_left=150)  # slack ~0.01
    weekly(ledger, "late", used=0.50, hours_left=30)  # slack ~0.32

    assert rank(["early", "late"], book(ledger), NOW) == ["late", "early"]


def test_an_account_ahead_of_pace_ranks_behind_one_on_pace() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "ahead", used=0.60, hours_left=120)  # slack ~ -0.31
    weekly(ledger, "on-pace", used=0.30, hours_left=120)  # slack ~ -0.01

    assert rank(["ahead", "on-pace"], book(ledger), NOW) == ["on-pace", "ahead"]


def test_elapsed_is_clamped_to_the_period() -> None:
    window = Window(0.0, NOW + 2 * WEEK_SECONDS, NOW, WEEK_SECONDS)

    assert assess({"period": window}, NOW).elapsed == 0.0


def test_a_full_period_goes_last_but_stays_in_the_chain() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "full", used=0.97, hours_left=1)
    weekly(ledger, "ok", used=0.20, hours_left=150)

    assert rank(["full", "ok"], book(ledger), NOW) == ["ok", "full"]


def test_a_fresh_full_five_hour_window_goes_last() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "busy", used=0.10, hours_left=20)
    ledger.record("busy", "five_hour", Window(0.90, NOW + 2 * HOUR, NOW - 60, 5 * HOUR))
    weekly(ledger, "idle", used=0.40, hours_left=100)

    assert rank(["busy", "idle"], book(ledger), NOW) == ["idle", "busy"]


def test_a_codex_five_hour_window_fills_it_too() -> None:
    ledger = QuotaLedger()
    usage = json.loads(json.dumps(CODEX_USAGE))
    usage["rate_limit"]["primary_window"]["used_percent"] = 90
    for kind, window in windows_from_codex_usage(usage, NOW).items():
        ledger.record("codex", kind, window)

    assert assess(book(ledger).windows("codex", NOW), NOW).standing == "full"


def test_an_old_five_hour_reading_says_nothing_about_now() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "busy", used=0.10, hours_left=20)
    ledger.record("busy", "five_hour", Window(0.90, NOW + 2 * HOUR, NOW - HOUR, 5 * HOUR))
    weekly(ledger, "idle", used=0.40, hours_left=100)

    assert rank(["busy", "idle"], book(ledger), NOW) == ["busy", "idle"]


def test_no_readings_keeps_the_configured_order() -> None:
    assert rank(["b", "a", "c"], book(QuotaLedger()), NOW) == ["b", "a", "c"]


def test_unread_accounts_follow_ranked_ones_in_their_configured_order() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "read", used=0.9, hours_left=150)

    assert rank(["u1", "read", "u2"], book(ledger), NOW) == ["read", "u1", "u2"]


def test_a_reading_past_its_reset_or_a_day_old_is_no_reading() -> None:
    ledger = QuotaLedger()
    ledger.record("reset", "period", Window(0.1, NOW - 1, NOW - HOUR, WEEK_SECONDS))
    ledger.record("stale", "period", Window(0.1, NOW + 10 * HOUR, NOW - 25 * HOUR, WEEK_SECONDS))
    weekly(ledger, "read", used=0.9, hours_left=150)

    assert rank(["reset", "stale", "read"], book(ledger), NOW) == ["read", "reset", "stale"]


def test_the_assessment_reports_what_status_shows() -> None:
    ledger = QuotaLedger()
    ledger.record("sub", "period", Window(0.5, NOW + DAY, NOW - 600, WEEK_SECONDS))

    shown = assess(book(ledger).windows("sub", NOW), NOW).as_dict(NOW)

    assert shown["standing"] == "usable"
    assert shown["reading_age_seconds"] == 600
    assert set(shown) == {"standing", "used", "elapsed", "slack", "reading_age_seconds"}
    assert assess({}, NOW).as_dict(NOW) == {
        "standing": "unknown",
        "used": None,
        "elapsed": None,
        "slack": None,
        "reading_age_seconds": None,
    }


# --- credit cycles ------------------------------------------------------------


def test_a_cycle_starts_at_local_midnight_of_its_renewal_day() -> None:
    assert credit_cycle(CREDIT, MADRID, _at(2026, 12, 21, 0, 0, 1)) == (
        _at(2026, 12, 21),
        _at(2027, 1, 21),
    )


def test_the_day_before_renewal_is_still_the_previous_cycle() -> None:
    assert credit_cycle(CREDIT, MADRID, _at(2026, 12, 20, 23, 59)) == (
        _at(2026, 11, 21),
        _at(2026, 12, 21),
    )


def test_a_cycle_crosses_the_new_year() -> None:
    assert credit_cycle(CREDIT, MADRID, _at(2027, 1, 3)) == (_at(2026, 12, 21), _at(2027, 1, 21))


def test_a_cycle_is_as_long_as_its_month() -> None:
    first = Credit(monthly_usd=1, renews_on_day=1)
    start, end = credit_cycle(first, MADRID, _at(2027, 2, 10))

    assert (start, end) == (_at(2027, 2, 1), _at(2027, 3, 1))
    assert end - start == 28 * DAY


def test_credit_use_is_the_spend_since_the_cycle_started_over_the_budget() -> None:
    now = _at(2026, 12, 1)
    asked: list[tuple[str, float]] = []

    def spend(account: str, since: float) -> float:
        asked.append((account, since))
        return 50.0

    quota = QuotaBook(QuotaLedger(), credits={"api": CREDIT}, timezone="Europe/Madrid", spend=spend)
    window = quota.windows("api", now)["period"]

    assert asked == [("api", _at(2026, 11, 21))]
    assert window == Window(0.25, _at(2026, 12, 21), now, _at(2026, 12, 21) - _at(2026, 11, 21))


def test_credit_spend_is_read_from_the_job_store(tmp_path: Path) -> None:
    store = ReviewJobStore(tmp_path / "jobs.db")
    store.init()
    job = store.enqueue("o/r", "r", "api", 1, "sha", "base")
    store.record_provider_run(job.id, "api", 30.0)
    store.record_provider_run(job.id, "api", None)
    store.record_provider_run(job.id, "other", 99.0)
    credits = {"api": Credit(monthly_usd=120, renews_on_day=1)}
    quota = QuotaBook(QuotaLedger(), credits=credits, timezone="UTC", spend=store.cost_since)

    window = quota.windows("api", datetime.now().timestamp())["period"]

    assert window.utilization == pytest.approx(0.25)


def test_an_unreadable_spend_is_no_reading_not_a_failed_review() -> None:
    def broken(account: str, since: float) -> float:
        raise OSError("database is locked")

    quota = QuotaBook(QuotaLedger(), credits={"api": CREDIT}, timezone="UTC", spend=broken)

    assert quota.windows("api", NOW) == {}
    assert order_chain(["sub", "api"], ["sub", "api"], quota, NOW) == ["sub", "api"]


def test_a_spent_credit_is_full() -> None:
    quota = credit_book(QuotaLedger(), spent=195.0)

    assert assess(quota.windows("api", NOW), NOW).standing == "full"


# --- chains -------------------------------------------------------------------


def test_only_the_ranked_accounts_change_places_in_a_chain() -> None:
    ledger = QuotaLedger()
    weekly(ledger, "sub-a", used=0.1, hours_left=150)
    weekly(ledger, "sub-b", used=0.5, hours_left=20)
    chain = ["codex", "api", "sub-a", "sub-b", "api-last"]

    assert order_chain(chain, ["sub-a", "sub-b"], book(ledger), NOW) == [
        "codex",
        "api",
        "sub-b",
        "sub-a",
        "api-last",
    ]


def test_a_chain_of_mixed_kinds_is_ranked_together() -> None:
    now = _at(2026, 12, 11)
    ledger = QuotaLedger()
    on_pace = {
        "rate_limit": {
            "secondary_window": {
                "used_percent": 50,
                "limit_window_seconds": WEEK_SECONDS,
                "reset_at": now + 3.5 * DAY,
            }
        }
    }
    for kind, window in windows_from_codex_usage(on_pace, now).items():
        ledger.record("codex", kind, window)  # slack 0
    ledger.record("sub", "period", Window(0.70, now + DAY, now, WEEK_SECONDS))  # ~0.157
    quota = credit_book(ledger, spent=0.0)  # api: ~0.67
    chain = ["codex", "sub", "unranked", "api", "unread"]

    assert order_chain(chain, ["codex", "sub", "api", "unread"], quota, now) == [
        "api",
        "sub",
        "unranked",
        "codex",
        "unread",
    ]


# --- reading the accounts -----------------------------------------------------

MIXED = {
    "accounts": ["codex", "sub-a", "sub-b"],
    "probe_at": ["07:00"],
    "timezone": "Europe/Madrid",
    "probe_model": "claude-haiku-test",
}


def _prober(
    tmp_path: Path, ledger: QuotaLedger, environ: dict[str, str], *, codex_login: str | None = None
) -> QuotaProber:
    login_file = tmp_path / "codex-auth.json"
    if codex_login is not None:
        login_file.write_text(codex_login)
    config = write_config(
        tmp_path,
        {"homelab": {"providers": ["codex", "sub-a", "sub-b"]}},
        accounts={
            "codex": {"kind": "codex", "credential": {"file": str(login_file)}},
            "sub-a": account("sub-a"),
            "sub-b": account("sub-b"),
        },
        quota_ranking=MIXED,
    )
    return QuotaProber(
        accounts=config.accounts,
        ledger=ledger,
        model="claude-haiku-test",
        environ=environ,
        http=httpx.Client(),
        sleep=lambda _: None,
    )


@respx.mock
def test_a_probe_records_both_windows_and_sends_the_token(tmp_path: Path) -> None:
    route = respx.post(PROBE_URL).mock(return_value=httpx.Response(200, headers=REAL_HEADERS))
    ledger = QuotaLedger()

    _prober(tmp_path, ledger, {"TOKEN_SUB_A": "tok-a", "TOKEN_SUB_B": "tok-b"}).probe_all()

    assert route.call_count == 2
    assert route.calls[0].request.headers["Authorization"] == "Bearer tok-a"
    assert ledger.windows("sub-a")["period"].utilization == 0.47
    assert ledger.windows("sub-b")["five_hour"].utilization == 0.58


@respx.mock
def test_a_full_account_still_reports_through_its_429(tmp_path: Path) -> None:
    respx.post(PROBE_URL).mock(return_value=httpx.Response(429, headers=REAL_HEADERS))
    ledger = QuotaLedger()

    _prober(tmp_path, ledger, {"TOKEN_SUB_A": "tok-a"}).probe_all()

    assert "period" in ledger.windows("sub-a")


@respx.mock
def test_a_failing_probe_never_raises_and_the_next_account_is_still_read(tmp_path: Path) -> None:
    respx.post(PROBE_URL).mock(
        side_effect=[
            httpx.ConnectError("down"),
            httpx.ConnectError("down"),
            httpx.ConnectError("down"),
            httpx.Response(200, headers=REAL_HEADERS),
        ]
    )
    ledger = QuotaLedger()

    _prober(tmp_path, ledger, {"TOKEN_SUB_A": "tok-a", "TOKEN_SUB_B": "tok-b"}).probe_all()

    assert ledger.windows("sub-a") == {}
    assert "period" in ledger.windows("sub-b")


@respx.mock
def test_an_account_with_no_credential_is_skipped_without_a_request(tmp_path: Path) -> None:
    route = respx.post(PROBE_URL).mock(return_value=httpx.Response(200, headers=REAL_HEADERS))

    _prober(tmp_path, QuotaLedger(), {"TOKEN_SUB_B": "tok-b"}).probe_all()

    assert route.call_count == 1


@respx.mock
def test_codex_usage_is_read_with_the_login_and_never_refreshes_it(tmp_path: Path) -> None:
    usage = respx.get(CODEX_USAGE_URL).mock(return_value=httpx.Response(200, json=CODEX_USAGE))
    refresh = respx.post("https://auth.openai.com/oauth/token")
    the_login = login()
    ledger = QuotaLedger()

    _prober(tmp_path, ledger, {}, codex_login=the_login).read_free()

    sent = usage.calls[0].request
    tokens = json.loads(the_login)["tokens"]
    assert sent.headers["Authorization"] == f"Bearer {tokens['access_token']}"
    assert sent.headers["ChatGPT-Account-Id"] == tokens["account_id"]
    assert ledger.windows("codex")["period"].utilization == 0.40
    assert not refresh.called
    assert (tmp_path / "codex-auth.json").read_text() == the_login


@respx.mock
def test_a_free_read_spends_no_claude_tokens(tmp_path: Path) -> None:
    respx.get(CODEX_USAGE_URL).mock(return_value=httpx.Response(200, json=CODEX_USAGE))
    probe = respx.post(PROBE_URL)

    _prober(tmp_path, QuotaLedger(), {"TOKEN_SUB_A": "tok-a"}, codex_login=login()).read_free()

    assert not probe.called


@respx.mock
def test_the_probe_times_read_codex_too(tmp_path: Path) -> None:
    usage = respx.get(CODEX_USAGE_URL).mock(return_value=httpx.Response(200, json=CODEX_USAGE))

    _prober(tmp_path, QuotaLedger(), {}, codex_login=login()).probe_all()

    assert usage.call_count == 1


@pytest.mark.parametrize(
    "response",
    [httpx.Response(401, json={"error": "expired"}), httpx.Response(200, text="<html>")],
)
@respx.mock
def test_a_failed_codex_read_is_no_reading(tmp_path: Path, response) -> None:
    respx.get(CODEX_USAGE_URL).mock(return_value=response)
    ledger = QuotaLedger()

    _prober(tmp_path, ledger, {}, codex_login=login()).read_free()

    assert ledger.windows("codex") == {}


@respx.mock
def test_a_codex_account_with_no_login_file_is_no_reading(tmp_path: Path) -> None:
    usage = respx.get(CODEX_USAGE_URL)
    ledger = QuotaLedger()

    _prober(tmp_path, ledger, {}).read_free()

    assert ledger.windows("codex") == {}
    assert not usage.called


def test_the_next_probe_is_the_next_local_time_across_midnight_and_dst() -> None:
    settings = QuotaRanking.model_validate(RANKING)

    # 2026-11-20 10:00 UTC = 11:00 Madrid (CET)
    assert next_probe(settings, datetime(2026, 11, 20, 10, 0, tzinfo=UTC)).isoformat() == (
        "2026-11-20T12:01:00+01:00"
    )
    # 18:00 Madrid -> tomorrow 07:00
    assert next_probe(settings, datetime(2026, 11, 20, 17, 0, tzinfo=UTC)).isoformat() == (
        "2026-11-21T07:00:00+01:00"
    )
    # summer time: 05:30 UTC = 07:30 CEST -> 12:01 CEST
    assert next_probe(settings, datetime(2026, 7, 1, 5, 30, tzinfo=UTC)).isoformat() == (
        "2026-07-01T12:01:00+02:00"
    )


def test_the_probe_loop_stops_when_told(tmp_path: Path) -> None:
    stop = threading.Event()
    stop.set()
    prober = _prober(tmp_path, QuotaLedger(), {})

    run_probes(QuotaRanking.model_validate(RANKING), prober, stop)  # returns, no probe


@respx.mock
def test_the_free_read_loop_reads_at_once_then_stops_when_told(tmp_path: Path) -> None:
    usage = respx.get(CODEX_USAGE_URL).mock(return_value=httpx.Response(200, json=CODEX_USAGE))
    stop = threading.Event()
    stop.set()

    run_free_reads(_prober(tmp_path, QuotaLedger(), {}, codex_login=login()), stop)

    assert usage.call_count == 1


# --- config -------------------------------------------------------------------


def _ranked_config(tmp_path: Path, ranking: dict, **accounts: dict) -> ReviewConfig:
    declared = {"codex": account("codex"), "sub-a": account("sub-a"), "sub-b": account("sub-b")}
    declared.update(accounts)
    return write_config(
        tmp_path,
        {"homelab": {"providers": list(declared)}},
        accounts=declared,
        quota_ranking=ranking,
    )


def test_every_kind_of_account_can_be_ranked(tmp_path: Path) -> None:
    config = _ranked_config(
        tmp_path,
        {
            **RANKING,
            "accounts": ["codex", "api", "sub-a"],
            "credits": {"api": {"monthly_usd": 200, "renews_on_day": 21}},
        },
        api=API_ACCOUNT,
    )

    assert config.quota_ranking is not None
    assert config.quota_ranking.credits["api"] == CREDIT


def test_only_declared_accounts_can_be_ranked(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not a declared account"):
        _ranked_config(tmp_path, {**RANKING, "accounts": ["sub-a", "ghost"]})


def test_a_ranked_api_key_account_needs_its_credit(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"needs a quota_ranking\.credits entry"):
        _ranked_config(tmp_path, {**RANKING, "accounts": ["sub-a", "api"]}, api=API_ACCOUNT)


@pytest.mark.parametrize("target", ["sub-a", "api", "nobody"])
def test_a_credit_is_only_for_a_ranked_api_key_account(tmp_path: Path, target: str) -> None:
    ranking = {**RANKING, "credits": {target: {"monthly_usd": 1, "renews_on_day": 1}}}
    with pytest.raises(ConfigError, match="credits names"):
        _ranked_config(tmp_path, ranking, api=API_ACCOUNT)


@pytest.mark.parametrize("day", [0, 29, 31])
def test_a_renewal_day_must_exist_in_every_month(tmp_path: Path, day: int) -> None:
    ranking = {
        **RANKING,
        "accounts": ["sub-a", "api"],
        "credits": {"api": {"monthly_usd": 1, "renews_on_day": day}},
    }
    with pytest.raises(ConfigError, match="renews_on_day"):
        _ranked_config(tmp_path, ranking, api=API_ACCOUNT)


def test_a_ranked_subscription_needs_a_probe_model(tmp_path: Path) -> None:
    ranking = {k: v for k, v in RANKING.items() if k != "probe_model"}
    with pytest.raises(ConfigError, match="probe_model"):
        _ranked_config(tmp_path, ranking)


def test_ranking_without_subscriptions_needs_no_probe_model(tmp_path: Path) -> None:
    ranking = {
        "accounts": ["codex", "api"],
        "probe_at": ["07:00"],
        "timezone": "UTC",
        "credits": {"api": {"monthly_usd": 1, "renews_on_day": 1}},
    }

    config = _ranked_config(tmp_path, ranking, api=API_ACCOUNT)

    assert config.quota_ranking is not None and config.quota_ranking.probe_model is None


@pytest.mark.parametrize(
    "override, message",
    [
        ({"timezone": "Mars/Olympus"}, "unknown timezone"),
        ({"probe_at": ["7:00"]}, "not HH:MM"),
        ({"accounts": ["sub-a"]}, "at least 2"),
    ],
)
def test_a_bad_ranking_block_stops_the_service(tmp_path: Path, override, message) -> None:
    with pytest.raises(ConfigError, match=message):
        write_config(
            tmp_path,
            {"homelab": {"providers": ["codex", "sub-a", "sub-b"]}},
            quota_ranking={**RANKING, **override},
        )


# --- the worker ---------------------------------------------------------------


def _worker(tmp_path: Path, config, ledger: QuotaLedger, providers: dict) -> ReviewWorker:
    store = ReviewJobStore(tmp_path / "jobs.db")
    store.init()
    return ReviewWorker(
        config=config,
        store=store,
        github=FakeGitHub(),
        worktrees=FakeWorktrees(tmp_path / "wt"),
        providers=providers,
        projects_root=tmp_path / "projects",
        reviewer_bot="reviewer[bot]",
        quota_ledger=ledger,
    )


def test_a_review_falls_over_to_the_subscription_furthest_behind_pace(tmp_path: Path) -> None:
    config = write_config(
        tmp_path,
        {"homelab": {"providers": ["codex", "sub-a", "sub-b"]}},
        quota_ranking=RANKING,
    )
    ledger = QuotaLedger()
    now = datetime.now().timestamp()
    ledger.record("sub-a", "period", Window(0.1, now + 150 * HOUR, now, WEEK_SECONDS))
    ledger.record("sub-b", "period", Window(0.5, now + 20 * HOUR, now, WEEK_SECONDS))
    providers = {
        "codex": ScriptedProvider("codex", unavailable="exhausted"),
        "sub-a": ScriptedProvider("sub-a"),
        "sub-b": ScriptedProvider("sub-b"),
    }
    worker = _worker(tmp_path, config, ledger, providers)

    tick_and_drain(worker)

    assert providers["sub-b"].runs == 1
    assert providers["sub-a"].runs == 0
    assert worker.store.list_by_status(JobStatus.POSTED)[0].provider == "sub-b"
    status = worker.quota_ranking()
    assert status is not None and status["order"] == ["sub-b", "sub-a"]


def test_an_unranked_account_keeps_its_slot(tmp_path: Path) -> None:
    config = write_config(
        tmp_path,
        {"homelab": {"providers": ["codex", "sub-a", "sub-b"]}},
        quota_ranking=RANKING,
    )
    ledger = QuotaLedger()
    now = datetime.now().timestamp()
    ledger.record("sub-b", "period", Window(0.0, now + 6 * HOUR, now, WEEK_SECONDS))
    worker = _worker(tmp_path, config, ledger, {})

    assert worker.review_chain(["codex", "sub-a", "sub-b"]) == ["codex", "sub-b", "sub-a"]


def test_a_credit_spent_by_this_instance_ranks_it_and_status_shows_why(tmp_path: Path) -> None:
    config = _ranked_config(
        tmp_path,
        {
            **RANKING,
            "accounts": ["codex", "api", "sub-a"],
            "credits": {"api": {"monthly_usd": 100, "renews_on_day": 1}},
        },
        api=API_ACCOUNT,
    )
    ledger = QuotaLedger()
    now = datetime.now().timestamp()
    # sub-a far ahead of its pace; codex unread; api has spent next to nothing.
    ledger.record("sub-a", "period", Window(0.9, now + 6.5 * DAY, now, WEEK_SECONDS))
    worker = _worker(tmp_path, config, ledger, {})
    job = worker.store.enqueue("o/r", "r", "api", 1, "sha", "base")
    worker.store.record_provider_run(job.id, "api", 0.01)

    assert worker.review_chain(["codex", "api", "sub-a", "sub-b"]) == [
        "api",
        "sub-a",
        "codex",
        "sub-b",
    ]
    status = worker.quota_ranking()
    assert status is not None
    assert status["order"] == ["api", "sub-a", "codex"]
    shown = status["accounts"]
    assert isinstance(shown, dict)
    assert shown["api"]["kind"] == "credit"
    assert shown["api"]["used"] == pytest.approx(0.0001)
    assert shown["sub-a"]["kind"] == "subscription"
    assert shown["sub-a"]["slack"] == pytest.approx(0.5 / 7 - 0.9)
    assert shown["codex"] == {
        "kind": "codex",
        "standing": "unknown",
        "used": None,
        "elapsed": None,
        "slack": None,
        "reading_age_seconds": None,
        "windows": {},
    }
