# llm-gateway

One internal endpoint in front of every LLM call. Teams get a gateway key instead of a provider key; the gateway routes, falls back, caches, meters cost and enforces each team's monthly budget.

## The problem

When every team wires a model provider directly into its own service, four things go wrong at once:

- **No cost visibility.** Spend arrives as one invoice. Nobody can say which team, feature or model drove it until the month is over.
- **Outages become feature outages.** A provider returning 529s or hanging for 40 seconds takes down every feature that calls it, and each team writes (or forgets) its own retry logic.
- **Keys leak.** Real provider keys get copied into a dozen services, CI secrets and laptops. Rotating one means coordinating every team.
- **No guardrails.** A runaway batch job can spend a quarter's budget overnight, and nothing stops it.

The gateway moves these concerns into one place the platform team owns, so product teams only need to know a URL, a tier name and their own key.

## What it does

| Concern | Behaviour |
|---|---|
| Key custody | Teams hold virtual keys (`gw-...`). The gateway stores only their SHA-256 hashes. Provider keys live only in the gateway's environment. |
| Routing | YAML rules map team, requested tier (`fast`, `balanced`, `best`) and prompt length to an ordered chain of `provider/model` targets. First matching rule wins. |
| Fallback | On 429, 5xx, timeouts and connection errors the request moves to the next target. Non-retryable errors (400) are returned, not retried. |
| Circuit breaker | Per provider. Opens after N consecutive failures, skips that provider without a network call, lets one probe through after a cooldown. |
| Retry budget | Gateway-wide token bucket: retries are capped at a fraction of traffic so a sick provider cannot trigger a retry storm. |
| Response cache | Exact match on the normalized request, scoped per team, with TTL and LRU bound. Only `temperature: 0` requests are cached unless the caller forces it. Opt out per request. |
| Accounting | Tokens and estimated cost recorded per request from a configurable price table. Cache hits record what they saved. |
| Budgets | Per-team monthly budget. Soft limit adds a warning header; hard limit returns 429 with a plain-language message and `Retry-After`. Spend survives restarts. |
| Streaming | SSE pass-through. Fallback is allowed until the first token; usage is accounted when the stream ends (estimated if the provider never reports it). |
| Observability | Structured JSON logs with PII redaction and no prompt bodies by default, Prometheus `/metrics`, and a usage report CLI. |

## Architecture

```mermaid
flowchart LR
    subgraph Teams
        A[search service]
        B[support tool]
        C[legal review]
        D[growth jobs]
    end

    A & B & C & D -- "Bearer gw-... key" --> API

    subgraph Gateway["llm-gateway"]
        API[FastAPI /v1/chat] --> AUTH[virtual key lookup<br/>sha256 digest]
        AUTH --> BUD{monthly budget<br/>ok / soft / hard}
        BUD -- hard --> R429[429 + Retry-After]
        BUD -- ok / soft --> ROUTE[router<br/>team, tier, prompt size]
        ROUTE --> CACHE{exact-match cache<br/>per team}
        CACHE -- hit --> LEDGER
        CACHE -- miss --> LOOP[fallback loop<br/>breaker + retry budget]
        LOOP --> P1[Anthropic adapter]
        LOOP --> P2[OpenAI-compatible adapter]
        LOOP --> LEDGER[usage ledger<br/>tokens, cost, latency]
        LEDGER --> LOGS[redacted JSON logs]
        LEDGER --> MET[/metrics/]
        LEDGER --> REP[usage report CLI]
    end

    P1 --> X1[(Anthropic API)]
    P2 --> X2[(second provider)]
```

The core (`llm_gateway/gateway.py`) has no HTTP framework in it. The FastAPI app, the test suite and the traffic simulation all drive the same `Gateway` object. Providers are adapters behind a small interface (`complete`, `stream`), and the tests and simulation use a deterministic fake provider that can be told to fail, hang, rate-limit or cut a stream.

