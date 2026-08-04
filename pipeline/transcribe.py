from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

SENTENCE_END_RE = re.compile(r'[.!?]["\')\]]?$')


@dataclass
class Word:
    word: str
    start: float
    end: float


def expected_output_paths(
    video_path: Path,
    transcripts_dir: Path,
    output_stem: str | None = None,
) -> tuple[Path, Path]:
    """Where transcribe_video will write its output, without running anything
    — lets callers check for and reuse an existing transcript."""
    stem = output_stem or video_path.stem
    return transcripts_dir / f"{stem}.json", transcripts_dir / f"{stem}.txt"


def transcribe_video(
    video_path: Path,
    transcripts_dir: Path,
    config: dict,
    output_stem: str | None = None,
) -> tuple[Path, Path]:
    """Transcribe a video from /input and write word-level JSON + a readable
    sentence-level text file to /transcripts. Returns (json_path, txt_path).
    output_stem overrides the video's filename stem for output naming — used
    in batch mode so videos with the same filename in different source
    folders don't collide."""
    cfg = config["transcription"]
    backend = cfg.get("backend", "faster-whisper")

    if backend == "faster-whisper":
        words = _transcribe_faster_whisper(video_path, cfg)
    elif backend == "openai-whisper":
        words = _transcribe_openai_whisper(video_path, cfg)
    else:
        raise ValueError(f"Unknown transcription backend: {backend}")

    transcripts_dir.mkdir(parents=True, exist_ok=True)

    json_path, txt_path = expected_output_paths(video_path, transcripts_dir, output_stem)
    json_path.write_text(
        json.dumps([asdict(w) for w in words], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    txt_path.write_text(_render_sentence_text(words), encoding="utf-8")

    return json_path, txt_path


def _transcribe_faster_whisper(video_path: Path, cfg: dict) -> list[Word]:
    from faster_whisper import WhisperModel

    model = WhisperModel(
        cfg.get("model", "base"),
        device=cfg.get("device", "auto"),
        compute_type=cfg.get("compute_type", "int8"),
    )
    segments, _info = model.transcribe(
        str(video_path),
        language=cfg.get("language"),
        word_timestamps=True,
    )

    words: list[Word] = []
    for seg in segments:
        for w in seg.words or []:
            token = w.word.strip()
            if token:
                words.append(Word(word=token, start=w.start, end=w.end))
    return words


def _transcribe_openai_whisper(video_path: Path, cfg: dict) -> list[Word]:
    import whisper

    model = whisper.load_model(cfg.get("model", "base"))
    result = model.transcribe(
        str(video_path),
        language=cfg.get("language"),
        word_timestamps=True,
    )

    words: list[Word] = []
    for seg in result["segments"]:
        for w in seg.get("words", []):
            token = w["word"].strip()
            if token:
                words.append(Word(word=token, start=w["start"], end=w["end"]))
    return words


def _render_sentence_text(words: list[Word]) -> str:
    lines = []
    sentence: list[Word] = []

    for w in words:
        sentence.append(w)
        if SENTENCE_END_RE.search(w.word):
            lines.append(_format_sentence(sentence))
            sentence = []

    if sentence:
        lines.append(_format_sentence(sentence))

    return "\n".join(lines) + ("\n" if lines else "")


def _format_sentence(sentence: list[Word]) -> str:
    start = _fmt_ts(sentence[0].start)
    end = _fmt_ts(sentence[-1].end)
    text = " ".join(w.word for w in sentence)
    return f"[{start} - {end}] {text}"


def _fmt_ts(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def load_words(json_path: Path) -> list[dict]:
    return json.loads(json_path.read_text(encoding="utf-8"))
