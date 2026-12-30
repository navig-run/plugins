---
id: brief
name: Notification Briefing
version: 1.0.0
category: awareness
tags: [notifications, briefing, telegram, voice]
platforms: [windows, macos, linux]
tools: [notify_feed, llm_chat, voice_speak]
safety: safe
user_invocable: true
command: navig companion brief
description: >
  Read the operator's unread notifications aloud as a short spoken briefing —
  most important first, no invention. Use when they ask "what did I miss?",
  "read my notifications", "any updates?", or want a quick audio briefing.
---

# Notification Briefing Skill

## Behaviour

- Read `navig.notify.feed` unread items (Telegram, deck and every routed channel
  land there).
- Summarise in ≤120 spoken words, most important first.
- Say explicitly when nothing is pending; never invent an event.
- `--no-ai` reads the raw titles/bodies instead of briefing them.
- `--send` delivers the same text to Telegram.
