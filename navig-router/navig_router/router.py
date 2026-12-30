"""The router core — resolution, retries, failover, streaming and accounting.

The public entry points are :meth:`Router.plan`, :meth:`Router.complete` and
:meth:`Router.stream`; everything they call is pure or injectable, so the tests
run with a fake transport, a fake vault and a recording sleep clock.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import convert
from .config import (
    Alias,
    ConfigError,
    Provider,
    Registry,
    data_root,
    load_registry,
    normalize_strategy,
)
from .pricing import (
    Pricing,
    estimate_completion_tokens,
    estimate_prompt_tokens,
    estimate_tokens,
    usage_from_response,
)
from .redact import redact_text
from .secrets import SecretError, SecretResolver
from .stats import StatsStore
from .transport import HttpTransport, ProviderHTTPError
from .types import Attempt, RouteOutcome, RoutePlan, RouterError, Target, Usage

logger = logging.getLogger(__name__)

#: Providers whose OpenAI-compatible stream reports usage in a final chunk.
_STREAM_USAGE_PROVIDERS = {"openai", "deepseek", "openrouter", "mimo"}
#: OpenAI models that want ``max_completion_tokens`` and refuse ``temperature``.
_REASONING_PREFIXES = ("o1", "o3", "o4", "gpt-5")
_MODEL_CREATED = 1_735_689_600  # 2025-01-01, stable for GET /v1/models


@dataclass(frozen=True)
class _Key:
    value: str
    status: str = "present"


class Router:
    def __init__(
        self,
        registry: Registry | None = None,
        *,
        transport: Any | None = None,
        secrets: SecretResolver | None = None,
        stats: StatsStore | None = None,
        pricing: Pricing | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.registry = registry or load_registry()
        self.settings = self.registry.settings
        self.transport = transport or HttpTransport()
        self.secrets = secrets or SecretResolver()
        self.stats = stats or StatsStore(
            data_root(),
            max_entries=self.settings.log_max_entries,
            latency_samples=self.settings.latency_samples,
        )
        self.pricing = pricing or Pricing()
        self.sleep = sleep or asyncio.sleep
        self.clock = clock or time.monotonic
        self._health_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    # ── resolution ──────────────────────────────────────────────────────────

    def plan(self, requested: str, *, strategy: str | None = None,
             allow_fallback: bool = True, body: dict[str, Any] | None = None) -> RoutePlan:
        """Resolve a model name to an ordered target chain."""
        requested = str(requested or "").strip()
        if not requested:
            raise RouterError(400, "model_required", "a model name is required")
        alias = self.registry.alias(requested)
        if alias:
            refs = list(alias.targets)
            effective = strategy or alias.strategy or self.settings.strategy
        else:
            refs = [self._direct_ref(requested)]
            effective = strategy or self.settings.strategy
            alias = None

        if not allow_fallback:
            refs = refs[:1]
        targets = []
        for ref in refs:
            try:
                targets.append(self._target(ref))
            except RouterError as exc:
                if exc.code == "provider_disabled":
                    logger.info("router: skipping disabled provider in %s", ref)
                    continue
                raise
        if not targets:
            raise RouterError(
                503, "no_enabled_targets",
                f"{requested!r} resolves only to disabled providers",
                details={"targets": list(refs)},
            )

        try:
            effective = normalize_strategy(effective)
        except ConfigError as exc:
            raise RouterError(400, "invalid_strategy", str(exc)) from exc
        ordered = self._order(targets, effective, alias, body or {})
        return RoutePlan(
            requested_model=requested,
            strategy=effective,
            targets=ordered,
            alias=alias,
            allow_fallback=allow_fallback,
        )

    def _direct_ref(self, requested: str) -> str:
        provider_id, separator, model = requested.partition("/")
        if separator and model and provider_id in self.registry.providers:
            return requested
        for provider in self.registry.enabled_providers():
            if requested in provider.models:
                return f"{provider.id}/{requested}"
        if requested.startswith("claude-") and "anthropic" in self.registry.providers:
            # Claude Code sends its own model ids; pass them through to the account
            # that owns them instead of failing the one client built for this shim.
            return f"anthropic/{requested}"
        raise self._model_not_found(requested)

    def _target(self, ref: str) -> Target:
        provider_id, _, model = ref.partition("/")
        provider = self.registry.provider(provider_id)
        if provider is None:
            raise RouterError(
                503, "provider_unknown",
                f"{provider_id!r} is not a configured provider "
                f"(known: {', '.join(sorted(self.registry.providers))})",
            )
        if not provider.enabled:
            raise RouterError(503, "provider_disabled", f"provider {provider_id!r} is disabled")
        if not model:
            raise RouterError(503, "alias_invalid", f"{ref!r} must be <provider>/<model>")
        return Target(provider=provider, model=provider.upstream_model(model), ref=ref)

    def _order(self, targets: list[Target], strategy: str, alias: Alias | None,
               body: dict[str, Any]) -> list[Target]:
        if len(targets) < 2 or strategy == "priority":
            return targets
        if strategy == "cheapest":
            prompt = estimate_prompt_tokens(body)

            def cost_key(item: tuple[int, Target]) -> tuple[int, float, int]:
                index, target = item
                input_price, _output_price, known = self.pricing.price(
                    target.provider, target.model)
                if not known:
                    return (1, 0.0, index)
                return (0, (prompt / 1_000_000) * input_price, index)

            return [target for _, target in sorted(enumerate(targets), key=cost_key)]
        if strategy == "lowest-latency":
            def latency_key(item: tuple[int, Target]) -> tuple[int, float, int]:
                index, target = item
                value = self.stats.latency_ms(target.provider.id, target.model)
                return (1 if value is None else 0, value or 0.0, index)

            return [target for _, target in sorted(enumerate(targets), key=latency_key)]
        if strategy == "round-robin":
            key = f"alias:{alias.name}" if alias else "direct"
            offset = self.stats.next_round_robin(key, len(targets))
            return targets[offset:] + targets[:offset]
        return targets

    def _model_not_found(self, requested: str) -> RouterError:
        return RouterError(
            404, "model_not_found",
            f"unknown model or alias {requested!r}",
            details={"aliases": sorted(self.registry.aliases)},
        )

    # ── non-streaming ───────────────────────────────────────────────────────

    async def complete(self, body: dict[str, Any], *, model: str | None = None,
                       strategy: str | None = None, allow_fallback: bool = True,
                       request_id: str | None = None, client: str = "") -> RouteOutcome:
        requested = str(model or body.get("model") or "").strip()
        plan = self.plan(requested, strategy=strategy, allow_fallback=allow_fallback, body=body)
        return await self.complete_plan(body, plan, request_id=request_id, client=client)

    async def complete_plan(self, body: dict[str, Any], plan: RoutePlan, *,
                            request_id: str | None = None,
                            client: str = "") -> RouteOutcome:
        request_id = request_id or uuid.uuid4().hex[:12]
        started = self.clock()
        attempts: list[Attempt] = []
        last_error: RouterError | None = None

        for target in plan.targets:
            key, key_error = self._key_for(target.provider)
            if key_error is not None:
                attempts.append(Attempt(
                    provider=target.provider.id, model=target.model, attempt=1, ok=False,
                    latency_ms=0, error=key_error.message, code=key_error.code, status=502,
                ))
                last_error = key_error
                continue

            payload = self._payload(target, body)
            headers = self._headers(target.provider, key.value)
            for attempt in range(1, self.settings.total_attempts + 1):
                call_started = self.clock()
                try:
                    response = await self.transport.post_json(
                        target.provider.chat_url(),
                        headers,
                        payload,
                        timeout=target.provider.timeout or self.settings.timeout,
                        connect_timeout=self.settings.connect_timeout,
                    )
                    latency = int((self.clock() - call_started) * 1000)
                    normalised = self._normalise_response(
                        response.body, target, plan.requested_model)
                    usage = self._usage_for(body, normalised, response.body, target)
                    attempts.append(Attempt(
                        provider=target.provider.id, model=target.model, attempt=attempt,
                        ok=True, latency_ms=latency,
                    ))
                    outcome = RouteOutcome(
                        plan=plan, target=target, response=normalised, usage=usage,
                        attempts=attempts,
                        latency_ms=int((self.clock() - started) * 1000),
                        request_id=request_id,
                    )
                    self._record(plan, target, usage, attempts, started, "ok", None,
                                 stream=False, request_id=request_id, client=client)
                    return outcome
                except ProviderHTTPError as exc:
                    latency = int((self.clock() - call_started) * 1000)
                    attempts.append(Attempt(
                        provider=target.provider.id, model=target.model, attempt=attempt,
                        ok=False, latency_ms=latency, error=redact_text(exc.message),
                        code=exc.code or "provider_error", status=exc.status,
                        retryable=exc.retryable,
                    ))
                    last_error = self._upstream_error(target, exc)
                    if attempt < self.settings.total_attempts and exc.retryable:
                        await self.sleep(self._backoff(attempt, exc.retry_after))
                        continue
                    break
                except Exception as exc:  # noqa: BLE001 — a provider bug is a provider error
                    latency = int((self.clock() - call_started) * 1000)
                    attempts.append(Attempt(
                        provider=target.provider.id, model=target.model, attempt=attempt,
                        ok=False, latency_ms=latency, error=redact_text(str(exc)),
                        code="provider_error", status=502,
                    ))
                    last_error = RouterError(
                        502, "provider_error",
                        f"{target.provider.id} returned an unusable response",
                        details={"provider": target.provider.id, "model": target.model},
                    )
                    break

        self._record(plan, plan.targets[-1], Usage(), attempts, started, "error",
                     last_error, stream=False, request_id=request_id, client=client)
        raise last_error or RouterError(502, "all_providers_failed",
                                        "every target failed without an error to report")

    # ── streaming ───────────────────────────────────────────────────────────

    async def stream(self, body: dict[str, Any], *, model: str | None = None,
                     strategy: str | None = None, allow_fallback: bool = True,
                     request_id: str | None = None, plan: RoutePlan | None = None,
                     client: str = "") -> AsyncIterator[dict[str, Any]]:
        requested = str(model or body.get("model") or "").strip()
        plan = plan or self.plan(requested, strategy=strategy,
                                 allow_fallback=allow_fallback, body=body)
        request_id = request_id or uuid.uuid4().hex[:12]
        started = self.clock()
        attempts: list[Attempt] = []
        last_error: RouterError | None = None

        for target in plan.targets:
            key, key_error = self._key_for(target.provider)
            if key_error is not None:
                attempts.append(Attempt(
                    provider=target.provider.id, model=target.model, attempt=1, ok=False,
                    latency_ms=0, error=key_error.message, code=key_error.code, status=502,
                ))
                last_error = key_error
                continue

            payload = self._payload(target, body)
            payload["stream"] = True
            headers = self._headers(target.provider, key.value)

            for attempt in range(1, self.settings.total_attempts + 1):
                call_started = self.clock()
                raw = self.transport.stream_sse(
                    target.provider.chat_url(),
                    headers,
                    payload,
                    timeout=target.provider.timeout or self.settings.timeout,
                    connect_timeout=self.settings.connect_timeout,
                )
                chunks = self._canonical_stream(raw, target, plan.requested_model)
                try:
                    first = await anext(chunks)
                except StopAsyncIteration:
                    exc = ProviderHTTPError(502, "the provider returned an empty stream",
                                            code="empty_stream")
                    attempts = self._failed_stream_attempt(attempts, target, attempt,
                                                           call_started, exc, self.clock())
                    last_error = self._upstream_error(target, exc)
                    if attempt < self.settings.total_attempts:
                        await self.sleep(self._backoff(attempt, None))
                        continue
                    break
                except ProviderHTTPError as exc:
                    attempts = self._failed_stream_attempt(attempts, target, attempt,
                                                           call_started, exc, self.clock())
                    last_error = self._upstream_error(target, exc)
                    if attempt < self.settings.total_attempts and exc.retryable:
                        await self.sleep(self._backoff(attempt, exc.retry_after))
                        continue
                    break
                except Exception as exc:  # noqa: BLE001
                    attempts.append(Attempt(
                        provider=target.provider.id, model=target.model, attempt=attempt,
                        ok=False, latency_ms=int((self.clock() - call_started) * 1000),
                        error=redact_text(str(exc)), code="provider_error", status=502,
                    ))
                    last_error = RouterError(
                        502, "provider_error",
                        f"{target.provider.id} returned an unusable stream",
                        details={"provider": target.provider.id, "model": target.model},
                    )
                    break

                attempts.append(Attempt(
                    provider=target.provider.id, model=target.model, attempt=attempt,
                    ok=True, latency_ms=int((self.clock() - call_started) * 1000),
                ))
                usage = Usage()
                text: list[str] = []
                error: RouterError | None = None
                completed = False
                try:
                    for chunk in [first]:
                        self._accumulate(chunk, usage, text)
                        yield chunk
                    async for chunk in chunks:
                        self._accumulate(chunk, usage, text)
                        yield chunk
                    completed = True
                except ProviderHTTPError as exc:
                    error = self._upstream_error(target, exc)
                    raise error from exc
                except RouterError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    error = RouterError(
                        502, "stream_interrupted",
                        f"{target.provider.id} interrupted the stream",
                        details={"provider": target.provider.id, "model": target.model},
                    )
                    raise error from exc
                finally:
                    self._finalise_usage(body, usage, text, target)
                    if error is None and not completed:
                        error = RouterError(499, "client_disconnected",
                                            "the client closed the stream")
                    self._record(plan, target, usage, attempts, started,
                                 "ok" if error is None else "error", error, stream=True,
                                 request_id=request_id, client=client)
                return

        self._record(plan, plan.targets[-1], Usage(), attempts, started, "error",
                     last_error, stream=True, request_id=request_id, client=client)
        raise last_error or RouterError(502, "all_providers_failed",
                                        "every target failed without an error to report")

    def _failed_stream_attempt(self, attempts: list[Attempt], target: Target, attempt: int,
                               started: float, exc: ProviderHTTPError,
                               now: float) -> list[Attempt]:
        attempts.append(Attempt(
            provider=target.provider.id, model=target.model, attempt=attempt, ok=False,
            latency_ms=int((now - started) * 1000), error=redact_text(exc.message),
            code=exc.code or "provider_error", status=exc.status, retryable=exc.retryable,
        ))
        return attempts

    async def _canonical_stream(self, raw: AsyncIterator[tuple[str | None, str]],
                                target: Target, requested_model: str,
                                ) -> AsyncIterator[dict[str, Any]]:
        if target.provider.api == "anthropic":
            async for chunk in convert.anthropic_events(raw, requested_model):
                yield chunk
            return
        async for chunk in convert.openai_events(raw):
            chunk["model"] = requested_model
            yield chunk

    # ── health ──────────────────────────────────────────────────────────────

    async def health(self, *, refresh: bool = False) -> dict[str, Any]:
        """Per-provider reachability. Never includes a key or a header value."""
        now = self.clock()
        rows: dict[str, Any] = {}
        for provider in self.registry.providers.values():
            key_status = self.secrets.status(provider.key_ref) if provider.key_ref else "none"
            configured = provider.enabled and (not provider.requires_key or key_status == "present")
            row: dict[str, Any] = {
                "provider": provider.id,
                "api": provider.api,
                "base_url": provider.base_url,
                "key": key_status,
                "models": len(provider.models),
                "enabled": provider.enabled,
            }
            if not provider.enabled:
                row.update(state="disabled", reachable=None, auth_ok=None)
                rows[provider.id] = row
                continue
            if not configured:
                row.update(state="unconfigured", reachable=None, auth_ok=None)
                rows[provider.id] = row
                continue

            cached = self._health_cache.get(provider.id)
            if cached and not refresh and now - cached[0] < self.settings.health_ttl:
                row.update(cached[1])
                row["cached"] = True
                rows[provider.id] = row
                continue

            probe = await self._probe(provider)
            self._health_cache[provider.id] = (now, probe)
            row.update(probe)
            row["cached"] = False
            rows[provider.id] = row

        ready = [pid for pid, row in rows.items() if row.get("state") == "ready"]
        configured = [
            pid for pid, row in rows.items()
            if row.get("state") not in ("unconfigured", "disabled")
        ]
        return {
            "ok": bool(ready),
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "summary": {
                "providers": len(rows),
                "configured": len(configured),
                "ready": len(ready),
                "aliases": len(self.registry.aliases),
                "strategy": self.settings.strategy,
            },
            "providers": rows,
        }

    async def _probe(self, provider: Provider) -> dict[str, Any]:
        key, key_error = self._key_for(provider)
        if key_error is not None:
            return {"state": "unconfigured", "reachable": None, "auth_ok": None,
                    "latency_ms": 0, "detail": key_error.code}
        started = self.clock()
        try:
            response = await self.transport.get_json(
                provider.models_url(), self._headers(provider, key.value),
                timeout=min(self.settings.timeout, 20.0),
                connect_timeout=min(self.settings.connect_timeout, 10.0),
            )
            latency = int((self.clock() - started) * 1000)
            listed = response.body.get("data") or response.body.get("models") or []
            return {
                "state": "ready",
                "reachable": True,
                "auth_ok": True,
                "latency_ms": latency,
                "listed_models": len(listed) if isinstance(listed, list) else 0,
            }
        except ProviderHTTPError as exc:
            latency = int((self.clock() - started) * 1000)
            if exc.status in (401, 403):
                return {"state": "auth_failed", "reachable": True, "auth_ok": False,
                        "latency_ms": latency, "detail": "the stored key was rejected"}
            if exc.status == 404:
                return {"state": "ready", "reachable": True, "auth_ok": None,
                        "latency_ms": latency, "detail": "models endpoint not listed"}
            return {"state": "unreachable", "reachable": False, "auth_ok": None,
                    "latency_ms": latency, "detail": redact_text(exc.message, limit=120)}
        except Exception as exc:  # noqa: BLE001 — health must always answer
            return {"state": "unreachable", "reachable": False, "auth_ok": None,
                    "latency_ms": int((self.clock() - started) * 1000),
                    "detail": type(exc).__name__}

    # ── listings ────────────────────────────────────────────────────────────

    def model_entries(self, *, include_providers: bool = False) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for alias in self.registry.aliases.values():
            seen.add(alias.name)
            entries.append({
                "id": alias.name,
                "object": "model",
                "created": _MODEL_CREATED,
                "owned_by": "navig-router",
                "type": "model",
                "display_name": alias.name,
                "created_at": "2025-01-01T00:00:00Z",
                "router": {
                    "strategy": alias.strategy or self.settings.strategy,
                    "primary": alias.primary,
                    "targets": list(alias.targets),
                    "description": alias.description,
                },
            })
        if include_providers:
            for provider in self.registry.enabled_providers():
                for model in provider.models:
                    model_id = f"{provider.id}/{model}"
                    if model_id in seen:
                        continue
                    seen.add(model_id)
                    entries.append({
                        "id": model_id,
                        "object": "model",
                        "created": _MODEL_CREATED,
                        "owned_by": provider.id,
                        "type": "model",
                        "display_name": model_id,
                        "created_at": "2025-01-01T00:00:00Z",
                        "router": {"strategy": "priority", "primary": model_id,
                                   "targets": [model_id]},
                    })
        return entries

    # ── dispatch helpers ────────────────────────────────────────────────────

    def _key_for(self, provider: Provider) -> tuple[_Key, RouterError | None]:
        if not provider.key_ref:
            return _Key(""), None
        try:
            value = self.secrets.resolve(provider.key_ref, caller="navig-router")
        except SecretError as exc:
            if not provider.requires_key:
                # A local endpoint may NAME a key without needing one.
                return _Key(""), None
            message = (
                f"{provider.id} has no usable key ({exc.status}) — "
                f"store it in the vault and reference it as key: vault:{provider.id}"
            )
            return _Key(""), RouterError(
                502, "provider_key_missing", message,
                details={"provider": provider.id, "key_ref": provider.key_ref,
                         "status": exc.status},
            )
        if not value and provider.requires_key:
            return _Key(""), RouterError(
                502, "provider_key_missing",
                f"{provider.id} resolved an empty key",
                details={"provider": provider.id, "key_ref": provider.key_ref},
            )
        return _Key(value), None

    def _payload(self, target: Target, body: dict[str, Any]) -> dict[str, Any]:
        if target.provider.api == "anthropic":
            payload = convert.openai_to_anthropic_request(
                body, target.model, max_tokens_default=self.settings.max_tokens_default)
            if body.get("stream"):
                payload["stream"] = True
            return payload

        payload = {key: value for key, value in body.items() if key != "router"}
        payload["model"] = target.model
        if body.get("stream"):
            payload["stream"] = True
            if target.provider.id in _STREAM_USAGE_PROVIDERS and "stream_options" not in payload:
                payload["stream_options"] = {"include_usage": True}
        if target.provider.id == "openai" and target.model.startswith(_REASONING_PREFIXES):
            if "max_tokens" in payload:
                payload["max_completion_tokens"] = payload.pop("max_tokens")
            payload.pop("temperature", None)
        return payload

    def _headers(self, provider: Provider, key: str) -> dict[str, str]:
        headers = {"User-Agent": "navig-router/0.1"}
        if provider.api == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
        elif key:
            headers["Authorization"] = f"Bearer {key}"
        headers.update(provider.headers)
        return headers

    def _normalise_response(self, response: dict[str, Any], target: Target,
                            requested_model: str) -> dict[str, Any]:
        if target.provider.api == "anthropic":
            return convert.anthropic_to_openai_response(response, requested_model)
        normalised = convert.normalise_openai_response(response, requested_model)
        if not normalised.get("choices"):
            raise ProviderHTTPError(502, "the provider returned no choices",
                                    code="invalid_response")
        return normalised

    def _usage_for(self, body: dict[str, Any], response: dict[str, Any],
                   raw: dict[str, Any], target: Target) -> Usage:
        reported = usage_from_response(raw)
        estimated = not reported
        usage = Usage(**reported) if reported else Usage()
        if not usage.prompt_tokens:
            usage.prompt_tokens = estimate_prompt_tokens(body)
            estimated = True
        if not usage.completion_tokens:
            usage.completion_tokens = estimate_completion_tokens(response)
            estimated = True
        usage.estimated = bool(estimated)
        usage.cost_usd = self.pricing.cost(
            target.provider, target.model, usage.prompt_tokens, usage.completion_tokens)[0]
        return usage

    def _finalise_usage(self, body: dict[str, Any], usage: Usage, text: list[str],
                        target: Target) -> None:
        if not usage.prompt_tokens:
            usage.prompt_tokens = estimate_prompt_tokens(body)
            usage.estimated = True
        if not usage.completion_tokens:
            usage.completion_tokens = max(1, estimate_tokens("".join(text))) if text else 0
            usage.estimated = True
        usage.cost_usd = self.pricing.cost(
            target.provider, target.model, usage.prompt_tokens, usage.completion_tokens)[0]

    def _accumulate(self, chunk: dict[str, Any], usage: Usage, text: list[str]) -> None:
        reported = usage_from_response(chunk)
        if reported:
            usage.prompt_tokens = reported.get("prompt_tokens") or usage.prompt_tokens
            usage.completion_tokens = reported.get("completion_tokens") or usage.completion_tokens
            usage.cache_read_tokens = reported.get("cache_read_tokens") or usage.cache_read_tokens
            usage.estimated = False
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                text.append(str(delta["content"]))
            for call in delta.get("tool_calls") or []:
                arguments = (call.get("function") or {}).get("arguments")
                if arguments:
                    text.append(str(arguments))

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(float(retry_after), self.settings.backoff_max)
        return min(
            self.settings.backoff_max,
            self.settings.backoff_base * (2 ** max(0, attempt - 1)),
        )

    def _upstream_error(self, target: Target, exc: ProviderHTTPError) -> RouterError:
        if exc.status == 429:
            status, code = 429, "rate_limited"
        elif exc.status == 504 or exc.code == "timeout":
            status, code = 504, "provider_timeout"
        elif exc.status in (401, 403):
            status, code = 502, "provider_auth_failed"
        else:
            status, code = 502, exc.code or "provider_error"
        return RouterError(
            status, code,
            f"{target.provider.id} failed: {redact_text(exc.message, limit=240)}",
            details={
                "provider": target.provider.id,
                "model": target.model,
                "status": exc.status,
                "code": exc.code or "provider_error",
            },
        )

    def _record(self, plan: RoutePlan, target: Target, usage: Usage, attempts: list[Attempt],
                started: float, status: str, error: RouterError | None, *,
                stream: bool, request_id: str, client: str) -> None:
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "request_id": request_id,
            "requested_model": plan.requested_model,
            "alias": plan.alias.name if plan.alias else None,
            "strategy": plan.strategy,
            "provider": target.provider.id,
            "model": target.model,
            "status": status,
            "stream": bool(stream),
            "attempts": len(attempts),
            "retried": len(attempts) > 1,
            "latency_ms": int((self.clock() - started) * 1000),
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "cost_usd": round(usage.cost_usd, 8),
            "estimated": bool(usage.estimated),
            "client": redact_text(client, limit=120) or None,
            "error": None if error is None else {
                "code": error.code,
                "status": error.status,
                "message": redact_text(error.message),
            },
        }
        try:
            self.stats.record(record)
        except Exception as exc:  # noqa: BLE001 — accounting must never break a call
            logger.warning("router: could not record the request (%s)", type(exc).__name__)

    def reload(self) -> Registry:
        self.registry = load_registry()
        self.settings = self.registry.settings
        self._health_cache.clear()
        self.secrets.invalidate()
        return self.registry
