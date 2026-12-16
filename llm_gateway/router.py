"""Turns (team, requested tier, prompt size) into an ordered fallback chain."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Rule, Target


@dataclass
class RouteDecision:
    tier: str
    rule: str | None
    chain: list[Target]


class Router:
    def __init__(self, tiers: dict[str, list[Target]], rules: list[Rule], default_tier: str) -> None:
        self.tiers = tiers
        self.rules = rules
        self.default_tier = default_tier

    @staticmethod
    def _matches(rule: Rule, team: str, tier: str, prompt_tokens: int) -> bool:
        if rule.teams is not None and team not in rule.teams:
            return False
        if rule.tiers is not None and tier not in rule.tiers:
            return False
        if rule.min_prompt_tokens is not None and prompt_tokens < rule.min_prompt_tokens:
            return False
        if rule.max_prompt_tokens is not None and prompt_tokens > rule.max_prompt_tokens:
            return False
        return True

    def route(self, team: str, tier: str | None, prompt_tokens: int) -> RouteDecision:
        tier = tier or self.default_tier
        if tier not in self.tiers:
            raise KeyError(tier)
        for rule in self.rules:  # first match wins
            if self._matches(rule, team, tier, prompt_tokens):
                if rule.chain is not None:
                    return RouteDecision(tier, rule.name, list(rule.chain))
                return RouteDecision(rule.use_tier, rule.name, list(self.tiers[rule.use_tier]))
        return RouteDecision(tier, None, list(self.tiers[tier]))
