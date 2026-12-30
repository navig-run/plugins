# NAVIG Router — one native LLM endpoint

`navig-router` is NAVIG's own LLM router: a single OpenAI- and
Anthropic-compatible HTTP surface in front of the providers NAVIG already holds
keys for. It replaces running LiteLLM as a Python sidecar — no second process,
no second config store, no second credential store, no second database.

The routes below are served by the **gateway** once the plugin is installed and
the `router` module is enabled (`navig modules enable router`); the module gate
is what decides whether the surface exists at all, so `navig router status` is
the first command to run when a client gets a 404.

```text
Claude Code ─┐
Copilot BYOK ─┼─▶ http://127.0.0.1:8789/v1 ─▶ navig-router ─▶ anthropic / openai / deepseek
NAVIG agent  ─┘        /v1/messages                          openrouter / mimo / ollama
```

## Why native

| LiteLLM sidecar | `navig-router` |
|---|---|
| a second Python service to install, start, watch and upgrade | a NAVIG plugin: the gateway mounts it, the module gate protects it |
| `config.yaml` with API keys, or env vars | keys stay in the **NAVIG vault**; config holds only `vault:<label>` |
| its own model list aliases | aliases in `router.aliases`, overridable in NAVIG config |
| its own spend database | local `requests.jsonl` + `stats.json`, redacted by construction |
| its own auth keys | a minted local token (hash at rest) or the vault's `router` token |
| a separate health endpoint | `GET /router/health`, no secret in the answer |
| another `pip` tree to keep patched | stdlib + `aiohttp` (already in the gateway) + `httpx` (already in core) |

It also speaks both dialects at once, so Claude Code can point
`ANTHROPIC_BASE_URL` at it while an OpenAI-shaped client points at the same
port and both see your aliases.

## What it serves

| Method | Path | Shape |
|---|---|---|
| `POST` | `/v1/chat/completions` | OpenAI chat completions, SSE when `stream: true` |
| `POST` | `/v1/messages` | Anthropic messages (Claude Code), SSE when `stream: true` |
| `POST` | `/v1/messages/count_tokens` | the estimate Claude Code asks for |
| `GET` | `/v1/models` | the alias registry; OpenAI shape, or Anthropic shape when `anthropic-version` is sent |
| `GET` | `/router/health` | per-provider reachability, key presence, latency — never a key |

Every route is gated on the free `router` module (live on/off, fails closed) and
the `/v1` routes require the router token. `/router/health` is the diagnostic
surface: it reports `present`/`missing` for a key, never its value.

## Defaults on a stock install

The registry ships with six providers and four aliases. A missing key is not a
broken alias: the chain simply moves to the next target.

| Alias | Primary | Fallbacks |
|---|---|---|
| `navig/fast` | `deepseek/deepseek-chat` | `openrouter/openai/gpt-4.1-mini`, `anthropic/claude-haiku-4-5` |
| `navig/smart` | `anthropic/claude-sonnet-4-6` | `openrouter/anthropic/claude-sonnet-4.5`, `openai/gpt-5` |
| `navig/local` | `ollama/llama3.2:3b` | — |
| `navig/mimo` | `mimo/mimo-v2.6-flash` | `openrouter/xiaomi/mimo-v2.6-flash` |

Providers: `anthropic`, `openai`, `deepseek`, `openrouter`, `mimo`, `ollama`
(OpenAI-compatible), each with `base_url`, `api` (`openai` or `anthropic`),
`key` reference and a model map.

## Configuration

Three layers, each overriding the last:

1. built-in defaults (the table above);
2. the `router:` subtree in NAVIG's global config, plus the module's settings
   form (`apps.router.settings.*` — strategy, retries, auth toggle);
3. `<data>/router/router.yaml` (or `router.json`), or the path in
   `$NAVIG_ROUTER_CONFIG`.

The data directory is `<NAVIG_DATA_DIR>/router` — on a normal install that is
`~/.navig/data/router` (`%USERPROFILE%\.navig\data\router` on Windows). Set
`NAVIG_ROUTER_DATA` to move the whole router state.

The registry is loaded when the gateway first serves a router request and cached
for the process; after editing a config file, restart the gateway
(`navig gateway restart`). The module gate itself is live (`navig modules
disable router` takes effect on the next request).

### Full shape

