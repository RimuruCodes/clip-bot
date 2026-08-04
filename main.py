from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv

from pipeline import build_queue, make_clips, select_clips, transcribe

ROOT = Path(__file__).parent
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v"}


class StageError(Exception):
    def __init__(self, label: str, original: Exception):
        self.label = label
        self.original = original
        super().__init__(f"{label.rstrip('.')} failed: {type(original).__name__}: {original}")


def load_config(config_path: Path) -> dict:
    return yaml.safe_load(config_path.read_text(encoding="utf-8"))


def run_stage(label: str, fn, *args, **kwargs):
    print(label)
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        raise StageError(label, exc) from exc


def process_video(video_path: Path, config: dict, paths: dict, job_name: str | None = None) -> list[Path]:
    transcripts_dir = ROOT / paths["transcripts_dir"]
    clips_dir = ROOT / paths["clips_dir"]
    review_queue_dir = ROOT / paths["review_queue_dir"]
    companions_dir = ROOT / paths["companions_dir"]

    words_json_path, transcript_txt_path = transcribe.expected_output_paths(video_path, transcripts_dir, job_name)
    if words_json_path.exists() and transcript_txt_path.exists():
        print(f"Transcript already exists for {words_json_path.stem}, skipping transcription")
        print(f"  (delete {words_json_path.name} and {transcript_txt_path.name} in {transcripts_dir}/ to force a re-run)")
    else:
        words_json_path, transcript_txt_path = run_stage(
            "Transcribing...",
            transcribe.transcribe_video,
            video_path, transcripts_dir, config, job_name,
        )
        print(f"  -> {words_json_path}")
        print(f"  -> {transcript_txt_path}")

    candidates_path = select_clips.expected_output_path(transcripts_dir, job_name)
    if candidates_path.exists():
        candidates = select_clips.load_candidates(candidates_path)
        print(f"{candidates_path.name} already exists, skipping AI selection ({len(candidates)} candidate(s) loaded)")
        print(f"  (delete {candidates_path} to force a re-run, or hand-edit it directly)")
    else:
        candidates = run_stage(
            "Selecting clips...",
            select_clips.select_clips,
            transcript_txt_path, transcripts_dir, config["selection"]["llm_model"], job_name,
        )
        print(f"  -> {len(candidates)} candidate(s) selected")

    clip_paths = run_stage(
        "Cutting and captioning...",
        make_clips.make_clips,
        candidates_path, words_json_path, video_path, clips_dir, config, job_name,
    )
    print(f"  -> {len(clip_paths)} clip(s) written to {clips_dir}")

    queued_paths = run_stage(
        "Building review queue...",
        build_queue.build_queue,
        clips_dir, candidates_path, companions_dir, review_queue_dir, build_queue.PROMO_INTERVAL, job_name,
    )
    print(f"  -> {len(queued_paths)} clip(s) ready in {review_queue_dir}")

    archive_source(video_path, config, paths)

    return queued_paths


def archive_source(video_path: Path, config: dict, paths: dict) -> None:
    """Get a finished source video out of input/ so it can't be clipped twice.
    Only called once every stage has succeeded."""
    handling = config.get("input_handling", {})
    mode = handling.get("when_done", "move")

    if mode == "leave":
        return

    if mode == "delete":
        video_path.unlink(missing_ok=True)
        print(f"  deleted source: {video_path.name}")
        return

    if mode != "move":
        print(f"  [warn] unknown input_handling.when_done {mode!r}, leaving source in place")
        return

    processed_dir = ROOT / handling.get("processed_dir", "processed")
    input_dir = ROOT / paths["input_dir"]

    # Keep any subfolder structure (streams/, vlogs/, ...) in the archive.
    try:
        relative = video_path.resolve().relative_to(input_dir.resolve())
    except ValueError:  # video lives outside input/ — archive by filename alone
        relative = Path(video_path.name)

    destination = processed_dir / relative
    destination.parent.mkdir(parents=True, exist_ok=True)

    # Never clobber an existing archived file.
    if destination.exists():
        stem, suffix = destination.stem, destination.suffix
        counter = 2
        while destination.exists():
            destination = destination.with_name(f"{stem}_{counter}{suffix}")
            counter += 1

    shutil.move(str(video_path), str(destination))
    print(f"  moved source -> {destination.relative_to(ROOT) if destination.is_relative_to(ROOT) else destination}")


def _sanitize_job_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "clip"


def _job_name_for(video_path: Path, batch_root: Path) -> str:
    relative = video_path.relative_to(batch_root).with_suffix("")
    return _sanitize_job_name("_".join(relative.parts))


def run_batch(batch_root: Path, config: dict, paths: dict) -> None:
    videos = sorted(p for p in batch_root.rglob("*") if p.suffix.lower() in VIDEO_EXTS)

    if not videos:
        print(f"No video files found under {batch_root}/")
        return

    print(f"Found {len(videos)} video(s) under {batch_root}/\n")

    succeeded = []
    failed = []

    for video_path in videos:
        job_name = _job_name_for(video_path, batch_root)
        print(f"=== {video_path.relative_to(batch_root)} (job: {job_name}) ===")
        try:
            queued_paths = process_video(video_path, config, paths, job_name=job_name)
            succeeded.append((video_path, len(queued_paths)))
        except StageError as exc:
            print(f"[warn] skipping {video_path.name}: {exc}", file=sys.stderr)
            failed.append((video_path, str(exc)))
        print()

    print("=== Batch summary ===")
    print(f"{len(succeeded)}/{len(videos)} video(s) completed")
    for video_path, count in succeeded:
        print(f"  OK   {video_path.relative_to(batch_root)} -> {count} clip(s) queued")
    for video_path, reason in failed:
        print(f"  FAIL {video_path.relative_to(batch_root)}: {reason}")

    if failed:
        sys.exit(1)


def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(description="clip-bot: podcast -> short-form clip pipeline")
    parser.add_argument(
        "video",
        type=Path,
        help="Path to a source video, or a folder to batch-process recursively (e.g. a folder containing streams/, vlogs/, podcast/ subfolders)",
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml", help="Path to config.yaml")
    args = parser.parse_args()

    if not args.video.exists():
        print(f"[error] path not found: {args.video}", file=sys.stderr)
        sys.exit(1)

    if not args.config.exists():
        print(f"[error] config file not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    if not shutil.which("ffmpeg"):
        print("[error] ffmpeg not found on PATH. Install ffmpeg and make sure it's accessible.", file=sys.stderr)
        sys.exit(1)

    config = load_config(args.config)
    paths = config["paths"]

    if args.video.is_dir():
        run_batch(args.video, config, paths)
        return

    try:
        process_video(args.video, config, paths, job_name=None)
    except StageError as exc:
        print(f"\n[error] {exc}", file=sys.stderr)
        sys.exit(1)

    print("Done.")


if __name__ == "__main__":
    main()
