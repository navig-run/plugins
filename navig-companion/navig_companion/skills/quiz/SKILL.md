---
id: quiz
name: Voice Quiz
version: 1.0.0
category: learning
tags: [quiz, learning, voice, telegram, mcq]
platforms: [windows, macos, linux]
tools: [llm_chat, voice_speak, telegram_send]
safety: safe
user_invocable: true
command: navig companion quiz start
description: >
  Compose multiple-choice questions with the LLM, read them aloud, take an A–D
  answer, grade it, and explain WHY the answer is right or wrong. Optionally send
  the scored result and explanations to Telegram. Use when the operator says
  "quiz me", "test me on …", "ask me A B C D questions", or wants to drill a topic.
---

# Voice Quiz Skill

## When to use

The operator wants to be quizzed on a topic, by voice or text, with explanations
for every answer, and optionally wants the result delivered to Telegram.

## Behaviour

1. Ask the LLM for `--count` questions on `--topic`, difficulty `--difficulty`,
   written in `--lang`, as JSON with **four options**, a correct answer and an
   explanation.
2. Speak each question and its options.
3. Take an A–D answer. Accept typed letters, words ("bee"), or a transcribed
   voice answer; re-ask up to twice, then reveal the answer.
4. Always say why: the explanation must cover the correct answer and, when
   useful, why the strongest distractor is wrong.
5. Track the score and, with `--send`, deliver the result to Telegram.

## Commands

```bash
navig companion quiz start                          # interactive, 3 questions
navig companion quiz start -t "Russian history" -c 5 --difficulty hard
navig companion quiz start --answers B,A,C --send   # non-interactive + Telegram
```
