"""Vertical reframe: 16:9 to 9:16 (or 1:1, 4:5) that follows whoever is speaking.

Faces are found five times a second (OpenCV — YuNet when navig-explore's model is present,
otherwise the Haar cascade OpenCV ships). The speaker is the face whose mouth area moves most
over the last second; the frame only switches to another face when that face has clearly
led for a full second. The crop centre glides toward the speaker with a speed limit, so the
picture never jerks. With no face, it holds where it was (or centres).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_video.lab.common import VideoLabError, _exe, frames, out_name, probe

TARGETS = {"9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350)}
SAMPLE_FPS = 5.0
PROXY_W = 640
MAX_PAN = 0.35  # of the frame width per second
SWITCH_HOLD_S = 1.0


@dataclass
class ReframeResult:
    source: str
    output: str | None
    target: str
    detector: str
    faces_seen_pct: float
    switches: int
    path: list[tuple[float, float]] = field(default_factory=list)  # (time, centre x 0..1)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["path"] = d["path"][:600]
        return d


def _detector():
    import cv2

    try:
        from navig_explore.vision.faces import get_engine  # noqa: F401 — present means the YuNet model may be cached

        from navig_explore.vision import faces as fx

        model = getattr(fx, "yunet_model_path", None)
        path = model() if callable(model) else None
        if path and Path(path).exists():
            det = cv2.FaceDetectorYN.create(str(path), "", (PROXY_W, 360))

            def run(img):
                det.setInputSize((img.shape[1], img.shape[0]))
                _, faces = det.detect(img)
                return [] if faces is None else [tuple(int(v) for v in f[:4]) for f in faces]
            return run, "yunet"
    except Exception:  # noqa: BLE001 — no navig-explore / no model: the cascade OpenCV ships is enough
        pass
    casc = cv2.CascadeClassifier(str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"))

    def run(img):
        gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        found = casc.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(img.shape[1] // 20,) * 2)
        return [tuple(int(v) for v in f) for f in found]
    return run, "haar"


def track(path: Path, info, detect) -> tuple[list[tuple[float, float]], float, int]:
    ph = int(round(PROXY_W * info.height / info.width / 2) * 2)
    samples = []  # (t, [(cx, cy, w, h, mouth_motion)])
    prev = None
    for i, img in enumerate(frames(path, width=PROXY_W, height=ph, fps=SAMPLE_FPS)):
        t = i / SAMPLE_FPS
        boxes = detect(img)
        g = img.mean(2).astype(np.float32)
        faces = []
        for (x, y, w, h) in boxes:
            m = g[y + int(h * 0.62): y + h, x + int(w * 0.2): x + int(w * 0.8)]
            mp = prev[y + int(h * 0.62): y + h, x + int(w * 0.2): x + int(w * 0.8)] if prev is not None else None
            motion = float(np.mean(np.abs(m - mp))) if mp is not None and mp.shape == m.shape and m.size else 0.0
            faces.append(((x + w / 2) / PROXY_W, (y + h / 2) / ph, w / PROXY_W, motion))
        samples.append((t, faces))
        prev = g
    if not samples:
        raise VideoLabError("no frames could be read")
    seen = sum(1 for _, f in samples if f) / len(samples)
    # Speaker choice with hysteresis: score = mouth motion summed over the last second.
    win = int(SAMPLE_FPS)
    target, current, lead_since, switches = [], None, None, 0
    for k, (t, faces) in enumerate(samples):
        if not faces:
            target.append((t, current[0] if current else 0.5))
            continue

        def score(cx: float) -> float:
            s = 0.0
            for _, fs in samples[max(0, k - win): k + 1]:
                near = [f for f in fs if abs(f[0] - cx) < 0.12]
                s += max((f[3] for f in near), default=0.0)
            return s

        best = max(faces, key=lambda f: score(f[0]))
        if current is None:
            current = best
        else:
            same = min(faces, key=lambda f: abs(f[0] - current[0]))
            if abs(same[0] - current[0]) < 0.12:
                current = same  # follow the same face as it moves
            if abs(best[0] - current[0]) >= 0.12 and score(best[0]) > 1.3 * score(current[0]) + 1e-6:
                lead_since = lead_since if lead_since is not None else t
                if t - lead_since >= SWITCH_HOLD_S:
                    current, lead_since = best, None
                    switches += 1
            else:
                lead_since = None
        target.append((t, current[0]))
    # Glide toward the target with a speed limit.
    path, x = [], target[0][1]
    step = MAX_PAN / SAMPLE_FPS
    for t, cx in target:
        x += float(np.clip(cx - x, -step, step))
        path.append((round(t, 2), round(x, 4)))
    return path, round(seen * 100, 1), switches


def reframe(src: Path | str, *, to: str = "9:16", out_dir: Path | str | None = None) -> ReframeResult:
    import cv2

    if to not in TARGETS:
        raise VideoLabError(f"target is one of {', '.join(TARGETS)}")
    path = Path(src)
    info = probe(path)
    tw, th = TARGETS[to]
    crop_h = info.height
    crop_w = int(round(crop_h * tw / th / 2) * 2)
    if crop_w > info.width:
        crop_w = info.width - info.width % 2
        crop_h = int(round(crop_w * th / tw / 2) * 2)
    detect, name = _detector()
    pth, seen, switches = track(path, info, detect)
    times = np.array([p[0] for p in pth])
    xs = np.array([p[1] for p in pth])
    dst = out_name(path, out_dir, f"reframe-{to.replace(':', 'x')}", ".mp4")
    fps = info.fps or 25.0
    enc = [_exe("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{tw}x{th}", "-r", f"{fps}", "-i", "-"]
    if info.has_audio:
        enc += ["-i", str(path), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k", "-shortest"]
    enc += ["-c:v", "libx264", "-preset", "medium", "-crf", "19", "-pix_fmt", "yuv420p", str(dst)]
    proc = subprocess.Popen(enc, stdin=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
    try:
        for i, img in enumerate(frames(path, width=info.width, height=info.height)):
            cx = float(np.interp(i / fps, times, xs)) * info.width
            x0 = int(np.clip(cx - crop_w / 2, 0, info.width - crop_w))
            y0 = (info.height - crop_h) // 2
            crop = img[y0:y0 + crop_h, x0:x0 + crop_w]
            proc.stdin.write(cv2.resize(crop, (tw, th), interpolation=cv2.INTER_AREA).tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode("utf-8", "replace")
        if proc.wait() != 0:
            raise VideoLabError(f"encoding the reframe failed: {err.strip().splitlines()[-1] if err.strip() else 'no output'}")
    finally:
        if proc.poll() is None:
            proc.kill()
    res = ReframeResult(str(path), str(dst), to, name, seen, switches, pth)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