```yaml
router:
  settings:
    strategy: priority          # priority · cheapest · lowest-latency · round-robin
    retries: 2                  # transient retries PER provider (0–10)
    backoff_base: 0.25          # seconds; doubles per attempt, capped by backoff_max
    backoff_max: 4.0
    timeout: 120
    connect_timeout: 15
    auth_enabled: true
    auth_vault_ref: router      # `vault:router` may hold a stable team token
  providers:
    anthropic:
      base_url: https://api.anthropic.com
      api: anthropic
      key: vault:anthropic      # label, item id, or a unique id prefix
      models:
        claude-sonnet-4-6: claude-sonnet-4-6
        claude-haiku-4-5: claude-haiku-4-5
    openai:
      base_url: https://api.openai.com/v1
      api: openai
      key: vault:openai
      models: [gpt-5, gpt-4.1, gpt-4.1-mini, o4-mini]
    deepseek:
      base_url: https://api.deepseek.com/v1
      api: openai
      key: vault:deepseek
      models: [deepseek-chat, deepseek-reasoner]
      pricing:                  # optional, USD per million tokens
        deepseek-chat: [0.27, 1.10]
    openrouter:
      base_url: https://openrouter.ai/api/v1
      api: openai
      key: vault:openrouter
      headers:
        HTTP-Referer: https://navig.run
        X-Title: NAVIG Router
    mimo:
      base_url: https://api.xiaomimimo.com/v1
      api: openai
      key: vault:mimo
      models: [mimo-v2.6-flash, mimo-v2.6-pro, mimo-v2.6-pro-ultraspeed]
    ollama:
      base_url: http://127.0.0.1:11434/v1
      api: openai
      key: ""                   # no key
      models: [llama3.2:3b, qwen2.5:7b-instruct]
    # any OpenAI-compatible endpoint is a provider, e.g. vLLM:
    # vllm:
    #   base_url: http://127.0.0.1:8000/v1
    #   api: openai
    #   key: ""
  aliases:
    navig/fast:
      model: deepseek/deepseek-chat
      fallbacks:
        - openrouter/openai/gpt-4.1-mini
        - anthropic/claude-haiku-4-5
      description: Everyday chat and cheap bulk work.
    navig/smart:
      model: anthropic/claude-sonnet-4-6
      fallbacks: [openrouter/anthropic/claude-sonnet-4.5, openai/gpt-5]
      strategy: priority        # this alias overrides the global strategy
    navig/local: ollama/llama3.2:3b        # shorthand: one target
    navig/cheap:
      model: deepseek/deepseek-chat
      fallbacks: [openrouter/openai/gpt-4.1-mini]
      strategy: cheapest
```

`models` can be a list (identity), a mapping (`local-name: upstream-id`), or a
single string. A direct request may name `provider/model` without an alias.
Unknown `claude-*` ids pass through to the `anthropic` provider, so a client
that sends its own model ids still works.

### Key references — never keys

| Reference | Resolves to |
|---|---|
| `vault:anthropic` | the vault label `anthropic`, then the credential object, then `get_api_key` |
| `vault:8696d644` | a vault item id, or a unique prefix of one (ambiguous prefixes are refused) |
| `env:OPENAI_API_KEY` | an environment variable (explicit opt-in; useful in CI) |
| `""` | no key (local endpoints) |

A provider block that contains `api_key`, `secret`, `password` or similar is
**rejected at load** with a message pointing at the vault. The config file never
holds a credential, so it is safe to copy between machines.

Find labels/ids with `navig vault list` (it lists metadata, not values) and add
one with `navig vault add <label>`.

## Routing

| Strategy | Order |
|---|---|
| `priority` | the chain exactly as written |
| `cheapest` | estimated input cost from the price table; unknown prices last, stable order |
| `lowest-latency` | mean recorded latency per `provider/model`; never-seen targets last |
| `round-robin` | a persisted rotation across the chain |

Per-request override, in order of precedence:

```http
x-router-strategy: cheapest
x-router-fallbacks: off
```

or in the JSON body:

```json
{"model": "navig/fast", "router": {"strategy": "lowest-latency", "fallbacks": false}}
```

A request-level strategy beats the alias's strategy, which beats the global
default. `x-router-no-fallback: 1` is accepted as the same switch.

### Retries and failover

1. A target is called; a **transient** failure (`408`, `409`, `425`, `429`, a
   `5xx`, a timeout or a connection error) is retried with exponential backoff
   (`backoff_base × 2^attempt`, capped), honoring `Retry-After` when present.
2. When retries are exhausted — or the failure is permanent (`401`, `403`,
   `400`) — the next target in the chain is tried.
