---
id: thoughts
name: Grounded Thoughts
version: 1.0.0
category: awareness
tags: [thoughts, memory, spaces, voice, proactive]
platforms: [windows, macos, linux]
tools: [notify_feed, spaces_briefing, llm_chat, voice_speak]
safety: safe
user_invocable: true
command: navig companion thoughts
description: >
  Speak one short, grounded reflection from NAVIG's current context — unread
  notifications and active spaces — so the orb has something honest to say. Use
  when the operator asks "what are you thinking?", "anything on your mind?", or
  wants a proactive nudge. Never invents events.
---

# Grounded Thoughts Skill

## Behaviour

- Build context from unread notifications and active spaces (best-effort).
- Produce one spoken reflection (2–4 sentences, ≤60 words) grounded only in that
  context; mention an item only if it is really there.
- If nothing is notable, say so and offer one useful next action.
- No markdown, no lists — this is speech.

## Why

The companion is useful only when its "thoughts" are traceable. This skill is the
honesty boundary: missing sources are named, not hallucinated.
