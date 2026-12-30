"""One-time-code resolution from email — extraction, correlation, gates.

Import surface:

* :func:`navig_email.otp.service.analyse` — one message → one decision
* :func:`navig_email.otp.extractor.extract` — one message → ranked candidates
* :class:`navig_email.flowreg.FlowRegistry` — which attempt a code belongs to
* :func:`navig_email.otp.gates.evaluate` — the zero-prompt safety floor
"""

from __future__ import annotations

from .extractor import Candidate, Extraction, extract
from .fingerprints import Template, TemplateStore
from .gates import GateVerdict, evaluate, lookalike, registrable_domain
from .regexes import mask_code
from .service import (
    OtpOutcome,
    analyse,
    counts,
    enabled,
    learn_from_flow,
    list_templates,
    settings,
)

__all__ = [
    "Candidate",
    "Extraction",
    "extract",
    "Template",
    "TemplateStore",
    "GateVerdict",
    "evaluate",
    "lookalike",
    "registrable_domain",
    "mask_code",
    "OtpOutcome",
    "analyse",
    "counts",
    "enabled",
    "learn_from_flow",
    "list_templates",
    "settings",
]
