"""
Generation service — the NAVIG Media workflow engine (owned by navig-generate).

Lives here, beside the provider clients it drives, so the shared library
``navig-media-core`` never imports ``navig_generate``. The old paths
``navig_media_core.media.generation_service`` and ``navig.media.generation_service`` are
identity aliases of this module (see ADR-0002).

Turns the stateless generators (:mod:`navig_generate.tools.image_generation` etc.) into a
stateful, project-aware, versioned loop, and adds the derivative + processing
operations a real asset pipeline needs:

    generate(brief)      enrich w/ project context → run provider → stage every
                         variant into the refs library + a store row ("generated")
    reroll(id)           "next": same brief + group, a fresh variant
    edit(id, instr)      instruction edit (OpenAI gpt-image) — "make it more normal"
    remove_background(id) transparent-PNG cutout (Recraft)
    redesign(id, prompt) reference-based img2img redesign (Recraft)
    process(id, ops)     LOCAL pixel pipeline — crop/palette/chroma-key/downscale
    ingest(paths)        pull EXTERNALLY-generated files (Midjourney, …) into refs
    contact_sheet(...)   montage for review;  extract_palette(...) palette DNA
    keep/reject(id)      promote into refs/<category>  |  retain in .rejected
    history()            the gallery

Every derivative is a NEW variant in the SAME group (lineage in `context`), so
edits/redesigns/processed sprites sit beside their source in the strip and are
never destructive. Provider ops are async; local ops (process/ingest/…) are sync.
"""

from __future__ import annotations

import logging
import tempfile
import uuid
from pathlib import Path
from typing import Any

from navig_media_core.media import context_builder, refs_library
from navig_media_core.generated_media import get_generated_media

logger = logging.getLogger("navig.media.generation_service")

_EXT = {"image": ".png", "video": ".mp4", "audio": ".mp3", "text": ".md"}
VALID_MODALITIES = ("image", "video", "audio", "text")


def _new_id() -> str:
    return uuid.uuid4().hex


# ── Persistence helper ───────────────────────────────────────────────────────


def _space_root(space_dir: str | Path | None) -> Path:
    """The space a request belongs to: the one given, else the active space.

    Carried beside the refs root because a space's ``refs_dir`` may point anywhere
    (absolute, or more than ``.navig/refs`` deep), so the space cannot be derived from it.
    """
    if space_dir is not None:
        return Path(space_dir)
    from navig_media_core._compat import active_working_dir as get_active_working_dir

    return Path(get_active_working_dir())


def _rendered_by(obj: Any) -> str:
    """The provider id a result object carries (an enum or a plain string), else ""."""
    p = getattr(obj, "provider", None)
    return str(getattr(p, "value", p) or "")


def _persist_variant(
    root: Path,
    *,
    space: str | Path | None = None,
    group_id: str,
    modality: str,
    src: Path,
    ext: str,
    prompt: str,
    provider: str,
    model: str | None,
    seed: int | None,
    params: dict[str, Any],
    context: dict[str, Any],
    license: str | None = None,
) -> dict[str, Any]:
    """Stage a produced file into refs + write a store row. Returns the row."""
    store = get_generated_media()
    media_id = _new_id()
    meta = {"group": group_id, "prompt": prompt, "provider": provider or "",
            "model": model, "seed": seed, "context": context, "license": license}
    staged = refs_library.stage(root, media_id=media_id, modality=modality, ext=ext,
                                src=Path(src), meta=meta)
    store.create(
        id=media_id, group_id=group_id, modality=modality, prompt=prompt,
        provider=provider or "", model=model, seed=seed, params=params,
        context=context, path=str(staged), license=license,
        # Store the SPACE dir (not the refs root) so resolve_refs_root() can
        # reconstruct the root without double-nesting .navig/refs. The caller names it:
        # a configured refs_dir is not always <space>/.navig/refs. The parent.parent
        # fallback only serves a caller that predates the argument.
        space=str(space) if space is not None else str(Path(root).parent.parent),
    )
    return store.get(media_id)


def _variant_path(row: dict[str, Any]) -> str | None:
    """The row's file — re-found under its space's refs root when the stored path is stale.

    A row stores an absolute path, so moving the library (a ``refs_dir`` override) would
    otherwise make every existing variant look missing. A re-found path is written back
    to the row (and the store) so history links heal too.
    """
    stored = row.get("path")
    if stored and Path(stored).exists():
        return stored
    found = refs_library.find_variant(refs_library.resolve_refs_root(row.get("space")), row["id"])
    if found is None:
        return None
    row["path"] = str(found)
    get_generated_media().update(row["id"], path=row["path"])
    return row["path"]


