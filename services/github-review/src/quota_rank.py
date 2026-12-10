"""Order a chain's ranked accounts by how far behind their budget's pace each is.

Every account spends a budget over a period that renews whether or not it was
spent: a Claude subscription's or a Codex login's week, an API key's monthly
credit. By any instant the share of the period gone by is the share it could
have used; what it used less than that is what it is most at risk of losing
at the reset. So each account's slack is `elapsed - used` (both fractions of
its period), and the cheapest review is taken from the account with the most
slack. The fixed `providers` chain can't know that; this module refills the
slots the listed accounts hold in it, and only those.

Where the numbers come from, per kind:

* Claude subscription. A `claude setup-token` token cannot read
  `/api/oauth/usage` (403 `oauth_scope_insufficient`, it lacks `user:profile`;
  tested 2026-11-20). Every Messages response carries the account's
  `anthropic-ratelimit-unified-*` headers instead, so `QuotaProber` sends a
  one-token request per account at fixed times of day, and the review runs add
  whatever their `rate_limit_event` says in between. A request opens the
  account's 5-hour window, so the probe times are meant to be the times the
  operator wants windows to open anyway; a free-running poll would open
  windows at random.
* Codex. The ChatGPT backend's usage endpoint, which the codex CLI's
  app-server reads for `account/rateLimits/read`, answers with the login's
  5-hour and weekly windows without spending anything or opening a window.
  Read at the probe times and every `FREE_READ_INTERVAL_SECONDS`. The login's
  access token is only read here, never refreshed: `CodexAuthOwner` is the
  login's one refresher, and keeps that token valid.
* Claude API key. No balance API is open to us, so its use is this instance's
  own recorded spend on it since the credit cycle began, over the cycle's
  budget (`QuotaRanking.credits`). Anything else drawing on the same credit is
  invisible here, so this under-counts; when the credit runs dry the API
  refuses and failover moves on.

What the ranking may not do is fail closed. An account with no reading keeps
its configured place behind the ranked ones, and a full one moves last rather
than out: failover still reaches it, because readings are hours old and a
"full" account may have reset since.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import httpx

from .config import ClaudeAccount, CodexAccount, Credit, QuotaRanking

_log = logging.getLogger(__name__)

# "period" is the budget the account is ranked by (a week, or a credit cycle);
# "five_hour" only says whether it has room right now.
WindowKind = Literal["five_hour", "period"]
AccountKind = Literal["subscription", "codex", "credit"]
Standing = Literal["usable", "unknown", "full"]

FIVE_HOUR_SECONDS = 5 * 3600.0
WEEK_SECONDS = 7 * 24 * 3600.0
# A Codex window longer than this is its budget period; a shorter one its 5-hour window.
_SHORT_WINDOW_MAX_SECONDS = 24 * 3600.0

# An account above either share is treated as unable to take a review now.
PERIOD_FULL = 0.95
FIVE_HOUR_FULL = 0.85
# A 5-hour reading describes minutes, not hours: older than this it says nothing
# about whether the window has room now, and failover covers the gap.
FIVE_HOUR_TRUSTED_SECONDS = 15 * 60
# Subscriptions are probed a few times a day; use only grows between readings,
# so one up to a day old still ranks, and an older one is no reading.
PERIOD_TRUSTED_SECONDS = 24 * 3600
FREE_READ_INTERVAL_SECONDS = 15 * 60

PROBE_URL = "https://api.anthropic.com/v1/messages"
# Subscription OAuth tokens are accepted on the Messages API only as Claude Code.
_PROBE_SYSTEM = "You are Claude Code, Anthropic's official CLI for Claude."
# The codex CLI's backend client: base `https://chatgpt.com/backend-api` plus
# `/wham/usage` (codex 0.172.0), authenticated as the login's ChatGPT account.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_ATTEMPTS = 3
_BACKOFF_SECONDS = (5.0, 15.0)


@dataclass(frozen=True)
class Window:
    utilization: float
    resets_at: float
    observed_at: float
    length_seconds: float

    def elapsed(self, now: float) -> float:
        """Share of the window gone by at `now`, in [0, 1]."""
        return min(1.0, max(0.0, 1.0 - (self.resets_at - now) / self.length_seconds))

    def as_dict(self) -> dict[str, float]:
        return {
            "utilization": self.utilization,
            "resets_at": self.resets_at,
            "observed_at": self.observed_at,
            "length_seconds": self.length_seconds,
        }


class QuotaLedger:
    """The latest reading of each subscription's and Codex login's windows.

    In memory on purpose, like the worker's outages: after a restart the ranking
    falls back to the configured order until the next reading, rather than
    ranking on numbers of unknown age."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, dict[WindowKind, Window]] = {}

    def record(self, account: str, kind: WindowKind, window: Window) -> None:
        with self._lock:
            self._windows.setdefault(account, {})[kind] = window

    def windows(self, account: str) -> dict[WindowKind, Window]:
        with self._lock:
            return dict(self._windows.get(account, {}))


