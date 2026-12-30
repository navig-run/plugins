"""Proactive companion — the part that speaks without being asked.

Sources, all read through public seams and all optional:

* **Notifications** (`navig.notify.feed`) — a new sale is a reason to say
  something about money; a new message is context.
* **Events** — a small built-in calendar (Halloween, New Year, Christmas,
  Valentine's, March 8, …). `events` lines are generated before/on the day.
* **Work** — the git checkout in the current directory (latest commit, dirty
  files) so the companion knows what you are on and can hint.
* **Health** — hydration / eyes / back reminders on a longer interval.
* **Thoughts** — an optional LLM line grounded in the gathered context.

Everything is governed by a JSON config and a separate state file, so the
engine is inspectable and the scheduler is just `proactive tick` every N
minutes. Nothing spoken is invented: the LLM gets only the rendered context,
and a failed LLM falls back to curated lines in the operator's language.

Voice: the config can name provider/voice; otherwise the operator's OBS show
voice for that language (`obs.show.say_voices`, see navig-obs) is used, then
navig-audio's default. Paid voices obey navig-audio's policy/budget.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import context as ctx
from . import obs as obs_mod
from . import voice as voice_mod

from navig.core.proc_text import console_encoding

HOME = Path.home() / ".navig" / "companion"
CONFIG_PATH = HOME / "proactive.json"
STATE_PATH = HOME / "proactive-state.json"

LANGS = ("en", "fr", "ru")

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "interval_minutes": 45,
    "language": "en",
    "quiet_hours": {"start": "23:00", "end": "07:30"},
    "health_interval_minutes": 90,
    "chance": 0.6,
    "provider": "",
    "voice": "",
    "obs": False,
    "categories": {
        "events": True,
        "money": True,
        "work": True,
        "health": True,
        "thoughts": True,
    },
}

#: Events worth a line. month/day; `soon_days` controls how early we mention it.
EVENTS: tuple[tuple[int, int, str, dict[str, str]], ...] = (
    (10, 31, "halloween", {
        "en": "It's Halloween. Dress the ordinary up as something uncanny for one evening.",
        "fr": "C'est Halloween. Déguise l'ordinaire en quelque chose d'étrange, juste un soir.",
        "ru": "Сегодня Хэллоуин. Наряди обыденность во что-то жуткое — хотя бы на один вечер.",
    }),
    (1, 1, "new-year", {
        "en": "New year, same you, cleaner edges. One small system changed is enough.",
        "fr": "Nouvelle année, même toi, des bords plus nets. Un petit système changé suffit.",
        "ru": "Новый год — тот же ты, только с более чистыми краями. Достаточно изменить одну маленькую систему.",
    }),
    (12, 25, "christmas", {
        "en": "Christmas. Put the work down long enough to actually enjoy the people around you.",
        "fr": "Noël. Pose le travail assez longtemps pour profiter vraiment des gens autour de toi.",
        "ru": "Рождество. Отложи работу так надолго, чтобы по-настоящему порадоваться людям рядом.",
    }),
    (2, 14, "valentine", {
        "en": "Valentine's. Send one message to someone who matters more than your backlog.",
        "fr": "Saint-Valentin. Envoie un message à quelqu'un qui compte plus que ta liste de tâches.",
        "ru": "День святого Валентина. Напиши тому, кто важнее твоего списка задач.",
    }),
    (3, 8, "womens-day", {
        "en": "March 8. Say something warm to the women who make your days lighter.",
        "fr": "Le 8 mars. Dis quelque chose de chaleureux aux femmes qui allègent tes journées.",
        "ru": "8 марта. Скажи что-то тёплое женщинам, которые делают твои дни светлее.",
    }),
    (5, 1, "may-day", {
        "en": "First of May. A short walk outside is a better upgrade than another tab.",
        "fr": "Premier mai. Une courte marche dehors vaut mieux qu'un onglet de plus.",
        "ru": "Первое мая. Короткая прогулка на улице лучше ещё одной вкладки.",
    }),
)

EVENT_LABELS: dict[str, dict[str, str]] = {
    "halloween": {"en": "Halloween", "fr": "Halloween", "ru": "Хэллоуин"},
    "new-year": {"en": "New Year", "fr": "Nouvel An", "ru": "Новый год"},
    "christmas": {"en": "Christmas", "fr": "Noël", "ru": "Рождество"},
    "valentine": {"en": "Valentine's Day", "fr": "Saint-Valentin", "ru": "День святого Валентина"},
    "womens-day": {"en": "March 8", "fr": "le 8 mars", "ru": "8 марта"},
    "may-day": {"en": "May Day", "fr": "le 1er mai", "ru": "Первое мая"},
}

MONEY_TEMPLATES: dict[str, tuple[str, str]] = {
    "en": (
        "A sale just landed{amount}. Money is a quiet signal that your work reached someone. Keep going.",
        "A new sale{amount}. Let yourself feel that for a second — then keep making the thing worth buying.",
    ),
    "fr": (
        "Une vente vient de tomber{amount}. L'argent est un signal discret que ton travail a atteint quelqu'un. Continue.",
        "Nouvelle vente{amount}. Ressens-le une seconde — puis continue à mériter cet achat.",
    ),
    "ru": (
        "Новая продажа{amount}. Деньги — тихий сигнал, что твоя работа дошла до человека. Продолжай.",
        "Новая продажа{amount}. Почувствуй это на секунду — и снова делай то, что стоит покупать.",
    ),
}

HEALTH_TEMPLATES: dict[str, tuple[str, ...]] = {
    "en": (
        "Water. Eyes off the screen for twenty seconds, then back.",
        "Stand up, roll the shoulders back, breathe once slowly. The bug will wait.",
        "A short break now is cheaper than a long one later. Walk to the window.",
    ),
    "fr": (
        "De l'eau. Vingt secondes les yeux ailleurs, puis on reprend.",
        "Lève-toi, roule les épaules en arrière, respire lentement. Le bug attendra.",
        "Une courte pause maintenant coûte moins qu'une longue plus tard.",
    ),
    "ru": (
        "Вода. Двадцать секунд не смотреть в экран, потом обратно.",
        "Встань, отведи плечи назад, сделай один медленный вдох. Баг подождёт.",
        "Короткая пауза сейчас дешевле долгой потом.",
    ),
}

WORK_TEMPLATES: dict[str, tuple[str, ...]] = {
    "en": (
        "You've been moving {subject} forward. One honest commit beats a clever plan.",
        "I see work on {subject}. Keep the scope small and the next step obvious.",
    ),
    "fr": (
        "Tu fais avancer {subject}. Un commit honnête vaut mieux qu'un plan brillant.",
        "Je vois du travail sur {subject}. Garde le périmètre petit et le prochain pas évident.",
    ),
    "ru": (
        "Ты двигаешь {subject}. Один честный коммит лучше умного плана.",
        "Вижу работу над {subject}. Держи масштаб маленьким, а следующий шаг — очевидным.",
    ),
}

THOUGHTS_TEMPLATES: dict[str, tuple[str, ...]] = {
    "en": ("A small honest step today will still be real tomorrow.", "Make the next move obvious, then take it."),
    "fr": ("Un petit pas honnête aujourd'hui sera encore réel demain.", "Rends le prochain geste évident, puis fais-le."),
    "ru": ("Маленький честный шаг сегодня останется настоящим и завтра.", "Сделай следующий шаг очевидным и сделай его."),
}

_SALE_RE = re.compile(r"(?i)(sale|sold|order|purchase|store|оплат|продаж|покупк|vente|achat)")
_AMOUNT_RE = re.compile(r"(?:[$€£]\s?([0-9][0-9.,]*)|([0-9][0-9.,]*)\s?(?:USD|EUR|RUB|\$|€|€))")


def _now() -> datetime:
    return datetime.now()


def load_config() -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        _merge(cfg, raw)
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def load_state() -> dict[str, Any]:
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def _parse_window(value: str, fallback: str) -> tuple[int, int]:
    try:
        hour, minute = (int(part) for part in str(value).split(":", 1))
        return hour, minute
    except (TypeError, ValueError):
        hour, minute = (int(part) for part in fallback.split(":", 1))
        return hour, minute


def in_quiet_hours(now: datetime, cfg: dict[str, Any]) -> bool:
    start = _parse_window(cfg.get("quiet_hours", {}).get("start", "23:00"), "23:00")
    end = _parse_window(cfg.get("quiet_hours", {}).get("end", "07:30"), "07:30")
    current = (now.hour, now.minute)
    if start == end:
        return False
    if start < end:
        return start <= current < end
    return current >= start or current < end


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _notification_id(item: dict[str, Any]) -> str:
    return str(item.get("id") or f"{item.get('type')}:{item.get('created_at')}:{item.get('title')}")


def _money_amount(blob: str) -> str:
    match = _AMOUNT_RE.search(blob)
    if not match:
        return ""
    amount = match.group(1) or match.group(2) or ""
    return f" — {amount}" if amount else ""


def _holiday_lang(lang: str) -> str:
    return lang if lang in LANGS else "en"


def upcoming_event(now: date, window_days: int = 0) -> tuple[str, dict[str, str], int] | None:
    """(event id, greetings, days_until) for today or within window_days."""
    for month, day, event_id, greetings in EVENTS:
        try:
            when = date(now.year, month, day)
        except ValueError:
            continue
        days = (when - now).days
        if 0 <= days <= window_days:
            return event_id, greetings, days
    return None


def _sale_from_notifications(
    cfg: dict[str, Any], state: dict[str, Any]
) -> tuple[str | None, list[str]]:
    seen = set(state.get("seen_notifications") or [])
    new_ids: list[str] = []
    sale: str | None = None
    for item in ctx.notifications(limit=30, unread_only=False):
        ident = _notification_id(item)
        if ident in seen:
            continue
        new_ids.append(ident)
        blob = f"{item.get('title', '')} {item.get('body', '')}"
        if sale is None and _SALE_RE.search(blob):
            sale = blob
    state["seen_notifications"] = list(dict.fromkeys((state.get("seen_notifications") or []) + new_ids))[-200:]
    return sale, new_ids


def _git_context(cwd: Path | None = None) -> tuple[str, int] | None:
    """(latest commit subject, changed-file count) for the current checkout."""
    cwd = cwd or Path.cwd()
    try:
        subject = subprocess.run(
            ["git", "-C", str(cwd), "log", "-1", "--format=%s"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(cwd), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        ).stdout
        changed = len([line for line in status.splitlines() if line.strip()])
        if subject or changed:
            return subject or "this workspace", changed
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _obs_voice(lang: str) -> tuple[str | None, str | None]:
    """The operator's OBS show voice for this language, if configured."""
    try:
        from navig.config import get_config_manager

        raw = get_config_manager().get_live("obs.show.say_voices", None)
        if isinstance(raw, str):
            raw = json.loads(raw)
        if isinstance(raw, dict):
            entry = raw.get(lang) if isinstance(raw.get(lang), dict) else None
            if isinstance(entry, dict):
                return str(entry.get("provider") or ""), str(entry.get("voice") or "")
    except Exception:
        pass
    return None, None


