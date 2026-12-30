"""Action executors and the approval gate.

The default posture is: **nothing outbound or destructive happens because a
trigger fired.** ``email_draft``, ``agent_run``, ``http`` and ``shell`` create a
pending approval with the exact action snapshot and context; the card's
Approve button, or ``navig tasks approve <id>``, executes that snapshot.
``notify_telegram`` is the one safe kind because its only recipient is the
operator and it writes no external state.

Shell is extra careful: the command must match ``automations.shell.allowlist``
exactly, it runs as argv (never through a shell), and it stays a dry run until
the operator turns ``automations.shell.dry_run`` off.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import shlex
import sys
import urllib.parse
import urllib.request
import uuid
from typing import Any

from . import config as C
from .redact import redact_mapping
from .store import TasksStore
from .timeutil import day_key, iso, utcnow

#: Kinds that may execute as soon as their trigger fires.
SAFE_KINDS = frozenset({"notify_telegram"})

#: Kinds the approval gate always parks, whatever their config says.
APPROVAL_KINDS = frozenset({"email_draft", "agent_run", "http", "shell"})

DEFAULT_TIMEOUT = 60
HTTP_TIMEOUT = 20
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})


class ActionError(RuntimeError):
    """An action refused or failed; recorded in the event log, never hidden."""


# ── approval model ──────────────────────────────────────────────────────────


def requires_approval(action: dict[str, Any]) -> bool:
    """True unless the kind is explicitly safe. Conservative by construction."""
    kind = str(action.get("kind") or "")
    if kind in APPROVAL_KINDS:
        return True
    if kind in SAFE_KINDS:
        node = action.get("config") or {}
        return bool(node.get("requires_approval"))
    return True


def create_approval(
    store: TasksStore,
    action: dict[str, Any],
    trigger: dict[str, Any],
    context: dict[str, Any],
    *,
    now: Any = None,
) -> dict[str, Any]:
    """Park one action with a snapshot — editing the action later cannot change it."""
    moment = now or utcnow()
    approval = {"id": f"ap-{uuid.uuid4().hex[:8]}"}
    approval.update(
        project_id=trigger["project_id"],
        action_id=action["id"],
        trigger_id=trigger["id"],
        task_id=context.get("task") or None,
        kind=str(action.get("kind") or ""),
        payload={
            "action": dict(action),
            "trigger": {"id": trigger["id"], "kind": trigger["kind"]},
            "context": dict(context),
            "snapshot_at": iso(moment),
        },
        status="pending",
        created_at=iso(moment),
        decided_at=None,
        executed_at=None,
        result={},
        error=None,
    )
    store.save_approval(approval)
    store.add_event(
        "approval.created",
        "pending",
        {"kind": approval["kind"], "approval": approval["id"]},
        project_id=approval["project_id"],
        trigger_id=approval["trigger_id"],
        task_id=approval["task_id"],
        at=iso(moment),
    )
    return approval


async def send_approval_card(
    approval: dict[str, Any],
    *,
    sender: Any = None,
    chat: str | int | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from . import telegram_cards

    return await telegram_cards.send_approval(
        approval, sender=sender, chat=chat, config=config
    )


async def approve(
    store: TasksStore,
    reference: str,
    *,
    now: Any = None,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
) -> dict[str, Any]:
    """Approve and execute an approval snapshot. Idempotent: a second call is a read."""
    moment = now or utcnow()
    approval = store.find_approval(reference)
    if approval is None:
        raise ActionError(f"no approval matches {reference!r}")
    if approval["status"] in ("executed", "approved"):
        return approval
    if approval["status"] == "rejected":
        raise ActionError(f"approval {approval['id']} was rejected; create a new run")
    approval.update(status="approved", decided_at=iso(moment))
    store.save_approval(approval)
    store.add_event(
        "approval.approved",
        "ok",
        {"kind": approval["kind"]},
        project_id=approval["project_id"],
        trigger_id=approval["trigger_id"],
        task_id=approval["task_id"],
        at=iso(moment),
    )
    payload = approval.get("payload") or {}
    action = payload.get("action") or {}
    context = payload.get("context") or {}
    result = await execute_action(
        action,
        context,
        store=store,
        now=moment,
        config=config,
        sender=sender,
        chat=chat,
        agent_runner=agent_runner,
        shell_runner=shell_runner,
        http_client=http_client,
        email_drafter=email_drafter,
    )
    approval.update(
        status="executed" if result.get("ok") else "failed",
        executed_at=iso(moment),
        result=redact_mapping(result),
        error=None if result.get("ok") else str(result.get("detail") or "action failed"),
    )
    store.save_approval(approval)
    store.add_event(
        "approval.executed" if result.get("ok") else "approval.failed",
        "ok" if result.get("ok") else "failed",
        {"kind": approval["kind"], "result": result},
        project_id=approval["project_id"],
        trigger_id=approval["trigger_id"],
        task_id=approval["task_id"],
        at=iso(moment),
    )
    store.add_event(
        "action.result",
        "ok" if result.get("ok") else "failed",
        {"action": approval["kind"], "result": result, "approved": True},
        project_id=approval["project_id"],
        trigger_id=approval["trigger_id"],
        task_id=approval["task_id"],
        at=iso(moment),
    )
    return approval


def reject(
    store: TasksStore,
    reference: str,
    *,
    reason: str = "",
    now: Any = None,
) -> dict[str, Any]:
    moment = now or utcnow()
    approval = store.find_approval(reference)
    if approval is None:
        raise ActionError(f"no approval matches {reference!r}")
    if approval["status"] in ("executed", "approved"):
        raise ActionError(f"approval {approval['id']} was already approved")
    approval.update(status="rejected", decided_at=iso(moment), error=reason or None)
    store.save_approval(approval)
    store.add_event(
        "approval.rejected",
        "ok",
        {"kind": approval["kind"], "reason": reason},
        project_id=approval["project_id"],
        trigger_id=approval["trigger_id"],
        task_id=approval["task_id"],
        at=iso(moment),
    )
    return approval


# ── dispatch ────────────────────────────────────────────────────────────────


async def execute_action(
    action: dict[str, Any],
    context: dict[str, Any],
    *,
    store: TasksStore,
    now: Any = None,
    config: dict[str, Any] | None = None,
    sender: Any = None,
    chat: str | int | None = None,
    agent_runner: Any = None,
    shell_runner: Any = None,
    http_client: Any = None,
    email_drafter: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute one action; every failure is returned, never raised into the tick."""
    moment = now or utcnow()
    kind = str(action.get("kind") or "")
    node = dict(action.get("config") or {})
    try:
        if kind == "notify_telegram":
            return await _notify(node, context, config=config, sender=sender, chat=chat,
                                 dry_run=dry_run)
        if kind == "email_draft":
            return await _email_draft(node, context, store=store, action=action, now=moment,
                                      config=config, drafter=email_drafter, dry_run=dry_run)
        if kind == "agent_run":
            return await _agent_run_gated(
                node,
                context,
                store=store,
                moment=moment,
                config=config,
                runner=agent_runner,
                dry_run=dry_run,
            )
        if kind == "http":
            return await _http(node, context, client=http_client, dry_run=dry_run)
        if kind == "shell":
            return await _shell(node, context, config=config, runner=shell_runner,
                                dry_run=dry_run)
        return {"ok": False, "status": "unknown_kind", "detail": f"unknown action kind {kind!r}"}
    except Exception as exc:  # noqa: BLE001 — one action must not kill the trigger
        return {"ok": False, "status": "failed", "detail": f"{type(exc).__name__}: {exc}"}


