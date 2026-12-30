"""The go-live runbook behind ``navig alice setup`` and the settings behind ``model``.

Yandex Dialogs has no interaction-model JSON to upload (unlike Alexa): a dialog skill is
configured in the developer console — name, activation name, voice, webhook URL, example
phrases — and the skill parses utterances itself. ``navig alice model`` therefore emits a
*specification of exactly those console fields*, plus the example phrases and the device
names the skill understands. One source of truth, so the CLI, the README and support
cannot drift.

Values that differ per machine (port, cloudflared location) are interpolated from
:class:`navig_alice.config.Settings`. The webhook host stays a placeholder on purpose:
a quick tunnel gets a random host on every start.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from navig_alice.config import DEFAULT_PORT, Settings
from navig_alice.intents import INTENT_NAMES, INTENT_SPECS

CLOUDFLARED_CANDIDATES = (
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
    "/usr/local/bin/cloudflared",
    "/opt/homebrew/bin/cloudflared",
)

#: Public entries of the Yandex Dialogs developer console.
DIALOGS_CONSOLE_URL = "https://dialogs.yandex.ru/developer/"
OAUTH_CLIENTS_URL = "https://oauth.yandex.ru/client/new"

#: Console voice choices (the user picks one; these are the current Dialog voices).
DIALOG_VOICES = ("alena", "filipp", "jane", "omazh", "zahar", "ermil")


@dataclass(frozen=True)
class SetupStep:
    """One numbered step of the runbook."""

    title: str
    commands: tuple[str, ...] = ()
    note: str = ""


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
    """The exact end-to-end steps to make ``Алиса, попроси NAVIG …`` live."""
    cfg = settings or Settings.load()
    port = cfg.port or DEFAULT_PORT
    binary = cloudflared_path()
    tunnel = binary or "cloudflared"
    endpoint = "https://<the-tunnel-host>/alice"
    return (
        SetupStep(
            title="Start the webhook on this machine",
            commands=(f"navig alice serve --host {cfg.host} --port {port}",),
            note=(
                "Leave it running. It binds localhost by default and answers /alice and "
                "/health. Yandex Dialogs gives the skill 4.5 seconds, so dispatch is bounded "
                "to 3.5 s. If the port is taken, pick another with --port and use that port "
                "in the tunnel URL."
            ),
        ),
        SetupStep(
            title="Open an HTTPS tunnel to it (cloudflared quick tunnel)",
            commands=(f'& "{tunnel}" tunnel --url http://{cfg.host}:{port}',),
            note=(
                "Copy the https://<random>.trycloudflare.com host it prints. Yandex requires "
                "HTTPS on port 443, so a tunnel is the documented route — a bare LAN address "
                "cannot be used as a webhook. Quick-tunnel hosts change on every restart."
            ),
        ),
        SetupStep(
            title="Create the dialog skill in the developer console",
            commands=(
                DIALOGS_CONSOLE_URL,
                "Создать навык → Навык в Алисе (dialog skill)",
                "Название: NAVIG · Активационное имя: navig · Голос: alena (or any)",
            ),
            note=(
                "This is a *dialog* skill, not a smart-home provider skill. The activation "
                "name is what you say: «Алиса, запусти навык NAVIG» or «Алиса, открой "
                "навык навигатор». Voice and UI copy are console fields — see `navig alice "
                "model` for the full list."
            ),
        ),
        SetupStep(
            title="Point the webhook at the tunnel",
            commands=(f"Webhook URL: {endpoint}   (POST, application/json)",),
            note=(
                "In the console: «Backend» → «Webhook» → paste https://<tunnel-host>/alice, "
                "method POST. Yandex does not sign webhook requests and does not send custom "
                "headers, so there is no secret header to configure here — pin the skill id "
                "(next step) and keep the tunnel URL private."
            ),
        ),
        SetupStep(
            title="Pin the skill id so no other skill can drive NAVIG",
            commands=(
                "Console → Общие сведения → Скопировать идентификатор навыка",
                "navig config set alice.skill_id <uuid>",
            ),
            note=(
                "With alice.skill_id set, /alice refuses any request whose session.skill_id "
                "differs. Check it with `navig alice status`. This is the only reliable lock "
                "for a Dialogs webhook; a reverse proxy that injects X-Webhook-Token can add "
                "`alice.webhook_secret` on top."
            ),
        ),
        SetupStep(
            title="Test it locally and in the console",
            commands=(
                'navig alice test "включи лампу"',
                'navig alice test "статус дома" --summary',
                "Console → «Тестирование» → type a phrase",
            ),
            note=(
                "`test` runs the same handler as the webhook, so a green test means the "
                "intent and the dispatch are wired. The console also sends a moderation "
                "`ping` request — the server answers it without touching a device."
            ),
        ),
        SetupStep(
            title="Enable it and talk to it",
            commands=(
                "Алиса, запусти навык NAVIG",
                "Алиса, попроси NAVIG включить лампу",
                "Алиса, попроси NAVIG какой статус дома",
            ),
            note=(
                "The skill answers on any Alice surface signed in to the same Yandex "
                "account. No hardware is touched: Alice sends the phrase, NAVIG runs the "
                "device command on this machine."
            ),
        ),
        SetupStep(
            title="Optional: Yandex Station and smart-home control",
            commands=(
                "Create an OAuth app with the iot:view and iot:control scopes: "
                f"{OAUTH_CLIENTS_URL}",
                "setx YANDEX_IOT_TOKEN <token>   (or: navig config set yandex.iot_token <token>)",
                "navig alice station devices",
                'navig alice station speak "Привет, я NAVIG"',
            ),
            note=(
                "This talks to https://api.iot.yandex.net directly with your own OAuth "
                "token — it is independent of the dialog skill and works today. The token "
                "is never printed; `navig alice status` shows only a masked form."
            ),
        ),
        SetupStep(
            title="Publish (optional) — and production: named tunnel + domain",
            commands=(
                f'& "{tunnel}" tunnel login',
                f'& "{tunnel}" tunnel create navig-alice',
                f'& "{tunnel}" tunnel route dns navig-alice alice.example.com',
                f'& "{tunnel}" tunnel run navig-alice',
                "Console endpoint: https://alice.example.com/alice",
            ),
            note=(
                "A published skill goes through Yandex moderation (the ping request must "
                "answer quickly; fill in the description, icon and example phrases from "
                "`navig alice model`). Keep the server under a service manager so the "
                "webhook survives a reboot. Lighthouse has no generic reverse-proxy path, "
                "so cloudflared is the documented production route."
            ),
        ),
    )


def model_document(
    settings: Settings | None = None,
    *,
    devices: list[dict[str, Any]] | None = None,
    name: str = "NAVIG",
    activation: str = "navig",
) -> dict[str, Any]:
    """The console fields, examples, intents and known devices — the whole skill spec."""
    cfg = settings or Settings.load()
    port = cfg.port or DEFAULT_PORT
    device_names = []
    for device in devices or []:
        label = str(device.get("name") or device.get("id") or "").strip()
        if label:
            device_names.append(label)
    return {
        "schema": "navig-alice/skill-settings/1",
        "skill": {
            "type": "dialog",
            "name": name,
            "activation_name": activation,
            "voice": "alena",
            "voices_available": list(DIALOG_VOICES),
            "description": (
                "Run NAVIG by voice: turn devices on and off, set brightness and colour "
                "temperature, drive the robot vacuum, and read the home status."
            ),
        },
        "webhook": {
            "url": "<your tunnel>/alice",
            "local_url": f"http://{cfg.host}:{port}/alice",
            "method": "POST",
            "content_type": "application/json",
            "authentication": (
                "Yandex Dialogs does not sign requests and does not send custom headers; "
                "the lock is session.skill_id pinning via alice.skill_id"
            ),
        },
        "activation_phrases": [
            f"Алиса, запусти навык {name}",
            f"Алиса, открой навык {activation}",
            f"Алиса, попроси {name} включить лампу",
        ],
        "example_prompts": {
            "ru": [
                "включи лампу", "выключи свет", "яркость 40", "температура 4000",
                "запусти пылесос", "верни пылесос на базу", "статус дома",
                "список устройств", "просканируй сеть", "помощь",
            ],
            "en": [
                "turn on the desk lamp", "turn off the tv", "set the lamp to 40",
                "start the vacuum", "home status",
            ],
            "fr": [
                "allume la lampe", "éteins la télé", "règle la lampe à 40",
                "démarre l'aspirateur", "statut de la maison",
            ],
        },
        "intents": [
            {
                "name": spec.name,
                "description": spec.description,
                "slots": list(spec.slots),
                "examples_ru": list(spec.examples_ru),
                "examples_en": list(spec.examples_en),
                "examples_fr": list(spec.examples_fr),
            }
            for spec in INTENT_SPECS
        ],
        "devices": device_names,
        "config": {
            "alice.skill_id": "<the skill uuid from Общие сведения>",
            "yandex.iot_token": "<optional: OAuth token for navig alice station>",
        },
        "notes": [
            "A dialog skill has no interaction-model JSON: the fields above are what the "
            "developer console asks for.",
            "The skill parses phrases locally, so console intents/NLU are optional; the "
            "intent list is documentation and a test checklist, not an upload.",
            "A device name is always one argument to the navig CLI — never a shell string.",
            "Re-run `navig alice model` after adding devices so the example device list is "
            "current.",
        ],
    }


def validate_model(document: Any) -> list[str]:
    """Check the generated skill specification; an empty list means valid."""
    problems: list[str] = []
    if not isinstance(document, dict):
        return ["model must be a JSON object"]
    skill = document.get("skill")
    if not isinstance(skill, dict):
        problems.append("missing skill section")
    else:
        if skill.get("type") != "dialog":
            problems.append("skill.type must be 'dialog'")
        if not str(skill.get("name") or "").strip():
            problems.append("skill.name is required")
        if not str(skill.get("activation_name") or "").strip():
            problems.append("skill.activation_name is required")
    webhook = document.get("webhook")
    if not isinstance(webhook, dict):
        problems.append("missing webhook section")
    else:
        if webhook.get("method") != "POST":
            problems.append("webhook.method must be POST")
        if not str(webhook.get("url") or "").endswith("/alice"):
            problems.append("webhook.url must end with /alice")
    prompts = document.get("example_prompts")
    if not isinstance(prompts, dict) or not prompts.get("ru"):
        problems.append("example_prompts.ru is required")
    intents = document.get("intents")
    if not isinstance(intents, list):
        problems.append("intents must be a list")
    else:
        names = {str(item.get("name")) for item in intents if isinstance(item, dict)}
        missing = set(INTENT_NAMES) - names
        if missing:
            problems.append(f"model misses intents: {', '.join(sorted(missing))}")
    devices = document.get("devices")
    if devices is not None and not isinstance(devices, list):
        problems.append("devices must be a list")
    return problems
