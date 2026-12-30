"""The review card — a short magazine page, rendered as a PNG.

VS Code displays images natively on open, so one file lands in the Review column as a
readable card (no preview command to depend on). The Markdown twin is written for the CLI,
exports and grep. The card is deliberately small: a headline, one "about" line, at most six
delivery bullets, and the verification footer — generated from the session's own close-out
report, never invented.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

#: NAVIG's terminal palette, kept in one place for the card.
BG = "#0B0F14"
PANEL = "#10161D"
HAIRLINE = "#1F2933"
TEXT = "#E6EDF3"
MUTED = "#8B949E"
GREEN = "#3DDC97"
RED = "#FF7B72"
AMBER = "#F4C95D"

WIDTH = 1120
PAD = 64
MAX_BULLETS = 6

_FONT_CANDIDATES = {
    "sans": ("C:/Windows/Fonts/segoeui.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    "sans_bold": (
        "C:/Windows/Fonts/segoeuib.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ),
    "mono": ("C:/Windows/Fonts/consola.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
    "mono_bold": (
        "C:/Windows/Fonts/consolab.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    ),
}


def _font(kind: str, size: int):
    from PIL import ImageFont

    for candidate in _FONT_CANDIDATES.get(kind, ()):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def render_card_png(
    summary: dict[str, Any],
    out_path: Path,
    *,
    session_id: str = "",
    reviewed_at: str = "",
) -> Path:
    """Render one review card to *out_path* (PNG). Returns the path."""
    from PIL import Image, ImageDraw

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    safe = summary.get("verdict") == "safe_to_close"
    accent = GREEN if safe else RED
    verdict = "SESSION CAN BE CLOSED SAFELY" if safe else "SESSION CANNOT BE CLOSED SAFELY"
    headline = str(summary.get("headline") or "Session")
    about = str(summary.get("about") or "")
    bullets = [str(b) for b in (summary.get("bullets") or [])[:MAX_BULLETS]]
    verified = str(summary.get("verified") or "")
    remaining = str(summary.get("remaining") or "")
    blockers = ", ".join(str(c) for c in (summary.get("blocker_codes") or []) if c)

    # ── measure (so the card is exactly as tall as its content) ──────────────
    probe = Image.new("RGB", (WIDTH, 100), BG)
    measure = ImageDraw.Draw(probe)
    content_w = WIDTH - 2 * PAD
    title_font = _font("sans_bold", 44)
    about_font = _font("sans", 23)
    label_font = _font("mono_bold", 15)
    bullet_font = _font("sans", 22)
    meta_font = _font("mono", 15)
    pill_font = _font("mono_bold", 16)

    title_lines = _wrap(measure, headline, title_font, content_w)[:3]
    about_lines = _wrap(measure, about, about_font, content_w)[:3]
    bullet_lines = [(bullet, _wrap(measure, bullet, bullet_font, content_w - 34)) for bullet in bullets]
    verified_lines = _wrap(measure, verified, about_font, content_w)[:2] if verified else []
    remaining_lines = _wrap(measure, remaining, about_font, content_w)[:2] if remaining else []
    blocker_lines = _wrap(measure, blockers, meta_font, content_w)[:2] if blockers else []

    height = PAD
    height += 30  # top rail
    height += 44 + len(title_lines) * 54
    height += 12 + len(about_lines) * 32 + 24
    if bullet_lines:
        height += 28 + len(bullet_lines) * 2 + sum(len(lines) for _, lines in bullet_lines) * 32 + 24
    if verified_lines:
        height += 16 + len(verified_lines) * 32
    if remaining_lines:
        height += 12 + len(remaining_lines) * 32
    if blocker_lines:
        height += 12 + len(blocker_lines) * 22
    height += 34 + 20  # divider + footer
    height = max(height, 560)

    # ── draw ────────────────────────────────────────────────────────────────
    image = Image.new("RGB", (WIDTH, height), BG)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((1, 1, WIDTH - 2, height - 2), radius=18, outline=HAIRLINE, width=2)
    draw.rounded_rectangle((PAD - 24, PAD - 24, WIDTH - PAD + 24, height - PAD + 24), radius=12, fill=PANEL)

    y = PAD
    draw.text((PAD, y), "NAVIG  /  REVIEW", font=pill_font, fill=MUTED)
    pill = f"{'✅' if safe else '⛔'}  {verdict}"
    pill_w = int(draw.textlength(pill, font=pill_font)) + 32
    draw.rounded_rectangle(
        (WIDTH - PAD - pill_w, y - 6, WIDTH - PAD, y + 30), radius=8, outline=accent, width=2
    )
    draw.text((WIDTH - PAD - pill_w + 16, y), pill, font=pill_font, fill=accent)
    y += 54

    for line in title_lines:
        draw.text((PAD, y), line, font=title_font, fill=TEXT)
        y += 54
    y += 4
    for line in about_lines:
        draw.text((PAD, y), line, font=about_font, fill=MUTED)
        y += 32
    y += 18
    draw.line((PAD, y, WIDTH - PAD, y), fill=HAIRLINE, width=2)
    y += 24

    if bullet_lines:
        draw.text((PAD, y), "DELIVERED", font=label_font, fill=accent)
        y += 30
        for _, lines in bullet_lines:
            draw.ellipse((PAD + 2, y + 11, PAD + 12, y + 21), fill=accent)
            for index, line in enumerate(lines):
                draw.text((PAD + 30, y), line, font=bullet_font, fill=TEXT)
                y += 32
            y += 2
        y += 20

    if verified_lines:
        draw.text((PAD, y), "VERIFIED", font=label_font, fill=GREEN)
        y += 26
        for line in verified_lines:
            draw.text((PAD, y), line, font=about_font, fill=TEXT)
            y += 30
        y += 10
    if remaining_lines:
        draw.text((PAD, y), "REMAINING", font=label_font, fill=AMBER)
        y += 26
        for line in remaining_lines:
            draw.text((PAD, y), line, font=about_font, fill=TEXT)
            y += 30
    if blocker_lines:
        draw.text((PAD, y), "BLOCKERS", font=label_font, fill=RED)
        y += 24
        for line in blocker_lines:
            draw.text((PAD, y), line, font=meta_font, fill=MUTED)
            y += 22

    draw.line((PAD, height - PAD + 4, WIDTH - PAD, height - PAD + 4), fill=HAIRLINE, width=2)
    footer = f"{session_id[:8] or 'unresolved'}  ·  reviewed {reviewed_at or '—'}  ·  closure checked, not a fresh test audit"
    draw.text((PAD, height - PAD + 18), footer, font=meta_font, fill=MUTED)

    image.save(out_path, "PNG", optimize=True)
    return out_path