# ── templates ───────────────────────────────────────────────────────────────


def render_template(template: str, context: dict[str, Any]) -> str:
    """``{project}`` / ``{task_title}`` substitution; unknown keys stay empty, never raise."""
    text = str(template or "")
    if not text:
        return ""

    class _Empty(dict):
        def __missing__(self, key: str) -> str:
            return ""

    try:
        return text.format_map(_Empty(context))
    except (ValueError, IndexError, KeyError):
        return text


# ── notify_telegram ────────────────────────────────────────────────────────


async def _notify(
    node: dict[str, Any],
    context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    sender: Any,
    chat: str | int | None,
    dry_run: bool,
) -> dict[str, Any]:
    from . import telegram_cards

    title = render_template(
        node.get("title") or "NAVIG · {project_title}", context
    ).strip() or "NAVIG"
    body = render_template(
        node.get("body") or node.get("message") or "{task_title}", context
    ).strip()
    if dry_run:
        return {"ok": True, "status": "dry_run", "detail": f"{title}\n\n{body}"}
    receipt = await telegram_cards.send_notice(
        title, body, sender=sender, chat=chat, config=config
    )
    filed = bool(receipt.get("filed"))  # the owner turned Telegram off: not a failure
    return {
        "ok": bool(receipt.get("sent")) or filed,
        "status": "sent" if receipt.get("sent") else "filed" if filed else "unavailable",
        "detail": receipt.get("error")
        or receipt.get("reason")
        or f"card sent to {receipt.get('chat')}",
        "message_id": receipt.get("message_id"),
    }


