"""``navig email otp`` — one-time codes: open a flow, see what was resolved, fill it.

The flow registry is the contract between a login attempt and the mailbox: `open` mints
an alias on the operator's domain, the watch resolves incoming codes against it, and
`fill` hands the code to the browser (read-back verified, then submitted).

Codes are hot: ``code`` shows them masked, ``--reveal`` prints one and purges it, and
nothing here ever writes a code to a log or the audit table.
"""

from __future__ import annotations

import json as _json
from typing import Annotated, Any

import typer
from rich.table import Table

from navig_sdk import console as ch
from navig_sdk.host import command_name

CMD = command_name("email")

otp_app = typer.Typer(
    help="🔐 One-time codes: flows, aliases, resolved codes, fill — the zero-prompt path.",
    no_args_is_help=True,
)

_SPACE_HELP = "Space name or absolute path (holds mailroom/ and .navig/email/)."


def _paths(space: str):
    from navig_email.space import paths_for

    try:
        return paths_for(space)
    except ValueError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from exc


def _print_json(payload: Any) -> None:
    ch.console.print_json(_json.dumps(payload, default=str))


def _registry(paths):
    from navig_email.otp import service

    return service.registry_for(paths)


@otp_app.command("status")
def cmd_status(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Whether the pipeline is on, and what it has resolved."""
    from navig_email.otp import service

    paths = _paths(space)
    cfg = service.settings(paths)
    with _registry(paths) as registry:
        stats = registry.stats()
        audit = registry.audit(limit=5)
    payload = {"enabled": cfg["enabled"], "alias_domain": cfg["alias_domain"],
               "ttl_min": cfg["ttl_min"], "auto_submit": cfg["auto_submit"],
               "space": str(paths.space_root), **stats, "recent": audit}
    if as_json:
        _print_json(payload)
        return
    state = "[green]● on[/green]" if cfg["enabled"] else "[dim]○ off[/dim]"
    ch.info(f"One-time codes: {state} · aliases nav-<id8>@{cfg['alias_domain']} · window {cfg['ttl_min']} min")
    ch.dim(f"flows {stats['flows']} · active {stats['active']} · codes held {stats['codes_held']}")
    if not cfg["enabled"]:
        ch.dim("enable with: mailroom.otp.enabled: true in the space config")
        return
    for row in audit:
        ch.dim(f"{row['created_at']:.0f} {row['decision']:8} {row['masked'] or '—':10} "
               f"{row['sender_domain'] or '—'} → {row['target_domain'] or '—'}")


@otp_app.command("open")
def cmd_open(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    target: Annotated[str, typer.Argument(help="The site being signed into: URL or registrable domain.")],
    purpose: Annotated[str, typer.Option("--purpose", help="login | signup | reset")] = "login",
    senders: Annotated[str | None, typer.Option(
        "--senders", help="Comma-separated domains the site mails from (default: the target itself).")] = None,
    ttl: Annotated[int | None, typer.Option("--ttl", help="Minutes the flow stays open.")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Mint an alias and open a correlated window for one login/signup."""
    from navig_email.otp.gates import registrable_domain

    paths = _paths(space)
    domain = registrable_domain(target) or target
    expected = [s.strip() for s in (senders or "").split(",") if s.strip()]
    with _registry(paths) as registry:
        flow = registry.open_flow(
            domain,
            purpose=purpose,
            page_url=target if "://" in target else f"https://{target}",
            expected_senders=expected or None,
            ttl_min=ttl,
        )
    payload = {"flow_id": flow.id, "alias": flow.alias, "target_domain": flow.target_domain,
               "purpose": flow.purpose, "expires_at": flow.expires_at.isoformat()}
    if as_json:
        _print_json(payload)
        return
    ch.success(f"Flow opened for {flow.target_domain}", f"alias {flow.alias} · closes {flow.expires_at:%H:%M} UTC")
    ch.dim(f"Use that alias on the signup form; the code will resolve to flow {flow.id[:8]}.")


@otp_app.command("flows")
def cmd_flows(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Open and recent flows, with the code each holds (masked).

    Every flow that still matters is listed: `active` (waiting for a first code), `held`
    (a plausible code the gate would not enter on its own) and `ready` (a code it would).
    A held or refused flow used to be invisible here, which is why a refusal looked
    exactly like nothing having arrived.
    """
    paths = _paths(space)
    with _registry(paths) as registry:
        seen: set[str] = set()
        rows = []
        for flow in [*registry.waiting_flows(), *registry.active_flows()]:
            if flow.id not in seen:
                seen.add(flow.id)
                rows.append(flow)
        codes = {flow.id: registry.peek_masked(flow.id) for flow in rows}
    payload = [{**{"flow_id": f.id, "alias": f.alias, "target_domain": f.target_domain,
                   "status": f.status, "decision": f.decision,
                   "outcome": f.outcome, "expires_at": f.expires_at.isoformat(),
                   "masked_code": codes.get(f.id, ""), "attempts": f.attempts}} for f in rows]
    if as_json:
        _print_json({"flows": payload})
        return
    if not rows:
        ch.info("No open flows.", f"Start one: {CMD} otp open <site> --space <space>")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Flow", no_wrap=True)
    table.add_column("Target", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Code", no_wrap=True)
    table.add_column("Closed", no_wrap=True)
    # The reason is the one free-text column: capped and ellipsised so a long gate
    # verdict cannot squeeze every other column to a single character on a narrow shell.
    table.add_column("Why it waits", max_width=44, overflow="ellipsis")
    for flow in rows:
        colour = {"ready": "green", "held": "yellow", "refused": "red"}.get(flow.status, "dim")
        table.add_row(flow.id[:8], flow.target_domain,
                      f"[{colour}]{flow.status}[/{colour}]",
                      codes.get(flow.id) or "[dim]—[/dim]",
                      f"{flow.expires_at:%H:%M}", flow.outcome or "")
    ch.console.print(table)
    ch.dim(f"Use a held code: {CMD} otp accept <flow> --space <space> · "
           f"discard it: {CMD} otp reject <flow> --space <space>")


@otp_app.command("code")
def cmd_code(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    flow: Annotated[str | None, typer.Argument(help="Flow id (prefix is enough). Default: the newest with a code.")] = None,
    reveal: Annotated[bool, typer.Option("--reveal", help="Print the code itself (it is purged afterwards).")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show the code a flow is holding; --reveal consumes it."""
    paths = _paths(space)
    with _registry(paths) as registry:
        target = _resolve_flow(registry, flow)
        if target is None:
            headline, detail = _nothing_held(registry, flow)
            ch.error(headline, detail)
            raise typer.Exit(1)
        code = registry.take_code(target.id) if reveal else registry.peek_code(target.id)
        if code is None:
            ch.error(f"Flow {target.id[:8]} holds no code yet.")
            raise typer.Exit(1)
        payload = {"flow_id": target.id, "target_domain": target.target_domain,
                   "masked": code.masked, "expires_at": code.expires_at.isoformat(),
                   "revealed": reveal, "value": code.value if reveal else None}
    if as_json:
        _print_json(payload)
        return
    if reveal:
        ch.success(f"Code for {target.target_domain}: {code.value}",
                   "shown once — it has been purged from the store")
    else:
        ch.info(f"Code for {target.target_domain}: {code.masked}",
                f"expires {code.expires_at:%H:%M} UTC · add --reveal to see it")
    ch.dim(f"Fill it automatically: {CMD} otp fill {target.id[:8]} --space {space}")


@otp_app.command("fill")
def cmd_fill(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    flow: Annotated[str | None, typer.Argument(help="Flow id (prefix is enough).")] = None,
    url: Annotated[str | None, typer.Option("--url", help="Open this URL before filling.")] = None,
    submit: Annotated[bool | None, typer.Option(
        "--submit/--no-submit",
        help="Submit after a verified fill (default: only when the gate allows it).")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Type the held code into the page, verify it, submit — the last metre."""
    paths = _paths(space)
    registry = _registry(paths)
    try:
        target = _resolve_flow(registry, flow)
        if target is None:
            headline, detail = _nothing_held(registry, flow)
            ch.error(headline, detail)
            raise typer.Exit(1)
        from navig_email.otp import fill as fill_mod

        if not fill_mod.available():
            ch.error("navig-browser is not installed", "the fill step needs the browser plugin")
            raise typer.Exit(1)
        if url:
            ch.info(f"Opening {url}")
        result = _fill(registry, target.id, url or target.page_url, submit)
        flow_id_for_learning = target.id
    finally:
        try:
            registry.close()
        except Exception:  # noqa: BLE001
            pass
    learned = None
    if result.get("success"):
        from navig_email.otp import service

        learned = service.learn_from_flow(paths, flow_id_for_learning)
    if as_json:
        _print_json({**result, "learned": learned})
        return
    if result.get("success") and not result.get("submitted"):
        ch.success("Code entered, not submitted",
                   f"{result.get('fields')} field(s) · submit the form yourself (or use --submit)")
    elif result.get("success"):
        ch.success("Code entered and accepted", f"{result.get('fields')} field(s)· page moved on")
        if learned:
            ch.dim(f"Template learned: {learned['sender_domain']} → {learned['shape']} "
                   f"(support {learned['support']})")
    else:
        ch.error("The fill was not confirmed", str(result.get("error") or "unknown reason"))
        raise typer.Exit(1)


def _fill(registry: Any, flow_id: str, url: str, submit: bool | None) -> dict[str, Any]:
    """The CLI's entry to the shared fill path (also used by the Telegram card)."""
    from navig_email.otp import fill as fill_mod

    return fill_mod.fill_flow(registry, flow_id, url=url, submit=submit)


@otp_app.command("accept")
def cmd_accept(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    flow: Annotated[str | None, typer.Argument(help="Flow id (prefix is enough).")] = None,
    url: Annotated[str | None, typer.Option("--url", help="Open this URL before filling.")] = None,
    submit: Annotated[bool, typer.Option("--submit/--no-submit", help="Submit after a verified fill.")] = True,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Use a held code: fill it and submit — the terminal twin of the card's “Use it”.

    Deliberately the same path as `otp fill`: a held code and an automatic one reach the
    page through one implementation, so the button the operator presses cannot behave
    differently from the command they test by hand.
    """
    cmd_fill(space, flow, url, submit, as_json)


@otp_app.command("reject")
def cmd_reject(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    flow: Annotated[str | None, typer.Argument(help="Flow id (prefix is enough).")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Discard a flow and the code it holds — the twin of the card's “Ignore”."""
    paths = _paths(space)
    with _registry(paths) as registry:
        target = _resolve_flow(registry, flow)
        if target is None:
            headline, detail = _nothing_held(registry, flow)
            ch.error(headline, detail)
            raise typer.Exit(1)
        registry.record_outcome(
            target.id,
            "dropped",
            reason="rejected from the CLI",
            decision=target.decision or "present",
        )
    payload = {"flow_id": target.id, "status": "dropped"}
    if as_json:
        _print_json(payload)
        return
    ch.success(f"Flow {target.id[:8]} dropped", "the code is left unused — signing in again needs a new flow")


def _nothing_held(registry: Any, flow: str | None) -> tuple[str, str]:
    """Why `otp code` found nothing — a refusal, a hold without a code, or nothing at all."""
    candidates = [*registry.waiting_flows(), *registry.active_flows()]
    wanted = (flow or "").strip().lower()
    seen = [c for c in candidates if not wanted or c.id.startswith(wanted)] if wanted else candidates
    if seen:
        first = seen[0]
        if first.status == "refused":
            return (
                f"Flow {first.id[:8]} was refused.",
                (first.outcome or "the gate would not take it")
                + f" · {CMD} otp reject {first.id[:8]} --space <space> closes it",
            )
        if first.status in ("held", "ready"):
            return (
                f"Flow {first.id[:8]} is {first.status} but holds no code.",
                (first.outcome or "no code has arrived yet")
                + f" · {CMD} otp flows --space <space> shows every flow",
            )
    if wanted:
        return f"No flow matches “{flow}”.", f"{CMD} otp flows --space <space> lists them"
    return (
        "No flow with a code held.",
        f"List them with `{CMD} otp flows --space <space>`",
    )


def _resolve_flow(registry: Any, flow: str | None):
    """A flow by id/prefix, or the newest flow that holds a code (active or waiting)."""

    if flow:
        text = flow.strip().lower()
        for candidate in [*registry.active_flows(), *registry.waiting_flows()]:
            if candidate.id.startswith(text):
                return candidate
        return None
    for candidate in [*registry.active_flows(), *registry.waiting_flows()]:
        if registry.peek_code(candidate.id) is not None:
            return candidate
    return None


def _find_flow(registry: Any, flow: str) -> Any:
    """A flow by id/prefix, active or finished (corpus/learning need history)."""
    text = flow.strip().lower()
    for candidate in [*registry.active_flows(), *registry.recent_flows()]:
        if candidate.id.startswith(text):
            return candidate
    return None


@otp_app.command("templates")
def cmd_templates(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    learned: Annotated[bool, typer.Option("--learned", help="Only templates this install learned.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Sender templates the extractor knows: shipped seeds plus learned ones."""
    from navig_email.otp import service

    paths = _paths(space)
    rows = service.list_templates(paths, learned_only=learned)
    if as_json:
        _print_json({"templates": rows})
        return
    if not rows:
        ch.info("No learned templates yet.", "A successful `otp fill` teaches the sender's template.")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Sender", no_wrap=True)
    table.add_column("Shape", no_wrap=True)
    table.add_column("Source", no_wrap=True)
    table.add_column("Support", no_wrap=True)
    table.add_column("Precision", no_wrap=True)
    table.add_column("Subject family")
    for row in rows[:120]:
        table.add_row(row["sender_domain"], row["shape"], row["source"], str(row["support"]),
                      f"{row['precision']:.2f}", row["subject_hint"] or "[dim]—[/dim]")
    ch.console.print(table)
    ch.dim(f"{len(rows)} templates · learned {sum(1 for r in rows if r['source'] != 'seed')}")


@otp_app.command("learn")
def cmd_learn(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    flow: Annotated[str, typer.Argument(help="Flow id (prefix is enough) whose fill you confirmed.")],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Teach the extractor a sender's template from a confirmed flow (opt-in)."""
    from navig_email.otp import service

    paths = _paths(space)
    with _registry(paths) as registry:
        target = _find_flow(registry, flow)
    if target is None:
        ch.error(f"No flow starts with {flow!r}.")
        raise typer.Exit(1)
    learned = service.learn_from_flow(paths, target.id, require_filled=False)
    if not learned:
        ch.error("That flow has nothing staged to learn.", "A template is staged on an automatic-fill decision.")
        raise typer.Exit(1)
    if as_json:
        _print_json(learned)
        return
    ch.success(f"Learned {learned['sender_domain']} → {learned['shape']}",
               f"support {learned['support']} · {learned['subject_hint'] or 'no subject hint'}")


@otp_app.command("sms")
def cmd_sms(
    to: Annotated[str, typer.Option("--to", help="Destination override, E.164 (default: vault).")] = "",
    test: Annotated[bool, typer.Option("--test", help="Send an obviously fake code to prove the relay.")] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """📱 Relay codes by SMS — status, or one proof send.

    An SMS is what lets the phone fill a code itself: iOS and Android read the code above the
    keyboard. The relay forwards the provider's own code — it never mints one, never extends
    an expiry and never retries a rejected code, so the provider still decides everything.
    """
    from navig_email import sms

    info = sms.describe()
    if json_out:
        payload: dict[str, Any] = {"relay": info}
        if test:
            ok, detail = sms.test(to=to)
            payload["test"] = {"sent": ok, "detail": detail}
        _print_json(payload)
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Setting", no_wrap=True)
    table.add_column("Value")
    table.add_row("Account", info["account"] or "[dim]○ —[/dim]")
    table.add_row("Messaging service", info["messaging_service"] or "[dim]○ —[/dim]")
    table.add_row("Sender", info["sender"] or "[dim]○ the number pool's default[/dim]")
    table.add_row("Phone", info["to"] or "[dim]○ —[/dim]")
    table.add_row(
        "Relay",
        "[green]● ready[/green]"
        if info["configured"]
        else "[red]✗ missing " + ", ".join(info["missing"]) + "[/red]",
    )
    ch.console.print(table)
    if test:
        ok, detail = sms.test(to=to)
        message = f"SMS sent — {detail}" if ok else f"SMS failed — {detail}"
        (ch.success if ok else ch.error)(message)
    elif not info["configured"]:
        ch.info("Fill the missing vault entries, then `--test` to prove the relay.")
    else:
        ch.info(
            "Send a proof text with --test; every code the pipeline would fill is relayed "
            "automatically (a merely plausible number stays in the card)."
        )


corpus_app = typer.Typer(
    help="📼 Phase 0: harvest a labeled corpus from the mailbox and score the extractor against it.",
    no_args_is_help=True,
)
otp_app.add_typer(corpus_app, name="corpus")


def _connector():
    from navig_email import account

    try:
        return account.run(account.connector())
    except account.NotConnected as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc


@corpus_app.command("harvest")
def cmd_corpus_harvest(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    window: Annotated[str, typer.Option("--window", help="Gmail age window, e.g. 2y.")] = "2y",
    limit: Annotated[int, typer.Option("--limit", help="Max messages per query.")] = 60,
    negatives: Annotated[bool, typer.Option("--negatives/--no-negatives",
                                            help="Also harvest order/invoice/promo mail.")] = True,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Fetch real OTP and non-OTP mail into the corpus (IMAP, bodies stay local)."""
    from navig_email import account
    from navig_email.otp import corpus

    paths = _paths(space)
    connector = _connector()
    stats = account.run(
        corpus.harvest(
            connector,
            paths.otp_corpus_dir,
            account=account.connected_email(),
            window=window,
            limit=limit,
            include_negatives=negatives,
        )
    )
    if as_json:
        _print_json(stats)
        return
    ch.success(f"Harvested {stats['new_messages']} message(s)", f"{stats['total_messages']} in the corpus")
    ch.dim(f"Next: {CMD} otp corpus review --space {space}")


@corpus_app.command("review")
def cmd_corpus_review(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    limit: Annotated[int, typer.Option("--limit")] = 25,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Unlabeled messages, with what the extractor currently thinks (masked)."""
    from navig_email.otp import corpus

    paths = _paths(space)
    rows = corpus.pending(paths.otp_corpus_dir)
    if as_json:
        _print_json({"pending": rows[:limit], "total": len(rows)})
        return
    if not rows:
        ch.info("Nothing pending.", "Run `corpus harvest`, or everything is already labeled.")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Sender", no_wrap=True)
    table.add_column("Extractor", no_wrap=True)
    table.add_column("Code", no_wrap=True)
    table.add_column("Subject")
    for row in rows[:limit]:
        table.add_row(row["id"][:12], row["sender"] or "—", row["decision"],
                      row["masked"] or "—", row["subject"])
    ch.console.print(table)
    ch.dim(f"{len(rows)} unlabeled · label one: {CMD} otp corpus label <id> --auth --code 483920 "
           f"--space {space}")


@corpus_app.command("label")
def cmd_corpus_label(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    message_id: Annotated[str, typer.Argument(help="Harvested message id (prefix is enough).")],
    auth: Annotated[bool, typer.Option("--auth/--not-auth", help="Is it an authentication mail?")] = False,
    code: Annotated[list[str] | None, typer.Option("--code", help="The real code (repeatable). Hashed, never stored.")] = None,
    language: Annotated[str, typer.Option("--language")] = "",
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Record ground truth for one message (codes are stored as hashes only)."""
    from navig_email.otp import corpus

    paths = _paths(space)
    raw = corpus.load_raw(paths.otp_corpus_dir)
    matches = [key for key in raw if key.startswith(message_id)]
    if len(matches) != 1:
        ch.error(f"{len(matches)} corpus message(s) start with {message_id!r}.")
        raise typer.Exit(1)
    row = corpus.label(paths.otp_corpus_dir, matches[0], is_auth=auth, codes=code or [], language=language)
    if as_json:
        _print_json(row)
        return
    ch.success(f"Labeled {matches[0][:12]}", "auth" if row["is_auth"] else "not auth")
    if auth and not row["codes"]:
        ch.warning("No --code given: this positive cannot be scored as a hit.")


@corpus_app.command("score")
def cmd_corpus_score(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    precision: Annotated[float, typer.Option("--precision")] = 0.95,
    recall: Annotated[float, typer.Option("--recall")] = 0.80,
    specificity: Annotated[float, typer.Option("--specificity")] = 0.99,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Score the extractor against the labels; exits 1 when the Phase 0 bar is missed."""
    from navig_email.otp import corpus, service

    paths = _paths(space)
    report = corpus.score(
        paths.otp_corpus_dir,
        templates=service.templates_for(paths),
        precision_at=precision,
        recall_at=recall,
        specificity_at=specificity,
    )
    if as_json:
        _print_json(report.to_public())
    else:
        overall = report.overall
        ch.info(f"precision {overall.precision:.1%} · recall {overall.recall:.1%} · "
                f"specificity {overall.specificity:.1%}",
                f"{overall.positives} positive / {overall.negatives} negative · "
                f"{report.unlabeled} unlabeled")
        table = Table(box=None, show_header=True, padding=(0, 2))
        for column in ("Sender", "P", "R", "Spec", "TP", "FP", "FN"):
            table.add_column(column, no_wrap=True)
        for sender, bucket in sorted(report.by_sender.items()):
            table.add_row(sender, f"{bucket.precision:.0%}", f"{bucket.recall:.0%}",
                          f"{bucket.specificity:.0%}", str(bucket.true_positive),
                          str(bucket.false_positive), str(bucket.false_negative))
        if report.by_sender:
            ch.console.print(table)
        for reason in report.reasons:
            ch.warning(reason)
        for miss in report.misses[:10]:
            ch.dim(f"miss {miss['id'][:10]} {miss['sender']}: {miss['subject']} ({miss['decision']})")
        if report.passed:
            ch.success("Phase 0 bar met — precision/recall/specificity all above threshold.")
        else:
            ch.error("Phase 0 bar not met", "do not trust automatic fill on this coverage yet")
    if not report.passed:
        raise typer.Exit(1)


@corpus_app.command("stats")
def cmd_corpus_stats(
    space: Annotated[str, typer.Option("--space", help=_SPACE_HELP)],
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """How big the corpus is and how much of it is labeled."""
    from navig_email.otp import corpus

    paths = _paths(space)
    stats = corpus.corpus_stats(paths.otp_corpus_dir)
    if as_json:
        _print_json(stats)
        return
    ch.info(f"{stats['messages']} message(s) harvested from {stats['account'] or 'the mailbox'}",
            f"{stats['labeled']} labeled · {stats['unlabeled']} pending · "
            f"{stats['positives']} positive / {stats['negatives']} negative")


__all__ = ["otp_app"]

