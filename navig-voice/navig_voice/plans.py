"""The ``/run`` → ``/commit`` two-phase, at NAVIG scale.

A state-changing home action is split the way the Alice scenarios split it:

* **plan** is pure. It resolves the target and the value, says what *would*
  happen, and returns a proposal. Nothing moves.
* **commit** is effectful and idempotent on a token. The token is persisted
  (``~/.navig/voice/plans.json``) so ``navig assistant ask … --confirm <token>`` in a
  *second process* can finish what ``--plan`` started, and so a retried confirm
  replays the stored result instead of firing the house twice.

Individual actions auto-commit after an implicit plan (the user said "turn on the
desk lamp"; making them confirm would be friction for no safety). A batch — "turn
off everything" — is destructive: ``voice ask`` returns the plan and its token,
and nothing happens until ``--confirm``.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from navig_voice import paths
from navig_voice.store import read_json, write_json

PLAN_TTL_SECONDS = 300
KEEP_FINISHED_SECONDS = 900


class PlanError(RuntimeError):
    """The token is unknown, expired, or the plan file is unreadable."""


@dataclass
class Action:
    """One effectful step inside a proposal (method + arguments, no code)."""

    method: str
    args: dict[str, Any] = field(default_factory=dict)
    target: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"method": self.method, "args": dict(self.args), "target": self.target}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Action":
        return cls(
            method=str(data.get("method") or ""),
            args=dict(data.get("args") or {}),
            target=str(data.get("target") or ""),
        )


@dataclass
class Proposal:
    """What a skill would do — speech, display text and the concrete steps."""

    skill: str
    intent: str
    language: str
    speech: str
    display_text: str = ""
    actions: list[Action] = field(default_factory=list)
    destructive: bool = False
    data: dict[str, Any] = field(default_factory=dict)
    suggestions: tuple[str, ...] = ()
    needs_slot: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "intent": self.intent,
            "language": self.language,
            "speech": self.speech,
            "display_text": self.display_text,
            "actions": [action.as_dict() for action in self.actions],
            "destructive": self.destructive,
            "data": dict(self.data),
            "suggestions": list(self.suggestions),
            "needs_slot": self.needs_slot,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Proposal":
        return cls(
            skill=str(data.get("skill") or ""),
            intent=str(data.get("intent") or ""),
            language=str(data.get("language") or "en"),
            speech=str(data.get("speech") or ""),
            display_text=str(data.get("display_text") or ""),
            actions=[Action.from_dict(item) for item in data.get("actions") or []
                     if isinstance(item, dict)],
            destructive=bool(data.get("destructive")),
            data=dict(data.get("data") or {}),
            suggestions=tuple(str(item) for item in data.get("suggestions") or ()),
            needs_slot=str(data.get("needs_slot") or ""),
        )


@dataclass
class ActionPlan:
    """A persisted proposal plus its token and outcome."""

    token: str
    created_at: float
    expires_at: float
    proposal: Proposal
    state: str = "pending"
    result: dict[str, Any] | None = None
    executed_at: float | None = None

    def expired(self, now: float | None = None) -> bool:
        return (now or time.time()) > self.expires_at

    def as_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "proposal": self.proposal.as_dict(),
            "state": self.state,
            "result": self.result,
            "executed_at": self.executed_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ActionPlan":
        return cls(
            token=str(data.get("token") or ""),
            created_at=float(data.get("created_at") or 0.0),
            expires_at=float(data.get("expires_at") or 0.0),
            proposal=Proposal.from_dict(data.get("proposal") or {}),
            state=str(data.get("state") or "pending"),
            result=data.get("result") if isinstance(data.get("result"), dict) else None,
            executed_at=float(data["executed_at"]) if data.get("executed_at") else None,
        )


@dataclass
class PlanStore:
    """The persisted plan table (`plans.json`)."""

    path: Any = None
    ttl: float = PLAN_TTL_SECONDS
    clock: Any = None

    def __post_init__(self) -> None:
        if self.path is None:
            self.path = paths.plans_path()
        if self.clock is None:
            self.clock = time.time

    def _load(self) -> list[dict[str, Any]]:
        payload = read_json(self.path)
        raw = payload.get("plans")
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise PlanError(f"{self.path}: 'plans' must be a list")
        return [item for item in raw if isinstance(item, dict)]

    def _save(self, plans: list[dict[str, Any]]) -> None:
        write_json(self.path, {"version": 1, "plans": plans})

    def _prune(self, plans: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
        kept: list[dict[str, Any]] = []
        for raw in plans:
            plan = ActionPlan.from_dict(raw)
            finished = plan.state in ("done", "failed")
            if finished:
                if now - float(plan.executed_at or plan.created_at) > KEEP_FINISHED_SECONDS:
                    continue
            elif plan.expired(now):
                continue
            kept.append(raw)
        return kept

    def create(self, proposal: Proposal) -> ActionPlan:
        """Persist a proposal and return its plan (the token is the idempotency key)."""
        now = float(self.clock())
        plans = self._prune(self._load(), now)
        plan = ActionPlan(
            token=f"plan-{secrets.token_hex(5)}",
            created_at=now,
            expires_at=now + float(self.ttl),
            proposal=proposal,
        )
        plans.append(plan.as_dict())
        self._save(plans)
        return plan

    def get(self, token: str) -> ActionPlan | None:
        wanted = str(token or "").strip()
        if not wanted:
            return None
        now = float(self.clock())
        for raw in self._load():
            plan = ActionPlan.from_dict(raw)
            if plan.token == wanted:
                return None if plan.expired(now) else plan
        return None

    def claim(self, token: str) -> tuple[ActionPlan, bool]:
        """Reserve *token* for execution. ``fresh=False`` means it already ran."""
        wanted = str(token or "").strip()
        plans = self._load()
        now = float(self.clock())
        for index, raw in enumerate(plans):
            plan = ActionPlan.from_dict(raw)
            if plan.token != wanted:
                continue
            if plan.expired(now):
                raise PlanError("that confirmation token has expired — ask again")
            if plan.state in ("done", "failed", "committed"):
                return plan, False
            plan.state = "committed"
            plan.executed_at = now
            plans[index] = plan.as_dict()
            self._save(plans)
            return plan, True
        raise PlanError("unknown confirmation token — ask again, then confirm the new one")

    def finish(self, token: str, result: dict[str, Any], *, ok: bool = True) -> ActionPlan:
        """Record the outcome so a retried confirm replays it instead of re-running."""
        plans = self._load()
        now = float(self.clock())
        for index, raw in enumerate(plans):
            plan = ActionPlan.from_dict(raw)
            if plan.token != str(token):
                continue
            plan.state = "done" if ok else "failed"
            plan.result = dict(result)
            plan.executed_at = plan.executed_at or now
            plans[index] = plan.as_dict()
            self._save(plans)
            return plan
        raise PlanError("unknown confirmation token")

    def pending(self) -> list[ActionPlan]:
        now = float(self.clock())
        return [
            ActionPlan.from_dict(raw)
            for raw in self._load()
            if not ActionPlan.from_dict(raw).expired(now)
            and ActionPlan.from_dict(raw).state == "pending"
        ]
