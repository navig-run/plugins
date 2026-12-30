"""Capability probes, shared by the TTS engines, the audio loop and the doctor.

``navig assistant doctor`` must tell the truth: a check is green only when the module
or command was actually found. Tests inject a fake probe, so no check ever imports
a heavy optional dependency or opens an audio device.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys


class Probe:
    """What this machine has: modules, commands, platform, environment."""

    def module(self, name: str) -> bool:
        """Is the importable module *name* installed?"""
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError, AttributeError):
            return False

    def command(self, name: str) -> bool:
        """Is the executable *name* on PATH?"""
        return shutil.which(str(name)) is not None

    def path_of(self, name: str) -> str:
        """The resolved path of *name*, or the bare name when it cannot be resolved."""
        return shutil.which(str(name)) or str(name)

    def platform(self) -> str:
        return sys.platform

    def env(self, name: str) -> bool:
        return bool(os.environ.get(str(name), "").strip())
