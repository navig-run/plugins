"""Standalone review-card runner — Telegram buttons without a local daemon.

The rule on this install is that **outpost-server is the brain**: this PC is a
NAVIG OS *client*, so its local gateway is stopped and the Lighthouse tenant's
uplink belongs to the remote brain. The review card's buttons, however, run
commands and read `social_cards.db` **on this machine** — the one that owns the
SCHEMA project and its frozen post. A linked brain cannot press those buttons
for us.

**Relay mode (the default on a linked install).** The bot keeps delivering every
press to the brain. The brain knows each card (the producer registers it after
sending — `card_relay`) and records the decision; this runner asks the brain for
its decisions every few seconds and runs approve/skip/edit/regenerate here, then
reports back. The bot's webhook is never touched, so chats keep reaching the brain.

**Polling mode (unlinked, or `--takeover`).** The runner reads the bot itself over
`getUpdates`. With `--takeover` it first removes the bot's webhook — only for a bot
that serves review cards alone, because every other message is consumed here.

    navig social card-runner                 # relay forever (scheduled task)
    navig social card-runner --once          # one pass, then exit
    navig social card-runner --takeover      # poll the bot (cards-only bot)

State (`offset`, previous webhook) lives in `<data>/social_card_runner.json`;
on a clean stop the previous webhook is restored so the bot is handed back.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("navig_social.card_runner")

POLL_TIMEOUT_S = 25
#: Telegram refuses getUpdates while a webhook is set; after this we drop it.
ALLOWED_UPDATES = ["callback_query", "message"]


def _data_dir() -> Path:
    from navig_sdk.host import data_dir

    return Path(data_dir())


def state_path() -> Path:
    return _data_dir() / "social_card_runner.json"


def log_path() -> Path:
    return _data_dir() / "social_card_runner.log"


def _read_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state: dict[str, Any]) -> None:
    try:
        state_path().parent.mkdir(parents=True, exist_ok=True)
        state_path().write_text(json.dumps(state, indent=1), encoding="utf-8")
    except OSError:
        log.warning("could not persist runner state", exc_info=True)


def _setup_logging(quiet: bool) -> None:
    handlers: list[logging.Handler] = [logging.FileHandler(log_path(), encoding="utf-8")]
    if not quiet:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def _api(token: str, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """One Bot API call; never raises — a network blip is a retry, not a crash."""
    import requests

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/{method}", json=payload or {}, timeout=POLL_TIMEOUT_S + 10
        )
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "description": f"{type(exc).__name__}: {exc}"}


class BotChannel:
    """The tiny slice of a live channel `approval_card` needs, over plain HTTPS."""

    async def _api_call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        from navig_social.social import approval_card as ac

        return await asyncio.to_thread(ac._http_api, method, payload)

    async def send_message(
        self,
        chat_id: Any,
        text: str,
        parse_mode: str | None = None,
        keyboard: list | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        return await self._api_call("sendMessage", payload)


def _authorized(chat_id: Any, target: str) -> bool:
    return bool(target) and str(chat_id) == str(target)


async def dispatch(channel: BotChannel, target: str, update: dict[str, Any]) -> str:
    """Handle one update; returns a short label for the log (empty = ignored)."""
    from navig_social.social import approval_card as ac

    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if not _authorized(chat_id, target):
            return "callback:unauthorized"
        data = str(callback.get("data") or "")
        if not data.startswith(ac.PREFIX):
            # This runner is the only Telegram poller on a machine without a live
            # gateway, so other plugins' buttons (mailroom's mr:, digest's bi:) must
            # be routed here too — otherwise pressing them does nothing at all.
            try:
                from navig.telegram.plugin_callbacks import dispatch as plugin_dispatch
            except ImportError:
                return ""
            handled = await plugin_dispatch(channel, callback, data)
            if not handled:
                # A runner process starts with no plugin modules imported, so their
                # callback prefixes (mailroom's mr:, digest's bi:) are not registered yet.
                # Load them once, then retry the press.
                try:
                    from navig.core.plugins import load_entry_point_plugins

                    load_entry_point_plugins()
                    handled = await plugin_dispatch(channel, callback, data)
                except Exception:  # noqa: BLE001 — a broken plugin must not stop the loop
                    handled = False
            return "callback:plugin" if handled else ""
        await ac.handle(channel, callback, data)
        return f"callback:{data.split(':')[1] if ':' in data else '?'}"

    message = update.get("message")
    if isinstance(message, dict):
        chat_id = (message.get("chat") or {}).get("id")
        if not _authorized(chat_id, target):
            return ""
        text = str(message.get("text") or "")
        reply_to = (message.get("reply_to_message") or {}).get("message_id")
        if not text or not reply_to or text.startswith("/"):
            return ""
        if await ac.handle_reply(channel, chat_id, reply_to, text):
            return "edit:applied"
    return ""


def _target() -> str:
    from navig.messaging.notify_operator import resolve_operator_chat_id

    return str(resolve_operator_chat_id() or "")


def _token() -> str:
    from navig.messaging.secrets import resolve_telegram_bot_token

    return str(resolve_telegram_bot_token() or "")


def _webhook_secret() -> str:
    """The secret the brain's webhook was registered with (``navig lighthouse`` setup)."""
    try:
        from navig.config import get_config_manager

        return str(get_config_manager().get("telegram.webhook_secret") or "").strip()
    except Exception:  # noqa: BLE001 — unreadable config is "no secret": takeover refuses
        return ""


