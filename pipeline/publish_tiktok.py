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

def parse_code_from_redirect(pasted: str, expected_state: str) -> str:
    """Pulls ?code= out of the URL the browser landed on after authorising."""
    pasted = pasted.strip().strip('"').strip("'")
    if not pasted:
        raise TikTokError("nothing pasted")

    params = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)

    error = (params.get("error") or [None])[0]
    if error:
        description = (params.get("error_description") or [""])[0]
        raise TikTokError(f"TikTok refused authorisation: {error} {description}".strip())

    code = (params.get("code") or [None])[0]
    if not code:
        raise TikTokError(
            "no ?code= found in that URL. Paste the FULL address bar contents from "
            "after you approved access, not the page you started on."
        )

    returned_state = (params.get("state") or [None])[0]
    if returned_state != expected_state:
        raise TikTokError("OAuth state mismatch — aborting rather than trusting that response")

    return urllib.parse.unquote(code)


class _CallbackHandler(BaseHTTPRequestHandler):
    """Catches TikTok's redirect when redirect_uri points at localhost."""

    query: str | None = None

    def do_GET(self):  # noqa: N802 - name required by BaseHTTPRequestHandler
        _CallbackHandler.query = urllib.parse.urlparse(self.path).query
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body><h3>Authorised. You can close this tab.</h3></body></html>")

    def log_message(self, *args):  # silence default stderr logging
        return


def _is_loopback(redirect_uri: str) -> bool:
    host = urllib.parse.urlparse(redirect_uri).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1")


def _await_redirect_locally(redirect_uri: str) -> str:
    """Serves one request on the loopback port and returns its query string."""
    parsed = urllib.parse.urlparse(redirect_uri)
    port = parsed.port or 80
    _CallbackHandler.query = None
    server = HTTPServer((parsed.hostname or "127.0.0.1", port), _CallbackHandler)
    try:
        server.handle_request()
    finally:
        server.server_close()
    if not _CallbackHandler.query:
        raise TikTokError("no redirect received from TikTok")
    return f"{redirect_uri}?{_CallbackHandler.query}"


def _run_oauth_flow(cfg: dict, scopes: list[str]) -> dict[str, Any]:
    import requests

    client_key, client_secret = _credentials(cfg)
    redirect_uri = cfg.get("redirect_uri", "")
    if not redirect_uri:
        raise TikTokError("tiktok.redirect_uri is not set in config.yaml")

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
    auth_link = f"{AUTH_URL}?{query}"

    print("\nOpening TikTok authorisation in your browser...")
    print(f"  If it does not open, visit:\n  {auth_link}\n")
    try:
        webbrowser.open(auth_link)
    except Exception:
        pass

    # TikTok requires a loopback redirect for Desktop apps, which this program
    # can catch directly. If a non-loopback URI is registered instead, fall back
    # to having the operator paste the redirected address in.
    if _is_loopback(redirect_uri):
        print(f"  Waiting for TikTok to redirect to {redirect_uri} ...")
        landed = _await_redirect_locally(redirect_uri)
    else:
        print(f"  After approving, your browser lands on {redirect_uri}?code=...")
        print("  (that page may look blank or 404 — that is fine)")
        landed = input("\n  Paste the FULL address bar contents here: ")

    code = parse_code_from_redirect(landed, expected_state)

    response = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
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
