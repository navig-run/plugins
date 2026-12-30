"""Standalone entry point — ``navig-domain-audit`` without navig installed."""

from __future__ import annotations

from navig_sdk.cli import run

from navig_domain_audit.commands.audit import domain_audit_app


def main() -> None:
    run(domain_audit_app, "navig-domain-audit")


if __name__ == "__main__":
    main()
