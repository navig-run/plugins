"""Compat shim -- this module now lives in ``navig_media_core.media.video_edit`` (navig-media-core).

``navig_generate.media.video_edit`` was a published import path, so it keeps working. The module
aliases itself to the implementation: one module object, shared singletons and patches.
"""
from __future__ import annotations

import sys as _sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - static analysis only
    from navig_media_core.media.video_edit import *  # noqa: F401,F403

import navig_media_core.media.video_edit as _impl

_sys.modules[__name__] = _impl
