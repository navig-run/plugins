"""Localised replies and formatting for the voice skills (English, French, Russian).

Every reply template exists in all three languages; a test enforces that so a
half-translated skill cannot ship. Templates use ``str.format`` placeholders and
are looked up by key:

    from navig_voice.i18n import t
    t("home_on", "fr", device="la lampe du bureau")

Formatting helpers (:func:`format_duration`, :func:`format_clock`,
:func:`format_date`) are shared by the skills and the CLI so a timer reads the
same whether it is spoken or printed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

LANGUAGES: tuple[str, ...] = ("en", "fr", "ru")
DEFAULT_LANGUAGE = "en"

#: What a user can say, per language — used in help and in the unknown-intent reply.
EXAMPLES: dict[str, tuple[str, ...]] = {
    "en": (
        "turn on the desk lamp",
        "set the desk lamp to 40 percent",
        "start the vacuum",
        "set a timer for 5 minutes",
        "set an alarm for 7:30",
        "home status",
        "what time is it",
    ),
    "fr": (
        "allume la lampe du bureau",
        "règle la lampe du bureau à 40 pour cent",
        "démarre l'aspirateur",
        "mets un minuteur de 5 minutes",
        "mets un réveil à 7h30",
        "statut de la maison",
        "quelle heure est-il",
    ),
    "ru": (
        "включи лампу",
        "установи яркость лампы на 40",
        "запусти пылесос",
        "поставь таймер на 5 минут",
        "поставь будильник на 7:30",
        "статус дома",
        "который час",
    ),
}

TEMPLATES: dict[str, dict[str, str]] = {
    # ── general ──────────────────────────────────────────────────────────
    "empty_hearing": {
        "en": "I didn't catch that. Try again, a little closer to the microphone.",
        "fr": "Je n'ai pas compris. Réessayez, un peu plus près du microphone.",
        "ru": "Я не расслышал. Повторите, пожалуйста, ближе к микрофону.",
    },
    "unknown": {
        "en": "I didn't understand '{text}'. {examples}",
        "fr": "Je n'ai pas compris '{text}'. {examples}",
        "ru": "Я не понял '{text}'. {examples}",
    },
    "unknown_hint": {
        "en": "Try for example: {examples}.",
        "fr": "Essayez par exemple : {examples}.",
        "ru": "Попробуйте, например: {examples}.",
    },
    "help": {
        "en": (
            "I run locally on this machine. I can turn devices on, off or toggle them, "
            "set brightness, colour or temperature, run the vacuum, set and list timers "
            "and alarms, read the home status and tell the time. {examples}"
        ),
        "fr": (
            "Je tourne en local sur cette machine. Je peux allumer, éteindre ou basculer "
            "un appareil, régler la luminosité, la couleur ou la température, lancer "
            "l'aspirateur, poser et lister des minuteurs et des réveils, lire le statut "
            "de la maison et donner l'heure. {examples}"
        ),
        "ru": (
            "Я работаю локально на этой машине. Я могу включать и выключать приборы, "
            "переключать их, задавать яркость, цвет и температуру, запускать пылесос, "
            "ставить и показывать таймеры и будильники, читать статус дома и называть "
            "время. {examples}"
        ),
    },
    "identity": {
        "en": (
            "I'm {name} — a local voice stack running on this machine. The wake word, "
            "speech recognition, the intent rules and the speech output all run here; "
            "no cloud assistant is in the loop. Anything I cannot do locally, I say so "
            "instead of pretending."
        ),
        "fr": (
            "Je suis {name} — une pile vocale locale qui tourne sur cette machine. Le mot "
            "d'éveil, la reconnaissance vocale, les règles d'intention et la synthèse "
            "vocale tournent ici ; aucun assistant cloud n'intervient. Ce que je ne peux "
            "pas faire en local, je le dis au lieu de faire semblant."
        ),
        "ru": (
            "Я {name} — локальный голосовой стек на этой машине. Слово активации, "
            "распознавание речи, правила намерений и синтез речи работают здесь, без "
            "облачного ассистента. Если что-то нельзя сделать локально, я честно скажу."
        ),
    },
    "greeting": {
        "en": "Hi. What can I do?",
        "fr": "Bonjour. Que puis-je faire ?",
        "ru": "Привет. Чем помочь?",
    },
    "greeting_morning": {"en": "Good morning.", "fr": "Bonjour.", "ru": "Доброе утро."},
    "greeting_afternoon": {
        "en": "Good afternoon.",
        "fr": "Bon après-midi.",
        "ru": "Добрый день.",
    },
    "greeting_evening": {"en": "Good evening.", "fr": "Bonsoir.", "ru": "Добрый вечер."},
    "greeting_night": {"en": "Good night.", "fr": "Bonne nuit.", "ru": "Доброй ночи."},
    "thanks": {
        "en": "Any time.",
        "fr": "Avec plaisir.",
        "ru": "Пожалуйста.",
    },
    # ── home ─────────────────────────────────────────────────────────────
    "home_on": {
        "en": "Okay, turned on the {device}.",
        "fr": "C'est fait, j'allume {device}.",
        "ru": "Готово, включаю {device}.",
    },
    "home_off": {
        "en": "Okay, turned off the {device}.",
        "fr": "C'est fait, j'éteins {device}.",
        "ru": "Готово, выключаю {device}.",
    },
    "home_toggle": {
        "en": "Okay, toggled the {device}.",
        "fr": "C'est fait, je bascule {device}.",
        "ru": "Готово, переключаю {device}.",
    },
    "home_set": {
        "en": "Okay, set the {device} {attribute} to {value}.",
        "fr": "C'est fait, {attribute} de {device} réglée à {value}.",
        "ru": "Готово, {attribute} для {device}: {value}.",
    },
    "home_climate": {
        "en": "Okay, set {attribute} on the {device} to {value}.",
        "fr": "C'est fait, {attribute} de {device} réglé à {value}.",
        "ru": "Готово, {attribute} для {device}: {value}.",
    },
    "home_vacuum": {
        "en": "Okay, the vacuum will {action}.",
        "fr": "C'est fait, l'aspirateur va {action}.",
        "ru": "Готово: пылесос {action}.",
    },
    "home_scene": {
        "en": "Okay, running the {scene} scene.",
        "fr": "C'est fait, je lance la scène {scene}.",
        "ru": "Готово, запускаю сцену {scene}.",
    },
    "home_device_required": {
        "en": "Which device? Name it, for example the desk lamp.",
        "fr": "Quel appareil ? Nommez-le, par exemple la lampe du bureau.",
        "ru": "Какой прибор? Назовите его, например лампа.",
    },
    "home_missing": {
        "en": (
            "The home control plugin isn't installed, so I can't reach your devices yet. "
            "Install navig-home, add your devices with navig home add, then ask again."
        ),
        "fr": (
            "Le plugin de contrôle de la maison n'est pas installé : je ne peux pas "
            "encore joindre vos appareils. Installez navig-home, ajoutez vos appareils "
            "avec navig home add, puis redemandez."
        ),
        "ru": (
            "Плагин управления домом не установлен, поэтому я пока не вижу приборы. "
            "Установите navig-home, добавьте приборы через navig home add и повторите."
        ),
    },
    "home_failed": {
        "en": "I couldn't {what}. {detail}",
        "fr": "Je n'ai pas pu {what}. {detail}",
        "ru": "Не удалось {what}. {detail}",
    },
    "home_no_vacuum": {
        "en": (
            "I couldn't find a vacuum in the home inventory. Add it with navig home add, "
            "then try again."
        ),
        "fr": (
            "Je n'ai pas trouvé d'aspirateur dans l'inventaire. Ajoutez-le avec "
            "navig home add, puis réessayez."
        ),
        "ru": (
            "Я не нашёл пылесос в списке приборов. Добавьте его через navig home add "
            "и повторите."
        ),
    },
    "attribute_brightness": {"en": "brightness", "fr": "la luminosité", "ru": "яркость"},
    "attribute_temp": {
        "en": "colour temperature",
        "fr": "la température de couleur",
        "ru": "цветовую температуру",
    },
    "attribute_color": {"en": "colour", "fr": "la couleur", "ru": "цвет"},
    "attribute_target_temp": {"en": "temperature", "fr": "la température", "ru": "температуру"},
    "attribute_mode": {"en": "mode", "fr": "le mode", "ru": "режим"},
    "attribute_fan": {"en": "fan", "fr": "la ventilation", "ru": "вентилятор"},
    "vacuum_start": {"en": "start cleaning", "fr": "commencer à nettoyer", "ru": "начать уборку"},
    "vacuum_pause": {"en": "pause", "fr": "se mettre en pause", "ru": "встать на паузу"},
    "vacuum_stop": {"en": "stop", "fr": "s'arrêter", "ru": "остановиться"},
    "vacuum_dock": {
        "en": "go back to its dock",
        "fr": "retourner à sa base",
        "ru": "вернуться на базу",
    },
    "vacuum_spot": {
        "en": "spot clean",
        "fr": "faire un nettoyage ciblé",
        "ru": "убрать участок",
    },
    "vacuum_locate": {
        "en": "make a sound so you can find it",
        "fr": "émettre un son pour le localiser",
        "ru": "подать звук, чтобы его найти",
    },
    # ── timers ───────────────────────────────────────────────────────────
    "timers_set": {
        "en": "Timer set for {duration}.",
        "fr": "Minuteur réglé pour {duration}.",
        "ru": "Таймер установлен на {duration}.",
    },
    "timers_none": {
        "en": "No timers are running.",
        "fr": "Aucun minuteur en cours.",
        "ru": "Таймеров нет.",
    },
    "timers_heading": {
        "en": "Timers running:",
        "fr": "Minuteurs en cours :",
        "ru": "Активные таймеры:",
    },
    "timers_entry": {
        "en": "{label}: {remaining} left.",
        "fr": "{label} : {remaining} restantes.",
        "ru": "{label}: осталось {remaining}.",
    },
    "timers_cancelled": {
        "en": "Cancelled {count} timer(s).",
        "fr": "{count} minuteur(s) annulé(s).",
        "ru": "Отменено таймеров: {count}.",
    },
    "timers_cancel_none": {
        "en": "No timer matched.",
        "fr": "Aucun minuteur ne correspond.",
        "ru": "Таймер не найден.",
    },
    "timers_due": {
        "en": "Time's up: {label}.",
        "fr": "C'est l'heure : {label}.",
        "ru": "Время вышло: {label}.",
    },
    "reminders_none": {
        "en": "There are no reminders.",
        "fr": "Aucun rappel.",
        "ru": "Напоминаний нет.",
    },
    "reminders_which": {
        "en": "Which one: {names}?",
        "fr": "Lequel : {names} ?",
        "ru": "Какое из них: {names}?",
    },
    "reminders_cancelled": {
        "en": "Reminder cancelled: {names}.",
        "fr": "Rappel annulé : {names}.",
        "ru": "Напоминание отменено: {names}.",
    },
    "timers_how_long": {"en": "For how long?", "fr": "Pour combien de temps ?", "ru": "На сколько?"},
    "alarms_when": {"en": "For what time?", "fr": "Pour quelle heure ?", "ru": "На какое время?"},
    "timers_due_plain": {
        "en": "Your timer is done.",
        "fr": "Votre minuteur est terminé.",
        "ru": "Таймер сработал.",
    },
    "timers_invalid": {
        "en": "I couldn't read that duration. Say something like five minutes, or 90 seconds.",
        "fr": "Je n'ai pas lu de durée. Dites par exemple cinq minutes, ou 90 secondes.",
        "ru": "Я не понял длительность. Скажите, например, пять минут или 90 секунд.",
    },
    # ── alarms ───────────────────────────────────────────────────────────
    "alarms_set": {
        "en": "Alarm set for {time}{repeat}.",
        "fr": "Réveil réglé pour {time}{repeat}.",
        "ru": "Будильник установлен на {time}{repeat}.",
    },
    "alarms_day_0": {"en": " today", "fr": " aujourd'hui", "ru": " сегодня"},
    "alarms_day_1": {"en": " tomorrow", "fr": " demain", "ru": " завтра"},
    "alarms_day_2": {"en": " the day after tomorrow", "fr": " après-demain", "ru": " послезавтра"},
    "alarms_weekday_0": {"en": " on Monday", "fr": " lundi", "ru": " в понедельник"},
    "alarms_weekday_1": {"en": " on Tuesday", "fr": " mardi", "ru": " во вторник"},
    "alarms_weekday_2": {"en": " on Wednesday", "fr": " mercredi", "ru": " в среду"},
    "alarms_weekday_3": {"en": " on Thursday", "fr": " jeudi", "ru": " в четверг"},
    "alarms_weekday_4": {"en": " on Friday", "fr": " vendredi", "ru": " в пятницу"},
    "alarms_weekday_5": {"en": " on Saturday", "fr": " samedi", "ru": " в субботу"},
    "alarms_weekday_6": {"en": " on Sunday", "fr": " dimanche", "ru": " в воскресенье"},
    "alarms_past": {
        "en": "That time is already over today.",
        "fr": "Cette heure est déjà passée aujourd'hui.",
        "ru": "Это время сегодня уже прошло.",
    },
    "alarms_daily": {"en": " every day", "fr": " chaque jour", "ru": " каждый день"},
    "alarms_none": {
        "en": "No alarms are set.",
        "fr": "Aucun réveil réglé.",
        "ru": "Будильников нет.",
    },
    "alarms_heading": {
        "en": "Alarms set:",
        "fr": "Réveils réglés :",
        "ru": "Будильники:",
    },
    "alarms_entry": {
        "en": "{label}: {time}.",
        "fr": "{label} : {time}.",
        "ru": "{label}: {time}.",
    },
    "alarms_cancelled": {
        "en": "Cancelled {count} alarm(s).",
        "fr": "{count} réveil(s) annulé(s).",
        "ru": "Отменено будильников: {count}.",
    },
    "alarms_cancel_none": {
        "en": "No alarm matched.",
        "fr": "Aucun réveil ne correspond.",
        "ru": "Будильник не найден.",
    },
    "alarms_due": {
        "en": "Alarm: {label}. It's {time}.",
        "fr": "Réveil : {label}. Il est {time}.",
        "ru": "Будильник: {label}. Сейчас {time}.",
    },
    "alarms_due_plain": {
        "en": "Alarm. It's {time}.",
        "fr": "Réveil. Il est {time}.",
        "ru": "Будильник. Сейчас {time}.",
    },
    "alarms_invalid": {
        "en": "I couldn't read that time. Say something like 7:30, or 7:30 pm.",
        "fr": "Je n'ai pas lu d'heure. Dites par exemple 7h30, ou 19h30.",
        "ru": "Я не понял время. Скажите, например, 7:30 или 19:30.",
    },
    # ── status ───────────────────────────────────────────────────────────
    "status_summary": {
        "en": "Home: {devices} device(s), {reachable} responding.{extra}",
        "fr": "Maison : {devices} appareil(s), {reachable} joignable(s).{extra}",
        "ru": "Дом: приборов {devices}, отвечают {reachable}.{extra}",
    },
    "status_extra_vacuum": {
        "en": " Vacuum: {state}.",
        "fr": " Aspirateur : {state}.",
        "ru": " Пылесос: {state}.",
    },
    "status_extra_climate": {
        "en": " Climate: {state}.",
        "fr": " Climat : {state}.",
        "ru": " Климат: {state}.",
    },
    "status_extra_providers": {
        "en": " {ready} of {total} providers ready.",
        "fr": " {ready} fournisseurs sur {total} prêts.",
        "ru": " Готовы {ready} из {total} провайдеров.",
    },
    "status_none": {
        "en": "No devices are in the home inventory yet. Add one with navig home add.",
        "fr": "Aucun appareil dans l'inventaire. Ajoutez-en un avec navig home add.",
        "ru": "В списке приборов пусто. Добавьте прибор через navig home add.",
    },
    "status_missing": {
        "en": (
            "The home control plugin isn't installed, so I can't read the house. "
            "Install navig-home first."
        ),
        "fr": (
            "Le plugin de contrôle de la maison n'est pas installé : je ne peux pas lire "
            "la maison. Installez navig-home d'abord."
        ),
        "ru": (
            "Плагин управления домом не установлен, поэтому я не вижу дом. "
            "Сначала установите navig-home."
        ),
    },
    "status_failed": {
        "en": "I couldn't read the home status. {detail}",
        "fr": "Je n'ai pas pu lire le statut de la maison. {detail}",
        "ru": "Не удалось прочитать статус дома. {detail}",
    },
    # ── time ─────────────────────────────────────────────────────────────
    "time_now": {
        "en": "It's {time}.",
        "fr": "Il est {time}.",
        "ru": "Сейчас {time}.",
    },
    "time_date": {
        "en": "Today is {date}.",
        "fr": "Nous sommes le {date}.",
        "ru": "Сегодня {date}.",
    },
    # ── persona / profile ────────────────────────────────────────────────
    "greeting_question": {
        "en": "What can I do?",
        "fr": "Que puis-je faire ?",
        "ru": "Чем помочь?",
    },
    "profile_set_name": {
        "en": "Okay, I'll call you {name}.",
        "fr": "D'accord, je vous appelle {name}.",
        "ru": "Хорошо, буду звать вас {name}.",
    },
    # ── plan / confirmation ──────────────────────────────────────────────
    "state_error": {
        "en": "I couldn't read my local state. {detail}",
        "fr": "Je n'ai pas pu lire mon état local. {detail}",
        "ru": "Не удалось прочитать локальное состояние. {detail}",
    },
    "confirm_suffix": {
        "en": "Say confirm to go ahead, or run: {command}",
        "fr": "Dites « confirmez » pour lancer, ou exécutez : {command}",
        "ru": "Скажите «подтверждаю» или выполните: {command}",
    },
    "confirm_unknown": {
        "en": "I don't have a pending action to confirm. Ask again, then confirm the new token.",
        "fr": "Je n'ai aucune action en attente. Redemandez, puis confirmez le nouveau jeton.",
        "ru": "Нет действия для подтверждения. Повторите запрос и подтвердите новый токен.",
    },
    "confirm_already_done": {
        "en": "That action was already handled.",
        "fr": "Cette action a déjà été traitée.",
        "ru": "Это действие уже выполнено.",
    },
    "batch_plan": {
        "en": "I can {action} {count} device(s): {devices}.",
        "fr": "Je peux {action} {count} appareil(s) : {devices}.",
        "ru": "Я могу {action} приборов ({count}): {devices}.",
    },
    "batch_action_on": {"en": "turn on", "fr": "allumer", "ru": "включить"},
    "batch_action_off": {"en": "turn off", "fr": "éteindre", "ru": "выключить"},
    "batch_action_toggle": {"en": "toggle", "fr": "basculer", "ru": "переключить"},
    "batch_result": {
        "en": "{done} of {total} device(s) done.",
        "fr": "{done} appareil(s) sur {total} traité(s).",
        "ru": "Готово: {done} из {total} приборов.",
    },
    "batch_failed": {
        "en": " {failed} failed: {detail}",
        "fr": " {failed} en échec : {detail}",
        "ru": " Не удалось: {failed}. {detail}",
    },
    "scope_none": {
        "en": "There is nothing in the home inventory that I can switch.",
        "fr": "Aucun appareil commutable dans l'inventaire.",
        "ru": "В списке приборов нет ничего, что можно переключить.",
    },
    # ── future-tense plans (what *will* happen) ──────────────────────────
    "home_will_on": {
        "en": "Turning on the {device}.",
        "fr": "J'allume {device}.",
        "ru": "Включаю {device}.",
    },
    "home_will_off": {
        "en": "Turning off the {device}.",
        "fr": "J'éteins {device}.",
        "ru": "Выключаю {device}.",
    },
    "home_will_toggle": {
        "en": "Toggling the {device}.",
        "fr": "Je bascule {device}.",
        "ru": "Переключаю {device}.",
    },
    "home_will_set": {
        "en": "Setting {attribute} of the {device} to {value}.",
        "fr": "Je règle {attribute} de {device} sur {value}.",
        "ru": "Устанавливаю {attribute} для {device} на {value}.",
    },
    "home_will_vacuum": {
        "en": "The vacuum will {action}.",
        "fr": "L'aspirateur va {action}.",
        "ru": "Пылесос {action}.",
    },
    "home_will_climate": {
        "en": "Setting {attribute} on the {device} to {value}.",
        "fr": "Je règle {attribute} de {device} sur {value}.",
        "ru": "Устанавливаю {attribute} для {device}: {value}.",
    },
    "home_will_scene": {
        "en": "Running the {scene} scene.",
        "fr": "Je lance la scène {scene}.",
        "ru": "Запускаю сцену {scene}.",
    },
    # ── "I couldn't …" phrases ───────────────────────────────────────────
    "action_turn_on": {
        "en": "turn on the {device}",
        "fr": "allumer {device}",
        "ru": "включить {device}",
    },
    "action_turn_off": {
        "en": "turn off the {device}",
        "fr": "éteindre {device}",
        "ru": "выключить {device}",
    },
    "action_turn_toggle": {
        "en": "toggle the {device}",
        "fr": "basculer {device}",
        "ru": "переключить {device}",
    },
    "action_set": {
        "en": "set the {device}",
        "fr": "régler {device}",
        "ru": "настроить {device}",
    },
    "action_vacuum": {
        "en": "{action} the vacuum",
        "fr": "{action} l'aspirateur",
        "ru": "{action} пылесос",
    },
    "action_climate": {
        "en": "set the {device}",
        "fr": "régler {device}",
        "ru": "настроить {device}",
    },
    "action_scene": {
        "en": "run the {scene} scene",
        "fr": "lancer la scène {scene}",
        "ru": "запустить сцену {scene}",
    },
    "timer_default": {"en": "timer", "fr": "minuteur", "ru": "таймер"},
    "alarm_default": {"en": "alarm", "fr": "réveil", "ru": "будильник"},
    "nothing_to_say": {
        "en": "There's nothing to say.",
        "fr": "Il n'y a rien à dire.",
        "ru": "Нечего сказать.",
    },
    # ── TTS / audio diagnostics (shown, rarely spoken) ───────────────────
    "tts_unavailable": {
        "en": (
            "No speech engine is available, so I didn't speak that. Install a local engine "
            "or navig-home, or run navig assistant doctor."
        ),
        "fr": (
            "Aucun moteur vocal disponible : je n'ai pas parlé. Installez un moteur local "
            "ou navig-home, ou lancez navig assistant doctor."
        ),
        "ru": (
            "Нет доступного речевого движка, поэтому я не озвучил ответ. Установите "
            "локальный движок или navig-home, либо запустите navig assistant doctor."
        ),
    },
}

_WEEKDAYS: dict[str, tuple[str, ...]] = {
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "fr": ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
    "ru": ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"),
}

_MONTHS: dict[str, tuple[str, ...]] = {
    "en": (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ),
    "fr": (
        "janvier",
        "février",
        "mars",
        "avril",
        "mai",
        "juin",
        "juillet",
        "août",
        "septembre",
        "octobre",
        "novembre",
        "décembre",
    ),
    "ru": (
        "января",
        "февраля",
        "марта",
        "апреля",
        "мая",
        "июня",
        "июля",
        "августа",
        "сентября",
        "октября",
        "ноября",
        "декабря",
    ),
}


#: One phrase per permission of a speaker; the clock always works.
SPEAKER_EXAMPLES: dict[str, dict[str, str]] = {
    "": {"en": "what time is it", "fr": "quelle heure est-il", "ru": "который час"},
    "notes": {"en": "write down an idea about the night stream", "fr": "note une idée pour l'émission",
              "ru": "запиши идею про ночной эфир"},
    "timers": {"en": "set a timer for 5 minutes", "fr": "mets un minuteur de 5 minutes",
               "ru": "поставь таймер на 5 минут"},
    "home": {"en": "turn on the desk lamp", "fr": "allume la lampe du bureau", "ru": "включи лампу"},
    "pc": {"en": "open OBS", "fr": "ouvre OBS", "ru": "открой OBS"},
    "media": {"en": "play some music", "fr": "mets de la musique", "ru": "включи музыку"},
    "chat": {"en": "or just ask a question", "fr": "ou posez une question", "ru": "или просто задай вопрос"},
}


def speaker_examples(language: str, allow: tuple[str, ...]) -> list[str]:
    lang = normalise_language(language)
    return [phrases[lang] for name, phrases in SPEAKER_EXAMPLES.items() if not name or name in allow]


# The speaker skills: notes, PC, media, chat and the reply language.
TEMPLATES.update({
    "help_speaker": {
        "en": "You can say: {examples}.",
        "fr": "Vous pouvez dire : {examples}.",
        "ru": "Можно сказать: {examples}.",
    },
    "unknown_speaker": {
        "en": "I did not understand. You can say: {examples}.",
        "fr": "Je n'ai pas compris. Vous pouvez dire : {examples}.",
        "ru": "Не понял. Можно сказать: {examples}.",
    },
})
TEMPLATES.update({
    "private_inbox": {
        "en": "your private inbox",
        "fr": "votre boîte privée",
        "ru": "личные входящие",
    },
    "this_speaker": {
        "en": "this speaker",
        "fr": "cette enceinte",
        "ru": "эта колонка",
    },
    "note_plan": {
        "en": "I'll save a note to {place}.",
        "fr": "Je vais enregistrer une note dans {place}.",
        "ru": "Сохраню заметку: {place}.",
    },
    "note_saved": {
        "en": "Saved to {place}.",
        "fr": "Enregistré dans {place}.",
        "ru": "Записал: {place}.",
    },
    "note_no_space": {
        "en": "There is no project called {space}, so I saved it to your private inbox.",
        "fr": "Il n'y a pas de projet {space} ; je l'ai enregistré dans votre boîte privée.",
        "ru": "Проекта {space} нет, поэтому заметка в личных входящих.",
    },
    "note_which_space": {
        "en": "Which project: {options}?",
        "fr": "Quel projet : {options} ?",
        "ru": "Какой проект: {options}?",
    },
    "note_text_required": {
        "en": "What should I write down?",
        "fr": "Que dois-je noter ?",
        "ru": "Что записать?",
    },
    "note_cancelled": {
        "en": "Okay, nothing was written.",
        "fr": "D'accord, rien n'a été noté.",
        "ru": "Хорошо, ничего не записал.",
    },
    "note_queued": {
        "en": "Not saved yet: {reason} I kept the note and will try again.",
        "fr": "Pas encore enregistré : {reason} Je garde la note et je réessaierai.",
        "ru": "Ещё не сохранено: {reason} Заметку я держу и попробую снова.",
    },
    "note_failed": {
        "en": "The note was not saved: {reason}",
        "fr": "La note n'a pas été enregistrée : {reason}",
        "ru": "Заметка не сохранена: {reason}",
    },
    "note_was_undone": {
        "en": "That note was already taken back, so I left it out.",
        "fr": "Cette note a déjà été retirée, je ne l'ai pas remise.",
        "ru": "Эту заметку уже отменили, повторно не записываю.",
    },
    "note_undo_plan": {
        "en": "I'll take back the last note.",
        "fr": "Je vais retirer la dernière note.",
        "ru": "Отменю последнюю заметку.",
    },
    "note_undone": {
        "en": "I took back the last note.",
        "fr": "J'ai retiré la dernière note.",
        "ru": "Последняя заметка отменена.",
    },
    "note_nothing_to_undo": {
        "en": "There is no note from this speaker to take back.",
        "fr": "Aucune note de cette enceinte à retirer.",
        "ru": "С этой колонки нет заметки для отмены.",
    },
    "note_undo_failed": {
        "en": "I could not take the note back: {reason}",
        "fr": "Je n'ai pas pu retirer la note : {reason}",
        "ru": "Не удалось отменить заметку: {reason}",
    },
    "obs_opening": {
        "en": "I'll open OBS.",
        "fr": "Je vais ouvrir OBS.",
        "ru": "Открою OBS.",
    },
    "obs_opened": {
        "en": "OBS is open.",
        "fr": "OBS est ouvert.",
        "ru": "OBS открыт.",
    },
    "obs_already_open": {
        "en": "OBS was already open.",
        "fr": "OBS était déjà ouvert.",
        "ru": "OBS уже открыт.",
    },
    "obs_running": {
        "en": "OBS is running.",
        "fr": "OBS est en marche.",
        "ru": "OBS запущен.",
    },
    "obs_not_running": {
        "en": "OBS is not running.",
        "fr": "OBS n'est pas lancé.",
        "ru": "OBS не запущен.",
    },
    "pc_volume_set": {
        "en": "Computer volume {level} percent.",
        "fr": "Volume de l'ordinateur à {level} pour cent.",
        "ru": "Громкость компьютера {level} процентов.",
    },
    "pc_failed": {
        "en": "That did not work: {reason}",
        "fr": "Cela n'a pas marché : {reason}",
        "ru": "Не получилось: {reason}",
    },
    "pc_not_allowed": {
        "en": "I can't open {app} by voice. Only OBS is on the list.",
        "fr": "Je ne peux pas ouvrir {app} à la voix. Seul OBS est autorisé.",
        "ru": "Открыть {app} голосом нельзя. В списке только OBS.",
    },
    "pc_other_host": {
        "en": "I can't reach {host} from this speaker. Nothing was done.",
        "fr": "Je ne peux pas joindre {host} depuis cette enceinte. Rien n'a été fait.",
        "ru": "С этой колонки {host} недоступен. Ничего не сделано.",
    },
    "media_plan": {
        "en": "I'll control the music.",
        "fr": "Je vais piloter la musique.",
        "ru": "Управляю музыкой.",
    },
    "media_playing": {
        "en": "Playing {title} on {output}.",
        "fr": "Lecture de {title} sur {output}.",
        "ru": "Играет {title}. Источник: {output}.",
    },
    "media_now": {
        "en": "{title} is playing on {output}.",
        "fr": "{title} passe sur {output}.",
        "ru": "Сейчас играет {title}. Источник: {output}.",
    },
    "media_nothing": {
        "en": "Nothing is playing.",
        "fr": "Rien n'est en lecture.",
        "ru": "Сейчас ничего не играет.",
    },
    "media_failed": {
        "en": "I can't play that: {reason}",
        "fr": "Lecture impossible : {reason}",
        "ru": "Не могу включить: {reason}",
    },
    "media_unknown_station": {
        "en": "I don't have that station. Approved: {options}.",
        "fr": "Je n'ai pas cette station. Autorisées : {options}.",
        "ru": "Такой станции нет. Разрешены: {options}.",
    },
    "media_no_stations": {
        "en": "none yet",
        "fr": "aucune pour l'instant",
        "ru": "пока ни одной",
    },
    "media_needs_speaker": {
        "en": "That plays only on a running speaker. Start it with navig assistant run.",
        "fr": "Cela ne se joue que sur une enceinte active. Lancez navig assistant run.",
        "ru": "Это играет только на запущенной колонке. Запустите navig assistant run.",
    },
    "media_done_pause": {
        "en": "Paused.",
        "fr": "En pause.",
        "ru": "Пауза.",
    },
    "media_done_resume": {
        "en": "Playing again on {output}.",
        "fr": "Reprise sur {output}.",
        "ru": "Продолжаю. Источник: {output}.",
    },
    "media_done_play": {
        "en": "Playing on {output}.",
        "fr": "Lecture sur {output}.",
        "ru": "Играет. Источник: {output}.",
    },
    "media_done_stop": {
        "en": "Stopped.",
        "fr": "Arrêté.",
        "ru": "Остановлено.",
    },
    "media_done_next": {
        "en": "Next track.",
        "fr": "Morceau suivant.",
        "ru": "Следующий трек.",
    },
    "media_done_previous": {
        "en": "Previous track.",
        "fr": "Morceau précédent.",
        "ru": "Предыдущий трек.",
    },
    "media_done_volume": {
        "en": "Music volume {level} percent.",
        "fr": "Volume de la musique à {level} pour cent.",
        "ru": "Громкость музыки {level} процентов.",
    },
    "language_switched": {
        "en": "I'll answer in English.",
        "fr": "Je répondrai en français.",
        "ru": "Буду отвечать по-русски.",
    },
    "chat_unavailable": {
        "en": "No AI provider is set up in NAVIG, so I can only do my built-in commands.",
        "fr": "Aucun fournisseur d'IA n'est configuré dans NAVIG ; je me limite aux commandes intégrées.",
        "ru": "В NAVIG не настроен ИИ-провайдер, доступны только встроенные команды.",
    },
    "chat_needs_consent": {
        "en": "Answering that would send your question to a cloud AI, and this speaker is not allowed to.",
        "fr": "Répondre enverrait votre question à une IA en ligne, et cette enceinte n'y est pas autorisée.",
        "ru": "Для ответа вопрос ушёл бы в облачный ИИ, а этой колонке это не разрешено.",
    },
    "chat_failed": {
        "en": "{provider} did not answer. I did not ask anyone else.",
        "fr": "{provider} n'a pas répondu. Je n'ai interrogé personne d'autre.",
        "ru": "{provider} не ответил. Больше никого я не спрашивал.",
    },
    "not_allowed": {
        "en": "This speaker is not allowed to do that.",
        "fr": "Cette enceinte n'est pas autorisée à faire cela.",
        "ru": "Этой колонке такое не разрешено.",
    },
    "turn_uncertain": {
        "en": "I can't tell whether that already happened, so I won't repeat it.",
        "fr": "Je ne sais pas si c'est déjà fait, donc je ne recommence pas.",
        "ru": "Не знаю, выполнено ли это уже, поэтому не повторяю.",
    },
    "turn_stopped": {
        "en": "Stopped.",
        "fr": "Arrêté.",
        "ru": "Остановлено.",
    },
})


def normalise_language(language: str | None) -> str:
    """A supported language code, falling back to English for anything unknown."""
    text = str(language or "").strip().lower()
    return text if text in LANGUAGES else DEFAULT_LANGUAGE


def t(key: str, language: str | None = None, **values: Any) -> str:
    """The template *key* rendered in *language*; English when a translation is absent."""
    table = TEMPLATES.get(key)
    if table is None:
        raise KeyError(f"unknown reply template {key!r}")
    lang = normalise_language(language)
    template = table.get(lang) or table[DEFAULT_LANGUAGE]
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def examples(language: str, limit: int = 3) -> str:
    """A short "try: …" list in the given language."""
    lang = normalise_language(language)
    items = EXAMPLES[lang][: max(1, limit)]
    return ", ".join(items)


def _unit(count: int, kind: str, language: str) -> str:
    lang = normalise_language(language)
    if lang == "ru":
        forms = {
            "second": ("секунда", "секунды", "секунд"),
            "minute": ("минута", "минуты", "минут"),
            "hour": ("час", "часа", "часов"),
        }[kind]
        return f"{count} {_ru_plural(count, *forms)}"
    forms = {
        "en": {
            "second": ("second", "seconds"),
            "minute": ("minute", "minutes"),
            "hour": ("hour", "hours"),
        },
        "fr": {
            "second": ("seconde", "secondes"),
            "minute": ("minute", "minutes"),
            "hour": ("heure", "heures"),
        },
    }[lang][kind]
    return f"{count} {forms[0] if count == 1 else forms[1]}"


def _ru_plural(count: int, one: str, few: str, many: str) -> str:
    n = abs(int(count)) % 100
    if 11 <= n <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def format_duration(seconds: int | float, language: str = "en") -> str:
    """A human duration: ``5 minutes``, ``1 hour 30 minutes``, ``4 minutes 10 seconds``."""
    total = max(0, int(round(float(seconds))))
    if total < 60:
        return _unit(total, "second", language)
    minutes, remainder = divmod(total, 60)
    if minutes < 60:
        text = _unit(minutes, "minute", language)
        if remainder:
            text += " " + _unit(remainder, "second", language)
        return text
    hours, minutes = divmod(minutes, 60)
    text = _unit(hours, "hour", language)
    if minutes:
        text += " " + _unit(minutes, "minute", language)
    if remainder:
        text += " " + _unit(remainder, "second", language)
    return text


def alarm_day(repeat: str, days: int | None, weekday: int | None, language: str) -> str:
    """The day of an alarm, to follow its time; empty when it is simply the next one."""
    if repeat == "daily":
        return t("alarms_daily", language)
    if weekday is not None:
        return t(f"alarms_weekday_{weekday}", language)
    return "" if days is None else t(f"alarms_day_{days}", language)


def every(key: str) -> frozenset[str]:
    """One text in all languages, to recognise it again in stored data."""
    return frozenset(TEMPLATES[key].values())


def format_clock(hour: int, minute: int, language: str = "en") -> str:
    """A wall-clock time: ``7:30`` (en/ru) or ``7 h 30`` (fr)."""
    lang = normalise_language(language)
    hour = max(0, min(23, int(hour)))
    minute = max(0, min(59, int(minute)))
    if lang == "fr":
        return f"{hour} h" if minute == 0 else f"{hour} h {minute:02d}"
    return f"{hour}:{minute:02d}"


def format_date(when: datetime, language: str = "en") -> str:
    """A spoken date: ``Tuesday 21 October 2026`` / ``mardi 21 octobre 2026``."""
    lang = normalise_language(language)
    weekday = _WEEKDAYS[lang][when.weekday()]
    month = _MONTHS[lang][when.month - 1]
    if lang == "en":
        return f"{weekday} {when.day} {month} {when.year}"
    if lang == "fr":
        return f"{weekday} {when.day} {month} {when.year}"
    return f"{weekday}, {when.day} {month} {when.year}"


def greeting_key(hour: int) -> str:
    """Which time-of-day greeting fits *hour*."""
    if 5 <= hour < 12:
        return "greeting_morning"
    if 12 <= hour < 18:
        return "greeting_afternoon"
    if 18 <= hour < 23:
        return "greeting_evening"
    return "greeting_night"


def check_templates() -> list[str]:
    """Every template missing a language (used by the test suite, not at runtime)."""
    problems: list[str] = []
    for key, table in TEMPLATES.items():
        for language in LANGUAGES:
            if not str(table.get(language, "")).strip():
                problems.append(f"{key}:{language}")
    return problems
