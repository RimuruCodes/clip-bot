from __future__ import annotations

import itertools
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VIDEO_EXTS = {".mp4", ".mov", ".mkv"}

PROMO_INTERVAL = 5
AFFILIATE_LINK_PLACEHOLDER = "{AFFILIATE_LINK}"
IG_TAG_PLACEHOLDER = "{IG_TAG}"
CTA_TEMPLATE = f"\n\n🔗 Full details: {AFFILIATE_LINK_PLACEHOLDER}"


def build_queue(
    clips_dir: Path,
    candidates_path: Path,
    companions_dir: Path,
    review_queue_dir: Path,
    promo_interval: int = PROMO_INTERVAL,
    job_name: str | None = None,
) -> list[Path]:
    """job_name scopes which files in /clips belong to this run (so batch mode
    doesn't sweep up other videos' clips) and namespaces review_queue output
    filenames so different videos never collide."""
    content_items = _load_content_items(clips_dir, candidates_path, job_name)
    companion_files = sorted(p for p in companions_dir.glob("*") if p.suffix.lower() in VIDEO_EXTS)

    if not companion_files:
        print(f"[build_queue] no companion clips found in {companions_dir}/, skipping promo slots")

    companion_cycle = itertools.cycle(companion_files) if companion_files else None

    review_queue_dir.mkdir(parents=True, exist_ok=True)
    queued_paths = []

    output_index = 1
    content_pointer = 0

    while content_pointer < len(content_items):
        is_promo_slot = companion_cycle is not None and output_index % promo_interval == 0

        if is_promo_slot:
            source_path = next(companion_cycle)
            metadata = _promo_metadata(source_path)
        else:
            source_path, candidate = content_items[content_pointer]
            content_pointer += 1
            metadata = _content_metadata(candidate)

        queued_paths.append(
            _write_queue_entry(source_path, metadata, output_index, review_queue_dir, job_name)
        )
        output_index += 1

    return queued_paths


def _load_content_items(
    clips_dir: Path,
    candidates_path: Path,
    job_name: str | None,
) -> list[tuple[Path, dict[str, Any]]]:
    glob_pattern = f"{job_name}_*" if job_name else "*"
    clip_files = sorted(p for p in clips_dir.glob(glob_pattern) if p.suffix.lower() in VIDEO_EXTS)
    candidates = json.loads(candidates_path.read_text(encoding="utf-8"))

    if len(clip_files) != len(candidates):
        print(
            f"[build_queue] {len(clip_files)} clip file(s) matched in {clips_dir}/ but "
            f"{len(candidates)} candidate(s) in {candidates_path.name} — pairing by order, "
            "extras are dropped"
        )

    return list(zip(clip_files, candidates))


def _content_metadata(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "content",
        "caption": candidate["caption"],
        "ig_tag": IG_TAG_PLACEHOLDER,
        "flag": candidate["flag"],
    }


def _promo_metadata(source_path: Path) -> dict[str, Any]:
    base_caption = source_path.stem.replace("_", " ").replace("-", " ").strip().title()
    return {
        "type": "promo",
        "caption": f"{base_caption}{CTA_TEMPLATE}",
        "ig_tag": IG_TAG_PLACEHOLDER,
        "flag": "needs_human_review",
    }


def _write_queue_entry(
    source_path: Path,
    metadata: dict[str, Any],
    index: int,
    review_queue_dir: Path,
    job_name: str | None = None,
) -> Path:
    name = f"{job_name}_clip_{index:03d}" if job_name else f"clip_{index:03d}"
    video_path = review_queue_dir / f"{name}{source_path.suffix.lower()}"
    shutil.copy2(source_path, video_path)

    metadata_path = review_queue_dir / f"{name}.json"
    payload = {
        **metadata,
        "video_file": video_path.name,
        "source_file": source_path.name,
        "queued_at": datetime.now(timezone.utc).isoformat(),
        "approved": False,
    }
    metadata_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return video_path
