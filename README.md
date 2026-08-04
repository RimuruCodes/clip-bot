# Clip Bot

Cuts short vertical clips (30–90s) out of long-form video, burns in word-by-word
captions, and queues them for review before publishing to YouTube and TikTok.

Everything runs locally. Nothing is uploaded without an explicit, confirmed
command.

## Pipeline

```
input/  ->  transcribe  ->  select  ->  cut + caption  ->  review_queue/
```

1. **transcribe** — Whisper (`faster-whisper`) produces word-level timestamps
2. **select** — picks clip-worthy segments (LLM-assisted, or hand-written)
3. **cut + caption** — ffmpeg crops to 1080×1920 and burns in captions
4. **review queue** — each clip lands with a JSON file for human approval

Source videos move to `processed/` once clipped, so nothing is done twice.

## Usage

```bash
pip install -r requirements.txt          # ffmpeg must also be on PATH

python main.py "input/episode.mp4"       # one video
python main.py input/                    # a folder, recursively
```

Then approve clips by setting `"approved": true` in their `review_queue/*.json`,
and publish:

```bash
python publish.py                        # dry run — shows what would upload
python publish.py --confirm              # upload to YouTube
python publish.py --status               # what's uploaded, and its privacy
python publish.py --make-public          # flip uploaded videos public

python publish_tiktok.py --confirm       # upload to TikTok
```

## Publishing safeguards

Nothing uploads unless it passes every gate:

- `publishing.enabled` / `tiktok.enabled` must be true
- the clip's JSON must have `"approved": true`
- clips flagged `needs_human_review` are skipped
- captions with unfilled `{PLACEHOLDER}` text are blocked
- rate limits cap how many go out per hour and per day
- upload history is keyed by file content, so nothing posts twice

Clips stay in `review_queue/` until every enabled platform has them, then move
to `published/`.

## Configuration

All settings live in `config.yaml`: Whisper model, clip length, output
resolution, caption styling, background music, rate limits, and publishing
options.

Credentials go in `.env` (see `.env.example`). Never commit that file.

## Fonts

Bundled under `assets/fonts/`, all SIL Open Font License: Anton, Bebas Neue,
Archivo Black. Licenses included.

## Legal

- [Privacy Policy](PRIVACY.md)
- [Terms of Service](TERMS.md)

The operator is responsible for holding rights to any video and audio processed
by this tool.
