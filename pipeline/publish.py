from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    # force-ssl is needed to read back and change a video's privacy after
    # upload; youtube.upload alone only permits videos.insert.
    "https://www.googleapis.com/auth/youtube.force-ssl",
]
YOUTUBE_TITLE_LIMIT = 100

# Captions carry {IG_TAG}/{AFFILIATE_LINK} placeholders that build_queue writes.
# Publishing one unfilled would put a literal "{AFFILIATE_LINK}" on a public
# video, so any leftover placeholder blocks the upload.
PLACEHOLDER_RE = re.compile(r"\{[A-Z_]+\}")


class SkipClip(Exception):
    """A queued clip that should not be uploaded (not an error)."""


def _resolve(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else PROJECT_ROOT / p


# ------------------------------------------------------------------ state --

def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"uploaded": {}}
    return json.loads(state_path.read_text(encoding="utf-8"))


def save_state(state: dict[str, Any], state_path: Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def clip_fingerprint(video_path: Path) -> str:
    """Content-based id for a clip.

    build_queue always numbers from clip_001, so once published clips are moved
    out of review_queue the next video reuses those filenames. Keying upload
    history on the name alone would then skip a brand-new clip as 'already
    uploaded', so identity is taken from the bytes instead. Hashing the size
    plus head and tail is enough to tell clips apart without reading whole
    60MB+ files.
    """
    size = video_path.stat().st_size
    digest = hashlib.sha256(str(size).encode())
    chunk = 1024 * 1024
    with video_path.open("rb") as handle:
        digest.update(handle.read(chunk))
        if size > chunk * 2:
            handle.seek(-chunk, 2)
            digest.update(handle.read(chunk))
    return digest.hexdigest()[:16]


def find_upload_record(state: dict[str, Any], video_path: Path) -> dict[str, Any] | None:
    """Existing upload for this clip, matched on content.

    Deliberately does NOT fall back to matching on filename: clip_001.mp4 from
    a new video is a different clip from clip_001.mp4 of the last one, and
    treating them as the same would silently skip publishing it.
    """
    return state.get("uploaded", {}).get(clip_fingerprint(video_path))


def record_upload(state: dict[str, Any], video_path: Path, entry: dict[str, Any]) -> None:
    state.setdefault("uploaded", {})[clip_fingerprint(video_path)] = entry


def enabled_platform_states(config: dict) -> dict[str, Path]:
    """State file per enabled platform. Used to hold a clip in review_queue
    until every platform has it."""
    states: dict[str, Path] = {}
    youtube_cfg = config.get("publishing", {})
    if youtube_cfg.get("enabled"):
        states["youtube"] = _resolve(youtube_cfg.get("state_file", ".published.json"))
    tiktok_cfg = config.get("tiktok", {})
    if tiktok_cfg.get("enabled"):
        states["tiktok"] = _resolve(tiktok_cfg.get("state_file", ".published_tiktok.json"))
    return states


def pending_platforms(video_path: Path, config: dict) -> list[str]:
    """Enabled platforms that have NOT published this clip yet."""
    fingerprint = clip_fingerprint(video_path)
    pending = []
    for platform, state_path in enabled_platform_states(config).items():
        state = load_state(state_path)
        if fingerprint not in state.get("uploaded", {}):
            pending.append(platform)
    return pending


def archive_published(video_path: Path, metadata_path: Path, cfg: dict) -> Path | None:
    """Move a clip and its metadata out of review_queue once uploaded."""
    mode = cfg.get("after_publish", "move")
    if mode == "leave":
        return None

    if mode == "delete":
        video_path.unlink(missing_ok=True)
        metadata_path.unlink(missing_ok=True)
        return None

    if mode != "move":
        print(f"     [warn] unknown after_publish {mode!r}, leaving clip in place")
        return None

    published_dir = _resolve(cfg.get("published_dir", "published"))
    published_dir.mkdir(parents=True, exist_ok=True)

    destination = published_dir / video_path.name
    if destination.exists():
        stem, suffix = destination.stem, destination.suffix
        counter = 2
        while destination.exists():
            destination = destination.with_name(f"{stem}_{counter}{suffix}")
            counter += 1

    shutil.move(str(video_path), str(destination))
    if metadata_path.exists():
        shutil.move(str(metadata_path), str(destination.with_suffix(".json")))
    return destination


def _upload_times(state: dict[str, Any]) -> list[datetime]:
    times = []
    for entry in state.get("uploaded", {}).values():
        try:
            times.append(datetime.fromisoformat(entry["uploaded_at"]))
        except (KeyError, ValueError):
            continue
    return sorted(times)


def rate_limit_block_reason(state: dict[str, Any], cfg: dict, now: datetime | None = None) -> str | None:
    """Returns why an upload can't happen right now, or None if it can."""
    now = now or datetime.now(timezone.utc)
    times = _upload_times(state)

    max_per_day = cfg.get("max_per_day", 2)
    in_last_day = [t for t in times if now - t < timedelta(days=1)]
    if len(in_last_day) >= max_per_day:
        next_slot = min(in_last_day) + timedelta(days=1)
        return f"daily cap reached ({len(in_last_day)}/{max_per_day}); next slot at {next_slot.isoformat()}"

    min_gap = timedelta(hours=cfg.get("min_hours_between", 4))
    if times:
        since_last = now - times[-1]
        if since_last < min_gap:
            wait = min_gap - since_last
            return f"too soon since last upload ({_fmt_delta(since_last)} ago, need {_fmt_delta(min_gap)}); wait {_fmt_delta(wait)}"

    return None


def _fmt_delta(delta: timedelta) -> str:
    total_minutes = int(delta.total_seconds() // 60)
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}h{minutes:02d}m"


# ------------------------------------------------------------------ queue --

def find_queued_clips(review_queue_dir: Path) -> list[tuple[Path, Path]]:
    """(video_path, metadata_path) pairs, in queue order."""
    pairs = []
    for metadata_path in sorted(review_queue_dir.glob("*.json")):
        if metadata_path.name.startswith("."):
            continue
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        video_path = review_queue_dir / metadata.get("video_file", "")
        if video_path.exists():
            pairs.append((video_path, metadata_path))
    return pairs


def check_publishable(metadata: dict[str, Any], cfg: dict) -> None:
    """Raises SkipClip if this clip must not be uploaded."""
    if cfg.get("require_approved", True) and not metadata.get("approved"):
        raise SkipClip('not approved (set "approved": true in its .json)')

    if cfg.get("require_safe_flag", True) and metadata.get("flag") != "safe_to_post":
        raise SkipClip(f"flagged {metadata.get('flag')!r}")

    caption = metadata.get("caption", "")
    leftover = PLACEHOLDER_RE.findall(caption)
    if leftover:
        raise SkipClip(f"caption still has unfilled placeholder(s): {', '.join(sorted(set(leftover)))}")

    if not caption.strip():
        raise SkipClip("caption is empty")


def build_video_body(metadata: dict[str, Any], cfg: dict) -> dict[str, Any]:
    caption = metadata["caption"].strip()
    suffix = cfg.get("title_suffix", "")

    title = caption.splitlines()[0].strip()
    if len(title) + len(suffix) > YOUTUBE_TITLE_LIMIT:
        title = title[: YOUTUBE_TITLE_LIMIT - len(suffix) - 1].rstrip() + "…"
    title += suffix

    return {
        "snippet": {
            "title": title,
            "description": caption,
            "tags": cfg.get("tags") or [],
            "categoryId": str(cfg.get("category_id", "22")),
        },
        "status": {
            "privacyStatus": cfg.get("privacy_status", "private"),
            "selfDeclaredMadeForKids": bool(cfg.get("made_for_kids", False)),
        },
    }


# ----------------------------------------------------------------- upload --

def build_youtube_client(cfg: dict):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    token_path = _resolve(cfg.get("token_file", ".youtube_token.json"))
    secrets_path = _resolve(cfg.get("client_secrets_file", "client_secrets.json"))

    creds = None
    if token_path.exists():
        # Compare against the scopes recorded in the token file itself.
        # creds.has_scopes() can't be used here: from_authorized_user_file
        # overwrites the credential's scope list with the ones passed in, so
        # it would always report a match. A token cached before SCOPES was
        # widened is still "valid" but lacks the new permission, and would
        # fail later with an opaque 403.
        stored = json.loads(token_path.read_text(encoding="utf-8"))
        granted = set(stored.get("scopes") or [])
        if set(SCOPES).issubset(granted):
            try:
                creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
            except ValueError:
                creds = None
        else:
            missing = sorted(set(SCOPES) - granted)
            print("Cached login is missing a required permission, re-authorising in your browser:")
            for scope in missing:
                print(f"  + {scope}")

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not secrets_path.exists():
                raise FileNotFoundError(
                    f"OAuth client secrets not found at {secrets_path}. Create an OAuth "
                    "client (type: Desktop app) in the Google Cloud Console with the "
                    "YouTube Data API v3 enabled, download the JSON, and save it there."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("youtube", "v3", credentials=creds)


def upload_clip(youtube, video_path: Path, body: dict[str, Any]) -> str:
    from googleapiclient.http import MediaFileUpload

    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = request.execute()
    return response["id"]


def fetch_video(youtube, video_id: str) -> dict[str, Any] | None:
    """Current snippet+status for a video, or None if it no longer exists or
    isn't owned by the signed-in account."""
    response = youtube.videos().list(part="status,snippet", id=video_id).execute()
    items = response.get("items", [])
    return items[0] if items else None


def set_video_privacy(youtube, video_id: str, privacy_status: str) -> str:
    """Changes a video's privacy. Returns the privacy status YouTube reports
    afterwards, which may differ from what was requested — an unaudited API
    project can have public/unlisted forced back to private.
    """
    item = fetch_video(youtube, video_id)
    if item is None:
        raise ValueError(f"video {video_id} not found (deleted, or owned by another account)")

    # videos.update replaces the whole 'status' part, so start from the
    # existing one and change only privacyStatus — otherwise fields like
    # selfDeclaredMadeForKids would be silently cleared.
    status = dict(item["status"])
    status["privacyStatus"] = privacy_status

    youtube.videos().update(part="status", body={"id": video_id, "status": status}).execute()

    confirmed = fetch_video(youtube, video_id)
    return confirmed["status"]["privacyStatus"] if confirmed else privacy_status
