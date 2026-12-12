"""One-time creative inspection, cached to code/cache/creatives.json.

Every distinct media file referenced by ads.sqlite is inspected once with Claude vision:
- images are sent as-is (downscaled);
- videos are sampled with ffmpeg (one frame per second, plus every video-segment
  boundary in video_segment_metrics) and sent as timestamp-labelled frames.
The result is a structured "creative card" per media file. Planner calls then read the
card instead of re-sending pixels, so per-request cost does not include vision tokens.

Run: python3 code/main.py creatives [--workers 4] [--force]
"""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .data import DATASET, Dataset
from .llm import LLM

CACHE_PATH = Path(__file__).resolve().parents[1] / "cache" / "creatives.json"
FRAME_WIDTH = 512
MAX_FRAMES = 40

CARD_SCHEMA = {
    "type": "object",
    "properties": {
        "media_kind": {"type": "string", "enum": ["image", "video"]},
        "summary": {"type": "string"},
        "subjects": {"type": "array", "items": {"type": "string"}},
        "product_visible": {"type": "string"},
        "text_on_media": {"type": "array", "items": {"type": "string"}},
        "background_setting": {"type": "string"},
        "offer_or_claim": {"type": "string"},
        "cta_visible": {"type": "string"},
        "language_of_text": {"type": "string"},
        "notable_details": {"type": "array", "items": {"type": "string"}},
        "scenes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "description": {"type": "string"},
                    "on_screen_text": {"type": "string"},
                },
                "required": ["start", "end", "description", "on_screen_text"],
                "additionalProperties": False,
            },
        },
        "product_first_visible_at": {"type": ["string", "null"]},
        "opening_scene": {"type": "string"},
    },
    "required": ["media_kind", "summary", "subjects", "product_visible", "text_on_media",
                 "background_setting", "offer_or_claim", "cta_visible", "language_of_text",
                 "notable_details", "scenes", "product_first_visible_at", "opening_scene"],
    "additionalProperties": False,
}

PROMPT = """You are cataloguing an advertising creative so a media planner can cite exact details later without seeing it.
Brand: {brand}. Ad copy shown with it: {copy!r}. CTA button: {cta!r}.
{kind_note}
Describe only what is visible or legible. Quote on-screen text verbatim in its original language.
For videos, list scenes with mm:ss.s start/end times taken from the frame labels, say when the product or the demo first appears, and describe the opening scene precisely.
For images, leave scenes empty and set product_first_visible_at to null."""


def _mmss(seconds: float) -> str:
    m, s = divmod(seconds, 60)
    return f"{int(m):02d}:{s:04.1f}"


def media_files(ds: Dataset) -> dict[str, dict]:
    """Distinct media file -> one representative ad (for brand/copy context) and all ad ids."""
    out: dict[str, dict] = {}
    for ad in ds.ads.values():
        for rel in filter(None, (ad["media_path"] or "").split("\n")):
            rel = rel.strip()
            entry = out.setdefault(rel, {"ad": ad, "ad_ids": []})
            entry["ad_ids"].append(ad["ad_id"])
    return out


def _segment_bounds(ds: Dataset, ad_ids: list[str]) -> list[float]:
    bounds = set()
    for ad_id in ad_ids:
        for d in ds.deliveries_by_ad[ad_id]:
            for s in ds.segments_by_delivery[d["delivery_id"]]:
                bounds.add(s["segment_start_ms"] / 1000)
                bounds.add(s["segment_end_ms"] / 1000)
    return sorted(bounds)


def _duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def _frame(path: Path, t: float, tmp: Path) -> bytes | None:
    """One frame at t seconds, or None if the container yields no frame there."""
    dst = tmp / f"f_{t:.2f}.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path),
                    "-frames:v", "1", "-vf", f"scale={FRAME_WIDTH}:-2,format=yuvj420p", "-q:v", "4", str(dst)],
                   check=True)
    return dst.read_bytes() if dst.exists() else None


def _image_bytes(path: Path, tmp: Path) -> bytes:
    dst = tmp / "img.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vf",
                    f"scale='min({FRAME_WIDTH * 2},iw)':-2,format=yuvj420p", "-q:v", "3", str(dst)], check=True)
    return dst.read_bytes()


def _img_block(data: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(data).decode()}}


def build_content(ds: Dataset, rel: str, entry: dict) -> tuple[list[dict], dict]:
    path = DATASET / rel
    ad = entry["ad"]
    meta: dict = {"path": rel, "ad_ids": sorted(entry["ad_ids"])}
    content: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        if path.suffix.lower() == ".mp4":
            dur = _duration(path)
            step = 1.0 if dur <= MAX_FRAMES else dur / MAX_FRAMES
            times = {round(i * step, 2) for i in range(int(dur / step) + 1)}
            times |= {min(b, max(dur - 0.3, 0)) for b in _segment_bounds(ds, entry["ad_ids"])}
            times = sorted({round(t, 1) for t in times if t <= max(dur - 0.3, 0)})
            meta.update(duration_s=round(dur, 2), frames_at=[_mmss(t) for t in times])
            kind_note = (f"This is a {dur:.1f}s video. Each image below is one frame, preceded by "
                         f"its timestamp from the start of the original video.")
            for t in times:
                data = _frame(path, t, tmp)
                if data is None:
                    continue
                content.append({"type": "text", "text": f"t={_mmss(t)}"})
                content.append(_img_block(data))
        else:
            kind_note = "This is a still image."
            content.append(_img_block(_image_bytes(path, tmp)))
    content.append({"type": "text", "text": PROMPT.format(
        brand=ad["brand"], copy=ad["ad_copy"], cta=ad["cta"], kind_note=kind_note)})
    return content, meta


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def load_cache() -> dict:
    if CACHE_PATH.exists():
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    return {"cards": {}, "usage": []}


def build_cache(ds: Dataset, llm: LLM, workers: int = 4, force: bool = False) -> dict:
    cache = load_cache()
    files = media_files(ds)
    todo = []
    for rel, entry in sorted(files.items()):
        path = DATASET / rel
        if not path.exists():
            print(f"  missing media file, skipped: {rel}")
            continue
        h = _file_hash(path)
        card = cache["cards"].get(rel)
        if force or not card or card.get("hash") != h:
            todo.append((rel, entry, h))
    print(f"creative cache: {len(files)} media files, {len(todo)} to inspect")
    lock = threading.Lock()

    def work(item):
        rel, entry, h = item
        content, meta = build_content(ds, rel, entry)
        card, usage = llm.structured(content, CARD_SCHEMA, purpose="creative_card", max_tokens=6000)
        with lock:
            cache["cards"][rel] = {**meta, "hash": h, "card": card}
            cache["usage"].append(usage)
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"  ok {rel}")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in [ex.submit(work, t) for t in todo]:
            fut.result()
    return cache


def cards_for_ad(cache: dict, ds: Dataset, ad_id: str) -> list[dict]:
    ad = ds.ads.get(ad_id)
    if not ad:
        return []
    out = []
    for rel in filter(None, (ad["media_path"] or "").split("\n")):
        c = cache["cards"].get(rel.strip())
        if c:
            out.append({"path": rel.strip(), "duration_s": c.get("duration_s"), **c["card"]})
        else:
            out.append({"path": rel.strip(), "note": "media file not available for inspection"})
    return out
