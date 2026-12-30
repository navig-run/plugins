"""Shared value types for the router."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import Alias, Provider


class RouterError(RuntimeError):
    """A request-level failure with an HTTP status and a stable code."""

    def __init__(self, status: int, code: str, message: str,
                 *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass(frozen=True)
class Target:
    """One resolved upstream call."""

    provider: Provider
    model: str
    ref: str

    @property
    def label(self) -> str:
        return f"{self.provider.id}/{self.model}"


@dataclass
class Attempt:
    """One call to one target (a retry is another attempt on the same target)."""

    provider: str
    model: str
    attempt: int
    ok: bool
    latency_ms: int
    error: str = ""
    code: str = ""
    status: int | None = None
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "attempt": self.attempt,
            "ok": self.ok,
            "latency_ms": self.latency_ms,
            "status": self.status,
            "code": self.code,
            "error": self.error,
            "retryable": self.retryable,
        }


@dataclass
class Usage:
    """Token counts for one request (provider-reported, or estimated and marked)."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    estimated: bool = False
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add(self, other: Usage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cost_usd += other.cost_usd
        self.estimated = self.estimated or other.estimated

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cost_usd": round(self.cost_usd, 8),
            "estimated": self.estimated,
        }


@dataclass
class RoutePlan:
    """What the alias/direct-model resolver decided, before the first call."""

    requested_model: str
    strategy: str
    targets: list[Target]
    alias: Alias | None = None
    allow_fallback: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_model": self.requested_model,
            "alias": self.alias.name if self.alias else None,
            "strategy": self.strategy,
            "allow_fallback": self.allow_fallback,
            "targets": [t.label for t in self.targets],
        }


@dataclass
class RouteOutcome:
    """A successful call: the canonical response plus everything worth recording."""

    plan: RoutePlan
    target: Target
    response: dict[str, Any]
    usage: Usage
    attempts: list[Attempt] = field(default_factory=list)
    latency_ms: int = 0
    request_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "alias": self.plan.alias.name if self.plan.alias else None,
            "requested_model": self.plan.requested_model,
            "strategy": self.plan.strategy,
            "target": self.target.label,
            "latency_ms": self.latency_ms,
            "usage": self.usage.to_dict(),
            "attempts": [a.to_dict() for a in self.attempts],
        }
