"""navig-deliverables plugin entry point.

* **CLI** — ``deliverable`` registers via the ``navig.commands`` entry-point group.
* **Module catalog** — a FREE, toggleable ``deliverables`` ModuleDef, so the capability has a
  gate and an OS tile (the routes arrive in M5; this plan ships the operator half).

No deck routes yet: M5 adds ``/api/deck/deliverables/*``. Registering a module before its
surface exists would put a dead tile in the OS.
"""

from __future__ import annotations

import logging

from navig_deliverables._sdk import command_name

CMD = command_name("deliverable", "navig-deliverable")

_log = logging.getLogger(__name__)
_REGISTERED = False


def _deliverables_module_def():
    from navig.modules.registry import ModuleDef, ModuleKind

    return ModuleDef(
        id="deliverables",
        label="Deliverables",
        description=(
            "Turn what the operator already knows into a document, spreadsheet or deck that "
            "opens cleanly in Word, Excel or PowerPoint."
        ),
        kind=ModuleKind.APP,
        category="create",
        icon="file-text",
        capability=None,  # free
        surfaces=["cli:deliverable"],
        requires=[],
        app_category="Create",
        about=[
            "One spec, three emitters: the memo, the sheet and the deck cannot disagree, "
            "because they read the same ReportSpec.",
            "Every figure block carries its source, or it is marked unverified in the footer.",
        ],
        features=[
            f"Build from one JSON spec ({CMD} build spec.json -o report.docx)",
            "Brand templates: colours, fonts and page geometry in tokens.json, never in code",
            "Evidence rule: --strict refuses figures with no cited source",
            "DOCX (M1), XLSX with native editable charts (M2), PPTX (M3)",
        ],
        default_enabled=True,
        source="plugin",
    )


def register() -> None:
    """Register the free ``deliverables`` module (idempotent)."""
    global _REGISTERED
    if _REGISTERED:
        return
    try:
        from navig.modules.registry import register_module

        register_module(_deliverables_module_def())
    except Exception as exc:  # noqa: BLE001 — never break boot on a catalog hiccup
        _log.debug("deliverables module registration skipped: %s", exc)
        return
    _REGISTERED = True