# ── email_draft (never sends) ──────────────────────────────────────────────


def _draft_fields(node: dict[str, Any], context: dict[str, Any]) -> dict[str, str]:
    return {
        "account": render_template(str(node.get("account") or ""), context).strip(),
        "to": render_template(str(node.get("to") or ""), context).strip(),
        "cc": render_template(str(node.get("cc") or ""), context).strip(),
        "subject": render_template(str(node.get("subject") or ""), context).strip(),
        "body": render_template(
            str(node.get("body") or "Draft for {project_title}: {task_title}"), context
        ).strip(),
        "thread_id": render_template(str(node.get("thread_id") or ""), context).strip(),
        "from_addr": render_template(str(node.get("from_addr") or ""), context).strip(),
        "provider": str(node.get("provider") or "gmail").strip() or "gmail",
    }


async def _email_draft(
    node: dict[str, Any],
    context: dict[str, Any],
    *,
    store: TasksStore,
    action: dict[str, Any],
    now: Any,
    config: dict[str, Any] | None,
    drafter: Any,
    dry_run: bool,
) -> dict[str, Any]:
    fields = _draft_fields(node, context)
    if dry_run:
        return {"ok": True, "status": "dry_run", "detail": json.dumps(fields, ensure_ascii=False)}
    if not fields["to"] or not fields["body"]:
        return {
            "ok": False,
            "status": "invalid",
            "detail": "an email_draft action needs config.to and config.body",
        }
    if drafter is not None:
        result = drafter({**fields, "action": action["id"]})
        result = await result if inspect.isawaitable(result) else result
        return _normalise_external(result, "drafted")
    try:
        from navig_email import outbox

        job = await asyncio.to_thread(
            outbox.create,
            account=fields["account"] or fields["to"],
            to=fields["to"],
            cc=fields["cc"],
            subject=fields["subject"],
            body=fields["body"],
            from_addr=fields["from_addr"],
            thread_id=fields["thread_id"],
            origin="tasks",
            policy_id=f"tasks:{action['id']}",
            provider=fields["provider"],
        )
        return {
            "ok": True,
            "status": "drafted",
            "detail": f"navig-email draft {job.get('job_id')} — never sent",
            "job_id": job.get("job_id"),
            "transport": "navig-email",
        }
    except ImportError:
        pass  # standalone/partial install: a local .eml is still a draft
    except Exception as exc:  # noqa: BLE001 — fall back with the reason attached
        fallback = _write_eml(fields, context, action=action, now=now)
        fallback["detail"] = f"{fallback.get('detail')} (navig-email: {exc})"
        return fallback
    return _write_eml(fields, context, action=action, now=now)


