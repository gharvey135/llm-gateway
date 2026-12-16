"""Gateway configuration: loaded from one YAML file, validated up front so a bad
config fails at startup rather than on the first request."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    provider: str
    model: str

    @classmethod
    def parse(cls, raw: str) -> "Target":
        if not isinstance(raw, str) or "/" not in raw:
            raise ConfigError(f"target {raw!r} must look like 'provider/model'")
        provider, model = raw.split("/", 1)
        return cls(provider.strip(), model.strip())

    def __str__(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass
class Rule:
    name: str
    teams: list[str] | None = None
    tiers: list[str] | None = None
    min_prompt_tokens: int | None = None
    max_prompt_tokens: int | None = None
    use_tier: str | None = None
    chain: list[Target] | None = None


@dataclass
class TeamConfig:
    name: str
    key_hashes: list[str]
    monthly_budget_usd: float
    soft_limit_pct: float = 0.8
    tiers: list[str] | None = None  # None = all tiers allowed


@dataclass
class Price:
    input_per_mtok: float
    output_per_mtok: float


@dataclass
class ProviderConfig:
    name: str
    type: str
    options: dict = field(default_factory=dict)


@dataclass
class ServerConfig:
    usage_log: str | None = None
    log_prompts: bool = False
    max_attempts: int = 3
    request_timeout_s: float = 30.0
    retry_budget_ratio: float = 0.2
    retry_budget_capacity: float = 20.0
    metrics_token_env: str | None = None


@dataclass
class BreakerConfig:
    failure_threshold: int = 5
    cooldown_s: float = 30.0


@dataclass
class CacheConfig:
    enabled: bool = True
    ttl_s: float = 3600.0
    max_entries: int = 10_000


@dataclass
class GatewayConfig:
    server: ServerConfig
    breaker: BreakerConfig
    cache: CacheConfig
    providers: dict[str, ProviderConfig]
    tiers: dict[str, list[Target]]
    rules: list[Rule]
    pricing: dict[str, Price]
    teams: dict[str, TeamConfig]
    default_tier: str = "balanced"


def _list(value, what: str) -> list | None:
    if value is None:
        return None
    if isinstance(value, (str, int)):
        return [value]
    if isinstance(value, list):
        return value
    raise ConfigError(f"{what} must be a value or a list")


def parse_config(raw: dict) -> GatewayConfig:
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    server = ServerConfig(**(raw.get("server") or {}))
    breaker = BreakerConfig(**(raw.get("breaker") or {}))
    cache = CacheConfig(**(raw.get("cache") or {}))

    providers: dict[str, ProviderConfig] = {}
    for name, opts in (raw.get("providers") or {}).items():
        opts = dict(opts or {})
        ptype = opts.pop("type", None)
        if ptype not in ("anthropic", "openai_compat", "fake"):
            raise ConfigError(f"provider {name!r}: type must be anthropic, openai_compat or fake")
        providers[name] = ProviderConfig(name, ptype, opts)
    if not providers:
        raise ConfigError("at least one provider is required")

    tiers: dict[str, list[Target]] = {}
    for tier, targets in (raw.get("tiers") or {}).items():
        chain = [Target.parse(t) for t in _list(targets, f"tier {tier}") or []]
        if not chain:
            raise ConfigError(f"tier {tier!r} has no targets")
        tiers[tier] = chain
    if not tiers:
        raise ConfigError("at least one tier is required")

    default_tier = raw.get("default_tier", "balanced")
    if default_tier not in tiers:
        raise ConfigError(f"default_tier {default_tier!r} is not a defined tier")

    rules: list[Rule] = []
    for i, r in enumerate(raw.get("rules") or []):
        when = r.get("when") or {}
        then = r.get("then") or {}
        rule = Rule(
            name=r.get("name", f"rule-{i}"),
            teams=_list(when.get("team"), "when.team"),
            tiers=_list(when.get("tier"), "when.tier"),
            min_prompt_tokens=when.get("min_prompt_tokens"),
            max_prompt_tokens=when.get("max_prompt_tokens"),
            use_tier=then.get("tier"),
            chain=[Target.parse(t) for t in then["chain"]] if then.get("chain") else None,
        )
        if (rule.use_tier is None) == (rule.chain is None):
            raise ConfigError(f"rule {rule.name!r}: 'then' needs exactly one of tier or chain")
        if rule.use_tier and rule.use_tier not in tiers:
            raise ConfigError(f"rule {rule.name!r}: unknown tier {rule.use_tier!r}")
        rules.append(rule)

    pricing = {
        model: Price(float(p["input_per_mtok"]), float(p["output_per_mtok"]))
        for model, p in (raw.get("pricing") or {}).items()
    }

    teams: dict[str, TeamConfig] = {}
    seen_hashes: set[str] = set()
    for name, t in (raw.get("teams") or {}).items():
        hashes = [h.removeprefix("sha256:") for h in _list(t.get("keys"), f"team {name} keys") or []]
        for h in hashes:
            if len(h) != 64:
                raise ConfigError(f"team {name!r}: keys must be sha256 hex digests, not raw keys")
            if h in seen_hashes:
                raise ConfigError(f"team {name!r}: key hash is assigned to more than one team")
            seen_hashes.add(h)
        team_tiers = _list(t.get("tiers"), f"team {name} tiers")
        for tier in team_tiers or []:
            if tier not in tiers:
                raise ConfigError(f"team {name!r}: unknown tier {tier!r}")
        teams[name] = TeamConfig(
            name=name,
            key_hashes=hashes,
            monthly_budget_usd=float(t.get("monthly_budget_usd", 0)),
            soft_limit_pct=float(t.get("soft_limit_pct", 0.8)),
            tiers=team_tiers,
        )

    all_targets = [t for chain in tiers.values() for t in chain] + [
        t for r in rules for t in (r.chain or [])
    ]
    for target in all_targets:
        if target.provider not in providers:
            raise ConfigError(f"target {target} refers to unknown provider {target.provider!r}")

    return GatewayConfig(server, breaker, cache, providers, tiers, rules, pricing, teams, default_tier)


def load_config(path: str | os.PathLike) -> GatewayConfig:
    text = Path(path).read_text()
    return parse_config(yaml.safe_load(text))
