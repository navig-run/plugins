"""`navig companion` — the voice companion's commands.

    say      speak a line (different TTS voices)
    brief    read unread notifications aloud
    thoughts one grounded reflection from memory/notifications/spaces
    quiz     LLM-composed A–D quiz, spoken, graded with explanations
    music    play/pause/next through YouTube Music (when installed)
    voices   list TTS voices
    skills   list the declarative companion skills

Design notes
------------
* Speech is **a side effect**: every command prints the same text it speaks, so
  it works headless (CI, tests, no audio device).
* The quiz grades and explains through ``navig_companion.quiz`` — pure logic, so
  any surface can reuse it; this CLI is one adapter.
* Delivery to Telegram is explicit (``--send``), never implicit: a companion that
  broadcasts on its own initiative is a bug, not a feature.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from navig_companion import context as ctx
from navig_companion import conversations as conversations_mod
from navig_companion import obs as obs_mod
from navig_companion import proactive as proactive_mod
from navig_companion import share as share_mod
from navig_companion import quiz as qz
from navig_companion import skills as skills_mod
from navig_companion import telegram as tg
from navig_companion import voice as voice_mod

console = Console()

companion_app = typer.Typer(
    name="companion",
    help="A voice companion: speak, brief, think, quiz, music.",
    no_args_is_help=True,
)
quiz_app = typer.Typer(name="quiz", help="AI-composed multiple-choice quiz.", no_args_is_help=True)
contacts_app = typer.Typer(
    name="contacts",
    help="Tagged contacts and how to reach them.",
    no_args_is_help=True,
)
play_app = typer.Typer(
    name="play",
    help="Voice games for the orb and the stream: would-you-rather, debate.",
    no_args_is_help=True,
)
proactive_app = typer.Typer(
    name="proactive",
    help="The companion that speaks on its own: events, sales, work, health.",
    no_args_is_help=True,
)
music_app = typer.Typer(name="music", help="Music control through YouTube Music.", no_args_is_help=True)
companion_app.add_typer(quiz_app)
companion_app.add_typer(proactive_app)
companion_app.add_typer(play_app)
companion_app.add_typer(contacts_app)
companion_app.add_typer(music_app)


# ── helpers ────────────────────────────────────────────────────────────────


def _speak(text: str, *, play: bool, voice: str | None, provider: str | None, lang: str | None) -> None:
    if not play:
        return
    try:
        voice_mod.speak(text, play=True, voice=voice, provider=provider, lang=lang)
    except voice_mod.VoiceUnavailable as exc:
        console.print(f"[yellow]voice unavailable:[/yellow] {exc}")
    except Exception as exc:  # noqa: BLE001 - audio must never crash the text path
        console.print(f"[yellow]could not speak:[/yellow] {exc}")


def _ask(prompt: str) -> str:
    try:
        return typer.prompt(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        raise typer.Exit(130) from None


def _llm(system: str, user: str) -> str:
    try:
        from navig.llm.generate import run_llm
    except ImportError as exc:  # pragma: no cover
        console.print("[red]This command needs NAVIG core (navig.llm).[/red]")
        raise typer.Exit(2) from exc
    result = run_llm(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        mode="chat",
        temperature=0.6,
        max_tokens=800,
    )
    content = str(getattr(result, "content", "") or "").strip()
    if not content:
        raise RuntimeError("the model returned an empty reply")
    return content



# ── say ────────────────────────────────────────────────────────────────────


@companion_app.command("say")
def say(
    text: Annotated[str, typer.Argument(help="Text to speak.")],
    voice: Annotated[str | None, typer.Option("--voice", "-v", help="TTS voice id/name.")] = None,
    provider: Annotated[str | None, typer.Option("--provider", "-p", help="TTS provider.")] = None,
    lang: Annotated[str | None, typer.Option("--lang", "-l", help="Spoken language: en/fr/ru.")] = None,
    play: Annotated[bool, typer.Option("--play/--no-play", help="Play the audio.")] = True,
) -> None:
    """Speak one line through NAVIG's TTS engines."""
    console.print(Text(text))
    _speak(text, play=play, voice=voice, provider=provider, lang=lang)


