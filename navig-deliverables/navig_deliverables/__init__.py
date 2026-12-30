"""navig-deliverables — one typed spec, three emitters.

The operator's final mile. NAVIG already reads everything (recall, chats, cabinet paperwork,
inboxes, space files); this plugin turns what it found into a file that opens cleanly in Word,
Excel or PowerPoint instead of a wall of chat text.

    ReportSpec (spec.py)
        ├── render/docx.py   python-docx
        ├── render/pptx.py   python-pptx (+ native charts)
        └── render/xlsx.py   M2, not built yet

Nothing here imports an optional engine at module import time: a bare install still renders
`navig deliverable doctor` and `navig deliverable validate`, and names what is missing.
"""

from __future__ import annotations

from navig_deliverables.spec import Block, DeliverableError, Evidence, ReportSpec
from navig_deliverables.tokens import Tokens, list_templates, load_tokens

__version__ = "0.1.1"

__all__ = [
    "Block",
    "DeliverableError",
    "Evidence",
    "ReportSpec",
    "Tokens",
    "list_templates",
    "load_tokens",
    "__version__",
]