# ── Provider runner (generate) ───────────────────────────────────────────────

#: Which config field carries the model id for each provider. A requested ``model``
#: is written there, so the media API's model choice reaches the provider call
#: instead of only being recorded as metadata.
_IMAGE_MODEL_FIELD = {
    "openai": "openai_image_model", "openai_gpt_image": "openai_image_model",
    "recraft": "recraft_model", "gemini_flash": "gemini_flash_model",
    "gemini_pro": "gemini_pro_model", "elevenlabs": "eleven_model",
}
_VIDEO_MODEL_FIELD = {
    "gemini_veo": "veo_model", "replicate": "replicate_model", "runway": "runway_model",
    "luma": "luma_model", "elevenlabs": "eleven_model",
}


def _apply_model(cfg: Any, provider: str | None, model: str | None, fields: dict) -> None:
    """Point the effective provider's model field at a requested ``model``."""
    if not model:
        return
    active = provider or getattr(getattr(cfg, "provider", None), "value", None)
    field = fields.get(active or "")
    if field:
        setattr(cfg, field, model)


async def _run_provider(
    modality: str,
    enriched_prompt: str,
    *,
    provider: str | None,
    size: str | None,
    kind: str,
    duration_s: float | None,
    n: int,
    seed: int | None,
    out_dir: Path,
    quality: str | None = None,
    preset_system: str | None = None,
    model: str | None = None,
) -> list[Any]:
    """Run the right generator into ``out_dir``; return a list of result objects.

    Dispatch order: a facet-registered backend (navig-image / -video / -audio /
    -text via ``navig_media_core.media.types.register_generator``) wins; otherwise fall back
    to the built-in per-modality backends below. This is the Phase-3 seam — the
    engine stays in core; facets plug their generators in.
    """
    from navig_media_core.media.types import get_generator  # noqa: PLC0415

    _backend = get_generator(modality)
    if _backend is not None:
        extra = {"preset_system": preset_system} if preset_system else {}
        return await _backend(
            enriched_prompt, provider=provider, size=size, kind=kind,
            duration_s=duration_s, n=n, seed=seed, out_dir=out_dir, **extra,
        )

    if modality == "image":
        from navig_generate.tools.image_generation import (
            ImageGenerationConfig,
            ImageGenerator,
            ImageProvider,
            ImageQuality,
            ImageSize,
        )

        cfg = ImageGenerationConfig.from_env()
        cfg.output_dir = str(out_dir)
        _apply_model(cfg, provider, model, _IMAGE_MODEL_FIELD)
        gen = ImageGenerator(cfg)
        try:
            # A size the enum does not know used to become None, which is the provider's
            # default -- so `--size 1024x1820` (a size Recraft accepts perfectly well)
            # quietly returned a SQUARE. Nothing said the request had been dropped, and a
            # square seed into an image-to-video model produces a square clip. Refuse
            # instead, and name what is accepted.
            known = {s.value for s in ImageSize}
            if size and size not in known:
                raise ValueError(
                    f"unknown --size {size!r} - supported: {', '.join(sorted(known))}. "
                    f"(Providers with their own size lists, such as Recraft, map from "
                    f"these; asking for a size outside them would be silently squared.)"
                )
            sz = ImageSize(size) if size else None
            # An explicit quality is what the operator asked for; an unknown value
            # is refused here (before the render) instead of silently downgrading
            # to the config default — same reason as the size check above.
            q = ImageQuality(quality) if quality else None
            return await gen.generate(
                enriched_prompt, size=sz, n=n, quality=q,
                provider=ImageProvider(provider) if provider else None, seed=seed,
            )
        finally:
            await gen.close()

    if modality == "video":
        from navig_generate.tools.video_generation import (
            VideoGenerationConfig,
            VideoGenerator,
            VideoProvider,
        )

        vcfg = VideoGenerationConfig.from_env()
        vcfg.output_dir = str(out_dir)
        _apply_model(vcfg, provider, model, _VIDEO_MODEL_FIELD)
        vgen = VideoGenerator(vcfg)
        try:
            vid = await vgen.generate(
                enriched_prompt,
                provider=VideoProvider(provider) if provider else None, seed=seed,
            )
            return [vid]
        finally:
            await vgen.close()

    if modality == "audio":
        from navig_generate.tools.audio_generation import AudioGenerationConfig, AudioGenerator

        acfg = AudioGenerationConfig.from_env()
        acfg.output_dir = str(out_dir)
        agen = AudioGenerator(acfg)
        try:
            aud = await agen.generate(enriched_prompt, kind=kind, duration_s=duration_s)
            return [aud]
        finally:
            await agen.close()

    raise ValueError(f"unknown modality: {modality}")