def _write_eml(
    fields: dict[str, str], context: dict[str, Any], *, action: dict[str, Any], now: Any
) -> dict[str, Any]:
    from navig.platform import paths

    project = C.slugify(str(context.get("project") or "project"))
    root = paths.data_dir() / "tasks" / "projects" / project / "drafts"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{day_key(now)}-{action['id']}.eml"
    headers = [
        f"To: {fields['to']}",
        f"Subject: {fields['subject'] or '(no subject)'}",
        "X-NAVIG-Draft: true",
        "X-NAVIG-Sent: false",
    ]
    if fields["cc"]:
        headers.append(f"Cc: {fields['cc']}")
    text = "\n".join(headers) + "\n\n" + fields["body"] + "\n"
    path.write_text(text, encoding="utf-8")
    return {
        "ok": True,
        "status": "drafted",
        "detail": f"draft saved to {path} — never sent",
        "path": str(path),
        "transport": "local-eml",
    }


def _normalise_external(result: Any, fallback_status: str) -> dict[str, Any]:
    if isinstance(result, dict):
        out = dict(result)
        out.setdefault("ok", bool(out.get("status") not in ("failed", "error")))
        out.setdefault("status", fallback_status)
        out.setdefault("detail", "")
        return out
    return {"ok": True, "status": fallback_status, "detail": str(result or "")}


# ── agent_run ───────────────────────────────────────────────────────────────


async def _agent_run(
    node: dict[str, Any],
    context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    runner: Any,
    dry_run: bool,
) -> dict[str, Any]:
    prompt = render_template(
        str(node.get("prompt") or node.get("task") or "{task_title}"), context
    ).strip()
    if not prompt:
        return {"ok": False, "status": "invalid", "detail": "agent_run needs config.prompt"}
    agent_id = str(node.get("agent") or C.agent_default(config)).strip()
    timeout = _int(node.get("timeout"), DEFAULT_TIMEOUT, 5, 3600)
    plan = {"agent_id": agent_id, "prompt": prompt, "timeout": timeout}
    if dry_run:
        return {"ok": True, "status": "dry_run", "detail": json.dumps(plan, ensure_ascii=False)}
    if runner is not None:
        result = runner(plan)
        result = await result if inspect.isawaitable(result) else result
        return _normalise_external(result, "agent_ran")
    argv = [
        sys.executable,
        "-m",
        "navig",
        "agent",
        "run",
        agent_id,
        "--task",
        prompt,
        "--json",
        "--timeout",
        str(timeout),
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout + 15)
    except asyncio.TimeoutError:
        proc.kill()
        return {"ok": False, "status": "timeout", "detail": f"agent run exceeded {timeout}s"}
    output = (stdout or b"").decode("utf-8", "replace").strip()
    error = (stderr or b"").decode("utf-8", "replace").strip()
    return {
        "ok": proc.returncode == 0,
        "status": "agent_ran" if proc.returncode == 0 else "failed",
        "detail": (output or error or f"exit {proc.returncode}")[-2000:],
        "agent": agent_id,
        "exit_code": proc.returncode,
    }