def _take_over_webhook(token: str, state: dict[str, Any]) -> None:
    info = _api(token, "getWebhookInfo")
    previous = str((info.get("result") or {}).get("url") or "")
    if previous:
        if not _webhook_secret():
            # Restored without its secret, the webhook would refuse every update.
            raise SystemExit(
                "refusing --takeover: this machine has no telegram.webhook_secret, "
                "so the bot's webhook could not be restored as it was"
            )
        state["previous_webhook"] = previous
        _write_state(state)
        log.info("removing webhook %s so this runner can poll", previous)
    res = _api(token, "deleteWebhook", {"drop_pending_updates": False})
    if not res.get("ok"):
        raise SystemExit(f"deleteWebhook failed: {res.get('description')}")


def _restore_webhook(token: str, state: dict[str, Any]) -> None:
    previous = str(state.get("previous_webhook") or "")
    if not previous:
        return
    payload: dict[str, Any] = {"url": previous, "allowed_updates": ALLOWED_UPDATES}
    secret = _webhook_secret()
    if secret:
        payload["secret_token"] = secret
    res = _api(token, "setWebhook", payload)
    if res.get("ok"):
        log.info("webhook restored to %s", previous)
        state.pop("previous_webhook", None)
        _write_state(state)
    else:
        log.warning("webhook restore failed (%s) — re-run `navig gateway` on the brain",
                    res.get("description"))


def _local_gateway_alive() -> bool:
    """A local brain and this runner must never both own the bot (two authorities)."""
    try:
        import socket
        from urllib.parse import urlparse

        from navig.gateway_client import gateway_base_url

        parsed = urlparse(gateway_base_url())
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8790
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except Exception:  # noqa: BLE001 — no local gateway is the expected client state
        return False


class _LoopThread:
    """An event loop that keeps running while the caller blocks on Telegram.

    A press only *schedules* its action (publish, regenerate): on a loop that runs for the
    length of one ``dispatch`` the action would stall until the next update.
    """

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="card-runner-loop", daemon=True
        )
        self._thread.start()

    def run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def close(self) -> None:
        """Let every claimed action finish, then stop the loop."""

        async def drain() -> None:
            current = asyncio.current_task()
            while pending := [t for t in asyncio.all_tasks() if t is not current]:
                await asyncio.gather(*pending, return_exceptions=True)

        try:
            self.run(drain())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._loop.close()


def main(*, once: bool = False, takeover: bool = False, quiet: bool = False) -> int:
    """Poll the bot for review-card presses.

    ``takeover`` is OPT-IN. Taking over deletes the bot's webhook, so the remote
    brain stops receiving the bot's updates for as long as this runs — and every
    message that is not a reply to a card is consumed here and dropped. That is
    only acceptable for a bot that serves nothing but review cards; on the shared
    NAVIG bot it silently cuts the operator off from the brain. Without it, the
    runner refuses while a webhook is set (exit 2) and changes nothing.
    """
    _setup_logging(quiet)
    token, target = _token(), _target()
    if not token or not target:
        log.error("Telegram is not configured (bot token / operator chat)")
        return 2
    if not takeover and _relay_linked():
        # A linked install: presses reach the brain, which records them; this
        # machine only asks for its decisions. The bot is never touched.
        return relay_loop(once=once)
    if _local_gateway_alive():
        log.error("a local NAVIG gateway is running — it owns the bot; not starting")
        return 2
    state = _read_state()
    if takeover:
        _take_over_webhook(token, state)
    else:
        info = _api(token, "getWebhookInfo")
        if (info.get("result") or {}).get("url"):
            log.error("a webhook is set; refusing to poll (use --takeover)")
            return 2

    channel = BotChannel()
    loop = _LoopThread()
    offset = int(state.get("offset") or 0)
    log.info("card runner polling (operator chat %s, offset %s)", target, offset)
    try:
        while True:
            payload: dict[str, Any] = {
                "timeout": POLL_TIMEOUT_S,
                "allowed_updates": ALLOWED_UPDATES,
            }
            if offset:
                payload["offset"] = offset
            res = _api(token, "getUpdates", payload)
            if not res.get("ok"):
                description = str(res.get("description") or "")
                log.warning("getUpdates failed: %s", description)
                if "webhook" in description.lower():
                    if not takeover:
                        log.error("a webhook is set; refusing to poll (use --takeover)")
                        return 2
                    _take_over_webhook(token, state)  # saves it first, for the restore
                if once:
                    return 1
                time.sleep(5)
                continue
            updates = res.get("result") or []
            for update in updates:
                try:
                    label = loop.run(dispatch(channel, target, update))
                    if label:
                        log.info("handled %s (update %s)", label, update.get("update_id"))
                except Exception:  # noqa: BLE001 — one bad press must not stop the loop
                    log.warning("dispatch failed", exc_info=True)
                offset = int(update.get("update_id") or 0) + 1
                state["offset"] = offset
                _write_state(state)
            if once and not updates:
                return 0
            if once:
                return 0
    except KeyboardInterrupt:
        log.info("stopping")
        return 0
    finally:
        try:
            loop.close()  # finishes the actions already claimed
        finally:
            try:
                _restore_webhook(token, state)
            except Exception:  # noqa: BLE001 — shutdown must not mask the run
                log.warning("webhook restore raised", exc_info=True)


