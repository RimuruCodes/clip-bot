"""TikTok Content Posting API publisher.

Two posting modes, set by tiktok.mode in config.yaml:

  draft  — pushes the video to the creator's TikTok inbox as an unfinished
           post. Needs the video.upload scope. Works with an unaudited app,
           but you must open TikTok and publish it by hand.
  direct — publishes straight to the profile. Needs the video.publish scope
           AND an app that has passed TikTok's audit. Before that, TikTok
           forces privacy to SELF_ONLY no matter what is requested.

The upload itself is: init (declare the video) -> PUT the bytes to the URL
TikTok hands back -> poll status until it stops processing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
API_BASE = "https://open.tiktokapis.com/v2"

DRAFT_SCOPES = ["video.upload"]
DIRECT_SCOPES = ["video.publish"]
INFO_SCOPE = "user.info.basic"

# TikTok rejects files above this via the single-chunk path used here.
MAX_SINGLE_CHUNK_BYTES = 64 * 1024 * 1024

STATUS_POLL_SECONDS = 5
STATUS_POLL_ATTEMPTS = 60


class TikTokError(RuntimeError):
    pass


def _resolve(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else PROJECT_ROOT / p


def scopes_for(cfg: dict) -> list[str]:
    mode = cfg.get("mode", "draft")
    base = DIRECT_SCOPES if mode == "direct" else DRAFT_SCOPES
    return [INFO_SCOPE, *base]


def _credentials(cfg: dict) -> tuple[str, str]:
    client_key = cfg.get("client_key") or os.environ.get("TIKTOK_CLIENT_KEY", "")
    client_secret = cfg.get("client_secret") or os.environ.get("TIKTOK_CLIENT_SECRET", "")
    if not client_key or not client_secret:
        raise TikTokError(
            "TikTok client_key/client_secret not set. Put them in .env as "
            "TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET, or in config.yaml under tiktok:."
        )
    return client_key, client_secret


# -------------------------------------------------------------------- auth --

class _CallbackHandler(BaseHTTPRequestHandler):
    code: str | None = None
    state: str | None = None

    def do_GET(self):  # noqa: N802 - required name
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        _CallbackHandler.code = (params.get("code") or [None])[0]
        _CallbackHandler.state = (params.get("state") or [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        ok = _CallbackHandler.code is not None
        body = "Authorised. You can close this tab." if ok else "Authorisation failed."
        self.wfile.write(f"<html><body><h3>{body}</h3></body></html>".encode())

    def log_message(self, *args):  # silence the default stderr logging
        return


def _run_oauth_flow(cfg: dict, scopes: list[str]) -> dict[str, Any]:
    import requests

    client_key, client_secret = _credentials(cfg)
    redirect_uri = cfg.get("redirect_uri", "http://127.0.0.1:8080/callback")
    parsed = urllib.parse.urlparse(redirect_uri)

    verifier = secrets.token_urlsafe(64)[:128]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    expected_state = secrets.token_urlsafe(16)

    query = urllib.parse.urlencode({
        "client_key": client_key,
        "scope": ",".join(scopes),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": expected_state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })

    print("Opening TikTok authorisation in your browser...")
    print(f"  If it does not open, visit:\n  {AUTH_URL}?{query}")
    webbrowser.open(f"{AUTH_URL}?{query}")

    _CallbackHandler.code = None
    _CallbackHandler.state = None
    server = HTTPServer((parsed.hostname or "127.0.0.1", parsed.port or 8080), _CallbackHandler)
    server.handle_request()
    server.server_close()

    if _CallbackHandler.code is None:
        raise TikTokError("no authorisation code received from TikTok")
    if _CallbackHandler.state != expected_state:
        raise TikTokError("OAuth state mismatch — aborting rather than trusting the response")

    response = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": _CallbackHandler.code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        timeout=30,
    )
    payload = response.json()
    if "access_token" not in payload:
        raise TikTokError(f"token exchange failed: {payload}")

    payload["_scopes"] = scopes
    payload["_obtained_at"] = time.time()
    return payload


def _refresh(token: dict[str, Any], cfg: dict) -> dict[str, Any]:
    import requests

    client_key, client_secret = _credentials(cfg)
    response = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
        },
        timeout=30,
    )
    payload = response.json()
    if "access_token" not in payload:
        raise TikTokError(f"token refresh failed: {payload}")
    payload["_scopes"] = token.get("_scopes", [])
    payload["_obtained_at"] = time.time()
    return payload


def get_access_token(cfg: dict) -> str:
    token_path = _resolve(cfg.get("token_file", ".tiktok_token.json"))
    wanted = scopes_for(cfg)
    token: dict[str, Any] | None = None

    if token_path.exists():
        token = json.loads(token_path.read_text(encoding="utf-8"))
        # Switching mode draft<->direct changes the scope, so a cached token
        # from the other mode is not reusable.
        if not set(wanted).issubset(set(token.get("_scopes", []))):
            print("Cached TikTok login lacks the scope this mode needs — re-authorising.")
            token = None
        elif time.time() - token.get("_obtained_at", 0) > token.get("expires_in", 0) - 120:
            token = _refresh(token, cfg) if token.get("refresh_token") else None

    if token is None:
        token = _run_oauth_flow(cfg, wanted)

    token_path.write_text(json.dumps(token, indent=2), encoding="utf-8")
    return token["access_token"]


# ------------------------------------------------------------------ upload --

def _post(path: str, access_token: str, body: dict) -> dict:
    import requests

    response = requests.post(
        f"{API_BASE}{path}",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json=body,
        timeout=60,
    )
    payload = response.json()
    error = payload.get("error") or {}
    if error.get("code") not in (None, "ok"):
        raise TikTokError(f"{path} failed: {error.get('code')}: {error.get('message')}")
    return payload


def query_creator_info(access_token: str) -> dict:
    """Required before a direct post — also reveals which privacy levels the
    account may actually use."""
    return _post("/post/publish/creator_info/query/", access_token, {}).get("data", {})


def build_post_info(metadata: dict, cfg: dict) -> dict:
    caption = metadata.get("caption", "").strip()
    return {
        "title": caption[:2200],
        "privacy_level": cfg.get("privacy_level", "SELF_ONLY"),
        "disable_comment": bool(cfg.get("disable_comment", False)),
        "disable_duet": bool(cfg.get("disable_duet", False)),
        "disable_stitch": bool(cfg.get("disable_stitch", False)),
    }


def upload_clip(access_token: str, video_path: Path, metadata: dict, cfg: dict) -> str:
    size = video_path.stat().st_size
    if size > MAX_SINGLE_CHUNK_BYTES:
        raise TikTokError(
            f"{video_path.name} is {size / 1e6:.0f}MB; this uploader sends the file in a "
            f"single chunk and TikTok caps that at {MAX_SINGLE_CHUNK_BYTES / 1e6:.0f}MB. "
            "Re-encode the clip smaller (lower video_bitrate in config.yaml)."
        )

    source_info = {
        "source": "FILE_UPLOAD",
        "video_size": size,
        "chunk_size": size,
        "total_chunk_count": 1,
    }

    if cfg.get("mode", "draft") == "direct":
        body = {"post_info": build_post_info(metadata, cfg), "source_info": source_info}
        init_path = "/post/publish/video/init/"
    else:
        body = {"source_info": source_info}
        init_path = "/post/publish/inbox/video/init/"

    data = _post(init_path, access_token, body).get("data", {})
    publish_id = data.get("publish_id")
    upload_url = data.get("upload_url")
    if not publish_id or not upload_url:
        raise TikTokError(f"init returned no upload target: {data}")

    _put_video(upload_url, video_path, size)
    return publish_id


def _put_video(upload_url: str, video_path: Path, size: int) -> None:
    import requests

    with video_path.open("rb") as handle:
        response = requests.put(
            upload_url,
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(size),
                "Content-Range": f"bytes 0-{size - 1}/{size}",
            },
            data=handle,
            timeout=600,
        )
    if response.status_code not in (200, 201, 202):
        raise TikTokError(f"video upload failed: HTTP {response.status_code} {response.text[:300]}")


def wait_for_publish(access_token: str, publish_id: str) -> dict:
    """Polls until TikTok stops processing. Returns the final status payload."""
    for _ in range(STATUS_POLL_ATTEMPTS):
        data = _post(
            "/post/publish/status/fetch/", access_token, {"publish_id": publish_id}
        ).get("data", {})
        status = data.get("status")
        if status in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            return data
        if status == "FAILED":
            raise TikTokError(f"TikTok reported FAILED: {data.get('fail_reason', 'no reason given')}")
        time.sleep(STATUS_POLL_SECONDS)
    raise TikTokError(f"still processing after {STATUS_POLL_ATTEMPTS * STATUS_POLL_SECONDS}s (publish_id={publish_id})")
