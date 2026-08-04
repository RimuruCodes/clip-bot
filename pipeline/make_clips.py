from __future__ import annotations

import json
import os
import re
from pathlib import Path

import ffmpeg

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FONTS_DIR = PROJECT_ROOT / "assets" / "fonts"

OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920

# name -> (ASS alignment, MarginV) — margins are tuned against a 1920px-tall
# frame to clear a centered subject's face (bottom-third) or platform status
# bars (top-third)
POSITION_PRESETS = {
    "top-third": (8, 150),
    "center": (5, 0),
    "bottom-third": (2, 500),
}

SFX_VOLUME = 0.6  # fixed attenuation for short stingers; not exposed in config


def load_candidates(candidates_path: Path) -> list[dict]:
    """'start'/'end' may be raw seconds (as select_clips.py always writes) or
    'mm:ss'/'hh:mm:ss' strings (as a hand-authored clip_candidates.json might
    use), so both are normalized to float seconds here."""
    clips = json.loads(candidates_path.read_text(encoding="utf-8"))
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


def load_words(words_path: Path) -> list[dict]:
    return json.loads(words_path.read_text(encoding="utf-8"))


def make_clips(
    candidates_path: Path,
    words_path: Path,
    source_video: Path,
    clips_dir: Path,
    config: dict,
    job_name: str | None = None,
) -> list[Path]:
    """job_name namespaces output filenames — used in batch mode so clips from
    different source videos never collide or get mixed up in /clips."""
    candidates = load_candidates(candidates_path)
    words = load_words(words_path)
    style = config["caption_style"]
    sound = config.get("sound", {})

    clips_dir.mkdir(parents=True, exist_ok=True)
    output_paths = []
    prefix = f"{job_name}_" if job_name else ""

    for i, clip in enumerate(candidates, start=1):
        start, end = float(clip["start"]), float(clip["end"])
        slug = _slugify(clip.get("caption", ""))
        out_path = clips_dir / f"{prefix}{i:02d}_{slug}.mp4"

        clip_words = _words_in_range(words, start, end)
        ass_path = out_path.with_suffix(".ass")
        _write_ass(clip_words, style, ass_path)

        _render_clip(source_video, start, end, ass_path, sound, out_path)
        ass_path.unlink(missing_ok=True)

        output_paths.append(out_path)

    return output_paths


def _words_in_range(words: list[dict], start: float, end: float) -> list[dict]:
    clipped = []
    for w in words:
        w_start, w_end = w["start"], w["end"]
        if w_end <= start or w_start >= end:
            continue
        clipped.append({
            "word": w["word"],
            "start": max(w_start, start) - start,
            "end": min(w_end, end) - start,
        })
    return clipped


# ---------------------------------------------------------------- captions --

def _write_ass(clip_words: list[dict], style: dict, ass_path: Path) -> None:
    font_family = style.get("font_family", "Anton")
    font_size = style.get("font_size", 110)
    font_color = _ass_color(style.get("font_color", "&H00FFFFFF"))
    position = style.get("position", "bottom-third")
    animation = style.get("animation", "word_by_word")
    box = style.get("background_box") or {}

    alignment, margin_v = POSITION_PRESETS.get(position, POSITION_PRESETS["bottom-third"])

    if box.get("enabled"):
        border_style = 3  # opaque box behind the text
        outline_color = _ass_color(box.get("color", "&H00000000"), box.get("opacity", 0.5))
        outline = 20        # box padding
        shadow = 0
    else:
        border_style = 1  # outline + drop shadow
        outline_color = _ass_color(style.get("outline_color", "&H00000000"))
        outline = style.get("outline_width", 6)
        shadow = 2

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {OUTPUT_WIDTH}\n"
        f"PlayResY: {OUTPUT_HEIGHT}\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, Bold, BorderStyle, "
        "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Caption,{font_family},{font_size},{font_color},{outline_color},1,{border_style},"
        f"{outline},{shadow},{alignment},60,60,{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Text\n"
    )

    lines = [header]
    if animation == "static":
        for chunk in _group_words_into_chunks(clip_words):
            if chunk["end"] <= chunk["start"] or not chunk["text"]:
                continue
            lines.append(
                f"Dialogue: 0,{_ass_ts(chunk['start'])},{_ass_ts(chunk['end'])},Caption,{chunk['text']}\n"
            )
    else:
        for w in clip_words:
            if w["end"] <= w["start"]:
                continue
            text = w["word"].strip().upper()
            if not text:
                continue
            lines.append(f"Dialogue: 0,{_ass_ts(w['start'])},{_ass_ts(w['end'])},Caption,{text}\n")

    ass_path.write_text("".join(lines), encoding="utf-8")