async def _agent_run_gated(
    node: dict[str, Any],
    context: dict[str, Any],
    *,
    store: TasksStore,
    moment: Any,
    config: dict[str, Any] | None,
    runner: Any,
    dry_run: bool,
) -> dict[str, Any]:
    """Run an agent, but never past the campaign's token/time/failure budget.

    The refusal happens before the process is spawned and checkpoints the
    campaign first, so the journal records why the work stopped.
    """
    from . import campaign as CAM

    raw_campaign = context.get("campaign_id")
    if not raw_campaign:
        campaign_value = context.get("campaign")
        if isinstance(campaign_value, dict):
            raw_campaign = campaign_value.get("id")
        elif isinstance(campaign_value, str):
            raw_campaign = campaign_value
    if not raw_campaign and context.get("task"):
        task_row = store.find_task(str(context["task"]))
        if task_row is not None:
            raw_campaign = task_row.get("campaign_id")
    campaign_id = str(raw_campaign or "").strip() or None
    refusal = CAM.enforce_agent_budget(
        store, campaign_id, action="agent_run", now=moment
    )
    if refusal is not None:
        store.add_event(
            "action.budget_blocked",
            "blocked",
            {
                "campaign": refusal["campaign"]["id"],
                "reason": refusal["blocker"],
                "task": context.get("task"),
            },
            project_id=context.get("project") or None,
            task_id=context.get("task") or None,
            campaign_id=refusal["campaign"]["id"],
            at=iso(moment),
        )
        return {
            "ok": False,
            "status": "blocked",
            "detail": refusal["detail"],
            "blocker": refusal["blocker"],
            "campaign": refusal["campaign"]["id"],
            "checkpoint": refusal["campaign"].get("checkpoint"),
        }
    result = await _agent_run(node, context, config=config, runner=runner, dry_run=dry_run)
    if not dry_run and campaign_id:
        CAM.record_usage(
            store,
            campaign_id,
            tokens=_tokens_used(result),
            failure=not bool(result.get("ok")),
            now=moment,
        )
    return result


