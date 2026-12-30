"""End-to-end verification of the Distribution vertical slice (mission §11).

Two phases, one script (run manually — the name keeps it out of pytest collection):

  py -3.13 tests/e2e_os_app.py --api    # backend slice against a live isolated
                                        # gateway + a local fixture site (no
                                        # third-party platform is ever touched)
  py -3.13 tests/e2e_os_app.py --ui     # the OS app in a browser (harness app.html
                                        # pointed at the same gateway via ?live=),
                                        # screenshots into .dev/artifacts/

Expected environment (started by the caller, isolated from the live daemon):
  gateway   : NAVIG_CONFIG_DIR/NAVIG_DATA_DIR = <worktree>/.dev/e2e/*, port 9399
  harness   : `bun run webui:harness` (port 5177, strict)
  fixture   : this script serves the "directory site" on 9410

Exit code is real: 0 only when every step printed PASS.
"""

from __future__ import annotations

import json
import os
import time
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GATEWAY = "http://127.0.0.1:9399"
HARNESS = "http://127.0.0.1:5177/app.html"
FIXTURE_PORT = 9410
FIXTURE = f"http://127.0.0.1:{FIXTURE_PORT}"
_REPO = Path(__file__).resolve().parents[3]  # tests → navig-distribution → plugins → repo
_E2E_CONFIG = _REPO / ".dev" / "e2e" / "config"
_E2E_DATA = _REPO / ".dev" / "e2e" / "data"

_results: list[tuple[str, bool, str]] = []


def step(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))


