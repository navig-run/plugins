"""One message in, one safe decision out — the email half of the pipeline.

This is the seam the watch pass and the CLI both call. It owns no policy of its own: the
extractor ranks, the flow registry correlates, the gates decide. What it adds is the
*order* (correlate before deciding, because correlation changes what a score means),
the storage of the winning code for the fill step, and the audit row — without ever
writing the code itself.

Configuration lives in the space under ``mailroom.otp``:

.. code-block:: yaml

    mailroom:
      otp:
        enabled: true
        alias_domain: cybesis.com     # where nav-<id8>@ aliases are minted
        ttl_min: 15                   # how long a flow stays open
        auto_submit: true             # submit after a fill, when the gates allow it
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from navig_sdk.files import load_json_safe

from . import extractor, gates
from .fingerprints import TemplateStore, subject_family
from ..flowreg import Flow, FlowRegistry

DEFAULT_ALIAS_DOMAIN = "cybesis.com"


@dataclass
class OtpOutcome:
    """What happened to one message, in a form safe to log and show."""

    decision: str  # autofill | present | refuse | ignore
    reason: str = ""
    flow_id: str = ""
    alias: str = ""
    masked: str = ""
    #: The live code. Never serialised — ``to_public`` reports only ``masked``.
    code: str = ""
    correlation: float = 0.0
    submit: bool = False
    sender_domain: str = ""
    target_domain: str = ""
    extraction: dict[str, Any] = field(default_factory=dict)
    checks: dict[str, str] = field(default_factory=dict)
    #: The mail the code came from, so one mail gets one prompt, and where to open it.
    message_id: str = ""
    url: str = ""

    @property
    def actionable(self) -> bool:
        return self.decision in ("autofill", "present")

    def to_public(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "flow_id": self.flow_id,
            "alias": self.alias,
            "masked": self.masked,
            "correlation": round(self.correlation, 3),
            "submit": self.submit,
            "sender_domain": self.sender_domain,
            "target_domain": self.target_domain,
            "extraction": self.extraction,
            "checks": self.checks,
        }


def settings(paths: Any) -> dict[str, Any]:
    """``mailroom.otp`` from the space config, with defaults filled in."""
    block = (paths.config.get("mailroom") or {}).get("otp") or {}
    block = block if isinstance(block, dict) else {}
    return {
        "enabled": bool(block.get("enabled", False)),
        "alias_domain": str(block.get("alias_domain") or DEFAULT_ALIAS_DOMAIN),
        "ttl_min": int(block.get("ttl_min") or 15),
        "auto_submit": bool(block.get("auto_submit", True)),
        "sms": bool(block.get("sms", True)),
    }


def enabled(paths: Any) -> bool:
    return bool(settings(paths)["enabled"])


def registry_for(paths: Any, *, settings_overrides: dict[str, Any] | None = None) -> FlowRegistry:
    cfg = {**settings(paths), **(settings_overrides or {})}
    return FlowRegistry(
        paths.otp_db,
        alias_domain=str(cfg["alias_domain"]),
        ttl_min=int(cfg["ttl_min"]),
    )


def templates_for(paths: Any) -> TemplateStore:
    return TemplateStore.load(load_json_safe(paths.otp_templates, default={}))


def open_flow(
    paths: Any,
    target: str,
    *,
    purpose: str = "login",
    page_url: str = "",
    expected_senders: Iterable[str] | None = None,
) -> Flow:
    """Open a correlated window and persist the template store beside it."""
    cfg = settings(paths)
    with registry_for(paths) as registry:
        return registry.open_flow(
            target,
            purpose=purpose,
            page_url=page_url,
            expected_senders=expected_senders,
            submit=bool(cfg["auto_submit"]),
        )


def analyse(
    msg: dict[str, Any],
    *,
    paths: Any,
    now: datetime | None = None,
    page_host: str = "",
    registry: FlowRegistry | None = None,
    templates: TemplateStore | None = None,
    persist: bool = True,
) -> OtpOutcome:
    """Extract, correlate and gate one message. Never raises for a bad message.

    ``persist=False`` (a dry run) decides without holding a code or touching the flow.
    """
    started = time.monotonic()
    moment = now or datetime.now(timezone.utc)
    try:
        extraction = extractor.extract(msg, templates=templates, now=moment)
    except Exception as exc:  # noqa: BLE001 — a broken message must not stop the watch
        return OtpOutcome("ignore", reason=f"extraction error: {type(exc).__name__}")

    outcome = OtpOutcome(
        decision=extraction.decision,
        reason=extraction.reason,
        sender_domain=extractor.best_sender_domain(msg),
        extraction=extraction.to_public(),
        message_id=str(msg.get("id") or ""),
        url=str(msg.get("url") or ""),
    )
    if not outcome.actionable:
        return outcome

    owns_registry = registry is None
    reg = registry or registry_for(paths)
    try:
        flow, correlation = reg.correlate(msg, now=moment.timestamp())
        outcome.correlation = correlation
        if flow is not None:
            outcome.flow_id = flow.id
            outcome.alias = flow.masked_alias
            outcome.target_domain = flow.target_domain

        verdict = gates.evaluate(
            extraction,
            msg,
            flow=flow,
            correlation=correlation,
            page_host=page_host,
            now=moment,
            used_code_hashes=reg.used_hashes(),
            attempts=flow.attempts if flow is not None else 0,
        )
        outcome.decision = verdict.decision
        outcome.reason = verdict.reason
        outcome.submit = bool(verdict.submit and verdict.decision == "autofill")
        outcome.checks = dict(verdict.checks)

        # The live code, kept out of every log and every public serialisation: it is what the
        # SMS relay forwards, so the operator's phone can offer it above the keyboard.
        if extraction.top is not None:
            outcome.code = extraction.top.value

        # A plausible code is held, not thrown away: the operator's card offers it, and the
        # hot store is what makes `otp code --reveal` / `otp fill` work for a held flow. The
        # *status* is what differs — ready means the gate would have filled it, held means a
        # human decides — so nothing downstream mistakes a hold for an automatic fill.
        usable = verdict.decision in ("autofill", "present") and flow is not None
        if usable and not persist:
            outcome.masked = extraction.top.masked if extraction.top is not None else ""
        if not persist:
            return outcome
        if usable and extraction.top is not None and flow is not None:
            reg.set_submit(flow.id, verdict.submit and settings(paths)["auto_submit"])
            expires = extractor.expiry_at(msg, extraction, now=moment)
            reg.store_code(flow.id, extraction, expires_at=expires)
            outcome.masked = extraction.top.masked

        if verdict.decision == "autofill" and flow is not None:
            top = extraction.top
            if top is not None:
                anchor = next((e.split(":", 1)[1] for e in top.evidence if e.startswith("anchor:")), "")
                reg.remember_template(
                    flow.id,
                    sender_domain=outcome.sender_domain,
                    shape=top.shape,
                    subject_family=subject_family(str(msg.get("subject") or "")),
                    anchor=anchor,
                )
            reg.record_outcome(
                flow.id,
                "ready",
                reason=verdict.reason,
                masked=outcome.masked,
                sender_domain=outcome.sender_domain,
                decision="autofill",
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        elif flow is not None and not (
            # A refused message must not take away the code an earlier one left for the operator.
            verdict.decision == "refuse" and reg.peek_code(flow.id) is not None
        ):
            # `held` waits for the operator, `refused` is the gate saying no — a flow the
            # refusal closed must not read as "still waiting for a code" in the CLI.
            reg.record_outcome(
                flow.id,
                "held" if verdict.decision == "present" else "refused",
                reason=verdict.reason,
                masked=outcome.masked,
                sender_domain=outcome.sender_domain,
                decision=verdict.decision,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
        return outcome
    finally:
        if owns_registry:
            reg.close()


def scan(
    messages: Iterable[dict[str, Any]],
    *,
    paths: Any,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[OtpOutcome]:
    """Resolve a batch (one watch pass) and sweep expired flows once."""
    moment = now or datetime.now(timezone.utc)
    if not enabled(paths):
        return []
    templates = templates_for(paths)
    results: list[OtpOutcome] = []
    with registry_for(paths) as registry:
        if not dry_run:
            registry.sweep(now=moment.timestamp())
        for msg in messages:
            results.append(
                analyse(msg, paths=paths, now=moment, registry=registry, templates=templates,
                        persist=not dry_run)
            )
    return results


def counts(outcomes: Iterable[OtpOutcome]) -> dict[str, int]:
    out: dict[str, int] = {}
    for outcome in outcomes:
        out[outcome.decision] = out.get(outcome.decision, 0) + 1
    return out


def learn_from_flow(paths: Any, flow_id: str, *, require_filled: bool = True) -> dict[str, Any] | None:
    """Learn the sender's template from a flow whose fill was confirmed.

    Learning happens *after* success, never at extraction time: an extractor false
    positive must not teach the registry to expect it. ``require_filled=False`` is only
    for the explicit ``otp learn`` command, where the operator is the confirmation.
    """
    with registry_for(paths) as registry:
        flow = registry.flow(flow_id)
        pending = registry.learn_pending(flow_id)
    if not pending:
        return None
    if require_filled and (flow is None or flow.status != "filled"):
        return None
    templates = templates_for(paths)
    template = templates.learn_family(
        sender_domain=pending["sender_domain"],
        shape=pending["shape"],
        subject_family=pending["subject_family"],
        anchor=pending.get("anchor", ""),
    )
    templates.save(paths.otp_templates)
    return {
        "sender_domain": template.sender_domain,
        "shape": template.shape,
        "support": template.support,
        "precision": round(template.precision, 3),
        "source": template.source,
        "subject_hint": template.subject_hint,
    }


def list_templates(paths: Any, *, learned_only: bool = False) -> list[dict[str, Any]]:
    """Every known sender template (seeds included unless *learned_only*)."""
    store = templates_for(paths)
    templates = store.learned() if learned_only else list(store.templates.values())
    return [
        {
            "sender_domain": t.sender_domain,
            "shape": t.shape,
            "source": t.source,
            "support": t.support,
            "precision": round(t.precision, 3),
            "subject_hint": t.subject_hint,
            "anchor": t.anchor,
        }
        for t in sorted(templates, key=lambda t: (t.source == "seed", t.sender_domain))
    ]