# ── relay mode (linked installs) ─────────────────────────────────────────────
RELAY_INTERVAL_S = 5
RELAY_BACKOFF_S = 30


def _relay_linked() -> bool:
    from navig_social.social import card_relay

    return card_relay.linked()


def outcomes_path() -> Path:
    return _data_dir() / "social_card_relay_outcomes.json"


def _read_outcomes() -> dict[str, Any]:
    try:
        data = json.loads(outcomes_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_outcomes(outcomes: dict[str, Any]) -> None:
    try:
        outcomes_path().parent.mkdir(parents=True, exist_ok=True)
        outcomes_path().write_text(json.dumps(outcomes, indent=1), encoding="utf-8")
    except OSError:
        log.warning("could not persist relay outcomes", exc_info=True)


def _settle(card_id: str, outcome: dict[str, Any], path: Path | None) -> None:
    """Tell the brain how a decision ended. Raises ``RelayUnavailable`` to try again."""
    from navig_social.social import card_relay

    refresh = str(outcome.get("refresh") or "")
    if refresh and not card_relay.register_card(refresh, path):
        raise card_relay.RelayUnavailable("the new version could not be mirrored")
    # Re-registering an open card already reopens the mirror with what it now says;
    # settling after that could erase a press made in between.
    if not (refresh == card_id and outcome["state"] == "open"):
        card_relay.report(card_id, outcome["state"], outcome["result"])


async def relay_once(channel: Any, path: Path | None = None) -> int:
    """Carry out every decision the brain holds for this machine. Returns how many."""
    from navig_social.social import card_relay

    done = 0
    for decision in card_relay.fetch_decisions():
        card_id = str(decision["id"])
        key = "|".join(str(decision.get(k) or "") for k in ("id", "action", "text"))
        outcomes = _read_outcomes()
        outcome = outcomes.get(key)
        if outcome is None:  # not carried out yet; otherwise only the report is missing
            try:
                state, result = await card_relay.carry_out(decision, channel, path)
            except Exception as exc:  # noqa: BLE001 — one card must not stop the others
                log.warning("decision %s failed", decision, exc_info=True)
                state, result = "open", f"not done: {type(exc).__name__}: {exc}"
            refresh = card_relay.refresh_target(decision, state, result, path)
            outcome = {"state": state, "result": result, "refresh": refresh}
            outcomes[key] = outcome
            _write_outcomes(outcomes)
            log.info("card %s: %s → %s", card_id, decision.get("action"), state)
            done += 1
        try:
            _settle(card_id, outcome, path)
        except card_relay.RelayUnavailable as exc:
            # The brain's mirror stays "running" until a later pass reaches it.
            log.warning("could not report card %s: %s", card_id, exc)
            continue
        outcomes.pop(key, None)
        _write_outcomes(outcomes)
    return done


def relay_loop(*, once: bool = False) -> int:
    from navig_social.social import card_relay

    channel = BotChannel()
    loop = asyncio.new_event_loop()
    log.info("card runner in relay mode (asks the brain for decisions)")
    try:
        while True:
            try:
                loop.run_until_complete(relay_once(channel))
                wait = RELAY_INTERVAL_S
            except card_relay.RelayUnavailable as exc:
                log.warning("brain unavailable: %s", exc)
                if once:
                    return 1
                wait = RELAY_BACKOFF_S
            if once:
                return 0
            time.sleep(wait)
    except KeyboardInterrupt:
        log.info("stopping")
        return 0
    finally:
        loop.close()


if __name__ == "__main__":  # pragma: no cover — CLI entry
    import argparse

    parser = argparse.ArgumentParser(description="Review-card runner (polling, no daemon)")
    parser.add_argument("--once", action="store_true", help="drain pending updates and exit")
    parser.add_argument("--takeover", action="store_true",
                        help="delete the webhook and poll (only for a cards-only bot)")
    parser.add_argument("--no-takeover", action="store_true",
                        help="refuse if a webhook is set (the default; kept for old callers)")
    parser.add_argument("--quiet", action="store_true", help="log to file only")
    args = parser.parse_args()
    raise SystemExit(main(once=args.once, takeover=args.takeover and not args.no_takeover,
                          quiet=args.quiet))
