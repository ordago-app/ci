"""One reviewer instance's configuration: who it is, what it may spend, what it reviews.

Everything an instance differs by lives in this one file, so the same code runs
as any operator's reviewer on any Docker host. Nothing here defaults to one
operator's machine, account or bot: what has no safe default is required, and a
config that names something it never declared is refused at startup — not at
2am, on the failover nobody has exercised.

Secrets never appear in the file. A credential is a reference — an environment
variable or a file path inside the service container — resolved when a review
needs it, so a rotated key is picked up without a restart and a missing one
fails over (see `CredentialSource.read`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# Instance and account names end up in Docker container names and labels, so
# they keep to what both accept.
NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"
_REPO_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"


class ConfigError(ValueError):
    pass


class _Strict(BaseModel):
    # A misspelt key is a setting silently left at its default. Refuse it.
    model_config = ConfigDict(extra="forbid", frozen=True)


class CredentialSource(_Strict):
    """Where a secret is read from: exactly one of an env var or a file.

    Paths are inside the service container. The value is never logged."""

    env: str | None = None
    file: str | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> CredentialSource:
        if (self.env is None) == (self.file is None):
            raise ValueError("a credential names exactly one of `env:` or `file:`")
        return self

    def describe(self) -> str:
        return f"env {self.env}" if self.env is not None else f"file {self.file}"

    def read(self, environ: Mapping[str, str] | None = None) -> str:
        """The secret, stripped, or "" when it is unset, empty or unreadable.

        "" rather than an exception on purpose: for a review account, a missing
        credential is an outage of that account, and the chain moves on past it."""
        if self.env is not None:
            return (environ if environ is not None else os.environ).get(self.env, "").strip()
        assert self.file is not None
        try:
            return Path(self.file).read_text().strip()
        except OSError:
            return ""


class ClaudeAccount(_Strict):
    """One Anthropic account. Every one runs in the hardened claude-review container.

    `auth` decides who pays and which variable carries the secret:
    `subscription` is a Claude plan's OAuth token from `claude setup-token`
    (CLAUDE_CODE_OAUTH_TOKEN, spends the plan's limits); `api_key` is a Console
    key (ANTHROPIC_API_KEY, spends API credit). A container gets exactly one."""

    kind: Literal["claude"]
    auth: Literal["subscription", "api_key"]
    credential: CredentialSource
    model: str = Field(min_length=1)
    # Hard cap on what one review may spend, passed to the CLI. Required for an
    # API key: that account pays per token, and a PR is untrusted input that can
    # ask for a very long review.
    max_budget_usd: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def api_keys_are_capped(self) -> ClaudeAccount:
        if self.auth == "api_key" and self.max_budget_usd is None:
            raise ValueError("an api_key account needs max_budget_usd: it spends real credit")
        return self


class CodexAccount(_Strict):
    """One ChatGPT login for the codex CLI.

    `credential.file` is that login's `auth.json`. The service refreshes it in
    place (its refresh token is single-use), so it must be writable and no other
    process may refresh the same login — see providers/codex_auth.py."""

    kind: Literal["codex"]
    credential: CredentialSource
    # Empty = unpinned: the CLI uses whatever the subscription serves. Pinning
    # an id broke twice when OpenAI rotated its allowlist.
    model: str = ""

    @field_validator("credential")
    @classmethod
    def login_is_a_file(cls, value: CredentialSource) -> CredentialSource:
        if value.file is None:
            raise ValueError("a codex account's credential is its auth.json `file:`")
        return value


Account = Annotated[ClaudeAccount | CodexAccount, Field(discriminator="kind")]


class GitHubApp(_Strict):
    """The GitHub App the reviewer acts as: it reads PRs, fetches code, posts reviews.

    Install it on every account that owns a reviewed repo, with Pull requests:
    write, Contents: read, Checks: read, Metadata: read."""

    app_id: int = Field(gt=0)
    private_key: CredentialSource


class RepoPolicy(_Strict):
    # Filled from the map key: the key is the project slug, which names this
    # repo's clone and worktrees on disk.
    name: str = ""
    project: str = ""
    repo: str = Field(pattern=_REPO_PATTERN)
    # Ordered failover chain of account names, not a single choice. The first
    # entry does the review; a later one is tried only when the one before it
    # could not run at all (ProviderUnavailable). A one-entry list is a repo
    # that opts out of failover, which is a config decision, not a code path.
    providers: list[str] = Field(min_length=1)
    enabled: bool = True
    review_drafts: bool = False
    review_dependency_bots: bool = False
    # Bot logins whose PRs get the ordinary code review, as a person's would: an
    # agent that opens PRs under its own GitHub App. Named one by one, because a
    # bot PR spends the same review budget and nobody is watching it.
    review_bot_authors: list[str] = Field(default_factory=list)
    run_ci_first: bool = True
    review_mode: Literal["all", "labeled"] = "all"
    max_runtime_minutes: int = Field(default=30, ge=1)

    @field_validator("providers")
    @classmethod
    def providers_are_unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("providers must not repeat — a chain retries accounts, not itself")
        return value

    @field_validator("review_bot_authors")
    @classmethod
    def bot_authors_are_bot_logins(cls, value: list[str]) -> list[str]:
        not_bots = [login for login in value if not login.endswith("[bot]")]
        if not_bots:
            raise ValueError(
                f"review_bot_authors lists bot logins only (`name[bot]`), not {not_bots}:"
                " a person's PRs are reviewed already"
            )
        return value


class Limits(_Strict):
    """How hard the instance works, and how much any one PR may cost."""

    poll_interval_seconds: int = Field(default=60, ge=1)
    # Reviews in flight at once, on any account, oldest PR first. Each is its
    # own container (~600 MB); one PR runs one at a time.
    concurrency: int = Field(default=3, ge=1)
    max_attempts: int = Field(default=3, ge=1)
    # A failed review waits this long before its next attempt, independent of
    # the poll, so an outage does not spend every attempt in minutes.
    retry_backoff_seconds: int = Field(default=900, ge=0)
    # REQUEST_CHANGES verdicts per PR: the argument the cap bounds.
    max_rounds: int = Field(default=5, ge=1)
    # Provider invocations per PR, posted or not: the spend the cap bounds.
    max_runs: int = Field(default=10, ge=1)
    # A review interrupted by a restart gets its attempt back this many times;
    # after that the interruption counts, so a review that crashes or hangs the
    # service cannot retry forever.
    max_restart_refunds: int = Field(default=2, ge=0)
    # A job `running` this long with no runner holding it is treated as
    # interrupted. Must exceed max_runtime_minutes x the longest chain; the
    # worker refuses to start otherwise.
    stuck_running_seconds: int = Field(default=10800, ge=1)


class Credit(_Strict):
    """An API-key account's prepaid credit: what it may spend per cycle, and when
    the cycle renews (local midnight of that day of the month, in
    `quota_ranking.timezone`). 28 at most, so every month has the day."""

    monthly_usd: float = Field(gt=0)
    renews_on_day: int = Field(ge=1, le=28)


class QuotaRanking(_Strict):
    """Which accounts the reviewer reorders by how far behind their budget's pace
    they are, and when it reads their quota (see quota_rank.py).

    Each Claude subscription probe is a one-token request that opens the
    account's 5-hour window, so `probe_at` should be the times the operator
    wants windows to open. Codex accounts are read then too, and every 15
    minutes besides, since reading them costs nothing."""

    # Any declared accounts. The slots in a chain of accounts not listed never move.
    accounts: list[str] = Field(min_length=2)
    probe_at: list[str] = Field(min_length=1)
    timezone: str = Field(min_length=1)
    # The cheapest model the subscriptions serve: the probe needs only headers.
    # Required when a subscription is listed, unused otherwise.
    probe_model: str | None = Field(default=None, min_length=1)
    # One per listed api_key account, which has no quota to read: its use is
    # this instance's own recorded spend over the cycle's budget.
    credits: dict[str, Credit] = Field(default_factory=dict)

    @field_validator("accounts")
    @classmethod
    def accounts_are_unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("quota_ranking.accounts must not repeat")
        return value

    @field_validator("probe_at")
    @classmethod
    def times_are_hh_mm(cls, value: list[str]) -> list[str]:
        for hhmm in value:
            if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", hhmm):
                raise ValueError(f"probe_at {hhmm!r} is not HH:MM")
        return value

    @field_validator("timezone")
    @classmethod
    def timezone_exists(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value


def _is_api_key(account: ClaudeAccount | CodexAccount | None) -> bool:
    return isinstance(account, ClaudeAccount) and account.auth == "api_key"


def _check_ranking(
    ranking: QuotaRanking, accounts: Mapping[str, ClaudeAccount | CodexAccount], source: str
) -> None:
    """Each listed account is declared and has a way to be read: a subscription
    a probe model, an api_key account a credit, and a credit an account to fund."""
    for name in ranking.accounts:
        ranked = accounts.get(name)
        if ranked is None:
            raise ConfigError(
                f"{source}: quota_ranking names {name!r}, which is not a declared account"
            )
        if _is_api_key(ranked) and name not in ranking.credits:
            raise ConfigError(
                f"{source}: quota_ranking lists api_key account {name!r}, which needs a "
                "quota_ranking.credits entry: its credit has no balance to read"
            )
        if (
            isinstance(ranked, ClaudeAccount)
            and ranked.auth == "subscription"
            and ranking.probe_model is None
        ):
            raise ConfigError(
                f"{source}: quota_ranking lists subscription {name!r}, so it needs "
                "probe_model to read it with"
            )
    for name in ranking.credits:
        if name not in ranking.accounts or not _is_api_key(accounts.get(name)):
            raise ConfigError(
                f"{source}: quota_ranking.credits names {name!r}, which is not an api_key "
                "account listed in quota_ranking.accounts"
            )


class _RawConfig(_Strict):
    instance: str = Field(pattern=NAME_PATTERN)
    reviewer_bot: str = Field(min_length=1)
    github_app: GitHubApp
    accounts: dict[str, Account] = Field(min_length=1)
    repos: dict[str, RepoPolicy]
    limits: Limits = Limits()
    quota_ranking: QuotaRanking | None = None


@dataclass(frozen=True)
class ReviewConfig:
    instance: str
    reviewer_bot: str
    github_app: GitHubApp
    accounts: dict[str, ClaudeAccount | CodexAccount]
    repos: dict[str, RepoPolicy]
    limits: Limits
    quota_ranking: QuotaRanking | None = None

    @classmethod
    def load(cls, path: Path) -> ReviewConfig:
        try:
            raw = _RawConfig.model_validate(yaml.safe_load(path.read_text()) or {})
        except (OSError, ValidationError, yaml.YAMLError) as exc:
            raise ConfigError(f"invalid review config {path}: {exc}") from exc
        return cls._checked(raw, source=str(path))

    @classmethod
    def _checked(cls, raw: _RawConfig, *, source: str) -> ReviewConfig:
        for name in raw.accounts:
            if not re.fullmatch(NAME_PATTERN, name):
                raise ConfigError(
                    f"{source}: account name {name!r} must match {NAME_PATTERN} "
                    "(it names the account's review containers)"
                )
        logins: dict[str, str] = {}
        for name, account in raw.accounts.items():
            if isinstance(account, CodexAccount):
                login = str(account.credential.file)
                if login in logins:
                    raise ConfigError(
                        f"{source}: codex accounts {logins[login]!r} and {name!r} share the "
                        f"login {login}; its refresh token is single-use, so two refreshers "
                        "log it out"
                    )
                logins[login] = name
        if raw.quota_ranking is not None:
            _check_ranking(raw.quota_ranking, raw.accounts, source)

        repos: dict[str, RepoPolicy] = {}
        for name, repo in raw.repos.items():
            if not re.fullmatch(NAME_PATTERN, name):
                raise ConfigError(
                    f"{source}: repo key {name!r} must match {NAME_PATTERN} "
                    "(it names the repo's clone on disk)"
                )
            undeclared = [p for p in repo.providers if p not in raw.accounts]
            if undeclared:
                raise ConfigError(
                    f"{source}: repo {name!r} names undeclared account(s) "
                    f"{', '.join(undeclared)} (declared: {', '.join(sorted(raw.accounts))})"
                )
            repos[name] = repo.model_copy(update={"name": name, "project": name})
        listed = [r.repo for r in repos.values()]
        twice = sorted({r for r in listed if listed.count(r) > 1})
        if twice:
            raise ConfigError(f"{source}: a GitHub repo is listed twice: {', '.join(twice)}")
        return cls(
            instance=raw.instance,
            reviewer_bot=raw.reviewer_bot,
            github_app=raw.github_app,
            accounts=dict(raw.accounts),
            repos=repos,
            limits=raw.limits,
            quota_ranking=raw.quota_ranking,
        )

    def enabled_repos(self) -> list[RepoPolicy]:
        return [repo for repo in self.repos.values() if repo.enabled]
