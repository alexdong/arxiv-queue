"""Sync Field Theory arXiv bookmarks, rewrite papers, and email HTML summaries.

Usage:
    uv run python main.py
    uv run python main.py --skip-sync --limit 5

This command does four things in sequence:
1. Runs `ft sync` and `ft md`.
2. Scans `~/.ft-bookmarks/md/` for arXiv links and downloads PDFs.
3. Summarizes each paper with Claude Opus 4.6 on Bedrock.
4. Writes readable standalone HTML summaries and emails one file per paper.
"""

import base64
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Literal, cast

import boto3
import click
import fitz
from botocore.config import Config
from botocore.exceptions import ClientError
from pyzotero import zotero

LOGGER = logging.getLogger("arxiv_queue")
USER_AGENT = "arxiv-queue/0.1 (+https://github.com/alexdong/arxiv-queue)"
ARXIV_URL_RE = re.compile(r"https?://[^\s<>()\"']+")
NEW_ARXIV_ID_RE = re.compile(r"\d{4}\.\d{4,5}(?:v\d+)?", re.IGNORECASE)
LEGACY_ARXIV_ID_RE = re.compile(
    r"[a-z-]+(?:\.[a-z]{2})?/\d{7}(?:v\d+)?",
    re.IGNORECASE,
)
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(?P<body>\{.*\})\s*```", re.DOTALL)
BEDROCK_PDF_PAGE_LIMIT = 100

type PaperSourceKind = Literal["arxiv", "zotero"]
type VisualKind = Literal["figure", "table"]
type JsonObject = dict[str, object]
type State = dict[str, JsonObject]


@dataclass(slots=True)
class AppConfig:
    """Resolved runtime settings from the environment and CLI."""

    markdown_root: Path
    pdf_dir: Path
    summary_dir: Path
    state_path: Path
    zotero_user_id: str | None
    zotero_api_key: str | None
    zotero_library_type: str
    zotero_recent_hours: int
    resend_api_key: str
    resend_from_email: str
    resend_reply_to_email: str | None
    resend_send_delay_seconds: int
    recipient_email: str
    bedrock_region: str
    bedrock_model_id: str
    aws_access_key_id: str | None
    aws_secret_access_key: str | None
    aws_session_token: str | None


@dataclass(slots=True)
class PaperLink:
    label: str
    url: str


@dataclass(slots=True)
class PaperRecord:
    """One discovered paper and its local output paths."""

    identifier: str
    source_kind: PaperSourceKind
    pdf_path: Path
    summary_path: Path
    pdf_url: str | None = None
    zotero_attachment_key: str | None = None
    links: list[PaperLink] = field(default_factory=list)


@dataclass(slots=True)
class CandidatePage:
    page_number: int
    png_bytes: bytes


@dataclass(slots=True)
class KeyVisual:
    label: str
    kind: VisualKind
    headline: str
    explanation: str
    page_number: int | None

    @classmethod
    def from_json(cls, payload: JsonObject) -> "KeyVisual":
        label = _json_string(payload, "label")
        headline = _json_string(payload, "headline")
        explanation = _json_string(payload, "explanation")
        raw_kind = _json_string(payload, "kind", default="figure").lower()
        kind: VisualKind = "table" if raw_kind == "table" else "figure"
        raw_page_number = payload.get("page_number")
        page_number = raw_page_number if isinstance(raw_page_number, int) else None
        return cls(
            label=label,
            kind=kind,
            headline=headline,
            explanation=explanation,
            page_number=page_number,
        )

    def as_json(self) -> JsonObject:
        payload: JsonObject = {
            "label": self.label,
            "kind": self.kind,
            "headline": self.headline,
            "explanation": self.explanation,
        }
        if self.page_number is not None:
            payload["page_number"] = self.page_number
        return payload


@dataclass(slots=True)
class KeyConcept:
    term: str
    explanation: str
    why_it_matters: str

    @classmethod
    def from_json(cls, payload: JsonObject) -> "KeyConcept":
        return cls(
            term=_json_string(payload, "term"),
            explanation=_json_string(payload, "explanation"),
            why_it_matters=_json_string(payload, "why_it_matters"),
        )

    def as_json(self) -> JsonObject:
        return {
            "term": self.term,
            "explanation": self.explanation,
            "why_it_matters": self.why_it_matters,
        }


@dataclass(slots=True)
class VideoRecommendation:
    title: str
    url: str
    channel: str
    duration_text: str

    def as_json(self) -> JsonObject:
        return {
            "title": self.title,
            "url": self.url,
            "channel": self.channel,
            "duration_text": self.duration_text,
        }

    @classmethod
    def from_json(cls, payload: JsonObject) -> "VideoRecommendation":
        return cls(
            title=_json_string(payload, "title"),
            url=_json_string(payload, "url"),
            channel=_json_string(payload, "channel"),
            duration_text=_json_string(payload, "duration_text"),
        )


@dataclass(slots=True)
class PaperSummary:
    """Structured summary content used for HTML rendering and email delivery."""

    title: str
    authors: list[str]
    overview: str
    core_question: str
    key_concepts: list[KeyConcept]
    approach: str
    results: str
    limitations: str
    why_it_matters: str
    takeaways: list[str]
    key_visuals: list[KeyVisual]

    @classmethod
    def from_json(cls, payload: JsonObject) -> "PaperSummary":
        raw_visuals = payload.get("key_visuals", [])
        assert isinstance(raw_visuals, list), "key_visuals must be a list."
        visuals = [
            KeyVisual.from_json(cast(JsonObject, item))
            for item in raw_visuals
            if isinstance(item, dict)
        ]
        raw_concepts = payload.get("key_concepts", [])
        assert isinstance(raw_concepts, list), "key_concepts must be a list."
        concepts = [
            KeyConcept.from_json(cast(JsonObject, item))
            for item in raw_concepts
            if isinstance(item, dict)
        ]
        return cls(
            title=_json_string(payload, "title"),
            authors=_json_string_list(payload, "authors"),
            overview=_json_string(payload, "overview"),
            core_question=_json_string(payload, "core_question"),
            key_concepts=concepts[:4],
            approach=_json_string(payload, "approach"),
            results=_json_string(payload, "results"),
            limitations=_json_string(payload, "limitations"),
            why_it_matters=_json_string(payload, "why_it_matters"),
            takeaways=_json_string_list(payload, "takeaways"),
            key_visuals=visuals[:4],
        )

    def as_json(self) -> JsonObject:
        return {
            "title": self.title,
            "authors": self.authors,
            "overview": self.overview,
            "core_question": self.core_question,
            "key_concepts": [concept.as_json() for concept in self.key_concepts],
            "approach": self.approach,
            "results": self.results,
            "limitations": self.limitations,
            "why_it_matters": self.why_it_matters,
            "takeaways": self.takeaways,
            "key_visuals": [visual.as_json() for visual in self.key_visuals],
        }

    def word_count(self) -> int:
        chunks = [
            self.title,
            *self.authors,
            self.overview,
            self.core_question,
            *(concept.explanation for concept in self.key_concepts),
            *(concept.why_it_matters for concept in self.key_concepts),
            self.approach,
            self.results,
            self.limitations,
            self.why_it_matters,
            *self.takeaways,
            *(visual.explanation for visual in self.key_visuals),
        ]
        return len(" ".join(chunks).split())


def _json_string(
    payload: JsonObject,
    key: str,
    *,
    default: str = "",
) -> str:
    value = payload.get(key, default)
    assert isinstance(value, str), f"{key} must be a string."
    return value.strip()


def _json_string_list(payload: JsonObject, key: str) -> list[str]:
    value = payload.get(key, [])
    assert isinstance(value, list), f"{key} must be a list."
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _load_env_file(env_path: Path) -> None:
    if not env_path.exists():
        LOGGER.info("No .env file found at %s.", env_path)
        return
    LOGGER.info("Loading environment variables from %s.", env_path)
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        key, separator, value = line.partition("=")
        assert separator, f"Malformed env line: {raw_line}"
        clean_value = value.strip().strip("'").strip('"')
        os.environ.setdefault(key.strip(), clean_value)


def _build_config(recipient_email: str) -> AppConfig:
    """Load `.env` and build the resolved application config."""

    project_root = Path(__file__).resolve().parent
    env_path = project_root / ".env"
    _load_env_file(env_path)
    ft_root = Path(os.environ.get("FT_BOOKMARKS_DIR", "~/.ft-bookmarks")).expanduser()
    markdown_root = Path(os.environ.get("FT_MD_DIR", ft_root / "md")).expanduser()
    pdf_dir = Path(os.environ.get("FT_PDF_DIR", ft_root / "pdf")).expanduser()
    summary_dir = Path(
        os.environ.get("FT_SUMMARY_DIR", ft_root / "summaries")
    ).expanduser()
    state_path = Path(
        os.environ.get("ARXIV_QUEUE_STATE_PATH", ft_root / "arxiv-queue-state.json")
    ).expanduser()
    zotero_user_id = os.environ.get("ZOTERO_USER_ID")
    zotero_api_key = os.environ.get("ZOTERO_API_KEY")
    zotero_library_type = os.environ.get("ZOTERO_LIBRARY_TYPE", "user")
    zotero_recent_hours = int(os.environ.get("ZOTERO_RECENT_HOURS", "24"))
    resend_api_key = os.environ["RESEND_API_KEY"]
    resend_from_email = os.environ["RESEND_FROM_EMAIL"]
    resend_reply_to_email = os.environ.get("RESEND_REPLY_TO_EMAIL")
    resend_send_delay_seconds = int(os.environ.get("RESEND_SEND_DELAY_SECONDS", "120"))
    bedrock_region = os.environ.get("BEDROCK_REGION") or "us-east-1"
    bedrock_model_id = os.environ.get(
        "BEDROCK_MODEL_ID",
        "global.anthropic.claude-opus-4-6-v1",
    )
    return AppConfig(
        markdown_root=markdown_root,
        pdf_dir=pdf_dir,
        summary_dir=summary_dir,
        state_path=state_path,
        zotero_user_id=zotero_user_id,
        zotero_api_key=zotero_api_key,
        zotero_library_type=zotero_library_type,
        zotero_recent_hours=zotero_recent_hours,
        resend_api_key=resend_api_key,
        resend_from_email=resend_from_email,
        resend_reply_to_email=resend_reply_to_email,
        resend_send_delay_seconds=resend_send_delay_seconds,
        recipient_email=recipient_email,
        bedrock_region=bedrock_region,
        bedrock_model_id=bedrock_model_id,
        aws_access_key_id=(
            os.environ.get("AWS_BEDROCK_ACCESS_KEY_ID")
            or os.environ.get("AWS_ACCESS_KEY_ID")
        ),
        aws_secret_access_key=(
            os.environ.get("AWS_BEDROCK_SECRET_ACCESS_KEY")
            or os.environ.get("AWS_SECRET_ACCESS_KEY")
        ),
        aws_session_token=(
            os.environ.get("AWS_BEDROCK_SESSION_TOKEN")
            or os.environ.get("AWS_SESSION_TOKEN")
        ),
    )


def _iter_urls(text: str) -> Iterable[str]:
    for match in ARXIV_URL_RE.findall(text):
        yield match.rstrip(").,]>'\"")


def _extract_arxiv_identifier(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if "arxiv.org" not in parsed.netloc.lower():
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        return None
    candidate_parts = (
        parts[1:] if parts[0] in {"abs", "pdf", "html", "e-print"} else parts
    )
    if not candidate_parts:
        return None
    if len(candidate_parts) >= 2:
        legacy_id = "/".join(candidate_parts[:2]).removesuffix(".pdf")
        if LEGACY_ARXIV_ID_RE.fullmatch(legacy_id):
            return legacy_id
    new_id = candidate_parts[0].removesuffix(".pdf")
    if NEW_ARXIV_ID_RE.fullmatch(new_id):
        return new_id
    return None


def _arxiv_paper_record(config: AppConfig, identifier: str) -> PaperRecord:
    pdf_url = f"https://arxiv.org/pdf/{identifier}"
    return PaperRecord(
        identifier=identifier,
        source_kind="arxiv",
        pdf_path=config.pdf_dir / f"{identifier}.pdf",
        summary_path=config.summary_dir / f"{identifier}.html",
        pdf_url=pdf_url,
        links=[
            PaperLink(label="Open PDF", url=pdf_url),
            PaperLink(
                label="Open Abstract",
                url=f"https://arxiv.org/abs/{identifier}",
            ),
        ],
    )


def _discover_arxiv_papers(config: AppConfig) -> dict[str, PaperRecord]:
    """Scan exported markdown files and collapse repeated arXiv links."""

    papers: dict[str, PaperRecord] = {}
    markdown_files = sorted(config.markdown_root.rglob("*.md"))
    LOGGER.info(
        "Scanning %s markdown files under %s.",
        len(markdown_files),
        config.markdown_root,
    )
    for markdown_file in markdown_files:
        text = markdown_file.read_text(encoding="utf-8")
        for url in _iter_urls(text):
            identifier = _extract_arxiv_identifier(url)
            if identifier is None:
                continue
            papers.setdefault(identifier, _arxiv_paper_record(config, identifier))
    LOGGER.info("Discovered %s unique arXiv papers.", len(papers))
    return papers


def _zotero_client(config: AppConfig) -> zotero.Zotero | None:
    if not config.zotero_user_id or not config.zotero_api_key:
        return None
    LOGGER.info(
        "Connecting to Zotero %s library %s.",
        config.zotero_library_type,
        config.zotero_user_id,
    )
    return zotero.Zotero(
        config.zotero_user_id,
        config.zotero_library_type,
        config.zotero_api_key,
    )


def _parse_zotero_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _paper_links(*links: tuple[str, str | None]) -> list[PaperLink]:
    return [
        PaperLink(label=label, url=url)
        for label, url in links
        if isinstance(url, str) and url
    ]


def _discover_zotero_papers(
    config: AppConfig,
    zot: zotero.Zotero | None,
) -> dict[str, PaperRecord]:
    papers: dict[str, PaperRecord] = {}
    if zot is None:
        LOGGER.info("Skipping Zotero discovery because credentials are not configured.")
        return papers
    cutoff = datetime.now(tz=UTC) - timedelta(hours=config.zotero_recent_hours)
    LOGGER.info(
        "Scanning Zotero for top-level items added since %s.",
        cutoff.isoformat(),
    )
    start = 0
    while True:
        items = zot.top(limit=100, start=start, sort="dateAdded", direction="desc")
        if not items:
            break
        reached_older_items = False
        for item in items:
            if not isinstance(item, dict):
                continue
            data = item.get("data")
            if not isinstance(data, dict):
                continue
            raw_date_added = data.get("dateAdded")
            if not isinstance(raw_date_added, str):
                continue
            date_added = _parse_zotero_datetime(raw_date_added)
            if date_added < cutoff:
                reached_older_items = True
                break
            item_key = data.get("key")
            if not isinstance(item_key, str) or not item_key:
                continue
            children = zot.children(item_key)
            attachment_key: str | None = None
            for child in children:
                if not isinstance(child, dict):
                    continue
                child_data = child.get("data")
                if not isinstance(child_data, dict):
                    continue
                if child_data.get("itemType") != "attachment":
                    continue
                if child_data.get("contentType") != "application/pdf":
                    continue
                raw_attachment_key = child_data.get("key")
                if isinstance(raw_attachment_key, str) and raw_attachment_key:
                    attachment_key = raw_attachment_key
                    break
            if attachment_key is None:
                continue
            zotero_item_url: str | None = None
            links = item.get("links")
            if isinstance(links, dict):
                alternate = links.get("alternate")
                if isinstance(alternate, dict):
                    raw_href = alternate.get("href")
                    if isinstance(raw_href, str) and raw_href:
                        zotero_item_url = raw_href
            source_url = data.get("url")
            if not isinstance(source_url, str):
                source_url = None
            identifier = f"zotero-{item_key}"
            papers[identifier] = PaperRecord(
                identifier=identifier,
                source_kind="zotero",
                pdf_path=config.pdf_dir / f"{identifier}.pdf",
                summary_path=config.summary_dir / f"{identifier}.html",
                zotero_attachment_key=attachment_key,
                links=_paper_links(
                    ("Open Zotero Item", zotero_item_url),
                    (
                        "Open Source",
                        source_url if source_url != zotero_item_url else None,
                    ),
                ),
            )
        if reached_older_items:
            break
        start += len(items)
    LOGGER.info(
        "Discovered %s recent Zotero PDFs from the last %s hours.",
        len(papers),
        config.zotero_recent_hours,
    )
    return papers


def _discover_papers(
    config: AppConfig,
    zot: zotero.Zotero | None,
) -> list[PaperRecord]:
    papers = _discover_arxiv_papers(config)
    papers.update(_discover_zotero_papers(config, zot))
    LOGGER.info("Discovered %s total papers.", len(papers))
    return sorted(papers.values(), key=lambda paper: paper.identifier)


def _download_bytes(url: str, *, content_type: str | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=180) as response:
        if content_type is not None:
            actual_content_type = response.headers.get("Content-Type", "")
            assert content_type in actual_content_type, (
                f"Expected {content_type} from {url}, got {actual_content_type}."
            )
        return response.read()


def _download_pdf(
    config: AppConfig,
    paper: PaperRecord,
    *,
    force: bool,
    zot: zotero.Zotero | None,
) -> None:
    if paper.pdf_path.exists() and not force:
        LOGGER.info("Using cached PDF for %s.", paper.identifier)
        return
    if paper.source_kind == "zotero":
        assert zot is not None, "Zotero client is required for Zotero downloads."
        assert paper.zotero_attachment_key is not None, (
            f"Missing Zotero attachment key for {paper.identifier}."
        )
        LOGGER.info(
            "Downloading Zotero PDF for %s from attachment %s.",
            paper.identifier,
            paper.zotero_attachment_key,
        )
        pdf_bytes = cast(bytes, zot.file(paper.zotero_attachment_key))
    else:
        assert paper.pdf_url is not None, f"Missing PDF URL for {paper.identifier}."
        LOGGER.info("Downloading PDF for %s from %s.", paper.identifier, paper.pdf_url)
        pdf_bytes: bytes | None = None
        for url in (paper.pdf_url, f"{paper.pdf_url}.pdf"):
            try:
                pdf_bytes = _download_bytes(url, content_type="application/pdf")
                break
            except urllib.error.HTTPError:
                continue
        assert pdf_bytes is not None, f"Could not download PDF for {paper.identifier}."
    paper.pdf_path.write_bytes(pdf_bytes)
    LOGGER.info("Wrote %s.", paper.pdf_path)


def _load_state(state_path: Path) -> State:
    if not state_path.exists():
        return {"papers": {}}
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert isinstance(state, dict), "State file must contain a JSON object."
    papers = state.setdefault("papers", {})
    assert isinstance(papers, dict), "State file must contain a `papers` object."
    return cast(State, state)


def _save_state(state_path: Path, state: State) -> None:
    state_path.write_text(
        json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )

def _bedrock_client(config: AppConfig):
    """Create the Bedrock runtime client used for every model call."""

    LOGGER.info(
        "Creating Bedrock client in %s with model %s.",
        config.bedrock_region,
        config.bedrock_model_id,
    )
    return boto3.client(
        "bedrock-runtime",
        region_name=config.bedrock_region,
        aws_access_key_id=config.aws_access_key_id,
        aws_secret_access_key=config.aws_secret_access_key,
        aws_session_token=config.aws_session_token,
        config=Config(
            read_timeout=300,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


def _bedrock_pdf_bytes(
    pdf_path: Path,
    *,
    max_pages: int = BEDROCK_PDF_PAGE_LIMIT,
) -> bytes:
    """Trim oversized PDFs to Bedrock's page limit before upload."""

    assert max_pages > 0, "max_pages must be positive."
    document = fitz.open(pdf_path)
    if document.page_count <= max_pages:
        document.close()
        return pdf_path.read_bytes()
    LOGGER.info(
        "Trimming %s from %s to first %s pages for Bedrock.",
        pdf_path.name,
        document.page_count,
        max_pages,
    )
    trimmed = fitz.open()
    trimmed.insert_pdf(document, from_page=0, to_page=max_pages - 1)
    pdf_bytes = trimmed.tobytes(garbage=3, deflate=True)
    trimmed.close()
    document.close()
    return pdf_bytes


def _candidate_pages(pdf_path: Path, *, limit: int = 4) -> list[CandidatePage]:
    """Pick a few likely figure/table pages to show the model."""

    LOGGER.info("Selecting candidate figure/table pages for %s.", pdf_path.name)
    document = fitz.open(pdf_path)
    scored_pages: list[tuple[int, int]] = []
    score_page_count = min(document.page_count, BEDROCK_PDF_PAGE_LIMIT)
    for page_index in range(score_page_count):
        page = document.load_page(page_index)
        text = cast(str, page.get_text("text"))
        lowered = text.lower()
        score = (
            lowered.count("figure") * 5
            + lowered.count("fig.") * 4
            + lowered.count("table") * 6
            + lowered.count("benchmark") * 2
            + lowered.count("ablation") * 2
            + lowered.count("results") * 1
            + lowered.count("accuracy") * 1
        )
        if page_index == 0:
            score -= 4
        if "references" in lowered[:800] and page_index > document.page_count // 2:
            score -= 5
        scored_pages.append((score, page_index))
    chosen_indices = [
        page_index
        for score, page_index in sorted(
            scored_pages, key=lambda item: (-item[0], item[1])
        )
        if score > 0
    ][:limit]
    if not chosen_indices:
        fallback_indices = {
            min(1, score_page_count - 1),
            max(0, score_page_count // 2),
        }
        chosen_indices = sorted(fallback_indices)[:limit]
    candidates: list[CandidatePage] = []
    for page_index in chosen_indices:
        page = document.load_page(page_index)
        pixmap = page.get_pixmap(matrix=fitz.Matrix(1.25, 1.25), alpha=False)
        candidates.append(
            CandidatePage(
                page_number=page_index + 1,
                png_bytes=pixmap.tobytes("png"),
            )
        )
    document.close()
    LOGGER.info(
        "Selected candidate pages %s for %s.",
        [candidate.page_number for candidate in candidates],
        pdf_path.name,
    )
    return candidates


def _summary_prompt() -> str:
    return (
        "Rewrite this arXiv paper for a postgraduate reader who is technically "
        "strong but may be outside the exact subfield.\n\n"
        "Return JSON only. Do not wrap it in Markdown. Use this exact schema:\n"
        "{\n"
        '  "title": "paper title",\n'
        '  "authors": ["author one", "author two"],\n'
        '  "overview": "70-110 words",\n'
        '  "core_question": "40-80 words",\n'
        '  "approach": "120-180 words",\n'
        '  "results": "120-180 words",\n'
        '  "limitations": "60-120 words",\n'
        '  "why_it_matters": "60-120 words",\n'
        '  "takeaways": ["short takeaway", "short takeaway", "short takeaway"],\n'
        '  "key_visuals": [\n'
        "    {\n"
        '      "label": "Figure 2",\n'
        '      "kind": "figure",\n'
        '      "headline": "what this visual shows",\n'
        '      "explanation": "40-80 words in plain language",\n'
        '      "page_number": 6\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Rules:\n"
        "- Keep the total wording across every string field under 900 words.\n"
        "- Use plain, precise language. No hype, no marketing, no jargon for "
        "its own sake.\n"
        "- Stay faithful to the paper. If the paper is uncertain, say so.\n"
        "- Focus on the most decision-relevant figures and tables.\n"
        "- The candidate page images after the PDF are likely figure/table "
        "pages. Use them when helpful.\n"
        "- If a field is unavailable, return an empty string or an empty list.\n"
    )


def _compression_prompt(summary: PaperSummary) -> str:
    return (
        "Compress this JSON summary while preserving the same schema and factual "
        "content. Return JSON only. Keep the total wording across every string "
        f"field under 850 words.\n\n"
        f"{json.dumps(summary.as_json(), ensure_ascii=False)}"
    )


def _concept_prompt() -> str:
    return (
        "You are explaining the core concepts needed to understand a research "
        "paper.\n\n"
        "Return JSON only. Do not wrap it in Markdown. Use this exact schema:\n"
        "{\n"
        '  "key_concepts": [\n'
        "    {\n"
        "      \"term\": \"Adam's second-moment decay rate beta_2\",\n"
        "      \"explanation\": "
        "\"60-100 words in plain language for a motivated undergraduate\",\n"
        "      \"why_it_matters\": "
        "\"25-50 words about why this concept matters in this paper\"\n"
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Rules:\n"
        "- Pick 2 to 4 concepts that are genuinely necessary to follow the paper.\n"
        "- Assume the reader is smart but does not know the jargon.\n"
        "- Explain each term from first principles using plain language.\n"
        "- Avoid unexplained jargon inside the explanations.\n"
        "- Prefer the most paper-specific concepts over generic ML terms.\n"
        "- If no special concepts are needed, return an empty list.\n"
    )


def _video_query_prompt() -> str:
    return (
        "You are choosing YouTube search queries for a short educational video.\n\n"
        "Return JSON only. Do not wrap it in Markdown. Use this exact schema:\n"
        "{\n"
        '  "queries": [\n'
        "    \"adam optimizer explained\",\n"
        "    \"batch size in gradient descent explained\",\n"
        "    \"gradient accumulation explained\"\n"
        "  ]\n"
        "}\n\n"
        "Rules:\n"
        "- Return exactly 3 search queries.\n"
        "- The goal is to find a YouTube video under 15 minutes that explains "
        "the basic idea behind the paper.\n"
        "- Prefer broad educational queries over exact paper-title queries.\n"
        "- Focus on the one or two central concepts a beginner needs first.\n"
        "- Each query should be 3 to 8 words.\n"
    )


def _call_bedrock_json(
    *,
    client,
    model_id: str,
    system_prompt: str,
    user_content: list[JsonObject],
) -> JsonObject:
    response = client.converse(
        modelId=model_id,
        system=[{"text": system_prompt}],
        messages=[{"role": "user", "content": user_content}],
        inferenceConfig={"maxTokens": 2400, "temperature": 0.2},
    )
    chunks = [
        cast(str, block["text"])
        for block in response["output"]["message"]["content"]
        if "text" in block
    ]
    raw_text = "".join(chunks).strip()
    return _parse_json_block(raw_text)


def _bedrock_input_too_long(error: ClientError) -> bool:
    return "Input is too long for requested model." in str(error)


def _parse_json_block(raw_text: str) -> JsonObject:
    if match := JSON_BLOCK_RE.search(raw_text):
        body = match.group("body")
    else:
        start = raw_text.find("{")
        end = raw_text.rfind("}")
        assert start != -1 and end != -1 and end > start, raw_text
        body = raw_text[start : end + 1]
    payload = json.loads(body)
    assert isinstance(payload, dict), "Model output must be a JSON object."
    return cast(JsonObject, payload)


def _youtube_search_results_page(query: str) -> str:
    encoded_query = urllib.parse.quote_plus(query)
    url = f"https://www.youtube.com/results?search_query={encoded_query}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8", errors="ignore")


def _extract_yt_initial_data(page_html: str) -> JsonObject:
    marker = "var ytInitialData = "
    start = page_html.find(marker)
    assert start != -1, "Could not find ytInitialData in YouTube search page."
    start += len(marker)
    end = page_html.find(";</script>", start)
    assert end != -1, "Could not find end of ytInitialData script block."
    payload = json.loads(page_html[start:end])
    assert isinstance(payload, dict), "ytInitialData must be a JSON object."
    return cast(JsonObject, payload)


def _walk_json_objects(node: object) -> Iterable[JsonObject]:
    if isinstance(node, dict):
        yield cast(JsonObject, node)
        for value in node.values():
            yield from _walk_json_objects(value)
        return
    if isinstance(node, list):
        for item in node:
            yield from _walk_json_objects(item)


def _extract_text(node: object) -> str:
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    simple_text = node.get("simpleText")
    if isinstance(simple_text, str):
        return simple_text
    runs = node.get("runs")
    if isinstance(runs, list):
        parts = [
            item.get("text", "")
            for item in runs
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        return "".join(parts)
    return ""


def _parse_duration_seconds(duration_text: str) -> int | None:
    parts = duration_text.split(":")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    values = [int(part) for part in parts]
    if len(values) == 2:
        minutes, seconds = values
        return minutes * 60 + seconds
    if len(values) == 3:
        hours, minutes, seconds = values
        return hours * 3600 + minutes * 60 + seconds
    return None


def _youtube_videos_for_query(query: str) -> list[VideoRecommendation]:
    page_html = _youtube_search_results_page(query)
    initial_data = _extract_yt_initial_data(page_html)
    videos: list[VideoRecommendation] = []
    for node in _walk_json_objects(initial_data):
        renderer = node.get("videoRenderer")
        if not isinstance(renderer, dict):
            continue
        title = _extract_text(renderer.get("title"))
        length_text = _extract_text(renderer.get("lengthText"))
        if not title or not length_text:
            continue
        duration_seconds = _parse_duration_seconds(length_text)
        if duration_seconds is None or duration_seconds > 15 * 60:
            continue
        video_id = renderer.get("videoId")
        if not isinstance(video_id, str) or not video_id:
            continue
        channel = _extract_text(renderer.get("ownerText"))
        videos.append(
            VideoRecommendation(
                title=title,
                url=f"https://www.youtube.com/watch?v={video_id}",
                channel=channel,
                duration_text=length_text,
            )
        )
    return videos


def _recommend_video(
    config: AppConfig,
    client,
    paper: PaperRecord,
    summary: PaperSummary,
) -> VideoRecommendation | None:
    """Find a short YouTube explainer for the paper's core idea."""

    LOGGER.info("Searching YouTube recommendations for %s.", paper.identifier)
    payload = _call_bedrock_json(
        client=client,
        model_id=config.bedrock_model_id,
        system_prompt=(
            "You pick high-signal YouTube search queries for short technical "
            "explainers. Return JSON only."
        ),
        user_content=[
            {"text": _video_query_prompt()},
            {"text": json.dumps(summary.as_json(), ensure_ascii=False)},
        ],
    )
    raw_queries = payload.get("queries", [])
    assert isinstance(raw_queries, list), "queries must be a list."
    queries = [
        query.strip()
        for query in raw_queries
        if isinstance(query, str) and query.strip()
    ]
    for query in queries:
        videos = _youtube_videos_for_query(query)
        if videos:
            LOGGER.info(
                "Selected YouTube video `%s` for %s using query `%s`.",
                videos[0].title,
                paper.identifier,
                query,
            )
            return videos[0]
    LOGGER.info("No short YouTube explainer found for %s.", paper.identifier)
    return None


def _explain_key_concepts(
    config: AppConfig,
    client,
    paper: PaperRecord,
    summary: PaperSummary,
) -> list[KeyConcept]:
    LOGGER.info("Explaining key concepts for %s with Bedrock.", paper.identifier)
    document_name = (
        f"paper-{paper.identifier}".replace("/", "-").replace(".", "-").strip("-")
    )
    payload: JsonObject | None = None
    for max_pages in (100, 80, 64, 48, 32):
        try:
            payload = _call_bedrock_json(
                client=client,
                model_id=config.bedrock_model_id,
                system_prompt=(
                    "You explain difficult technical ideas accurately and simply. "
                    "Return compact JSON and never invent concepts that are not needed "
                    "for this paper."
                ),
                user_content=[
                    {"text": _concept_prompt()},
                    {
                        "text": (
                            "Here is the existing structured paper summary for "
                            "context:\n"
                            f"{json.dumps(summary.as_json(), ensure_ascii=False)}"
                        )
                    },
                    {
                        "document": {
                            "format": "pdf",
                            "name": document_name,
                            "source": {
                                "bytes": _bedrock_pdf_bytes(
                                    paper.pdf_path,
                                    max_pages=max_pages,
                                )
                            },
                        }
                    },
                ],
            )
            break
        except ClientError as error:
            if not _bedrock_input_too_long(error) or max_pages == 32:
                raise
            LOGGER.info(
                "Retrying concept pass for %s with first %s PDF pages.",
                paper.identifier,
                max_pages - 16,
            )
    assert payload is not None
    raw_concepts = payload.get("key_concepts", [])
    assert isinstance(raw_concepts, list), "key_concepts must be a list."
    concepts = [
        KeyConcept.from_json(cast(JsonObject, item))
        for item in raw_concepts
        if isinstance(item, dict)
    ]
    LOGGER.info(
        "Recovered %s key concepts for %s.",
        len(concepts),
        paper.identifier,
    )
    return concepts[:4]


def _summarize_paper(config: AppConfig, client, paper: PaperRecord) -> PaperSummary:
    """Generate the main paper summary and its undergraduate concept primer."""

    LOGGER.info("Summarizing %s with Bedrock.", paper.identifier)
    candidate_pages = _candidate_pages(paper.pdf_path)
    document_name = (
        f"paper-{paper.identifier}".replace("/", "-").replace(".", "-").strip("-")
    )
    payload: JsonObject | None = None
    initial_page_budget = BEDROCK_PDF_PAGE_LIMIT - len(candidate_pages)
    page_budgets = [initial_page_budget, 80, 64, 48, 32]
    for max_pages in page_budgets:
        if max_pages <= 0:
            continue
        user_content: list[JsonObject] = [
            {"text": _summary_prompt()},
            {
                "document": {
                    "format": "pdf",
                    "name": document_name,
                    "source": {
                        "bytes": _bedrock_pdf_bytes(
                            paper.pdf_path,
                            max_pages=max_pages,
                        )
                    },
                }
            },
        ]
        for candidate in candidate_pages:
            user_content.append(
                {
                    "text": (
                        "Candidate figure/table page "
                        f"{candidate.page_number} from the paper."
                    )
                }
            )
            user_content.append(
                {
                    "image": {
                        "format": "png",
                        "source": {"bytes": candidate.png_bytes},
                    }
                }
            )
        try:
            payload = _call_bedrock_json(
                client=client,
                model_id=config.bedrock_model_id,
                system_prompt=(
                    "You are a careful research editor. Produce compact, "
                    "accurate JSON and "
                    "never invent claims that are not in the paper."
                ),
                user_content=user_content,
            )
            break
        except ClientError as error:
            if not _bedrock_input_too_long(error) or max_pages == 32:
                raise
            LOGGER.info(
                "Retrying summary for %s with first %s PDF pages.",
                paper.identifier,
                max_pages - 16,
            )
    assert payload is not None
    summary = PaperSummary.from_json(payload)
    if summary.word_count() > 1000:
        LOGGER.info(
            "Initial summary for %s was %s words. Compressing.",
            paper.identifier,
            summary.word_count(),
        )
        compressed_payload = _call_bedrock_json(
            client=client,
            model_id=config.bedrock_model_id,
            system_prompt=(
                "You compress structured research summaries. Preserve facts, preserve "
                "schema, and return JSON only."
            ),
            user_content=[{"text": _compression_prompt(summary)}],
        )
        summary = PaperSummary.from_json(compressed_payload)
    summary.key_concepts = _explain_key_concepts(config, client, paper, summary)
    LOGGER.info(
        "Summary for %s finished at %s words.",
        paper.identifier,
        summary.word_count(),
    )
    return summary


def _render_key_visual_pages(
    pdf_path: Path,
    key_visuals: list[KeyVisual],
) -> dict[int, bytes]:
    requested_pages = {
        visual.page_number
        for visual in key_visuals
        if visual.page_number is not None and visual.page_number > 0
    }
    if not requested_pages:
        return {}
    document = fitz.open(pdf_path)
    rendered: dict[int, bytes] = {}
    for page_number in sorted(requested_pages):
        if page_number > document.page_count:
            continue
        page = document.load_page(page_number - 1)
        pixmap = page.get_pixmap(matrix=fitz.Matrix(1.35, 1.35), alpha=False)
        rendered[page_number] = pixmap.tobytes("png")
    document.close()
    return rendered

def _render_summary_sections(
    summary: PaperSummary,
    image_sources: dict[int, str],
    video: VideoRecommendation | None,
) -> str:
    """Render the shared content blocks used by HTML and email output."""

    authors = ", ".join(summary.authors) if summary.authors else "Authors not recovered"
    concepts_html = "".join(
        f"""
        <article class="concept-card">
          <h3>{escape(concept.term)}</h3>
          <p>{escape(concept.explanation)}</p>
          <p class="concept-why">
            <strong>Why it matters here:</strong>
            {escape(concept.why_it_matters)}
          </p>
        </article>
        """
        for concept in summary.key_concepts
    )
    if not concepts_html:
        concepts_html = (
            '<p class="empty-state">'
            "This paper did not need an extra concept primer."
            "</p>"
        )
    takeaways_html = "".join(
        f"<li>{escape(takeaway)}</li>" for takeaway in summary.takeaways
    )
    visuals_markup: list[str] = []
    for visual in summary.key_visuals:
        image_markup = ""
        if visual.page_number is not None and visual.page_number in image_sources:
            image_markup = (
                f'<img src="{image_sources[visual.page_number]}" '
                f'alt="{escape(visual.label)}" loading="lazy">'
            )
        page_label = (
            f"Page {visual.page_number}" if visual.page_number is not None else ""
        )
        visuals_markup.append(
            f"""
            <article class="visual-card">
              <div class="visual-meta">
                <span class="pill">{escape(visual.label)}</span>
                <span class="visual-kind">{escape(visual.kind.title())}</span>
                <span class="visual-page">{escape(page_label)}</span>
              </div>
              <h3>{escape(visual.headline)}</h3>
              {image_markup}
              <p>{escape(visual.explanation)}</p>
            </article>
            """
        )
    if not visuals_markup:
        visuals_markup.append(
            '<p class="empty-state">'
            "No key figures or tables were confidently recovered."
            "</p>"
        )
    concept_video_markup = ""
    if video is not None:
        concept_video_markup = f"""
        <article class="concept-card">
          <h3>Watch In Under 15 Minutes</h3>
          <p>
            <a href="{escape(video.url)}">{escape(video.title)}</a>
          </p>
          <p class="concept-why">
            {escape(video.channel or "Unknown channel")}
            {" · "}
            {escape(video.duration_text)}
          </p>
        </article>
        """
    return f"""
      <div class="grid">
        <section class="section">
          <h2>In One Paragraph</h2>
          <p>{escape(summary.overview)}</p>
        </section>

        <section class="section">
          <h2>What Question Is The Paper Asking?</h2>
          <p>{escape(summary.core_question)}</p>
        </section>
      </div>

      <section class="section">
        <h2>Key Concepts</h2>
        <div class="concepts">
          {concepts_html}
          {concept_video_markup}
        </div>
      </section>

      <div class="grid two-up">
        <section class="section">
          <h2>Approach</h2>
          <p>{escape(summary.approach)}</p>
        </section>

        <section class="section">
          <h2>Results</h2>
          <p>{escape(summary.results)}</p>
        </section>

        <section class="section">
          <h2>Limitations</h2>
          <p>{escape(summary.limitations)}</p>
        </section>

        <section class="section">
          <h2>Why It Matters</h2>
          <p>{escape(summary.why_it_matters)}</p>
        </section>
      </div>

      <section class="section">
        <h2>Authors</h2>
        <p>{escape(authors)}</p>
      </section>

      <section class="section">
        <h2>Key Takeaways</h2>
        <ul>{takeaways_html}</ul>
      </section>

      <section class="section">
        <h2>Key Graphs And Tables</h2>
        <div class="visuals">
          {"".join(visuals_markup)}
        </div>
      </section>
    """


def _render_summary_html(
    paper: PaperRecord,
    summary: PaperSummary,
    page_images: dict[int, bytes],
    video: VideoRecommendation | None,
) -> str:
    """Render the standalone HTML file with embedded figure images."""

    image_sources = {
        page_number: f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}"
        for page_number, image_bytes in page_images.items()
    }
    source_suffix = (
        f" · arXiv {escape(paper.identifier)}"
        if paper.source_kind == "arxiv"
        else f" · {escape(paper.identifier)}"
    )
    link_buttons = "".join(
        f'<a class="button" href="{escape(link.url)}">{escape(link.label)}</a>'
        for link in paper.links
    )
    content = _render_summary_sections(
        summary,
        image_sources,
        video,
    )
    return f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escape(summary.title)}{source_suffix}</title>
    <style>
      @import url("https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&family=Source+Serif+4:wght@400;500;600;700&display=swap");
      :root {{
        --paper: #fcf8f1;
        --card: rgba(255, 253, 248, 0.88);
        --ink: #1f1c19;
        --muted: #665b51;
        --line: #dfd3c5;
        --accent: #0f766e;
        --accent-soft: rgba(15, 118, 110, 0.1);
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        background:
          radial-gradient(circle at top left, #efe4d1 0, transparent 28rem),
          linear-gradient(180deg, #f5ede0 0%, var(--paper) 34%, #f8f4ed 100%);
        color: var(--ink);
        font-family: "Source Serif 4", Georgia, serif;
        font-size: 18px;
        line-height: 1.72;
      }}
      main {{
        max-width: 920px;
        margin: 0 auto;
        padding: 56px 24px 80px;
      }}
      h2, h3 {{
        margin: 0;
        color: #171411;
        font-family: "IBM Plex Sans", "Avenir Next", "Segoe UI", sans-serif;
        letter-spacing: -0.02em;
      }}
      h2 {{
        font-size: 1.2rem;
        margin-bottom: 14px;
      }}
      h3 {{
        font-size: 1.05rem;
        margin-bottom: 12px;
      }}
      p {{ margin: 0; color: var(--ink); }}
      a {{ color: var(--accent); }}
      .section {{
        backdrop-filter: blur(14px);
        background: var(--card);
        border: 1px solid var(--line);
        border-radius: 28px;
        box-shadow: 0 14px 50px rgba(58, 45, 32, 0.08);
      }}
      .top-links {{
        display: flex;
        flex-wrap: wrap;
        gap: 12px;
        margin-bottom: 22px;
      }}
      .button {{
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-height: 44px;
        padding: 0 16px;
        border-radius: 999px;
        border: 1px solid rgba(15, 118, 110, 0.25);
        background: var(--accent-soft);
        color: var(--accent);
        font-family: "IBM Plex Sans", "Avenir Next", sans-serif;
        font-size: 0.92rem;
        font-weight: 600;
        text-decoration: none;
      }}
      .grid {{
        display: grid;
        gap: 18px;
        margin-top: 22px;
      }}
      .concepts {{
        display: grid;
        gap: 14px;
      }}
      .concept-card {{
        padding: 18px;
        border-radius: 22px;
        background: rgba(255, 255, 255, 0.72);
        border: 1px solid var(--line);
      }}
      .concept-why {{
        margin-top: 10px;
        color: var(--muted);
      }}
      .section {{
        padding: 24px;
      }}
      ul {{
        margin: 0;
        padding-left: 1.2rem;
      }}
      li + li {{
        margin-top: 8px;
      }}
      .visuals {{
        display: grid;
        gap: 18px;
      }}
      .visual-card {{
        padding: 18px;
        border-radius: 22px;
        background: rgba(255, 255, 255, 0.7);
        border: 1px solid var(--line);
      }}
      .visual-meta {{
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin-bottom: 12px;
        color: var(--muted);
        font-family: "IBM Plex Sans", "Avenir Next", sans-serif;
        font-size: 0.8rem;
      }}
      .pill {{
        padding: 5px 10px;
        border-radius: 999px;
        background: rgba(31, 28, 25, 0.06);
      }}
      img {{
        display: block;
        width: 100%;
        margin: 14px 0;
        border-radius: 16px;
        border: 1px solid var(--line);
      }}
      .empty-state {{
        color: var(--muted);
      }}
      @media (min-width: 760px) {{
        .grid.two-up {{
          grid-template-columns: repeat(2, minmax(0, 1fr));
        }}
      }}
    </style>
  </head>
  <body>
    <main>
      <div class="top-links">{link_buttons}</div>
      {content}
    </main>
  </body>
</html>
"""


def _render_email_html(
    paper: PaperRecord,
    summary: PaperSummary,
    video: VideoRecommendation | None,
) -> str:
    """Render the email-safe HTML body without inline figure images."""

    container_style = (
        "max-width:720px;"
        "margin:0 auto;"
        "padding:24px 16px 40px;"
        "font:17px/1.7 Georgia,serif;"
    )
    primary_button_style = (
        "display:inline-block;"
        "padding:10px 14px;"
        "border-radius:999px;"
        "background:#dff3ef;"
        "color:#0f766e;"
        "text-decoration:none;"
        "font:600 14px/1.2 Arial,sans-serif;"
    )
    secondary_button_style = (
        "display:inline-block;"
        "padding:10px 14px;"
        "border-radius:999px;"
        "background:#ece6dc;"
        "color:#3b342d;"
        "text-decoration:none;"
        "font:600 14px/1.2 Arial,sans-serif;"
    )
    link_styles = [primary_button_style, secondary_button_style]
    link_buttons = "".join(
        f"""
        <a
          href="{escape(link.url)}"
          style="{link_styles[min(index, len(link_styles) - 1)]}"
        >
          {escape(link.label)}
        </a>
        """
        for index, link in enumerate(paper.links)
    )
    content = _render_summary_sections(
        summary,
        {},
        video,
    )
    return f"""<!DOCTYPE html>
<html lang="en">
  <body style="margin:0;background:#f7f3ec;color:#1f1c19;">
    <div style="{container_style}">
      <style>
        h2 {{
          margin: 0 0 10px;
          font: 600 19px/1.3 Arial, sans-serif;
          color: #171411;
        }}
        p {{
          margin: 0;
        }}
        .grid {{
          display: grid;
          gap: 16px;
        }}
        .section {{
          margin-top: 18px;
          padding: 18px;
          background: #fffdf8;
          border: 1px solid #dfd3c5;
          border-radius: 18px;
        }}
        .concepts {{
          display: grid;
          gap: 12px;
        }}
        .concept-card {{
          padding: 14px;
          border: 1px solid #dfd3c5;
          border-radius: 16px;
          background: #ffffff;
        }}
        .concept-why {{
          margin-top: 8px;
          color: #665b51;
        }}
        ul {{
          margin: 0;
          padding-left: 20px;
        }}
        li + li {{
          margin-top: 8px;
        }}
        .visuals {{
          display: grid;
          gap: 14px;
        }}
        .visual-card {{
          padding: 14px;
          border: 1px solid #dfd3c5;
          border-radius: 16px;
          background: #ffffff;
        }}
        .visual-meta {{
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin-bottom: 10px;
          color: #665b51;
          font: 600 12px/1.3 Arial, sans-serif;
        }}
        .pill {{
          display: inline-block;
          padding: 4px 8px;
          border-radius: 999px;
          background: #ece6dc;
        }}
        .empty-state {{
          color: #665b51;
        }}
      </style>
      <div style="display:flex;flex-wrap:wrap;gap:10px;margin-bottom:18px;">
        {link_buttons}
      </div>
      {content}
    </div>
  </body>
</html>
"""


def _send_email(
    config: AppConfig,
    paper: PaperRecord,
    summary: PaperSummary,
    video: VideoRecommendation | None,
) -> str:
    """Send one summary email with the source PDF attached."""

    LOGGER.info(
        "Sending summary email for %s to %s.", paper.identifier, config.recipient_email
    )
    payload: JsonObject = {
        "from": config.resend_from_email,
        "to": [config.recipient_email],
        "subject": summary.title or paper.identifier,
        "html": _render_email_html(paper, summary, video),
        "attachments": [
            {
                "content": base64.b64encode(paper.pdf_path.read_bytes()).decode(),
                "filename": paper.pdf_path.name,
                "content_type": "application/pdf",
            }
        ],
    }
    if config.resend_reply_to_email:
        payload["reply_to"] = config.resend_reply_to_email
    request = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {config.resend_api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = response.read().decode()
    except urllib.error.HTTPError as error:
        body = error.read().decode(errors="replace")
        raise RuntimeError(
            f"Resend API request failed with {error.code}: {body}"
        ) from error
    payload = json.loads(body)
    assert isinstance(payload, dict), "Resend response must be a JSON object."
    resend_message_id = payload.get("id")
    assert isinstance(resend_message_id, str), "Resend response must include an id."
    return resend_message_id

@click.command()
@click.option("--skip-sync", is_flag=True, help="Skip `ft sync` and `ft md`.")
@click.option(
    "--skip-email", is_flag=True, help="Generate HTML summaries without emailing them."
)
@click.option(
    "--force-summary",
    is_flag=True,
    help="Regenerate summaries even if HTML already exists.",
)
@click.option(
    "--force-download", is_flag=True, help="Redownload PDFs even if they already exist."
)
@click.option(
    "--force-email",
    is_flag=True,
    help="Resend emails even if state says they were sent.",
)
@click.option(
    "--limit", type=int, default=None, help="Only process the first N arXiv papers."
)
@click.option(
    "--recipient",
    default="me+daily_arxiv@alexdong.com",
    show_default=True,
    help="Destination email address for Resend delivery.",
)
def main(
    *,
    skip_sync: bool,
    skip_email: bool,
    force_summary: bool,
    force_download: bool,
    force_email: bool,
    limit: int | None,
    recipient: str,
) -> None:
    """Run the full bookmark-to-summary pipeline."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    config = _build_config(recipient)
    for directory in (config.markdown_root, config.pdf_dir, config.summary_dir):
        directory.mkdir(parents=True, exist_ok=True)
    zot = _zotero_client(config)
    if not skip_sync:
        for command in (["ft", "sync"], ["ft", "md"]):
            LOGGER.info("Running `%s`.", " ".join(command))
            subprocess.run(command, cwd=Path(__file__).resolve().parent, check=True)
    papers = _discover_papers(config, zot)
    if limit is not None:
        papers = papers[:limit]
        LOGGER.info("Limiting run to %s papers.", len(papers))
    state = _load_state(config.state_path)
    paper_entries = state["papers"]
    assert isinstance(paper_entries, dict), "State file must contain a `papers` object."
    client = _bedrock_client(config)
    for paper_index, paper in enumerate(papers):
        LOGGER.info("Processing %s.", paper.identifier)
        _download_pdf(config, paper, force=force_download, zot=zot)
        paper_entry = paper_entries.setdefault(paper.identifier, {})
        assert isinstance(paper_entry, dict), "Per-paper state must be a JSON object."
        paper_entry = cast(JsonObject, paper_entry)
        summary: PaperSummary
        video: VideoRecommendation | None
        if force_summary or not paper.summary_path.exists():
            summary = _summarize_paper(config, client, paper)
            video = _recommend_video(config, client, paper, summary)
            page_images = _render_key_visual_pages(paper.pdf_path, summary.key_visuals)
            html = _render_summary_html(paper, summary, page_images, video)
            paper.summary_path.write_text(html, encoding="utf-8")
            paper_entry["summary_data"] = summary.as_json()
            if video is not None:
                paper_entry["video_recommendation"] = video.as_json()
            else:
                paper_entry.pop("video_recommendation", None)
            LOGGER.info("Wrote summary HTML to %s.", paper.summary_path)
        else:
            LOGGER.info("Using cached HTML summary for %s.", paper.identifier)
            summary_payload = paper_entry.get("summary_data")
            assert isinstance(summary_payload, dict), (
                f"Missing summary_data for {paper.identifier}. "
                "Regenerate with --force-summary."
            )
            summary = PaperSummary.from_json(cast(JsonObject, summary_payload))
            video_payload = paper_entry.get("video_recommendation")
            video = (
                VideoRecommendation.from_json(cast(JsonObject, video_payload))
                if isinstance(video_payload, dict)
                else None
            )
        emailed_at = paper_entry.get("emailed_at")
        already_emailed = isinstance(emailed_at, str) and bool(emailed_at)
        if skip_email:
            LOGGER.info("Skipping email delivery for %s.", paper.identifier)
        elif force_email or not already_emailed:
            try:
                resend_message_id = _send_email(config, paper, summary, video)
            except RuntimeError as error:
                paper_entry["email_error"] = str(error)
                _save_state(config.state_path, state)
                raise
            paper_entry["emailed_at"] = datetime.now(tz=UTC).isoformat()
            paper_entry["resend_message_id"] = resend_message_id
            paper_entry.pop("email_error", None)
            LOGGER.info(
                "Email delivered for %s with Resend id %s.",
                paper.identifier,
                resend_message_id,
            )
            if (
                config.resend_send_delay_seconds > 0
                and paper_index < len(papers) - 1
            ):
                LOGGER.info(
                    "Sleeping %s seconds before the next paper.",
                    config.resend_send_delay_seconds,
                )
                time.sleep(config.resend_send_delay_seconds)
        else:
            LOGGER.info(
                "Skipping email for %s because it was already sent.", paper.identifier
            )
        _save_state(config.state_path, state)
    LOGGER.info("Processed %s papers.", len(papers))


if __name__ == "__main__":
    main()
