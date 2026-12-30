"""navig-exif — scan & strip photo/document metadata before sharing (local-only).

The engine is deliberately navig-free so the package installs and runs standalone;
the same Typer app is mounted as ``navig exif`` when navig is present. ExifTool is
an optional external binary (Artistic/GPL): shell out to it when it exists, fall
back to Pillow/pypdf/OOXML when it does not.
"""
from __future__ import annotations

__version__ = "0.2.0"
__all__ = ["__version__"]
