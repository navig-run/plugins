"""Live English captions for the broadcast: the operator speaks French or
Russian, the stream shows English subtitles.

A separate process (never inside OBS: a crash here must not take the stream
with it) captures ONLY the operator's microphone with ffmpeg, cuts it into
phrases (segment.py), translates each phrase to English with a local Whisper
model on the GPU (engine.py), cleans the words (text.py) and hands the line to
the overlay through obs-browser's page events (the show profile's `events.captions`). Control and
status are two small JSON files (state.py), so the CLI, the gateway and a
voice assistant can switch FR/RU/off and read the truth without a daemon of
their own.

Measured 2026-10-16 on the operator's RTX 3070 Ti, same FR/RU clips: local
large-v3 int8 1.7 s median per phrase, 1.2 GB VRAM, ~3% CPU, best quality;
MiMo ASR (cloud) 14.8 s median with garbled French and Chinese leaking into
Russian — not usable for captions.
"""
