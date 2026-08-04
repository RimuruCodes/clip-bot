from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

from pipeline import publish

ROOT = Path(__file__).parent


def load_config(config_path: Path) -> dict:
    return yaml.safe_load(config_path.read_text(encoding="utf-8"))


def run_privacy_command(state: dict, state_path: Path, cfg: dict, make_public: bool) -> None:
    """--status shows each uploaded video's live privacy; --make-public also
    switches anything not already public."""
    uploaded = state.get("uploaded", {})
    if not uploaded:
        print("Nothing uploaded yet.")
        return

    youtube = publish.build_youtube_client(cfg)
    changed = 0

    for name, entry in sorted(uploaded.items()):
        video_id = entry.get("video_id")
        item = publish.fetch_video(youtube, video_id)

        if item is None:
            print(f"  {name}: {video_id} — NOT FOUND (deleted, or owned by another account)")
            continue

        live_privacy = item["status"]["privacyStatus"]
        title = item["snippet"]["title"]

        if not make_public or live_privacy == "public":
            note = "" if live_privacy == "public" else "  (use --make-public to publish)"
            print(f"  {name}: [{live_privacy}] {title}{note}")
            print(f"     https://youtube.com/watch?v={video_id}")
            continue

        result = publish.set_video_privacy(youtube, video_id, "public")
        if result == "public":
            print(f"  {name}: {live_privacy} -> public  {title}")
            changed += 1
        else:
            print(f"  {name}: requested public but YouTube kept it [{result}] — {title}")
            print("     This is the API compliance audit restriction, not a config problem.")
        print(f"     https://youtube.com/watch?v={video_id}")

        entry["privacy_status"] = result
        publish.save_state(state, state_path)

    if make_public:
        print(f"\n{changed} video(s) changed to public.")


def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Upload approved clips from review_queue/ to YouTube. Dry-run unless --confirm is passed."
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Actually upload. Without this, prints what would be uploaded and exits.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Upload at most N clips this run (still bounded by config rate limits).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show what has been uploaded and its current privacy on YouTube, then exit.",
    )
    parser.add_argument(
        "--make-public",
        action="store_true",
        help="Change already-uploaded videos to public. Uploads nothing.",
    )
    args = parser.parse_args()

    if not args.config.exists():
        print(f"[error] config file not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    config = load_config(args.config)
    cfg = config.get("publishing", {})
    review_queue_dir = ROOT / config["paths"]["review_queue_dir"]

    if not cfg.get("enabled"):
        print("publishing.enabled is false in config.yaml — nothing to do.")
        print("Set it to true once you have OAuth set up and clips approved.")
        return

    state_path = publish._resolve(cfg.get("state_file", "review_queue/.published.json"))
    state = publish.load_state(state_path)

    if args.status or args.make_public:
        run_privacy_command(state, state_path, cfg, make_public=args.make_public)
        return

    pairs = publish.find_queued_clips(review_queue_dir)
    if not pairs:
        print(f"No clips found in {review_queue_dir}/")
        return

    # Decide what is eligible, before touching the network.
    eligible = []
    for video_path, metadata_path in pairs:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        name = video_path.name

        existing = publish.find_upload_record(state, video_path)
        if existing is not None:
            print(f"  SKIP  {name}: already uploaded ({existing.get('video_id')})")
            continue
        try:
            publish.check_publishable(metadata, cfg)
        except publish.SkipClip as exc:
            print(f"  SKIP  {name}: {exc}")
            continue

        eligible.append((video_path, metadata_path, metadata))

    if not eligible:
        print("\nNothing eligible to upload.")
        return

    print(f"\n{len(eligible)} clip(s) eligible:")
    for video_path, _, metadata in eligible:
        body = publish.build_video_body(metadata, cfg)
        print(f"  {video_path.name}  ->  {body['snippet']['title']!r} [{body['status']['privacyStatus']}]")

    if not args.confirm:
        print(
            f"\nDry run — nothing uploaded. Re-run with --confirm to upload "
            f"(max {cfg.get('max_per_day', 2)}/day, {cfg.get('min_hours_between', 4)}h apart)."
        )
        return

    youtube = publish.build_youtube_client(cfg)

    uploaded_count = 0
    for video_path, metadata_path, metadata in eligible:
        if args.limit is not None and uploaded_count >= args.limit:
            print(f"\nReached --limit {args.limit}, stopping.")
            break

        blocked = publish.rate_limit_block_reason(state, cfg)
        if blocked:
            print(f"\nRate limit: {blocked}")
            print("Stopping — run again later to continue.")
            break

        print(f"\nUploading {video_path.name} ...")
        body = publish.build_video_body(metadata, cfg)
        try:
            video_id = publish.upload_clip(youtube, video_path, body)
        except Exception as exc:
            print(f"[error] upload failed for {video_path.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            sys.exit(1)

        # Record before archiving — if the move fails, the upload is still
        # known and won't be repeated.
        publish.record_upload(state, video_path, {
            "video_id": video_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "title": body["snippet"]["title"],
            "privacy_status": body["status"]["privacyStatus"],
            "video_file": video_path.name,
        })
        publish.save_state(state, state_path)

        print(f"  -> https://youtube.com/watch?v={video_id} [{body['status']['privacyStatus']}]")

        pending = publish.pending_platforms(video_path, config)
        if pending:
            print(f"     kept in review_queue — still pending: {', '.join(pending)}")
        else:
            archived = publish.archive_published(video_path, metadata_path, cfg)
            if archived is not None:
                print(f"     moved -> {archived.relative_to(ROOT) if archived.is_relative_to(ROOT) else archived}")

        uploaded_count += 1

    print(f"\nDone. {uploaded_count} clip(s) uploaded this run.")


if __name__ == "__main__":
    main()
