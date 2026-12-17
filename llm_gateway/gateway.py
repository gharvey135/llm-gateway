"""The gateway core: auth, budgets, routing, cache, fallback, accounting.

This module has no HTTP framework in it. The FastAPI app, the tests and the
traffic simulation all drive the same `Gateway` object."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import AsyncIterator, Literal

from pydantic import BaseModel, Field, field_validator

from .accounting import BudgetManager, BudgetStatus, Pricing, UsageLedger, UsageRecord, estimate_tokens
from .cache import CachedResponse, ResponseCache, cache_key
from .clock import SystemClock
from .config import GatewayConfig, Target
from .keys import KeyStore
from .metrics import Metrics
from .providers import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    StreamUsage,
    TextDelta,
    build_providers,
)
from .providers.base import timeout_error
from .redact import redact
from .resilience import STATE_VALUE, CircuitBreaker, RetryBudget
from .router import RouteDecision, Router

log = logging.getLogger("llm_gateway")

CacheMode = Literal["default", "bypass", "force"]
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: list[Message] = Field(min_length=1)
    tier: str | None = None
    system: str | None = None
    max_tokens: int = Field(default=1024, ge=1, le=64_000)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    stream: bool = False

    @field_validator("messages")
    @classmethod
    def _last_is_user(cls, v: list[Message]) -> list[Message]:
        if v[-1].role != "user":
            raise ValueError("the last message must have role 'user'")
        return v

    def prompt_text(self) -> str:
        return "\n".join([self.system or ""] + [m.content for m in self.messages])


def _usd(amount: float) -> str:
    """Dollars for user-facing messages. Sub-dollar amounts get 4 decimals so small budgets read correctly."""
    return f"${amount:,.2f}" if amount >= 1 else f"${amount:.4f}"


class GatewayError(Exception):
    def __init__(self, status: int, error_type: str, message: str, headers: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message
        self.headers = headers or {}

    def body(self) -> dict:
        return {"error": {"type": self.error_type, "message": self.message}}


@dataclass
class ChatResult:
    request_id: str
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cache: str
    headers: dict[str, str]

    def body(self) -> dict:
        return {
            "id": self.request_id,
            "provider": self.provider,
            "model": self.model,
            "content": self.text,
            "usage": {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens},
            "cost_usd": round(self.cost_usd, 6),
            "cached": self.cache == "hit",
        }


@dataclass
class StreamHandle:
    request_id: str
    headers: dict[str, str]
    events: AsyncIterator[str]


@dataclass
class _Ctx:
    request_id: str
    team: str
    req: ChatRequest
    route: RouteDecision
    budget: BudgetStatus
    t0: float
    p0: float
    provider_s: float = 0.0
    attempts: int = 0
    headers: dict[str, str] = field(default_factory=dict)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


class Gateway:
    def __init__(
        self,
        cfg: GatewayConfig,
        *,
        providers: dict | None = None,
        clock=None,
        ledger: UsageLedger | None = None,
        env: dict | None = None,
    ) -> None:
        self.cfg = cfg
        self.clock = clock or SystemClock()
        if providers is None:
            providers, disabled = build_providers(cfg.providers, clock=self.clock, env=env)
        else:
            disabled = {}
        self.providers = providers
        self.disabled_providers = disabled
        for name, reason in disabled.items():
            log.warning(json.dumps({"event": "provider_disabled", "provider": name, "reason": reason}))
        self.keys = KeyStore({t.name: t.key_hashes for t in cfg.teams.values()})
        self.router = Router(cfg.tiers, cfg.rules, cfg.default_tier)
        self.pricing = Pricing(cfg.pricing)
        self.ledger = ledger or UsageLedger(cfg.server.usage_log)
        self.budgets = BudgetManager(cfg.teams, self.ledger, self.clock)
        self.cache = ResponseCache(self.clock, cfg.cache.ttl_s, cfg.cache.max_entries)
        self.breakers = {
            name: CircuitBreaker(name, self.clock, cfg.breaker.failure_threshold, cfg.breaker.cooldown_s)
            for name in cfg.providers
        }
        self.retry_budget = RetryBudget(cfg.server.retry_budget_ratio, cfg.server.retry_budget_capacity)
        self.metrics = Metrics()

    # ------------------------------------------------------------------ admission
    def authenticate(self, api_key: str | None) -> str:
        team = self.keys.team_for(api_key)
        if team is None:
            raise GatewayError(401, "invalid_api_key", "Missing or unknown gateway API key.")
        return team

    def _admit(self, api_key: str | None, req: ChatRequest, request_id: str | None) -> _Ctx:
        team = self.authenticate(api_key)
        rid = request_id if request_id and _REQUEST_ID_RE.match(request_id) else uuid.uuid4().hex[:16]
        tier = req.tier or self.cfg.default_tier
        t0, p0 = self.clock.monotonic(), time.perf_counter()
        budget = self.budgets.status(team)
        team_cfg = self.cfg.teams[team]

        def reject(err: GatewayError, route: RouteDecision | None = None) -> GatewayError:
            ctx = _Ctx(rid, team, req, route or RouteDecision(tier, None, []), budget, t0, p0)
            self._record(ctx, None, err.status, err.error_type, "ineligible", 0, 0, False, 0.0, 0.0, 0)
            return err

        if tier not in self.cfg.tiers:
            raise reject(GatewayError(400, "unknown_tier", f"Unknown tier {tier!r}. Known: {sorted(self.cfg.tiers)}."))
        if team_cfg.tiers is not None and tier not in team_cfg.tiers:
            raise reject(
                GatewayError(403, "tier_not_allowed", f"Team {team!r} may use tiers {team_cfg.tiers}, not {tier!r}.")
            )
        if budget.state == "hard":
            self.metrics.budget_rejections.inc(team=team)
            seconds_left = max(0, int(self._seconds_until(budget.resets_on)))
            raise reject(
                GatewayError(
                    429,
                    "budget_exceeded",
                    f"Team {team!r} has used {_usd(budget.spent_usd)} of its {_usd(budget.budget_usd)} monthly LLM "
                    f"budget. Requests are blocked until {budget.resets_on} (UTC). Ask the platform team to raise "
                    f"the limit if this spend is expected.",
                    headers={"Retry-After": str(seconds_left)},
                )
            )
        route = self.router.route(team, tier, estimate_tokens(req.prompt_text()))
        ctx = _Ctx(rid, team, req, route, budget, t0, p0)
        ctx.headers["X-Request-Id"] = rid
        ctx.headers["X-Gateway-Tier"] = route.tier
        if route.rule:
            ctx.headers["X-Gateway-Route-Rule"] = route.rule
        if budget.state == "soft":
            pct = 100 * budget.spent_usd / budget.budget_usd
            ctx.headers["X-Gateway-Budget-Warning"] = (
                f"Team {team!r} has used {pct:.0f}% ({_usd(budget.spent_usd)}) of its "
                f"{_usd(budget.budget_usd)} monthly budget."
            )
        return ctx

    def _seconds_until(self, date_str: str) -> float:
        from datetime import datetime, timezone

        target = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        return target - self.clock.time()

    def _timeout(self, provider: str) -> float:
        return float(self.cfg.providers[provider].options.get("timeout_s", self.cfg.server.request_timeout_s))

    def _preq(self, ctx: _Ctx, target: Target) -> ProviderRequest:
        r = ctx.req
        return ProviderRequest(
            model=target.model,
            messages=[m.model_dump() for m in r.messages],
            system=r.system,
            max_tokens=r.max_tokens,
            temperature=r.temperature,
            request_id=ctx.request_id,
        )

    # --------------------------------------------------------------- target loop
    def _next_targets(self, ctx: _Ctx):
        """Yields (position, target, breaker) for each target that may be tried,
        enforcing breakers, max_attempts and the retry budget."""
        self.retry_budget.deposit()
        for pos, target in enumerate(ctx.route.chain):
            if target.provider not in self.providers:
                continue  # disabled (missing credentials)
            breaker = self.breakers[target.provider]
            if not breaker.allow():
                self.metrics.breaker_skips.inc(provider=target.provider)
                continue
            if ctx.attempts >= self.cfg.server.max_attempts:
                breaker.release()
                return
            if ctx.attempts > 0 and not self.retry_budget.try_spend():
                breaker.release()
                self.metrics.retry_budget_denied.inc()
                return
            if ctx.attempts > 0:
                self.metrics.fallbacks.inc(to_provider=target.provider)
            ctx.attempts += 1
            yield pos, target, breaker

    def _on_failure(self, ctx: _Ctx, target: Target, breaker: CircuitBreaker, err: ProviderError) -> None:
        self.metrics.provider_errors.inc(provider=target.provider, kind=err.kind)
        if err.retryable:
            breaker.record_failure()
        else:
            breaker.release()
        log.info(
            json.dumps(
                {
                    "event": "upstream_error",
                    "request_id": ctx.request_id,
                    "target": str(target),
                    "kind": err.kind,
                    "status": err.status,
                    "detail": redact(str(err)),
                }
            )
        )

    def _all_failed(self, ctx: _Ctx, last: ProviderError | None) -> GatewayError:
        if last is not None and not last.retryable:
            return GatewayError(
                400 if last.status == 400 else 502,
                "upstream_rejected",
                f"The model provider rejected the request ({last.status}). It was not retried.",
            )
        tried = ", ".join(str(t) for t in ctx.route.chain)
        return GatewayError(
            503,
            "upstream_unavailable",
            f"No provider in the chain [{tried}] could serve the request "
            f"({ctx.attempts} attempt(s); last error: {last.kind if last else 'all targets skipped'}).",
            headers={"Retry-After": "5"},
        )

    # ------------------------------------------------------------------ non-stream
    async def chat(
        self,
        api_key: str | None,
        req: ChatRequest,
        *,
        cache_mode: CacheMode = "default",
        request_id: str | None = None,
    ) -> ChatResult:
        ctx = self._admit(api_key, req, request_id)
        primary = ctx.route.chain[0]

        eligible = self.cfg.cache.enabled and (
            cache_mode == "force" or (cache_mode == "default" and req.temperature == 0)
        )
        cache_state = "bypass" if cache_mode == "bypass" else ("miss" if eligible else "ineligible")
        key = None
        if eligible:
            key = cache_key(
                ctx.team,
                str(primary),
                req.system,
                [m.model_dump() for m in req.messages],
                req.max_tokens,
                req.temperature,
            )
            hit = self.cache.get(key)
            if hit is not None:
                self.metrics.cache.inc(result="hit")
                ctx.headers.update(self._result_headers(hit.provider, hit.model, "hit", 0))
                self._record(ctx, Target(hit.provider, hit.model), 200, None, "hit", 0, 0, False, 0.0, hit.cost_usd, 0)
                return ChatResult(ctx.request_id, hit.text, hit.provider, hit.model, 0, 0, 0.0, "hit", ctx.headers)
            self.metrics.cache.inc(result="miss")
        else:
            self.metrics.cache.inc(result=cache_state)

        last: ProviderError | None = None
        for pos, target, breaker in self._next_targets(ctx):
            provider = self.providers[target.provider]
            timeout = self._timeout(target.provider)
            p = time.perf_counter()
            try:
                resp: ProviderResponse = await asyncio.wait_for(
                    provider.complete(self._preq(ctx, target), timeout), timeout
                )
            except asyncio.TimeoutError:
                last = timeout_error(f"{target.provider}: no response within {timeout}s")
            except ProviderError as exc:
                last = exc
            else:
                ctx.provider_s += time.perf_counter() - p
                breaker.record_success()
                cost = self.pricing.cost(target.model, resp.input_tokens, resp.output_tokens)
                if key is not None:
                    self.cache.put(
                        key,
                        CachedResponse(
                            resp.text, target.provider, target.model, resp.input_tokens,
                            resp.output_tokens, cost, self.clock.time(),
                        ),
                    )
                ctx.headers.update(self._result_headers(target.provider, target.model, cache_state, pos))
                self._record(
                    ctx, target, 200, None, cache_state, resp.input_tokens, resp.output_tokens, False, cost, 0.0, pos,
                    prompt=req.prompt_text(), response=resp.text,
                )
                return ChatResult(
                    ctx.request_id, resp.text, target.provider, target.model,
                    resp.input_tokens, resp.output_tokens, cost, cache_state, ctx.headers,
                )
            ctx.provider_s += time.perf_counter() - p
            self._on_failure(ctx, target, breaker, last)
            if not last.retryable:
                break

        err = self._all_failed(ctx, last)
        self._record(ctx, None, err.status, err.error_type, cache_state, 0, 0, False, 0.0, 0.0, 0)
        err.headers.update(ctx.headers)
        raise err

    # ---------------------------------------------------------------------- stream
    async def chat_stream(
        self,
        api_key: str | None,
        req: ChatRequest,
        *,
        request_id: str | None = None,
    ) -> StreamHandle:
        """Fallback is possible only until the first token arrives. After that the
        client has partial output, so a mid-stream failure is reported as an SSE
        `error` event rather than silently switched to another model."""
        ctx = self._admit(api_key, req, request_id)
        self.metrics.cache.inc(result="ineligible")

        last: ProviderError | None = None
        chosen = None
        for pos, target, breaker in self._next_targets(ctx):
            provider = self.providers[target.provider]
            timeout = self._timeout(target.provider)
            gen = provider.stream(self._preq(ctx, target), timeout)
            p = time.perf_counter()
            try:
                first = await asyncio.wait_for(gen.__anext__(), timeout)
            except asyncio.TimeoutError:
                last = timeout_error(f"{target.provider}: no first token within {timeout}s")
            except StopAsyncIteration:
                last = ProviderError(f"{target.provider}: empty stream", retryable=True, kind="stream_cut")
            except ProviderError as exc:
                last = exc
            else:
                ctx.provider_s += time.perf_counter() - p
                breaker.record_success()
                chosen = (pos, target, breaker, gen, first, timeout)
                break
            ctx.provider_s += time.perf_counter() - p
            await gen.aclose()
            self._on_failure(ctx, target, breaker, last)
            if not last.retryable:
                break

        if chosen is None:
            err = self._all_failed(ctx, last)
            self._record(ctx, None, err.status, err.error_type, "ineligible", 0, 0, False, 0.0, 0.0, 0)
            err.headers.update(ctx.headers)
            raise err

        pos, target, breaker, gen, first, timeout = chosen
        ctx.headers.update(self._result_headers(target.provider, target.model, "ineligible", pos))
        return StreamHandle(ctx.request_id, ctx.headers, self._relay(ctx, pos, target, breaker, gen, first, timeout))

    async def _relay(self, ctx: _Ctx, pos, target, breaker, gen, first, timeout) -> AsyncIterator[str]:
        parts: list[str] = []
        usage = StreamUsage()
        status, error_type = 499, "client_disconnected"
        yield_s = 0.0
        pending = first
        try:
            yield _sse("start", {"id": ctx.request_id, "provider": target.provider, "model": target.model})
            while True:
                if isinstance(pending, TextDelta):
                    parts.append(pending.text)
                    y = time.perf_counter()
                    yield _sse("delta", {"text": pending.text})
                    yield_s += time.perf_counter() - y
                elif isinstance(pending, StreamUsage):
                    usage = pending
                p = time.perf_counter()
                try:
                    pending = await asyncio.wait_for(gen.__anext__(), timeout)
                except StopAsyncIteration:
                    ctx.provider_s += time.perf_counter() - p
                    break
                except asyncio.TimeoutError as exc:
                    ctx.provider_s += time.perf_counter() - p
                    raise timeout_error(f"{target.provider}: stalled mid-stream") from exc
                ctx.provider_s += time.perf_counter() - p
            status, error_type = 200, None
        except ProviderError as exc:
            status, error_type = 502, "stream_interrupted"
            self._on_failure(ctx, target, breaker, exc)
        finally:
            await gen.aclose()
            ctx.provider_s += yield_s  # time the client spent reading is not gateway overhead
            text = "".join(parts)
            estimated = usage.input_tokens is None or usage.output_tokens is None
            in_tok = usage.input_tokens if usage.input_tokens is not None else estimate_tokens(ctx.req.prompt_text())
            out_tok = usage.output_tokens if usage.output_tokens is not None else estimate_tokens(text)
            cost = self.pricing.cost(target.model, in_tok, out_tok)
            self._record(
                ctx, target, status, error_type, "ineligible", in_tok, out_tok, estimated, cost, 0.0, pos,
                prompt=ctx.req.prompt_text(), response=text,
            )
        if status == 502:
            yield _sse(
                "error",
                {"type": "stream_interrupted", "message": "The provider stopped mid-response. Output is incomplete."},
            )
        yield _sse(
            "done",
            {
                "usage": {"input_tokens": in_tok, "output_tokens": out_tok, "estimated": estimated},
                "cost_usd": round(cost, 6),
                "complete": status == 200,
            },
        )

    # ------------------------------------------------------------------ recording
    @staticmethod
    def _result_headers(provider: str, model: str, cache: str, pos: int) -> dict[str, str]:
        return {
            "X-Gateway-Provider": provider,
            "X-Gateway-Model": model,
            "X-Gateway-Cache": cache,
            "X-Gateway-Fallback-Position": str(pos),
        }

    def _record(
        self,
        ctx: _Ctx,
        target: Target | None,
        status: int,
        error_type: str | None,
        cache: str,
        in_tok: int,
        out_tok: int,
        estimated: bool,
        cost: float,
        saved: float,
        pos: int,
        prompt: str | None = None,
        response: str | None = None,
    ) -> None:
        latency_s = self.clock.monotonic() - ctx.t0
        overhead_s = max(0.0, time.perf_counter() - ctx.p0 - ctx.provider_s)
        rec = UsageRecord(
            ts=self.clock.time(),
            request_id=ctx.request_id,
            team=ctx.team,
            tier=ctx.route.tier,
            route_rule=ctx.route.rule,
            provider=target.provider if target else None,
            model=target.model if target else None,
            status=status,
            error_type=error_type,
            cache=cache,
            stream=ctx.req.stream,
            input_tokens=in_tok,
            output_tokens=out_tok,
            tokens_estimated=estimated,
            cost_usd=cost,
            saved_usd=saved,
            attempts=ctx.attempts,
            fallbacks=pos,
            latency_ms=round(latency_s * 1000, 3),
            overhead_ms=round(overhead_s * 1000, 4),
            budget_state=ctx.budget.state,
        )
        self.ledger.record(rec)

        m = self.metrics
        m.requests.inc(team=ctx.team, status=str(status), provider=rec.provider or "none", cache=cache)
        if target is not None:
            m.tokens.inc(in_tok, team=ctx.team, model=target.model, direction="input")
            m.tokens.inc(out_tok, team=ctx.team, model=target.model, direction="output")
            m.cost.inc(cost, team=ctx.team, model=target.model)
            if saved:
                m.saved.inc(saved, team=ctx.team, model=target.model)
        m.latency.observe(latency_s, team=ctx.team)
        m.overhead.observe(overhead_s)
        m.team_spend.set(self.ledger.month_spend(ctx.team, rec.ts), team=ctx.team)
        for name, b in self.breakers.items():
            m.breaker_state.set(STATE_VALUE[b.state], provider=name)

        entry = {
            "event": "request",
            "request_id": rec.request_id,
            "team": rec.team,
            "tier": rec.tier,
            "provider": rec.provider,
            "model": rec.model,
            "status": status,
            "error_type": error_type,
            "cache": cache,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": round(cost, 6),
            "fallback_position": pos,
            "latency_ms": rec.latency_ms,
        }
        if self.cfg.server.log_prompts and prompt is not None:
            entry["prompt"] = redact(prompt)[:2000]
            entry["response"] = redact(response or "")[:2000]
        log.info(json.dumps(entry))
