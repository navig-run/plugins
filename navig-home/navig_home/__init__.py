"""navig-home — one control plane for the whole home.

Discovery is read-only; control is explicit; every provider is a documented API. State
lives in ``~/.navig/home/`` (or ``$NAVIG_CONFIG_DIR/home``): the device inventory, the
scenes, the wake-up timeline, and the persona lines the watch loop speaks. Credentials
live one level up, owner-only: ``~/.navig/livebox/password`` for the router and
``~/.navig/lg/session.json`` for the LG refresh token.
"""

__version__ = "0.10.1"
