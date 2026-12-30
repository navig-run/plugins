"""The monthly ritual, as an artifact instead of a credit.

AutoClaw's best mechanic is the auto-issued grant on the first login of the month. NAVIG copies the
*trigger* and refuses the *subsidy*: on the first login of a month the operator gets a document about
their own month — what shipped, what ran, what it cost **on their own keys**, what is at risk.

Why a document: it is generated from the operator's local evidence, so no competitor can out-grant
it; it demonstrates the thing Blocks sell (a verified outcome with a receipt); and it costs a render,
not a subsidy.

This module only *composes* a :class:`ReportSpec` from a metrics bundle — it invents nothing. Every
number comes from the bundle, and every numeric block carries the bundle as its evidence, so a
figure the bundle does not contain simply does not appear.
"""

from __future__ import annotations

from typing import Any

from navig_deliverables.spec import Block, DeliverableError, Evidence, ReportSpec

#: Bundle keys this composer understands. Unknown keys are ignored (forward-compatible).
BUNDLE_KEYS = ("month", "operator", "space", "shipped", "counts", "weekly", "spend", "at_risk", "next")


def _month_label(month: str) -> str:
    import datetime as _dt

    try:
        return _dt.datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except ValueError as exc:
        raise DeliverableError(
            f"month must look like 2026-10 (got {month!r})"
        ) from exc


def _evidence(month: str) -> list[Evidence]:
    """The bundle is the source. Not the agent's memory — the file it was handed."""
    return [Evidence(kind="command", ref=f"deliverable recap --month {month}")]


def _count_rows(counts: dict[str, Any]) -> list[list[Any]]:
    """Human labels for the counters that are present, in a deliberate reading order."""
    labels = (
        ("commits", "Commits"),
        ("files_changed", "Files changed"),
        ("sessions", "Agent sessions"),
        ("commands", "Commands run"),
        ("blocks", "Blocks run"),
        ("deliverables", "Documents built"),
        ("incidents", "Incidents recorded"),
        ("self_healed", "Self-healed"),
    )
    rows: list[list[Any]] = []
    for key, label in labels:
        if key in counts and counts[key] is not None:
            rows.append([label, counts[key]])
    return rows


def _spend_rows(spend: dict[str, Any]) -> list[list[Any]]:
    by_provider = spend.get("by_provider") or {}
    rows: list[list[Any]] = [[str(k), float(v)] for k, v in sorted(by_provider.items())]
    if rows:
        rows.append(["Total", round(sum(float(v) for v in by_provider.values()), 2)])
    return rows


def _summary(metrics: dict[str, Any]) -> str:
    """One paragraph, assembled from the numbers the bundle actually has.

    Deliberately additive: no adjective that the data does not support, and no sentence for a
    counter that is missing. This is the difference between a recap and a self-congratulation.
    """
    counts = metrics.get("counts") or {}
    parts: list[str] = []
    sessions = counts.get("sessions")
    commands = counts.get("commands")
    if sessions or commands:
        bits = []
        if sessions:
            bits.append(f"{sessions} agent sessions")
        if commands:
            bits.append(f"{commands} commands")
        parts.append("You ran " + " across ".join(bits) + ".")
    shipped = metrics.get("shipped") or []
    if shipped:
        parts.append(f"{len(shipped)} thing{'s' if len(shipped) != 1 else ''} shipped.")
    spend = metrics.get("spend") or {}
    if spend.get("usd") is not None:
        where = "on your own keys" if spend.get("by_provider") else ""
        parts.append(f"Inference cost ${float(spend['usd']):,.2f} {where}.".replace("  ", " "))
    at_risk = metrics.get("at_risk") or []
    if at_risk:
        parts.append(f"{len(at_risk)} item{'s' if len(at_risk) != 1 else ''} need attention.")
    return " ".join(parts) or "Nothing was recorded for this month."


