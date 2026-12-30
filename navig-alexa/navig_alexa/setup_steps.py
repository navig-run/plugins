"""The go-live runbook behind ``navig alexa setup``.

One source of truth for the console/tunnel steps, so the CLI, the README and the
support conversation cannot drift. Values that differ per machine (port,
cloudflared location) are interpolated from :class:`navig_alexa.config.Settings`.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from navig_sdk.host import config_dir

from navig_alexa.config import Settings

CLOUDFLARED_CANDIDATES = (
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
    "/usr/local/bin/cloudflared",
    "/opt/homebrew/bin/cloudflared",
)


@dataclass(frozen=True)
class SetupStep:
    """One numbered step of the runbook."""

    title: str
    commands: tuple[str, ...] = ()
    note: str = ""
    warning: str = ""


def cloudflared_path() -> str:
    """The installed ``cloudflared`` executable, or ``""`` when it is not found."""
    found = shutil.which("cloudflared")
    if found:
        return found
    for candidate in CLOUDFLARED_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return ""


def setup_steps(settings: Settings | None = None) -> tuple[SetupStep, ...]:
    """The exact end-to-end steps to make ``Alexa, ask NAVIG …`` live."""
    cfg = settings or Settings.load()
    binary = cloudflared_path()
    tunnel = binary or "cloudflared"
    endpoint = f"https://<the-tunnel-host>/{'alexa'}"
    state_dir = config_dir() / "alexa"
    return (
        SetupStep(
            title="Start the skill server on this machine",
            commands=(f"navig alexa serve --host {cfg.host} --port {cfg.port}",),
            note=(
                "Leave it running. It verifies every Amazon request signature; the default "
                "bound is localhost only. Press Ctrl+C to stop it cleanly. If the port is "
                "already taken, pick another with --port and use that port in the tunnel URL."
            ),
        ),
        SetupStep(
            title="Open an HTTPS tunnel to it (cloudflared quick tunnel)",
            commands=(f'& "{tunnel}" tunnel --url http://{cfg.host}:{cfg.port}',),
            note=(
                "Copy the https://<random>.trycloudflare.com host it prints. A quick tunnel "
                "changes on every restart — for a permanent skill use the named-tunnel step "
                "near the end."
            ),
        ),
        SetupStep(
            title="Create the skill in the Alexa Developer Console",
            commands=("https://developer.amazon.com/alexa/console/ask",),
            note=(
                "Create Skill → name it NAVIG → choose Custom → Provision your own → "
                "Start from scratch."
            ),
        ),
        SetupStep(
            title="Point the skill at the tunnel",
            commands=(f"Endpoint URI: {endpoint}",),
            note=(
                "Build → Endpoint → HTTPS. Set the endpoint URI to the tunnel host + /alexa. "
                "SSL certificate: choose “My development endpoint has a certificate from a "
                "trusted certificate authority” (cloudflared uses one)."
            ),
        ),
        SetupStep(
            title="Paste the interaction model and build it",
            commands=("navig alexa model --out alexa-model.json",),
            note=(
                "Build → Interaction Model → JSON Editor → paste the file contents → "
                "Save Model → Build Model. Rebuild after adding devices so the new names "
                "are understood. If the console rejects the one-word invocation “navig”, "
                "generate it as `navig alexa model --invocation \"navig home\"` instead and "
                "say “ask NAVIG Home …”."
            ),
        ),
        SetupStep(
            title="Pin the skill id so only your skill can drive NAVIG",
            commands=("navig config set alexa.skill_id amzn1.ask.skill.00000000-0000-0000-0000-000000000000",),
            note=(
                "The Skill ID is at the top of the console overview. When this is set, "
                "requests for any other skill are rejected by signature validation."
            ),
        ),
        SetupStep(
            title="Enable it on your account and talk to it",
            commands=(
                "Console → Test → set the skill to Development",
                "Alexa app → More → Skills & Games → Your Skills → Dev → NAVIG → Enable",
                "Alexa, ask NAVIG to turn on the desk lamp",
            ),
            note=(
                "A custom skill invoked by name works on every Echo signed in to the same "
                "Amazon account. Nothing is installed on the Echo itself."
            ),
        ),
        SetupStep(
            title="Optional: Alexa Media Player — every device, announcements, routines",
            commands=(
                'pip install "./plugins/navig-alexa[alexa]"',
                f"navig alexa login --domain {cfg.amazon_domain}",
                "navig alexa devices",
                'navig alexa announce "Dinner is ready" --all',
                "navig alexa routines",
            ),
            note=(
                "This is the unofficial half: it logs in as your Amazon account with alexapy "
                "(the library behind Home Assistant's Alexa Media Player) and talks to "
                "the same endpoints the Alexa app uses, so it can list every Echo and "
                "smart-home appliance, speak on named speakers, and start routines. The login "
                "is interactive: password + 2FA/OTP (and a CAPTCHA code if Amazon asks). The "
                f"session is stored under {state_dir} with owner-only permissions; French "
                "accounts use --domain amazon.fr. Verify with `navig alexa devices`."
            ),
            warning=(
                "UNOFFICIAL AND ACCOUNT-RISK: Amazon offers no API for this. It may break or "
                "be cut off at any time, and Amazon's terms do not promise it. 2FA/captcha "
                "changes break the login; repeated attempts can lock the account. Use it as "
                "a convenience, never as infrastructure, and never on a shared machine. "
                "The stored cookies ARE credentials (0600, never printed). Revoke by deleting "
                "the session directory, changing the Amazon password, and removing the device "
                "under Amazon → Manage Your Content and Devices → Devices."
            ),
        ),
        SetupStep(
            title="Production: a named tunnel and a custom domain",
            commands=(
                f'& "{tunnel}" tunnel login',
                f'& "{tunnel}" tunnel create navig-alexa',
                f'& "{tunnel}" tunnel route dns navig-alexa alexa.example.com',
                f'& "{tunnel}" tunnel run navig-alexa',
            ),
            note=(
                "Put the ingress for alexa.example.com → http://localhost:8787 in the tunnel "
                "config, then set the console endpoint to https://alexa.example.com/alexa. "
                "NAVIG's Lighthouse edge has no generic reverse-proxy path, so cloudflared is "
                "the documented route."
            ),
        ),
        SetupStep(
            title="Optional: let Echo discover your devices through Home Assistant",
            commands=(
                "Install Home Assistant and add the devices (Govee, vacuum, climate…).",
                "Home Assistant → Settings → Devices & Services → Add Integration → Alexa Smart Home.",
                "Link the skill in the Alexa app, then run device discovery.",
            ),
            note=(
                "The Smart Home skill gives “Alexa, turn on the desk lamp” with no skill name. "
                "This NAVIG skill stays the way to reach NAVIG-only actions (brief, status, "
                "vacuum routines). Both can coexist; see the README for the bridge details."
            ),
        ),
    )