def _compose_llm(lang: str, category: str, facts: str) -> str | None:
    """Short, language-correct line from the model; None when unavailable."""
    try:
        from navig.llm.generate import run_llm
    except ImportError:
        return None
    language = {"en": "English", "fr": "French", "ru": "Russian"}.get(lang, lang)
    system = (
        "You are NAVIG's voice companion. Say ONE short line in "
        f"{language}, at most 30 words, warm and specific. Use only the supplied "
        "facts; never invent names, amounts, events or deadlines. No markdown, "
        "no lists, no emoji. Sound like a calm operator who notices things."
    )
    user = f"Category: {category}\nFacts:\n{facts}"
    try:
        result = run_llm(
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            mode="chat",
            temperature=0.8,
            max_tokens=120,
        )
        text = str(getattr(result, "content", "") or "").strip()
        return text or None
    except Exception:
        return None


@dataclass
class Line:
    category: str
    text: str
    lang: str
    provider: str | None = None
    voice: str | None = None


def choose_line(now: datetime, cfg: dict[str, Any], state: dict[str, Any]) -> Line | None:
    lang = _holiday_lang(str(cfg.get("language") or "en"))
    cats = cfg.get("categories") or {}
    facts: list[str] = []
    category: str | None = None
    fallback: str | None = None

    # 1) a new sale — the strongest reason to say something.
    if cats.get("money", True):
        sale, _ = _sale_from_notifications(cfg, state)
        if sale:
            amount = _money_amount(sale)
            variants = MONEY_TEMPLATES.get(lang, MONEY_TEMPLATES["en"])
            fallback = variants[0].format(amount=amount)
            facts.append(f"New sale notification: {sale[:300]}")
            category = "money"

    # 2) a holiday today or within the next 3 days.
    if category is None and cats.get("events", True):
        event = upcoming_event(now.date(), window_days=10)
        if event:
            event_id, greetings, days = event
            label = EVENT_LABELS.get(event_id, {}).get(lang, event_id)
            greeting = greetings.get(lang) or greetings.get("en") or ""
            when = "today" if days == 0 else f"in {days} days"
            facts.append(f"Upcoming event: {label} ({when}). Curated line: {greeting}")
            fallback = greeting if days == 0 else (
                {"en": f"{label} is in {days} days — a good excuse for one small, playful thing.",
                 "fr": f"{label}, c'est dans {days} jours — une bonne excuse pour une petite chose ludique.",
                 "ru": f"{label} через {days} дней — хороший повод сделать что-то маленькое и забавное."}
                .get(lang, f"{label} is in {days} days.")
            )
            category = "events"

    # 3) health nudge on a longer cadence.
    if category is None and cats.get("health", True):
        last_health = _iso(state.get("last_health"))
        interval = int(cfg.get("health_interval_minutes") or 90)
        if last_health is None or now - last_health >= timedelta(minutes=interval):
            choices = HEALTH_TEMPLATES.get(lang, HEALTH_TEMPLATES["en"])
            fallback = choices[now.minute % len(choices)]
            facts.append("Health reminder: hydration / posture / screen break.")
            category = "health"

    # 4) work awareness.
    if category is None and cats.get("work", True):
        git = _git_context()
        if git:
            subject, changed = git
            last_git = state.get("last_git") or ""
            if last_git != subject:
                variants = WORK_TEMPLATES.get(lang, WORK_TEMPLATES["en"])
                fallback = variants[0].format(subject=subject[:80])
                facts.append(f"Recent work: {subject}. {changed} changed file(s) in the working tree.")
                category = "work"

    # 5) a small grounded thought, when the dice agree.
    if category is None and cats.get("thoughts", True):
        if now.timestamp() % 100 / 100 < float(cfg.get("chance") or 0.6):
            choices = THOUGHTS_TEMPLATES.get(lang, THOUGHTS_TEMPLATES["en"])
            fallback = choices[(now.hour + now.minute) % len(choices)]
            category = "thoughts"
            facts.append("No urgent event. A short grounded thought is enough.")

    if category is None:
        return None

    text = _compose_llm(lang, category, "\n".join(facts)) if facts else None
    if not text:
        text = fallback or ""
    text = " ".join(text.split())
    if not text or len(text) < 8:
        return None
    if text in (state.get("recent_messages") or [])[-10:]:
        return None

    provider, voice = (cfg.get("provider") or None), (cfg.get("voice") or None)
    if not provider:
        provider, voice = _obs_voice(lang)
    if not provider and not voice:
        provider, voice = None, None
    if provider == "":
        provider = None
    return Line(category=category, text=text, lang=lang, provider=provider, voice=voice or None)