# ── brief / thoughts ───────────────────────────────────────────────────────


@companion_app.command("brief")
def brief(
    limit: Annotated[int, typer.Option("--limit", "-n", help="Notifications to include.")] = 8,
    no_ai: Annotated[bool, typer.Option("--no-ai", help="Read the raw feed instead of briefing it.")] = False,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    voice: Annotated[str | None, typer.Option("--voice", "-v")] = None,
    send: Annotated[bool, typer.Option("--send", help="Send the briefing to Telegram.")] = False,
    to: Annotated[str | None, typer.Option("--to", help="Telegram chat id or @username.")] = None,
) -> None:
    """Read your unread notifications aloud."""
    bundle = ctx.context_bundle(notification_limit=limit)
    items = bundle["notifications"]
    if not items and not bundle["spaces"]:
        line = "Nothing pending — no unread notifications and no active spaces."
    elif no_ai:
        lines = [f"{item['title']}. {item['body']}" for item in items]
        line = " ".join(lines) or "Nothing pending."
    else:
        line = _llm(ctx.BRIEF_SYSTEM, ctx.context_prompt(bundle))

    console.print(Text(line))
    _speak(line, play=play, voice=voice, provider=None, lang=None)
    if send:
        chat = tg.send(line, target=to, markdown=False)
        console.print(
            f"[dim]sent to Telegram {chat}[/dim]" if chat else "[yellow]no Telegram target configured[/yellow]"
        )


