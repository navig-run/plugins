# Changelog

## 0.2.1

- Speech follows the line's language: with no voice pinned, `speak` names the catalog's
  voice for the language (the gateway's rule). A Russian or French proactive line used to go
  to the engine's default English voice — spoken in English, or refused by Edge outright.
- Echo's Settings → Companion can now pin a voice per companion language.

## 0.2.0

- Proactive companion: scheduled ticks that speak on new sales, events (Halloween/New Year/…),
  health breaks, work activity and grounded thoughts; config/state JSON, quiet hours, language,
  OBS voice selection, Windows scheduled task, preview/tick CLI.
- Settings → Companion in Echo edits the same config and can schedule/preview.

## 0.1.0

- First companion slice: `say`, `brief`, `thoughts`, `quiz`, `music`, `voices`, `skills`.
- Quiz engine with strict JSON validation, A–D normalisation (typed/spoken), grading and
  explanations; optional Telegram delivery.
- Grounded thoughts/briefings from the notification feed and active spaces (never invented).
- Declarative `SKILL.md` manifests so the agent and future surfaces share intents.

