"""The provider + alias registry — config, validation and defaults.

One registry, three layers, each overriding the last:

1. the built-in defaults below (a working router on a stock NAVIG install);
2. ``router:`` in NAVIG's global config (``navig config`` / the module's settings);
3. a YAML/JSON file in the router's data directory (``router.yaml`` / ``router.json``),
   or ``$NAVIG_ROUTER_CONFIG``.

A provider stores only a **reference** to its key (``vault:anthropic``,
``vault:8696d644``, ``env:OPENAI_API_KEY``) — never a key. Inline secret fields are
rejected at load, so a config file copied between machines cannot quietly become a
credential store.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STRATEGIES = ("priority", "cheapest", "lowest-latency", "round-robin")
API_SHAPES = ("openai", "anthropic")

#: Fields that would put a secret in a config file. Validation refuses them.
_FORBIDDEN_PROVIDER_FIELDS = (
    "api_key", "apikey", "secret", "secret_key", "password", "access_token",
)

DEFAULT_PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {
        "base_url": "https://api.anthropic.com",
        "api": "anthropic",
        "key": "vault:anthropic",
        "models": ["claude-sonnet-4-6", "claude-haiku-4-5", "claude-opus-4-8"],
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "api": "openai",
        "key": "vault:openai",
        "models": ["gpt-5", "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "o4-mini"],
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "api": "openai",
        "key": "vault:deepseek",
        "models": ["deepseek-chat", "deepseek-reasoner"],
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "api": "openai",
        "key": "vault:openrouter",
        "models": [
            "anthropic/claude-sonnet-4.5",
            "openai/gpt-4.1-mini",
            "openai/gpt-5",
            "deepseek/deepseek-chat-v3.1",
            "google/gemini-2.5-flash",
            "xiaomi/mimo-v2.6-flash",
        ],
        "headers": {"HTTP-Referer": "https://navig.run", "X-Title": "NAVIG Router"},
    },
    "mimo": {
        "base_url": "https://api.xiaomimimo.com/v1",
        "api": "openai",
        "key": "vault:mimo",
        "models": ["mimo-v2.6-flash", "mimo-v2.6-pro", "mimo-v2.6-pro-ultraspeed"],
    },
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "api": "openai",
        "key": "",
        "models": ["llama3.2:3b", "qwen2.5:7b-instruct"],
    },
}

DEFAULT_ALIASES: dict[str, Any] = {
    "navig/fast": {
        "model": "deepseek/deepseek-chat",
        "fallbacks": ["openrouter/openai/gpt-4.1-mini", "anthropic/claude-haiku-4-5"],
        "description": "Everyday chat and cheap bulk work.",
    },
    "navig/smart": {
        "model": "anthropic/claude-sonnet-4-6",
        "fallbacks": ["openrouter/anthropic/claude-sonnet-4.5", "openai/gpt-5"],
        "description": "Hard reasoning, long context, code review.",
    },
    "navig/local": {
        "model": "ollama/llama3.2:3b",
        "description": "Nothing leaves this machine.",
    },
    "navig/mimo": {
        "model": "mimo/mimo-v2.6-flash",
        "fallbacks": ["openrouter/xiaomi/mimo-v2.6-flash"],
        "description": "Xiaomi MiMo — 1M context, direct endpoint first.",
    },
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "strategy": "priority",
    "retries": 2,
    "backoff_base": 0.25,
    "backoff_max": 4.0,
    "timeout": 120.0,
    "connect_timeout": 15.0,
    "max_body_bytes": 10 * 1024 * 1024,
    "auth_enabled": True,
    "auth_vault_ref": "router",
    "health_ttl": 60.0,
    "log_max_entries": 5000,
    "latency_samples": 256,
    "max_tokens_default": 4096,
}


class ConfigError(ValueError):
    """The registry cannot be loaded — the message names the key that is wrong."""


@dataclass(frozen=True)
class Provider:
    """One upstream. ``key_ref`` is a reference, never a key."""

    id: str
    base_url: str
    api: str = "openai"
    key_ref: str = ""
    models: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    timeout: float | None = None
    headers: dict[str, str] = field(default_factory=dict)
    pricing: dict[str, tuple[float, float]] = field(default_factory=dict)

    @property
    def requires_key(self) -> bool:
        return bool(self.key_ref) and not self.base_url.startswith(("http://127.", "http://localhost"))

    def upstream_model(self, model: str) -> str:
        """Map the local model name to the id the provider expects."""
        return self.models.get(model, model)

    def chat_url(self) -> str:
        if self.api == "anthropic":
            return _versioned(self.base_url, "messages")
        return _join(self.base_url, "chat/completions")

    def models_url(self) -> str:
        if self.api == "anthropic":
            return _versioned(self.base_url, "models")
        return _join(self.base_url, "models")

    def messages_url(self) -> str:
        """Anthropic-wire endpoint (only meaningful when ``api == 'anthropic'``)."""
        return _versioned(self.base_url, "messages")

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "base_url": self.base_url,
            "api": self.api,
            "key": self.key_ref or None,
            "enabled": self.enabled,
            "models": dict(self.models),
            "headers": sorted(self.headers),
        }


@dataclass(frozen=True)
class Alias:
    """A stable name with an ordered target chain."""

    name: str
    targets: tuple[str, ...]
    strategy: str | None = None
    description: str = ""

    @property
    def primary(self) -> str:
        return self.targets[0]

    def public(self) -> dict[str, Any]:
        return {
            "alias": self.name,
            "primary": self.primary,
            "targets": list(self.targets),
            "strategy": self.strategy or "priority",
            "description": self.description,
        }


@dataclass(frozen=True)
class Settings:
    strategy: str = "priority"
    retries: int = 2
    backoff_base: float = 0.25
    backoff_max: float = 4.0
    timeout: float = 120.0
    connect_timeout: float = 15.0
    max_body_bytes: int = 10 * 1024 * 1024
    auth_enabled: bool = True
    auth_vault_ref: str = "router"
    health_ttl: float = 60.0
    log_max_entries: int = 5000
    latency_samples: int = 256
    max_tokens_default: int = 4096

    @property
    def total_attempts(self) -> int:
        return max(1, self.retries + 1)


@dataclass(frozen=True)
class Registry:
    providers: dict[str, Provider]
    aliases: dict[str, Alias]
    settings: Settings
    source: str = "built-in defaults"

    def provider(self, provider_id: str) -> Provider | None:
        return self.providers.get(provider_id)

    def alias(self, name: str) -> Alias | None:
        found = self.aliases.get(name)
        if found:
            return found
        lowered = name.strip().lower()
        return next((a for key, a in self.aliases.items() if key.lower() == lowered), None)

    def enabled_providers(self) -> list[Provider]:
        return [p for p in self.providers.values() if p.enabled]

    def public(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "strategy": self.settings.strategy,
            "providers": {pid: p.public() for pid, p in self.providers.items()},
            "aliases": {name: a.public() for name, a in self.aliases.items()},
        }


# ── paths ───────────────────────────────────────────────────────────────────


def data_root() -> Path:
    """Where the router keeps its config, log, stats and token hashes."""
    override = os.environ.get("NAVIG_ROUTER_DATA")
    if override:
        return Path(override)
    try:
        from navig.platform.paths import data_dir  # noqa: PLC0415 — keep import light

        return data_dir() / "router"
    except Exception:  # noqa: BLE001 — the router also runs outside a full NAVIG
        base = os.environ.get("NAVIG_DATA_DIR")
        return Path(base) / "router" if base else Path.home() / ".navig" / "data" / "router"


def config_path() -> Path:
    """The config file the router will read (``$NAVIG_ROUTER_CONFIG`` wins)."""
    override = os.environ.get("NAVIG_ROUTER_CONFIG")
    if override:
        return Path(override)
    root = data_root()
    for name in ("router.yaml", "router.yml", "router.json"):
        candidate = root / name
        if candidate.exists():
            return candidate
    return root / "router.yaml"


# ── loading ─────────────────────────────────────────────────────────────────


def load_registry(path: Path | str | None = None) -> Registry:
    """Load defaults → NAVIG config → data-dir file → *path* (when given)."""
    raw: dict[str, Any] = {
        "providers": copy.deepcopy(DEFAULT_PROVIDERS),
        "aliases": copy.deepcopy(DEFAULT_ALIASES),
        "settings": copy.deepcopy(DEFAULT_SETTINGS),
    }
    sources: list[str] = ["built-in defaults"]

    navig_overlay = _navig_config_overlay()
    if navig_overlay:
        _deep_merge(raw, navig_overlay)
        sources.append("navig config")

    explicit = Path(path) if path else config_path()
    if explicit.exists():
        try:
            from_file = _read_config(explicit)
        except Exception as exc:  # noqa: BLE001 — name the file, not a traceback
            raise ConfigError(f"{explicit}: {exc}") from exc
        if from_file:
            _deep_merge(raw, _unwrap(from_file))
            sources.append(str(explicit))
    elif path:
        raise ConfigError(f"{explicit}: no such config file")

    return _parse(raw, source=" + ".join(sources))


def _navig_config_overlay() -> dict[str, Any]:
    """The ``router:`` subtree plus the module's settings form, when NAVIG is here."""
    overlay: dict[str, Any] = {}
    try:
        from navig.config import get_config_manager  # noqa: PLC0415

        cm = get_config_manager()
        subtree = cm.get("router", {})
        if isinstance(subtree, dict):
            overlay.update(copy.deepcopy(subtree))
        # The module's settings page persists under apps.router.settings.*.
        form = cm.get("apps.router.settings", {})
        if isinstance(form, dict) and form:
            settings = overlay.setdefault("settings", {})
            if "strategy" in form:
                settings["strategy"] = form["strategy"]
            if "retries" in form:
                settings["retries"] = form["retries"]
            if "auth_enabled" in form:
                settings["auth_enabled"] = form["auth_enabled"]
    except Exception as exc:  # noqa: BLE001 — a router without NAVIG config still works
        logger.debug("router: navig config unavailable (%s)", exc)
    return _unwrap(overlay)