# --- readings -----------------------------------------------------------------


def windows_from_headers(headers: Mapping[str, str], now: float) -> dict[WindowKind, Window]:
    """The windows an `anthropic-ratelimit-unified-*` header set describes.

    A window missing either its utilization or its reset is left out, not
    zero-filled: a missing number is not an empty account."""
    lowered = {k.lower(): v for k, v in headers.items()}
    found: dict[WindowKind, Window] = {}
    prefixes: tuple[tuple[WindowKind, str], ...] = (("five_hour", "5h"), ("period", "7d"))
    for kind, prefix in prefixes:
        raw_util = lowered.get(f"anthropic-ratelimit-unified-{prefix}-utilization")
        raw_reset = lowered.get(f"anthropic-ratelimit-unified-{prefix}-reset")
        try:
            utilization, resets_at = float(raw_util or ""), float(raw_reset or "")
        except ValueError:
            continue
        found[kind] = subscription_window(kind, utilization, resets_at, now)
    return found


def subscription_window(
    kind: WindowKind, utilization: float, resets_at: float, observed_at: float
) -> Window:
    length = FIVE_HOUR_SECONDS if kind == "five_hour" else WEEK_SECONDS
    return Window(utilization, resets_at, observed_at, length)


def window_kind(limit_type: str) -> WindowKind | None:
    """The window a CLI `rate_limit_event`'s `rateLimitType` reports on, if one we rank by."""
    if limit_type == "five_hour":
        return "five_hour"
    if limit_type in ("seven_day", "weekly"):
        return "period"
    return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def windows_from_codex_usage(payload: object, now: float) -> dict[WindowKind, Window]:
    """The windows a ChatGPT usage response describes, told apart by their length.

    `rate_limit.primary_window` and `secondary_window` each carry `used_percent`
    (0-100), `limit_window_seconds`, and `reset_at` (epoch seconds) or
    `reset_after_seconds`. A window missing a number is left out."""
    rate_limit = payload.get("rate_limit") if isinstance(payload, dict) else None
    if not isinstance(rate_limit, dict):
        return {}
    found: dict[WindowKind, Window] = {}
    for slot in ("primary_window", "secondary_window"):
        raw = rate_limit.get(slot)
        if not isinstance(raw, dict):
            continue
        used = _number(raw.get("used_percent"))
        length = _number(raw.get("limit_window_seconds"))
        resets_at = _number(raw.get("reset_at"))
        if resets_at is None and (after := _number(raw.get("reset_after_seconds"))) is not None:
            resets_at = now + after
        if used is None or length is None or length <= 0 or resets_at is None:
            continue
        kind: WindowKind = "period" if length > _SHORT_WINDOW_MAX_SECONDS else "five_hour"
        found[kind] = Window(used / 100, resets_at, now, length)
    return found


def credit_cycle(credit: Credit, zone: ZoneInfo, now: float) -> tuple[float, float]:
    """Start and end of the credit cycle `now` falls in: local midnight of the
    renewal day, to the same day of the next month."""
    local = datetime.fromtimestamp(now, zone)
    start = datetime(local.year, local.month, credit.renews_on_day, tzinfo=zone)
    if start > local:
        start = _add_months(start, -1)
    return start.timestamp(), _add_months(start, 1).timestamp()


