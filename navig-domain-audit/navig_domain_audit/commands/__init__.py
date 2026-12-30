"""Command surface for the domain-audit plugin."""

from __future__ import annotations

__all__ = ["domain_audit_app"]


def __getattr__(name: str):
    if name == "domain_audit_app":
        from .audit import domain_audit_app as app

        return app
    raise AttributeError(name)
