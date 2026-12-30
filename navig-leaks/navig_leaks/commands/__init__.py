"""`navig leaks` command modules.

Each module exposes `register(app)`; the root app in `leaks.py` calls them. Registration
functions rather than module-level decorators keep the import graph acyclic and make every
command greppable from one file.
"""
