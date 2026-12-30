"""Live smoke test — hits the network once, prints the essentials.

    python scripts/smoke_live.py example.com

Not part of pytest: CI must not depend on crt.sh, DNSFilter or Cloudflare being
awake. This is the manual check that the collectors still return real data.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from navig_domain_audit.audit import run_audit  # noqa: E402


def main() -> int:
    domain = sys.argv[1] if len(sys.argv) > 1 else "example.com"
    report = run_audit(domain, sweep=False, timeout=12.0)
    score = report.get("score") or {}
    print(json.dumps(
        {
            "domain": report.get("domain"),
            "score": score.get("total"),
            "band": score.get("band"),
            "findings": [
                f"{f['severity']} {f['id']} {f['title']}" for f in report.get("findings") or []
            ],
            "collectors": {
                key: (report.get(key) or {}).get("ok")
                for key in ("rdap", "dns", "tls", "ct", "email", "headers", "content", "reputation")
            },
            "rdap": {
                "created": (report.get("rdap") or {}).get("created"),
                "registrar": ((report.get("rdap") or {}).get("registrar") or {}).get("name"),
                "registrant": bool((report.get("rdap") or {}).get("registrant")),
            },
            "dns": {
                "dnssec": (report.get("dns") or {}).get("dnssec_signed"),
                "caa": (report.get("dns") or {}).get("caa"),
                "provider": ((report.get("dns") or {}).get("infrastructure") or {}).get("provider"),
            },
            "tls": {
                "protocol": (report.get("tls") or {}).get("protocol"),
                "protocols": (report.get("tls") or {}).get("protocols"),
            },
            "dnsfilter": ((report.get("reputation") or {}).get("dnsfilter") or {}).get("verdict"),
            "paths": report.get("paths"),
        },
        indent=2,
        ensure_ascii=False,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