def _tokens_used(result: dict[str, Any]) -> int:
    """Best-effort token accounting from an injected runner or the CLI JSON."""
    for key in ("tokens", "total_tokens", "tokens_used"):
        try:
            value = int(result.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value:
            return value
    usage = result.get("usage")
    if isinstance(usage, dict):
        try:
            return int(usage.get("total_tokens") or usage.get("tokens") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


#: Public name for the accounting helper — the campaign worker journals the same
#: number the gated runner deducted from the budget.
tokens_used = _tokens_used


# ── http ────────────────────────────────────────────────────────────────────


async def _http(
    node: dict[str, Any],
    context: dict[str, Any],
    *,
    client: Any,
    dry_run: bool,
) -> dict[str, Any]:
    method = str(node.get("method") or "POST").strip().upper()
    if method not in _HTTP_METHODS:
        return {"ok": False, "status": "invalid", "detail": f"unsupported method {method!r}"}
    url = render_template(str(node.get("url") or ""), context).strip()
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "status": "invalid", "detail": f"not an http(s) URL: {url!r}"}
    body = node.get("body")
    if isinstance(body, (dict, list)):
        body = json.loads(render_template(json.dumps(body), context))
    elif body is not None:
        body = render_template(str(body), context)
    headers = {
        str(key): render_template(str(value), context)
        for key, value in dict(node.get("headers") or {}).items()
    }
    timeout = _int(node.get("timeout"), HTTP_TIMEOUT, 1, 120)
    plan = {"method": method, "url": url, "body": body, "headers": headers}
    if dry_run:
        return {"ok": True, "status": "dry_run", "detail": json.dumps(plan, ensure_ascii=False)}
    if client is not None:
        result = client(method, url, body, headers, timeout)
        result = await result if inspect.isawaitable(result) else result
        if isinstance(result, dict):
            status = int(result.get("status") or result.get("status_code") or 0)
            return {
                "ok": bool(result.get("ok", 200 <= status < 400)),
                "status": "http_ok" if 200 <= status < 400 else "http_error",
                "detail": f"{method} {url} → {status}",
                "http_status": status,
                "body": str(result.get("body") or "")[:1000],
            }
        return {"ok": True, "status": "http_ok", "detail": str(result or "")}
    return await asyncio.to_thread(_urllib_call, method, url, body, headers, timeout)


def _urllib_call(
    method: str, url: str, body: Any, headers: dict[str, str], timeout: int
) -> dict[str, Any]:
    data = None
    if body is not None and method not in ("GET", "DELETE"):
        data = (
            body.encode("utf-8")
            if isinstance(body, str)
            else json.dumps(body, ensure_ascii=False).encode("utf-8")
        )
        headers = {"Content-Type": "application/json", **headers}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        text = response.read(4000).decode("utf-8", "replace")
        status = int(getattr(response, "status", 0) or 0)
    return {
        "ok": 200 <= status < 400,
        "status": "http_ok" if 200 <= status < 400 else "http_error",
        "detail": f"{method} {url} → {status}",
        "http_status": status,
        "body": text,
    }


# ── shell (allowlist + dry run) ─────────────────────────────────────────────


async def _shell(
    node: dict[str, Any],
    context: dict[str, Any],
    *,
    config: dict[str, Any] | None,
    runner: Any,
    dry_run: bool,
) -> dict[str, Any]:
    command = render_template(str(node.get("command") or ""), context).strip()
    if not command:
        return {"ok": False, "status": "invalid", "detail": "shell needs config.command"}
    policy = C.shell(config)
    if command not in policy["allowlist"]:
        return {
            "ok": False,
            "status": "blocked",
            "detail": (
                f"command is not in automations.shell.allowlist: {command!r} — "
                "add it there deliberately, then approve a new run"
            ),
        }
    dry = bool(dry_run or policy["dry_run"] or node.get("dry_run", False))
    plan = {"command": command, "dry_run": dry}
    if dry:
        return {
            "ok": True,
            "status": "dry_run",
            "detail": f"would run (allowlisted): {command}",
            "command": command,
        }
    if runner is not None:
        result = runner(plan)
        result = await result if inspect.isawaitable(result) else result
        return _normalise_external(result, "ran")
    try:
        from navig.scheduler.cron_service import split_exec_command

        argv = split_exec_command(command)
    except Exception:  # noqa: BLE001 — standalone: fall back to POSIX splitting
        argv = shlex.split(command)
    if not argv:
        return {"ok": False, "status": "invalid", "detail": "empty command"}
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=DEFAULT_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return {"ok": False, "status": "timeout", "detail": f"command exceeded {DEFAULT_TIMEOUT}s"}
    output = (stdout or b"").decode("utf-8", "replace").strip()
    error = (stderr or b"").decode("utf-8", "replace").strip()
    return {
        "ok": proc.returncode == 0,
        "status": "ran" if proc.returncode == 0 else "failed",
        "detail": (output or error or f"exit {proc.returncode}")[-2000:],
        "command": command,
        "exit_code": proc.returncode,
    }


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


# ── deck/CLI projection ─────────────────────────────────────────────────────


def public_approval(approval: dict[str, Any]) -> dict[str, Any]:
    """The approval without its raw snapshot — safe for the deck and CLI tables."""
    out = {key: value for key, value in approval.items() if key != "payload"}
    payload = approval.get("payload") or {}
    action = payload.get("action") or {}
    out["summary"] = _approval_summary(action, payload.get("context") or {})
    out["config_preview"] = redact_mapping(action.get("config") or {})
    return out


def _approval_summary(action: dict[str, Any], context: dict[str, Any]) -> str:
    node = action.get("config") or {}
    project = str(context.get("project_title") or context.get("project") or "")
    if action.get("kind") == "shell":
        return f"{project}: run {node.get('command', '')}"
    if action.get("kind") == "http":
        return f"{project}: {node.get('method', 'POST')} {node.get('url', '')}"
    if action.get("kind") == "email_draft":
        return f"{project}: draft to {node.get('to', '')}"
    if action.get("kind") == "agent_run":
        return f"{project}: agent {node.get('agent', '')}"
    return f"{project}: {action.get('kind', '')}"


__all__ = [
    "ActionError",
    "APPROVAL_KINDS",
    "SAFE_KINDS",
    "approve",
    "create_approval",
    "execute_action",
    "public_approval",
    "reject",
    "render_template",
    "requires_approval",
    "send_approval_card",
    "tokens_used",
]