async def _generate_into_group(
    *, group_id, modality, enriched_prompt, context, provider, model, size, kind,
    duration_s, n, seed, root, quality=None, license=None, preset_system=None,
    space=None,
) -> list[dict[str, Any]]:
    ext = _EXT.get(modality, ".bin")
    variants: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="navig-generate-") as tmp:
        objs = await _run_provider(
            modality, enriched_prompt, provider=provider, size=size, quality=quality,
            kind=kind,
            duration_s=duration_s, n=n, seed=seed, out_dir=Path(tmp),
            preset_system=preset_system, model=model,
        )
        for obj in objs:
            local = getattr(obj, "local_path", None)
            if not local or not Path(local).exists():
                logger.warning("media variant produced no local file (%s); skipping", provider)
                continue
            variants.append(_persist_variant(
                root, space=space, group_id=group_id, modality=modality, src=Path(local), ext=ext,
                # Who actually rendered it: a default (or a spent default that fell
                # through to another account) has no requested provider to record.
                prompt=enriched_prompt, provider=provider or _rendered_by(obj),
                model=getattr(obj, "model", None) or model,
                seed=getattr(obj, "seed", None) if seed is None else seed,
                params={"size": size, "kind": kind, "duration_s": duration_s, "n": n,
                        **({"quality": quality} if quality else {})},
                context=context, license=license,
            ))
    return variants


# ── Preflight: name a doomed render BEFORE it starts ─────────────────────────


async def _preflight(modality: str, provider: str | None) -> list[str]:
    """Cheap plan/credit sanity before a render — one free GET, never fatal.

    ElevenLabs is the provider here with a readable meter: ``subscription()``
    reports tier and character balance, so an exhausted plan (or a Flows
    video/image call that 402s below Pro) is named up front instead of failing
    at request 5 of a batch — or after credits are already spent. Only the
    generator's OWN defaults are assumed when no provider is named (audio →
    elevenlabs; video/image default elsewhere, so they are skipped).

    The probe must never block a render that might work: any failure — no key,
    network, a schema change — returns no warnings and generation proceeds.
    """
    active = provider or ("elevenlabs" if modality == "audio" else None)
    if active != "elevenlabs":
        return []
    try:
        from navig_generate.tools.audio_generation import AudioGenerator

        gen = AudioGenerator()
        try:
            sub = await gen.subscription()
        finally:
            await gen.close()
    except Exception:  # noqa: BLE001 — a preflight that blocks is worse than none
        logger.debug("elevenlabs preflight unavailable", exc_info=True)
        return []

    warns: list[str] = []
    try:
        limit = int(sub.get("character_limit") or 0)
        used = int(sub.get("character_count") or 0)
        if limit and used >= limit:
            warns.append(
                f"ElevenLabs credits exhausted ({used}/{limit}) — the provider will refuse "
                "this render; they reset on the plan's cycle"
            )
        elif limit and used >= limit * 0.9:
            warns.append(f"ElevenLabs credits nearly exhausted ({used}/{limit} used)")
        if modality in ("video", "image"):
            tier = str(sub.get("tier") or "").lower()
            # Only KNOWN sub-Pro tiers warn — an unrecognised tier name must not
            # cry wolf on an account that may well be Pro.
            if tier in ("", "free", "trial", "creator"):
                warns.append(
                    f"ElevenLabs Flows {modality} needs a Pro plan or above (this key: "
                    f"{tier or 'unknown tier'}) — expect 402 paid_plan_required"
                )
    except Exception:  # noqa: BLE001 — a surprising payload still must not block
        logger.debug("elevenlabs preflight payload unexpected: %r", sub, exc_info=True)
    return warns


# Engine modality → the preset tool that configures it.
PRESET_TOOL = {"text": "text", "image": "image", "video": "video", "audio": "audio.generate"}