def _read_config(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        try:
            import yaml  # noqa: PLC0415 — present with navig, optional otherwise
        except ImportError as exc:  # pragma: no cover - navig ships pyyaml
            raise ConfigError("YAML config needs PyYAML; use a .json file instead") from exc
        data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("the config must be a mapping")
    return data


def _unwrap(data: dict[str, Any]) -> dict[str, Any]:
    """Accept both ``router: {…}`` and a bare ``{providers, aliases}`` document."""
    if isinstance(data.get("router"), dict) and not (
        "providers" in data or "aliases" in data or "settings" in data
    ):
        return data["router"]
    return data


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _parse(raw: dict[str, Any], *, source: str) -> Registry:
    try:
        settings = _parse_settings(raw)
    except ConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"settings: {exc}") from exc
    providers_raw = raw.get("providers")
    if not isinstance(providers_raw, dict) or not providers_raw:
        raise ConfigError("providers must be a non-empty mapping")
    providers: dict[str, Provider] = {}
    for pid, spec in providers_raw.items():
        try:
            providers[pid] = _parse_provider(pid, spec)
        except ConfigError:
            raise
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"providers.{pid}: {exc}") from exc

    aliases_raw = raw.get("aliases") or {}
    if not isinstance(aliases_raw, dict):
        raise ConfigError("aliases must be a mapping")
    aliases = {name: _parse_alias(name, spec, providers) for name, spec in aliases_raw.items()}
    if not aliases:
        raise ConfigError("aliases must not be empty")
    return Registry(providers=providers, aliases=aliases, settings=settings, source=source)