def _group_words_into_chunks(words: list[dict], chunk_size: int = 5) -> list[dict]:
    chunks = []
    for i in range(0, len(words), chunk_size):
        group = words[i:i + chunk_size]
        if not group:
            continue
        chunks.append({
            "start": group[0]["start"],
            "end": group[-1]["end"],
            "text": " ".join(w["word"].strip() for w in group),
        })
    return chunks


def _ass_ts(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def _ass_color(hex_str: str, opacity: float = 1.0) -> str:
    """Accepts '&HAABBGGRR' or '&HBBGGRR'; the alpha byte is always
    recomputed from opacity (1.0 = opaque -> alpha 00, matching ASS's
    inverted alpha convention)."""
    digits = hex_str.replace("&H", "").replace("&h", "")
    bbggrr = digits[-6:].upper().zfill(6)
    alpha = round((1 - max(0.0, min(1.0, opacity))) * 255)
    return f"&H{alpha:02X}{bbggrr}"


# ---------------------------------------------------------------- render ----

def _render_clip(
    source_video: Path,
    start: float,
    end: float,
    ass_path: Path,
    sound: dict,
    out_path: Path,
) -> None:
    stream = ffmpeg.input(str(source_video), ss=start, to=end)

    # scale to cover the 9:16 frame, then crop centered to the exact resolution
    video = (
        stream.video
        .filter("scale", OUTPUT_WIDTH, OUTPUT_HEIGHT, force_original_aspect_ratio="increase")
        .filter("crop", OUTPUT_WIDTH, OUTPUT_HEIGHT)
        .filter("subtitles", _escape_ffmpeg_path(ass_path), fontsdir=_escape_ffmpeg_path(FONTS_DIR))
    )

    audio = _build_audio(stream.audio, sound)

    (
        ffmpeg
        .output(
            video,
            audio,
            str(out_path),
            vcodec="libx264",
            video_bitrate="8M",
            acodec="aac",
            audio_bitrate="192k",
            r=30,
            pix_fmt="yuv420p",
        )
        .overwrite_output()
        .run(quiet=True)
    )


def _build_audio(speech, sound: dict):
    """Mixes optional background music and an opening sfx stinger under the
    original speech track. Speech is never attenuated — amix's automatic
    per-input normalization is disabled and music/sfx are pre-attenuated
    with their own volume filters before mixing."""
    inputs = [speech]

    music_cfg = (sound or {}).get("background_music") or {}
    if music_cfg.get("enabled"):
        music_path = _resolve_music_track(music_cfg)
        if not music_path.exists():
            raise FileNotFoundError(f"sound.background_music track file not found: {music_path}")
        volume = music_cfg.get("volume", 0.08)
        music = ffmpeg.input(str(music_path), stream_loop=-1).audio.filter("volume", volume)
        inputs.append(music)

    sfx_cfg = (sound or {}).get("sfx_on_cut") or {}
    if sfx_cfg.get("enabled"):
        sfx_path = _resolve_asset_path(sfx_cfg.get("path"))
        if not sfx_path.exists():
            raise FileNotFoundError(f"caption_style.sound.sfx_on_cut.path not found: {sfx_path}")
        sfx = ffmpeg.input(str(sfx_path)).audio.filter("volume", SFX_VOLUME)
        inputs.append(sfx)

    if len(inputs) == 1:
        return inputs[0]

    return ffmpeg.filter(inputs, "amix", inputs=len(inputs), duration="first", dropout_transition=0, normalize=0)


def _resolve_asset_path(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else PROJECT_ROOT / p


def _resolve_music_track(music_cfg: dict) -> Path:
    library = music_cfg.get("library") or {}
    active = music_cfg.get("active")
    if active not in library:
        raise KeyError(
            f"sound.background_music.active '{active}' has no matching entry in "
            f"library: {sorted(library)}"
        )
    return _resolve_asset_path(library[active])


def _escape_ffmpeg_path(p: Path) -> str:
    """Path formatted for use inside an ffmpeg filter argument.

    A Windows drive colon can't be passed through ffmpeg-python safely: the
    filter parser needs it quoted+escaped, but ffmpeg-python escapes the value
    itself and never quotes it, so any escaping we add gets doubled and libass
    fails to open the file. A cwd-relative path has no colon at all, which
    sidesteps the problem entirely.
    """
    try:
        rel = os.path.relpath(p, Path.cwd())
    except ValueError:  # different drive on Windows — no relative path exists
        return str(p).replace("\\", "/")
    return rel.replace("\\", "/")


def _slugify(text: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].strip("-") or "clip"
