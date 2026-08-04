from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

from pipeline import publish, publish_tiktok

ROOT = Path(__file__).parent


def load_config(config_path: Path) -> dict:
    return yaml.safe_load(config_path.read_text(encoding="utf-8"))


def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Upload approved clips from review_queue/ to TikTok. Dry-run unless --confirm is passed."
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--confirm", action="store_true", help="Actually upload.")
    parser.add_argument("--limit", type=int, default=None, help="Upload at most N clips this run.")
    args = parser.parse_args()

    if not args.config.exists():
        print(f"[error] config file not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    config = load_config(args.config)
    cfg = config.get("tiktok", {})
    review_queue_dir = ROOT / config["paths"]["review_queue_dir"]

    if not cfg.get("enabled"):
        print("tiktok.enabled is false in config.yaml — nothing to do.")
        return

    mode = cfg.get("mode", "draft")
    if mode == "direct":
        print("Mode: DIRECT — posts straight to your profile.")
        print("  Requires an audited TikTok app; until then TikTok forces privacy to SELF_ONLY.")
    else:
        print("Mode: DRAFT — sends to your TikTok inbox; you publish from the app.")

    state_path = publish._resolve(cfg.get("state_file", ".published_tiktok.json"))
    state = publish.load_state(state_path)

    pairs = publish.find_queued_clips(review_queue_dir)
    if not pairs:
        print(f"No clips found in {review_queue_dir}/")
        return

    eligible = []
    for video_path, metadata_path in pairs:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        name = video_path.name

        existing = publish.find_upload_record(state, video_path)
        if existing is not None:
            print(f"  SKIP  {name}: already sent to TikTok ({existing.get('publish_id')})")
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
        size_mb = video_path.stat().st_size / 1e6
        warn = "  [TOO BIG]" if video_path.stat().st_size > publish_tiktok.MAX_SINGLE_CHUNK_BYTES else ""
        print(f"  {video_path.name}  ({size_mb:.0f}MB){warn}  ->  {metadata['caption'][:50]!r}")

    if not args.confirm:
        print(
            f"\nDry run — nothing uploaded. Re-run with --confirm "
            f"(max {cfg.get('max_per_day', 6)}/day, {cfg.get('min_hours_between', 0.5)}h apart)."
        )
        return

    try:
        access_token = publish_tiktok.get_access_token(cfg)
    except publish_tiktok.TikTokError as exc:
        print(f"\n[error] {exc}", file=sys.stderr)
        sys.exit(1)

    if mode == "direct":
        info = publish_tiktok.query_creator_info(access_token)
        allowed = info.get("privacy_level_options", [])
        wanted = cfg.get("privacy_level", "SELF_ONLY")
        print(f"\nAccount allows privacy levels: {allowed or '(none reported)'}")
        if allowed and wanted not in allowed:
            print(f"[error] privacy_level {wanted!r} is not available on this account.", file=sys.stderr)
            sys.exit(1)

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

        print(f"\nUploading {video_path.name} to TikTok ...")
        try:
            publish_id = publish_tiktok.upload_clip(access_token, video_path, metadata, cfg)
            print(f"  publish_id {publish_id} — waiting for TikTok to finish processing...")
            status = publish_tiktok.wait_for_publish(access_token, publish_id)
        except publish_tiktok.TikTokError as exc:
            print(f"[error] TikTok upload failed for {video_path.name}: {exc}", file=sys.stderr)
            sys.exit(1)

        publish.record_upload(state, video_path, {
            "publish_id": publish_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "mode": mode,
            "status": status.get("status"),
            "video_file": video_path.name,
        })
        publish.save_state(state, state_path)

        if status.get("status") == "SEND_TO_USER_INBOX":
            print("  -> in your TikTok inbox; open the app to finish and post it")
        else:
            print("  -> published")

        pending = publish.pending_platforms(video_path, config)
        if pending:
            print(f"     kept in review_queue — still pending: {', '.join(pending)}")
        else:
            archived = publish.archive_published(video_path, metadata_path, config.get("publishing", {}))
            if archived is not None:
                print(f"     moved -> {archived.relative_to(ROOT) if archived.is_relative_to(ROOT) else archived}")

        uploaded_count += 1

    print(f"\nDone. {uploaded_count} clip(s) sent to TikTok this run.")


if __name__ == "__main__":
    main()
