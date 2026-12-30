"""NAVIG Domain Audit — passive external security audit for a domain.

One call produces a *reproducible* picture of what the internet says about a
domain before anyone talks to it:

  * identity      — RDAP first, raw WHOIS:43 as fallback; how much of the
                    registrant record actually exists (concealment is measured,
                    not guessed).
  * DNS posture   — A/AAAA/NS/SOA/MX/TXT/CAA/DS over DoH, wildcard probe,
                    DNSSEC state, subdomain surface from Certificate Transparency.
  * TLS metadata  — negotiated protocol/cipher, leaf fields, chain, and an
                    explicit TLS 1.0/1.1/1.2/1.3 probe.
  * email auth    — SPF, DMARC (policy *and* reporting), DKIM selectors,
                    MTA-STS, TLS-RPT.
  * reputation    — Safe Browsing, Sucuri, Spamhaus DBL, Tranco, urlscan, and a
                    DNSFilter probe that refuses to lie: a resolver answering the
                    same sinkhole for the target, for ``example.com`` and for a
                    known-bad control is reported as *indeterminate*, never as
                    "blocked" or "clean".
  * scam score    — eight weighted criteria, integer 0-100, every point traceable
                    to evidence in the same report.

The scoring rubric is data, not opinion: :data:`navig_domain_audit.score.RUBRIC`
is the single source of truth and :func:`navig_domain_audit.score.evaluate` is
pure, so the same report always yields the same number.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