def apply_presets(
    *, modality: str, prompt: str, presets: list[str] | None, values: dict | None = None,
    overrides: dict | None = None, provider: str | None = None, model: str | None = None,
    size: str | None = None, quality: str | None = None, kind: str | None = None,
    duration_s: float | None = None, seed: int | None = None, record: bool = False,
) -> dict[str, Any]:
    """Resolve ``presets`` for one generation (``navig.presets``); reads presets only.

    Returns the request as it will run: the prompt (the user's text is kept; a style
    clause is appended after it), the text system addition, the provider settings the
    presets contributed (only where the caller left them unset; an explicit request
    always wins), and ``provenance`` to store with each variant. Raises
    ``navig.presets.PresetError`` (a ``ValueError``) or ``KeyError`` on a bad preset.
    """
    from navig.presets.resolve import resolve_ids  # noqa: PLC0415

    tool = PRESET_TOOL[modality]
    res = resolve_ids(list(presets or []), tool=tool, task=prompt, values=values,
                      overrides=overrides, use_default=False, record=record)
    out: dict[str, Any] = {
        "prompt": res.prompt, "preset_system": res.system_text or None,
        "provider": provider or res.provider or None, "model": model or res.model or None,
        "size": size, "quality": quality, "kind": kind,
        "duration_s": duration_s, "seed": seed,
        "provenance": res.provenance(), "notes": list(res.warnings),
    }
    params = res.params
    avoid = f"\n\nAvoid: {res.negative}." if res.negative else ""
    if modality == "text":
        out["kind"] = kind or params.get("kind")
    elif modality == "image":
        from navig.presets.adapters import translate_image  # noqa: PLC0415

        req = translate_image(out["provider"] or "", res.prompt, params, res.negative)
        out["prompt"] = req.prompt
        out["size"] = size or req.size
        # A preset's `params.quality` is the whole point of a quality preset
        # (`image/style/graphic-novel` carries `quality: high`); it used to be
        # translated and then dropped on the floor.
        out["quality"] = quality or req.quality
        if seed is None and req.seed is not None:
            out["seed"] = req.seed
        out["notes"] += req.notes
    elif modality == "video":
        out["prompt"] = res.prompt + avoid
    elif modality == "audio":
        out["kind"] = kind or params.get("kind")
        out["duration_s"] = duration_s if duration_s is not None else params.get("duration_s")
        out["prompt"] = res.prompt + avoid
    out["provenance"]["notes"] = out["notes"]
    return out


async def generate(
    *, modality, prompt, provider=None, model=None, placement=None, palette=None,
    reference_ref=None, size=None, quality=None, kind=None, duration_s=None, n=1, seed=None,
    license=None, space_dir=None, presets=None, preset_values=None, preset_overrides=None,
) -> dict[str, Any]:
    """Generate variant(s) for a brief; stage + persist each. Returns the group.

    The result carries ``preflight``: warnings worth showing BEFORE the variants
    (plan/credit facts — see :func:`_preflight`), empty when nothing needs saying.

    ``quality`` (``low | medium | high``; ``standard``/``hd`` alias medium/high on
    OpenAI) overrides ``generate.default_quality`` for this run only.

    ``presets`` (ids from ``navig.presets``) shape the request; see
    :func:`apply_presets`. Which presets applied, at which version, is stored in each
    variant's context under ``presets``.
    """
    if modality not in VALID_MODALITIES:
        raise ValueError(f"modality must be one of {VALID_MODALITIES}")
    preset_system = None
    preset_ctx = None
    if presets:
        applied = apply_presets(
            modality=modality, prompt=prompt, presets=presets, values=preset_values,
            overrides=preset_overrides, provider=provider, model=model, size=size,
            quality=quality, kind=kind,
            duration_s=duration_s, seed=seed, record=True,
        )
        prompt, preset_system = applied["prompt"], applied["preset_system"]
        provider, model, size = applied["provider"], applied["model"], applied["size"]
        quality = applied.get("quality") or quality
        kind, duration_s, seed = applied["kind"], applied["duration_s"], applied["seed"]
        preset_ctx = applied["provenance"]
    if not str(prompt or "").strip():
        # An empty brief (e.g. an unset "$PROMPT" in a shell loop) still bills every
        # variant and yields an image of nothing — refuse before any provider call.
        raise ValueError("prompt is empty — nothing to generate")
    kind = kind or "music"  # the engine's historical default (audio)
    preflight = await _preflight(modality, provider)
    for w in preflight:
        logger.warning("preflight: %s", w)
    space = _space_root(space_dir)
    root = refs_library.resolve_refs_root(space)
    refs_library.ensure_layout(root)
    built = context_builder.build_context(
        prompt, placement=placement, palette=palette,
        reference_ref=reference_ref, space_dir=space,
    )
    if preset_ctx is not None:
        built["context"] = {**built["context"], "presets": preset_ctx}
    group_id = _new_id()
    try:
        variants = await _generate_into_group(
            group_id=group_id, modality=modality, enriched_prompt=built["enriched_prompt"],
            context=built["context"], provider=provider, model=model, size=size, quality=quality,
            kind=kind,
            duration_s=duration_s, n=n, seed=seed, root=root, license=license,
            preset_system=preset_system, space=space,
        )
    except Exception as exc:
        # The preflight explains exactly this failure: carry it on the error so a
        # caller that never gets the result can still show it (``exc.preflight``).
        if preflight:
            try:
                exc.preflight = list(preflight)
            except AttributeError:  # an exception type that refuses new attributes
                pass
        raise
    return {"group_id": group_id, "enriched_prompt": built["enriched_prompt"],
            "context": built["context"], "preflight": preflight, "variants": variants}


