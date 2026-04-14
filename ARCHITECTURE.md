# Architecture

## Overview

This project is intentionally a single-file CLI in [main.py](./main.py).

That choice is deliberate:

- the code is small enough to reread quickly
- the pipeline is mostly linear
- the state model is simple
- operational behavior matters more than abstraction reuse

The script optimizes for resumability and practical reliability rather than a
layered package structure.

## End-To-End Flow

The top-level control flow is in `main()`:

1. Load `.env` and resolve runtime config.
2. Ensure local output directories exist.
3. Optionally run `ft sync` and `ft md`.
4. Discover arXiv links from exported markdown.
5. Discover recent Zotero items with PDF attachments.
6. Load persistent state from `arxiv-queue-state.json`.
7. For each discovered paper:
   - download the PDF if missing or forced
   - summarize with Bedrock if the HTML summary is missing or forced
   - send email if `emailed_at` is absent or email is forced
   - persist state after each paper

The process is designed so a later rerun can resume from the same state without
redoing already completed work.

## Main Components

### Runtime Config

`AppConfig` holds resolved environment and CLI settings:

- local bookmark paths
- Resend credentials
- Resend pacing
- recipient address
- Bedrock region and model
- AWS credentials

Config is built once at startup by `_build_config()`.

### Discovery

`_discover_papers()` merges two sources into a single `PaperRecord` list:

- arXiv links discovered from exported markdown
- Zotero top-level items added in the last `ZOTERO_RECENT_HOURS`

Important property:

- repeated links across multiple tweets or markdown files collapse into a single
  paper entry
- recent Zotero items join the same downstream workflow instead of using a
  separate sender or summarizer

### Zotero Discovery

Zotero access is handled through `pyzotero`.

The discovery pass:

- connects to the configured `user` library by default
- sorts top-level items by `dateAdded`
- stops scanning once items are older than the configured cutoff
- keeps only items that have at least one PDF attachment child

The chosen PDF attachment is downloaded later and then treated like any other
paper in the queue.

### Download

`_download_pdf()` fetches the paper and caches it under `~/.ft-bookmarks/pdf/`.

Behavior:

- if the PDF already exists and `--force-download` is not set, it is reused
- arXiv downloads use the public `https://arxiv.org/pdf/<id>` endpoint
- Zotero downloads use the selected attachment key via `pyzotero.file()`

### Summarization

`_summarize_paper()` is the main Bedrock entry point.

It performs three steps:

1. Select likely figure/table pages from the PDF with `_candidate_pages()`.
2. Send the paper PDF plus a few page renders to Claude Opus 4.6.
3. If the summary is too long, run a compression pass.

The result is a `PaperSummary` object containing:

- title
- authors
- overview
- research question
- approach
- results
- limitations
- why it matters
- takeaways
- key visuals

### Concept Primer

`_explain_key_concepts()` makes a second model call that adds the
undergraduate-level `Key Concepts` section.

This call receives:

- the already structured summary
- the paper PDF

This is separate from the main summary call because it optimizes for a different
audience and output style.

### Video Recommendation

`_recommend_video()` makes a third model call to generate YouTube search queries.
The script then searches YouTube result pages directly and chooses a video under
15 minutes.

The selected video is rendered inside the `Key Concepts` section.

### Rendering

There are two rendering paths:

- `_render_summary_html()` creates the standalone saved HTML file
- `_render_email_html()` creates the email-safe HTML body

They share `_render_summary_sections()`, but differ in one important way:

- standalone HTML embeds extracted figure images as data URIs
- email HTML does not inline figures, because email-client behavior was worse
  with images

### Email Delivery

`_send_email()` sends one email per paper through Resend.

Current email format:

- subject is the paper title
- body is inline HTML, not an attachment
- the paper PDF is attached
- the YouTube explainer appears in `Key Concepts`
- the successful Resend response ID is persisted in state

The sender also sleeps between successful emails so large batches are less bursty
by default.

## State Model

Persistent state lives in:

```text
~/.ft-bookmarks/arxiv-queue-state.json
```

Each paper entry currently stores:

- `summary_data`
- `video_recommendation`
- `emailed_at`
- `resend_message_id`
- `email_error` only when delivery fails

The key behavior is:

- summary reuse depends on the existence of the local HTML summary file
- email dedupe depends on `emailed_at`

That means a paper can have a cached PDF and cached HTML and still be emailed if
`emailed_at` is missing.

## Bedrock Limits And Recovery

Two Bedrock constraints showed up in real runs:

1. media limit: PDF pages plus images cannot exceed 100
2. context limit: some papers still exceed the model input window even below the
   page cap

The current mitigation is adaptive page budgeting:

- `_bedrock_pdf_bytes()` trims oversized PDFs before upload
- summary calls reserve page budget for candidate images
- both summary and concept passes retry with progressively smaller PDF slices

This is important operationally because it prevents one large paper from killing
the whole queue.

## Scheduling

The script is designed to be cron-safe:

- it uses absolute paths for runtime outputs
- it can rerun repeatedly without resending already emailed papers
- it logs progress clearly enough to inspect later

The installed local cron pattern is a daily 5:00 AM run that appends to:

```text
~/.ft-bookmarks/arxiv-queue-cron.log
```

## Design Tradeoffs

Why this stays as one file:

- there is a single operator workflow
- most helpers are tightly coupled to one CLI path
- splitting the file would add navigation overhead without real reuse

Why the model calls are separated:

- the paper rewrite, concept primer, and video selection have different prompts
  and success criteria
- keeping them separate made the outputs easier to steer

Why state stays minimal:

- only fields that affect resume, render, or send behavior are persisted
- earlier redundant fields were removed during cleanup

## Extension Points

If the project grows, the next likely extraction points are:

- a dedicated rendering module for HTML/email templates
- a Bedrock client module with reusable retry helpers
- test coverage around arXiv URL normalization and Bedrock page-budget fallback

At the current size, keeping those inline is still the clearer choice.
