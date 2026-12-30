"""navig-voice — a local voice stack for NAVIG, mounted as ``navig assistant``.

The plugin package is ``navig_voice`` and the config namespace is
``plugins.voice.*``, but the user-facing command is **``navig assistant``**: NAVIG
core already owns ``navig voice`` (dictation, speakers, policy), so mounting under a
distinct verb keeps both usable. The standalone ``navig-voice`` console script is
unchanged.

The stack, split the way a device-side voice stack is split (a dialog manager, an
audio pipeline, alarms, and a local-network control surface), but as Python that
fits NAVIG instead of a vendor device:

* :mod:`navig_voice.nlu` — rule-based intent parsing (English, French, Russian).
* :mod:`navig_voice.router` — the seam to the core NAVIG Reflex: JSON over
  ``navig ask --plan`` / ``navig ask --commit <token>``, never an import (this
  plugin is standalone).
* :mod:`navig_voice.skills` — one module per capability: home, timers, alarms,
  status, time, help, persona, notes, this PC, media, AI questions, language.
* :mod:`navig_voice.engine` — the dialog manager: text in, a :class:`Reply` out.
* :mod:`navig_voice.tts` — local speech engines, or honest delegation to NAVIG's
  speakers when no local engine exists.
* :mod:`navig_voice.audio` — the optional wake → record → transcribe loop.
* :mod:`navig_voice.server` — a stdlib HTTP surface with an OpenAI-compatible
  ``/v1/chat/completions`` so Home Assistant Assist (and any satellite behind it)
  uses NAVIG as the brain.

The text pipeline (``ask``), the HTTP server, the skill registry and timer/alarm
persistence are standard-library only. Audio and cloud TTS are optional extras.
"""

from __future__ import annotations

__version__ = "0.2.0"

__all__ = ["__version__"]