async def reroll(source_id: str, *, seed: int | None = None) -> dict[str, Any]:
    """"Next": generate a fresh variant using the source's brief + group."""
    store = get_generated_media()
    row = store.get(source_id)
    if row is None:
        raise ValueError(f"no such variant: {source_id}")
    params = row.get("params") or {}
    root = refs_library.resolve_refs_root(row.get("space"))
    variants = await _generate_into_group(
        group_id=row["group_id"], modality=row["modality"], enriched_prompt=row["prompt"],
        context=row.get("context") or {}, provider=row.get("provider") or None,
        model=row.get("model"), size=params.get("size"), kind=params.get("kind") or "music",
        duration_s=params.get("duration_s"), n=1, seed=seed, root=root,
        quality=params.get("quality"), license=row.get("license"), space=row.get("space"),
    )
    return {"group_id": row["group_id"], "variants": variants}


# ── Derivative image ops (edit / remove-bg / redesign) ───────────────────────


async def _image_op(source_id: str, op: str, runner) -> dict[str, Any]:
    """Shared plumbing: load source → run an ImageGenerator coroutine → persist.

    `runner(gen, src_path)` returns a GeneratedImage.
    """
    store = get_generated_media()
    row = store.get(source_id)
    if row is None:
        raise ValueError(f"no such variant: {source_id}")
    if row["modality"] != "image":
        raise ValueError(f"{op} only applies to images")
    if not _variant_path(row):
        raise ValueError("source image file is missing")

    root = refs_library.resolve_refs_root(row.get("space"))
    from navig_generate.tools.image_generation import ImageGenerationConfig, ImageGenerator

    gen = ImageGenerator(ImageGenerationConfig.from_env())
    try:
        img = await runner(gen, row["path"])
        with tempfile.TemporaryDirectory(prefix="navig-op-") as tmp:
            out = Path(tmp) / "out.png"
            await img.save_to_file(str(out))
            ctx = dict(row.get("context") or {})
            ctx.update({"derived_from": source_id, "op": op})
            return _persist_variant(
                root, space=row.get("space"), group_id=row["group_id"], modality="image", src=out, ext=".png",
                prompt=img.prompt, provider=img.provider.value, model=img.model,
                seed=None, params={"op": op}, context=ctx, license=row.get("license"),
            )
    finally:
        await gen.close()


async def edit(
    source_id: str, instruction: str, *, mask_path: str | None = None, provider: str | None = None,
) -> dict[str, Any]:
    """Instruction-edit a variant (e.g. 'make this more normal, no cape').

    `provider` picks the editor: omit for OpenAI gpt-image, or gemini_pro / gemini_flash.
    """
    from navig_generate.tools.image_generation import ImageProvider  # noqa: PLC0415

    chosen = ImageProvider(provider) if provider else None
    return await _image_op(source_id, "edit",
                           lambda g, p: g.edit(p, instruction, mask_path=mask_path, provider=chosen))


