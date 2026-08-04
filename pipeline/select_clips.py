from __future__ import annotations
from dotenv import load_dotenv
load_dotenv()

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_MODEL = "gemini-2.0-flash"

INSTRUCTION = (
    "You are selecting short-form video clips (30-90 seconds) from a podcast "
    "transcript for social media. Find 5-8 candidate clips that: contain a "
    "complete thought with clear start/end, have a strong hook in the first 3 "
    "seconds, are engaging standalone without extra context, are broadly "
    "relatable (avoid clips that only land for one specific religious/cultural "
    "audience), and avoid anything that could look controversial or reflect "
    "badly on the speakers out of context. For each candidate output: "
    "start/end timestamp, a suggested caption under 100 characters, one "
    "sentence on why it works standalone, and a flag of 'safe_to_post' or "
    "'needs_human_review'."
)

RESPONSE_FORMAT = """

Respond with ONLY a JSON array (no prose, no markdown fences). Each element \
must have exactly these fields:
- "start": timestamp string "mm:ss" or "hh:mm:ss" matching the transcript
- "end": timestamp string "mm:ss" or "hh:mm:ss" matching the transcript
- "caption": suggested caption text, under 100 characters
- "reason": one sentence on why it works as a standalone clip
- "flag": "safe_to_post" or "needs_human_review\""""


def load_sentence_transcript(transcript_txt_path: Path) -> str:
    return transcript_txt_path.read_text(encoding="utf-8")


def expected_output_path(out_dir: Path, output_stem: str | None = None) -> Path:
    filename = f"{output_stem}_clip_candidates.json" if output_stem else "clip_candidates.json"
    return out_dir / filename


def load_candidates(candidates_path: Path) -> list[dict[str, Any]]:
    """Loads a clip_candidates.json — whether it was written by select_clips()
    or hand-authored. Accepts 'start'/'end' as either raw seconds or
    'mm:ss'/'hh:mm:ss' timestamp strings."""
    clips = json.loads(candidates_path.read_text(encoding="utf-8"))
    return _normalize_clip_timestamps(clips)


def select_clips(
    transcript_txt_path: Path,
    out_dir: Path | None = None,
    model: str = DEFAULT_MODEL,
    output_stem: str | None = None,
) -> list[dict[str, Any]]:
    transcript_text = load_sentence_transcript(transcript_txt_path)

    response_text = _call_gemini(transcript_text, model)
    clips = _parse_response(response_text)

    out_dir = out_dir or transcript_txt_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = expected_output_path(out_dir, output_stem)
    out_path.write_text(json.dumps(clips, indent=2), encoding="utf-8")

    return clips


def _call_gemini(transcript_text: str, model: str) -> str:
    from google import genai

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set (add it to .env or the environment)")

    prompt = (
        f"{INSTRUCTION}{RESPONSE_FORMAT}\n\n"
        f"TRANSCRIPT (with timestamps):\n{transcript_text}"
    )

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(model=model, contents=prompt)
    return response.text


def _parse_response(response_text: str) -> list[dict[str, Any]]:
    text = response_text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]

    clips = json.loads(text)
    return _normalize_clip_timestamps(clips)


def _normalize_clip_timestamps(clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for clip in clips:
        if isinstance(clip.get("start"), str):
            clip["start"] = _parse_ts(clip["start"])
        if isinstance(clip.get("end"), str):
            clip["end"] = _parse_ts(clip["end"])

    return clips


def _parse_ts(ts: str) -> float:
    parts = [float(p) for p in ts.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, s = parts
    return h * 3600 + m * 60 + s
