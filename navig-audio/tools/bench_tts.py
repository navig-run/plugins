#!/usr/bin/env python3
"""Benchmark the offline TTS engine — real measurements, no marketing.

For every installed pack (fr / ru / en), in a FRESH child process per pack so cold
numbers are honestly cold, this measures:

* **time-to-first-audio, cold** — sherpa-onnx import + engine load + first synthesis,
  the price the very first offline utterance pays in a new process;
* **time-to-first-audio, warm** — the first synthesis once the engine is cached;
* **real-time factor (RTF)** — synthesis seconds / audio seconds on the warm engine
  (below 1.0 means it keeps up with playback), per sentence length;
* **peak RSS** — the process's peak resident set (native onnxruntime buffers included),
  not a Python-only allocator view.

Writes into ``--out`` (default ``<repo>/.dev/reports/voice/``, a gitignored dev
artifact):

* ``bench-<utc>.md``     — results with hardware/OS/version context;
* ``samples/…/*.wav``    — the synthesized clips (written by each child, warm);
* ``listening-sheet.md`` — sample paths in RANDOMIZED order beside the text each should
  say, with no quality claims: a blind listen, not a review.

Flags: ``--packs-dir DIR`` (defaults to the config-dir packs root) · ``--out DIR`` ·
``--repeats N`` · ``--pack NAME`` (repeatable) · ``--json``.

Run it with an interpreter that has the engine and the packs, e.g.::

    .dev/tmp/venv-ttsbench/Scripts/python plugins/navig-audio/tools/bench_tts.py
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# ── make the tree this tool ships in importable (worktree-safe, from THIS file) ─
_PLUGIN = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN.parents[1]
for _path in (
    _REPO / "registry" / "sdk" / "python",  # navig_sdk
    _REPO / "core",  # navig
    _REPO / "plugins" / "navig-media-core",
    _REPO / "plugins" / "navig-generate",
    _PLUGIN,  # navig_audio
):
    if _path.is_dir():
        sys.path.insert(0, str(_path))

DEFAULT_OUT = _REPO / ".dev" / "reports" / "voice"

#: One sentence per length class per language — fr/ru/en text the voices must actually say.
SENTENCES: dict[str, dict[str, str]] = {
    "en": {
        "short": "The kettle is boiling.",
        "medium": "NAVIG reads this page aloud without sending a single word to the internet.",
        "long": (
            "Offline speech is not a demo: the model, the phonemiser and the text all stay "
            "on this machine, and the measurement you see here is the one your ears will "
            "check when you play the samples."
        ),
    },
    "fr": {
        "short": "La bouilloire bout.",
        "medium": "NAVIG lit cette page à voix haute sans envoyer un seul mot sur internet.",
        "long": (
            "La synthèse hors ligne n'est pas une démonstration : le modèle, le phonétiseur "
            "et le texte restent tous sur cette machine, et la mesure que vous voyez ici est "
            "celle que vos oreilles vérifieront en écoutant les échantillons."
        ),
    },
    "ru": {
        "short": "Чайник закипает.",
        "medium": "NAVIG читает эту страницу вслух, не отправляя ни слова в интернет.",
        "long": (
            "Синтез без сети — не демонстрация: модель, фонетизатор и текст остаются на этом "
            "компьютере, и то измерение, которое вы видите здесь, проверят ваши уши, когда вы "
            "прослушаете образцы."
        ),
    },
}
KINDS = ("short", "medium", "long")


def _peak_rss_bytes() -> int:
    """Peak resident set of THIS process, native allocations included."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.windll.kernel32
        # GetCurrentProcess's pseudo-handle MUST stay pointer-width: without the
        # restype the int truncates to 32 bits and the call gets ERROR_INVALID_HANDLE
        # (measured: returns 0 / peak 0, which reads as "no memory at all").
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        handle = kernel32.GetCurrentProcess()
        fn = getattr(kernel32, "K32GetProcessMemoryInfo", None) or ctypes.windll.psapi.GetProcessMemoryInfo
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        fn.restype = wintypes.BOOL
        ok = fn(handle, ctypes.byref(counters), counters.cb)
        return int(counters.PeakWorkingSetSize) if ok else 0
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return int(peak)  # bytes on macOS
    return int(peak) * 1024  # KiB on Linux


def _audio_seconds(wav_bytes: bytes) -> float:
    import io
    import wave

    with wave.open(io.BytesIO(wav_bytes)) as w:
        return w.getnframes() / float(w.getframerate())


def _configure_packs_root(packs_dir: Path | None) -> None:
    if packs_dir is None:
        return
    from navig_audio.voice import packs

    packs.packs_root = lambda: packs_dir  # type: ignore[assignment]


