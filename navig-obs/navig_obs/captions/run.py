"""Entry point of the caption process: ``python -m navig_obs.captions.run``.

    python -m navig_obs.captions.run               live: the mic named by OBS's Mic/Aux
    python -m navig_obs.captions.run --file x.wav  a recording at real-time speed
                                                   (prints every caption + its latency)
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from navig_obs.captions import state as st
from navig_obs.captions.engine import Engine


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", type=Path)
    ap.add_argument("--lang", choices=st.LANGS)
    ap.add_argument("--no-obs", action="store_true", help="do not send captions to OBS (measure only)")
    args = ap.parse_args(argv)
    if args.lang and not args.file:
        ctl = st.Control.load()
        ctl.lang = args.lang
        ctl.save()
    emit = (lambda _d: True) if args.no_obs else None
    kw = {"emit": emit} if emit else {}
    with tempfile.TemporaryDirectory(prefix="navig-captions-") as tmp:
        if args.file:
            # A recording test leaves the running engine's control and status alone.
            kw.update(lang=args.lang, status_path=Path(tmp) / "status.json")
        eng = Engine(file=args.file, **kw)
        rc = eng.run()
    if args.file:
        print(json.dumps({"captions": eng.results, "median_s": eng.status.latency_median_s,
                          "p95_s": eng.status.latency_p95_s, "model": eng.status.model,
                          "compute": eng.status.compute, "error": eng.status.error}, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
