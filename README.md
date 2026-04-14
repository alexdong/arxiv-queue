# arxiv-queue

`arxiv-queue` turns Field Theory bookmarks into emailed arXiv paper summaries.

It runs `ft sync` and `ft md`, scans `~/.ft-bookmarks/md/` for `arxiv.org` links,
downloads the referenced PDFs into `~/.ft-bookmarks/pdf/`, asks Claude Opus 4.6
on Bedrock for a postgraduate-level rewrite, writes a readable standalone HTML
summary into `~/.ft-bookmarks/summaries/`, and emails one HTML file per paper
through Resend.

## Setup

```bash
uv sync
```

Required `.env` keys:

```bash
AWS_BEDROCK_ACCESS_KEY_ID=...
AWS_BEDROCK_SECRET_ACCESS_KEY=...
RESEND_API_KEY=...
RESEND_FROM_EMAIL=...
```

Optional overrides:

```bash
BEDROCK_REGION=us-east-1
BEDROCK_MODEL_ID=global.anthropic.claude-opus-4-6-v1
RESEND_REPLY_TO_EMAIL=...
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

Useful options:

```bash
uv run python main.py --skip-sync
uv run python main.py --skip-email
uv run python main.py --force-summary --force-email
uv run python main.py --limit 5
```

The CLI defaults to emailing each summary to `me+daily_arxiv@alexdong.com`. Override that with:

```bash
uv run python main.py --recipient you@example.com
```