3. A target whose key is missing is skipped without a network call.
4. Only when every target fails does the request return an error; the error
   names the last provider, its status and a redacted message.

Streaming fails over while the stream is **opening**: the first chunk is
prefetched, so an all-providers failure is still a real HTTP error. Once tokens
have flowed, a mid-stream failure ends the stream with an error event instead of
silently switching providers.

## Auth

`/v1` endpoints accept either header:

```http
Authorization: Bearer nvr_...
x-api-key: nvr_...
```

Mint a local token (shown once; only its SHA-256 is stored at `0600`):

```bash
navig router keys init --label claude-code
```

Or put a stable token in the vault so the whole team can use it:

```bash
navig vault set router          # paste the token
navig router keys status        # vault token: present
```

`navig router keys status` reports **present/missing per provider** and the auth
state — never a value. Revoke a local token with
`navig router keys revoke <label|id|prefix>`. An install that is only reachable
from this computer may explicitly set `router.auth.enabled: false`.

Treat the gateway port as a credential holder: `/v1` is authenticated, but
`/router/health` is deliberately unauthenticated (it only reports reachability,
key presence and latency). Do not publish the gateway through a tunnel without
leaving auth on.

## Pointing clients at it

Start the gateway (`navig gateway start`) and confirm the port
(`navig gateway status`; default `8789`). Install this plugin and restart the
gateway once so the routes mount.

### Claude Code

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8789"
export ANTHROPIC_AUTH_TOKEN="nvr_..."      # or ANTHROPIC_API_KEY for x-api-key
export ANTHROPIC_MODEL="navig/smart"       # optional default
claude
```

Inside Claude Code, switch with `/model navig/fast` (or any alias in
`GET /v1/models`). Background/small-model traffic can be pinned separately with
`ANTHROPIC_SMALL_FAST_MODEL=navig/fast`; the per-family defaults
(`ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`,
`ANTHROPIC_DEFAULT_HAIKU_MODEL`) accept aliases too.

Claude Code calls `/v1/messages`, and often
`/v1/messages/count_tokens`; both are implemented. Tool use, images and
streaming are translated in both directions.

### Copilot BYOK

Where Copilot Chat asks for an OpenAI-compatible provider:

- **Base URL** `http://127.0.0.1:8789/v1`
- **API key** the router token (`nvr_...`)
- **Model** `navig/smart`, `navig/fast`, `navig/local`, `navig/mimo`

Copilot uses `POST /v1/chat/completions` and may read `GET /v1/models`; both
answer with the alias registry. If your Copilot build only accepts a base URL
without `/v1`, add it where it builds the URL; the router does not rewrite paths.

### NAVIG agents and any OpenAI client

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8789/v1", api_key="nvr_...")
client.chat.completions.create(model="navig/fast", messages=[...])
```

NAVIG's own agent dispatch already resolves the same vault keys through core;
the router does not replace that path. Use the router when you want **alias
indirection and fallback** for an external client or a second agent. Never point
a NAVIG provider's `base_url` back at the router while that provider is also a
router target — that is a loop; the router does not detect it for you.

## Accounting and the log

`<data>/router/requests.jsonl` — one line per request:

```json
{"ts": "...", "request_id": "…", "requested_model": "navig/fast", "alias": "navig/fast",
 "strategy": "priority", "provider": "deepseek", "model": "deepseek-chat", "status": "ok",
 "stream": false, "attempts": 1, "retried": false, "latency_ms": 812,
 "prompt_tokens": 18, "completion_tokens": 41, "total_tokens": 59,
 "cost_usd": 0.0000499, "estimated": false, "client": "curl/8", "error": null}