def _parse_provider(provider_id: str, spec: Any) -> Provider:
    if isinstance(spec, str):
        spec = {"base_url": spec}
    if not isinstance(spec, dict):
        raise ConfigError(f"providers.{provider_id} must be a mapping or a base URL")
    forbidden = sorted(set(spec) & set(_FORBIDDEN_PROVIDER_FIELDS))
    if forbidden:
        raise ConfigError(
            f"providers.{provider_id}.{forbidden[0]} would put a key in a config file — "
            f"store it in the NAVIG vault and reference it as `key: vault:{provider_id}`"
        )
    base_url = str(spec.get("base_url") or "").strip()
    if not base_url:
        raise ConfigError(f"providers.{provider_id}.base_url is required")
    api = str(spec.get("api") or "openai").strip().lower()
    if api not in API_SHAPES:
        raise ConfigError(f"providers.{provider_id}.api must be one of {', '.join(API_SHAPES)}")
    key_ref = str(spec.get("key") or spec.get("key_ref") or "").strip()
    models = _parse_models(spec.get("models"))
    headers = spec.get("headers") or {}
    if not isinstance(headers, dict):
        raise ConfigError(f"providers.{provider_id}.headers must be a mapping")
    pricing = _parse_pricing(spec.get("pricing"), provider_id)
    timeout = spec.get("timeout")
    return Provider(
        id=provider_id,
        base_url=base_url.rstrip("/"),
        api=api,
        key_ref=key_ref,
        models=models,
        enabled=_as_bool(spec.get("enabled", True), default=True),
        timeout=float(timeout) if timeout not in (None, "") else None,
        headers={str(k): str(v) for k, v in headers.items()},
        pricing=pricing,
    )