def _add_months(day: datetime, months: int) -> datetime:
    index = day.year * 12 + day.month - 1 + months
    return day.replace(year=index // 12, month=index % 12 + 1)


def account_kind(account: ClaudeAccount | CodexAccount) -> AccountKind:
    if isinstance(account, CodexAccount):
        return "codex"
    return "subscription" if account.auth == "subscription" else "credit"


def _no_spend(account: str, since: float) -> float:
    raise LookupError(f"no spend source for credit account {account}")


class QuotaBook:
    """Every account's windows: read ones from the ledger, credits from their spend.

    `spend(account, since)` is what this instance recorded the account spending
    since `since` (`ReviewJobStore.cost_since`): persistent, so a credit's use
    survives a restart."""

    def __init__(
        self,
        ledger: QuotaLedger,
        *,
        credits: Mapping[str, Credit] | None = None,
        timezone: str = "UTC",
        spend: Callable[[str, float], float] = _no_spend,
    ) -> None:
        self._ledger = ledger
        self._credits = dict(credits or {})
        self._zone = ZoneInfo(timezone)
        self._spend = spend

    def windows(self, account: str, now: float) -> dict[WindowKind, Window]:
        credit = self._credits.get(account)
        if credit is None:
            return self._ledger.windows(account)
        start, end = credit_cycle(credit, self._zone, now)
        try:
            spent = self._spend(account, start)
        except Exception:
            # Ranking must not cost a review: an unreadable spend is no reading.
            _log.exception("reading %s's credit spend failed", account)
            return {}
        return {"period": Window(spent / credit.monthly_usd, end, now, end - start)}


# --- the rule -----------------------------------------------------------------


@dataclass(frozen=True)
class Assessment:
    standing: Standing
    used: float | None = None
    elapsed: float | None = None
    slack: float | None = None
    observed_at: float | None = None

    def as_dict(self, now: float) -> dict[str, object]:
        return {
            "standing": self.standing,
            "used": self.used,
            "elapsed": self.elapsed,
            "slack": self.slack,
            "reading_age_seconds": None if self.observed_at is None else now - self.observed_at,
        }


def assess(windows: Mapping[WindowKind, Window], now: float) -> Assessment:
    """Whether an account can take a review now, and how far behind its pace it is."""
    period = windows.get("period")
    if (
        period is None
        or period.resets_at <= now
        or now - period.observed_at > PERIOD_TRUSTED_SECONDS
    ):
        return Assessment("unknown")
    elapsed = period.elapsed(now)
    numbers = {
        "used": period.utilization,
        "elapsed": elapsed,
        "slack": elapsed - period.utilization,
        "observed_at": period.observed_at,
    }
    if period.utilization >= PERIOD_FULL:
        return Assessment("full", **numbers)
    five = windows.get("five_hour")
    if (
        five is not None
        and five.resets_at > now
        and now - five.observed_at <= FIVE_HOUR_TRUSTED_SECONDS
        and five.utilization >= FIVE_HOUR_FULL
    ):
        return Assessment("full", **numbers)
    return Assessment("usable", **numbers)


def rank(accounts: Sequence[str], book: QuotaBook, now: float) -> list[str]:
    """Usable accounts furthest behind pace first, then unread ones, then full ones.

    Ties and the unread and full groups keep the order they were given in, so an
    instance with no readings at all reviews exactly as its config says."""
    usable: list[tuple[float, str]] = []
    unknown: list[str] = []
    full: list[str] = []
    for name in accounts:
        verdict = assess(book.windows(name, now), now)
        if verdict.standing == "usable":
            assert verdict.slack is not None
            usable.append((verdict.slack, name))
        elif verdict.standing == "unknown":
            unknown.append(name)
        else:
            full.append(name)
    usable.sort(key=lambda pair: pair[0], reverse=True)
    return [name for _, name in usable] + unknown + full


def order_chain(
    chain: Sequence[str], ranked: Sequence[str], book: QuotaBook, now: float
) -> list[str]:
    """`chain` with the slots its ranked accounts hold refilled in ranked order.

    Every other entry stays where the config put it: with `[sub-a, sub-b]`
    ranked, `[codex, api, sub-a, sub-b]` can become `[codex, api, sub-b, sub-a]`,
    never `[sub-b, codex, ...]`."""
    members = [name for name in chain if name in ranked]
    reordered = iter(rank(members, book, now))
    return [next(reordered) if name in ranked else name for name in chain]


# --- reading the accounts -----------------------------------------------------


class QuotaProber:
    """Reads the ranked subscriptions (one-token probe) and Codex logins (free).

    API-key accounts are never sent anything: their use comes from the job store."""

    def __init__(
        self,
        *,
        accounts: Mapping[str, ClaudeAccount | CodexAccount],
        ledger: QuotaLedger,
        model: str | None,
        environ: Mapping[str, str],
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._subscriptions = {
            name: account
            for name, account in accounts.items()
            if account_kind(account) == "subscription"
        }
        self._codex = {
            name: account for name, account in accounts.items() if isinstance(account, CodexAccount)
        }
        if self._subscriptions and model is None:
            raise ValueError("probing a subscription needs a probe model")
        self._ledger = ledger
        self._model = model
        self._environ = environ
        self._http = http or httpx.Client(timeout=30)
        self._sleep = sleep

    def probe_all(self) -> None:
        """Read every account. Never raises: a missed reading costs ranking, not reviews."""
        for name in self._subscriptions:
            self._guarded(self._probe, name)
        self.read_free()

    def read_free(self) -> None:
        """Read the accounts whose reading costs nothing: the Codex logins."""
        for name in self._codex:
            self._guarded(self._read_codex, name)

    def _guarded(self, read: Callable[[str], None], name: str) -> None:
        try:
            read(name)
        except Exception:
            _log.exception("quota read of %s failed", name)

    def _record(self, name: str, windows: Mapping[WindowKind, Window]) -> None:
        for kind, window in windows.items():
            self._ledger.record(name, kind, window)
        _log.info(
            "quota %s: %s",
            name,
            ", ".join(
                f"{kind} {w.utilization:.0%} until "
                f"{datetime.fromtimestamp(w.resets_at).isoformat(timespec='minutes')}"
                for kind, w in windows.items()
            ),
        )

    def _probe(self, name: str) -> None:
        token = self._subscriptions[name].credential.read(self._environ)
        if not token:
            _log.warning("quota probe skipped %s: no credential", name)
            return
        response = self._send(
            lambda: self._http.post(
                PROBE_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "anthropic-beta": "oauth-2025-04-20",
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": self._model,
                    "max_tokens": 1,
                    "system": _PROBE_SYSTEM,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        )
        windows = windows_from_headers(response.headers, time.time())
        if not windows:
            _log.warning(
                "quota probe of %s: HTTP %s carried no unified rate-limit headers",
                name,
                response.status_code,
            )
            return
        self._record(name, windows)

    def _read_codex(self, name: str) -> None:
        login = self._codex[name].credential.file
        assert login is not None
        try:
            tokens = json.loads(Path(login).read_text())["tokens"]
            access_token, account_id = str(tokens["access_token"]), str(tokens["account_id"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _log.warning("codex usage read skipped %s: no readable login (%s)", name, type(exc))
            return
        response = self._send(
            lambda: self._http.get(
                CODEX_USAGE_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "ChatGPT-Account-Id": account_id,
                    "User-Agent": "codex-cli",
                },
            )
        )
        if response.status_code != 200:
            _log.warning("codex usage read of %s: HTTP %s", name, response.status_code)
            return
        try:
            payload = response.json()
        except ValueError:
            _log.warning("codex usage read of %s: the answer is not JSON", name)
            return
        windows = windows_from_codex_usage(payload, time.time())
        if not windows:
            _log.warning("codex usage read of %s: no window in the answer", name)
            return
        self._record(name, windows)

    def _send(self, request: Callable[[], httpx.Response]) -> httpx.Response:
        """One request, retried only on transport errors and 5xx.

        A 4xx is an answer: a 429 still carries the headers that say the
        account is full, and a 401 will not improve on retry."""
        for attempt in range(_ATTEMPTS):
            try:
                response = request()
            except httpx.TransportError:
                if attempt == _ATTEMPTS - 1:
                    raise
            else:
                if response.status_code < 500 or attempt == _ATTEMPTS - 1:
                    return response
            self._sleep(_BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)])
        raise AssertionError("unreachable")


def next_probe(settings: QuotaRanking, after: datetime) -> datetime:
    """The first configured local time strictly after `after` (timezone-aware)."""
    zone = ZoneInfo(settings.timezone)
    local = after.astimezone(zone)
    for day in range(2):
        date = (local + timedelta(days=day)).date()
        for hhmm in sorted(settings.probe_at):
            hour, minute = (int(part) for part in hhmm.split(":"))
            candidate = datetime(date.year, date.month, date.day, hour, minute, tzinfo=zone)
            if candidate > local:
                return candidate
    raise AssertionError("probe_at is never empty")


def run_probes(settings: QuotaRanking, prober: QuotaProber, stop: threading.Event) -> None:
    """Read every account at each configured time until `stop` is set. Its own thread."""
    while True:
        now = datetime.now().astimezone()
        due = next_probe(settings, now)
        if stop.wait(timeout=(due - now).total_seconds()):
            return
        prober.probe_all()


def run_free_reads(prober: QuotaProber, stop: threading.Event) -> None:
    """Read the free accounts now and every FREE_READ_INTERVAL_SECONDS until `stop`
    is set, so a restart has Codex readings at once. Its own thread."""
    while True:
        prober.read_free()
        if stop.wait(timeout=FREE_READ_INTERVAL_SECONDS):
            return