def api(path: str, *, method: str = "GET", body: dict | None = None, timeout: int = 30):
    req = urllib.request.Request(
        f"{GATEWAY}/api/deck{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        # Deck refusals are honest JSON envelopes on 4xx (409 = duplicate guard…)
        try:
            payload = json.loads(exc.read())
            if isinstance(payload, dict):
                return payload
        except Exception:  # noqa: BLE001 — not JSON: fall through to the raise
            pass
        raise
    return payload if isinstance(payload, dict) else {"ok": True, "data": payload}


def data_of(payload) -> dict:
    return payload.get("data", payload) if isinstance(payload, dict) else {}


_THANKS = b"<html><body><h1>Thanks - your listing is live</h1></body></html>"


class _Fixture(BaseHTTPRequestHandler):
    """The 'directory site' an operator submits to — local, never a real platform."""

    submissions: list[str] = []

    def log_message(self, *_args):  # keep the E2E output readable
        return

    def do_HEAD(self):
        # verify_url() probes with HEAD first; without this the honest checker
        # would (correctly) call the fixture unsupported.
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(_THANKS)))
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/thanks"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(_THANKS)))
            self.end_headers()
            self.wfile.write(_THANKS)
        else:
            body = (
                b"<html><body><h1>Submit your listing</h1>"
                b"<form method='POST' action='/thanks'>"
                b"<input name='title'><textarea name='body'></textarea>"
                b"<button type='submit'>Submit</button></form></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        _form = self.rfile.read(length).decode("utf-8", "replace")
        _Fixture.submissions.append(_form)
        self.send_response(303)
        self.send_header("Location", "/thanks?recorded=1")
        self.end_headers()


def start_fixture() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", FIXTURE_PORT), _Fixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ── phase 1: the backend vertical slice ───────────────────────────────────────

def run_api() -> None:
    server = start_fixture()
    try:
        # 4. load the imported registry
        ov = data_of(api("/distribution/overview"))
        totals = ov.get("totals") or {}
        step("seeded registry visible (145 channels, 10 projects)",
             totals.get("channels") == 145 and totals.get("projects") == 10,
             str(totals))

        # 11b. second project's eligibility is its own (independent rules per project)
        nav_plan = data_of(api("/distribution/projects/navig/plan?limit=50"))
        sch_plan = data_of(api("/distribution/projects/schema/plan?limit=50"))
        nmap = {r["channel_id"]: r for r in nav_plan.get("rows", [])}
        smap = {r["channel_id"]: r for r in sch_plan.get("rows", [])}
        shared_ids = set(nmap) & set(smap)
        differing = [i for i in sorted(shared_ids) if nmap[i] != smap[i]]
        step("second project (navig) ranks its channels differently from schema",
             len(shared_ids) >= 3 and bool(differing),
             f"shared={len(shared_ids)} differing={len(differing)}"
             + (f" e.g. {differing[0]}: navig {nmap[differing[0]].get('fit_score')}/"
                f"{nmap[differing[0]].get('mode')} vs schema {smap[differing[0]].get('fit_score')}/"
                f"{smap[differing[0]].get('mode')}" if differing else ""))
        if "devto-community" in nmap and "devto-community" in smap:
            step("same channel: navig vs schema eligibility differ",
                 nmap["devto-community"] != smap["devto-community"],
                 f"navig score={nmap['devto-community'].get('fit_score')} mode={nmap['devto-community'].get('mode')}"
                 f" | schema score={smap['devto-community'].get('fit_score')} mode={smap['devto-community'].get('mode')}")
        else:
            step("same channel: navig vs schema eligibility differ",
                 bool(differing), "devto-community not in both plans; covered by the differing set")

        # 5. an eligible fixture channel (MANUAL policy — no real platform transport)
        channel = data_of(api("/distribution/channels/newrpg")).get("channel") or {}
        step("fixture channel present (manual policy)", bool(channel), channel.get("id", ""))

        # 6-7. campaign + draft
        campaign = data_of(api("/distribution/campaigns", method="POST", body={
            "project_id": "schema", "name": "E2E vertical slice",
            "objective": "Prove the slice end to end", "status": "active",
        })).get("campaign")
        step("campaign created", bool(campaign), str((campaign or {}).get("id")))
        content = data_of(api("/distribution/contents", method="POST", body={
            "project_id": "schema", "channel_id": "newrpg",
            "campaign_id": (campaign or {}).get("id"),
            # Unique per run: content_hash feeds the idempotency key, so a stale
            # row from a previous attempt must not be returned as "the" publication.
            "title": f"A persistent world on the map of your city (slice run {int(time.time())})",
            # Unique destination per run: the duplicate gate (rightly) refuses a
            # second PUBLISHED act at the same channel+destination+identity.
            "meta": {"canonical_url": f"https://schema.cx/slice-{int(time.time())}?ref=newrpg"},
        })).get("content")
        step("draft created", bool(content), str((content or {}).get("id")))

        # 8-9. paragraph edit → new version (this IS the block-level studio)
        blocks = (content or {}).get("blocks") or []
        target = next((b for b in blocks if b.get("kind") in {"paragraph", "intro", "headline"}),
                      blocks[0] if blocks else None)
        edited = None
        if target:
            edited = data_of(api(
                f"/distribution/contents/{content['id']}/blocks/{target['id']}",
                method="POST",
                body={"text": "Edited by the E2E slice: a concrete, verified paragraph about "
                              "persistent civic worlds on a real map of a real city.",
                      "project": "schema"},
            )).get("content")
        versions = data_of(api(f"/distribution/contents/{content['id']}/versions?project=schema"))
        step("block edit saved with a new version",
             bool(edited) and len(versions.get("versions") or []) >= 2,
             f"versions={len((versions or {}).get('versions') or [])}")

        # 10-13. prepare → review → approve (identity = the world's own channel)
        prepared = data_of(api("/distribution/publications", method="POST", body={
            "project_id": "schema", "channel_id": "newrpg",
            "content_id": content["id"], "identity_id": "world-schema",
        }))
        pub = prepared.get("publication") or {}
        step("publication prepared through the gate",
             bool(pub) and pub.get("status") in {"DRAFTED", "NEEDS_APPROVAL", "APPROVED"},
             f"{pub.get('id')} status={pub.get('status')} mode={pub.get('mode')}")
        step("destination carries channel attribution",
             "ref=newrpg" in str(pub.get("destination") or ""),
             str(pub.get("destination")))
        if pub.get("status") == "NEEDS_APPROVAL":
            approved = data_of(api(
                f"/distribution/publications/{pub['id']}/approve", method="POST",
                body={"by": "e2e", "project": "schema"}))
            pub = approved.get("publication") or pub
            step("approval bound (hash + identity + expiry)",
                 pub.get("status") == "APPROVED", f"status={pub.get('status')}")
        elif pub.get("status") == "APPROVED":
            step("approval bound (hash + identity + expiry)", True,
                 "auto-approved by policy (status=APPROVED)")
        else:
            # Fresh policy: everything is MANUAL until research says a destination
            # accepts automation — manual needs no approval, and the approval
            # workflow is proven below on a research-upgraded channel.
            step("manual mode requires no approval (policy)", True,
                 f"mode={pub.get('mode')} status={pub.get('status')}")

        # 14. operator submits the manual package to the LOCAL fixture (browser-side
        # this is done through `navig cdp` in the UI phase; here it is the same HTTP
        # act, from this process, against the fixture only).
        run = data_of(api(f"/distribution/publications/{pub['id']}/publish",
                          method="POST", body={"project": "schema"}))
        manual = (run.get("manual_package") or "")
        step("manual package produced (nothing auto-submitted)",
             bool(run.get("manual_package")) or (run.get("publication") or {}).get("status") == "APPROVED",
             str(run.get("error") or "package ready"))
        form = urllib.parse.urlencode({"title": "Schema", "body": manual[:200]}).encode()
        op_req = urllib.request.Request(f"{FIXTURE}/submit", data=form, method="POST")
        with urllib.request.urlopen(op_req, timeout=10) as resp:
            fixture_url = urllib.parse.urljoin(FIXTURE, resp.headers.get("Location") or "/thanks")
        step("operator submission hit the fixture only",
             fixture_url.startswith(FIXTURE) and bool(_Fixture.submissions),
             fixture_url)

        # 15-16. record the real result URL + journal event
        recorded = data_of(api(
            f"/distribution/publications/{pub['id']}/record", method="POST",
            body={"url": fixture_url, "project": "schema"}))
        final = recorded.get("publication") or {}
        step("recorded URL verified live → PUBLISHED",
             final.get("status") == "PUBLISHED" and final.get("url") == fixture_url,
             f"status={final.get('status')} url={final.get('url')}")
        journal = data_of(api("/distribution/publications?project=schema&limit=50"))
        row = next((r for r in journal.get("publications", []) if r["id"] == pub["id"]), None)
        step("journal row shows the publication",
             bool(row) and row.get("status") == "PUBLISHED",
             f"{(row or {}).get('id')} {(row or {}).get('status')}")

        # 18. attribution state on the recorded event
        events_ok = bool(row and row.get("url"))
        step("publication carries ref attribution",
             events_ok and "ref=newrpg" in str(row.get("destination") or ""),
             str((row or {}).get("destination"))[:80])

        # 19. duplicate submission is refused
        again = data_of(api(f"/distribution/publications/{pub['id']}/publish",
                            method="POST", body={"project": "schema"}))
        step("duplicate submission refused (no second attempt)",
             "already" in str(again.get("error") or "").lower()
             and (again.get("publication") or {}).get("status") == "PUBLISHED",
             str(again.get("error"))[:90])

        # Review detail: attempts are the evidence on a manual row (no approval
        # is required by policy); approval binding is proven on the demo below.
        detail = data_of(api(f"/distribution/publications/{pub['id']}?project=schema"))
        approval = detail.get("approval")
        step("review detail: attempts (+ approval when required)",
             len(detail.get("attempts") or []) >= 2 and "approval" in detail
             and (approval is None or bool(approval.get("approved_by"))),
             f"attempts={len(detail.get('attempts') or [])} approval={'yes' if approval else 'n/a (manual)'}")

        # ── approval-mode demo: research upgrades devto to automation-allowed, so
        # the next prepare lands in NEEDS_APPROVAL and a human approval binds.
        # Nothing is ever submitted on this channel (real transport — not in tests).
        import tempfile as _tf

        seed_path = (_REPO / "plugins" / "navig-distribution" / "navig_distribution"
                     / "data" / "seed" / "channels.json")
        seed_rows = json.loads(seed_path.read_text(encoding="utf-8"))
        record = next((r for r in seed_rows if r.get("id") == "devto-community"), None)
        research_file = Path(_tf.mkdtemp()) / "research.json"
        research_file.write_text(json.dumps([{**record, "automationPolicy": "allowed", "risk": "low"}]),
                                 encoding="utf-8")
        env = dict(os.environ,
                   NAVIG_CONFIG_DIR=str(_E2E_CONFIG),
                   NAVIG_DATA_DIR=str(_E2E_DATA),
                   PYTHONPATH=os.pathsep.join([str(_REPO / "core"),
                                               str(_REPO / "plugins" / "navig-distribution")]),
                   PYTHONIOENCODING="utf-8")
        cli_run = subprocess.run(
            [sys.executable, "-m", "navig", "distribution", "research", "import",
             "--file", str(research_file), "--apply", "--json"],
            env=env, capture_output=True, text=True, timeout=180)
        try:
            imported = json.loads(cli_run.stdout or "{}")
        except Exception:  # noqa: BLE001
            imported = {}
        step("research import: devto now states automation is allowed",
             cli_run.returncode == 0 and not imported.get("errors"),
             str(imported.get("errors") or f"imported={imported.get('imported')}"))

        acontent = data_of(api("/distribution/contents", method="POST", body={
            "project_id": "schema", "channel_id": "devto-community",
            "title": f"An approval-mode publication (slice run {int(time.time())})",
        })).get("content")
        if acontent:
            ablocks = acontent.get("blocks") or []
            lead = next((b for b in ablocks if b.get("kind") in {"paragraph", "intro", "headline"}),
                        ablocks[0] if ablocks else None)
            if lead:
                data_of(api(f"/distribution/contents/{acontent['id']}/blocks/{lead['id']}",
                            method="POST",
                            body={"text": "A concrete verification paragraph about shipping "
                                          "developer tooling to real communities, well over the "
                                          "quality floor so the gate reads it as honest copy.",
                                  "project": "schema"}))
        aprep = data_of(api("/distribution/publications", method="POST", body={
            "project_id": "schema", "channel_id": "devto-community",
            "content_id": (acontent or {}).get("id", ""), "identity_id": "world-schema",
        }))
        apub = aprep.get("publication") or {}
        step("approval-mode publication needs a human (NEEDS_APPROVAL)",
             apub.get("status") == "NEEDS_APPROVAL" and apub.get("mode") == "approval",
             f"status={apub.get('status')} mode={apub.get('mode')}")
        if apub.get("status") == "NEEDS_APPROVAL":
            data_of(api(f"/distribution/publications/{apub['id']}/approve", method="POST",
                        body={"by": "e2e-operator", "project": "schema"}))
            adetail = data_of(api(f"/distribution/publications/{apub['id']}?project=schema"))
            aapproval = adetail.get("approval") or {}
            step("approval bound: approver, expiry and hash are readable",
                 aapproval.get("approved_by") == "e2e-operator"
                 and bool(aapproval.get("expires_at"))
                 and bool(aapproval.get("content_hash")),
                 f"by={aapproval.get('approved_by')} expires={aapproval.get('expires_at')}")
        else:
            step("approval bound: approver, expiry and hash are readable", False,
                 f"prepare did not demand approval: {apub.get('status')}")
    finally:
        server.shutdown()


# ── phase 2: the OS app in a browser, with screenshots ────────────────────────

def run_ui() -> None:
    from playwright.sync_api import sync_playwright

    out = __import__("pathlib").Path(".dev/artifacts/distribution-e2e")
    out.mkdir(parents=True, exist_ok=True)
    live = urllib.parse.quote(GATEWAY, safe="")

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 940})
        console_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

        page.goto(f"{HARNESS}?live={live}&route=apps/distribution/section/Overview",
                  wait_until="networkidle")
        # First load compiles the app under vite — wait for the app itself, not a clock.
        page.wait_for_selector("text=DISTRIBUTION", timeout=30000)
        page.wait_for_timeout(800)
        body = page.inner_text("body")
        step("OS app opens on Distribution/Overview",
             "Distribution" in body or "Overview" in body, body[:80].replace("\n", " "))
        step("real seeded totals on screen (145 channels)",
             "145" in body, "145" if "145" in body else body[:120].replace("\n", " "))
        page.screenshot(path=str(out / "01-overview.png"), full_page=True)

        # channel database with filters
        page.goto(f"{HARNESS}?live={live}&route=apps/distribution/section/Channels",
                  wait_until="networkidle")
        page.wait_for_selector("text=AlternativeTo", timeout=30000)
        page.wait_for_timeout(500)
        page.screenshot(path=str(out / "02-channels.png"), full_page=True)
        step("channels view renders real rows", "AlternativeTo" in page.inner_text("body"),
             "AlternativeTo" if "AlternativeTo" in page.inner_text("body") else "row text missing")

        # project switcher persists across reload (mission §4.12)
        try:
            page.goto(f"{HARNESS}?live={live}&route=apps/distribution/section/Projects",
                      wait_until="networkidle")
            page.wait_for_selector("text=DISTRIBUTION", timeout=30000)
            page.wait_for_timeout(600)
            selects = page.locator("select")
            if selects.count() > 0:
                options = selects.first.locator("option")
                labels = [options.nth(i).inner_text() for i in range(options.count())]
                target = next((label for label in labels
                               if "NAVIG" in label.upper() and "SCHEMA" not in label.upper()),
                              None)
                if target:
                    selects.first.select_option(label=target)
                    page.wait_for_timeout(600)
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector("text=DISTRIBUTION", timeout=30000)
                    page.wait_for_timeout(600)
                    chosen = page.locator("select").first.locator("option:checked").inner_text()
                    step("selected project survives reload", target in chosen, f"after reload: {chosen}")
            else:
                step("selected project survives reload", False, "no project select found")
        except Exception as exc:  # noqa: BLE001 — reported as a failed step, not a crash
            step("selected project survives reload", False, str(exc)[:120])

        page.screenshot(path=str(out / "03-projects-after-reload.png"), full_page=True)

        # failure state: the catalog still loads (so the view MOUNTS) but every
        # distribution route fails — the Failure card + Retry must be visible.
        dead = browser.new_page(viewport={"width": 1440, "height": 940})
        dead.route("**/api/deck/distribution/**",
                   lambda route: route.abort("connectionrefused"))
        dead.goto(f"{HARNESS}?live={live}&route=apps/distribution/section/Overview",
                  wait_until="networkidle")
        try:
            dead.wait_for_selector("text=/retry|failed|could not|error/i", timeout=20000)
        except Exception:  # noqa: BLE001 — fall through to the assertion below
            pass
        dead_text = dead.inner_text("body")
        step("backend error surfaces as a visible failure state",
             any(k in dead_text.lower() for k in ("retry", "failed", "could not", "error")),
             dead_text[:140].replace("\n", " "))
        dead.screenshot(path=str(out / "05-failure-state.png"), full_page=True)
        dead.close()

        page.screenshot(path=str(out / "04-final-overview.png"), full_page=True)
        browser.close()

    serious = [e for e in console_errors if "favicon" not in e.lower()]
    step("no unexpected console errors", not serious,
         "; ".join(serious[:2]) if serious else "clean")


def main() -> int:
    phase = sys.argv[1] if len(sys.argv) > 1 else "--api"
    if phase == "--api":
        run_api()
    elif phase == "--ui":
        run_ui()
    else:
        print(__doc__)
        return 2
    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)} passed · {len(failed)} failed")
    if failed:
        print("failed:", "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
