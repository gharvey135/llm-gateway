"""HTTP surface of the gateway."""

from __future__ import annotations

import hmac
import os

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from .config import load_config
from .gateway import ChatRequest, Gateway, GatewayError


def _bearer(authorization: str | None, x_api_key: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return x_api_key


def _cache_mode(cache_control: str | None, x_gateway_cache: str | None) -> str:
    flag = (x_gateway_cache or "").strip().lower()
    if flag in ("bypass", "off", "no-cache"):
        return "bypass"
    if flag == "force":
        return "force"
    if cache_control and "no-cache" in cache_control.lower():
        return "bypass"
    return "default"


def create_app(gateway: Gateway | None = None, config_path: str | None = None) -> FastAPI:
    if gateway is None:
        gateway = Gateway(load_config(config_path or os.environ.get("GATEWAY_CONFIG", "config/gateway.fake.yaml")))
    app = FastAPI(title="llm-gateway", version="0.1.0", docs_url=None, redoc_url=None)
    app.state.gateway = gateway
    metrics_env = gateway.cfg.server.metrics_token_env
    metrics_token = os.environ.get(metrics_env) if metrics_env else None

    @app.exception_handler(GatewayError)
    async def _gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'][1:])}: {e['msg']}" for e in exc.errors())
        return JSONResponse({"error": {"type": "invalid_request", "message": problems}}, status_code=400)

    @app.post("/v1/chat")
    async def chat(
        body: ChatRequest,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
        cache_control: str | None = Header(default=None),
        x_gateway_cache: str | None = Header(default=None),
        x_request_id: str | None = Header(default=None),
    ):
        key = _bearer(authorization, x_api_key)
        if body.stream:
            handle = await gateway.chat_stream(key, body, request_id=x_request_id)
            return StreamingResponse(handle.events, media_type="text/event-stream", headers=handle.headers)
        result = await gateway.chat(
            key, body, cache_mode=_cache_mode(cache_control, x_gateway_cache), request_id=x_request_id
        )
        return JSONResponse(result.body(), headers=result.headers)

    @app.get("/v1/usage")
    async def usage(authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None)):
        team = gateway.authenticate(_bearer(authorization, x_api_key))
        s = gateway.budgets.status(team)
        return {
            "team": team,
            "month_to_date_usd": round(s.spent_usd, 4),
            "monthly_budget_usd": s.budget_usd,
            "soft_limit_usd": round(s.soft_limit_usd, 2),
            "state": s.state,
            "resets_on": s.resets_on,
        }

    @app.get("/healthz")
    async def healthz():
        return {
            "status": "ok",
            "providers": {
                name: ("disabled: " + gateway.disabled_providers[name])
                if name in gateway.disabled_providers
                else gateway.breakers[name].state
                for name in gateway.cfg.providers
            },
        }

    @app.get("/metrics")
    async def metrics(authorization: str | None = Header(default=None)):
        if metrics_token:
            presented = _bearer(authorization, None) or ""
            if not hmac.compare_digest(presented, metrics_token):
                return PlainTextResponse("unauthorized\n", status_code=401)
        return PlainTextResponse(gateway.metrics.render(), media_type="text/plain; version=0.0.4")

    return app