@companion_app.command("thoughts")
def thoughts(
    topic: Annotated[str | None, typer.Option("--topic", "-t", help="Optional focus.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 8,
    no_ai: Annotated[bool, typer.Option("--no-ai", help="Print the context without an LLM.")] = False,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    voice: Annotated[str | None, typer.Option("--voice", "-v")] = None,
    send: Annotated[bool, typer.Option("--send")] = False,
    to: Annotated[str | None, typer.Option("--to")] = None,
) -> None:
    """One grounded thought from NAVIG's current context."""
    bundle = ctx.context_bundle(notification_limit=limit)
    user = ctx.context_prompt(bundle)
    if topic:
        user += f"\nFocus the thought on: {topic}"
    line = user if no_ai else _llm(ctx.THOUGHTS_SYSTEM, user)
    console.print(Text(line))
    _speak(line, play=play, voice=voice, provider=None, lang=None)
    if send:
        tg.send(line, target=to)


# ── quiz ───────────────────────────────────────────────────────────────────


def _print_question(number: int, total: int, question: qz.QuizQuestion) -> None:
    console.print(f"\n[bold]Question {number}/{total}[/bold]")
    console.print(Text(question.question))
    table = Table(box=None, show_header=False, padding=(0, 2))
    for letter, option in zip(qz.LETTERS, question.options):
        table.add_row(Text(letter, style="cyan"), Text(option))
    console.print(table)


def _print_result(
    question: qz.QuizQuestion, answer: int | None, correct: bool
) -> str:
    line = qz.feedback(question, answer)
    style = "green" if correct else "yellow"
    console.print(Text(line, style=style))
    return line


@quiz_app.command("chats")
def quiz_chats(
    limit: Annotated[int, typer.Option("--limit", "-n")] = 10,
) -> None:
    """List recent conversations a quiz can be based on."""
    console.print(Text(conversations_mod.list_text(limit)))


@quiz_app.command("start")
def quiz_start(
    topic: Annotated[str, typer.Option("--topic", "-t")] = "general knowledge",
    count: Annotated[int, typer.Option("--count", "-c")] = 3,
    difficulty: Annotated[str, typer.Option("--difficulty", "-d")] = "medium",
    lang: Annotated[str, typer.Option("--lang", "-l")] = "en",
    answers: Annotated[
        str | None,
        typer.Option("--answers", help="Comma-separated answers (A,B,C…) for non-interactive use."),
    ] = None,
    from_chat: Annotated[
        bool,
        typer.Option("--from-chat", help="Base the questions on your newest conversation."),
    ] = False,
    chat: Annotated[
        str | None,
        typer.Option("--chat", help="Conversation index/ref/title for --from-chat."),
    ] = None,
    turns: Annotated[int, typer.Option("--turns", help="Messages from the conversation to use.")] = 40,
    category: Annotated[
        str | None,
        typer.Option("--category", "-k", help="Fun category (history, geography, movies, music, sports, science, animals, art, food, people, inventions, space)."),
    ] = None,
    voice: Annotated[str | None, typer.Option("--voice", "-v")] = None,
    provider: Annotated[str | None, typer.Option("--provider", "-p")] = None,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    obs: Annotated[bool, typer.Option("--obs", help="Run the quiz on the OBS stream overlay (card + pigeon voice).")] = False,
    send: Annotated[bool, typer.Option("--send", help="Send the result to Telegram.")] = False,
    to: Annotated[str | None, typer.Option("--to")] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Ask AI-composed questions, grade A–D, and explain every answer."""
    if answers:
        queue = [part.strip() for part in answers.split(",") if part.strip()]
    else:
        queue = []

    if category:
        topic = category
    context_text: str | None = None
    if from_chat or chat:
        title, transcript = conversations_mod.load(chat, max_turns=turns)
        if transcript:
            context_text = conversations_mod.as_context(transcript)
            console.print(f"[dim]conversation: {title}[/dim]")
            if topic == "general knowledge":
                topic = title or "our recent conversation"
        else:
            console.print("[yellow]no recent conversation transcript found — using a normal quiz[/yellow]")

    try:
        questions = qz.generate_questions(
            topic=topic, count=count, difficulty=difficulty, lang=lang, context=context_text
        )
    except qz.QuizError as exc:
        console.print(f"[red]could not compose a quiz:[/red] {exc}")
        raise typer.Exit(1) from exc
    except Exception as exc:  # noqa: BLE001 - provider/network failure
        console.print(f"[red]quiz generation failed:[/red] {exc}")
        raise typer.Exit(1) from exc

    def deliver(message: str) -> None:
        if obs:
            obs_mod.say(message, title="Quiz", tone="game", lang=lang)
        else:
            _speak(message, play=play, voice=voice, provider=provider, lang=lang)

    results: list[dict[str, Any]] = []
    score = 0
    for number, question in enumerate(questions, start=1):
        _print_question(number, len(questions), question)
        deliver(f"Question {number}. {question.as_prompt()}")

        raw: str | None = None
        answer: int | None = None
        if queue:
            raw = queue.pop(0)
        else:
            prompt = "Your answer (A–D, q to quit)"
            for attempt in range(3):
                raw = _ask(prompt)
                if raw.lower() in ("q", "quit", "exit"):
                    raise typer.Exit(0)
                try:
                    answer = qz.normalize_answer(raw)
                    break
                except qz.AnswerError:
                    if attempt == 2:
                        answer = None
            if answer is None:
                raw = None
        if raw is not None and answer is None:
            try:
                answer = qz.normalize_answer(raw)
            except qz.AnswerError:
                answer = None

        correct = answer is not None and qz.grade(question, answer)
        if correct:
            score += 1
        spoken = _print_result(question, answer, correct)
        deliver(spoken)
        results.append(
            {
                "question": question.question,
                "options": question.options,
                "answer": qz.LETTERS[question.answer],
                "picked": qz.LETTERS[answer] if answer is not None else None,
                "correct": correct,
                "explanation": question.explanation,
            }
        )

    summary = f"You scored {score} out of {len(questions)}."
    console.print(f"\n[bold]{summary}[/bold]")
    for index, result in enumerate(results, start=1):
        mark = "✓" if result["correct"] else "✗"
        console.print(
            Text(
                f"{mark} Q{index}: answer {result['answer']}"
                + (f", you said {result['picked']}" if result["picked"] else "")
            )
        )

    if json_output:
        print(json.dumps({"score": score, "total": len(questions), "results": results}, indent=2))

    if send:
        lines = [f"Quiz — {topic} ({score}/{len(questions)})", ""]
        for index, result in enumerate(results, start=1):
            mark = "✓" if result["correct"] else "✗"
            lines.append(
                f"{mark} Q{index}: {result['question']} — answer {result['answer']}"
                + (f" (you: {result['picked']})" if result["picked"] else "")
            )
            lines.append(f"  {result['explanation']}")
        chat = tg.send("\n".join(lines), target=to, markdown=False)
        console.print(
            f"[dim]sent to Telegram {chat}[/dim]" if chat else "[yellow]no Telegram target configured[/yellow]"
        )
    deliver(summary)


# ── music ──────────────────────────────────────────────────────────────────


def _navig_music(*args: str) -> int:
    """Delegate to `navig music …` (YouTube Music plugin) through this interpreter."""
    cmd = [sys.executable, "-m", "navig", "music", *args]
    try:
        completed = subprocess.run(cmd, check=False, timeout=60)
        return completed.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        console.print(f"[red]music control failed:[/red] {exc}")
        return 1


@music_app.command("play")
def music_play(query: Annotated[str, typer.Argument()]) -> None:
    """Play a track/album/artist through YouTube Music."""
    raise typer.Exit(_navig_music("play", query))


@music_app.command("pause")
def music_pause() -> None:
    raise typer.Exit(_navig_music("pause"))


@music_app.command("next")
def music_next() -> None:
    raise typer.Exit(_navig_music("next"))


@music_app.command("now")
def music_now() -> None:
    raise typer.Exit(_navig_music("now"))


# ── voices / skills ────────────────────────────────────────────────────────


@companion_app.command("voices")
def voices_command(
    provider: Annotated[str | None, typer.Option("--provider", "-p")] = None,
) -> None:
    """List the TTS voices this install can use."""
    try:
        entries = voice_mod.voices()
    except voice_mod.VoiceUnavailable as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        raise typer.Exit(2) from exc
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("provider")
    table.add_column("voice")
    table.add_column("language")
    for entry in entries:
        if provider and provider.lower() not in str(entry.get("provider", "")).lower():
            continue
        table.add_row(
            str(entry.get("provider", "")),
            str(entry.get("id") or entry.get("name") or ""),
            str(entry.get("language") or entry.get("lang") or ""),
        )
    console.print(table)


@companion_app.command("skills")
def skills_command() -> None:
    """List the declarative companion skills."""
    skills = skills_mod.load_skills()
    if not skills:
        console.print("[yellow]no companion skills installed[/yellow]")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("skill")
    table.add_column("safety")
    table.add_column("what it does")
    for skill in skills:
        table.add_row(skill.id, skill.safety, skill.description)
    console.print(table)



# ── proactive ──────────────────────────────────────────────────────────────


@proactive_app.command("status")
def proactive_status(
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show the proactive config and when it last spoke."""
    data = proactive_mod.status()
    if json_output:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    cfg = data["config"]
    state = data["state"]
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_row("enabled", "yes" if cfg.get("enabled") else "no")
    table.add_row("interval", f"{cfg.get('interval_minutes')} min")
    table.add_row("language", str(cfg.get("language")))
    quiet = cfg.get("quiet_hours") or {}
    table.add_row("quiet hours", f"{quiet.get('start')} – {quiet.get('end')}")
    table.add_row("categories", ", ".join(k for k, v in (cfg.get("categories") or {}).items() if v))
    table.add_row("last spoken", str(state.get("last_spoken") or "never"))
    table.add_row("last run", str(state.get("last_run") or "never"))
    console.print(table)
    console.print(f"[dim]{data['config_path']}[/dim]")


@proactive_app.command("preview")
def proactive_preview(
    category: Annotated[str | None, typer.Option("--category", "-c", help="events|money|work|health|thoughts")] = None,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    obs: Annotated[bool, typer.Option("--obs", help="Show + speak on the OBS stream overlay.")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Compose one line without waiting for the schedule (does not change state)."""
    line = proactive_mod.preview(category=category, obs=obs)
    if line is None:
        console.print("[yellow]nothing to say right now[/yellow]")
        return
    if json_output:
        print(json.dumps({"category": line.category, "text": line.text, "lang": line.lang,
                          "provider": line.provider, "voice": line.voice}, ensure_ascii=False))
    else:
        console.print(f"[dim]{line.category} · {line.lang}[/dim]")
        console.print(Text(line.text))
    if play and not obs:
        _speak(line.text, play=True, voice=line.voice, provider=line.provider, lang=line.lang)


@proactive_app.command("tick")
def proactive_tick(
    force: Annotated[bool, typer.Option("--force", help="Ignore the interval/quiet hours.")] = False,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    obs: Annotated[bool, typer.Option("--obs", help="Show + speak on the OBS stream overlay.")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run one scheduled check (what cron calls). Silent when nothing is due."""
    line = proactive_mod.tick(force=force, play=(play and not obs), obs=obs)
    if json_output:
        print(json.dumps({"spoke": bool(line), "category": line.category if line else None,
                          "text": line.text if line else None}, ensure_ascii=False))
    elif line:
        console.print(f"[dim]{line.category} · {line.lang}[/dim]")
        console.print(Text(line.text))
    else:
        console.print("[dim]nothing due[/dim]")


@proactive_app.command("enable")
def proactive_enable() -> None:
    proactive_mod.set_config({"enabled": True})
    console.print("proactive companion enabled")


@proactive_app.command("disable")
def proactive_disable() -> None:
    proactive_mod.set_config({"enabled": False})
    console.print("proactive companion disabled")


@proactive_app.command("config")
def proactive_config(
    json_text: Annotated[str | None, typer.Option("--json", help="Merge this JSON into the config.")] = None,
) -> None:
    """Show or merge config, e.g. --json '{"interval_minutes": 30}'."""
    if json_text:
        try:
            patch = json.loads(json_text)
        except json.JSONDecodeError as exc:
            console.print(f"[red]invalid JSON:[/red] {exc}")
            raise typer.Exit(2) from exc
        if not isinstance(patch, dict):
            console.print("[red]--json must be an object[/red]")
            raise typer.Exit(2)
        proactive_mod.set_config(patch)
    print(json.dumps(proactive_mod.load_config(), indent=2, ensure_ascii=False))


@proactive_app.command("install-cron")
def proactive_install_cron(
    interval: Annotated[int, typer.Option("--interval", help="Minutes between checks.")] = 15,
) -> None:
    """Register the Windows scheduled task that runs `proactive tick`."""
    try:
        console.print(proactive_mod.install_cron(interval))
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]could not install cron:[/red] {exc}")
        raise typer.Exit(1) from exc


@proactive_app.command("remove-cron")
def proactive_remove_cron() -> None:
    console.print(proactive_mod.remove_cron())



# ── play: would you rather / debate ─────────────────────────────────────────


@play_app.command("would-you-rather")
def play_would_you_rather(
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    obs: Annotated[bool, typer.Option("--obs", help="Show + speak on the OBS stream overlay.")] = False,
    lang: Annotated[str, typer.Option("--lang", "-l")] = "en",
    voice: Annotated[str | None, typer.Option("--voice", "-v")] = None,
    provider: Annotated[str | None, typer.Option("--provider", "-p")] = None,
) -> None:
    """One absurd would-you-rather, said out loud (and on stream)."""
    language = {"en": "English", "fr": "French", "ru": "Russian"}.get(lang, lang)
    fallback = {"en": "Would you rather have a personal teleporter with a five-minute warm-up, or never wait in a queue again?",
                "fr": "Tu préfères un téléporteur personnel avec cinq minutes de chauffe, ou ne plus jamais faire la queue ?",
                "ru": "Что бы ты выбрал: личный телепорт с пятиминутной зарядкой — или больше никогда не стоять в очереди?"}.get(lang, "")
    line = ""
    try:
        line = _llm(
            "You host a playful voice game. Reply with ONE absurd would-you-rather question "
            f"in {language}, max 28 words. No explanation, no options list, no markdown.",
            "Make it surprising and funny. Ask the question directly.",
        )
    except Exception:
        line = fallback
    console.print(Text(line or fallback))
    if obs:
        obs_mod.say(line or fallback, title="Would you rather?", tone="game", lang=lang)
    elif play:
        _speak(line or fallback, play=True, voice=voice, provider=provider, lang=lang)


@play_app.command("debate")
def play_debate(
    topic: Annotated[str, typer.Option("--topic", "-t", help="What should the orb argue?")] = "an absurd opinion",
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    obs: Annotated[bool, typer.Option("--obs")] = False,
    lang: Annotated[str, typer.Option("--lang", "-l")] = "en",
    voice: Annotated[str | None, typer.Option("--voice", "-v")] = None,
    provider: Annotated[str | None, typer.Option("--provider", "-p")] = None,
) -> None:
    """The orb takes a contrarian take; argue back, it will concede or hold."""
    language = {"en": "English", "fr": "French", "ru": "Russian"}.get(lang, lang)
    fallback = {"en": f"Here is my position: {topic}. Change my mind.",
                "fr": f"Voici ma position : {topic}. Fais-moi changer d'avis.",
                "ru": f"Моя позиция: {topic}. Попробуй переубедить меня."}.get(lang, "")
    line = ""
    try:
        line = _llm(
            "You are a witty debate opponent in a voice game. State ONE contrarian "
            f"position about '{topic}' in {language}, 2 short sentences, then invite "
            "the operator to argue. No markdown, no lists, at most 45 words.",
            "Be specific, surprising and fair — argue the idea, not the person.",
        )
    except Exception:
        line = fallback
    console.print(Text(line or fallback))
    if obs:
        obs_mod.say(line or fallback, title="Debate me", tone="game", lang=lang)
    elif play:
        _speak(line or fallback, play=True, voice=voice, provider=provider, lang=lang)



# ── contacts ───────────────────────────────────────────────────────────────


@contacts_app.command("list")
def contacts_list(
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List contacts and their channels."""
    contacts = share_mod.load_contacts()
    if json_output:
        print(json.dumps({tag: {"name": c.name, "channels": c.channels} for tag, c in contacts.items()}, indent=2, ensure_ascii=False))
        return
    if not contacts:
        console.print("[yellow]no contacts yet[/yellow] · navig companion contacts add yannick --telegram 123456789")
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Tag", no_wrap=True)
    table.add_column("Name", no_wrap=True)
    table.add_column("Channels")
    for tag, contact in sorted(contacts.items()):
        channels = ", ".join(f"{k}:{v}" for k, v in contact.channels.items()) or "—"
        table.add_row(tag, contact.name, channels)
    console.print(table)


@contacts_app.command("add")
def contacts_add(
    tag: Annotated[str, typer.Argument(help="What you say: 'send this song to yannick'.")],
    name: Annotated[str | None, typer.Option("--name")] = None,
    telegram: Annotated[str | None, typer.Option("--telegram", help="Telegram chat id.")] = None,
    email: Annotated[str | None, typer.Option("--email")] = None,
    instagram: Annotated[str | None, typer.Option("--instagram", help="Instagram handle.")] = None,
    facebook: Annotated[str | None, typer.Option("--facebook", help="Facebook handle.")] = None,
    channel: Annotated[str | None, typer.Option("--channel")] = None,
) -> None:
    """Add or update a tagged contact."""
    contacts = share_mod.load_contacts()
    key = tag.strip().lower()
    contact = contacts.get(key) or share_mod.Contact(tag=key)
    contact.name = name or contact.name or tag
    for kind, value in (("telegram", telegram), ("email", email), ("instagram", instagram), ("facebook", facebook)):
        if value:
            contact.channels[kind] = value.strip()
    if channel and contact.channels.get(channel):
        # Preferred channel is simply the first configured one for now; keep the
        # field so the contact stays descriptive.
        pass
    contacts[key] = contact
    share_mod.save_contacts(contacts)
    console.print(f"[green]saved[/green] {key} · " + ", ".join(f"{k}:{v}" for k, v in contact.channels.items()))


@contacts_app.command("remove")
def contacts_remove(tag: Annotated[str, typer.Argument()]) -> None:
    contacts = share_mod.load_contacts()
    key = tag.strip().lower()
    if key not in contacts:
        console.print(f"[yellow]no contact tagged {key}[/yellow]")
        raise typer.Exit(1)
    del contacts[key]
    share_mod.save_contacts(contacts)
    console.print(f"removed {key}")


# ── send / share ───────────────────────────────────────────────────────────


def _payload_from_options(
    *, song: bool, file: str | None, clipboard_file: bool, url: str | None, text: str | None,
    title: str | None, artist: str | None,
) -> share_mod.Payload:
    if file:
        return share_mod.Payload(kind="file", path=file, text_note=text or "")
    if clipboard_file:
        path = share_mod.clipboard_file()
        if not path:
            raise typer.BadParameter("no file is on the clipboard")
        return share_mod.Payload(kind="file", path=path, text_note=text or "")
    if url:
        return share_mod.Payload(kind="url", url=url, text_note=text or "")
    if title:
        return share_mod.Payload(kind="song", title=title, artist=artist or "", text_note=text or "")
    if song:
        payload = share_mod.current_song()
        if payload is None:
            raise typer.BadParameter("no song detected — open YouTube Music, or pass --title/--url")
        payload.text_note = text or ""
        return payload
    if text:
        return share_mod.Payload(kind="text", text_note=text)
    raise typer.BadParameter("choose --song, --file, --clipboard-file, --url or --text")


def _send_payload(tag: str, payload: share_mod.Payload, *, channel: str | None, dry_run: bool) -> tuple[share_mod.Contact | None, list[share_mod.SendResult], str]:
    contact = share_mod.resolve(tag)
    if contact is None:
        return None, [], f"I don't have a contact tagged {tag}. Add one with: navig companion contacts add {tag} --telegram <chat-id>"
    results = share_mod.deliver(contact, payload, channel=channel, dry_run=dry_run)
    return contact, results, share_mod.spoken_summary(contact, payload, results)


@companion_app.command("send")
def companion_send(
    to: Annotated[str, typer.Option("--to", "-t", help="Contact tag.")],
    song: Annotated[bool, typer.Option("--song", help="Send the current song.")] = False,
    file: Annotated[str | None, typer.Option("--file", help="Send a file.")] = None,
    clipboard_file: Annotated[bool, typer.Option("--clipboard-file", help="Send the file copied in Explorer.")] = False,
    url: Annotated[str | None, typer.Option("--url", help="Send a link.")] = None,
    text: Annotated[str | None, typer.Option("--text", help="A note to include.")] = None,
    title: Annotated[str | None, typer.Option("--title", help="Song title when nothing is playing.")] = None,
    artist: Annotated[str | None, typer.Option("--artist")] = None,
    channel: Annotated[str | None, typer.Option("--channel", help="telegram|instagram|facebook|clipboard")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Send what you're looking at to a tagged contact."""
    try:
        payload = _payload_from_options(song=song, file=file, clipboard_file=clipboard_file, url=url, text=text, title=title, artist=artist)
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(2) from exc
    contact, results, spoken = _send_payload(to, payload, channel=channel, dry_run=dry_run)
    if json_output:
        print(json.dumps({"ok": bool(contact) and any(r.ok for r in results), "spoken": spoken,
                          "results": [r.__dict__ for r in results]}, ensure_ascii=False))
        return
    for result in results:
        mark = "[green]✓[/green]" if result.ok else "[red]✗[/red]"
        console.print(f"{mark} {result.channel}: {result.detail}")
    console.print(spoken)
    if play:
        _speak(spoken, play=True, voice=None, provider=None, lang=None)


@companion_app.command("share")
def companion_share(
    utterance: Annotated[str, typer.Argument(help="What you said, e.g. 'send this song to yannick'.")],
    channel: Annotated[str | None, typer.Option("--channel")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    play: Annotated[bool, typer.Option("--play/--no-play")] = True,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Parse a spoken share request and do it."""
    kind, tag = share_mod.parse_intent(utterance)
    if not tag:
        spoken = "I heard a share request but not who to send it to."
        if json_output:
            print(json.dumps({"ok": False, "spoken": spoken}, ensure_ascii=False))
        else:
            console.print(spoken)
        raise typer.Exit(2)
    if kind == "file":
        path = share_mod.clipboard_file()
        if not path:
            spoken = "I don't see a file on the clipboard. Copy the file, then say it again."
            if json_output:
                print(json.dumps({"ok": False, "spoken": spoken}, ensure_ascii=False))
            else:
                console.print(spoken)
            raise typer.Exit(1)
        payload = share_mod.Payload(kind="file", path=path)
    elif kind == "url":
        spoken = "I cannot read the current link yet — say 'send this link' after copying it."
        if json_output:
            print(json.dumps({"ok": False, "spoken": spoken}, ensure_ascii=False))
        else:
            console.print(spoken)
        raise typer.Exit(1)
    else:
        payload = share_mod.current_song()
        if payload is None:
            spoken = "No song is playing right now — open YouTube Music or name the track."
            if json_output:
                print(json.dumps({"ok": False, "spoken": spoken}, ensure_ascii=False))
            else:
                console.print(spoken)
            raise typer.Exit(1)
    contact, results, spoken = _send_payload(tag, payload, channel=channel, dry_run=dry_run)
    if json_output:
        print(json.dumps({"ok": bool(contact) and any(r.ok for r in results), "spoken": spoken,
                          "results": [r.__dict__ for r in results]}, ensure_ascii=False))
    else:
        console.print(spoken)
    if play:
        _speak(spoken, play=True, voice=None, provider=None, lang=None)



@companion_app.command("voice-note")
def companion_voice_note(
    to: Annotated[str, typer.Option("--to", "-t", help="Contact tag.")],
    text: Annotated[str, typer.Option("--text", "-x", help="What the note says.")],
    lang: Annotated[str, typer.Option("--lang", "-l")] = "fr",
    provider: Annotated[str | None, typer.Option("--provider", "-p", help="elevenlabs|edge|openai|mimo")] = None,
    voice: Annotated[str | None, typer.Option("--voice", "-v")] = None,
    style: Annotated[str | None, typer.Option("--style", help="Provider style/prompt, e.g. 'articulate, warm'.")] = None,
    channel: Annotated[str | None, typer.Option("--channel")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Render the audio but do not send.")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Generate an AI voice note and send it to a tagged contact."""
    contact = share_mod.resolve(to)
    if contact is None:
        spoken = f"I don't have a contact tagged {to}."
        if json_output:
            print(json.dumps({"ok": False, "spoken": spoken}, ensure_ascii=False))
        else:
            console.print(spoken)
        raise typer.Exit(1)
    try:
        path = share_mod.synthesize_voice(
            text, provider=provider, voice=voice, lang=lang, style=style
        )
    except Exception as exc:  # noqa: BLE001
        if json_output:
            print(json.dumps({"ok": False, "spoken": f"Voice generation failed: {exc}"}, ensure_ascii=False))
        else:
            console.print(f"[red]voice generation failed:[/red] {exc}")
        raise typer.Exit(1) from exc
    payload = share_mod.Payload(kind="file", path=path)
    results = share_mod.deliver(contact, payload, channel=channel, dry_run=dry_run)
    ok = [r for r in results if r.ok]
    spoken = (
        f"Sent your voice note to {contact.name} via {', '.join(r.channel for r in ok)}."
        if ok
        else f"I couldn't send the voice note to {contact.name}: {results[0].detail if results else 'no channel'}"
    )
    if json_output:
        print(json.dumps({"ok": bool(ok), "spoken": spoken, "audio": path,
                          "results": [r.__dict__ for r in results]}, ensure_ascii=False))
        return
    console.print(f"[dim]audio:[/dim] {path}")
    for result in results:
        mark = "[green]✓[/green]" if result.ok else "[red]✗[/red]"
        console.print(f"{mark} {result.channel}: {result.detail}")
    console.print(spoken)


def main() -> None:  # pragma: no cover - standalone entry
    companion_app()


if __name__ == "__main__":  # pragma: no cover
    main()