def preview(*, category: str | None = None, obs: bool | None = None) -> Line | None:
    cfg = load_config()
    state = load_state()
    if category:
        cfg.setdefault("categories", {})
        for key in cfg["categories"]:
            cfg["categories"][key] = key == category
    line = choose_line(_now(), cfg, state)
    if line and obs:
        obs_mod.say(line.text, tone="info", lang=line.lang)
    return line


def due(cfg: dict[str, Any], state: dict[str, Any], now: datetime) -> bool:
    if not cfg.get("enabled"):
        return False
    if in_quiet_hours(now, cfg):
        return False
    last = _iso(state.get("last_run"))
    interval = max(5, int(cfg.get("interval_minutes") or 45))
    return last is None or now - last >= timedelta(minutes=interval)


def tick(*, force: bool = False, play: bool = True, obs: bool | None = None) -> Line | None:
    cfg = load_config()
    state = load_state()
    now = _now()
    if not force and not due(cfg, state, now):
        return None

    line = choose_line(now, cfg, state)
    state["last_run"] = now.isoformat(timespec="seconds")
    if line:
        state["last_spoken"] = now.isoformat(timespec="seconds")
        if line.category == "health":
            state["last_health"] = now.isoformat(timespec="seconds")
        git = _git_context()
        if git:
            state["last_git"] = git[0]
        state["recent_messages"] = list((state.get("recent_messages") or []) + [line.text])[-20:]
        save_state(state)
        try:
            if (cfg.get("obs") if obs is None else obs):
                obs_mod.say(line.text, tone="info", lang=line.lang)
            else:
                voice_mod.speak(
                    line.text,
                    provider=line.provider,
                    voice=line.voice,
                    lang=line.lang,
                    play=play,
                )
        except Exception:
            pass  # text is the contract; audio failure must not lose the line
    else:
        save_state(state)
    return line