def build_recap_spec(metrics: dict[str, Any], *, template: str = "navig") -> ReportSpec:
    """Compose the month-in-review spec. Pure: no I/O, no clock, no invention."""
    if not isinstance(metrics, dict):
        raise DeliverableError("the metrics bundle must be a JSON object")
    month = str(metrics.get("month") or "")
    if not month:
        raise DeliverableError("the metrics bundle needs `month` (YYYY-MM)")
    label = _month_label(month)
    evidence = _evidence(month)

    blocks: list[Block] = [
        Block(type="heading", level=1, text="The month in one page"),
        Block(type="paragraph", text=_summary(metrics)),
    ]

    counts = metrics.get("counts") or {}
    if counts:
        blocks.append(Block(type="heading", level=2, text="What ran"))
        blocks.append(
            Block(
                type="table",
                columns=["Measure", "Value"],
                rows=_count_rows(counts),
                caption=f"Recorded in {label}",
                evidence=evidence,
            )
        )

    weekly = metrics.get("weekly") or {}
    if weekly.get("labels") and weekly.get("series"):
        blocks.append(Block(type="heading", level=2, text="Week by week"))
        blocks.append(
            Block(
                type="chart",
                kind="line",
                title=weekly.get("title") or "Weekly activity",
                labels=list(weekly["labels"]),
                series=[
                    {"name": str(s.get("name") or "series"), "values": list(s.get("values") or [])}
                    for s in weekly["series"]
                ],
                evidence=evidence,
            )
        )

    shipped = metrics.get("shipped") or []
    if shipped:
        blocks.append(Block(type="heading", level=2, text="What shipped"))
        blocks.append(
            Block(
                type="bullets",
                items=[
                    f"{item.get('what', '')} — {item['ref']}" if item.get("ref") else str(item.get("what", ""))
                    for item in shipped
                ],
            )
        )

    spend = metrics.get("spend") or {}
    spend_rows = _spend_rows(spend)
    if spend_rows:
        blocks.append(Block(type="heading", level=2, text="What it cost"))
        blocks.append(
            Block(
                type="paragraph",
                text=(
                    "Inference billed to your own provider keys. NAVIG takes no cut and meters "
                    "nothing — this is the number a metered product will not show you."
                ),
            )
        )
        blocks.append(
            Block(
                type="table",
                columns=["Provider", "USD"],
                rows=spend_rows,
                caption="Billing export for the month",
                evidence=evidence,
            )
        )
        tokens_in = spend.get("tokens_in")
        tokens_out = spend.get("tokens_out")
        if tokens_in or tokens_out:
            blocks.append(
                Block(
                    type="callout",
                    tone="info",
                    text=(
                        f"Tokens: {int(tokens_in or 0):,} in / {int(tokens_out or 0):,} out. "
                        "Nothing here expires."
                    ),
                )
            )

    at_risk = metrics.get("at_risk") or []
    if at_risk:
        blocks.append(Block(type="heading", level=2, text="What is at risk"))
        blocks.append(
            Block(
                type="bullets",
                items=[
                    f"{item.get('what', '')} — {item.get('why', '')}".strip(" —")
                    for item in at_risk
                ],
            )
        )

    nxt = metrics.get("next") or []
    if nxt:
        blocks.append(Block(type="heading", level=2, text="Next"))
        blocks.append(Block(type="numbered", items=[str(item) for item in nxt]))

    blocks.append(
        Block(
            type="callout",
            tone="ok",
            text=(
                "Your keys, your data, your number. Nothing in this document depends on a grant, "
                "a campaign, or a login streak."
            ),
        )
    )

    meta = {
        "title": f"Operator Ledger — {label}",
        "subtitle": "What ran, what shipped, and what it cost on your own keys",
        "author": str(metrics.get("operator") or "NAVIG Operator"),
        "date": month,
        "locale": str(metrics.get("locale") or "en"),
    }
    if metrics.get("space"):
        meta["subject"] = str(metrics["space"])

    return ReportSpec(meta=meta, template=template, blocks=blocks)


__all__ = ["BUNDLE_KEYS", "build_recap_spec"]