```

No prompt, no completion, no header, no key. Error text is scrubbed (`sk-…`,
`Bearer …`, `api_key=…` → `***`). `stats.json` folds the same data into
per-provider / per-model / per-alias counters and a capped latency sample list —
that is what `lowest-latency` ranks on.

Costs use NAVIG's audited `PRICE_TABLE` (the same table `navig cost` uses),
overlaid by each provider's `pricing:` block and a small local table for
DeepSeek/MiMo/Ollama. When a provider reports no usage, token counts are
estimated (4 characters/token) and the row says `"estimated": true`.

## CLI

```bash
navig router status                  # module, config, keys, aliases, spend
navig router providers               # base URL, key presence, traffic
navig router aliases                 # chains and per-alias spend
navig router models                  # what GET /v1/models answers
navig router test navig/fast         # one tiny live prompt, with target/latency/cost
navig router test navig/fast --dry-run
navig router log --limit 20          # redacted requests
navig router stats                   # totals, p50/p95, per provider/alias
navig router keys status             # present/missing only
navig router keys init --label claude-code
navig router keys revoke claude-code
```

Every command that a script might parse has `--json`. `test --json` returns the
reply, target, attempts and usage; `keys init --json` returns the token exactly
once.

## Ported from LiteLLM vs not ported

Ported (the behaviour that made a sidecar worth running):

- `model_list` aliases and per-alias fallback chains
- retries with exponential backoff, `Retry-After`, provider failover
- request timeouts and per-provider overrides
- routing strategies: priority, cheapest (cost-based), lowest-latency, round-robin
- OpenAI `/v1/chat/completions`, streaming passthrough
- Anthropic `/v1/messages` shim, including streaming events and `count_tokens`
- tool-call normalisation (`tool_calls` ↔ `tool_use`, `tool` ↔ `tool_result`)
- images (data URL and URL sources), stop-reason mapping, usage mapping
- per-request / provider / alias token and cost accounting, latency statistics
- a redacted request log
- proxy auth keys (local token + vault token)
- model listing as both OpenAI and Anthropic responses
- provider health with key presence (no values)

Deliberately not ported (needs a multi-tenant proxy, not one operator's router):

- teams, budgets, per-key rate limits and spend caps
- Postgres/Redis persistence, shared state across machines, load-balanced replicas
- weighted load balancing, least-busy routing, cooldowns/circuit breakers
- response caching (Redis/semantic), prompt caching management
- guardrails, content policy, PII hooks
- embeddings, images, audio, rerank, batches, fine-tunes, assistants
- the LiteLLM admin UI
- automatic price-table updates from a vendor catalog

If you need those, keep LiteLLM for that deployment. The router is the
single-operator path: one config, one vault, one log.

## Migrating from the outpost LiteLLM

1. **Inventory the proxy.** Keep its `model_list`, `litellm_settings.fallbacks`,
   `router_settings` and `general_settings`. Do not copy any `api_key` value.
2. **Map providers.** Each LiteLLM `litellm_params.model`
   (`anthropic/claude-…`, `openai/gpt-…`, `openrouter/…`) becomes a provider
   block with `base_url`, `api` and a model map. Its `api_key` becomes
   `vault:<label>` (add the secret to the NAVIG vault once).
3. **Map aliases.** Each `model_name` becomes an alias; append
   `litellm_settings.fallbacks` entries to its `fallbacks`. Put the same order
   in `settings.strategy: priority` to preserve behaviour.
4. **Map retries/timeouts.** `router_settings.num_retries` → `settings.retries`;
   `timeout` → `settings.timeout`; per-model `timeout` → the provider's.
5. **Move clients.** Point `ANTHROPIC_BASE_URL` / the OpenAI base URL at the
   gateway and mint a router token. Keep the LiteLLM proxy running but unused
   for a day; compare `navig router stats` with its spend log.
6. **Remove the sidecar.** Stop and uninstall the LiteLLM service, its systemd
   unit/scheduled task and its database. Rotate any key that ever sat in its
   config in plaintext.

A mapping sketch:

| LiteLLM | `navig-router` |
|---|---|
| `model_name: fast` | `aliases.navig/fast` (or any name) |
| `litellm_params.model: deepseek/deepseek-chat` | `model: deepseek/deepseek-chat` |
| `litellm_params.api_key: sk-…` | `key: vault:deepseek` |
| `fallbacks: [{fast: [backup]}]` | `aliases.navig/fast.fallbacks: [backup]` |
| `num_retries: 2` | `settings.retries: 2` |
| `routing_strategy: latency-based-routing` | `settings.strategy: lowest-latency` |
| `master_key` | `navig router keys init` (or `vault:router`) |

## Verify

```bash
cd plugins/navig-router
py -3.13 -m pytest tests -q
py -3.13 -m ruff check . --isolated --line-length 100 \
  --select E,F,I,B,UP,C4,SIM
```

The suite is offline: a fake transport and a fake vault cover alias resolution,
fallback, retries/backoff, both tool-call directions, accounting, streaming,
redaction, `/v1/models`, the Anthropic shim, auth and the module gate.

Live providers are not exercised by the tests. Before trusting a deployment, run
`navig router keys status`, then `navig router test navig/fast` and
`navig router test navig/smart` with real keys; `navig router log` shows which
target answered and what it cost.