def set_config(patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    _merge(cfg, patch)
    save_config(cfg)
    return cfg


def status() -> dict[str, Any]:
    cfg = load_config()
    state = load_state()
    return {"config": cfg, "state": state, "config_path": str(CONFIG_PATH), "state_path": str(STATE_PATH)}


def _pythonw() -> str:
    import sys

    candidate = Path(sys.executable).with_name("pythonw.exe")
    return str(candidate if candidate.is_file() else sys.executable)


CRON_TASK = "NAVIG Companion"


def install_cron(interval_minutes: int = 15) -> str:
    """Register a per-user Windows Scheduled Task running `proactive tick`."""
    command = f'"{_pythonw()}" -m navig companion proactive tick'
    subprocess.run(
        [
            "schtasks",
            "/Create",
            "/TN",
            CRON_TASK,
            "/SC",
            "MINUTE",
            "/MO",
            str(max(5, int(interval_minutes))),
            "/TR",
            command,
            "/F",
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding=console_encoding(),
        errors="replace",
        timeout=30,
    )
    return f"scheduled task '{CRON_TASK}' every {interval_minutes} min: {command}"


def remove_cron() -> str:
    subprocess.run(
        ["schtasks", "/Delete", "/TN", CRON_TASK, "/F"],
        check=False,
        capture_output=True,
        text=True,
        encoding=console_encoding(),
        errors="replace",
        timeout=30,
    )
    return f"removed scheduled task '{CRON_TASK}'"