async def remove_background(source_id: str) -> dict[str, Any]:
    """Cut out the background of a variant → transparent PNG (Recraft)."""
    return await _image_op(source_id, "remove_background", lambda g, p: g.remove_background(p))


async def redesign(source_id: str, prompt: str, *, strength: float = 0.4) -> dict[str, Any]:
    """Reference-based img2img redesign of a variant (Recraft)."""
    return await _image_op(source_id, "redesign", lambda g, p: g.img2img(p, prompt, strength=strength))


# ── Audio ops: voice isolator + transcription (ElevenLabs on the same key) ───


def _audio_source(media_id: str, op: str):
    """Load an audio variant + its refs root, refusing anything that cannot run."""
    store = get_generated_media()
    row = store.get(media_id)
    if row is None:
        raise ValueError(f"no such variant: {media_id}")
    if row["modality"] != "audio":
        raise ValueError(f"{op} only applies to audio variants")
    if not _variant_path(row):
        raise ValueError("source audio file is missing")
    return row, refs_library.resolve_refs_root(row.get("space"))


async def _audio_generator():
    from navig_generate.tools.audio_generation import AudioGenerationConfig, AudioGenerator

    return AudioGenerator(AudioGenerationConfig(save_locally=False))


async def isolate(media_id: str) -> dict[str, Any]:
    """Strip background noise from an audio variant → a NEW variant in the same group.

    The Voice Isolator behind `navig generate eleven isolate` / `navig audio isolate`,
    reachable from the Generate app: source untouched, the cleaned take sits beside it
    in the strip like every other derivative.
    """
    row, root = _audio_source(media_id, "isolate")
    gen = await _audio_generator()
    try:
        cleaned = await gen.isolate_voice(row["path"])
    finally:
        await gen.close()
    if not cleaned:
        raise RuntimeError("isolation returned no audio (nothing was saved)")
    with tempfile.TemporaryDirectory(prefix="navig-isolate-") as tmp:
        out = Path(tmp) / "isolated.mp3"
        out.write_bytes(cleaned)
        ctx = dict(row.get("context") or {})
        ctx.update({"derived_from": media_id, "op": "isolate"})
        return _persist_variant(
            root, space=row.get("space"), group_id=row["group_id"], modality="audio", src=out, ext=".mp3",
            prompt=row["prompt"], provider="elevenlabs", model="audio-isolation",
            seed=None, params={"op": "isolate"}, context=ctx, license=row.get("license"),
        )


AUDIO_EXTS = {".wav", ".mp3", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".aif", ".aiff", ".wma", ".webm"}


def import_audio(src: str | Path, *, filename: str = "", space_dir: str | Path | None = None) -> dict[str, Any]:
    """Bring an audio file into the library as a new audio variant (its own group).

    The file is copied into the refs library (``refs_library.stage``); the original
    stays where it was. ``filename`` is the name the user dropped, kept as provenance.
    """
    path = Path(src)
    if not path.is_file():
        raise ValueError(f"no such file: {path}")
    ext = (Path(filename).suffix or path.suffix).lower()
    if ext not in AUDIO_EXTS:
        raise ValueError(f"not an audio file type NAVIG reads: {ext or '(none)'}")
    space = _space_root(space_dir)
    root = refs_library.resolve_refs_root(space)
    refs_library.ensure_layout(root)
    return _persist_variant(
        root, space=space, group_id=_new_id(), modality="audio", src=path, ext=ext,
        prompt=Path(filename).stem or path.stem, provider="upload", model=None, seed=None,
        params={"op": "import"}, context={"imported": True, "filename": filename or path.name},
    )