def run_pack_child(pack_name: str, packs_dir: Path | None, repeats: int, out_root: Path) -> dict:
    """One pack, one fresh process: cold load + first audio, then warm repeats + samples."""
    _configure_packs_root(packs_dir)
    from navig_audio.voice import local_tts, packs as pk

    spec = pk.get_pack(pack_name)
    lang = spec.lang
    out: dict = {"pack": pack_name, "lang": lang, "license": spec.license, "sentences": {}}

    ok, why = local_tts.readiness()
    if not ok:
        out["error"] = why
        return out

    # ── cold: sherpa import + engine load + first synthesis, timed together —
    # the price the first offline utterance pays in a fresh process.
    sentences = SENTENCES[lang]
    t0 = time.perf_counter()
    wav, sr, _ = local_tts.synthesize(sentences["medium"], voice=pack_name)
    cold_ttfa = time.perf_counter() - t0
    out["cold"] = {
        "ttfa_s": round(cold_ttfa, 3),
        "audio_s": round(_audio_seconds(wav), 3),
        "sentence": sentences["medium"],
    }

    # ── warm: per sentence, repeats — engine now cached; last run becomes the sample.
    for kind in KINDS:
        text = sentences[kind]
        times: list[float] = []
        audio_s = 0.0
        for i in range(repeats):
            t0 = time.perf_counter()
            wav, sr, _ = local_tts.synthesize(text, voice=pack_name)
            times.append(time.perf_counter() - t0)
            audio_s = _audio_seconds(wav)
            if i == repeats - 1:
                path = out_root / "samples" / pack_name / f"{kind}.wav"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(wav)
        if kind == "medium":
            out["warm_first_s"] = round(times[0], 3)  # warm time-to-first-audio
        times.sort()
        med = times[len(times) // 2]
        out["sentences"][kind] = {
            "chars": len(text),
            "audio_s": round(audio_s, 3),
            "warm_median_s": round(med, 3),
            "warm_min_s": round(times[0], 3),
            "warm_max_s": round(times[-1], 3),
            "rtf_median": round(med / audio_s, 3) if audio_s else None,
            "sample_wav_bytes": len(wav),
        }

    out["sample_rate"] = sr
    out["num_threads"] = local_tts.NUM_THREADS
    out["peak_rss_bytes"] = _peak_rss_bytes()
    return out


def _context() -> dict:
    ctx = {
        "date_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "processor": platform.processor() or "unknown",
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
        "implementation": platform.python_implementation(),
    }
    try:
        import sherpa_onnx  # noqa: PLC0415

        ctx["sherpa_onnx"] = getattr(sherpa_onnx, "__version__", "unknown")
    except Exception as exc:  # noqa: BLE001 — report the absence, do not abort the report
        ctx["sherpa_onnx"] = f"unavailable ({exc})"
    try:
        import numpy  # noqa: PLC0415

        ctx["numpy"] = numpy.__version__
    except Exception:  # noqa: BLE001
        ctx["numpy"] = "unavailable"
    try:
        from importlib import metadata  # noqa: PLC0415

        ctx["navig_audio"] = metadata.version("navig-audio")
    except Exception:  # noqa: BLE001
        ctx["navig_audio"] = "source tree"
    try:
        ctx["git"] = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=_REPO,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10,
        ).stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        ctx["git"] = "unknown"
    return ctx


def _fmt(value, spec: str = ".2f") -> str:
    return format(value, spec) if isinstance(value, (int, float)) else "—"


