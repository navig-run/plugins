# Changelog — navig-devnet

## 0.6.0 — 2026-12-28

### Added
- **`navig devnet qualify`** looks at a list of public websites, one page each, and ranks them by
  what is missing: HTTPS, a healthy certificate, transport headers, legal and privacy pages, speed.

## 0.5.3 — 2026-12-24

### Fixed
- **A crawl or API discovery started from NAVIG OS answers within 13 seconds.** A slow site used to
  end in a bare timeout; the crawl now returns the pages it has, marked truncated, and discovery
  says how many locations it managed to try.

## 0.5.2 — 2026-12-22

### Fixed
- **Net questions are routed to devnet**, and the model can no longer set `allow_private`.

## 0.5.1 — 2026-12-13

### Security
- **`net ssl` checks the host against the SSRF policy before it connects**, and crawl and API
  discovery check every redirect hop, not only the first URL.
- **The HTTP repeater drops credentials on a cross-origin redirect.**

### Fixed
- **SSL inspection reports certificates that fail verification** instead of hiding them.
- **PTR lookups for an IP query its reverse-DNS name.**
- **An off-origin crawl honours each origin's own `robots.txt`.**
- **Crawl and API discovery accept a bare host** (as `http://`) and keep the URL authority:
  explicit ports and IPv6 literals survive.
- **An explicit crawl depth or page count of 0 is kept**, not replaced by the default.
- **API discovery reports an unreachable target as 502**, not as "no spec found".
- **`diff` compares response headers too**, not only status and body.
- **Deck routes answer a non-object JSON body with a structured 400.**
- **The truncated-body hint no longer promises that `--json` holds the full body.**
- **The devnet module is space-scoped in the catalog.**
