"""navig-tasks plugin entry point.

Wires the **Tasks** app into a running NAVIG daemon:

* **Module catalog** — the ``tasks`` ModuleDef (the OS tile + the CLI surface).
  It intentionally replaces the legacy builtin ``tasks`` definition: the
  project-scoped engine is the task board now, and keeping two tiles with the
  same id only produced a toggle that controlled neither.
* **Deck routes** — ``/api/deck/tasks/*`` via ``gateway:register_routes``.
* **Telegram cards** — the ``tsk`` prefix (review + approvals).
* **CLI** — ``navig tasks`` via the ``navig.commands`` entry point.

Nothing here touches the network, the cron store or Telegram at import/boot:
registration stays cheap and a partial install still loads.
"""

from __future__ import annotations

import logging

_log = logging.getLogger(__name__)
_REGISTERED = False


def _tasks_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="tasks",
        label="Tasks",
        description="Project-scoped tasks, automations and a review loop that remembers.",
        kind=ModuleKind.APP,
        category="grow",
        icon="list-checks",
        capability=None,
        surfaces=["os-tile:tasks", "cli:tasks"],
        requires=["gateway"],
        default_enabled=True,
        source="plugin",
        app_category="Life",
        about=[
            "One place per project for the work that repeats: write to three people on "
            "Thursday, answer the mail that arrives, reply to the supplier before it slips, turn "
            "five newsletters into one brief.",
            "Tasks carry a project, a due time and a simple recurrence. Triggers fire on a "
            "schedule or an event; actions do one small thing. Anything outbound — a draft, "
            "an agent run, a webhook, a shell command — stops at an approval card first.",
            "Campaigns group tasks into phases with a goal, token/time/failure budgets, a "
            "checkpoint and a verifier that must exit 0. The review card and the OS tile show "
            "each campaign's phase, progress and the next permitted move.",
            "A headless campaign worker runs one budgeted agent action per pass — claim, run, "
            "checkpoint, receipt — and stays off until automations.campaigns.auto_run is true.",
            "The daily review is the part that remembers for you: everything due, overdue or "
            "about to wake, grouped by project, with Done, Snooze, Delegate and Open on each "
            "task in the Telegram card.",
        ],
        features=[
            "Project-scoped tasks with due times, priority, tags, links and recurrence",
            "Campaigns: phases, budgets, checkpoints, verifier proofs, receipts and resume",
            "A headless campaign worker: one claimed, budgeted agent action per pass (opt-in)",
            "Triggers: cron, email, Telegram, webhook, task-due and newsletter digest",
            "Actions: Telegram card, email draft (never sent), agent run, HTTP, shell",
            "Approval cards for every outbound or destructive action (the opted-in campaign "
            "agent lane is the one deliberate exception)",
            "A daily review card grouped by project with per-task and per-campaign buttons",
            "Newsletter briefs: flash news, links with purpose, action items — saved and carded",
            "A redacted event log and a full JSON deck API",
        ],
    )


def register() -> None:
    """Idempotently register the module, the card prefix and the route hook."""
    global _REGISTERED
    if _REGISTERED:
        return

    try:
        from navig.modules.registry import register_module

        register_module(_tasks_module_def())
    except Exception as exc:  # pragma: no cover — partial/old core
        _log.warning("navig-tasks: module registry unavailable (%s)", exc)

    _register_telegram_cards()

    try:
        from navig.core.hooks import register_hook
    except Exception as exc:  # pragma: no cover
        _log.warning("navig-tasks: hook bus unavailable (%s)", exc)
        return

    register_hook("gateway:register_routes", _register_deck_routes)
    _REGISTERED = True
    _log.info("navig-tasks: module + deck routes registered")


def _register_deck_routes(event) -> None:
    """Mount the Tasks routes on the gateway app (plain def: the hook is sync)."""
    app = (getattr(event, "context", None) or {}).get("app")
    if app is None:
        return
    from navig_tasks import deck_routes

    deck_routes.register(app)
    _log.debug("navig-tasks: routes mounted")


def _register_telegram_cards() -> None:
    """``tsk`` review/approval cards. A core without the framework keeps the CLI."""
    try:
        from navig.telegram.cards import register_card_action
    except ImportError:
        _log.info("navig-tasks: this navig has no card framework — review stays CLI-only")
        return
    from navig_tasks import telegram_cards

    register_card_action(telegram_cards.PREFIX, telegram_cards.handle, module="tasks")


def module_def():
    """Exposed for tests and ``navig tasks status``."""
    return _tasks_module_def()


__all__ = ["module_def", "register"]