def _summary_table(results: list[dict]) -> str:
    lines = [
        "| pack | lang | cold TTFA (s) | warm first (s) | warm median (s, med) | RTF (med) | peak RSS (MB) |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if r.get("error"):
            lines.append(f"| {r['pack']} | {r['lang']} | — | — | — | — | {r['error']} |")
            continue
        med = r["sentences"].get("medium", {})
        lines.append(
            f"| {r['pack']} | {r['lang']} | {_fmt(r['cold']['ttfa_s'])} "
            f"| {_fmt(r.get('warm_first_s'))} | {_fmt(med.get('warm_median_s'))} "
            f"| {_fmt(med.get('rtf_median'), '.3f')} | {r['peak_rss_bytes'] / 1e6:.0f} |"
        )
    return "\n".join(lines)


def _listening_sheet(results: list[dict], out_root: Path) -> str:
    """Randomized sample order + the text each must say. No quality claims anywhere."""
    rows = []
    for r in results:
        if r.get("error"):
            continue
        for kind in KINDS:
            rel = f"samples/{r['pack']}/{kind}.wav"
            if not (out_root / rel).is_file():
                continue
            rows.append({
                "path": rel,
                "lang": r["lang"],
                "pack": r["pack"],
                "kind": kind,
                "text": SENTENCES[r["lang"]][kind],
            })
    random.Random(20261018).shuffle(rows)  # fixed seed: the sheet is reproducible
    lines = [
        "# Blind listening sheet — offline voice packs",
        "",
        "Play each sample WITHOUT looking at its pack or quality column (there is none):",
        "write what you heard, then check the expected text below. Order is randomized.",
        "",
    ]
    for i, row in enumerate(rows, 1):
        lines += [
            f"## {i}. `{row['path']}`",
            "",
            f"- language: {row['lang']} · length: {row['kind']}",
            f"- expected text: {row['text']}",
            "- heard (notes): ",
            "",
        ]
    (out_root / "listening-sheet.md").write_text("\n".join(lines), encoding="utf-8")
    return str(out_root / "listening-sheet.md")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--packs-dir", type=Path, default=None, help="packs root (default: config-dir packs)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"report dir (default: {DEFAULT_OUT})")
    ap.add_argument("--repeats", type=int, default=3, help="warm repeats per sentence (default 3)")
    ap.add_argument("--pack", action="append", default=None, help="only this pack (repeatable)")
    ap.add_argument("--json", action="store_true", help="print the raw results as JSON")
    ap.add_argument("--_cold-run", default=None, help=argparse.SUPPRESS)  # child mode
    args = ap.parse_args()

    out_root = args.out.resolve()

    if args._cold_run:
        result = run_pack_child(args._cold_run, args.packs_dir, args.repeats, out_root)
        print(json.dumps(result, ensure_ascii=False))
        return 0

    from navig_audio.voice import packs as pk

    _configure_packs_root(args.packs_dir)
    installed = [p for p in pk.installed_packs() if not args.pack or p.name in args.pack]
    if not installed:
        print("No packs installed to benchmark.", file=sys.stderr)
        print("Install one:  navig voice packs install en_US-ljspeech-medium", file=sys.stderr)
        return 2
    try:
        import sherpa_onnx  # noqa: F401, PLC0415
    except Exception as exc:  # noqa: BLE001
        print(f"sherpa-onnx is not usable in this interpreter: {exc}", file=sys.stderr)
        print("Install the engine:  pip install 'navig-audio[local-tts]'", file=sys.stderr)
        return 2

    out_root.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    for spec in installed:
        # One child per pack: a fresh interpreter makes "cold" mean cold.
        cmd = [
            sys.executable, str(Path(__file__).resolve()), "--_cold-run", spec.name,
            "--repeats", str(args.repeats), "--out", str(out_root),
        ]
        if args.packs_dir is not None:
            cmd += ["--packs-dir", str(args.packs_dir)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=1800)
        if proc.returncode != 0:
            results.append({
                "pack": spec.name, "lang": spec.lang,
                "error": (proc.stderr or proc.stdout or "child failed").strip()[:400],
            })
            continue
        results.append(json.loads(proc.stdout))

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = out_root / f"bench-{stamp}.md"
    ctx = _context()
    lines = [
        "# Offline TTS benchmark — NAVIG voice packs",
        "",
        f"- date: {ctx['date_utc']} · git: {ctx['git']} · navig-audio: {ctx['navig_audio']}",
        f"- host: {ctx['platform']} · cpu: {ctx['processor']} · {ctx['cpu_count']} logical cores",
        f"- python: {ctx['python']} ({ctx['implementation']}) · sherpa-onnx: {ctx['sherpa_onnx']} · numpy: {ctx['numpy']}",
        f"- engine: CPU-only · warm repeats per sentence = {args.repeats}",
        "",
        "Cold TTFA = sherpa-onnx import + engine load + first synthesis in a fresh process.",
        "RTF = synthesis seconds / audio seconds (below 1.0 = faster than real time).",
        "",
        "## Summary",
        "",
        _summary_table(results),
        "",
        "## Per pack, per sentence",
        "",
    ]
    for r in results:
        lines.append(f"### {r['pack']} ({r['lang']}) — {r.get('license', '?')}")
        if r.get("error"):
            lines.append(f"- ERROR: {r['error']}")
            lines.append("")
            continue
        lines.append(
            f"- cold time-to-first-audio: **{r['cold']['ttfa_s']:.2f} s** "
            f"(audio {r['cold']['audio_s']:.2f} s)"
        )
        lines.append(f"- warm time-to-first-audio: **{r.get('warm_first_s', float('nan')):.2f} s**")
        lines.append(f"- peak RSS of this pack's bench process: **{r['peak_rss_bytes'] / 1e6:.0f} MB**")
        lines.append(
            f"- sample rate: {r.get('sample_rate')} Hz · engine threads: {r.get('num_threads')}"
        )
        lines.append("")
        lines.append("| sentence | chars | audio (s) | warm median (s) | warm min–max (s) | RTF |")
        lines.append("|---|---|---|---|---|---|")
        for kind in KINDS:
            s = r["sentences"].get(kind, {})
            lines.append(
                f"| {kind} | {s.get('chars')} | {s.get('audio_s')} | {s.get('warm_median_s')} "
                f"| {s.get('warm_min_s')}–{s.get('warm_max_s')} | {s.get('rtf_median')} |"
            )
        lines.append("")
    lines += ["Samples: `samples/<pack>/<kind>.wav`.", ""]
    report.write_text("\n".join(lines), encoding="utf-8")
    sheet = _listening_sheet(results, out_root)

    if args.json:
        print(json.dumps(
            {"context": ctx, "results": results, "report": str(report), "listening_sheet": sheet},
            indent=2, ensure_ascii=False,
        ))
    else:
        print(_summary_table(results))
        print(f"\nreport:    {report}")
        print(f"samples:   {out_root / 'samples'}")
        print(f"listening: {sheet}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