def persist_derivative(
    source_id: str, src: str | Path, *, op: str, ext: str, provider: str = "local",
    model: str | None = None, params: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Save a processed file as a NEW variant beside ``source_id`` (same group).

    The public form of what :func:`isolate` does: the source variant is untouched,
    and the result records ``derived_from`` + ``op`` so the strip shows its lineage.
    """
    store = get_generated_media()
    row = store.get(source_id)
    if row is None:
        raise ValueError(f"no such variant: {source_id}")
    root = refs_library.resolve_refs_root(row.get("space"))
    ctx = dict(row.get("context") or {})
    ctx.update(context or {})
    ctx.update({"derived_from": source_id, "op": op})
    return _persist_variant(
        root, space=row.get("space"), group_id=row["group_id"], modality=row["modality"], src=Path(src), ext=ext,
        prompt=row["prompt"], provider=provider, model=model, seed=None,
        params={"op": op, **(params or {})}, context=ctx, license=row.get("license"),
    )


async def transcribe(media_id: str) -> dict[str, Any]:
    """Transcribe an audio variant (ElevenLabs Scribe) — text out, NO new variant.

    Returns ``{id, text, language_code, words, audio_duration_secs}``; word count is
    the cheap signal that real speech came back rather than an empty transcript.
    """
    row, _root = _audio_source(media_id, "transcribe")
    gen = await _audio_generator()
    try:
        data = await gen.transcribe(row["path"])
    finally:
        await gen.close()
    return {
        "id": media_id,
        "text": str(data.get("text") or ""),
        "language_code": data.get("language_code"),
        "words": len(data.get("words") or []),
        "audio_duration_secs": data.get("audio_duration_secs"),
    }


# ── Local pixel processing (crop/palette/chroma-key/downscale) ───────────────


def process(source_id: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
    """Run the LOCAL pixel pipeline on a variant → a new processed variant.

    `ops` e.g. [{"op":"chroma_key","color":"#FF00FF"}, {"op":"quantize","colors":16},
                {"op":"downscale","size":64}]. Great for turning AI art into a
    game-ready sprite. Requires Pillow (navig_generate.media.processing).
    """
    from navig_generate.media import processing

    if not processing.pillow_available():
        raise ImportError("Pillow required for processing: pip install Pillow")
    store = get_generated_media()
    row = store.get(source_id)
    if row is None:
        raise ValueError(f"no such variant: {source_id}")
    if row["modality"] != "image":
        raise ValueError("process only applies to images")
    if not _variant_path(row):
        raise ValueError("source image file is missing")

    root = refs_library.resolve_refs_root(row.get("space"))
    with tempfile.TemporaryDirectory(prefix="navig-proc-") as tmp:
        out = Path(tmp) / "out.png"
        processing.pipeline(row["path"], out, ops)
        ctx = dict(row.get("context") or {})
        ctx.update({"derived_from": source_id, "op": "process", "ops": ops})
        return _persist_variant(
            root, space=row.get("space"), group_id=row["group_id"], modality="image", src=out, ext=".png",
            prompt=row["prompt"], provider="local:process", model="pillow-pipeline",
            seed=row.get("seed"), params={"ops": ops}, context=ctx, license=row.get("license"),
        )


# ── External-generator ingest ────────────────────────────────────────────────


def ingest(
    paths: list[str] | str,
    *,
    provider: str = "external",
    model: str | None = None,
    prompt: str = "",
    seed: int | None = None,
    license: str | None = None,
    space_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Pull externally-generated files (Midjourney/etc.) into the refs library.

    Accepts a directory (ingest every image in it) or a list of file paths. For
    each file, an adjacent ``<name>.json`` sidecar (if present) overrides
    prompt/provider/model/seed/license. Returns ``{group_id, variants:[…]}``.
    Nothing is imported into the game here — this is the reviewable staging step.
    """
    import json as _json

    space = _space_root(space_dir)
    root = refs_library.resolve_refs_root(space)
    refs_library.ensure_layout(root)
    files = _collect_files(paths)
    group_id = _new_id()
    variants: list[dict[str, Any]] = []
    for f in files:
        meta = {"provider": provider, "model": model, "prompt": prompt,
                "seed": seed, "license": license}
        sidecar = f.with_suffix(".json")
        if sidecar.exists():
            try:
                meta.update({k: v for k, v in _json.loads(sidecar.read_text(encoding="utf-8")).items()
                             if k in meta})
            except Exception:  # noqa: BLE001
                pass
        variants.append(_persist_variant(
            root, space=space, group_id=group_id, modality="image", src=f, ext=f.suffix or ".png",
            prompt=meta["prompt"] or "", provider=meta["provider"] or "external",
            model=meta["model"], seed=meta["seed"],
            params={"ingested_from": str(f)},
            context={"ingested": True, "source_file": str(f)}, license=meta["license"],
        ))
    return {"group_id": group_id, "variants": variants, "count": len(variants)}


def _collect_files(paths: list[str] | str) -> list[Path]:
    exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
    out: list[Path] = []
    items = [paths] if isinstance(paths, str) else list(paths)
    for item in items:
        p = Path(item)
        if p.is_dir():
            out.extend(sorted(f for f in p.iterdir() if f.suffix.lower() in exts))
        elif p.is_file():
            out.append(p)
    return out


# ── Review aids (contact sheet, palette DNA) ─────────────────────────────────


def contact_sheet(
    *, modality: str | None = "image", status: str | None = None,
    group_id: str | None = None, cols: int = 6, space_dir: str | Path | None = None,
) -> str:
    """Build a review montage of variants (a group, or a status filter). Returns path."""
    from navig_generate.media import processing

    if not processing.pillow_available():
        raise ImportError("Pillow required for contact sheets: pip install Pillow")
    store = get_generated_media()
    rows = store.list_group(group_id) if group_id else store.list(
        modality=modality, status=status,
        space=str(space_dir) if space_dir else None, limit=200,
    )
    paths = [p for p in (_variant_path(r) for r in rows) if p]
    if not paths:
        raise ValueError("no variant files to montage")
    root = refs_library.resolve_refs_root(space_dir if space_dir else rows[0].get("space"))
    refs_library.ensure_layout(root)
    dst = root / f"contact-{_new_id()[:8]}.png"
    return processing.contact_sheet(paths, dst, cols=cols)


def extract_palette(source: str, *, colors: int = 16) -> list[str]:
    """Extract a hex palette from a directory of reference frames (or kept refs)."""
    from navig_generate.media import processing

    if not processing.pillow_available():
        raise ImportError("Pillow required for palette extraction: pip install Pillow")
    paths = [str(p) for p in _collect_files(source)]
    if not paths:
        raise ValueError("no images found to sample")
    return processing.extract_palette(paths, colors=colors)


# ── Keep / reject / history ──────────────────────────────────────────────────


def keep(media_id: str) -> dict[str, Any] | None:
    store = get_generated_media()
    row = store.get(media_id)
    if row is None:
        return None
    root = refs_library.resolve_refs_root(row.get("space"))
    dest = refs_library.promote(root, media_id, row["modality"])
    store.set_status(media_id, "kept", path=str(dest))
    return store.get(media_id)


def reject(media_id: str) -> dict[str, Any] | None:
    store = get_generated_media()
    row = store.get(media_id)
    if row is None:
        return None
    root = refs_library.resolve_refs_root(row.get("space"))
    dest = refs_library.reject(root, media_id)
    store.set_status(media_id, "rejected", path=str(dest))
    return store.get(media_id)


def set_license(media_id: str, license: str) -> dict[str, Any] | None:
    """Record/patch the license for a variant (provenance)."""
    store = get_generated_media()
    if not store.update(media_id, license=license):
        return None
    return store.get(media_id)


def active_space_key() -> str | None:
    """The active space's key as stored on rows (for space-scoped queries)."""
    try:
        from navig_media_core._compat import active_working_dir as get_active_working_dir

        return str(get_active_working_dir())
    except Exception:  # noqa: BLE001
        return None


def cwd_space_dir() -> Path:
    """The space a CLI invocation should act on: the project you're STANDING IN.

    Walks up from the caller's ORIGINAL launch directory (``NAVIG_INVOCATION_CWD``,
    stamped by the CLI *before* it chdirs to the pinned space) to the nearest
    ``.navig/`` — so ``navig media`` in a project folder scopes to that project,
    git-style. Falls back to the globally-active/pinned space when the launch dir
    isn't inside any space, or for non-CLI callers (deck/agent) where the env var
    is unset. The daemon/agent otherwise keep using ``get_active_working_dir()``.
    """
    import os  # noqa: PLC0415

    launch = os.environ.get("NAVIG_INVOCATION_CWD")
    if launch:
        cur = Path(launch)
        while True:
            try:
                if (cur / ".navig").is_dir():
                    return cur
            except OSError:
                break
            if cur.parent == cur:
                break
            cur = cur.parent
    from navig_media_core._compat import active_working_dir as get_active_working_dir

    return get_active_working_dir()


def history(
    *, modality=None, status=None, space=None, all_spaces=False, limit=200
) -> list[dict[str, Any]]:
    """Variants for the ACTIVE space by default; pass all_spaces=True for the global view.

    `space` overrides the active-space key explicitly (a space root path).
    """
    space_filter = None if all_spaces else (space or active_space_key())
    return get_generated_media().list(
        modality=modality, status=status, space=space_filter, limit=limit
    )