## Quickstart

Requires Python 3.11 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

llm-gateway serve          # fake providers, no keys needed, http://127.0.0.1:8080
```

In another terminal:

```bash
# A cacheable request (temperature 0). Run it twice: the second response has X-Gateway-Cache: hit.
curl -si http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer gw-demo-search-key-0001" \
  -H "Content-Type: application/json" \
  -d '{"tier":"fast","temperature":0,"messages":[{"role":"user","content":"Rewrite: red running shoes"}]}'

# Streaming
curl -sN http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer gw-demo-support-key-0002" \
  -H "Content-Type: application/json" \
  -d '{"stream":true,"messages":[{"role":"user","content":"Draft a reply about a late refund"}]}'

# The growth team has a deliberately tiny budget in the fake config. Repeat this
# a few times to see the soft-limit header and then the hard-limit 429.
curl -si http://127.0.0.1:8080/v1/chat \
  -H "Authorization: Bearer gw-demo-growth-key-0004" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Write three ad headlines for a rain jacket"}]}'

curl -s http://127.0.0.1:8080/v1/usage -H "Authorization: Bearer gw-demo-growth-key-0004"
curl -s http://127.0.0.1:8080/metrics | head -30
llm-gateway report --usage-log data/usage.jsonl
```

Spend is written to `data/usage.jsonl` and replayed when the server starts, so on a second run the growth team is already over budget and gets a 429 on its first request. To start fresh, stop the server, delete the ledger and start it again:

```bash
rm -f data/usage.jsonl && llm-gateway serve
```

Demo keys (public, for the fake config only; their hashes are in both shipped configs and must be replaced before deploying anywhere):

| Team | Key | Allowed tiers |
|---|---|---|
| search | `gw-demo-search-key-0001` | fast, balanced |
| support | `gw-demo-support-key-0002` | fast, balanced |
| legal | `gw-demo-legal-key-0003` | all (pinned to Anthropic by a rule) |
| growth | `gw-demo-growth-key-0004` | fast, balanced |

### Real Anthropic models

```bash
export ANTHROPIC_API_KEY=...            # read only by the gateway process
llm-gateway serve --config config/gateway.yaml
```

The default chains use `claude-haiku-5-5` (fast), `claude-sonnet-5-5` (balanced) and `claude-opus-5-5` (best). To enable the second provider, set `BACKUP_API_KEY` and `BACKUP_BASE_URL` for any OpenAI-compatible `/chat/completions` server. If those are unset the provider is disabled at startup (reported in `/healthz`) and chains skip it.

### Docker

```bash
cp .env.example .env        # optional; edit to switch to config/gateway.yaml
docker compose up --build   # binds to 127.0.0.1:8080, usage ledger in a named volume
```

### Tests and simulation

```bash
pytest -q                   # 89 tests, no network
python sim/simulate.py      # replays 1,000 requests with injected outages
```

## API

`POST /v1/chat`

| Field | Type | Notes |
|---|---|---|
| `messages` | list of `{role, content}` | `role` is `user` or `assistant`; last must be `user`. |
| `tier` | string | Defaults to `default_tier`. Must be allowed for the team. |
| `system` | string | Optional. |
| `max_tokens` | int | 1 to 64,000, default 1024. |
| `temperature` | float | 0 to 2. Omitted means provider default, which is treated as non-deterministic for caching. |
| `stream` | bool | `true` returns `text/event-stream` with `start`, `delta`, optional `error`, and `done` events. |

Request headers: `Authorization: Bearer gw-...` (or `X-Api-Key`), `X-Gateway-Cache: bypass|force`, `Cache-Control: no-cache`, `X-Request-Id`.

Response headers: `X-Request-Id`, `X-Gateway-Provider`, `X-Gateway-Model`, `X-Gateway-Tier`, `X-Gateway-Route-Rule`, `X-Gateway-Cache` (`hit`, `miss`, `bypass`, `ineligible`), `X-Gateway-Fallback-Position` (0 = primary target), `X-Gateway-Budget-Warning` (soft limit only).

Errors are `{"error": {"type", "message"}}`: 400 `invalid_request` / `unknown_tier` / `upstream_rejected`, 401 `invalid_api_key`, 403 `tier_not_allowed`, 429 `budget_exceeded`, 502 `upstream_rejected`, 503 `upstream_unavailable` (with `Retry-After`).

Other endpoints: `GET /v1/usage` (caller's own month-to-date spend and budget state), `GET /healthz` (breaker state per provider), `GET /metrics` (Prometheus text; optionally bearer-protected).

## Config reference

One YAML file (`config/gateway.fake.yaml`, `config/gateway.yaml`). It is validated at startup; `llm-gateway check-config <file>` validates without serving.

| Key | Meaning |
|---|---|
| `server.usage_log` | JSONL ledger path. Replayed on startup so budgets survive restarts. `null` keeps usage in memory. |
| `server.log_prompts` | Default `false`. When `true`, logs redacted, truncated prompt and response text. |
| `server.max_attempts` | Upstream attempts per request across the chain. |
| `server.request_timeout_s` | Default per-attempt timeout; `providers.<name>.timeout_s` overrides it. |
| `server.retry_budget_ratio`, `server.retry_budget_capacity` | Each request deposits `ratio` retry tokens up to `capacity`; each retry spends one. |
| `server.metrics_token_env` | Name of an env var holding a bearer token for `/metrics`. Unset leaves `/metrics` open. |
| `breaker.failure_threshold`, `breaker.cooldown_s` | Consecutive retryable failures before a provider is skipped, and how long before a probe. |
| `cache.enabled`, `cache.ttl_s`, `cache.max_entries` | Response cache settings. |
| `providers.<name>` | `type: anthropic` (`api_key_env`, `base_url`), `openai_compat` (`api_key_env`, `base_url` or `base_url_env`), or `fake`. Keys are read from the named env var, never from the file. |
| `tiers.<tier>` | Ordered fallback chain of `provider/model`. |
| `default_tier` | Tier used when a request names none. |
| `rules[]` | `when` (`team`, `tier`, `min_prompt_tokens`, `max_prompt_tokens`) and `then` (`tier` or `chain`). First match wins. Prompt tokens are estimated at 4 characters per token. |
| `pricing.<model>` | `input_per_mtok`, `output_per_mtok` in USD. **The shipped values are placeholders, not quoted provider prices.** Set your contracted rates before trusting cost figures. Unknown models are costed at 0. |
| `teams.<team>` | `keys` (list of `sha256:<hex>`), `monthly_budget_usd` (0 = unlimited), `soft_limit_pct` (default 0.8), `tiers` (allowed tiers; omit for all). |

Mint a key with `llm-gateway mint-key --team search`. It prints the key once and the `sha256:` line to paste into config.

## Results

`python sim/simulate.py` replays `sim/traffic.jsonl` (1,000 requests over 600 simulated seconds from four teams, generated once with a fixed seed by `sim/generate_traffic.py`) through the real `Gateway` against fake providers scripted by `sim/scenario.yaml`:

- **A**, 150 to 270 s: the primary provider (Anthropic slot) returns 503 for everything.
- **B**, 360 to 420 s: the primary hangs for 45 s per call, past the 10 s timeout.
- **C**, 390 to 410 s: inside B, the backup provider also returns 429.
- Throughout: the primary is configured to reset about 1 in 25 streams mid-response (3 of the 206 streams in this run were hit).

The workload: `search` sends short, highly repetitive `temperature: 0` queries; `support` mixes templated classification with streamed drafts; `legal` sends long unique prompts and is pinned by policy to Anthropic only (no backup); `growth` sends creative `temperature: 0.9` copy against a $0.40 budget so the hard limit fires mid-run.

Numbers below are from the run committed with this README. Everything except gateway overhead is deterministic and reproduces exactly; overhead is real wall-clock time and varies slightly by machine.

**Availability during injected outages** (requests correctly refused by budget are excluded; "direct" is the same request sent straight to its primary model with no gateway):

| Window | Requests | Via gateway | Direct to primary |
|---|---:|---:|---:|
| No fault | 684 | 97.4% | 99.4% |
| A: primary hard outage | 200 | 87.0% | 0.0% |
| B: primary brownout (hangs past timeout) | 66 | 77.3% | 0.0% |
| C: backup also rate-limited | 34 | 44.1% | 0.0% |
| Overall | 984 | 92.1% | 69.1% |

**Named metrics**

| Metric | Result |
|---|---|
| Availability during hard outage (A) | 87.0% vs 0.0% direct. Every non-legal request in A succeeded via fallback; all 26 failures were legal requests pinned to the failed provider. |
| Cache hit rate | 73.2% of cacheable (`temperature: 0`) requests; 51.8% of all successful requests |
| Cost saved vs no cache | $0.48 avoided on $2.14 spent: 18.4% of what the same traffic would cost uncached (placeholder prices) |
| Budget enforcement correctness | 0 wrong 429s, 0 missed 429s, 0 wrong soft warnings across 4 teams, checked by replaying the ledger in order. `growth` was refused 16 times; it overshot its $0.40 budget by $0.0015, the cost of the single request in flight when it crossed the line. |
| Added latency overhead | p50 0.008 ms, p95 0.018 ms of in-process gateway work per request (routing, cache lookup, breaker checks, accounting, metrics). This excludes HTTP parsing and serialization in FastAPI/uvicorn. |
| Fallback rate | 27.0% of upstream-served requests were served by a non-primary target |
| Upstream-served latency | p50 2,232 ms / p95 3,757 ms with no fault; during faults p95 2,882 ms, p99 4,293 ms, max 12,380 ms (a request that waited out a 10 s timeout before falling back) |
| Breaker trips | primary 6, backup 1. Retries refused by the retry budget: 0. |

**What fails or degrades, and why**

| Where | Team | Failed | Cause |
|---|---|---:|---|
| A | legal | 26 | Policy rule pins legal to Anthropic with no backup. The gateway does what it was told; the fix is a policy decision, not code. |
| B | legal | 12 | Same pinning. |
| B | support | 3 | Right after C ends, both breakers are open, so requests fail fast until a cooldown expires. |
| C | growth, legal, support | 19 | Both providers unavailable at once. Nothing to fall back to. |
| After A and B end | legal, support, growth | 15 | Breaker cooldown: a provider stays out of rotation for up to 30 s after it recovers, and longer if a probe lands during the fault. For pinned teams that turned a 60 s brownout into about 90 s of errors (362 s to 452 s). |
| No fault | growth | 3 | Streams reset mid-response. The gateway reports an SSE `error` event and bills the partial output; it does not silently switch models mid-answer. |

The no-fault row is lower via the gateway (97.4%) than direct (99.4%) because of that post-fault breaker cooldown, which the direct baseline does not model. The direct baseline is also generous: it assumes callers have no timeout problems of their own.

## Security

**Key custody.** Provider keys are read from environment variables by the gateway process only. They never appear in config, logs, responses or the usage ledger. Teams cannot discover them through the API. Rotating a provider key is one change in one place.

**Virtual keys.** Config holds only SHA-256 digests (`sha256:<hex>`); config validation rejects anything that is not a 64-character digest, and rejects a digest assigned to two teams. Keys are 256-bit random strings from `secrets.token_urlsafe`, so a fast unsalted hash is appropriate: there is nothing to brute-force. Lookup is by digest, so timing does not reveal how much of a guessed key matched. A key is printed once at mint time; revoking it means deleting its hash.

**Log redaction.** Request logs carry metadata only (team, model, tokens, cost, status, latency). Prompt and response bodies are off by default (`server.log_prompts: false`). If enabled, they are passed through pattern redaction (emails, phone numbers, SSNs, Luhn-valid card numbers, IPv4 addresses, bearer tokens, `sk-`/`gw-` style keys) and truncated. Upstream error messages are redacted the same way. Redaction is pattern-based: it will miss names, addresses and free-text identifiers, so treat `log_prompts: true` as a debugging switch, not a compliance control.

**No prompt storage.** The usage ledger records counts and costs, never text. The response cache holds response text in process memory only, scoped per team so one team can never be served another team's cached answer, and bounded by TTL and size. Teams handling regulated data should send `X-Gateway-Cache: bypass` or the operator can disable the cache.

**Isolation between teams.** Budgets, cache entries, `/v1/usage` and allowed tiers are all per team. A team key cannot read another team's spend.

**What a gateway does not protect against.** Prompt injection is out of scope. The gateway forwards prompts unchanged and cannot tell whether a document a team pasted into a prompt contains instructions aimed at the model. Defending against that belongs in each application (separating trusted instructions from untrusted content, limiting what tools a model can call, validating outputs). The gateway also does not inspect outputs for policy violations, does not authenticate end users (it authenticates calling services), and does not encrypt the ledger at rest. `/metrics` is open unless `metrics_token_env` is set, and the server has no TLS of its own: run it behind an internal load balancer or mesh that terminates TLS.

## Limitations

- **State is per process.** Cache, breakers, retry budget and in-memory spend are local to one instance. Running several replicas needs a shared store (Redis or a database) for spend and, ideally, cache; the JSONL ledger is single-writer.
- **Budget checks are admission-time.** A request is admitted if spend is under the limit, so concurrent in-flight requests can overshoot by their combined cost. The simulation shows a one-request overshoot because it processes requests in order.
- **The simulation processes requests one at a time.** Each request starts at its own arrival time on a virtual clock, so it sees the faults it would see in production, but breaker, cache and budget updates apply in arrival order rather than with real concurrency.
- **Costs are estimates.** They come from the configured price table, which ships with placeholders. Provider-side discounts, prompt caching and batch pricing are not modelled. Streams that end without a usage report are estimated at 4 characters per token and flagged `tokens_estimated`.
- **Exact-match caching only.** Semantically identical prompts with different wording miss. Streaming requests are not cached.
- **No fallback after the first token.** A stream that fails mid-response is reported to the caller as incomplete.
- **Breaker cooldown is a trade-off.** It protects a recovering provider but extends errors for teams with no alternative target (see Results). Shorter cooldowns or a backup target for pinned teams reduce this.
- **Unified request schema.** The gateway exposes its own simple chat schema, not either provider's native API, so tool use, images and provider-specific parameters are not passed through.

## Repository layout

```
llm_gateway/
  gateway.py         core: admission, routing, cache, fallback loop, streaming relay, accounting
  app.py             FastAPI endpoints
  router.py          tier and rule resolution
  resilience.py      circuit breaker, retry budget
  cache.py           exact-match response cache
  accounting.py      pricing, usage ledger, budgets
  keys.py            virtual key minting and lookup
  redact.py          PII and secret redaction for logs
  metrics.py         Prometheus text-format metrics
  report.py          usage report
  cli.py             serve, mint-key, report, check-config
  providers/         anthropic, openai_compat, fake adapters
config/              fake and real gateway configs
sim/                 traffic generator, fixed traffic file, fault scenario, simulator
tests/               89 tests, no network
```

Problem framing inspired by the LLM gateway recipe (Part 3, #13) in priyankavergadia/fde-cookbook (https://github.com/priyankavergadia/fde-cookbook). Implementation is original.

Built by Georgia Harvey. MIT licensed.
