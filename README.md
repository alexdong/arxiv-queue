# arxiv-queue

`arxiv-queue` turns Field Theory arXiv bookmarks into readable HTML emails.

The pipeline:

1. Runs `ft sync` and `ft md`.
2. Scans `~/.ft-bookmarks/md/` for `arxiv.org` links.
3. Downloads each paper PDF into `~/.ft-bookmarks/pdf/`.
4. Summarizes each paper with Claude Opus 4.6 on Bedrock.
5. Adds an undergraduate-level `Key Concepts` section and a short YouTube explainer.
6. Writes a standalone HTML summary into `~/.ft-bookmarks/summaries/`.
7. Emails one paper per message through Resend, with the PDF attached.

The implementation lives in [main.py](./main.py). Architectural details are in
[ARCHITECTURE.md](./ARCHITECTURE.md).

## Setup

Install dependencies:

```bash
uv sync --dev
```

Required `.env` keys:

```bash
AWS_BEDROCK_ACCESS_KEY_ID=...
AWS_BEDROCK_SECRET_ACCESS_KEY=...
RESEND_API_KEY=...
RESEND_FROM_EMAIL=...
```

Optional `.env` keys:

```bash
AWS_BEDROCK_SESSION_TOKEN=...
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
AWS_SESSION_TOKEN=...
BEDROCK_REGION=us-east-1
BEDROCK_MODEL_ID=global.anthropic.claude-opus-4-6-v1
RESEND_REPLY_TO_EMAIL=...
RESEND_SEND_DELAY_SECONDS=120
FT_BOOKMARKS_DIR=~/.ft-bookmarks
FT_MD_DIR=~/.ft-bookmarks/md
FT_PDF_DIR=~/.ft-bookmarks/pdf
FT_SUMMARY_DIR=~/.ft-bookmarks/summaries
ARXIV_QUEUE_STATE_PATH=~/.ft-bookmarks/arxiv-queue-state.json
```

## Usage

Run the full pipeline:

```bash
uv run python main.py
```

Useful variants:

```bash
uv run python main.py --skip-sync
uv run python main.py --skip-email
uv run python main.py --force-summary
uv run python main.py --force-email
uv run python main.py --limit 5
uv run python main.py --recipient you@example.com
```

Default recipient:

```text
me+daily_arxiv@alexdong.com
```

## Output

Local outputs:

- Markdown source: `~/.ft-bookmarks/md/`
- PDFs: `~/.ft-bookmarks/pdf/`
- Standalone HTML summaries: `~/.ft-bookmarks/summaries/`
- Persistent state: `~/.ft-bookmarks/arxiv-queue-state.json`

State is used for resume and dedupe. A paper is skipped for email only when it
has an `emailed_at` timestamp in state. A cached PDF or cached HTML summary does
not suppress email by itself.

Current per-paper state fields:

- `summary_data`
- `video_recommendation`
- `emailed_at`
- `resend_message_id`
- `email_error` only when the latest send failed

By default the sender sleeps 120 seconds between successful emails in a batch.
Override that with `RESEND_SEND_DELAY_SECONDS`.

## Daily Cron

Example cron entry for a 5:00 AM daily run:

```cron
0 5 * * * PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin; cd /path/to/arxiv-queue && /opt/homebrew/bin/uv run python main.py >> ~/.ft-bookmarks/arxiv-queue-cron.log 2>&1
```

This repo is currently installed with that shape of cron job locally. The log
file is:

```text
~/.ft-bookmarks/arxiv-queue-cron.log
```

## Bedrock Constraints

Bedrock imposes media limits on PDF uploads. The script now handles two common
failure modes automatically:

- If a PDF exceeds the 100-page limit, the uploaded copy is trimmed.
- If the overall request is still too large for the model context window, the
  script retries with progressively fewer PDF pages.

This keeps long papers from aborting the entire queue.

## Verification

```bash
uv run ruff check .
uv run pyrefly check .
uv run python main.py --skip-sync --skip-email --limit 1
```
