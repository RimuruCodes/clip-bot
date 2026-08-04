# Privacy Policy — Clip Bot

_Last updated: 4 August 2026_

Clip Bot is a personal, single-user command-line tool. It runs entirely on the
operator's own computer. There is no server, no hosted service, and no account
system.

## Who this covers

The only user is the operator running the software on their own machine, using
their own social media accounts.

## What data is stored

All data stays on the operator's computer. Nothing is transmitted to the
author of this software.

| Data | Where | Why |
| --- | --- | --- |
| Video files | Local folders (`input/`, `clips/`, `review_queue/`) | The videos being edited |
| Transcripts | Local folder (`transcripts/`) | Generated captions and clip selection |
| OAuth access + refresh tokens | Local files (`.tiktok_token.json`, `.youtube_token.json`) | So the operator does not re-authorise on every run |
| Upload history | Local files (`.published.json`, `.published_tiktok.json`) | Prevents uploading the same clip twice |

## What is sent to third parties

- **TikTok** — when the operator runs the upload command, the selected video
  file and its caption text are sent to TikTok's Content Posting API, using the
  operator's own authorised account.
- **YouTube** — the same, via the YouTube Data API.
- **Speech-to-text** — transcription runs locally via Whisper. Audio is not
  uploaded anywhere for this step.
- **Clip selection (optional)** — if enabled, transcript text may be sent to an
  LLM API to suggest which segments to clip. This step can be disabled and clip
  timings written by hand instead.

No data is sold, shared with advertisers, or used for analytics.

## Permissions requested from TikTok

- `user.info.basic` — confirms which account uploads will go to.
- `video.upload` — uploads video files to the operator's own account.

These are used only when the operator explicitly runs the upload command.

## Retention and deletion

All files are under the operator's control and can be deleted at any time.
Deleting `.tiktok_token.json` revokes this tool's stored access; access can also
be revoked from TikTok's account settings at any time.

## Children

This tool is not directed at children and collects no data from anyone other
than its operator.

## Contact

olamidealamin729@gmail.com