def _parse_models(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        return {raw: raw}
    if isinstance(raw, list):
        return {str(item): str(item) for item in raw}
    if isinstance(raw, dict):
        out: dict[str, str] = {}
        for local, upstream in raw.items():
            name = str(local).strip()
            if not name:
                continue
            out[name] = str(upstream).strip() if upstream not in (None, "") else name
        return out
    raise ConfigError("models must be a list, a mapping or a single model name")


def _parse_pricing(raw: Any, provider_id: str) -> dict[str, tuple[float, float]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"providers.{provider_id}.pricing must be a mapping")
    out: dict[str, tuple[float, float]] = {}
    for model, value in raw.items():
        if isinstance(value, dict):
            pair = (float(value.get("input", 0.0)), float(value.get("output", 0.0)))
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            pair = (float(value[0]), float(value[1]))
        else:
            raise ConfigError(f"providers.{provider_id}.pricing.{model}: use [input, output] per M")
        out[str(model)] = pair
    return out


def _parse_alias(name: str, spec: Any, providers: dict[str, Provider]) -> Alias:
    alias_name = str(name).strip()
    if not alias_name:
        raise ConfigError("an alias needs a name")
    if isinstance(spec, str):
        targets, strategy, description = [spec], None, ""
    elif isinstance(spec, list):
        targets, strategy, description = list(spec), None, ""
    elif isinstance(spec, dict):
        primary = spec.get("model") or spec.get("target") or spec.get("primary")
        targets = list(spec.get("targets") or [])
        if primary:
            targets.insert(0, primary)
        targets.extend(list(spec.get("fallbacks") or []))
        strategy = spec.get("strategy")
        description = str(spec.get("description") or "")
    else:
        raise ConfigError(f"aliases.{alias_name} must be a string, a list or a mapping")
    cleaned = tuple(str(t).strip() for t in targets if str(t).strip())
    if not cleaned:
        raise ConfigError(f"aliases.{alias_name} has no targets")
    for ref in cleaned:
        provider_id, _, model = ref.partition("/")
        if not model:
            raise ConfigError(
                f"aliases.{alias_name}: {ref!r} must be <provider>/<model> "
                f"(providers: {', '.join(sorted(providers))})"
            )
        if provider_id not in providers:
            raise ConfigError(
                f"aliases.{alias_name}: unknown provider {provider_id!r} in {ref!r} "
                f"(known: {', '.join(sorted(providers))})"
            )
    normalized = None
    if strategy:
        normalized = normalize_strategy(str(strategy))
    return Alias(
        name=alias_name,
        targets=cleaned,
        strategy=normalized,
        description=description,
    )


def _parse_settings(raw: dict[str, Any]) -> Settings:
    values = copy.deepcopy(DEFAULT_SETTINGS)
    nested = raw.get("settings")
    if isinstance(nested, dict):
        values.update(nested)
    for key in ("strategy", "retries", "timeout", "connect_timeout", "backoff_base",
                "backoff_max", "auth_enabled", "auth_vault_ref", "health_ttl",
                "log_max_entries", "latency_samples", "max_tokens_default",
                "max_body_bytes"):
        if key in raw:
            values[key] = raw[key]
    if isinstance(raw.get("auth"), dict):
        values["auth"] = raw["auth"]
    auth = values.get("auth")
    if isinstance(auth, dict):
        if "enabled" in auth:
            values["auth_enabled"] = auth["enabled"]
        if "vault_ref" in auth:
            values["auth_vault_ref"] = auth["vault_ref"]

    strategy = normalize_strategy(str(values.get("strategy") or "priority"))
    retries = max(0, min(10, int(values.get("retries", 2))))
    return Settings(
        strategy=strategy,
        retries=retries,
        backoff_base=max(0.0, float(values.get("backoff_base", 0.25))),
        backoff_max=max(0.0, float(values.get("backoff_max", 4.0))),
        timeout=max(1.0, float(values.get("timeout", 120.0))),
        connect_timeout=max(1.0, float(values.get("connect_timeout", 15.0))),
        max_body_bytes=max(1024, int(values.get("max_body_bytes", 10 * 1024 * 1024))),
        auth_enabled=_as_bool(values.get("auth_enabled", True), default=True),
        auth_vault_ref=str(values.get("auth_vault_ref") or "router"),
        health_ttl=max(0.0, float(values.get("health_ttl", 60.0))),
        log_max_entries=max(50, int(values.get("log_max_entries", 5000))),
        latency_samples=max(8, min(2000, int(values.get("latency_samples", 256)))),
        max_tokens_default=max(1, int(values.get("max_tokens_default", 4096))),
    )


def normalize_strategy(value: str) -> str:
    """Accept ``lowest_latency`` / ``Lowest Latency`` as ``lowest-latency``."""
    slug = str(value or "").strip().lower().replace("_", "-").replace(" ", "-")
    if slug not in STRATEGIES:
        raise ConfigError(f"unknown strategy {value!r} (choose from {', '.join(STRATEGIES)})")
    return slug


def _as_bool(value: Any, *, default: bool) -> bool:
    """Config values are read through core's one truth table, never a second one.

    ``navig config set router.auth_enabled false`` stores the string ``"false"``; the
    canonical helper is what keeps that from reading as True, and an ambiguous token
    (``"maybe"``) lands on ``default`` rather than flipping the router on.
    """
    from navig.core.coerce import coerce_bool  # noqa: PLC0415 — core is a hard dependency

    return coerce_bool(value, default=default)


def _join(base: str, path: str) -> str:
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def _versioned(base: str, path: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/v1"):
        return f"{base}/{path}"
    return f"{base}/v1/{path}"
