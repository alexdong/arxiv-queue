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
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Literal, cast

import boto3
import click
import fitz
from botocore.config import Config

LOGGER = logging.getLogger("arxiv_queue")
USER_AGENT = "arxiv-queue/0.1 (+https://github.com/alexdong/arxiv-queue)"
ARXIV_URL_RE = re.compile(r"https?://[^\s<>()\"']+")
NEW_ARXIV_ID_RE = re.compile(r"\d{4}\.\d{4,5}(?:v\d+)?", re.IGNORECASE)
LEGACY_ARXIV_ID_RE = re.compile(
    r"[a-z-]+(?:\.[a-z]{2})?/\d{7}(?:v\d+)?",
    re.IGNORECASE,
)
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(?P<body>\{.*\})\s*```", re.DOTALL)

type VisualKind = Literal["figure", "table"]
type JsonObject = dict[str, object]
type State = dict[str, JsonObject]


@dataclass(slots=True)
class AppConfig:
    project_root: Path
    env_path: Path
    ft_root: Path
    markdown_root: Path
    pdf_dir: Path
    summary_dir: Path
    state_path: Path
    resend_api_key: str
    resend_from_email: str
    resend_reply_to_email: str | None
    recipient_email: str
    bedrock_region: str
    bedrock_model_id: str
    aws_access_key_id: str | None
    aws_secret_access_key: str | None
    aws_session_token: str | None


@dataclass(slots=True)
class PaperRecord:
    identifier: str
    pdf_url: str
    pdf_path: Path
    summary_path: Path
    source_files: set[Path] = field(default_factory=set)
    source_urls: set[str] = field(default_factory=set)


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
class PaperSummary:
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


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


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


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _build_config(project_root: Path, recipient_email: str) -> AppConfig:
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
    resend_api_key = os.environ["RESEND_API_KEY"]
    resend_from_email = os.environ["RESEND_FROM_EMAIL"]
    resend_reply_to_email = os.environ.get("RESEND_REPLY_TO_EMAIL")
    bedrock_region = os.environ.get("BEDROCK_REGION") or "us-east-1"
    bedrock_model_id = os.environ.get(
        "BEDROCK_MODEL_ID",
        "global.anthropic.claude-opus-4-6-v1",
    )
    return AppConfig(
        project_root=project_root,
        env_path=env_path,
        ft_root=ft_root,
        markdown_root=markdown_root,
        pdf_dir=pdf_dir,
        summary_dir=summary_dir,
        state_path=state_path,
        resend_api_key=resend_api_key,
        resend_from_email=resend_from_email,
        resend_reply_to_email=resend_reply_to_email,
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


def _ensure_directories(config: AppConfig) -> None:
    for directory in (
        config.ft_root,
        config.markdown_root,
        config.pdf_dir,
        config.summary_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)


def _run_ft_export(config: AppConfig) -> None:
    for command in (["ft", "sync"], ["ft", "md"]):
        LOGGER.info("Running `%s`.", " ".join(command))
        subprocess.run(command, cwd=config.project_root, check=True)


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


def _discover_papers(config: AppConfig) -> list[PaperRecord]:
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
            paper = papers.setdefault(
                identifier,
                PaperRecord(
                    identifier=identifier,
                    pdf_url=f"https://arxiv.org/pdf/{identifier}",
                    pdf_path=config.pdf_dir / f"{identifier}.pdf",
                    summary_path=config.summary_dir / f"{identifier}.html",
                ),
            )
            paper.source_files.add(markdown_file)
            paper.source_urls.add(url)
    LOGGER.info("Discovered %s unique arXiv papers.", len(papers))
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


def _download_pdf(paper: PaperRecord, *, force: bool) -> None:
    if paper.pdf_path.exists() and not force:
        LOGGER.info("Using cached PDF for %s.", paper.identifier)
        return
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


def _paper_state(state: State, identifier: str) -> JsonObject:
    papers = state.setdefault("papers", {})
    assert isinstance(papers, dict), "State file must contain a `papers` object."
    entry = papers.setdefault(identifier, {})
    assert isinstance(entry, dict), "Per-paper state must be a JSON object."
    return cast(JsonObject, entry)


def _bedrock_client(config: AppConfig):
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


def _candidate_pages(pdf_path: Path, *, limit: int = 4) -> list[CandidatePage]:
    LOGGER.info("Selecting candidate figure/table pages for %s.", pdf_path.name)
    document = fitz.open(pdf_path)
    scored_pages: list[tuple[int, int]] = []
    for page_index in range(document.page_count):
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
            min(1, document.page_count - 1),
            max(0, document.page_count // 2),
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


def _explain_key_concepts(
    config: AppConfig,
    client,
    paper: PaperRecord,
    summary: PaperSummary,
) -> list[KeyConcept]:
    LOGGER.info("Explaining key concepts for %s with Bedrock.", paper.identifier)
    pdf_bytes = paper.pdf_path.read_bytes()
    document_name = (
        f"paper-{paper.identifier}".replace("/", "-").replace(".", "-").strip("-")
    )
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
                    "Here is the existing structured paper summary for context:\n"
                    f"{json.dumps(summary.as_json(), ensure_ascii=False)}"
                )
            },
            {
                "document": {
                    "format": "pdf",
                    "name": document_name,
                    "source": {"bytes": pdf_bytes},
                }
            },
        ],
    )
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
    LOGGER.info("Summarizing %s with Bedrock.", paper.identifier)
    pdf_bytes = paper.pdf_path.read_bytes()
    candidate_pages = _candidate_pages(paper.pdf_path)
    document_name = (
        f"paper-{paper.identifier}".replace("/", "-").replace(".", "-").strip("-")
    )
    user_content: list[JsonObject] = [
        {"text": _summary_prompt()},
        {
            "document": {
                "format": "pdf",
                "name": document_name,
                "source": {"bytes": pdf_bytes},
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
    payload = _call_bedrock_json(
        client=client,
        model_id=config.bedrock_model_id,
        system_prompt=(
            "You are a careful research editor. Produce compact, accurate JSON and "
            "never invent claims that are not in the paper."
        ),
        user_content=user_content,
    )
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


def _data_uri(image_bytes: bytes) -> str:
    return f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}"


def _render_summary_sections(
    paper: PaperRecord,
    summary: PaperSummary,
    page_images: dict[int, bytes],
    *,
    include_images: bool,
) -> str:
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
        if (
            include_images
            and visual.page_number is not None
            and visual.page_number in page_images
        ):
            image_markup = (
                f'<img src="{_data_uri(page_images[visual.page_number])}" '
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
) -> str:
    content = _render_summary_sections(
        paper,
        summary,
        page_images,
        include_images=True,
    )
    return f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escape(summary.title)} · arXiv {escape(paper.identifier)}</title>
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
      h1, h2, h3 {{
        margin: 0;
        color: #171411;
        font-family: "IBM Plex Sans", "Avenir Next", "Segoe UI", sans-serif;
        letter-spacing: -0.02em;
      }}
      h1 {{
        font-size: clamp(2rem, 4vw, 3.6rem);
        line-height: 1.05;
        margin-top: 12px;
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
      .eyebrow {{
        display: inline-flex;
        gap: 10px;
        align-items: center;
        padding: 8px 12px;
        border-radius: 999px;
        background: rgba(255, 255, 255, 0.65);
        color: var(--muted);
        font-family: "IBM Plex Sans", "Avenir Next", sans-serif;
        font-size: 0.82rem;
        text-transform: uppercase;
        letter-spacing: 0.08em;
      }}
      .hero, .section {{
        backdrop-filter: blur(14px);
        background: var(--card);
        border: 1px solid var(--line);
        border-radius: 28px;
        box-shadow: 0 14px 50px rgba(58, 45, 32, 0.08);
      }}
      .hero {{
        padding: 28px 28px 24px;
      }}
      .meta {{
        margin-top: 20px;
        display: grid;
        gap: 10px;
        color: var(--muted);
      }}
      .actions {{
        display: flex;
        flex-wrap: wrap;
        gap: 12px;
        margin-top: 24px;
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
      <div class="top-links">
        <a class="button" href="{escape(paper.pdf_url)}">Open PDF</a>
        <a class="button" href="https://arxiv.org/abs/{escape(paper.identifier)}">
          Open Abstract
        </a>
      </div>
      {content}
    </main>
  </body>
</html>
"""


def _render_email_html(
    paper: PaperRecord,
    summary: PaperSummary,
) -> str:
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
    content = _render_summary_sections(
        paper,
        summary,
        {},
        include_images=False,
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
        <a
          href="{escape(paper.pdf_url)}"
          style="{primary_button_style}"
        >
          Open PDF
        </a>
        <a
          href="https://arxiv.org/abs/{escape(paper.identifier)}"
          style="{secondary_button_style}"
        >
          Open Abstract
        </a>
      </div>
      {content}
    </div>
  </body>
</html>
"""


def _send_email(config: AppConfig, paper: PaperRecord, summary: PaperSummary) -> None:
    LOGGER.info(
        "Sending summary email for %s to %s.", paper.identifier, config.recipient_email
    )
    payload: JsonObject = {
        "from": config.resend_from_email,
        "to": [config.recipient_email],
        "subject": summary.title or paper.identifier,
        "html": _render_email_html(paper, summary),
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
            response.read()
    except urllib.error.HTTPError as error:
        body = error.read().decode(errors="replace")
        raise RuntimeError(
            f"Resend API request failed with {error.code}: {body}"
        ) from error


def _summary_from_state(entry: JsonObject, identifier: str) -> PaperSummary:
    payload = entry.get("summary_data")
    if isinstance(payload, dict):
        return PaperSummary.from_json(cast(JsonObject, payload))
    title = entry.get("summary_title")
    if not isinstance(title, str):
        title = identifier
    return PaperSummary(
        title=title,
        authors=[],
        overview="",
        core_question="",
        key_concepts=[],
        approach="",
        results="",
        limitations="",
        why_it_matters="",
        takeaways=[],
        key_visuals=[],
    )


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
    _setup_logging()
    project_root = Path(__file__).resolve().parent
    config = _build_config(project_root, recipient)
    _ensure_directories(config)
    if not skip_sync:
        _run_ft_export(config)
    papers = _discover_papers(config)
    if limit is not None:
        papers = papers[:limit]
        LOGGER.info("Limiting run to %s papers.", len(papers))
    state = _load_state(config.state_path)
    bedrock_client = _bedrock_client(config)
    for paper in papers:
        LOGGER.info("Processing %s.", paper.identifier)
        _download_pdf(paper, force=force_download)
        entry = _paper_state(state, paper.identifier)
        summary: PaperSummary
        if force_summary or not paper.summary_path.exists():
            summary = _summarize_paper(config, bedrock_client, paper)
            page_images = _render_key_visual_pages(paper.pdf_path, summary.key_visuals)
            html = _render_summary_html(paper, summary, page_images)
            paper.summary_path.write_text(html, encoding="utf-8")
            entry["summary_title"] = summary.title
            entry["summary_data"] = summary.as_json()
            entry["summary_path"] = str(paper.summary_path)
            entry["summary_updated_at"] = _now_iso()
            entry["pdf_path"] = str(paper.pdf_path)
            entry["source_urls"] = sorted(paper.source_urls)
            entry["source_files"] = sorted(str(path) for path in paper.source_files)
            LOGGER.info("Wrote summary HTML to %s.", paper.summary_path)
            _save_state(config.state_path, state)
        else:
            LOGGER.info("Using cached HTML summary for %s.", paper.identifier)
            summary = _summary_from_state(entry, paper.identifier)
            entry.setdefault("summary_path", str(paper.summary_path))
            entry.setdefault("pdf_path", str(paper.pdf_path))
            entry.setdefault("source_urls", sorted(paper.source_urls))
            entry.setdefault(
                "source_files",
                sorted(str(path) for path in paper.source_files),
            )
            _save_state(config.state_path, state)
        emailed_at = entry.get("emailed_at")
        already_emailed = isinstance(emailed_at, str) and bool(emailed_at)
        if skip_email:
            LOGGER.info("Skipping email delivery for %s.", paper.identifier)
        elif force_email or not already_emailed:
            try:
                _send_email(config, paper, summary)
            except RuntimeError as error:
                entry["email_error"] = str(error)
                _save_state(config.state_path, state)
                raise
            entry["emailed_at"] = _now_iso()
            entry.pop("email_error", None)
            LOGGER.info("Email delivered for %s.", paper.identifier)
        else:
            LOGGER.info(
                "Skipping email for %s because it was already sent.", paper.identifier
            )
        _save_state(config.state_path, state)
    LOGGER.info("Processed %s papers.", len(papers))


if __name__ == "__main__":
    main()
