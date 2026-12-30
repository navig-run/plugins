"""navig-disk — plain-language drive health for Windows.

Disks, volumes and free space come from the OS's own CIM objects; SMART detail
(temperature, wear, power-on hours, error counters) comes from an optional
external ``smartctl`` (GPL, shell-out only). The verdict is the point: a drive
that says "healthy but 92% worn" is not healthy.
"""
from __future__ import annotations

__version__ = "0.2.0"
__all__ = ["__version__"]
